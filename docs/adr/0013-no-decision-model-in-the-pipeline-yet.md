# 0013. No decision model in the pipeline yet

- **Status:** Accepted
- **Date:** 2026-12-12

## Context

The plan put a self-hosted System-1 decision model (Laya: an encoder that scores fixed answers to a typed question
in one pass, without generating text) into LedgerLens for routing and guardrails. Lesson 2.6 measured it zero-shot
on our invoices before wiring it in, on two tasks with answers known from the generator's ground truth:

- **flag:** the page's text, "does this invoice contain a mistake?" (yes/no), on 146 anomalous and 146 clean invoices.
- **kind:** an evidence note (the finding our checks would write, in English or Arabic), "which of the 7 anomaly
  types is this?".

Every decision LedgerLens makes today is about amounts, prices, quantities and whether two invoices match. Our
synthetic invoices carry no free text written by a person.

## Decision

No decision model in the LedgerLens pipeline for now. Amount checks and duplicate detection stay in code, which is
exact. The interface (choice, score, yes/no probability) and the Laya adapter live only in `tools/decision-eval/`.

## Rejected options

- **Laya zero-shot as an invoice flagger:** accuracy 0.497–0.510 on all three checkpoints, the same as guessing. An
  encoder doesn't do arithmetic. In a hand test it gave a correct and a wrong invoice the same answer (0.90 vs 0.90).
- **A model to tell exact from near duplicates:** that is an exact comparison of two invoice numbers. With the
  comparison done in code and written into the note ("with the same / a different invoice number"), the
  multilingual checkpoint still got 0/73 near duplicates right in English, at 0.92 mean confidence.
- **Laya to name the anomaly type from a finding:** it works (0.849 English, 0.637 Arabic, multilingual), but our
  code already knows which check fired, so it adds nothing today.
- **Fastino GLiDE (0.8B/2B fit in 8 GB):** not measured. It wouldn't change the two results above, which are tasks
  for code; it is a candidate if a meaning question appears.

## Measurements

Zero-shot, laya 0.6.0, repo `convaiinnovations/laya` at commit ed6524f, RTX 3060 Ti 8 GB, release-0.3.0 (seed
20261122, 2,000 invoices, 146 anomalous), branch on top of 29c0d5f, 2026-12-11. Random is 0.500 (flag) and 0.143
(kind); always answering the most common type scores 0.205.

| Checkpoint | flag acc | flag ECE | kind en | kind ar | p50 / p95 ms per question | flag pages cut |
|---|---|---|---|---|---|---|
| english (421M, 512 tokens) | 0.497 | 0.291 | 0.644 | 0.308 | 39–46 / 89–108 | 292 of 292 |
| multilingual (322M, 1,024) | 0.500 | 0.499 (mean conf 0.999) | **0.849** | **0.637** | 37–39 / 63–90 | 0 |
| typed-decisions (421M) | 0.510 | 0.048 (mean conf 0.555) | 0.692 | 0.342 | 42–59 / 82–101 | 0 |

- `duplicate_near` was 0/21 on all three checkpoints in English (called `duplicate_exact`).
- After the note fix, on a fresh set (seed 7, 300 invoices, half duplicates), multilingual got: exact 79/79,
  near 0/73 in English; exact 77/79, near 30/73 in Arabic. The Arabic "before" wasn't measured on the same set,
  so the change there can't be credited to the fix.
- typed-decisions (fine-tuned by its authors on invoice workflows, among others) lost to multilingual: someone
  else's invoice decisions didn't transfer to ours.
- ECE (expected calibration error) compares stated confidence with the share actually right; 0 is perfect. A low
  ECE with chance accuracy (typed-decisions on flag) means honest, not useful.

## Consequences

- The pipeline has one fewer model to serve, pin and monitor. No PyTorch outside `uv run --group decisions`.
- Rule for later: a question goes to a model only if code can't answer it exactly. Arithmetic and exact matches
  never do.
- Lesson 3.7 still fine-tunes a small decision model as hands-on practice (on our data or another dataset), but
  doesn't add it to LedgerLens.

## Revisit when

Module 5 brings a decision about meaning over free text that code can't make, such as instructions hidden in
an invoice's text, or routing a case between agents. Then measure Laya, GLiDE and the hosted LLM on that task;
a model that is adopted gets a superseding ADR.
