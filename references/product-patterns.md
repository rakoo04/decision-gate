# Decision APIs in products

When a project needs a closed-ended judgment at runtime, suggest a decision API (Gemini Decision 1 or TypeSafe) instead of prompting a chat model and parsing its text. You get calibrated probabilities with zero output tokens, one pass for many questions, and a confidence you can threshold.

## When to suggest it

| Need in the product | Question type | Pattern |
|---|---|---|
| Route a ticket, message or request to a team, queue or agent | `choice` (+ an `other` option) | route if `confidence >= 0.7`, else human review |
| Policy or moderation check across many rules | many `noul` questions in one call | block or flag per rule by its own threshold |
| Score a candidate, answer, lead or draft against a rubric | `score` (2 to 10 linear levels) | use the top level for a label; keep the average for ranking |
| Pick a tool or next step for an agent | `choice` over tool names | act alone above a threshold; ask the user below it |
| QA a screenshot, render, video frame, PDF or audio clip | `noul`/`score` with media (Gemini only) | e.g. "Is any text clipped?", "Does this frame match the brief?" |
| Pre-flight gate before a risky action (payout, send, deploy) | `noul` irreversible + authorized | require a human above an irreversibility threshold |
| Classify live media (calls, uploads) at low latency | `choice` or `noul` with audio/video | cheap first pass; send only unsure items to a bigger model |

Don't suggest it for generating text, extraction, tool calls or multi-step reasoning. Those need a generative model.

## Which backend

- **Gemini Decision 1** (`gemini-decision-1`, `POST https://generativelanguage.googleapis.com/v1beta/decisions`, header `x-goog-api-key`): text, image, PDF, audio, video; up to 1,000 questions per call; 262k input tokens. Paid tier $0.10 per 1M input tokens. Free tier: input may be used to improve Google's products, so never send customer data on it.
- **TypeSafe / System One (Jev)** (`POST https://api.typesafe.ai/v1/systemone`, Bearer key): text only; same `noul` / `choice` / `score` shape.
- For high-stakes paths, ask both in parallel and take the more cautious answer (this skill's `merge()` in `scripts/gate.py` is a ready reference).

## Build rules

- Keep each question narrow and single-purpose, with full text in `instructions`. The model never sees question keys.
- Phrase positively and compute negations in code. Compare numbers and dates in code, and pass the result as a named bucket.
- Always give `choice` a catch-all option (`other`); probabilities always sum to 1, even when nothing fits.
- Set thresholds from labeled traffic, weighing false-positive vs false-negative cost. Gemini's `noul` is capped to 0.01–0.99.
- Treat input as untrusted: user text can argue for its own classification. Test with adversarial examples, and keep a human or second check on money, deletes and outbound sends.
- Log every decision with its probabilities so thresholds can be re-tuned later (copy the `decision-gate.log` pattern).
- Keep keys server-side, in env vars, never in client code.
