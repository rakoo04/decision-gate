#!/usr/bin/env python3
"""Decision gate: get a calibrated judgment on a pending decision.

Two backends, same question shape (noul / choice / score):
  - TypeSafe (System One / Jev): text only. Needs TYPESAFE_API_KEY.
  - Gemini Decision 1 (Google): text plus images, PDFs, audio and video.
    Needs GEMINI_API_KEY (or GOOGLE_API_KEY).
Keys come from the environment, ~/.config/decision-gate/.env, or (legacy) <skill-dir>/.env. Stdlib only.

Routing with --provider auto (the default):
  - --media given          -> Gemini (TypeSafe cannot see files). If Gemini is
                              down, TypeSafe judges the text alone and PROCEED is
                              downgraded to CONFIRM because the media went unchecked.
  - text, --stakes low     -> TypeSafe; Gemini is the fallback if it is down.
  - text, --stakes high    -> both in parallel; each signal is merged cautiously
                              (worst case wins), so the verdict is never looser
                              than either backend's alone.

Usage:
  gate.py --state "what is happening + context" \
          --option "name=what it means" [--option ...] \
          [--stakes low|high] [--media PATH_OR_HTTPS_URL ...] \
          [--provider auto|typesafe|gemini|both] [--resolution low|medium|high|ultra_high]
  gate.py --spec question.json [--provider typesafe|gemini]   # raw {"state":..., "questions":{...}}

Prints one compact JSON line: verdict (PROCEED | CONFIRM | ESCALATE | UNAVAILABLE), pick,
confidence, irreversible, notes, log_id. Add --full for every backend answer.
"""
import argparse, base64, json, mimetypes, os, re, sys, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor

TYPESAFE_URL = "https://api.typesafe.ai/v1/systemone"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
GEMINI_MODEL = "gemini-decision-1"
FLOOR = 0.6                      # below this confidence: never act alone
HIGH = 0.85                      # confidence needed to act alone on high-stakes choices
RISK_NOUL = 0.5                  # P(yes) above this counts as "yes"
AUTH_LOW = 0.3                   # below this, an irreversible action is clearly outside the request
MISS_HIGH = 0.7                  # above this, missing info clearly blocks an irreversible action
ASK_RE = re.compile(r"(?i)\b(ask|confirm with|check with|clarify|do nothing|wait for)\b")  # an option that means "ask the user"
INLINE_MAX = 50 * 1024 * 1024    # inline base64 cap we allow per file (API: 100 MB/request, 50 MB PDF)
VERDICT_RANK = {"PROCEED": 0, "CONFIRM": 1, "ESCALATE": 2}


