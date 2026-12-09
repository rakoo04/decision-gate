#!/usr/bin/env python3
"""Inspect and tag the decision-gate log (~/.claude/decision-gate.log).

  gatelog.py summary            counts by verdict/source, outcomes, prompt rate
  gatelog.py recent [N]         last N entries (default 10) with ids
  gatelog.py tag <outcome> [id] [--rework TOKENS]
                                outcome: saved | noise ; id defaults to the latest prompt.
                                saved = it stopped a mistake, noise = the prompt was unnecessary.
                                --rework = rough Claude tokens the mistake would have cost to
                                notice and undo (e.g. 5000 small edit, 30000 bad rewrite,
                                100000+ wrong deploy/delete). Feeds the tokens summary.
"""
import collections, json, os, sys, time

rework = {}

LOG = os.path.expanduser("~/.claude/decision-gate.log")
LEGACY_CTX = 450   # avg Claude-context tokens per manual call, measured from transcripts before ctx_tokens was logged


def load():
    ents, tags, prompted = [], {}, {}
    try:
        for line in open(LOG):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if "outcome" in r and "verdict" not in r:
                tags[r["id"]] = r["outcome"]
                if r.get("rework"):
                    rework[r["id"]] = r["rework"]
            elif "prompted" in r and "verdict" not in r:
                prompted[r["id"]] = r["prompted"]
            else:
                ents.append(r)
    except OSError:
        pass
    for e in ents:
        if e["id"] in prompted:
            e["prompted"] = prompted[e["id"]]
        elif e.get("source") == "hook":
            e["prompted"] = None   # hook call from before prompts were logged: unknown
        else:
            e["prompted"] = e["verdict"] in ("CONFIRM", "ESCALATE")
    return ents, tags


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "summary"
    ents, tags = load()
    if cmd == "summary":
        if not ents:
            print("No entries yet."); return
        v = collections.Counter(e["verdict"] for e in ents)
        src = collections.Counter(e["source"] for e in ents)
        asked = [e for e in ents if e["prompted"]]
        t = collections.Counter(tags.get(e["id"], "untagged") for e in asked)
        print(f"{len(ents)} gate calls since {ents[0]['ts']}")
        print("verdicts:", dict(v)); print("sources:", dict(src))
        known = [e for e in ents if e["prompted"] is not None]
        print(f"prompts raised: {len(asked)} of {len(known)} calls with a known outcome ({100*len(asked)//max(1,len(known))}%)"
              + (f"; {len(ents)-len(known)} older hook calls predate prompt logging" if len(known) < len(ents) else ""))
        quiet = [e for e in ents if e["source"] == "hook" and e["prompted"] is False]
        print(f"hook calls allowed without a prompt: {len(quiet)}")
        print("prompt outcomes:", dict(t))
        tagged = t["saved"] + t["noise"]
        if tagged:
            print(f"of {tagged} tagged prompts, {100*t['saved']//tagged}% stopped a mistake")
        man = [e for e in ents if e["source"] != "hook"]
        spent = sum(e["ctx_tokens"] if e.get("ctx_tokens") is not None else LEGACY_CTX for e in man)
        est = sum(1 for e in man if e.get("ctx_tokens") is None)
        saves = [i for i, o in tags.items() if o == "saved"]
        saved = sum(rework.get(i, 0) for i in saves)
        sized = sum(1 for i in saves if i in rework)
        print(f"Claude tokens spent on gate calls: ~{spent:,}" + (f" ({est} older calls estimated at {LEGACY_CTX} each)" if est else ""))
        print(f"Claude tokens saved (rework avoided): ~{saved:,} from {sized} of {len(saves)} saves with a --rework size"
              + (f"; net {saved - spent:+,}" if sized else "; tag saves with --rework to get a net figure"))
    elif cmd == "recent":
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 10
        for e in ents[-n:]:
            print(e["id"], e["ts"][:16], e["source"], e["verdict"], "ASKED" if e["prompted"] else "allowed", tags.get(e["id"], ""), "|", e["state"][:110])
    elif cmd == "tag":
        args = sys.argv[2:]
        rw = None
        if "--rework" in args:
            i = args.index("--rework"); rw = int(args[i + 1].lower().replace(",", "").replace("k", "000")); del args[i:i + 2]
        if not args or args[0] not in ("saved", "noise"):
            sys.exit("usage: gatelog.py tag saved|noise [id] [--rework TOKENS]")
        if len(args) > 1:
            eid = args[1]
        else:
            asked = [e for e in ents if e["prompted"]]
            if not asked:
                sys.exit("no CONFIRM/ESCALATE entries to tag")
            eid = asked[-1]["id"]
        with open(LOG, "a") as f:
            rec = {"id": eid, "outcome": args[0], "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
            if rw:
                rec["rework"] = rw
            f.write(json.dumps(rec) + "\n")
        print(f"tagged {eid} as {args[0]}" + (f" (rework ~{rw:,} tokens)" if rw else ""))
    else:
        sys.exit(__doc__)


main()
