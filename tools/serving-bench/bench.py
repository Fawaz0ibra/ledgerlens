"""Measure the vLLM server under load: TTFT, TPOT, ITL, end-to-end latency, throughput and goodput (lesson 2.3).

Every request is a real LedgerLens extraction, built as extract.py's copy-rate setup builds it, and it is streamed, so
the client sees each piece of the answer the moment it arrives. Requests go out from a fixed number of workers (the
concurrency): each worker sends its next request as soon as its last one finishes, so the server always has that many
in flight.

    uv run --group serving python tools/serving-bench/bench.py data/release-0.3.0 --start 1000 --requests 1

Through the gateway (lesson 2.4, ADR 0011), with the key in an environment variable and vLLM's own metrics:

    LITELLM_MASTER_KEY=... uv run --group serving python tools/serving-bench/bench.py data/release-0.3.0         --url http://localhost:4000/v1 --key-env LITELLM_MASTER_KEY --metrics-url http://localhost:8000/metrics         --model extractor

Definitions, the same as vLLM's own benchmark (`vllm bench serve`):
    TTFT      time to first token: request sent -> first piece of the answer received
    TPOT      time per output token: (E2E - TTFT) / (output tokens - 1), the average gap after the first token
    ITL       inter-token latency: every gap between two streamed pieces, pooled over all requests
    E2E       end to end: request sent -> last piece received
    goodput   the share of requests that met every SLO given (--slo-ttft, --slo-tpot, --slo-e2e) at the same time

The client only sees when pieces arrive. The server's own view comes from vLLM's Prometheus endpoint (/metrics), read
before and after the run: per request, how long it waited to be scheduled (queue), how long until its first token
once scheduled (prefill) and how long it took after that (decode).
"""

import argparse
import asyncio
import json
import os
import sys
import time
import urllib.request
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

from openai import AsyncOpenAI

from ledgerlens_datagen.layout import GroundTruth

# The request is extract.py's copy-rate setup: the best one measured in lesson 2.2.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "vllm-extract"))
from extract import FIELD_KIND, INSTRUCTIONS, SCHEMA, page_text, strict_schema

PROMPT = INSTRUCTIONS["copy-rate"] + json.dumps(SCHEMA, separators=(",", ":"))
NO_THINKING = {"chat_template_kwargs": {"enable_thinking": False}}
ENFORCED = {
    "response_format": {
        "type": "json_schema",
        "json_schema": {"name": "invoice", "schema": strict_schema(SCHEMA, FIELD_KIND | {"vat_rate": "printed_rate"})},
    },
}
# The server-side phases, as vLLM names them in /metrics; each is a histogram with a _sum and a _count.
PHASES = {"queue": "request_queue_time_seconds", "prefill": "request_prefill_time_seconds",
          "decode": "request_decode_time_seconds", "TTFT": "time_to_first_token_seconds"}  # fmt: skip


def server_totals(metrics_url: str) -> dict[str, float]:
    """Each phase's running _sum and _count from vLLM's /metrics, e.g. {"queue_sum": 1.57, "queue_count": 8}."""
    with urllib.request.urlopen(metrics_url) as response:
        text = response.read().decode()
    totals: dict[str, float] = {}
    for line in text.splitlines():
        for phase, metric in PHASES.items():
            for part in ("sum", "count"):
                if line.startswith(f"vllm:{metric}_{part}{{"):
                    totals[f"{phase}_{part}"] = float(line.rsplit(" ", 1)[1])
        if line.startswith("vllm:num_preemptions_total{"):  # requests paused to free KV cache for others
            totals["preemptions"] = float(line.rsplit(" ", 1)[1])
    return totals


@dataclass
class Result:
    ttft: float  # seconds
    e2e: float  # seconds
    prompt_tokens: int
    output_tokens: int
    gaps: list[float]  # seconds between consecutive streamed pieces

    @property
    def tpot(self) -> float | None:
        return (self.e2e - self.ttft) / (self.output_tokens - 1) if self.output_tokens > 1 else None


async def send(client: AsyncOpenAI, model: str, text: str, extra: dict[str, object]) -> Result:
    start = time.perf_counter()
    stream = await client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": f"{PROMPT}\n\nInvoice:\n{text}"}],
        max_tokens=1024,
        temperature=0,
        stream=True,
        stream_options={"include_usage": True},  # the last piece carries the token counts
        extra_body=extra,
    )
    arrivals: list[float] = []
    prompt_tokens = output_tokens = 0
    async for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            arrivals.append(time.perf_counter())
        if chunk.usage:
            prompt_tokens, output_tokens = chunk.usage.prompt_tokens, chunk.usage.completion_tokens
    if not arrivals:
        raise RuntimeError("the server sent no tokens")
    gaps = [b - a for a, b in pairwise(arrivals)]
    return Result(arrivals[0] - start, arrivals[-1] - start, prompt_tokens, output_tokens, gaps)


def pct(values: list[float], p: float) -> float:
    """The p-th percentile, interpolating between the two nearest values (numpy's default)."""
    s = sorted(values)
    k = (len(s) - 1) * p / 100
    low = int(k)
    high = min(low + 1, len(s) - 1)
    return s[low] + (s[high] - s[low]) * (k - low)


