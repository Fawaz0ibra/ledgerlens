"""A cascade for LedgerLens extraction: the local extractor first, a hosted model only when our checks object (2.5).

Every invoice goes to the self-hosted extractor through the gateway. Its answer is judged by code we already trust:
it must be JSON, pass the Invoice contract, and pass check_invoice's arithmetic (lines, subtotal, VAT, total). An
answer that passes is kept. One that fails is escalated: sent again to a hosted model, which costs money.

The checks are the cascade's only signal, so the script measures how good a signal they are against the ground
truth: of the answers escalated, how many really had a wrong field (precision), and of the answers with a wrong
field, how many were escalated (recall). Some invoices are wrong on purpose (the generator's labelled anomalies,
such as an inflated total); they fail the checks however well they are read, and the report counts them apart.

    uv run --group serving python tools/cascade/cascade.py data/release-0.3.0 --start 200 --count 200 --key-env MK
    ... --escalate-to claude-haiku     # also send the escalated invoices to a hosted model (paid)
"""

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from openai import AsyncOpenAI
from pydantic import ValidationError

from ledgerlens.contracts.checks import check_invoice
from ledgerlens.contracts.invoice import Invoice
from ledgerlens_datagen.layout import GroundTruth

# The local request is bench.py's (extract.py's copy-rate setup); the scoring helpers are extract.py's.
TOOLS = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(TOOLS / "serving-bench"), str(TOOLS / "vllm-extract")]
from bench import ENFORCED, PROMPT, page_text
from extract import FIELD_KIND, flatten, rates_to_fractions, same

LOCAL = "extractor"
# The page prints three amounts per line: before VAT, the VAT, and with VAT. Under copy-rate the extractor copied the
# amount with VAT into line_total on most invoices (lesson 2.5); net-lines says which one the schema means.
NET_LINES = (
    "Each line's line_total is its amount before VAT (quantity times unit price); the page also prints each line's "
    "VAT and its amount with VAT, which are not in the schema. Return only the JSON."
)
PROMPTS = {"copy-rate": PROMPT, "net-lines": PROMPT.replace("Return only the JSON.", NET_LINES, 1)}
assert PROMPTS["net-lines"] != PROMPT
AMOUNTS = set(FIELD_KIND)  # quantities, prices, totals and rates: the only fields check_invoice can see
IN_FLIGHT = {"local": 16, "hosted": 4}  # ADR 0011: callers keep at most 16 extractor requests in flight


@dataclass
class Answer:
    invoice: Invoice | None  # None when the answer isn't JSON or breaks the contract
    reasons: list[str]  # why the checks object; empty means the answer is kept
    wrong: list[str]  # fields that differ from the ground truth, e.g. "lines[1].unit_price"
    cost: float  # dollars, as the gateway recorded it
    cached_tokens: int  # prompt tokens the provider billed at its cached rate


def judge(text: str) -> tuple[Invoice | None, list[str]]:
    """The answer as an Invoice, and the reasons to escalate it (none means keep it)."""
    # Hosted models get no schema enforcement and sometimes wrap the JSON in a ```json fence.
    body = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        data = rates_to_fractions(json.loads(body))  # the model copies "15%"; code turns it into 0.15
    except json.JSONDecodeError:
        return None, ["not JSON"]
    try:
        invoice = Invoice.model_validate(data)
    except ValidationError as e:
        return None, [f"contract: {e.errors()[0]['loc'][0]}"]
    return invoice, sorted({finding.code for finding in check_invoice(invoice)})


def wrong_fields(invoice: Invoice | None, truth: Invoice) -> list[str]:
    want = flatten(truth.model_dump(mode="json"))
    if invoice is None:
        return list(want)
    got = flatten(invoice.model_dump(mode="json"))
    return [key for key in want if not same(want[key], got.get(key))]


def is_amount(field: str) -> bool:
    return field.rsplit(".", 1)[-1] in AMOUNTS


async def extract(client: AsyncOpenAI, model: str, prompt: str, text: str, truth: Invoice) -> Answer:
    # The local extractor gets lesson 2.2's settings. Hosted models get neither temperature 0 (Claude Haiku 5.5
    # rejects it, lesson 2.4) nor the strict schema (vLLM's format); lesson 3.4 measures them properly.
    settings: dict[str, object] = {"temperature": 0, "extra_body": ENFORCED} if model == LOCAL else {}
    raw = await client.chat.completions.with_raw_response.create(
        model=model,
        messages=[{"role": "user", "content": f"{prompt}\n\nInvoice:\n{text}"}],
        max_tokens=2048,
        **settings,  # type: ignore[arg-type]
    )
    response = raw.parse()
    invoice, reasons = judge(response.choices[0].message.content or "")
    details = response.usage.prompt_tokens_details if response.usage else None
    return Answer(
        invoice,
        reasons,
        wrong_fields(invoice, truth),
        float(raw.headers.get("x-litellm-response-cost") or 0),
        (details.cached_tokens or 0) if details else 0,
    )


@dataclass
class Row:
    truth: GroundTruth
    local: Answer
    hosted: Answer | None = None

    @property
    def wrong_on_purpose(self) -> bool:
        """The true invoice itself fails the checks: an anomaly no reader can fix."""
        return bool(check_invoice(self.truth.invoice))


def pct(part: int, whole: int) -> str:
    return f"{part}/{whole} = {part / whole:.0%}" if whole else f"{part}/0"


def amount_wrong(answer: Answer) -> bool:
    return any(is_amount(field) for field in answer.wrong)


