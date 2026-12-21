#!/usr/bin/env python3
"""The loops loopguard recorded in the agent registry over a period, for /architect:retro.

loopguard records three events through agentops' `event` command (loopguard.py's `handle` and `record`):
loop.detected (its first note, "you are going in circles"), loop.escalated (its stop: tell the user) and loop.cleared
(the loop's command passed after a note). Each one's data has `kind`, `sig` (the same loop in any session and on any
machine), `label` (masked) and `repo`; a note also has `level`, `count` and `err_sig`, and may have `also` (the id of
another session's event for the same loop); a clear has `attempts`. Any `kind` is accepted: loopguard adds new ones.

    python3 loops.py --days 7 [--reviews <agentops reviews --json file>] [--registry <path>]

Prints one JSON object: `summary` (the period's numbers), `loops` (one per session and loop, oldest first, each with
that session's architect reviews when --reviews is given) and `recurring` (loops seen in two or more sessions).
The registry is found the way agentops finds it: AGENTOPS_REGISTRY, else the `registry` in agentops' config.json
(in a cloud session, agentops' own clone of it). With no registry it prints an empty result with `"registry": null`.
"""
import argparse, datetime as dt, glob, json, os, sys

TYPES = ("loop.detected", "loop.escalated", "loop.cleared")


def registry_path():
    p = os.environ.get("AGENTOPS_REGISTRY")
    if p:
        return p if os.path.isdir(p) else None
    home = os.environ.get("AGENTOPS_HOME") or os.path.join(os.path.expanduser("~"), ".agentops")
    try:
        with open(os.path.join(home, "config.json"), encoding="utf-8") as f:
            p = json.load(f).get("registry")
    except (OSError, ValueError, AttributeError):
        return None
    if not p:
        return None
    clone = os.path.join(home, "registry")
    if os.environ.get("CLAUDE_CODE_REMOTE") and os.path.isdir(os.path.join(clone, ".git")):
        return clone
    return p if os.path.isdir(p) else None


def load_events(reg, since):
    """The loop.* events in the registry at or after `since` (an ISO time, or "" for all), oldest first."""
    out = []
    for p in glob.glob(os.path.join(reg, "events", "*", "*", "*.json")):
        try:
            with open(p, encoding="utf-8") as f:
                ev = json.load(f)
        except (OSError, ValueError):
            continue
        if (isinstance(ev, dict) and ev.get("type") in TYPES and isinstance(ev.get("data"), dict)
                and str(ev.get("at") or "") >= since):
            out.append(ev)
    return sorted(out, key=lambda e: (str(e.get("at") or ""), str(e.get("id") or "")))


def reviews_by_session(path):
    """{session: [{"id", "at", "mode", "findings": [{"id", "kind", "verdict", "claim"}]}]} from a file written by
    `agentops reviews --json`."""
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            recs = (json.load(f) or {}).get("reviews") or []
    except (OSError, ValueError, AttributeError):
        return {}
    out = {}
    for r in recs:
        if not isinstance(r, dict) or not r.get("session"):
            continue
        out.setdefault(r["session"], []).append({
            "id": r.get("id"), "at": r.get("at"), "mode": r.get("mode"),
            "findings": [{k: f.get(k) for k in ("id", "kind", "verdict", "claim")}
                         for f in r.get("findings") or [] if isinstance(f, dict)]})
    return out


def loops(events, reviews=None):
    """One entry per session and loop (its `sig`), from the notes and clears. A loop is "escalated" when loopguard
    stopped it (told the user), "cleared" when a clear came at or after its last note, else "open": it never passed
    in that session, as far as the registry knows."""
    reviews = reviews or {}
    by_loop, clears = {}, {}
    for ev in events:
        d, sid = ev["data"], ev.get("session") or "?"
        sig = str(d.get("sig") or f"{d.get('kind')}|{d.get('label')}")
        at = str(ev.get("at") or "")
        if ev["type"] == "loop.cleared":
            clears.setdefault((sid, sig), []).append((at, d.get("attempts")))
            continue
        lp = by_loop.get((sid, sig))
        if lp is None:
            lp = by_loop[(sid, sig)] = {
                "session": sid, "repo": d.get("repo"), "kind": str(d.get("kind") or "?"), "sig": sig,
                "label": d.get("label"), "first_at": at, "last_at": at, "notes": 0, "level": 0, "count": 0,
                "escalated": False, "cleared": False, "attempts": None, "also": [], "events": []}
        lp["notes"] += 1
        lp["last_at"] = at
        lp["events"].append(ev.get("id"))
        lp["repo"] = lp["repo"] or d.get("repo")
        for k in ("level", "count"):
            if isinstance(d.get(k), int):
                lp[k] = max(lp[k], d[k])
        if ev["type"] == "loop.escalated":
            lp["escalated"] = True
            lp["level"] = max(lp["level"], 2)
        if d.get("also") and d["also"] not in lp["also"]:
            lp["also"].append(d["also"])
    for key, lp in by_loop.items():
        after = [c for c in clears.get(key, []) if c[0] >= lp["last_at"]]
        if after:
            lp["cleared"], lp["attempts"] = True, after[-1][1]
        rs = reviews.get(lp["session"], [])
        lp["reviews"] = rs
        lp["reviewed_after"] = any(str(r.get("at") or "") >= lp["first_at"] for r in rs)
    return sorted(by_loop.values(), key=lambda lp: (lp["first_at"], lp["session"]))


def recurring(found):
    """The loops seen in two or more sessions (the same `sig`), most sessions first."""
    by_sig = {}
    for lp in found:
        by_sig.setdefault(lp["sig"], []).append(lp)
    out = []
    for sig, lps in by_sig.items():
        sessions = sorted({lp["session"] for lp in lps})
        if len(sessions) < 2:
            continue
        out.append({"sig": sig, "kind": lps[0]["kind"], "label": lps[-1]["label"],
                    "repos": sorted({lp["repo"] for lp in lps if lp["repo"]}), "sessions": sessions,
                    "first_at": lps[0]["first_at"], "last_at": max(lp["last_at"] for lp in lps),
                    "escalated": sum(lp["escalated"] for lp in lps), "cleared": sum(lp["cleared"] for lp in lps)})
    return sorted(out, key=lambda r: (-len(r["sessions"]), r["first_at"]))


def count(values):
    out = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def report(reg, days, reviews_file=None, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S") if days else ""
    found = loops(load_events(reg, since), reviews_by_session(reviews_file)) if reg else []
    rec = recurring(found)
    summary = {"loops": len(found), "sessions": len({lp["session"] for lp in found}),
               "notes": sum(lp["notes"] for lp in found),
               "escalated": sum(lp["escalated"] for lp in found), "cleared": sum(lp["cleared"] for lp in found),
               "open": sum(not lp["escalated"] and not lp["cleared"] for lp in found),
               "reviewed_after": sum(lp["reviewed_after"] for lp in found),
               "by_kind": count(lp["kind"] for lp in found),
               "by_repo": count(lp["repo"] or "unknown" for lp in found),
               "recurring": len(rec)}
    return {"registry": reg, "days": days, "since": since or None, "summary": summary, "loops": found,
            "recurring": rec}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--reviews", help="a file from `agentops reviews --json`, to link each loop to its session's "
                                      "reviews")
    ap.add_argument("--registry", help="the registry's folder (default: found the way agentops finds it)")
    a = ap.parse_args(argv)
    reg = a.registry or registry_path()
    if reg and not os.path.isdir(reg):
        reg = None
    json.dump(report(reg, a.days, a.reviews), sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
