#!/usr/bin/env python3
"""Condense a Claude Code session transcript (.jsonl) into a readable timeline
for the architect agent.

Usage:
  digest.py [TRANSCRIPT.jsonl] [--out PATH] [--result-chars N] [--max-chars N]
            [--include-subagents]

With no transcript argument, finds <config>/projects/*/$CLAUDE_CODE_SESSION_ID.jsonl, where <config> is
$CLAUDE_CONFIG_DIR, or ~/.claude when that is not set.
If the session id is set but no file matches, it exits rather than guess.

Output: a header with stats (wall time, tool-call counts, errors, repeated
calls, slowest gaps, earlier architect reviews) followed by numbered steps. Step
numbers are stable, so the architect can cite them as evidence ("step 42").
USER steps and earlier architect reviews (REVIEW) are never shortened, beyond a 20,000-character guard against a
runaway message.
"""
import base64, binascii, json, os, re, sys, glob, argparse
from collections import Counter
from datetime import datetime, timezone

REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
PROJECTS = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects")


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
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None
    # a time without a zone is taken as UTC, like the app's own times, so the two can be compared
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def clip(s, n):
    s = s.strip()
    return s if len(s) <= n else s[:n] + f" …[+{len(s) - n} chars]"


# A transcript line can hold another shape than the app writes today (an older or newer app, a damaged file).
# Such a field reads as empty, so one odd line never stops the digest.
def as_dict(x):
    return x if isinstance(x, dict) else {}


def as_text(x):
    return x if isinstance(x, str) else "" if x is None else json.dumps(x)


def as_key(x):
    """An id, usable as a dict key whatever its JSON type."""
    return x if x is None or isinstance(x, str) else json.dumps(x, sort_keys=True)


