"""Send LedgerLens invoices to a running vLLM server and score what comes back (lesson 2.2).

Each invoice goes out as the request kv_budget.py measured: an instruction, the Invoice JSON schema and the page's
text. Every answer is scored: is it JSON, does it pass the Invoice contract, and how many fields match the ground
truth (counted even when the contract fails). The first invoice is sent again at the end, to see whether greedy
decoding repeats itself exactly.

    uv run --group serving python tools/vllm-extract/extract.py data/release-0.3.0 --count 10 --setup baseline

Setups, each one change on top of the one before:
    baseline    the instruction kv_budget.py counted, which says to copy every value as printed
    vat-fix     the same, but VAT rates as fractions: the page prints 15%, the schema wants 0.15
    structured  vat-fix, with vLLM's structured outputs: tokens that would break the schema are never picked
    strict      structured, but with a stricter schema: Pydantic's lets any string through where a Decimal goes,
                this one only lets through what the contract accepts (amounts with two decimals, rates 0 to 1)
    copy-rate   strict, but the model copies the rate as printed (15%) under the baseline instruction, and code
                turns it into a fraction: the model reads, code computes

The prompt shows the model Pydantic's schema in every setup; only what vLLM enforces changes.
It talks to the server through the OpenAI client, as any OpenAI-compatible caller would.
"""

import argparse
import json
import sys
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openai import OpenAI
from pydantic import ValidationError

from ledgerlens.contracts.invoice import Invoice
from ledgerlens_datagen.layout import GroundTruth

# The prompt is the one kv_budget.py counted, so the token numbers from lesson 2.1 apply here.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "kv-budget"))
from kv_budget import INSTRUCTION, page_text

SCHEMA = Invoice.model_json_schema()
INSTRUCTIONS = {
    "baseline": INSTRUCTION,
    "vat-fix": INSTRUCTION.replace(
        "two places and dates", "two places, VAT rates as fractions (15% is 0.15) and dates"
    ),
}
INSTRUCTIONS["structured"] = INSTRUCTIONS["strict"] = INSTRUCTIONS["vat-fix"]
INSTRUCTIONS["copy-rate"] = INSTRUCTION  # copy as printed again: the vat-fix sentence would contradict the schema
assert INSTRUCTIONS["vat-fix"] != INSTRUCTIONS["baseline"]

# Pydantic writes a Decimal field as {"anyOf": [number, string]} with no pattern: its rules (a decimal, at most two
# places) run in Python, after the answer is in. These patterns put the same rules into the schema vLLM enforces.
# Strings, not JSON numbers, so 0.15 never passes through a float.
# No optional group that ends in a repeat, like (\.0{1,4})?: vLLM 0.34.0's default grammar backend let "100" through
# ^1(\.0{1,4})?$, as if the dot were optional on its own (probed in lesson 2.2). Whole alternatives work.
STRICT = {
    "money": {"type": "string", "pattern": r"^[0-9]{1,13}\.[0-9]{2}$"},  # subtotal, vat_total, total, line amounts
    "quantity": {"type": "string", "pattern": r"^([0-9]{1,9}|[0-9]{1,9}\.[0-9]{1,3})$"},
    "vat_rate": {"type": "string", "pattern": r"^(0|0\.[0-9]{1,4}|1|1\.0{1,4})$"},  # 0 to 1: 0.15 means 15%
    "printed_rate": {"type": "string", "pattern": r"^([0-9]{1,3}|[0-9]{1,3}\.[0-9]{1,2})%$"},  # 15%, 0%, 7.5%
}
FIELD_KIND = {
    "unit_price": "money",
    "line_total": "money",
    "subtotal": "money",
    "vat_total": "money",
    "total": "money",
    "quantity": "quantity",
    "vat_rate": "vat_rate",
}