def report(rows: list[Row], escalate_to: str | None) -> None:
    fields = sum(len(flatten(r.truth.invoice.model_dump(mode="json"))) for r in rows)
    flagged = [r for r in rows if r.local.reasons]
    kept = [r for r in rows if not r.local.reasons]
    print(f"local answers: {sum(1 for r in rows if not r.local.wrong)}/{len(rows)} with every field right; "
          f"fields right {1 - sum(len(r.local.wrong) for r in rows) / fields:.1%}")  # fmt: skip
    print(f"escalated by the checks: {pct(len(flagged), len(rows))}\n")
    print(f"{'':<12}{'an amount wrong':>17}{'only other fields':>19}{'all right':>11}")
    for name, group in (("escalated", flagged), ("kept", kept)):
        amounts = sum(1 for r in group if amount_wrong(r.local))
        others = sum(1 for r in group if r.local.wrong and not amount_wrong(r.local))
        print(f"{name:<12}{amounts:>17}{others:>19}{len(group) - amounts - others:>11}")
    # Precision and recall of the checks as a detector of wrong answers: once for the errors they can see (amounts),
    # once for any wrong field.
    for what, bad in (("an amount wrong", amount_wrong), ("any field wrong", lambda a: bool(a.wrong))):
        caught = sum(1 for r in flagged if bad(r.local))
        print(f"\n{what}: precision {pct(caught, len(flagged))}, "
              f"recall {pct(caught, sum(1 for r in rows if bad(r.local)))}")  # fmt: skip
    reasons = Counter(reason for r in flagged for reason in r.local.reasons)
    print(f"\nescalated, by reason: {', '.join(f'{k} {v}' for k, v in reasons.most_common())}")
    on_purpose = [r for r in rows if r.wrong_on_purpose]
    labels = Counter(r.truth.anomaly.type for r in on_purpose if r.truth.anomaly)
    print(f"invoices wrong on purpose: {len(on_purpose)} ({', '.join(f'{k} {v}' for k, v in labels.items())}), "
          f"{sum(1 for r in on_purpose if r.local.reasons)} of them escalated")  # fmt: skip

    if not escalate_to:
        return
    sent = [r for r in rows if r.hosted]
    hosted = [r.hosted for r in sent if r.hosted]
    cost = sum(a.cost for a in hosted)
    print(f"\nescalated to {escalate_to}: {len(sent)} requests, ${cost:.6f}, "
          f"{sum(a.cached_tokens for a in hosted)} prompt tokens billed as cached")  # fmt: skip
    fixed = sum(1 for r in sent if amount_wrong(r.local) and r.hosted and not amount_wrong(r.hosted))
    print(f"  amounts all right: local {sum(1 for r in sent if not amount_wrong(r.local))}/{len(sent)}, "
          f"hosted {sum(1 for a in hosted if not amount_wrong(a))}/{len(sent)}; hosted fixed {fixed}")  # fmt: skip
    print(f"  hosted answer escalated by the checks too: {sum(1 for a in hosted if a.reasons)}")
    # The cascade keeps the hosted answer when it passes the checks; otherwise the local one, flagged for a person.
    final = [r.hosted if r.hosted and not r.hosted.reasons else r.local for r in rows]
    print(f"cascade: amounts all right {sum(1 for a in final if not amount_wrong(a))}/{len(rows)} "
          f"(local alone {sum(1 for r in rows if not amount_wrong(r.local))}); "
          f"{sum(1 for a in final if a.reasons)} left for a person")  # fmt: skip
    if hosted:
        print(f"cost per 1,000 invoices: cascade ${cost / len(rows) * 1000:.4f}, "
              f"everything on {escalate_to} about ${cost / len(hosted) * 1000:.4f}")  # fmt: skip


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="a folder written by ledgerlens-datagen --out")
    parser.add_argument("--start", type=int, default=0, help="index of the first invoice (default 0)")
    parser.add_argument("--count", type=int, default=100, help="how many invoices (default 100)")
    parser.add_argument("--url", default="http://localhost:4000/v1", help="the gateway's base URL")
    parser.add_argument("--key-env", required=True, help="the environment variable holding a gateway key")
    parser.add_argument("--setup", choices=PROMPTS, default="copy-rate", help="the instruction (default copy-rate)")
    parser.add_argument("--escalate-to", help="a hosted gateway model for escalated invoices (paid), e.g. claude-haiku")
    args = parser.parse_args()

    client = AsyncOpenAI(base_url=args.url, api_key=os.environ[args.key_env])
    paths = sorted(args.folder.glob("[0-9]*.json"))[args.start : args.start + args.count]
    truths = [GroundTruth.model_validate_json(p.read_text(encoding="utf-8")) for p in paths]
    gates = {route: asyncio.Semaphore(n) for route, n in IN_FLIGHT.items()}
    prompt = PROMPTS[args.setup]

    async def one(truth: GroundTruth) -> Row:
        async with gates["local"]:
            row = Row(truth, await extract(client, LOCAL, prompt, page_text(truth), truth.invoice))
        if args.escalate_to and row.local.reasons:
            async with gates["hosted"]:
                row.hosted = await extract(client, args.escalate_to, prompt, page_text(truth), truth.invoice)
        return row

    print(f"{len(truths)} invoices from {args.start}, {LOCAL} ({args.setup}) through the gateway, "
          f"{IN_FLIGHT['local']} in flight\n")  # fmt: skip
    report(await asyncio.gather(*(one(t) for t in truths)), args.escalate_to)


if __name__ == "__main__":
    asyncio.run(main())
