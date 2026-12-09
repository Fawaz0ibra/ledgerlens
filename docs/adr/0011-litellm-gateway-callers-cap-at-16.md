# 0011. Call every model through a LiteLLM gateway; callers keep their own cap of 16

- **Status:** Accepted
- **Date:** 2026-12-09

## Context

LedgerLens calls three models: the self-hosted extractor on vLLM (ADR 0010) and two hosted ones, OpenAI and Claude.
Without a gateway, every caller would hold provider keys, speak each API, and track its own spend and fallbacks.
ADR 0010 also asked for a cap of 16 requests in flight at vLLM, with "the gateway queuing the rest".

Extraction is bulk and asynchronous, and the goal is to run most requests on the local GPU, which costs nothing per
token.

## Decision

- **Gateway:** LiteLLM proxy v1.108.23 (`compose.gateway.yaml`). The image is pinned by digest and its signature was
  checked with cosign against BerriAI's release workflow. Postgres stores keys and spend. The gateway listens on
  127.0.0.1:4000 only.
- **Names, not models:** callers ask for `extractor`, `openai-luna` or `claude-haiku` (`gateway/litellm.yaml`).
  Settings that belong to one provider live in the gateway, not in callers. Example: the extractor's
  `chat_template_kwargs` (thinking off), which OpenAI and Anthropic reject with a 400.
- **Keys:** each caller gets a virtual key limited to its models and given a budget. The master key is for admin
  only.
- **Concurrency (option c):** each caller keeps **at most 16 extractions in flight** and queues the rest itself.
  The gateway's `max_parallel_requests: 16` stays on the extractor as a safety net. Over it, the gateway answers
  429 at once.
- **Fallbacks:** `extractor → claude-haiku → openai-luna`, Haiku first because it was cheaper per call. They are
  meant for vLLM being **down**, not busy. They do **not** work yet for extraction requests (see Measurements), so
  nothing relies on them until lesson 3.4.

## Rejected options

- **Gateway queues the overflow (as ADR 0010 assumed):** this LiteLLM version has no wait queue. Over the cap it
  answers 429 and does not hold the request (docs.litellm.ai/docs/routing, read 2026-12-09).
- **(a) Overflow to a hosted model:** a bulk burst overflows all the time. A 1,000-invoice burst would send about
  984 requests to a paid model (≈ $0.40 at the estimated $0.0004 each; per-extraction cost estimated, not measured)
  while the free GPU is merely busy. Hosted extraction accuracy is also unmeasured.
- **(b) 429 back to callers, who retry:** free, but every caller needs retry and backoff logic, and requests bounce
  off the gateway instead of waiting. For a bulk job, sending 16 at a time is simpler.
- **No gateway (each caller uses each SDK):** keys, budgets, fallbacks and three APIs would be spread over every
  caller.
- **Image tag `latest` or an unpinned version:** LiteLLM's v1.107.0 images and package were replaced by malware for
  about two hours on 2026-10-21.
- **Other gateways:** not measured. LiteLLM is open source, OpenAI-compatible and widely used.

## Measurements

data/release-0.3.0, real extraction requests from `tools/serving-bench/bench.py` (schema enforced, temperature 0,
one warm-up). RTX 3060 Ti 8 GB, WSL2, vLLM 0.34.0 with Qwen3-1.7B as in ADR 0010, LiteLLM v1.108.23. Branch
lesson-2-4, 2026-12-05 to 2026-12-09.

**Gateway overhead,** concurrency 1, 20 requests each, different invoices so neither run hits the other's prefix
cache. The client's TTFT minus vLLM's own TTFT is the time spent outside vLLM.

| Path | TTFT mean (client / server) | Outside vLLM | TPOT mean | Throughput |
|---|---|---|---|---|
| Direct to vLLM | 113.8 / 109.1 ms | 4.7 ms | 10.7 ms | 91 tok/s |
| Through the gateway | 132.0 / 110.8 ms | 21.2 ms | 10.7 ms | 90 tok/s |

The gateway adds **16.5 ms to TTFT**: 0.4% of a 4.5 s extraction, and 8% of a chatbot's 200 ms TTFT budget. Nothing
changes once tokens stream.

**24 in flight through the gateway, no cap,** 72 requests: 604 tok/s and 1.50 req/s. TTFT P50 5,636 ms, E2E P99 23.2
s, all within 30 s. vLLM queue 3,753 ms mean, 30 preemptions. A second run gave 585 tok/s, E2E P99 22.3 s, queue
5,583 ms and 33 preemptions.

**Cap of 16 at 24 in flight:** the first request over the cap got 429 `all max_parallel_requests slots in use`
immediately. Both fallbacks then failed inside the gateway, before any provider call: LiteLLM rejects
`temperature=0` for claude-haiku-5-5. A plain "Name three colours" request had fallen back fine with vLLM stopped.

**Budgets:** a key with a $0.00003 budget made two calls and was refused on the third. It ended at $0.0000353,
because the check runs before a call and the cost is known only after. Spend reached Postgres a few seconds after
the gateway's in-memory total.

**Hosted cost of one tiny call** ("Name three colours", the same price per token for both): openai-luna $0.0000214,
of which 25 of 41 output tokens were hidden reasoning; claude-haiku $0.0000068.

## Consequences

- This replaces ADR 0010's "the gateway queues the rest": the queue lives in each caller.
- Fallbacks fire on 429 too. A caller that breaks its cap of 16 would send its overflow to a paid model once the
  fallbacks work. Each caller's budget limits the cost, and the provider-side $5 limits are the hard stop.
- Fallbacks must be tested with real extraction requests. Making them work means dropping or translating
  `temperature`, the schema and vLLM-only settings for hosted models. That happens in lesson 3.4, alongside
  measuring hosted extraction accuracy.
- A gateway budget can overshoot by whatever is in flight when it is crossed. It catches a runaway caller but is
  not a hard cap.
- Changes to `gateway/litellm.yaml` take effect only after restarting the gateway.

## Revisit when

- Lesson 3.4 measures hosted extraction accuracy and cost per invoice (decide whether fallbacks carry extraction).
- The gateway runs more than one worker or pod (Module 7). The cap is counted per process, so it multiplies.
- A LiteLLM release adds a wait queue, or the extractor's capacity changes (ADR 0010's own triggers).