def strict_schema(schema: Any, kinds: dict[str, str] = FIELD_KIND) -> Any:
    """A copy of the schema with every Decimal field replaced by its pattern from STRICT."""
    if isinstance(schema, list):
        return [strict_schema(item, kinds) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out = {key: strict_schema(value, kinds) for key, value in schema.items()}
    if isinstance(schema.get("properties"), dict):
        out["properties"] = {
            name: STRICT[kinds[name]] if name in kinds else strict_schema(prop, kinds)
            for name, prop in schema["properties"].items()
        }
    return out


def rates_to_fractions(data: Any) -> Any:
    """The model copies "15%" as printed; code turns it into the contract's 0.15. Anything else is left alone."""
    if isinstance(data, dict) and isinstance(data.get("lines"), list):
        for line in data["lines"]:
            rate = line.get("vat_rate") if isinstance(line, dict) else None
            if isinstance(rate, str) and rate.endswith("%"):
                line["vat_rate"] = str(Decimal(rate[:-1]) / 100)
    return data


def flatten(value: Any, path: str = "") -> dict[str, Any]:
    """{"seller.name_en": ..., "lines[0].unit_price": ...}: one entry per leaf, so fields can be counted."""
    if isinstance(value, dict):
        return {k: v for key, item in value.items() for k, v in flatten(item, f"{path}.{key}" if path else key).items()}
    if isinstance(value, list | tuple):
        return {k: v for i, item in enumerate(value) for k, v in flatten(item, f"{path}[{i}]").items()}
    return {path: value}


def same(want: Any, got: Any) -> bool:
    """Equal as numbers when both read as numbers (5 and "5.000"), else equal as text."""
    try:
        return Decimal(str(want)) == Decimal(str(got))
    except InvalidOperation:
        return want == got


def score(text: str, truth: Invoice, convert: bool) -> tuple[bool, int, int, str]:
    """(passes the contract, fields right, fields in the truth, a note)."""
    want = flatten(truth.model_dump(mode="json"))
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False, 0, len(want), f"not JSON; starts {text[:60]!r}"
    if convert:
        data = rates_to_fractions(data)
    got = flatten(data)
    wrong = sorted(k for k in want if not same(want[k], got.get(k)))
    note = f"wrong: {', '.join(wrong[:3])}{'…' if len(wrong) > 3 else ''}" if wrong else ""
    try:
        Invoice.model_validate(data)
    except ValidationError as e:
        first = e.errors()[0]
        return False, len(want) - len(wrong), len(want), f"contract: {first['loc']} {first['msg']}; {note}"
    return True, len(want) - len(wrong), len(want), note


def divergence(a: str, b: str) -> str:
    i = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
    return f"first differ at character {i}: {a[max(0, i - 25) : i + 15]!r} vs {b[max(0, i - 25) : i + 15]!r}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="a folder written by ledgerlens-datagen --out")
    parser.add_argument("--count", type=int, default=5, help="how many invoices to send (default 5)")
    parser.add_argument("--setup", choices=INSTRUCTIONS, default="baseline", help="see the module docstring")
    parser.add_argument("--url", default="http://localhost:8000/v1", help="the server's OpenAI-compatible base URL")
    parser.add_argument("--show", action="store_true", help="print the first answer in full")
    args = parser.parse_args()

    client = OpenAI(base_url=args.url, api_key="unused")  # vLLM accepts any key unless started with --api-key
    model = client.models.list().data[0].id
    extra: dict[str, Any] = {"chat_template_kwargs": {"enable_thinking": False}}  # vLLM option, not in OpenAI's API
    if args.setup in ("structured", "strict", "copy-rate"):
        enforced = {
            "structured": SCHEMA,
            "strict": strict_schema(SCHEMA),
            "copy-rate": strict_schema(SCHEMA, FIELD_KIND | {"vat_rate": "printed_rate"}),
        }[args.setup]
        extra["response_format"] = {"type": "json_schema", "json_schema": {"name": "invoice", "schema": enforced}}
    instruction = INSTRUCTIONS[args.setup] + json.dumps(SCHEMA, separators=(",", ":"))
    paths = sorted(args.folder.glob("[0-9]*.json"))[: args.count]
    answers: list[str] = []
    passed = right = total = out_tokens = 0
    seconds_total = 0.0
    print(f"model {model}, setup {args.setup}, {len(paths)} invoices, then the first again\n")
    for n, path in enumerate([*paths, paths[0]]):
        truth = GroundTruth.model_validate_json(path.read_text(encoding="utf-8"))
        start = time.perf_counter()
        response = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": f"{instruction}\n\nInvoice:\n{page_text(truth)}"}],
            max_tokens=1024,
            temperature=0,
            extra_body=extra,
        )
        seconds = time.perf_counter() - start
        choice, usage = response.choices[0], response.usage
        text = choice.message.content or ""
        answers.append(text)
        ok, r, t, note = score(text, truth.invoice, convert=args.setup == "copy-rate")
        if n < len(paths):  # the repeat isn't counted twice
            passed, right, total, seconds_total = passed + ok, right + r, total + t, seconds_total + seconds
            out_tokens += usage.completion_tokens if usage else 0
        tokens = f"{usage.prompt_tokens:>4} in, {usage.completion_tokens:>4} out" if usage else "no usage"
        print(
            f"{path.stem}: {seconds:5.2f} s, {tokens}, {choice.finish_reason}, "
            f"{'pass' if ok else 'FAIL'}, {r}/{t} fields; {note}"
        )

    print(
        f"\n{args.setup}: contract passed {passed}/{len(paths)}, fields right {right}/{total} ({right / total:.1%}), "
        f"{out_tokens / seconds_total:.0f} output tokens/s"
    )
    same_text = answers[0] == answers[-1]
    print(
        f"first invoice twice, identical: {same_text}"
        + ("" if same_text else f"; {divergence(answers[0], answers[-1])}")
    )
    if args.show:
        print(f"\n{answers[0]}")


if __name__ == "__main__":
    main()
