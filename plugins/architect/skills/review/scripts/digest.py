#!/usr/bin/env python3
"""Condense a Claude Code session transcript (.jsonl) into a readable timeline
for the architect agent.

Usage:
  digest.py [TRANSCRIPT.jsonl] [--out PATH] [--result-chars N] [--max-chars N]
            [--include-subagents]

With no transcript argument, finds ~/.claude/projects/*/$CLAUDE_CODE_SESSION_ID.jsonl.
If the session id is set but no file matches, it exits rather than guess.

Output: a header with stats (wall time, tool-call counts, errors, repeated
calls, slowest gaps) followed by numbered steps. Step numbers are stable, so the
architect can cite them as evidence ("step 42"). USER steps are never shortened.
"""
import json, os, re, sys, glob, argparse
from collections import Counter
from datetime import datetime

REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
PROJECTS = os.path.expanduser("~/.claude/projects")


def find_transcript():
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sid:
        hits = glob.glob(f"{PROJECTS}/*/{sid}.jsonl")
        if hits:
            # a session whose working directory changed has one transcript per project
            # folder; the newest is the live one and a superset of the older ones
            if len(hits) > 1:
                print(f"note: {len(hits)} transcripts for this session; using the newest", file=sys.stderr)
            return max(hits, key=os.path.getmtime)
        sys.exit(f"session id {sid} is set but no transcript matches; pass the path explicitly")
    slug = re.sub(r"[^A-Za-z0-9]", "-", os.getcwd())
    files = sorted(glob.glob(f"{PROJECTS}/{slug}/*.jsonl"), key=os.path.getmtime, reverse=True)
    if len(files) == 1:
        return files[0]
    sys.exit(f"cannot tell which transcript is current ({len(files)} candidates in {PROJECTS}/{slug}); "
             "pass the path explicitly")


def ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def clip(s, n):
    s = s.strip()
    return s if len(s) <= n else s[:n] + f" …[+{len(s) - n} chars]"


