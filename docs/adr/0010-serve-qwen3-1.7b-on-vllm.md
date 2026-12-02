# 0010. Serve the extractor as Qwen3-1.7B on vLLM, capped at 16 requests in flight

- **Status:** Accepted
- **Date:** 2026-12-02

## Context

LedgerLens needs a self-hosted model that turns an invoice's text into the Invoice JSON. Module 3 fine-tunes it
with LoRA, and Module 2's gateway puts it behind one API with hosted fallbacks. The local GPU is an RTX 3060 Ti with
8 GB, of which Windows keeps about 1.1 GB.

Extraction is **asynchronous**: invoices arrive in bulk, wait in a queue and are extracted once; a person only
sees them later, at approval. Nobody watches tokens stream, so throughput matters more than the speed of one
request, within a deadline per request.

## Decision

- **Engine:** vLLM 0.34.0, image pinned by digest, OpenAI-compatible, started from `compose.vllm.yaml`.
- **Model:** Qwen3-1.7B in BF16 at revision 70d244c, `--max-model-len 4096`, thinking off, temperature 0. The
  schema is enforced with structured outputs; the model copies VAT rates as printed and code converts them
  (lesson 2.2's copy-rate setup).
- **Operating point:** at most **16 requests in flight** at the server. More wait in the caller's queue (the
  gateway's, from lesson 2.4), not inside vLLM.
- **SLO:** an extraction finishes in **30 s or less** (end to end), for at least 99% of requests. Worst case at
  the cap: about 7 s of queueing plus 1,024 output tokens at 21.3 ms each ≈ 29 s.

## Rejected options

- **Qwen3-4B or Phi-4-mini in BF16:** 4.0 B and 3.8 B parameters are about 7.5 and 7.2 GiB of weights, more than the
  6.9 GiB free; neither loads. Not measured. A 4-bit quantised version would fit (see "Revisit when").
- **llama.cpp or Ollama:** built for one local user and GGUF quantisation; their batching of many concurrent
  requests is weaker, and concurrency is the whole workload. Not measured.
- **SGLang:** comparable design (shared prefix caching, structured outputs); not measured here. vLLM was chosen
  for the course and the wider tooling (LoRA serving for Module 3, Prometheus metrics, `vllm bench serve`).
- **Concurrency 8, the peak of goodput under a 10 s limit:** 10 s was the right limit for someone waiting on one
  invoice. For async extraction it costs 17% of the throughput at 16 for no user-visible gain.
- **No cap:** above 12 in flight the KV cache is full and vLLM pauses requests and recomputes them later (28
  preemptions in 64 requests at 16); queueing inside the server also makes each request's time unbounded.

## Measurements

`tools/serving-bench/bench.py`, streaming real extraction requests from data/release-0.3.0 (the v0.3.0 release
data), each invoice sent once per level, after one warm-up request. RTX 3060 Ti 8 GB, Windows 11, WSL2, driver
621.01, vLLM 0.34.0, Qwen3-1.7B 70d244c; KV cache 12,800 tokens. 2026-11-30 to 2026-12-02, branch lesson-2-3.
Definitions as `vllm bench serve`: TPOT = (E2E − TTFT) / (output tokens − 1), so it leaves out the first token.

| Concurrency | Requests | Throughput | TTFT P50 / P99 | TPOT mean | E2E P50 / P99 / max | Preemptions | Within 10 s | Within 30 s |
|---|---|---|---|---|---|---|---|---|
| 1 | 32 | 92 tok/s, 0.23 req/s | 124 / 212 ms | 10.6 ms | 4.0 / 7.1 / 7.1 s | 0 | 100% | 100% |
| 4 | 64 | 294 tok/s, 0.73 req/s | 125 / 355 ms | 12.8 ms | 5.0 / 8.4 / 8.4 s | 0 | 100% | 100% |
| 8 | 64 | 444 tok/s, 1.08 req/s | 141 / 744 ms | 16.7 ms | 6.7 / 10.7 / 10.7 s | 0 | 88% | 100% |
| 12 | 64 | 508 tok/s, 1.20 req/s | 251 / 2,213 ms | 20.6 ms | 8.8 / 14.9 / 15.0 s | 23 | 67% | 100% |
| **16** | 64 | **531 tok/s, 1.30 req/s** | 2,216 / 7,027 ms | 21.3 ms | 10.7 / 17.8 / 20.0 s | 28 | 41% | **100%** |

- **Capacity at the cap:** 1.30 requests/s, about **4,680 invoices an hour**.
- **Where the time goes,** server side, one request at a time: queue 0.6 ms, prefill 98 ms (about 700 new tokens
  after the cached 740-token prefix, ≈ 24 TFLOPS, 70% of the card's BF16 peak), decode 10.6 ms per token.
- **KV cache:** 12–14 requests ran at once with the cache 95–99% full. The shared prefix is stored once, so more
  fit than the 7 that full-length copies would allow.
- **Cold start:** the first request after 15 s or more of idle took 120–290 ms longer (the GPU leaves a low-power
  state; cause inferred, not measured).
- **Shared GPU:** with a game and NVIDIA Broadcast running, TPOT was 26 ms instead of 10.6.
- **Accuracy** (lesson 2.2, 100 invoices, copy-rate): 100/100 pass the contract, 83.5% of fields right.

## Consequences

- The gateway (lesson 2.4) must cap this backend at 16 concurrent requests and queue the rest. Until then, callers
  cap themselves.
- Benchmarks run on a GPU with nothing else on it, after a warm-up request, and report P50 and P99, not the mean.
- 83.5% field accuracy is the baseline that Module 3's fine-tuning has to beat.
- vLLM gives all the GPU memory it finds free to its KV cache, so a second model on this card (Laya, lesson 2.6)
  needs vLLM's share limited first, and the capacity above re-measured.

## Revisit when

- Module 3's LoRA adapter is served (re-measure: adapters add work to every step).
- A 4-bit quantised 4B model fits and beats 83.5% field accuracy.
- A different GPU (Module 7's cloud cluster), or a vLLM upgrade.
- The Module 9 load test misses 99% within 30 s, or answers grow past about 1,000 tokens.
