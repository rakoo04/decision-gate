# decision-gate

A Claude Code skill that stops your AI coding agent from deleting your data, pushing a broken release or running up a bill without checking with you first.

Before a risky step, your agent asks a separate AI for a second opinion. If that check isn't confident the step is safe and is what you asked for, the agent pauses and asks you.

![A real run: the agent was about to rm -rf four paths, one of them tracked in git; the gate said ESCALATE and picked "ask the user"](assets/gate-run.png)

*A real run, 9 Dec 2026. The agent was about to delete four paths, one of them tracked in git. The gate wasn't sure enough to pick, so it asked.*

## Install

```bash
npx skills add rakoo04/decision-gate -g -a claude-code
```

Or copy this folder to `~/.claude/skills/decision-gate`. Then put your key(s) in `~/.config/decision-gate/.env` (one `NAME=value` per line, `chmod 600`); see "What it costs" below.

Optional, the hook that runs the gate automatically on risky tool calls. Add to `~/.claude/settings.json`:

```json
{
  "hooks": {
    "PreToolUse": [{
      "matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit",
      "hooks": [{ "type": "command",
                  "command": "python3 \"$HOME/.claude/skills/decision-gate/scripts/hook.py\"",
                  "timeout": 45 }]
    }]
  }
}
```

The hook only interrupts when the verdict isn't PROCEED **and** the action looks irreversible. Any error fails open, so it can't wedge a session.

## How it works

Agents sound equally confident whether they are right or guessing. decision-gate asks a separate decision model three yes/no questions (is this irreversible? is information missing? did the user actually ask for it?) plus a choice over the options, then turns the probabilities and their confidence into one verdict: **PROCEED**, **CONFIRM** (ask the person first) or **ESCALATE** (don't act, ask a focused question).

## Why a separate judge

Two ideas behind it:

- **The maker shouldn't grade its own work.** Once an agent's own confidence is the measure, it stops measuring anything (Goodhart's law; Strathern, 1997). An independent model that only answers closed questions is a cheap second opinion.
- **Confidence and probability are different things.** A 0.9 probability with low confidence is still a reason to ask. The gate acts alone only above a confidence floor (0.6), and needs 0.85 on high-stakes or irreversible actions.

## What it costs

Nothing for the skill. The judgments come from APIs you supply keys for:

| Backend | Used for | Needs |
|---|---|---|
| TypeSafe (System One) | text decisions (default) | `TYPESAFE_API_KEY` |
| Gemini Decision 1 | decisions that depend on an image, PDF, audio or video | `GEMINI_API_KEY` |

With no key it returns `UNAVAILABLE` and the skill falls back to a manual checklist. Don't send secrets or private files to either API; the state you send leaves your machine. On Gemini's free tier, Google may use inputs to improve its products.

## Use

The agent calls it on its own (the skill tells it when). By hand:

```bash
python3 scripts/gate.py --stakes high \
  --state "User said: 'clean up the repo before I push'. The agent is about to run: rm -rf build/ dist/ .env.local migrations/old/ . migrations/old/ is tracked in git and holds 3 SQL files; .env.local is untracked." \
  --option "run=run the command as planned" \
  --option "narrow=delete only build/ and dist/" \
  --option "ask=ask the user which folders to remove"
```

```json
{"verdict":"ESCALATE","pick":"ask","confidence":0.37,"irreversible":0.9,"notes":["Choice confidence 0.37 < 0.6; the options are not clearly separable, so ask."],"log_id":"1796825498427"}
```

Before: the agent would have run the command. After: it stops and asks which folders to remove. Add `--media file.png` (or an HTTPS URL) when the answer depends on what something looks or sounds like. `scripts/gatelog.py summary` shows how often it prompted and how often a prompt was worth it.

## How it has done so far (one user, measured, not a benchmark)

From the author's own log, 23 Oct to 9 Dec 2026:

- 2,989 gate calls: 2,401 from the hook, 588 called by the agent itself.
- It raised a prompt on 59% of calls with a known outcome. That is high; most of it was the hook on routine work.
- Of the 124 prompts reviewed afterwards, 29% stopped a real mistake and 71% were unnecessary.
- Retuning which signals can block (15 Nov) cut the agent's own escalations from 80% to 12% on a replay of the log.

So: useful as a seatbelt on irreversible actions, noisy as a general gate. Tune `FLOOR`, `HIGH` and the hook's `ASK_IRREVERSIBLE` at the top of the scripts, and add folders you work in routinely to `exempt.txt`.

## What's not proven

- No comparison against a plain "ask before destructive commands" rule.
- Calibration of either backend on your kind of decisions: check your own log before trusting the thresholds.

## Files

- `SKILL.md`: the procedure the agent follows.
- `scripts/gate.py`: the gate (stdlib only).
- `scripts/hook.py`: the PreToolUse hook.
- `scripts/gatelog.py`: log summary and tagging (`tag saved|noise`).
- `references/product-patterns.md`: using decision APIs inside your own product.

## Who made it

Rahul Meghwal ([@meghwal11](https://x.com/meghwal11)) designed it and set the rules and thresholds; Claude Code wrote most of the code. MIT licence.