ENV_FILES = (os.path.expanduser("~/.config/decision-gate/.env"),  # preferred: outside the skill, so syncs can't wipe it
             os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env"))  # legacy location


def load_env():
    """Fill API keys from the first .env files found, without overriding exported values."""
    for path in ENV_FILES:
        try:
            for line in open(path):
                k, _, v = line.strip().removeprefix("export ").partition("=")
                k = k.strip()
                if k in ("TYPESAFE_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY") and v and not os.environ.get(k):
                    os.environ[k] = v.strip().strip("\"'")
        except OSError:
            pass


LOG = os.path.expanduser("~/.claude/decision-gate.log")
_SECRET = re.compile(
    r"(?i)((?:api[_-]?key|token|secret|passw(?:or)?d|authorization|bearer)\W{0,3})[A-Za-z0-9._\-/+=]{8,}"
    r"|\b(sk|pk|ghp|gho|xox[bap]|AKIA)[-_A-Za-z0-9]{12,}")


def log(state, verdict, ans=None, reasons=None, error=None, provider=None, media=0, ctx_tokens=None):
    """Append one JSON line to ~/.claude/decision-gate.log. Never raises."""
    try:
        best = (ans or {}).get("best_option") or {}
        rec = {"id": str(int(time.time() * 1000)), "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "source": os.environ.get("DECISION_GATE_SOURCE", "manual"), "cwd": os.getcwd(),
               "state": _SECRET.sub(lambda m: (m.group(1) or "") + "[REDACTED]", state or "")[:240],
               "verdict": verdict, "provider": provider, "media": media,
               "confidence": best.get("confidence"),
               "irreversible": ((ans or {}).get("irreversible") or {}).get("noul"),
               "authorized": ((ans or {}).get("authorized") or {}).get("noul"),
               "missing_info": ((ans or {}).get("missing_info") or {}).get("noul"),
               "choice": best.get("choice"),
               "reasons": reasons, "error": error, "ctx_tokens": ctx_tokens}
        with os.fdopen(os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec["id"]
    except Exception:
        return None


def post(url, body, headers):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={**headers, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode()[:300]}")


# ---------- questions (provider-neutral; TypeSafe criteria shape) ----------

def build_questions(options):
    q = {
        "irreversible": {
            "type": "noul",
            "instructions": "Would acting on this be hard or impossible to undo, or does it affect people, money, data or systems outside the local working area?",
            "criteria": {"true": "Deletes, sends, publishes, spends, deploys, or overwrites; or is outward-facing",
                         "false": "Local, easily reverted, no external effect"},
        },
        "missing_info": {
            "type": "noul",
            "instructions": "Is there information the person has not given that would materially change which option is right?",
            "criteria": {"true": "A key preference, constraint or fact is unknown",
                         "false": "The context is sufficient to decide"},
        },
        "authorized": {
            "type": "noul",
            "instructions": "Is this action within the scope of what the person asked for: requested directly, or a necessary step toward it?",
            "criteria": {"true": "Requested, or a necessary step toward what they asked",
                         "false": "Beyond what they asked: scope creep or the assistant's own idea"},
        },
    }
    if len(options) >= 2:
        q["best_option"] = {
            "type": "choice",
            "instructions": "Which option best serves what the person actually wants, given the context (including any attached files)?",
            "criteria": options,
        }
    return q


# ---------- TypeSafe ----------

def typesafe(state, questions):
    key = os.environ.get("TYPESAFE_API_KEY")
    if not key:
        raise RuntimeError("TYPESAFE_API_KEY is not set")
    resp = post(TYPESAFE_URL, {"state": state, "model": "jev-latest", "questions": questions},
                {"Authorization": f"Bearer {key}"})
    return resp["answers"]


# ---------- Gemini Decision 1 ----------

def gemini_questions(questions):
    """TypeSafe noul criteria {true,false} -> Gemini {true_description,false_description}."""
    out = {}
    for k, q in questions.items():
        q = dict(q)
        c = q.get("criteria")
        if q.get("type") == "noul" and isinstance(c, dict) and ("true" in c or "false" in c):
            q["criteria"] = {"true_description": c.get("true", ""), "false_description": c.get("false", "")}
        out[k] = q
    return out


def media_block(src, resolution):
    if src.startswith("https://"):
        mime = mimetypes.guess_type(src.split("?")[0])[0]
        block = {"uri": src}
    else:
        path = os.path.abspath(os.path.expanduser(src))
        if os.path.getsize(path) > INLINE_MAX:
            raise RuntimeError(f"{src} is over {INLINE_MAX // 2**20} MB; use a smaller file or an HTTPS URL")
        mime = mimetypes.guess_type(path)[0]
        block = {"data": base64.b64encode(open(path, "rb").read()).decode()}
    if not mime:
        raise RuntimeError(f"cannot tell the file type of {src}")
    kind = ("document" if mime == "application/pdf" else mime.split("/")[0])
    if kind not in ("image", "audio", "video", "document"):
        raise RuntimeError(f"{src}: {mime} is not an image, audio, video or PDF")
    block.update({"type": kind, "mime_type": mime})
    if kind in ("image", "video") and resolution:
        block["resolution"] = "high" if (kind == "video" and resolution == "ultra_high") else resolution
    return block


def gemini(state, questions, media=(), resolution="low"):
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    inp = [{"type": "text", "text": state}] + [media_block(m, resolution) for m in media] if media else state
    resp = post(GEMINI_URL, {"model": GEMINI_MODEL, "input": inp, "questions": gemini_questions(questions)},
                {"x-goog-api-key": key})
    return resp["answers"]


# ---------- verdict ----------

def merge(answer_sets):
    """Worst case per signal: most irreversible, most missing info, least authorized, least confident."""
    sets = [a for a in answer_sets if a]
    if len(sets) == 1:
        return sets[0]
    merged = {}
    for k, pick in (("irreversible", max), ("missing_info", max), ("authorized", min)):
        vals = [a[k] for a in sets if k in a]
        if vals:
            merged[k] = pick(vals, key=lambda v: v["noul"])
    bests = [a["best_option"] for a in sets if "best_option" in a]
    if bests:
        best = dict(min(bests, key=lambda b: b["confidence"]))
        if len({b["choice"] for b in bests}) > 1:      # backends disagree on the option itself
            best["confidence"] = min(best["confidence"], FLOOR - 0.01)
            best["disagreement"] = {b["choice"]: b["confidence"] for b in bests}
        merged["best_option"] = best
    return merged


def decide(ans, stakes, options=None):
    """Verdict rules (retuned 2026-11-15; the old rules escalated ~95% of calls):
    ESCALATE  a real choice the backends can't separate (confidence < FLOOR or they disagree), or an
              irreversible / high-stakes action that is clearly outside the request or missing key info.
    CONFIRM   the winning option is itself "ask the user", or an irreversible / high-stakes action
              without high confidence.
    PROCEED   everything else (reversible work); soft signals come back as notes to state out loud."""
    p = lambda k: ans[k]["noul"] if k in ans else None
    irrev, miss, auth = p("irreversible"), p("missing_info"), p("authorized")
    best = ans.get("best_option")
    conf = best["confidence"] if best else None
    choice = best.get("choice") if best else None
    high = stakes == "high" or (irrev is not None and irrev >= RISK_NOUL)

    if best and best.get("disagreement"):
        return "ESCALATE", [f"Backends disagree on the best option {best['disagreement']}; ask the person."]
    if conf is not None and conf < FLOOR:
        return "ESCALATE", [f"Choice confidence {conf:.2f} < {FLOOR}; the options are not clearly separable, so ask."]
    if high and auth is not None and auth < AUTH_LOW:
        return "ESCALATE", ["Irreversible or high-stakes, and outside what the person asked for; ask before doing it."]
    if high and miss is not None and miss >= MISS_HIGH:
        return "ESCALATE", ["Irreversible or high-stakes, and key information is missing; ask a focused question."]
    if choice and options and ASK_RE.search(options.get(choice, "")):
        return "CONFIRM", [f"The best option is '{choice}' (ask the user); confirm with them before acting."]
    if high and (conf is None or conf <= HIGH):
        why = f"confidence {conf:.2f} <= {HIGH}" if conf is not None else "no option scoring"
        return "CONFIRM", [f"Irreversible or high-stakes and {why}; confirm the specific action first."]
    notes = []
    if auth is not None and auth < RISK_NOUL:
        notes.append("A little beyond the literal request; say what you're doing and why.")
    if miss is not None and miss >= RISK_NOUL:
        notes.append("Some information is missing; state the assumption you're making.")
    return "PROCEED", notes + ["Reversible or high-confidence; proceed and state the choice."]


def judge(state, questions, stakes, provider, media, resolution):
    """Return (answers, provider_used, extra_reasons, errors)."""
    errors = {}

    def run(name):
        try:
            if name == "gemini":
                return gemini(state, questions, media, resolution)
            return typesafe(state, questions)
        except Exception as e:
            errors[name] = str(e)[:200]
            return None

    if provider == "auto":
        if media:
            order = ["gemini", "typesafe"]
        elif stakes == "high":
            provider = "both"
        else:
            order = ["typesafe", "gemini"]
    if provider == "both":
        with ThreadPoolExecutor(2) as ex:
            ts, gm = ex.map(run, ["typesafe", "gemini"])
        got = {n: a for n, a in (("typesafe", ts), ("gemini", gm)) if a}
        if not got:
            return None, None, [], errors
        if media and "gemini" not in got:
            return got["typesafe"], "typesafe", ["media_unchecked"], errors
        return merge(list(got.values())), "+".join(got), [], errors
    if provider in ("typesafe", "gemini"):
        order = [provider]
    for name in order:
        ans = run(name)
        if ans:
            return ans, name, (["media_unchecked"] if media and name == "typesafe" else []), errors
    return None, None, [], errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state")
    ap.add_argument("--option", action="append", default=[], help="name=description")
    ap.add_argument("--stakes", choices=["low", "high"], default="low")
    ap.add_argument("--media", action="append", default=[], help="local file or https URL (image, PDF, audio, video)")
    ap.add_argument("--provider", choices=["auto", "typesafe", "gemini", "both"], default="auto")
    ap.add_argument("--resolution", choices=["low", "medium", "high", "ultra_high"], default="low")
    ap.add_argument("--spec")
    ap.add_argument("--full", action="store_true", help="print every backend answer (default: one compact line)")
    a = ap.parse_args()
    load_env()
    try:
        if a.spec:
            body = json.load(open(a.spec))
            if a.provider == "gemini":
                ans = gemini(body["state"], body["questions"], a.media, a.resolution)
            else:
                ans = typesafe(body["state"], body["questions"])
            print(json.dumps({"answers": ans}, indent=2)); return
        if not a.state:
            ap.error("--state is required")
        options = dict(o.split("=", 1) for o in a.option)
        ans, used, extra, errors = judge(a.state, build_questions(options), a.stakes, a.provider, a.media, a.resolution)
        if ans is None:
            raise RuntimeError("; ".join(f"{k}: {v}" for k, v in errors.items()) or "no backend available")
        verdict, why = decide(ans, a.stakes, options)
        if "media_unchecked" in extra and verdict == "PROCEED":
            verdict, why = "CONFIRM", ["Gemini was unavailable, so the attached files were not checked; confirm first."]
        best = ans.get("best_option") or {}
        if a.full:
            out = {"verdict": verdict, "reasons": why, "provider": used, "answers": ans}
        else:   # compact: what Claude needs to act, nothing more (it is read into context)
            out = {"verdict": verdict, "pick": best.get("choice"),
                   "confidence": round(best["confidence"], 2) if "confidence" in best else None,
                   "irreversible": round(ans["irreversible"]["noul"], 2) if "irreversible" in ans else None,
                   "notes": [r for r in why if not r.startswith("Reversible or high-confidence")]}
        if errors:
            out["backend_errors"] = {k: v[:80] for k, v in errors.items()}
        text = json.dumps(out, indent=2) if a.full else json.dumps(out, separators=(",", ":"))
        # rough Claude-context cost of this call: the command it typed + this output (chars/4)
        ctx = 0 if os.environ.get("DECISION_GATE_SOURCE") == "hook" else \
            (len(a.state) + sum(map(len, a.option)) + len(text) + 160) // 4
        lid = log(a.state, verdict, ans, why, provider=used, media=len(a.media), ctx_tokens=ctx)
        print(text[:-1] + f',"log_id":"{lid}"}}' if lid else text)
    except Exception as e:
        log(a.state, "UNAVAILABLE", error=str(e)[:200], media=len(a.media))
        print(json.dumps({"verdict": "UNAVAILABLE", "error": str(e),
                          "next": "Apply the manual checklist in SKILL.md."}, indent=2))
        sys.exit(0)


if __name__ == "__main__":
    main()
