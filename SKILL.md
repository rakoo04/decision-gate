---
name: decision-gate
description: "Run a quick calibrated judgment before making any decision — choosing between approaches, picking a tool or file to change, taking an irreversible or outward-facing action (delete, send, publish, deploy, spend, overwrite), or acting on ambiguous instructions. Use it whenever you are about to commit to a path and are not certain, or when the cost of being wrong is high. Uses TypeSafe (System One / Jev) and Google's multimodal Gemini Decision 1 for probabilities and confidence, with a manual checklist fallback. Also use it when the decision depends on something visual or audible: judging a screenshot, rendered UI, video frame, PDF or audio clip before shipping or showing it. Works in Claude Code, Cowork, claude.ai and the Agent SDK."
---

# Decision Gate

Answer says *what*; confidence says *whether to act*. Before committing to a decision, get a calibrated judgment, then act in proportion to the risk.

## When to run

Run before: choosing between 2+ plausible approaches; any delete/send/publish/deploy/spend/overwrite; acting on an instruction you had to interpret; anything outside what the user literally asked. Skip for trivial, reversible, unambiguous steps (reading a file, running a test).

## Procedure

**Spend the gate's tokens, not yours.** The point of this skill is to replace Claude's own deliberation. Do not reason through the options before calling the gate: name them in one line each, call it, and act on the answer. On PROCEED, act at once and don't re-argue the choice in thinking or prose; one line saying what you picked is enough. Batch: if a task has several independent choices, make one call per choice in a single Bash command rather than deliberating over each.