def result_text(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(x.get("text", f"[{x.get('type')}]") for x in c if isinstance(x, dict))
    return str(c)


def fmt_input(name, inp):
    if name == "Bash":
        d = inp.get("description", "")
        return f"{inp.get('command', '')}" + (f"   # {d}" if d else "")
    if name in ("Read", "Write", "Edit", "Glob", "Grep"):
        keys = {k: v for k, v in inp.items() if k not in ("content", "old_string", "new_string")}
        extra = ""
        if name == "Write":
            extra = f" ({len(inp.get('content', ''))} chars)"
        if name == "Edit":
            extra = f" (-{len(inp.get('old_string', ''))}/+{len(inp.get('new_string', ''))} chars)"
        return json.dumps(keys) + extra
    if name == "Agent":
        return json.dumps({k: (clip(v, 1500) if isinstance(v, str) else v) for k, v in inp.items()})
    return clip(json.dumps(inp), 800)


def parse(path, result_chars, stats, sidechain_ok):
    """Return a list of steps: (gap_seconds, kind, text)."""
    steps, names, prev = [], {}, None
    with open(path) as f:
        for line in f:
            try:
                e = json.loads(line)
            except Exception:
                continue
            if e.get("type") not in ("user", "assistant") or (e.get("isSidechain") and not sidechain_ok):
                continue
            t = ts(e.get("timestamp", ""))
            if t:
                stats["first"] = stats["first"] or t
                stats["last"] = t
            dt = (t - prev).total_seconds() if t and prev else 0
            prev = t or prev
            content = e.get("message", {}).get("content")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
            for b in blocks:
                kind = b.get("type")
                if kind == "text":
                    txt = REMINDER.sub("", b.get("text", "")).strip()
                    if not txt:
                        continue
                    who = "USER" if e["type"] == "user" else "AGENT"
                    steps.append((dt, who, f"{who}: {clip(txt, 4000 if who == 'USER' else 2500)}"))
                elif kind == "tool_use":
                    name, inp = b.get("name"), b.get("input", {})
                    names[b.get("id")] = name
                    stats["tools"][name] += 1
                    sig = name + json.dumps(inp, sort_keys=True)
                    stats["calls"][sig] += 1
                    dup = "  [REPEAT of earlier identical call]" if stats["calls"][sig] > 1 else ""
                    steps.append((dt, "CALL", f"CALL {name}: {fmt_input(name, inp)}{dup}"))
                elif kind == "tool_result":
                    err = b.get("is_error")
                    stats["errors"] += bool(err)
                    tool = names.get(b.get("tool_use_id"), "?")
                    # subagent reports are the substance of delegated work: keep more of them
                    n = max(result_chars, 4000) if tool == "Agent" else result_chars
                    tag = f"RESULT[{tool}{' ERROR' if err else ''}]"
                    steps.append((dt, "RESULT", f"{tag}: {clip(result_text(b.get('content')), n)}"))
                # private reasoning (thinking) is not persisted with content; nothing to show
                dt = 0
    return steps


def fit(steps, max_chars, keep_recent=40):
    """Shorten older non-USER steps until the total fits; the most recent steps stay whole."""
    total = sum(len(s) for _, _, s in steps)
    if total <= max_chars:
        return steps, False
    out = list(steps)
    for i in range(max(0, len(out) - keep_recent)):
        if total <= max_chars:
            break
        dt, kind, s = out[i]
        if kind != "USER" and len(s) > 240:
            short = clip(s, 200)
            total -= len(s) - len(short)
            out[i] = (dt, kind, short)
    return out, True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("transcript", nargs="?")
    ap.add_argument("--out")
    ap.add_argument("--result-chars", type=int, default=700)
    ap.add_argument("--max-chars", type=int, default=150_000)
    ap.add_argument("--include-subagents", action="store_true",
                    help="append each subagent transcript from <session>/subagents/")
    a = ap.parse_args()
    path = a.transcript or find_transcript()

    stats = {"first": None, "last": None, "tools": Counter(), "calls": Counter(), "errors": 0}
    steps = parse(path, a.result_chars, stats, sidechain_ok=False)
    wall = (stats["last"] - stats["first"]).total_seconds() if stats["first"] else 0
    sub_files = []
    if a.include_subagents:
        sid = os.path.basename(path)[:-len(".jsonl")]
        found = {}
        # subagent transcripts may sit under any project folder this session has used
        for d in [path[:-len(".jsonl")]] + glob.glob(f"{PROJECTS}/*/{sid}"):
            for sf in glob.glob(os.path.join(d, "subagents", "*.jsonl")):
                found.setdefault(os.path.basename(sf), sf)
        sub_files = sorted(found.values(), key=os.path.getmtime)
        for sf in sub_files:
            steps.append((0, "USER", f"===== SUBAGENT TRANSCRIPT {os.path.basename(sf)} ====="))
            steps += parse(sf, a.result_chars, stats, sidechain_ok=True)
    steps, shortened = fit(steps, a.max_chars)

    tools, calls = stats["tools"], stats["calls"]
    out = [f"# Session digest\nsource: {path}\nsteps: {len(steps)}  wall time: {wall/60:.1f} min  "
           f"tool calls: {sum(tools.values())}  errors: {stats['errors']}"]
    out.append("tool counts: " + ", ".join(f"{k}={v}" for k, v in tools.most_common()))
    reps = sum(v - 1 for v in calls.values() if v > 1)
    if reps:
        out.append(f"repeated identical calls: {reps}")
    # a gap before a USER step is the agent waiting on the person, not agent speed
    slow = sorted(((d, i) for i, (d, k, _) in enumerate(steps, 1) if d > 0 and k != "USER"), reverse=True)[:5]
    if slow:
        out.append("largest agent-side gaps before a step (model time or slow tool): " +
                   ", ".join(f"step {i} ({d:.0f}s)" for d, i in slow))
    waits = sum(d for d, k, _ in steps if k == "USER")
    if waits:
        out.append(f"time waiting on the user: {waits/60:.1f} min (excluded from the gaps above)")
    if sub_files:
        out.append(f"subagent transcripts appended: {len(sub_files)}")
    if shortened:
        out.append(f"older steps were shortened to fit {a.max_chars} chars; the raw transcript has them in full")
    out.append("note: the agent's private reasoning is not stored; judge decisions by visible actions and stated rationale.\n")
    for i, (d, _, s) in enumerate(steps, 1):
        out.append(f"[{i}] (+{d:.0f}s) {s}" if d >= 1 else f"[{i}] {s}")
    text = "\n".join(out) + "\n"
    if a.out:
        with open(a.out, "w") as f:
            f.write(text)
        print(f"wrote {a.out} ({len(text)} chars, {len(steps)} steps)")
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