def result_text(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(as_text(x.get("text", f"[{x.get('type')}]")) for x in c if isinstance(x, dict))
    return str(c)


def fmt_input(name, inp):
    if name == "Bash":
        d = inp.get("description", "")
        return f"{inp.get('command', '')}" + (f"   # {d}" if d else "")
    if name in ("Read", "Write", "Edit", "Glob", "Grep"):
        keys = {k: v for k, v in inp.items() if k not in ("content", "old_string", "new_string")}
        extra = ""
        if name == "Write":
            extra = f" ({len(as_text(inp.get('content')))} chars)"
        if name == "Edit":
            extra = f" (-{len(as_text(inp.get('old_string')))}/+{len(as_text(inp.get('new_string')))} chars)"
        return json.dumps(keys) + extra
    if name == "Agent":
        return json.dumps({k: (clip(v, 1500) if isinstance(v, str) else v) for k, v in inp.items()})
    return clip(json.dumps(inp), 800)


# Turns the harness writes as user messages: a background task finished, another agent reported back.
# They are events, not the person: not their words, and not time spent waiting on them.
# The app also writes some user messages itself: the summary that continues a compacted session, and the note
# that the person interrupted a request (their action, not their words).
EVENT_STARTS = ("<task-notification>", "<agent-message", "Another Claude session sent a message",
                "[SYSTEM NOTIFICATION", "<local-command-caveat>",
                "This session is being continued from a previous conversation", "[Request interrupted by user")


def is_event(text):
    return text.lstrip().startswith(EVENT_STARTS) or "[SYSTEM NOTIFICATION - NOT USER INPUT]" in text[:300]


# An earlier architect review: the architect's own report (its Agent result), and the executor's relay of it,
# which ends with an "Executor response". The next review checks what became of each finding, so both are
# kept whole, and so is what the person wrote. REVIEW_CHARS only guards against a runaway message.
REVIEW_CHARS = 20_000


def is_architect_call(inp):
    # the reviewer itself ("architect:architect", or "architect" where installed without the plugin prefix);
    # not the plugin's other agents, such as architect:retro
    return str(inp.get("subagent_type", "")).split(":")[-1] == "architect"


# A subagent's report can come back outside its Agent result: the result then only says the report "was
# delivered to you as a message", and the report itself arrives as a hand-back message from the agent (and is
# also stored on the result's toolUseResult as handbackReport). An architect that ran in the background reports in
# a task notification instead, which names the agent as its task id.
HANDBACK = re.compile(r'<agent-message from="([^"]+)"|<task-id>([^<]+)</task-id>')


def is_update(block):
    """A status update: a thinking block the app shows the person as it is, which its signature tags "narration"
    (reasoning is tagged "thinking"). answer_check.py counts these as the session's words too."""
    sig = block.get("signature")
    if block.get("type") != "thinking" or not isinstance(sig, str):
        return False
    head = sig[:96]
    try:
        head = base64.b64decode(head + "=" * (-len(head) % 4))
    except (binascii.Error, ValueError):
        return False
    return b"narration" in head


def is_review_relay(text):
    # the relay carries the report in full ("## Verdict" first) and ends with the executor's answers
    return "Verdict" in text and "Executor response" in text


def parse(path, result_chars, stats, sidechain_ok):
    """Return a list of steps: (gap_seconds, kind, text).
    kind: USER (the person), EVENT, AGENT, CALL, RESULT, REVIEW (an earlier architect report or its relay), BRIEF
    (a subagent's brief, in its own transcript)."""
    steps, names, prev, replies = [], {}, None, set()
    # earlier reviews: which assistant reply started each architect call (a deep review starts two in one
    # reply, and they are one review), the agent id of each call still waiting for its report, the ids whose
    # report is already a step, and hand-back messages seen before their call's result
    groups, waiting, reported, handbacks = {}, {}, set(), {}
    review_groups = stats.setdefault("review_groups", [])

    def add_report(dt, text, group, aid):
        steps.append((dt, "REVIEW", f"REVIEW (architect's report): {clip(text, REVIEW_CHARS)}"))
        review_groups.append(group)
        reported.add(aid)

    def handback(dt, text):
        """True if text is an architect's hand-back (or task notification) that is now a REVIEW step, or a repeat
        of one."""
        m = HANDBACK.search(text[:400])
        if not m:
            return False
        aid = m.group(1) or m.group(2).strip()
        if aid in reported:
            return True
        if aid in waiting and "Verdict" in text:
            add_report(dt, text, waiting.pop(aid), aid)
            return True
        handbacks[aid] = text
        return False
    # a line cut mid-character (the app was still writing it) is replaced, not fatal
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except Exception:
                continue
            if not isinstance(e, dict) or (e.get("isSidechain") and not sidechain_ok):
                continue
            message, a = as_dict(e.get("message")), as_dict(e.get("attachment"))
            queued = e.get("type") == "attachment" and a.get("type") == "queued_command"
            if e.get("type") not in ("user", "assistant") and not queued:
                continue
            if e.get("type") == "assistant":
                # which model answered, at what effort: one count per reply (the app writes each block of a reply
                # as its own line, with the reply's message id), and the step where each pair first ran
                reply = as_key(message.get("id")) or as_key(e.get("uuid"))
                if reply is None or reply not in replies:
                    replies.add(reply)
                    pair = (as_text(message.get("model")) or "?", as_text(e.get("effort")) or "?")
                    stats.setdefault("models", Counter())[pair] += 1
                    stats.setdefault("model_first", {}).setdefault(pair, len(steps) + 1)
            t = ts(e.get("timestamp", ""))
            if t:
                stats["first"] = stats["first"] or t
                stats["last"] = t
            dt = (t - prev).total_seconds() if t and prev else 0
            # a line that adds no step (thinking alone, a repeated hand-back) passes its gap on to the next step:
            # that time was still the model's
            last_step_time, before = prev, len(steps)
            prev = t or prev
            if queued:
                # what the person typed while a turn ran (or a notification queued the same way): the
                # harness keeps it as an attachment, not a user message, and it is often a change of scope
                text = REMINDER.sub("", str(a.get("prompt") or "")).strip()
                if as_dict(a.get("origin")).get("kind") == "human":
                    steps.append((dt, "USER", f"USER (sent while a turn ran): {clip(text, REVIEW_CHARS)}"))
                elif handback(dt, text):
                    pass
                elif text:
                    steps.append((dt, "EVENT", f"EVENT: {clip(text, 300)}"))
                if len(steps) == before:
                    prev = last_step_time
                continue
            content = message.get("content")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
            for b in blocks if isinstance(blocks, list) else []:
                if not isinstance(b, dict):
                    continue
                kind = b.get("type")
                if kind == "text":
                    txt = REMINDER.sub("", as_text(b.get("text"))).strip()
                    if not txt:
                        continue
                    # a subagent's transcript opens with its brief: a sidechain user message, not the person
                    who = ("AGENT" if e["type"] == "assistant" else
                           "EVENT" if is_event(txt) or e.get("isCompactSummary") else
                           "BRIEF" if e.get("isSidechain") else "USER")
                    if who == "EVENT" and handback(dt, txt):
                        pass
                    elif who == "AGENT" and is_review_relay(txt):
                        steps.append((dt, "REVIEW", f"REVIEW (executor's relay and response): {clip(txt, REVIEW_CHARS)}"))
                    else:
                        n = {"USER": REVIEW_CHARS, "AGENT": 2500, "EVENT": 600, "BRIEF": 4000}[who]
                        label = "BRIEF (to the subagent)" if who == "BRIEF" else who
                        steps.append((dt, who, f"{label}: {clip(txt, n)}"))
                elif kind == "tool_use":
                    name, inp, tid = as_text(b.get("name")) or "?", as_dict(b.get("input")), as_key(b.get("id"))
                    names[tid] = "Agent:architect" if name == "Agent" and is_architect_call(inp) else name
                    groups[tid] = as_key(message.get("id")) or as_key(e.get("uuid")) or tid
                    stats["tools"][name] += 1
                    sig = name + json.dumps(inp, sort_keys=True)
                    stats["calls"][sig] += 1
                    dup = "  [REPEAT of earlier identical call]" if stats["calls"][sig] > 1 else ""
                    steps.append((dt, "CALL", f"CALL {name}: {fmt_input(name, inp)}{dup}"))
                elif kind == "tool_result":
                    err = b.get("is_error")
                    stats["errors"] += bool(err)
                    tid = as_key(b.get("tool_use_id"))
                    tool = names.get(tid, "?")
                    text = result_text(b.get("content"))
                    if tool == "Agent:architect" and not err:
                        meta = as_dict(e.get("toolUseResult"))
                        aid = as_key(meta.get("agentId")) or tid
                        hb = meta.get("handbackReport")
                        hb = hb.get("text") if isinstance(hb, dict) else hb
                        hb = hb if isinstance(hb, str) else None
                        if "Verdict" not in text:
                            text = hb if hb and "Verdict" in hb else handbacks.pop(aid, text)
                        group = groups.get(tid, aid)
                    if tool == "Agent:architect" and not err and "Verdict" in text:
                        add_report(dt, text, group, aid)
                    else:
                        if tool == "Agent:architect" and not err:
                            waiting[aid] = group  # its report may still arrive as a hand-back message
                        # subagent reports are the substance of delegated work: keep more of them
                        n = max(result_chars, 4000) if tool.startswith("Agent") else result_chars
                        tag = f"RESULT[{tool}{' ERROR' if err else ''}]"
                        steps.append((dt, "RESULT", f"{tag}: {clip(text, n)}"))
                elif e["type"] == "assistant" and is_update(b):
                    # a status update the person saw (an Executor response can be written in one); reasoning is
                    # left out, whether the app kept its text or not
                    txt = as_text(b.get("thinking")).strip()
                    if txt:
                        steps.append((dt, "AGENT", f"AGENT (status update): {clip(txt, 2500)}"))
                dt = 0
            if len(steps) == before:
                prev = last_step_time
    return steps


def subagent_files(path):
    """The session's subagent transcripts, from every project folder it used, oldest first."""
    sid = os.path.basename(path)[:-len(".jsonl")]
    found = {}
    for d in [path[:-len(".jsonl")]] + glob.glob(f"{PROJECTS}/*/{sid}"):
        for sf in glob.glob(os.path.join(d, "subagents", "*.jsonl")):
            found.setdefault(os.path.basename(sf), sf)
    return sorted(found.values(), key=os.path.getmtime)


def model_summary(st):
    """'claude-opus-5-5 at medium (152 replies)', with the step where each later pair first appears."""
    pairs = st.get("models") or {}
    first = st.get("model_first") or {}
    parts = []
    for (model, effort), n in sorted(pairs.items(), key=lambda kv: first.get(kv[0], 0)):
        where = f", from step {first[(model, effort)]}" if len(pairs) > 1 else ""
        parts.append(f"{model} at {effort} effort ({n} replies{where})")
    return "; ".join(parts) or "not recorded"


def subagent_line(sf):
    """One line for a subagent: who, what it was asked, how long, how much it did."""
    try:
        with open(sf[:-len(".jsonl")] + ".meta.json", encoding="utf-8") as f:
            meta = as_dict(json.load(f))
    except Exception:
        meta = {}
    st = {"first": None, "last": None, "tools": Counter(), "calls": Counter(), "errors": 0}
    parse(sf, 0, st, sidechain_ok=True)
    wall = (st["last"] - st["first"]).total_seconds() if st["first"] else 0
    return (f"- {meta.get('agentType', '?')}: {meta.get('description', os.path.basename(sf))}: "
            f"{wall/60:.1f} min, {sum(st['tools'].values())} tool calls, {st['errors']} errors; "
            f"{model_summary(st)}")


def fit(steps, max_chars, keep_recent=40):
    """Shorten older steps until the total fits. USER and REVIEW steps, and the most recent steps, stay whole."""
    total = sum(len(s) for _, _, s in steps)
    if total <= max_chars:
        return steps, False
    out = list(steps)
    for i in range(max(0, len(out) - keep_recent)):
        if total <= max_chars:
            break
        dt, kind, s = out[i]
        if kind not in ("USER", "REVIEW") and len(s) > 240:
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
                    help="append each subagent transcript in full (by default: one line per subagent)")
    a = ap.parse_args()
    path = a.transcript or find_transcript()

    stats = {"first": None, "last": None, "tools": Counter(), "calls": Counter(), "errors": 0}
    steps = parse(path, a.result_chars, stats, sidechain_ok=False)
    main_models = model_summary(stats)  # before any subagent transcript is added to the same stats
    wall = (stats["last"] - stats["first"]).total_seconds() if stats["first"] else 0
    sub_files = subagent_files(path)
    if a.include_subagents:
        for sf in sub_files:
            steps.append((0, "EVENT", f"===== SUBAGENT TRANSCRIPT {os.path.basename(sf)} ====="))
            steps += parse(sf, a.result_chars, stats, sidechain_ok=True)
    steps, shortened = fit(steps, a.max_chars)

    tools, calls = stats["tools"], stats["calls"]
    out = [f"# Session digest\nsource: {path}\nsteps: {len(steps)}  wall time: {wall/60:.1f} min  "
           f"tool calls: {sum(tools.values())}  errors: {stats['errors']}"]
    out.append("tool counts: " + ", ".join(f"{k}={v}" for k, v in tools.most_common()))
    out.append("model and effort (main session): " + main_models)
    reps = sum(v - 1 for v in calls.values() if v > 1)
    if reps:
        out.append(f"repeated identical calls: {reps}")
    # a gap before a USER step is the agent waiting on the person, and one before an EVENT is waiting on
    # background work: neither is agent speed
    slow = sorted(((d, i) for i, (d, k, _) in enumerate(steps, 1) if d > 0 and k not in ("USER", "EVENT")),
                  reverse=True)[:5]
    if slow:
        out.append("largest agent-side gaps before a step (model time or slow tool): " +
                   ", ".join(f"step {i} ({d:.0f}s)" for d, i in slow))
    waits = sum(d for d, k, _ in steps if k == "USER")
    if waits:
        out.append(f"time waiting on the user: {waits/60:.1f} min (excluded from the gaps above)")
    background = sum(d for d, k, _ in steps if k == "EVENT")
    if background:
        out.append(f"time waiting on background work (task notifications, agents' reports): {background/60:.1f} min")
    reports = [i for i, (_, k, s) in enumerate(steps, 1) if k == "REVIEW" and s.startswith("REVIEW (architect's")]
    relays = [i for i, (_, k, s) in enumerate(steps, 1) if k == "REVIEW" and not s.startswith("REVIEW (architect's")]
    # count reports, one per reply that started the architect (a deep review's two reports are one review).
    # Only where no report was found (an older background run) fall back to the relays: a later message can
    # quote both "Verdict" and "Executor response" without being a relay, so they over-count
    earlier = len(set(stats["review_groups"])) or len(relays)
    if earlier:
        out.append(f"earlier architect reviews in this session: {earlier} (kept whole; check what became of each "
                   "finding): reports at " + (", ".join(f"step {i}" for i in reports) or "none") +
                   "; executor responses at " + (", ".join(f"step {i}" for i in relays) or "none"))
    out.append(f"this review is number {earlier + 1} in this session: number its findings R{earlier + 1}.C1, "
               f"R{earlier + 1}.S1 and so on")
    if sub_files:
        out.append(f"subagents ({len(sub_files)}" + (", transcripts appended in full" if a.include_subagents
                   else "; --include-subagents appends their transcripts") + "):")
        out.extend(subagent_line(sf) for sf in sub_files)
    size = sum(len(s) for _, _, s in steps)
    if shortened and size > a.max_chars:
        # requests, reviews and the last 40 steps are never shortened, so the steps can stay over the limit
        out.append(f"older steps were shortened, but the steps are still {size} chars, over the {a.max_chars} asked "
                   "for: requests, reviews and the last 40 steps are kept whole; the raw transcript has everything")
    elif shortened:
        out.append(f"older steps were shortened to fit {a.max_chars} chars; the raw transcript has them in full")
    out.append("note: the agent's private reasoning is not stored; judge decisions by visible actions and stated rationale.\n")
    for i, (d, _, s) in enumerate(steps, 1):
        out.append(f"[{i}] (+{d:.0f}s) {s}" if d >= 1 else f"[{i}] {s}")
    # a string clipped mid-emoji (a lone surrogate) can't be written as UTF-8: it becomes "?"
    text = ("\n".join(out) + "\n").encode("utf-8", "replace").decode("utf-8")
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"wrote {a.out} ({len(text)} chars, {len(steps)} steps)")
    else:
        # a terminal or pipe whose encoding can't hold a character (a C or cp1252 locale) shows "?" for it
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(errors="replace")
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
