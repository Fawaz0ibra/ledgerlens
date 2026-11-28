"""How many LedgerLens extraction requests fit in a KV-cache budget (lesson 2.1).

For each generated invoice it builds the request a text extractor would get (an instruction, the invoice JSON
schema and the page's text) and the answer it must write (the invoice as JSON), counts both with a real
tokenizer, and works out how many such requests fit in a given amount of KV cache: reserving each request's
maximum length up front, as contiguous allocation does, or in 16-token blocks, as PagedAttention does.

    uv run --group serving python tools/kv-budget/kv_budget.py data/release-0.3.0 --kv-gib 2

The budget is an assumption you pass in. What is really left for the cache on a given GPU, after the weights and
activations, is measured when vLLM starts (lesson 2.2).
"""

import argparse
import json
import math
import statistics
from html.parser import HTMLParser
from pathlib import Path

from huggingface_hub import hf_hub_download
from tokenizers import Tokenizer

from ledgerlens.contracts.invoice import Invoice
from ledgerlens_datagen.layout import GroundTruth
from ledgerlens_datagen.render import render_html

# Small open models with their config read from the Hub; their KV cost per token differs by architecture.
MODELS = ("Qwen/Qwen3-1.7B", "Qwen/Qwen3-4B", "microsoft/Phi-4-mini-instruct")
TOKENIZER = "Qwen/Qwen3-1.7B"  # the Qwen3 models share one tokenizer
BLOCK = 16  # vLLM's default KV block, in tokens
INSTRUCTION = (
    "Read the supplier invoice below, in Arabic and English, and return it as one JSON object that matches this "
    "schema. Copy every value as printed; write amounts as decimals with two places and dates as YYYY-MM-DD. "
    "Return only the JSON.\n\nSchema:\n"
)


class _PageText(HTMLParser):
    """The text a reader sees on the page: everything outside <style>, in reading order."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._in_style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._in_style = tag == "style"

    def handle_endtag(self, tag: str) -> None:
        self._in_style = False

    def handle_data(self, data: str) -> None:
        if not self._in_style and data.strip():
            self.parts.append(data.strip())


def page_text(truth: GroundTruth) -> str:
    parser = _PageText()
    parser.feed(render_html(truth))
    return "\n".join(parser.parts)


def kv_bytes_per_token(repo: str) -> int:
    """K and V, for every layer and KV head, at 2 bytes each (bf16): what one token adds to the cache."""
    config = json.loads(Path(hf_hub_download(repo, "config.json")).read_text(encoding="utf-8"))
    config = config.get("text_config", config)
    heads = config["num_attention_heads"]
    head_dim = config.get("head_dim") or config["hidden_size"] // heads
    return 2 * config["num_hidden_layers"] * config.get("num_key_value_heads", heads) * head_dim * 2


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="a folder written by ledgerlens-datagen --out")
    parser.add_argument("--kv-gib", type=float, default=2.0, help="KV cache to plan for, in GiB (default 2)")
    parser.add_argument("--max-len", type=int, default=8192, help="the length a contiguous allocator reserves")
    args = parser.parse_args()

    tokenizer = Tokenizer.from_file(hf_hub_download(TOKENIZER, "tokenizer.json"))
    schema = json.dumps(Invoice.model_json_schema(), separators=(",", ":"))
    fixed = len(tokenizer.encode(INSTRUCTION + schema).ids)
    prompts, answers, ar_chars, ar_tokens, en_chars, en_tokens = [], [], 0, 0, 0, 0
    for path in sorted(args.folder.glob("[0-9]*.json")):
        truth = GroundTruth.model_validate_json(path.read_text(encoding="utf-8"))
        prompts.append(fixed + len(tokenizer.encode(page_text(truth)).ids))
        answers.append(len(tokenizer.encode(truth.invoice.model_dump_json()).ids))
        # The same addresses, printed once in each language: what Arabic costs against English.
        for box in truth.layout.fields:
            if box.field.endswith("_address") and box.text:
                n = len(tokenizer.encode(box.text).ids)
                if box.lang == "ar":
                    ar_chars, ar_tokens = ar_chars + len(box.text), ar_tokens + n
                else:
                    en_chars, en_tokens = en_chars + len(box.text), en_tokens + n

    totals = sorted(p + a for p, a in zip(prompts, answers, strict=True))
    p95 = totals[math.ceil(0.95 * len(totals)) - 1]
    print(f"{len(totals)} invoices, tokenizer {TOKENIZER}")
    print(
        f"  prompt: {fixed} fixed (instruction + schema) + page text; mean {statistics.mean(prompts):.0f}, max {max(prompts)}"
    )
    print(f"  answer: mean {statistics.mean(answers):.0f}, max {max(answers)}")
    print(f"  prompt + answer: mean {statistics.mean(totals):.0f}, p95 {p95}, max {max(totals)}")
    print(f"  addresses: Arabic {ar_tokens / ar_chars:.2f} tokens per character, English {en_tokens / en_chars:.2f}")
    print(
        f"  blocks of {BLOCK}: mean {statistics.mean(math.ceil(t / BLOCK) for t in totals):.1f} per request; "
        f"unused slots in the last block {statistics.mean(math.ceil(t / BLOCK) * BLOCK - t for t in totals) / statistics.mean(totals):.1%} of what's used"
    )
    print(f"  reserving {args.max_len} per request wastes {1 - statistics.mean(totals) / args.max_len:.1%} of it")
    budget = args.kv_gib * 2**30
    print(f"\nRequests that fit in {args.kv_gib:g} GiB of KV cache (bf16):")
    print(
        f"  {'model':32} {'KiB/token':>9} {'reserve ' + str(args.max_len):>13} {'paged, p95':>11} {'paged, mean':>12}"
    )
    for repo in MODELS:
        per_token = kv_bytes_per_token(repo)
        reserved = budget // (args.max_len * per_token)
        paged_p95 = budget // (math.ceil(p95 / BLOCK) * BLOCK * per_token)
        paged_mean = budget // (statistics.mean(math.ceil(t / BLOCK) for t in totals) * BLOCK * per_token)
        print(f"  {repo:32} {per_token / 1024:>9.0f} {reserved:>13.0f} {paged_p95:>11.0f} {paged_mean:>12.0f}")


if __name__ == "__main__":
    main()
