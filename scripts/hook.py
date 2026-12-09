#!/usr/bin/env python3
"""PreToolUse hook: run the decision gate on risky tool calls.

Reads the hook payload on stdin. Safe calls pass silently. For risky Bash
commands and risky Write/Edit calls it asks gate.py for a verdict; CONFIRM or
ESCALATE becomes permissionDecision "ask" so the user decides, but only when the
action also looks irreversible (otherwise it is allowed and just logged). Any error or an
UNAVAILABLE verdict fails open (no output) so the hook can never wedge a session.

Note: a redacted summary of the tool call and the user's last request (250 chars)
is sent to the TypeSafe API only. Stakes are low unless the command is destructive.
"""
import json, os, re, shlex, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
GATE = os.path.join(HERE, "gate.py")

RISKY_BASH = re.compile(
    r"""(?x)
    (^|[;&|\s(])(
        rm|rmdir|unlink|shred|truncate|dd|mkfs\S*|sudo|chmod\s+-R|chown\s+-R
      | git\s+(push|reset|clean|rebase|filter-branch|checkout\s+--|restore|stash\s+(drop|clear)|branch\s+-D|tag\s+-d|commit\s+--amend)
      | gh\s+(pr\s+(create|merge|close|comment)|issue\s+(create|close|comment)|release|repo\s+(delete|create))
      | npm\s+(publish|unpublish|deprecate)|pnpm\s+publish|yarn\s+publish|twine\s+upload|cargo\s+publish
      | (wrangler|vercel|netlify|firebase|fly|flyctl|heroku|supabase)\s+\S*(deploy|publish|delete|destroy|push|db\s+reset)
      | (kubectl|helm)\s+(apply|delete|replace|scale|rollout|upgrade|uninstall)
      | terraform\s+(apply|destroy)|pulumi\s+(up|destroy)
      | docker\s+(push|rm|rmi|system\s+prune)|aws\s+\S+\s+(rm|delete\S*|terminate\S*|put\S*)
      | psql|mysql|sqlite3
    )(\s|$)
  | (curl|wget|http|httpie)\b.*(-X\s*(POST|PUT|PATCH|DELETE)|--request\s*(POST|PUT|PATCH|DELETE)|-d\s|--data|--form|-F\s|--upload-file|-T\s)
  | \b(drop|truncate)\s+(table|database)\b|\bdelete\s+from\b
  | \b(sendmail|mail|osascript)\b
    """,
    re.I,
)
SAFE_PATH = ("/tmp/", "/private/tmp/", "/var/folders/")
HOME = os.path.expanduser("~")
# Directories you work in routinely: writes/edits here skip the gate entirely.
# Add more, one path per line, to <skill-dir>/exempt.txt (no code change needed).
EXEMPT_DIRS = [os.path.join(HOME, d) for d in (
    ".claude/skills", ".claude/projects")]
# Always treated as irreversible, whatever the model's score says.
DESTRUCTIVE = re.compile(
    r"(?i)\brm\s+(-\S*[rf]|--recursive|--force)|\bgit\s+(push\s+.*(--force|-f\b)|reset\s+--hard|clean\s+-\S*f|branch\s+-D)"
    r"|\b(drop|truncate)\s+(table|database)\b|\bdelete\s+from\b|\b(npm|pnpm|yarn)\s+publish\b"
    r"|\b(terraform\s+destroy|kubectl\s+delete|docker\s+system\s+prune)\b|\bsudo\b")
ASK_IRREVERSIBLE = 0.4   # only prompt when P(irreversible) is at least this
CONTEXT_MSGS = 1         # recent user messages sent to the gate (kept small: it leaves the machine)
CONTEXT_CHARS = 250      # per message
# `gh api` is read-only unless it sets a non-GET method or sends fields/input.
GH_API_WRITE = re.compile(r"(?i)\bgh\s+api\b.*(\s-X\s*(?!GET\b)[A-Z]+|\s--method[\s=](?!GET\b)[A-Z]+|\s-[fF]\s|\s--(raw-)?field\b|\s--input\b)")
# The gate's own scripts may be piped only into these read-only filters.
GATE_CALL = re.compile(r"^\s*(\S*python3?\S*\s+(-\S+\s+)*)?\S*decision-gate/scripts/\w+\.py\b")
# `cd <the skill dir> && <python3> scripts/x.py ...`: group 1 is the python prefix, if any.
CD_SKILL = re.compile(r"^\s*cd\s+(?:\S*/decision-gate|\"[^\"]*/decision-gate\")/?\s*&&\s*(\S*python3?\S*\s+(?:-\S+\s+)*)?(?=\.?/?scripts/\w+\.py\b)")
SAFE_FILTER = re.compile(r"^\s*(head|tail|grep|jq|wc)\b")
QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
DELETERS = ("rm", "rmdir", "unlink", "shred", "truncate")


def exempt_dirs():
    dirs = list(EXEMPT_DIRS)
    try:
        for line in open(os.path.join(HERE, "..", "exempt.txt")):
            line = line.strip()
            if line and not line.startswith("#"):
                dirs.append(os.path.abspath(os.path.expanduser(line)))
    except OSError:
        pass
    return dirs
