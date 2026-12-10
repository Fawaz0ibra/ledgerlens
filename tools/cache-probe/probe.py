"""Send one extraction request through the gateway in several variants and show which cache answered (lesson 2.5).

Two caches can answer a LedgerLens extraction before any new work is done:
    gateway response cache  LiteLLM stores whole answers under a hash of the request; a hit never reaches a model
    vLLM prefix cache       vLLM keeps the KV cache of prompt beginnings it has seen; a hit skips prefill for them

Each request below differs from the first in one way. For each it prints the time, whether the gateway answered from
its cache (LiteLLM adds an x-litellm-cache-key header to a cached answer), and how many prompt tokens vLLM looked up
in its prefix cache and found there (from /metrics; 0 looked up means vLLM never saw the request).

    uv run --group serving python tools/cache-probe/probe.py data/release-0.3.0 --key-env MK

Run it once with the gateway's response cache off and once with it on; a fresh --index gives answers that nothing
has cached yet.
"""

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from openai import OpenAI

from ledgerlens_datagen.layout import GroundTruth

# The request is the one bench.py sends: extract.py's copy-rate setup.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "serving-bench"))
from bench import ENFORCED, PROMPT, page_text


def prefix_cache_tokens(metrics_url: str) -> tuple[float, float]:
    """vLLM's running totals of prompt tokens looked up in its prefix cache, and of those found there."""
    with urllib.request.urlopen(metrics_url) as response:
        text = response.read().decode()
    queried = hit = 0.0
    for line in text.splitlines():
        if line.startswith("vllm:prefix_cache_queries_total{"):
            queried += float(line.rsplit(" ", 1)[1])
        elif line.startswith("vllm:prefix_cache_hits_total{"):
            hit += float(line.rsplit(" ", 1)[1])
    return queried, hit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="a folder written by ledgerlens-datagen --out")
    parser.add_argument("--index", type=int, default=0, help="the invoice to use; the next is the 'other' one")
    parser.add_argument("--url", default="http://localhost:4000/v1", help="the gateway's base URL")
    parser.add_argument("--key-env", required=True, help="the environment variable holding a gateway key")
    parser.add_argument("--model", default="extractor", help="the gateway model name (default extractor)")
    parser.add_argument("--metrics-url", default="http://localhost:8000/metrics", help="vLLM's /metrics")
    args = parser.parse_args()

    client = OpenAI(base_url=args.url, api_key=os.environ[args.key_env])
    paths = sorted(args.folder.glob("[0-9]*.json"))[args.index : args.index + 2]
    first, other = (page_text(GroundTruth.model_validate_json(p.read_text(encoding="utf-8"))) for p in paths)

    # (label, page text, changes to the request). Each differs from "first" in one way.
    variants: list[tuple[str, str, dict[str, Any]]] = [
        ("first", first, {}),
        ("same again", first, {}),
        ("max_tokens 1000", first, {"max_tokens": 1000}),  # a standard OpenAI parameter
        ("repetition_penalty", first, {"extra_body": ENFORCED | {"repetition_penalty": 1.3}}),  # vLLM-only
        ("one space added", first + " ", {}),
        ("other invoice", other, {}),
    ]
    answers: list[str] = []
    print(f"{'request':<20}{'ms':>8}  {'gateway cache':<14}{'vLLM looked up':>15}{'found':>8}  same answer as first")
    for label, text, changes in variants:
        request: dict[str, Any] = {
            "model": args.model,
            "messages": [{"role": "user", "content": f"{PROMPT}\n\nInvoice:\n{text}"}],
            "max_tokens": 1024,
            "temperature": 0,
            "extra_body": ENFORCED,
        } | changes
        queried_before, hit_before = prefix_cache_tokens(args.metrics_url)
        start = time.perf_counter()
        raw = client.chat.completions.with_raw_response.create(**request)
        ms = (time.perf_counter() - start) * 1000
        response = raw.parse()
        time.sleep(0.5)  # give vLLM a moment to publish the request's counters
        queried_after, hit_after = prefix_cache_tokens(args.metrics_url)
        answer = response.choices[0].message.content or ""
        answers.append(answer)
        cached = "hit" if raw.headers.get("x-litellm-cache-key") else "miss"
        print(
            f"{label:<20}{ms:>8.0f}  {cached:<14}{queried_after - queried_before:>15.0f}"
            f"{hit_after - hit_before:>8.0f}  {answer == answers[0]}"
        )
    print(f"\nfirst answer starts: {json.dumps(answers[0][:80])}")


if __name__ == "__main__":
    main()
