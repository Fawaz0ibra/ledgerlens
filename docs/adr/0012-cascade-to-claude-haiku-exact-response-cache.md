# 0012. Route extraction as a cascade (local, then Claude Haiku, then a person); cache exact answers at the gateway

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

Every extraction goes through the gateway (ADR 0011) to the self-hosted extractor, which costs nothing per token.
Hosted models cost money but may read better. LedgerLens needs a rule for which model reads which invoice, and a way
not to pay twice for the same work. It already has a trusted judge of an answer: the Invoice contract and
`check_invoice`'s arithmetic (lesson 1.1), which see quantities, prices, rates and totals, but not names or dates.

## Decision

- **Routing: a cascade (option b).** Every invoice goes to `extractor` first. If the answer is not JSON, breaks the
  contract or fails `check_invoice`, it goes to `claude-haiku`. If Haiku's answer fails too, the invoice goes to a
  person with both answers. Callers keep 16 local and 4 hosted requests in flight (`tools/cascade/cascade.py`).
- **The local prompt says which line amount is `line_total`** (`net-lines`): the amount before VAT, not the VAT or
  the amount with VAT that the page also prints.
- **Gateway response cache on:** `cache: true`, `type: local`, `ttl: 3600` in `gateway/litellm.yaml`, with
  `enable_caching_on_provider_specific_optional_params: True`, so vLLM-only settings are part of the key. It saves
  repeated work (retries, re-runs, invoices sent twice byte for byte). Nothing is ever *detected* through it.

## Rejected options

- **(a) Local only, failures to a person:** free, but 136 of 200 invoices (68%) would reach a person.
- **(c) Haiku for everything:** about $0.98 per 1,000 against $0.67, and buys nothing on amounts for the invoices
  the local model kept (the checks caught every local amount error). Every invoice would also leave the machine.
  Its accuracy on names and dates is unmeasured.
- **Pre-routing (choosing the model from the request before calling):** no feature of an invoice is known to predict
  a misread. Not measured.
- **Semantic cache (answering from a *similar* earlier request):** two invoices from one supplier differ only in
  their numbers, so they look alike, and a hit would return the other invoice's amounts. Not measured; rejected on
  that reasoning.
- **Gateway cache keyed on standard OpenAI parameters only (LiteLLM's default):** measured to return a stale answer
  to a request with a different vLLM setting.
- **Redis for the cache now:** one gateway process, a lab, and restarts are rare. See Revisit.

## Measurements

data/release-0.3.0 (generator commit 68380c7). RTX 3060 Ti 8 GB, WSL2, vLLM 0.34.0 with Qwen3-1.7B (ADR 0010),
LiteLLM v1.108.23, Claude Haiku 5.5 through the gateway. Branch lesson-2.5-routing-caching, 2026-12-10.

**Caches** (`tools/cache-probe/probe.py`, one ~1,400–1,550-token extraction request and five variants):

| Request | Gateway cache off | Gateway cache on, default key | + provider-specific params in key |
|---|---|---|---|
| same again | 3,358 ms, vLLM found 1,344 of 1,398 tokens | **41 ms**, vLLM not called | 22 ms, hit |
| `max_tokens` changed | miss | miss | miss |
| vLLM-only `repetition_penalty` added (answer differs) | miss | **13 ms hit: the old answer** | miss, 5,472 ms |
| one space added | miss, found 1,344 | miss | miss |
| another invoice | miss, found 704 (the shared instruction) | miss | miss |

vLLM's prefix cache works in **64-token blocks** on this server (1,344 = 21 × 64; 704 = 11 × 64), not the
documented default of 16. It saves prefill only (~100 ms of a 3–5 s request; decode is the rest). A gateway restart
emptied the `local` cache; vLLM kept its prefix cache.

**Cascade** (`tools/cascade/cascade.py`, invoices 200–599, 200 per run). Precision: of the escalated answers, how
many had a wrong amount. Recall: of the answers with a wrong amount, how many were escalated.

| Run | Escalated | Precision / recall (amounts) | Main reasons |
|---|---|---|---|
| copy-rate, 200–399 | 162 (81%) | 99% / 100% | VAT total 158, subtotal 142, line total 140 |
| copy-rate, 400–599 | 152 (76%) | 99% / 100% | VAT total 144, line total 138, subtotal 131, VAT rate 24 |
| net-lines, 400–599 | 136 (68%) | 98% / 100% | VAT total 129, VAT rate 93, line total 68, subtotal 59 |

The copy-rate extractor copied each line's amount *with* VAT into `line_total` (found on invoices 200–204, ×1.15),
which fails three checks at once. `net-lines` halved those errors but made the model write the rate as "0.15%" more
often (24 → 93). Only 3–7 of 200 local answers had every field right.

**Escalating net-lines failures to Claude Haiku 5.5** (no temperature, no schema enforcement): 136 calls, **$0.1337**
($0.00098 each; the estimate was $0.0005–0.0007). Haiku had all amounts right on 124 of 136 and fixed 121. The cascade ended
with **186 of 200** invoices with every amount right (local alone 67) and 14 for a person, 3 of them invoices wrong
on purpose (`vat_wrong` 2, `total_inflated` 1). Cost per 1,000 invoices: **$0.67**; Haiku for everything about
$0.98 (scaled from the escalated invoices). Prompt tokens billed as cached: 0 (no `cache_control` sent).

## Consequences

- The cascade saves only 32% against Haiku for everything, because the local model fails 68% of the time. At a 10%
  escalation rate it would cost about $0.10 per 1,000. Lowering that rate is Module 3's job (fine-tuning), not
  prompting: one prompt sentence fixed one error and caused another.
- Invoices that are wrong on purpose fail with both readers and reach a person, which is the intended path.
- The checks see amounts only. Wrong names, dates and VAT numbers pass through unescalated (recall for any wrong
  field: 70%).
- A cache hit returns the stored answer for up to an hour, including a wrong one. A re-extraction must change the
  request or skip the cache.
- About 740 tokens of every request are the same instruction and schema, above Haiku 5.5's 512-token caching minimum,
  but nothing is cached at Anthropic yet.

## Revisit when

- Module 3 changes the local extractor's escalation rate, or lesson 3.4 measures hosted accuracy on every field.
- Hosted cost matters: add `cache_control` for the shared prefix and measure the saving.
- The gateway runs more than one worker or must keep answers across restarts: move the cache to Redis.