def row(name: str, values: list[float], scale: float, unit: str) -> str:
    cells = [sum(values) / len(values), pct(values, 50), pct(values, 90), pct(values, 99), max(values)]
    return f"{name:<5} {unit:<3}" + "".join(f"{v * scale:>9.1f}" for v in cells)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="a folder written by ledgerlens-datagen --out")
    parser.add_argument("--start", type=int, default=0, help="index of the first invoice to send (default 0)")
    parser.add_argument("--requests", type=int, default=10, help="how many requests to send (default 10)")
    parser.add_argument("--concurrency", type=int, default=1, help="requests in flight at once (default 1)")
    parser.add_argument("--url", default="http://localhost:8000/v1", help="the server's OpenAI-compatible base URL")
    parser.add_argument("--key-env", help="the environment variable holding the API key (a gateway needs one)")
    parser.add_argument("--metrics-url", help="vLLM's /metrics (default: --url with /v1 replaced by /metrics)")
    parser.add_argument(
        "--warmup",
        type=int,
        default=1,
        help="requests sent first and not counted (default 1): after a few seconds idle the first request is slower",
    )
    parser.add_argument("--no-schema", action="store_true", help="don't enforce the schema (structured outputs off)")
    parser.add_argument("--slo-ttft", type=float, help="goodput: TTFT must be at most this many ms")
    parser.add_argument("--slo-tpot", type=float, help="goodput: TPOT must be at most this many ms")
    parser.add_argument("--slo-e2e", type=float, help="goodput: E2E must be at most this many seconds")
    parser.add_argument("--model", help="the model to use (default: the first model the server lists at /v1/models)")
    args = parser.parse_args()

    every = sorted(args.folder.glob("[0-9]*.json"))
    paths = every[args.start : args.start + args.requests]
    if not paths:
        parser.error(f"--start {args.start} is past the last invoice ({len(every) - 1})")
    texts = [page_text(GroundTruth.model_validate_json(p.read_text(encoding="utf-8"))) for p in paths]
    client = AsyncOpenAI(base_url=args.url, api_key=os.environ[args.key_env] if args.key_env else "unused")
    model = args.model or (await client.models.list()).data[0].id
    extra = NO_THINKING if args.no_schema else NO_THINKING | ENFORCED
    # Warm-up requests use the folder's last invoices, so they never put a measured invoice in the prefix cache.
    for p in every[-args.warmup :] if args.warmup else []:
        await send(client, model, page_text(GroundTruth.model_validate_json(p.read_text(encoding="utf-8"))), extra)
    metrics_url = args.metrics_url or args.url.removesuffix("/v1") + "/metrics"
    before = server_totals(metrics_url)
    print(
        f"model {model}, {len(texts)} requests from invoice {paths[0].stem}, concurrency {args.concurrency}, "
        f"schema {'off' if args.no_schema else 'enforced'}, after {args.warmup} warm-up\n"
    )

    results: list[Result | None] = [None] * len(texts)
    todo = list(range(len(texts)))

    async def worker() -> None:
        while todo:
            i = todo.pop(0)
            results[i] = r = await send(client, model, texts[i], extra)
            if len(texts) <= 10:
                print(
                    f"{paths[i].stem}: {r.prompt_tokens:>4} in, {r.output_tokens:>4} out, TTFT {r.ttft * 1000:7.1f} ms, "
                    f"TPOT {(r.tpot or 0) * 1000:5.1f} ms, E2E {r.e2e:5.2f} s"
                )

    began = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(args.concurrency)))
    wall = time.perf_counter() - began
    done = [r for r in results if r is not None]

    print(f"\n{'':<9}{'mean':>9}{'P50':>9}{'P90':>9}{'P99':>9}{'max':>9}")
    print(row("TTFT", [r.ttft for r in done], 1000, "ms"))
    print(row("TPOT", [t for r in done if (t := r.tpot) is not None], 1000, "ms"))
    print(row("ITL", [g for r in done for g in r.gaps], 1000, "ms"))
    print(row("E2E", [r.e2e for r in done], 1, "s"))
    out = sum(r.output_tokens for r in done)
    print(f"\nthroughput: {out / wall:.0f} output tokens/s, {len(done) / wall:.2f} requests/s over {wall:.1f} s")

    after = server_totals(metrics_url)
    n = after["TTFT_count"] - before["TTFT_count"]
    if n:
        means = {phase: (after[f"{phase}_sum"] - before[f"{phase}_sum"]) / n for phase in PHASES}
        print(
            f"server, mean per request over {n:.0f}: queue {means['queue'] * 1000:.1f} ms, "
            f"prefill {means['prefill'] * 1000:.1f} ms, decode {means['decode']:.2f} s, TTFT {means['TTFT'] * 1000:.1f} ms; "
            f"preemptions {after['preemptions'] - before['preemptions']:.0f}"
        )

    slos = [(args.slo_ttft, lambda r: r.ttft * 1000), (args.slo_tpot, lambda r: (r.tpot or 0) * 1000),
            (args.slo_e2e, lambda r: r.e2e)]  # fmt: skip
    if any(limit is not None for limit, _ in slos):
        good = sum(all(limit is None or value(r) <= limit for limit, value in slos) for r in done)
        print(
            f"goodput: {good}/{len(done)} requests met every SLO ({good / len(done):.0%}), "
            f"{good / wall:.2f} good requests/s"
        )


if __name__ == "__main__":
    asyncio.run(main())