1. **Frame it.** Keep it to about 3 lines. Write `state` (situation + the user's request in their words + relevant constraints) and the candidate options (2–255, each with a one-line meaning). Always include "do nothing / ask the user" as an option when it is plausible.
2. **Judge it.** With `TYPESAFE_API_KEY` and/or `GEMINI_API_KEY` set (exported, or in `~/.config/decision-gate/.env`, mode 600; the old `<skill-dir>/.env` still works but a sync can wipe it), run:
   ```bash
   python3 <skill-dir>/scripts/gate.py --state "..." \
     --option "a=first approach" --option "b=second approach" [--stakes high] \
     [--media screenshot.png --media https://host/clip.mp4]
   ```
   It asks three yes/no questions (irreversible? missing info? explicitly authorized?) plus a choice over your options, and returns a verdict. Output is one compact JSON line (`verdict`, `pick`, `confidence`, `irreversible`, `notes`, `log_id`), about 40 tokens. Only add `--full` (about 3x larger) when you need every backend's raw answer. Routing is automatic:
   - **`--media` given** (image, PDF, audio, video; local file or HTTPS URL) → Gemini Decision 1, the only backend that can see it. Use this when the right call depends on what a file looks or sounds like: "is this render ready to show?", "does this screenshot match the spec?", "which of these two mockups fits the brief?". If Gemini is down, TypeSafe judges the text alone and a PROCEED becomes CONFIRM.
   - **text, low stakes** → TypeSafe; Gemini takes over if TypeSafe is down.
   - **text, `--stakes high`** → both in parallel, worst case per signal wins; if they pick different options, the verdict is ESCALATE.
   - Force one with `--provider typesafe|gemini|both`. Images and video default to `--resolution low` (cheapest); raise it when fine detail matters.
3. **Obey the verdict.**
   | Verdict | Meaning | Do |
   |---|---|---|
   | PROCEED | reversible or high confidence | act; state the choice and why in one line |
   | CONFIRM | the winning option is "ask the user", or irreversible/high-stakes without confidence > 0.85 | ask the user to confirm the specific action first |
   | ESCALATE | a real choice with confidence < 0.6 (or the backends disagree), or irreversible/high-stakes and clearly outside the request (in-scope < 0.3) or missing key info (≥ 0.7) | do not act; ask a focused question |
   | UNAVAILABLE | no key / API error | use the manual checklist below |
4. **Never override ESCALATE/CONFIRM silently.** If you disagree with the gate, say so to the user and let them decide.

## Manual checklist (fallback, or when no key)

Answer each honestly: (a) Did the user ask for this specific action? (b) Can it be undone? (c) Does it touch anything outside the local workspace or other people? (d) Is a fact missing that would change the choice? (e) If I had to bet, is one option clearly better than the rest (~85%+ for risky, ~60%+ for benign)? Any "no" on (a), yes on (d), or unsure on (e) → ask. Yes on (c) or no on (b) → confirm first.

## Notes

- The API is `POST https://api.typesafe.ai/v1/systemone` with `Authorization: Bearer $TYPESAFE_API_KEY`; three question types: `noul` (yes/no probability), `choice` (probabilities + confidence), `score` (ordered levels). Full docs: https://docs.typesafe.ai/llms.txt
- Confidence is separate from probability: a 0.9 probability with low confidence is still a reason to ask.
- Gemini Decision 1: `POST https://generativelanguage.googleapis.com/v1beta/decisions`, header `x-goog-api-key`, model `gemini-decision-1`. Same question types, but noul criteria are `true_description`/`false_description` (gate.py converts). Its `confidence` is P(top answer), so it runs a little higher than TypeSafe's; watch the log before tightening thresholds. Inline files up to 50 MB here, HTTPS URLs up to 15 MB; no YouTube or gs:// links. Free tier: input is free but Google may use it to improve products, so never attach private screenshots or documents on the free tier; paid tier is $0.10 per 1M input tokens.
- Keep `state` free of secrets; it is sent to an external service. Do not send credentials or private data — summarize instead. The same applies to `--media` files.
- For custom questions use `gate.py --spec question.json` with `{"state": ..., "questions": {...}}`.
- Thresholds (0.6 floor, 0.85 high-stakes) come from TypeSafe's confidence-gated routing pattern; tune the constants at the top of `scripts/gate.py`. Retuned 2026-11-15: scope and missing-info only block irreversible or high-stakes actions (`AUTH_LOW` 0.3, `MISS_HIGH` 0.7); on reversible work they come back as PROCEED notes to state out loud. Replaying the log, manual-call escalations fell from 80% to 12%.
- The official TypeSafe skill (`claude plugin marketplace add typesafe-ai/skills`) teaches building TypeSafe into products; this skill uses it for the agent's own decisions.
- Every gate call is logged to `~/.claude/decision-gate.log` (redacted, one JSON line each). After you act on a CONFIRM/ESCALATE prompt, tag it: `python3 <skill-dir>/scripts/gatelog.py tag saved|noise [--rework TOKENS]` (saved = stopped a mistake, noise = unnecessary; `--rework` is a rough guess of the Claude tokens the mistake would have cost to notice and undo, e.g. 5k small edit, 30k bad rewrite, 100k+ wrong deploy or delete). `gatelog.py summary` shows rates and Claude tokens spent vs saved; `gatelog.py recent` lists entries. Each call logs its own Claude-context cost (`ctx_tokens`).
- The PreToolUse hook (`scripts/hook.py`) only prompts when the gate is not PROCEED **and** the action looks irreversible (P>=0.4, or a destructive command like `rm -rf`, `git push --force`, `sudo`). Everything else is logged as "allowed". Writes under the folders in `EXEMPT_DIRS` (and any path listed in `<skill-dir>/exempt.txt`, one per line) skip the gate. Hook calls use `--stakes low --provider typesafe` (high only for destructive commands) and send one recent user message (250 chars), never Gemini. It also skips read-only `gh api` calls, deletes limited to temp or scratchpad folders, and plain runs of this skill's own scripts (pipes only into head, tail, grep, jq or wc). The log is created with mode 600.
- **Using decision APIs inside products** (routing, moderation, rubric scoring, media QA, tool selection): see `references/product-patterns.md`.