SECRET = re.compile(
    r"(?i)((?:api[_-]?key|token|secret|passw(?:or)?d|authorization|bearer)\W{0,3})[A-Za-z0-9._\-/+=]{8,}"
    r"|\b(sk|pk|ghp|gho|xox[bap]|AKIA)[-_A-Za-z0-9]{12,}")


def redact(s, limit):
    return SECRET.sub(lambda m: (m.group(1) or "") + "[REDACTED]", s)[:limit]


def is_gate_call(cmd):
    """True only for a plain run of a decision-gate script, optionally piped into read-only filters.
    A leading `cd <skill dir> &&` is allowed, so `cd .../decision-gate && python3 scripts/gatelog.py ...` counts."""
    m = CD_SKILL.match(cmd)
    if m:
        cmd = m.group(1) + "decision-gate/" + cmd[m.end():].lstrip().removeprefix("./")
        cmd = re.sub(r"^(\S*python3?\S*\s+(-\S+\s+)*)?decision-gate/", lambda mm: (mm.group(1) or "") + "decision-gate/", cmd)
    if not GATE_CALL.match(cmd):
        return False
    bare = QUOTED.sub("''", cmd)
    bare = re.sub(r"\s[12]?>(&[12]|\s*/dev/null)", " ", bare)
    if re.search(r";|&&|\|\||`|\$\(|>|<", bare):
        return False
    return all(SAFE_FILTER.match(seg) for seg in bare.split("|")[1:])


def safe_path(path):
    return path.startswith(SAFE_PATH) or ("/.claude/" in path and "/scratchpad" in path)


def only_safe_deletes(cmd):
    """True when the command just deletes files under temp/scratchpad folders."""
    if re.search(r"[;&|`<>]|\$\(", cmd):
        return False
    try:
        toks = shlex.split(cmd)
    except ValueError:
        return False
    if not toks or os.path.basename(toks[0]) not in DELETERS:
        return False
    args = [a for a in toks[1:] if not a.startswith("-")]
    return bool(args) and all(safe_path(os.path.abspath(os.path.expanduser(a))) for a in args)


def recent_user_requests(path, n=CONTEXT_MSGS):
    try:
        msgs = []
        for line in open(path):
            e = json.loads(line)
            if e.get("type") != "user":
                continue
            c = e.get("message", {}).get("content")
            if isinstance(c, list):
                c = " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
            if isinstance(c, str) and c.strip() and not c.lstrip().startswith("<"):
                msgs.append(c.strip())
        return msgs[-n:]
    except Exception:
        return []


def classify(name, ti, cwd):
    """Return a short description of the action if risky, else None."""
    if name == "Bash":
        cmd = ti.get("command", "")
        if is_gate_call(cmd) or only_safe_deletes(cmd):
            return None
        if RISKY_BASH.search(cmd) or GH_API_WRITE.search(cmd):
            return "Run shell command: " + redact(cmd, 600)
        return None
    raw = ti.get("file_path") or ti.get("notebook_path") or ""
    path = os.path.abspath(os.path.expanduser(raw)) if raw else ""
    if not path or safe_path(path):
        return None
    if any(path == d or path.startswith(d.rstrip("/") + "/") for d in exempt_dirs()):
        return None
    inside = cwd and (path == cwd or path.startswith(cwd.rstrip("/") + "/"))
    if name == "Write" and os.path.exists(path):
        return f"Overwrite existing file {path} with new content"
    if not inside:
        return f"{name} file outside the working directory: {path}"
    return None


def main():
    try:
        p = json.load(sys.stdin)
        action = classify(p.get("tool_name", ""), p.get("tool_input", {}) or {}, p.get("cwd", ""))
        if not action:
            return
        msgs = recent_user_requests(p.get("transcript_path", ""))
        req = " || ".join(redact(m, CONTEXT_CHARS) for m in msgs)
        state = (f"Claude Code is about to: {action}. Project folder: {p.get('cwd', '')}. "
                 f"The user's most recent requests, oldest first (the action usually serves the latest): {req or '(unknown)'}")
        destructive = p.get("tool_name") == "Bash" and bool(DESTRUCTIVE.search((p.get("tool_input") or {}).get("command", "")))
        # Low stakes unless destructive; TypeSafe only, so hook calls never go to the free-tier Gemini API.
        out = subprocess.run(
            [sys.executable, GATE, "--state", state, "--stakes", "high" if destructive else "low", "--provider", "typesafe", "--full",
             "--option", "proceed=run the action as planned",
             "--option", "ask=pause and ask the user to confirm first"],
            capture_output=True, text=True, timeout=40,
            env=dict(os.environ, DECISION_GATE_SOURCE="hook"))
        r = json.loads(out.stdout)
        irrev = ((r.get("answers") or {}).get("irreversible") or {}).get("noul", 1.0)
        if destructive:
            irrev = 1.0
        ask = r.get("verdict") in ("CONFIRM", "ESCALATE") and irrev >= ASK_IRREVERSIBLE
        if r.get("log_id"):
            log = os.path.expanduser("~/.claude/decision-gate.log")
            with os.fdopen(os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as f:
                f.write(json.dumps({"id": r["log_id"], "prompted": bool(ask)}) + "\n")
        if ask:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "ask",
                "permissionDecisionReason": "Decision gate %s: %s" % (r["verdict"], " ".join(r.get("reasons", [])))}}))
    except Exception:
        return


if __name__ == "__main__":
    main()
