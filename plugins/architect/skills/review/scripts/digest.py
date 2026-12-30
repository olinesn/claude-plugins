#!/usr/bin/env python3
"""Condense a Claude Code session transcript (.jsonl) into a readable timeline
for the architect agent.

Usage:
  digest.py [TRANSCRIPT.jsonl] [--out PATH] [--result-chars N] [--max-chars N]
            [--include-subagents] [--arbiter | --audit-key | --outside]
            [--review ID] [--reports ID,ID]

With no transcript argument, finds <config>/projects/*/$CLAUDE_CODE_SESSION_ID.jsonl, where <config> is
$CLAUDE_CONFIG_DIR, or ~/.claude when that is not set.
If the session id is set but no file matches, it exits rather than guess.

Output: a header with stats (wall time, tool-call counts, errors, repeated
calls, slowest gaps, earlier architect reviews, tokens and list-price cost per model and effort, prompt sizes,
the subagents' cost) followed by numbered steps. Step
numbers are stable, so the architect can cite them as evidence ("step 42").
USER steps and earlier architect reviews (REVIEW) are never shortened, beyond a 20,000-character guard against a
runaway message.

A session forked (--fork-session) after a compaction has a transcript that starts at the compaction. The digest puts
the record from before it first, from the transcript of the session it came from (named by the fork's derived-from
line), and says which steps are the session's and where the fork's own record starts.

An audit (/architect:review audit) is deep's two reviewers (and an outside opinion, where this machine runs one),
then an arbiter that judges their reports. All are one review, with one number: the skill gives a deep review
or an audit an id, which each of its calls carries and --review names. --arbiter writes the digest the
arbiter reads, to a temp file named arbiter-digest-*.md unless --out names one (the arbiter has no shell, so the
session writes it and gives the arbiter its path): the reports move to the end as Reviewer A, B (and C), in an order
fixed by a hash (random, but the same on every run), with who wrote which hidden: every reviewer's call and subagent
line, in any review, and what the session wrote from the audit's first reviewer call to the end of the record. It
writes nothing when it finds fewer than two reviewers' reports; --reports ID,ID names the calls whose reports to judge,
where the review ids don't tell. --audit-key prints which was which, for the session to
record once the arbiter has reported: for the reports the latest --arbiter run judged, by the same --review and --reports. If the
session saw the key (in a tool's output) after the audit's reviewers started (an arbiter run again after it, say), the
arbiter's digest warns at the top that the audit is no longer blind.

--outside writes the digest an outside opinion reads (outside_opinion.py passes it, with the --review it was given): it
is part of the review whose reviewers it runs beside, also when they have reported before it starts, so it gets that
review's number and their reports are hidden, as from one another.
"""
import base64, binascii, hashlib, json, os, re, shlex, sys, glob, argparse, tempfile
from collections import Counter
from datetime import datetime, timezone

REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
PROJECTS = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects")
HERE = os.path.dirname(os.path.abspath(__file__))

# API list prices, dollars per million tokens: input, cache write (5-minute), cache write (1-hour), cache read, output.
# Source: https://platform.claude.com/docs/en/about-claude/pricing (US-only inference, batch and fast mode left out).
# Haiku 5.5 is priced by prompt length: a call whose prompt (input, cache writes and cache reads together) is over
# 100,000 tokens pays its second row for the whole call. Update the date when you check the page again.
PRICES_CHECKED = "23 December 2026"
PRICES = {
    "claude-fable-5-2": [(None, (8, 10, 16, 0.20, 40))],
    "claude-opus-5-6": [(None, (4, 5, 8, 0.20, 20))],
    "claude-opus-5-5": [(None, (4, 5, 8, 0.20, 20))],
    "claude-sonnet-5-6": [(None, (2, 2.5, 4, 0.10, 10))],
    "claude-sonnet-5-5": [(None, (2, 2.5, 4, 0.10, 10))],
    "claude-haiku-5-5": [(100_000, (0.10, 0.125, 0.20, 0.01, 0.50)), (None, (0.50, 0.625, 1, 0.05, 2.50))],
}
LARGE_PROMPT = 100_000  # the rubric flags a session whose calls start above this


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


# A session forked (--fork-session) after a compaction gets a transcript that starts at that compaction:
# the record from before it stays in the transcript of the session it came from, which a derived-from line names.
# That record, up to the same compaction's boundary line (the same uuid in both), comes first, so a review of the
# fork reads the whole session, as a review of the session itself would.
SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")


def read_lines(path):
    # a line cut mid-character (the app was still writing it) is replaced, not fatal
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.readlines()


def entry(line):
    try:
        e = json.loads(line)
    except Exception:
        return None
    return e if isinstance(e, dict) else None


def opening_compaction(lines):
    """The compaction boundary a transcript starts at, when no message comes before it; else None."""
    for line in lines:
        e = entry(line) or {}
        if e.get("subtype") == "compact_boundary":
            return e
        if e.get("type") in ("user", "assistant"):
            return None
    return None


def origin_ids(lines, path):
    """The sessions a transcript names as the ones it came from (by fork or compaction), in the order named."""
    own, ids = os.path.basename(path)[:-len(".jsonl")], []
    for line in lines:
        e = entry(line) if '"derived-from"' in line else None
        if not e or e.get("type") != "derived-from":
            continue
        for s in e.get("sessions") if isinstance(e.get("sessions"), list) else []:
            sid = as_dict(s).get("id")
            if (as_dict(s).get("type") == "claude_code_session" and isinstance(sid, str) and sid != own
                    and SESSION_ID.fullmatch(sid) and sid not in ids):
                ids.append(sid)
    return ids


def origin_files(sid, near):
    """Session sid's transcript: in the same project folder as the fork first, then in any other."""
    here = os.path.join(os.path.dirname(near), sid + ".jsonl")
    if os.path.isfile(here):
        return [here]
    return sorted(glob.glob(f"{PROJECTS}/*/{sid}.jsonl"), key=os.path.getmtime, reverse=True)


def boundary_at(lines, start):
    """Where the compaction a fork starts at is in its origin's lines: the boundary line with the same uuid."""
    uid = start.get("uuid")
    if not isinstance(uid, str) or not uid:
        return None
    for i, line in enumerate(lines):
        if uid in line:
            e = entry(line) or {}
            if e.get("uuid") == uid and e.get("subtype") == "compact_boundary":
                return i
    return None


def uuid_of(line):
    u = (entry(line) or {}).get("uuid")
    return u if isinstance(u, str) else None


def stitched(path, lines=None, seen=()):
    """The transcript's lines with the record from before its opening compaction put first, when it starts at one.
    Returns (lines, where the transcript's own lines start, where the fork's own record starts, the earlier
    transcripts used (oldest first), and None, or, when the record before the compaction was not found, the sessions
    it names). A fork holds copies of what the session did after the compaction, up to the fork, with the same
    uuids: its own record starts at its first line the session's transcript doesn't have. The messages the app keeps
    across a compaction are in both, before the boundary in the origin and after the summary in the fork: the
    fork's copies are left out, so each shows once, as it does in the session's own transcript."""
    lines = read_lines(path) if lines is None else lines
    start = opening_compaction(lines)
    if start is None or len(seen) > 8:
        return lines, 0, None, [], None
    ids = origin_ids(lines, path)
    for sid in ids:
        for origin in origin_files(sid, path):
            if origin == path or origin in seen:
                continue
            try:
                olines = read_lines(origin)
            except OSError:
                continue
            cut = boundary_at(olines, start)
            if cut is None:
                continue
            earlier, _, _, sources, missing = stitched(origin, olines[:cut], seen + (path,))
            kept = {u for u in map(uuid_of, earlier) if u}
            known = kept | {u for u in map(uuid_of, olines[cut:]) if u}
            own = [(line, u) for line, u in zip(lines, map(uuid_of, lines)) if u not in kept]
            fork = next((i for i, (_, u) in enumerate(own) if u and u not in known), None)
            own = [line for line, _ in own]
            return (earlier + own, len(earlier), None if fork is None else len(earlier) + fork,
                    sources + [origin], missing)
    return lines, 0, None, [], ids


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
# The app also writes some user messages itself: the summary that continues a compacted session, the note that the
# person interrupted a request (their action, not their words), a skill's text (the person's command is its own
# message), a hook's note, and its own prompts. It marks most with isMeta; these starts are for those it doesn't.
EVENT_STARTS = ("<task-notification>", "<agent-message", "Another Claude session sent a message",
                "[SYSTEM NOTIFICATION", "<local-command-caveat>",
                "This session is being continued from a previous conversation", "[Request interrupted by user",
                "Base directory for this skill:", "Stop hook feedback:", "[Your previous response had no visible output")


def is_event(text):
    return text.lstrip().startswith(EVENT_STARTS) or "[SYSTEM NOTIFICATION - NOT USER INPUT]" in text[:300]


# An earlier architect review: the architect's own report (its Agent result), and the executor's relay of it,
# which ends with an "Executor response". The next review checks what became of each finding, so both are
# kept whole, and so is what the person wrote. REVIEW_CHARS only guards against a runaway message.
REVIEW_CHARS = 20_000


def review_kind(inp):
    """"architect" for the reviewer ("architect:architect", or "architect" where installed without the plugin
    prefix), "arbiter" for an audit's arbiter ("architect:arbiter"), None for any other agent, such as
    architect:retro."""
    kind = str(inp.get("subagent_type", "")).split(":")[-1]
    return kind if kind in ("architect", "arbiter") else None


def is_architect_call(inp):
    return review_kind(inp) == "architect"


# the reports an audit's arbiter judges: the two architects', and an outside opinion's where this machine runs one
JUDGED = ("architect", "outside")


def without_heredocs(command):
    """The command without its here-documents' bodies: text it writes or passes on, not commands it runs."""
    out, end = [], None
    for line in command.split("\n"):
        if end is not None:
            end = None if line.strip() == end else end
            continue
        out.append(line)
        m = re.search(r"<<-?\s*['\"]?(\w+)['\"]?", line)
        end = m.group(1) if m else None
    return "\n".join(out)


def script_words(command, script):
    """The words after a script's name in the simple command that runs it with Python, or None when the command only
    names it (a grep pattern, a cat, a here-document's text)."""
    lexer = shlex.shlex(without_heredocs(command).replace("\\\n", " ").replace("\n", " ; "), posix=True,
                        punctuation_chars=True)
    lexer.whitespace_split, lexer.commenters = True, ""
    words, part = list(lexer), []
    for w in [*words, ";"]:
        if w and not set(w) <= set(";&|()"):
            part.append(w)
            continue
        for i, x in enumerate(part):
            if x.endswith(script) and re.split(r"[/\\]", x)[-1] == script and any(
                    re.match(r"(?:python[\d.]*|py)(?:\.exe)?$", re.split(r"[/\\]", y)[-1]) for y in part[:i]):
                return part[i + 1:]
            if x == "-c" and i + 1 < len(part) and script in part[i + 1]:
                inner = script_words(part[i + 1], script)  # bash -c "python3 …"
                if inner is not None:
                    return inner
        part = []
    return None


def option(words, name):
    """The value a command's words give an option (--name value, --name=value), or None."""
    for i, w in enumerate(words):
        if w == name and i + 1 < len(words):
            return words[i + 1]
        if w.startswith(name + "="):
            return w.split("=", 1)[1]
    return None


def runs_outside(name, inp):
    """Whether a tool call runs outside_opinion.py, in either mode."""
    cmd = as_text(inp.get("command")) if name == "Bash" else ""
    try:
        return "outside_opinion.py" in cmd and script_words(cmd, "outside_opinion.py") is not None
    except ValueError:  # quotes that don't close
        return True


def is_audit_outside(name, inp):
    """An audit's outside opinion: the Bash call that runs outside_opinion.py --mode audit. Its output is a third
    report for the arbiter. In deep mode the outside opinion is the session's to relay, as any command's output."""
    cmd = as_text(inp.get("command")) if name == "Bash" else ""
    if "outside_opinion.py" not in cmd:
        return False
    try:
        return option(script_words(cmd, "outside_opinion.py") or [], "--mode") == "audit"
    except ValueError:  # quotes that don't close: take a command that looks like one, so no report goes unhidden
        return re.search(r"--mode[= ]+[\"']?audit\b", cmd) is not None


# The id the skill gives a deep review or an audit (SKILL.md step 2): a line of each reviewer's and the arbiter's
# brief, and --review for the outside opinion and this script. Calls with one id are one review, whenever they started
REVIEW_ID = re.compile(r"(?mi)^\W*Review id\b[^\w\n]+([\w-]{4,64})\b")


def given_id(words):
    """The review id a command's words give --review, or None: also where they hold a shell variable, whose value the
    transcript doesn't show (the call's review is then its reply's)."""
    rid = option(words, "--review")
    return rid if rid and re.fullmatch(r"[\w-]{4,64}", rid) else None


def review_id(name, inp):
    """The review id a reviewer's call carries, or None (a quick or standard review, or an older transcript)."""
    if name != "Bash":
        m = REVIEW_ID.search(as_text(inp.get("prompt")))
        return m.group(1) if m else None
    try:
        return given_id(script_words(as_text(inp.get("command")), "outside_opinion.py") or [])
    except ValueError:
        return None


def outside_report(text, review=None):
    """The outside opinion's report between the lines outside_opinion.py --review puts around it, or None: a command
    that only looks at its output file (ls, wc, tail) shows no such first line. With no review, whichever it names."""
    named = re.escape(review) if review else r"[^\n]+"
    m = re.search(rf"(?m)^\[outside opinion for review ({named})\][ \t]*$\n?", text)
    if not m:
        return None
    body = text[m.end():]
    end = body.rfind(f"[end of the outside opinion for review {m.group(1)}]")
    return (body[:end] if end >= 0 else body).strip("\n")


# A command sent to the background (the session's run_in_background, or the person's Ctrl+B) returns at once: its
# result only says where its output goes, and the output is read from that file later
BACKGROUNDED = re.compile(r"\A\s*Command\b[^\n]{0,60}\bbackground(?:ed)?\b[^\n]{0,30}\bwith ID: (\w+)")


def is_outside_report(text):
    # outside_opinion.py prints "off" when this machine hasn't turned it on, and "outside opinion: ..." when it failed;
    # sent to the background, its call's result is only a launch notice
    t = text.strip()
    return bool(t) and t != "off" and not t.startswith("outside opinion:") and not BACKGROUNDED.match(t)


def background_task(e, text):
    """The task id of a Bash call sent to the background, from its result (the app's backgroundTaskId, or the launch
    notice), or ""."""
    task = as_text(as_dict(e.get("toolUseResult")).get("backgroundTaskId")).strip()
    m = BACKGROUNDED.match(text.strip())
    return task if re.fullmatch(r"\w+", task) else m.group(1) if m else ""


def reads_output(name, inp, task):
    """Whether a tool call reads a background task's output: a Read of its output file, a command that names the
    file (cat, tail), or an output tool given its id (TaskOutput, BashOutput)."""
    path = re.compile(r"[/\\]tasks[/\\]" + re.escape(task) + r"\.output\b")
    if name == "Read":
        return bool(path.search(as_text(inp.get("file_path"))))
    if name == "Bash":
        return bool(path.search(as_text(inp.get("command"))))
    return name.endswith("Output") and task in [v for v in inp.values() if isinstance(v, str)]


def task_output(name, text):
    """A background task's output as the tool that read it shows it: without a Read's line numbers, or an output
    tool's wrapping."""
    text = REMINDER.sub("", text)
    m = re.search(r"<(output|stdout)>\n?(.*?)\n?</\1>", text, re.S)
    if m:
        return m.group(2)
    return re.sub(r"(?m)^ *\d+\t", "", text) if name == "Read" else text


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


# what every reviewer's report has: its Verdict, or in an approach review its Approach section, which opens with one of
# two lines (approach-review.md). A session shows that section word for word, sometimes without its heading
REPORT_MARK = re.compile(r"Verdict|^[ \t]*#+ Approach\b|\*\*The one change:|\*\*No change to the approach\.", re.M)


def is_report(text):
    return REPORT_MARK.search(text) is not None


def is_review_relay(text):
    # the relay carries the report in full (an approach review's: its first section) and ends with the executor's answers
    return is_report(text) and "Executor response" in text


def is_review_response(text):
    # the executor's answers alone, by finding id: SKILL.md step 5 says not to paste a report that came as a message
    m = re.search(r"(?m)^\W*Executor response\b", text)
    return m is not None and re.search(r"\bR\d+\.[A-Z]+\d+\b", text[m.end():]) is not None


SUMMARY_AFTER_RECORD = ("SUMMARY (the app compacted the session here: the steps above are its record before this "
                        "point; from here the session worked from this summary, written by its own model)")


# The app's text when a skill already loaded is called again: a marker line, then the skill's text or its dynamic
# output, and the arguments on an ARGUMENTS: line where the app gives them (in the same block or a later one of the
# same message). Three real sessions had none
RELOAD = "(Re-invocation of /architect:review"


def reload_text(first, blocks):
    """The step for the app's re-invocation message: its marker line, and its arguments where it gives them."""
    whole = "\n".join(as_text(x.get("text")) for x in blocks if isinstance(x, dict) and x.get("type") == "text")
    args = re.findall(r"(?m)^ARGUMENTS:[ \t]*(.*)$", whole)
    return first.splitlines()[0] + (f"\nARGUMENTS: {args[-1].strip()}" if args else "")


# digest.py --arbiter's own output: a run that wrote the arbiter's digest (a command that only names the flag prints
# no such line)
WROTE = re.compile(r"(?m)^wrote .+ \(\d+ chars, \d+ steps\)")


def parse(path, result_chars, stats, sidechain_ok, lines=None, marks=None):
    """Return a list of steps: (gap_seconds, kind, text).
    kind: USER (the person), EVENT, AGENT, CALL, RESULT, REVIEW (an earlier architect report or its relay), BRIEF
    (a subagent's brief, in its own transcript), SUMMARY (a compaction's summary).
    lines: the transcript's lines, when stitched() put an earlier record first; marks: {line index: name}, the step
    each named line starts at, kept in stats[name]."""
    steps, names, prev, replies = [], {}, None, set()
    # earlier reviews: which assistant reply started each architect call (a deep review starts two in one
    # reply, and they are one review), the call still waiting for its report under its agent id, the ids whose
    # report is already a step, and hand-back messages seen before their call's result
    groups, waiting, reported, handbacks = {}, {}, set(), {}
    # the agent ids whose call has returned, and each report-shaped hand-back that came before its call's result, by
    # agent id: (its step's index, its text). It can't be told from another agent's until that result comes
    ended, early = set(), {}
    # each review call by its tool_use id: kind (architect or arbiter), review group, input, CALL step and agent id;
    # and each report that became a step. An audit's arbiter starts in a later reply than the two reviewers it
    # judges: its call joins the latest architect call's group, so the three are one review with one number
    review_calls = stats.setdefault("review_calls", {})
    reports = stats.setdefault("reports", [])
    last_group = [None]
    # an audit's outside opinion sent to the background: its call by task id, the calls that read its output, and
    # the tasks whose report is already a step; and the runs of digest.py --arbiter (a Bash call naming it, by tool id)
    background, reading, read_done = {}, {}, set()
    arbiter_runs, arbiter_cmds = stats.setdefault("arbiter_runs", []), {}
    # the steps that show the outside opinion's background output without being its report (an ls, a tail)
    looks = stats.setdefault("outside_looks", [])

    def add_report(dt, text, call, at=None, message=False):
        """The report as a REVIEW step: a new one, or the step at index at (where its hand-back came, before its
        call's result). message: the text is a hand-back message or a task notification, with its wrapper."""
        call["empty"] = False
        who = "the outside opinion" if call["kind"] == "outside" else call["kind"]
        step = (dt, "REVIEW", f"REVIEW ({who}'s report): {clip(text, REVIEW_CHARS)}")
        if at is None:
            steps.append(step)
        else:
            steps[at] = step
        r = {"step": len(steps) if at is None else at + 1, "group": call["group"], "kind": call["kind"],
             "aid": call["aid"], "tid": call["tid"], "text": text, "message": message}
        # in the order they came: one placed where its hand-back came goes before those that came after it
        reports.insert(sum(x["step"] < r["step"] for x in reports), r)
        reported.add(call["aid"])

    def handback(dt, text):
        """True if text is an architect's hand-back (or task notification) that is now a REVIEW step, or a repeat
        of one."""
        m = HANDBACK.search(text[:400])
        if not m:
            return False
        aid = m.group(1) or m.group(2).strip()
        if aid in reported or early.get(aid, (None, None))[1] == text:
            return True
        if aid in waiting and is_report(text):
            add_report(dt, text, waiting.pop(aid), message=True)
            return True
        if aid in waiting and text.startswith("<task-notification>") and "<status>" in text:
            # a background call's task notification, with its status, comes when it ends: without a report (it
            # failed, was stopped, or could not find the transcript), it may be started again, as a foreground call
            # that ended so may. A message that only quotes its task id ends nothing
            waiting[aid]["empty"] = True
        if m.group(1) and is_report(text) and aid not in ended and aid not in early:
            # an agent's report handed back before its call's result: the step it now takes (an event, showing its
            # first lines) becomes the report's step if that result is a reviewer's
            early[aid] = (len(steps), text)
        handbacks[aid] = text
        return False
    briefed = not sidechain_ok  # only a subagent's transcript starts with messages handed on to it
    # a line cut mid-character (the app was still writing it) is replaced, not fatal
    with open(path, encoding="utf-8", errors="replace") as f:
        for i, line in enumerate(f if lines is None else lines):
            if marks and i in marks:
                stats[marks[i]] = len(steps) + 1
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
                # its tokens: every line of a reply repeats the reply's usage, which can still grow while it is
                # written, so each count keeps its largest value
                usage = as_dict(message.get("usage"))
                if usage and reply is not None:
                    pair = (as_text(message.get("model")) or "?", as_text(e.get("effort")) or "?")
                    seen = stats.setdefault("usage", {}).setdefault(reply, [pair, [0] * 5])
                    seen[1] = [max(x, y) for x, y in zip(seen[1], tokens_of(usage))]
                    # fast mode and US-only inference cost more than the table's standard prices
                    if as_text(usage.get("speed")) not in ("", "standard") or as_text(usage.get("inference_geo")) == "us":
                        stats.setdefault("dearer", set()).add(reply)
            briefed = briefed or not queued
            # in a subagent's transcript, the user's earlier messages come before its brief, with the times they were
            # first sent at, often long before it started: its clock starts at the brief
            t = ts(e.get("timestamp", "")) if briefed else None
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
                    if e["type"] == "user" and txt.startswith(RELOAD):
                        txt = reload_text(txt, blocks)
                    # a subagent's transcript opens with its brief: a sidechain user message, not the person
                    compacted = e.get("isCompactSummary") or txt.startswith(EVENT_STARTS[5])
                    who = ("AGENT" if e["type"] == "assistant" else
                           "SUMMARY" if compacted else
                           "EVENT" if is_event(txt) or e.get("isMeta") is True else
                           "BRIEF" if e.get("isSidechain") else "USER")
                    if who == "EVENT" and handback(dt, txt):
                        pass
                    elif who == "AGENT" and is_review_relay(txt):
                        steps.append((dt, "REVIEW", f"REVIEW (executor's relay and response): {clip(txt, REVIEW_CHARS)}"))
                    elif who == "AGENT" and reports and is_review_response(txt):
                        steps.append((dt, "REVIEW", f"REVIEW (executor's response): {clip(txt, REVIEW_CHARS)}"))
                    else:
                        # a compaction's summary is what the session worked from after it; where the record before
                        # it is missing, it is all that's left of the start, the person's brief included
                        n = {"USER": REVIEW_CHARS, "AGENT": 2500, "EVENT": 600, "BRIEF": 4000,
                             "SUMMARY": 2 * REVIEW_CHARS}[who]
                        summary = (SUMMARY_AFTER_RECORD if steps else
                                   "SUMMARY (the app compacted the session: its record before this point is only "
                                   "this summary, written by the session's own model)")
                        label = {"BRIEF": "BRIEF (to the subagent)", "SUMMARY": summary}.get(who, who)
                        steps.append((dt, who, f"{label}: {clip(txt, n)}"))
                elif kind == "tool_use":
                    name, inp, tid = as_text(b.get("name")) or "?", as_dict(b.get("input")), as_key(b.get("id"))
                    kind = review_kind(inp) if name == "Agent" else "outside" if is_audit_outside(name, inp) else None
                    names[tid] = f"{name}:{kind}" if kind else name
                    groups[tid] = as_key(message.get("id")) or as_key(e.get("uuid")) or tid
                    if kind == "architect":
                        last_group[0] = groups[tid]
                    elif kind == "arbiter" and last_group[0] is not None:
                        groups[tid] = last_group[0]
                    stats["tools"][name] += 1
                    stats.setdefault("tool_ids", set()).add(tid)
                    sig = name + json.dumps(inp, sort_keys=True)
                    stats["calls"][sig] += 1
                    dup = "  [REPEAT of earlier identical call]" if stats["calls"][sig] > 1 else ""
                    steps.append((dt, "CALL", f"CALL {name}: {fmt_input(name, inp)}{dup}"))
                    if kind:
                        review_calls[tid] = {"kind": kind, "group": groups[tid], "input": inp, "tid": tid,
                                             "call_step": len(steps), "aid": tid, "review": review_id(name, inp),
                                             "reply": groups[tid]}
                    if runs_outside(name, inp):
                        stats["outside_reply"] = groups[tid]  # the reply that ran the outside opinion last
                    for task in background:
                        if reads_output(name, inp, task):
                            reading[tid] = task
                    if name == "Bash" and "--arbiter" in as_text(inp.get("command")):
                        arbiter_cmds[tid] = (len(steps), as_text(inp.get("command")))
                elif kind == "tool_result":
                    err = b.get("is_error")
                    stats["errors"] += bool(err)
                    tid = as_key(b.get("tool_use_id"))
                    tool = names.get(tid, "?")
                    text = result_text(b.get("content"))
                    if tid in arbiter_cmds and not err and WROTE.search(text):
                        step, command = arbiter_cmds.pop(tid)
                        arbiter_runs.append({"step": step, "command": command})
                    told = None  # the outside opinion's call, when this result is its report
                    if tool == "Bash:outside" and not err:
                        task = background_task(e, text)
                        if task:
                            # sent to the background: its report is in the task's output, judged where the
                            # session reads it, and missing until then
                            background[task] = review_calls[tid]
                            review_calls[tid]["background"] = task
                        else:
                            report = outside_report(text, review_calls[tid]["review"])
                            if report is not None:
                                told, text = review_calls[tid], report
                            elif not review_calls[tid]["review"] and is_outside_report(text):
                                told = review_calls[tid]
                    task = reading.pop(tid, None)
                    if task is not None:
                        rid = background[task]["review"]
                        # a Read shows line numbers; nothing else is unwrapped, since the report has its own marks
                        report = outside_report(re.sub(r"(?m)^ *\d+\t", "", text) if tool == "Read" else text, rid)
                        if report is None and not rid:
                            report = task_output(tool, text)
                            report = report if is_outside_report(report) else None
                        if task in read_done and (report is not None or not rid):
                            # the report is a step already: shown again here, it would say which judged report it is
                            text = ("the outside opinion's output, read again (its report is shown once, where first "
                                    "read)")
                        elif report is not None and not err:
                            told, text = background[task], report
                            read_done.add(task)
                        else:
                            looks.append(len(steps) + 1)
                    outside = told is not None and last_group[0] is not None
                    if outside:
                        # an audit's outside opinion: a third report the arbiter judges, in the review whose
                        # reviewers were started last (the skill runs it in the same reply as theirs)
                        call = told
                        if call["group"] != last_group[0] and not any(
                                c["group"] == call["group"] and c["kind"] == "architect" for c in review_calls.values()):
                            call["group"] = last_group[0]
                    review = tool in ("Agent:architect", "Agent:arbiter") and not err
                    # the agent whose call this result ends: a hand-back from it from now on is no early one
                    agent = as_key(as_dict(e.get("toolUseResult")).get("agentId"))
                    ended.add(agent)
                    placed = None  # the step of its report, when its hand-back came before this result
                    by_message = False  # the report's text is a hand-back message's
                    if err and tid in review_calls:
                        review_calls[tid]["failed"] = True  # no report will come
                        # its agent id, which its error's footer can show, is hidden as a reviewer's is
                        review_calls[tid]["aid"] = as_key(as_dict(e.get("toolUseResult")).get("agentId")) or tid
                    if review:
                        meta = as_dict(e.get("toolUseResult"))
                        aid = as_key(meta.get("agentId")) or tid
                        call = review_calls.setdefault(tid, {"kind": tool.split(":")[1], "group": groups.get(tid, aid),
                                                             "input": {}, "tid": tid, "call_step": None, "review": None})
                        call["aid"] = aid
                        hb = meta.get("handbackReport")
                        hb = hb.get("text") if isinstance(hb, dict) else hb
                        hb = hb if isinstance(hb, str) else None
                        if aid in early:
                            # its report was handed back before this result: the step where it came becomes the
                            # report's, in place of the event that showed its first lines, and this result is its
                            # call's end, as when the hand-back comes after it
                            placed, report = early.pop(aid)
                            handbacks.pop(aid, None)
                            # the report itself from the result where it has one (in its text, or on its
                            # handbackReport), as when no hand-back came first: the message has lost what the report
                            # quotes between <system-reminder> tags
                            whole = text if is_report(text) else hb if hb and is_report(hb) else None
                            add_report(steps[placed][0], whole or report, call, placed, message=whole is None)
                        elif not is_report(text):
                            by_message = not (hb and is_report(hb)) and aid in handbacks
                            text = hb if hb and is_report(hb) else handbacks.pop(aid, text)
                    else:
                        early.pop(agent, None)  # another agent's hand-back stays an event
                    if outside or (review and placed is None and is_report(text)):
                        add_report(dt, text, call, message=by_message)
                    elif placed is None or not is_report(text):
                        # a reviewer whose report is already a step stays reported: its result line written again
                        # (the app can write one twice) doesn't make it one that ended without a report, which the
                        # next review with its description would be taken to rerun
                        if review and aid not in reported:
                            waiting[aid] = call  # its report may still arrive as a hand-back message
                            # until it does, a call that finished without one may be started again
                            call["empty"] = meta.get("status") != "async_launched"
                        # subagent reports are the substance of delegated work: keep more of them
                        n = max(result_chars, 4000) if tool.startswith("Agent") else result_chars
                        tag = f"RESULT[{tool}{' ERROR' if err else ''}]"
                        steps.append((dt, "RESULT", f"{tag}: {clip(text, n)}"))
                elif e["type"] == "assistant" and is_update(b):
                    # a status update the person saw (an Executor response can be written in one); reasoning is
                    # left out, whether the app kept its text or not
                    txt = as_text(b.get("thinking")).strip()
                    if txt and reports and is_review_response(txt):
                        steps.append((dt, "REVIEW", "REVIEW (executor's response, in a status update): " +
                                      clip(txt, REVIEW_CHARS)))
                    elif txt:
                        steps.append((dt, "AGENT", f"AGENT (status update): {clip(txt, 2500)}"))
                dt = 0
            if len(steps) == before:
                prev = last_step_time
    # the report-shaped hand-backs whose call has not returned (steps numbered from 1)
    stats["early"] = sorted(at + 1 for at, _ in early.values())
    return steps


# a request for a new review: the person's /architect:review (a command is its own message: a mention of it in what
# they write, "the /architect:review failed, run it again", is none), the session's own Skill call for it, or the
# text the app loads the skill with (the first time, or again)
REVIEW_REQUEST = re.compile(r"CALL Skill: .*\barchitect:review\b|(?:USER[^:]*|EVENT): (?:/architect:review\b|.*"
                            r"<command-name>/architect:review</command-name>|Skill /architect:review\b|"
                            r"\(Re-invocation of /architect:review\b|"
                            r"Base directory for this skill: [^\n]*[/\\]skills[/\\]review(?:\s|$))", re.S)


# what a request for a review asked for: the arguments of the person's command, of the session's Skill call, or those
# the app repeats when the skill is already loaded (SKILL.md step 2 takes the mode from their first word). The skill's
# own text, loaded the first time, gives none
REQUEST_ARGS = (re.compile(r"(?:USER[^:]*|EVENT): .*<command-name>/architect:review</command-name>"
                           r"(?:.*?<command-args>([^<]*))?", re.S),
                re.compile(r'CALL Skill: (?:.*?"args": "((?:[^"\\]|\\.)*)")?', re.S),
                re.compile(r"(?:USER[^:]*|EVENT): Skill /architect:review\b(?:.*?Arguments:[ \t]*([^\n]*))?", re.S),
                re.compile(r"(?:USER[^:]*|EVENT): /architect:review\b[ \t]*([^\n]*)"))
# the app's re-invocation message (reload_text): its ARGUMENTS line, where it has one; without one it doesn't say
RELOAD_ARGS = re.compile(r"(?:USER[^:]*|EVENT): \(Re-invocation of /architect:review\b(?:.*?^ARGUMENTS: ([^\n]*))?",
                         re.S | re.M)


def asks_audit(request):
    """Whether a request for a review (REVIEW_REQUEST) asked for an audit: True or False, or None where it doesn't
    say."""
    m = RELOAD_ARGS.match(request)
    if m:
        return None if m.group(1) is None else re.match(r"\s*audit\b", m.group(1), re.I) is not None
    for form in REQUEST_ARGS:
        m = form.match(request)
        if m:
            return re.match(r"\s*audit\b", m.group(1) or "", re.I) is not None
    return None


def group_by_id(calls, reports):
    """Put the calls that carry one review id in one review, whichever replies started them: a reviewer run again, the
    outside opinion and the arbiter included. A call without one takes the id of the calls it was grouped with (its
    reply's, or the reviewers an arbiter follows), when they carry just one. Returns these reviews' groups."""
    ids = {}
    for c in calls.values():
        if c.get("review"):
            ids.setdefault(c["group"], set()).add(c["review"])
    for c in calls.values():
        rid = c.get("review") or (next(iter(ids[c["group"]])) if len(ids.get(c["group"], ())) == 1 else None)
        if rid:
            c["group"] = ID_GROUP + rid
    for r in reports:
        r["group"] = calls[r["tid"]]["group"] if r["tid"] in calls else r["group"]
    return {c["group"] for c in calls.values() if c["group"].startswith(ID_GROUP)}


ID_GROUP = "review id "


def join_reruns(calls, reports, steps=(), audit=False, known=()):
    """For calls without a review id (older transcripts, or a session that left it out; known: the reviews that have
    one, which nothing is guessed about). Don't add rules here: give the call an id instead. A reviewer started again in a later reply (it failed, or reported it could not find the transcript, and
    SKILL.md step 3 says to run it again) belongs to the review it replaces, not a new one: otherwise an audit's
    arbiter judges only the rerun's report, and the other's call and report stay in its timeline. A reply's reviewer
    calls join the review before them when that review has no arbiter, as many calls that ended without a report as
    the reply starts are still missing from it (its first reply's calls, less those that reported, a rerun's
    included), the same kind and description, and no step between the two asked for a review (REVIEW_REQUEST): a
    rerun is part of the same run of the skill, and a new review after one whose reviewer failed or was stopped is a
    new request. Not any word from the person: what they send while the reviewers work, or "run it again" after a
    failure, still leaves a rerun in its review.
    Nor, in an audit, a request that asks for an audit again or doesn't say what it asks for (the skill's text loaded
    again), or a description that isn't the failed call's: a session can call the skill again before it runs only the
    reviewers that failed, and label them as reruns ("Retry audit reviewer"; SKILL.md names the audit's first two
    calls). An audit starts its two reviewers in one reply (SKILL.md step 4), so a later reply that starts fewer than
    the review's first reply did is its rerun when the review is known to be an audit: its own request asked for one,
    an arbiter was started for it (in that reply or a later one, before the next reply that starts as many
    reviewers), or the digest is the latest audit's own (audit: its arbiter's, or its key). A request for another mode
    starts a new review."""
    def key(c):
        return (c["kind"], str((c.get("input") or {}).get("description") or ""))

    def requests(theirs, mine):
        """What each request for a review between the two calls asked for (asks_audit)."""
        after = max((c["call_step"] for c in theirs if c["call_step"]), default=0)
        before = min((c["call_step"] for c in mine if c["call_step"]), default=after + 1)
        return [asks_audit(s) for _, _, s in steps[after:before - 1] if REVIEW_REQUEST.match(s)]

    def audited(i, prev):
        own = [c for c in calls.values() if c["group"] == prev]
        start = min(c["call_step"] for c in own if c["call_step"])
        said = [a for a in requests([c for c in calls.values() if c["call_step"] and c["call_step"] < start], own)
                if a is not None]
        rest = order[i:]
        end = next((j for j, g in enumerate(rest) if started[g] >= started[prev]), len(rest))
        return (bool(said) and said[-1]) or (audit and end == len(rest)) or any(
            c["kind"] == "arbiter" and c["group"] in rest[:end] for c in calls.values())
    started = Counter(c["group"] for c in calls.values() if c["kind"] == "architect")
    order = []
    for c in sorted((c for c in calls.values() if c["kind"] == "architect" and c["call_step"]),
                    key=lambda c: c["call_step"]):
        if c["group"] not in order:
            order.append(c["group"])
    moved, prev = {}, None
    for i, g in enumerate(order):
        if g in known:
            prev = g
            continue
        mine = [c for c in calls.values() if c["group"] == g and c["kind"] == "architect"]
        if prev is not None:
            theirs = [c for c in calls.values() if c["group"] == prev]
            missing = [c for c in theirs if c["kind"] == "architect" and (c.get("failed") or c.get("empty"))]
            done = sum(1 for c in theirs if c["kind"] == "architect" and not (c.get("failed") or c.get("empty")))
            between = requests(theirs, mine)
            if (missing and not any(c["kind"] == "arbiter" for c in theirs) and len(mine) <= started[prev] - done
                    and ((not between and {key(c) for c in mine} <= {key(c) for c in missing})
                         or (len(mine) < started[prev] and False not in between and audited(i, prev)))):
                moved[g] = prev
                for c in calls.values():
                    if c["group"] == g:
                        c["group"] = prev
                continue
        prev = g
    for r in reports:
        r["group"] = moved.get(r["group"], r["group"])


def outside_group(calls, named, newest, reply):
    """The review an outside opinion is part of: the one whose id it was given (named), or, where no call carries that
    id, the newest one (newest) when the reply that ran it (reply) also started one of its reviewers. None when neither
    tells: one a session runs by itself, after a review, is not part of that review."""
    if named and any(c["group"] == named for c in calls.values()):
        return named
    beside = reply and any(c["group"] == newest and c["kind"] == "architect" and c.get("reply") == reply
                           for c in calls.values())
    return newest if beside else None


def hide(text, words):
    for w in words:
        text = text.replace(w, "<hidden>")
    return text


# a report can quote these tags (a review of hook or digest work does): the notification's result runs to its last
# </result>, and the footer is the last <usage> block alone
NOTIFIED = re.compile(r"<result>(.*)(?:</result>|\Z)", re.S)


FOOTER = re.compile(r"\s*(?:\nagentId: [^\n]*)?\s*<usage>(?:(?!<usage>).)*</usage>\s*$", re.S)


# a hand-back message's tag (a bracketed label can come before it, or the line the app puts above a peer message:
# "Another Claude session sent a message while you were working:"). Inside the message, and in an Agent result the
# app writes today, the report is framed: any notes, the app's frame line ("[Subagent hand-back] The text below is
# the final report …"), then the report, every line but the frame indented by two spaces, so a frame-like line in a
# note or the report can't be at column zero
HANDED_BACK = re.compile(r"\A\s*(?:\[[^\]\n]{1,80}\][ \t]*|(?:Another Claude session|A peer session) sent a message"
                         r"(?: while you were working)?:\s*)?<agent-message\b[^>]*>\n?")
# its closing tag, and the paragraph the app can put after a peer message's ('That "other Claude session" is an agent
# working inside this same session …'), which follows a closing tag at column zero
CLOSING = re.compile(r"(?:\n</agent-message>\n\n(?:(?!</agent-message>).)+|\n?</agent-message>)\s*\Z", re.S)


def report_body(text, message=True):
    """A judged report without the task notification it arrived in: the notification's summary names the
    reviewer's call (Agent "<its description>" finished) and its usage says how long it ran, either of which can say
    which reviewer wrote it. A foreground reviewer's result ends the same way, with its agent id and a usage footer
    (tokens, tool calls, run time), which go too. So do a hand-back message's tag and the app's frame (its notes,
    frame line and the indent it adds): a report taken from the result's handbackReport, or from the outside
    opinion's output, has none, so they would say how, and so when, a report came back, or which is the outside
    opinion's. Every report, whichever way it came, is shown as its writer wrote it. message: the text is a message
    or a notification; any other has no such wrapper, so a report that quotes one keeps it."""
    m, tag = None, HANDED_BACK.match(text) if message else None
    if tag:
        text = CLOSING.sub("", text[tag.end():])
    elif message and "<task-notification>" in text[:400]:
        m = re.search(r"<result>(.*)</result>", text, re.S) or NOTIFIED.search(text)
    lines = FOOTER.sub("", m.group(1) if m else text).split("\n")
    frame = [i for i, line in enumerate(lines) if line.startswith("[Subagent hand-back]")]
    # a hand-back message is framed; other text only where the frame is its one line at column zero, as the app
    # writes it, so a report that quotes the frame stays whole
    if frame and (tag or sum(bool(line.strip()) and not line.startswith("  ") for line in lines) == 1):
        lines = lines[frame[-1] + 1:]
        if all(line.startswith("  ") or not line.strip() for line in lines):
            lines = [line[2:] for line in lines]
    return "\n".join(lines)


def secrets(calls):
    """What would tie a judged report to its reviewer: each reviewer's agent id, and the description of its call
    (the skill gives both the same one, but a session may not). A description shorter than 8 characters is hidden
    only where it is quoted, as in a notification's summary or a call's input, so that hiding it can't blank out
    ordinary words. Its tool-use id too (a session can name it in --reports), when it is long enough not to be a
    word."""
    out = [c["aid"] for c in calls if c["aid"]] + [c["tid"] for c in calls if isinstance(c["tid"], str)
                                                   and len(c["tid"]) >= 8]
    for c in calls:
        d = str((c.get("input") or {}).get("description") or "").strip()
        if d:
            out.append(d if len(d) >= 8 else f'"{d}"')
    return sorted(set(out), key=len, reverse=True)


def subagent_files(path, earlier=(), tool_ids=()):
    """The session's subagent transcripts, from every project folder it used, oldest first; and, from the
    transcripts its record was stitched from, those started by a call in that record (tool_ids)."""
    found = {}
    for p in [path, *earlier]:
        sid = os.path.basename(p)[:-len(".jsonl")]
        for d in [p[:-len(".jsonl")]] + glob.glob(f"{PROJECTS}/*/{sid}"):
            for sf in glob.glob(os.path.join(d, "subagents", "*.jsonl")):
                if p == path or subagent_meta(sf).get("toolUseId") in tool_ids:
                    found.setdefault(os.path.basename(sf), sf)
    return sorted(found.values(), key=os.path.getmtime)


def count(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 else 0


def tokens_of(usage):
    """[input, cache write 5-minute, cache write 1-hour, cache read, output] from one reply's usage."""
    write, split = count(usage.get("cache_creation_input_tokens")), as_dict(usage.get("cache_creation"))
    hour = min(count(split.get("ephemeral_1h_input_tokens")), write)
    return [count(usage.get("input_tokens")), write - hour, hour, count(usage.get("cache_read_input_tokens")),
            count(usage.get("output_tokens"))]


def prices_for(model):
    """The price rows for a model id ("claude-opus-5-5", "claude-opus-5-5[1m]", a dated id), or None."""
    for name, rows in PRICES.items():
        if model.startswith(name):
            return rows
    return None


def cost_of(model, t):
    """A call's list-price cost in dollars, or None for a model the table doesn't price."""
    rows = prices_for(model)
    if rows is None:
        return None
    prompt = sum(t[:4])
    price = next(p for limit, p in rows if limit is None or prompt <= limit)
    return sum(n * p for n, p in zip(t, price)) / 1e6


def kilo(n):
    return (f"{n / 1e6:.2f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e5 else f"{n / 1e3:.1f}k" if n >= 1e3
            else str(int(n)))


def usage_summary(st):
    """(one line per model and effort with its tokens and cost, the total cost, the prompt-size line). The cost is
    None when no call had tokens or some tokens belong to a model without a price."""
    calls = list((st.get("usage") or {}).values())
    by_pair, total, priced = {}, 0.0, True
    for pair, t in calls:
        row = by_pair.setdefault(pair, [0, [0] * 5, 0.0, True])
        row[0] += 1
        row[1] = [x + y for x, y in zip(row[1], t)]
        c = cost_of(pair[0], t)
        if c is None:
            if any(t):
                row[3] = priced = False
        else:
            row[2] += c
            total += c
    lines = []
    for (model, effort), (n, t, c, ok) in by_pair.items():
        if not any(t):
            continue
        money = f"${c:.2f}" if ok else "no list price for this model"
        lines.append(f"{model} at {effort}: {n} calls; input {kilo(t[0])}, cache write {kilo(t[1] + t[2])} "
                     f"(1-hour {kilo(t[2])}), cache read {kilo(t[3])}, output {kilo(t[4])} tokens; {money}")
    prompts = [sum(t[:4]) for _, t in calls if sum(t[:4])]
    size = ""
    if prompts:
        ordered = sorted(prompts)
        mid = len(ordered) // 2
        median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
        over = sum(p > LARGE_PROMPT for p in prompts)
        size = (f"first call {kilo(prompts[0])} tokens, median {kilo(median)}, largest {kilo(ordered[-1])}; "
                f"{over} of {len(prompts)} calls over {kilo(LARGE_PROMPT)} (Haiku 5.5's higher price tier)")
    dearer = len(st.get("dearer") or ())
    if dearer and lines:
        lines.append(f"{dearer} calls ran in fast mode or US-only inference, which cost more: priced here at standard "
                     "rates, so the cost is a lower bound")
    return lines, (total if priced and lines else None), size


def model_summary(st):
    """'claude-opus-5-5 at medium (152 replies)', with the step where each later pair first appears, and, in a fork,
    which pairs first appear in the fork's own record (they are not the session's)."""
    pairs = st.get("models") or {}
    first = st.get("model_first") or {}
    fork = st.get("fork_step")
    parts = []
    for (model, effort), n in sorted(pairs.items(), key=lambda kv: first.get(kv[0], 0)):
        where = f", from step {first[(model, effort)]}" if len(pairs) > 1 else ""
        where += ", in the fork's own record" if fork and first.get((model, effort), 0) >= fork else ""
        parts.append(f"{model} at {effort} effort ({n} replies{where})")
    return "; ".join(parts) or "not recorded"


def subagent_meta(sf):
    try:
        with open(sf[:-len(".jsonl")] + ".meta.json", encoding="utf-8") as f:
            return as_dict(json.load(f))
    except Exception:
        return {}


SUBAGENT_STATS = {}


def subagent_stats(sf):
    if sf not in SUBAGENT_STATS:
        st = {"first": None, "last": None, "tools": Counter(), "calls": Counter(), "errors": 0}
        parse(sf, 0, st, sidechain_ok=True)
        SUBAGENT_STATS[sf] = st
    return SUBAGENT_STATS[sf]


def is_reviewer(sf):
    return as_text(subagent_meta(sf).get("agentType")).split(":")[-1] in ("architect", "arbiter")


def is_hidden_reviewer(sf, hidden):
    """In the digest an audit's arbiter reads: a reviewer's subagent, whichever review it was in (hidden: the calls
    the digest hides), or any architect's."""
    meta = subagent_meta(sf)
    return meta.get("toolUseId") in hidden or as_text(meta.get("agentType")).split(":")[-1] == "architect"


def subagent_line(sf, hidden=None):
    """One line for a subagent: who, what it was asked, how long, how much it did. A reviewer, in the digest an
    audit's arbiter reads (hidden), is only named as such: its description and model could say which it was."""
    meta = subagent_meta(sf)
    if hidden is not None and is_hidden_reviewer(sf, hidden):
        return f"- {meta.get('agentType', '?')}: a reviewer (hidden: the audit is blind)"
    st = subagent_stats(sf)
    wall = (st["last"] - st["first"]).total_seconds() if st["first"] else 0
    _, cost, size = usage_summary(st)
    spent = (f"; {'$%.2f' % cost} at list prices" if cost is not None else "") + \
        (f"; prompts: {size}" if size else "")
    return (f"- {meta.get('agentType', '?')}: {meta.get('description', os.path.basename(sf))}: "
            f"{wall/60:.1f} min, {sum(st['tools'].values())} tool calls, {st['errors']} errors; "
            f"{model_summary(st)}{spent}")


# the answer key, as --audit-key prints it (audit_key) and the session saw it, in a tool's output: "Reviewer A: model
# fable, effort high (report at step 12)…", "Reviewer B: the outside opinion, …" (any letter can be the outside
# opinion's), at a line's start (after an indent or a Read's line number). A command that only names the flag, or
# writes the key to a file no one reads, shows none
KEY_LINE = re.compile(r"(?m)^[ \t]*(?:\d+\t)?Reviewer [A-Z]: (?:model \S|the outside opinion, )")


def name_audit(calls, reports, ids):
    """The audit the session named with --reports: the reports of the calls with these ids (agent ids, or tool-use
    ids). They are marked as the reports to judge, and the reviews they are in are merged into the earliest one, so
    the arbiter's digest and the key read them as one audit, with one number. Returns an error message, or None."""
    named = []
    for i in ids:
        r = next((r for r in reports if r["kind"] in JUDGED and i in (r["aid"], r["tid"])), None)
        if r is None:
            return f"no reviewer's report in this transcript has the id {i}"
        if r not in named:
            named.append(r)
    first = min(named, key=lambda r: (calls.get(r["tid"]) or {}).get("call_step") or r["step"])["group"]
    merged = {r["group"] for r in named}
    for x in [*calls.values(), *reports]:
        if x["group"] in merged:
            x["group"] = first
    for r in reports:
        r["named"] = any(r is n for n in named)
    return None


def run_option(command, name):
    """The value a command that ran this script gave an option, or None (for --review, as given_id())."""
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    return given_id(words) if name == "--review" else option(words, name)


def latest_audit(calls, reports, before=None, group=None):
    """The audit to judge: (its review group, the reviewers' reports it judges, each with a label: A, B…). It is the
    one the session named (--review: group; or --reports, name_audit), or the review of the latest reviewer call: the session writes the
    arbiter's digest before it starts the arbiter (step 4b), so an earlier audit's arbiter, finished or failed, is no
    guide. With no reviewer call, the latest review. Before: only reports before that step (the key, once the
    arbiter's digest was written, judges what it did).
    The labels follow a hash of the group and each reviewer's agent id: an order no one chose, and the same on
    every run, so the arbiter's digest and the session's --audit-key agree."""
    named = [r for r in reports if r.get("named")]
    if named:
        group = named[0]["group"]
        # the outside opinion comes with the reviewers it ran beside, unless the session named one itself
        judged = named + ([r for r in reports if r["group"] == group and r["kind"] == "outside" and not r.get("named")]
                          if not any(r["kind"] == "outside" for r in named) else [])
    else:
        # a run of --arbiter judged the audit started last before it, whatever review came later
        latest = max((c for c in calls.values() if c["kind"] == "architect" and c["call_step"]
                      and (not before or c["call_step"] < before)), key=lambda c: c["call_step"], default=None)
        group = group or (latest["group"] if latest else reports[-1]["group"] if reports else None)
        judged = [r for r in reports if r["group"] == group and r["kind"] in JUDGED]
    if before:
        judged = [r for r in judged if r["step"] < before]
    judged.sort(key=lambda r: hashlib.sha256(f"{group}\0{r['aid']}".encode()).hexdigest())
    return group, [dict(r, label=chr(ord("A") + i)) for i, r in enumerate(judged)]


def found_reports(reports):
    """The reviewers' reports in the session, by the ids --reports takes: never their models, since this lands in
    the session's record, which a later arbiter's digest shows."""
    found = [f"{r['aid'] if r['kind'] == 'architect' else r['tid']} (" +
             ("the outside opinion, " if r["kind"] == "outside" else "") + f"report at step {r['step']})"
             for r in reports if r["kind"] in JUDGED][-8:]
    return "The reviewers' reports in this session, oldest first, by agent id: " + (", ".join(found) or "none")


def too_many(judged, reports):
    """Why --arbiter writes nothing: one review id on more than two reviewers' reports."""
    n = sum(r["kind"] == "architect" for r in judged)
    return (f"digest.py --arbiter: {n} reviewers' reports carry this audit's review id, and its arbiter judges two; "
            "nothing was written. The id was used for two reviews, or a reviewer reported after it was run again. Name "
            "the two calls whose reports the arbiter judges: --reports <id>,<id>, and give --audit-key the same. " +
            found_reports(reports))


def too_few(judged, reports):
    """Why --arbiter writes nothing: fewer than two reviewers' reports to judge, and what to do."""
    n = sum(r["kind"] == "architect" for r in judged)
    return (f"digest.py --arbiter: the latest audit has {n} reviewer's report{'' if n == 1 else 's'}, and its arbiter "
            "judges two (the outside opinion's comes on top, where it ran); nothing was written. If a reviewer failed "
            "or was stopped, run it again (SKILL.md step 3), and write this digest once its report is back. If both "
            "reported and this digest counted one as a review of its own (a reviewer run again, say), name the calls "
            "whose reports the arbiter judges: --reports <id>,<id>, and give --audit-key the same. " +
            found_reports(reports))


def outside_name():
    """The outside reviewer's name, as outside_opinion.py gives it, for an audit's key and its grade."""
    try:
        sys.path.insert(0, HERE)
        import outside_opinion
        return outside_opinion.reviewer_name() or "unnamed"
    except Exception:
        return "unnamed"


def key_prints(steps, calls, group):
    """The steps (numbered from 1) that printed the answer key after the audit's reviewers started: to record an
    earlier arbiter's run, or too soon. From then on the session knows which model wrote which report, and what it
    writes can say so."""
    starts = [c["call_step"] for c in calls.values() if c["group"] == group and c["kind"] in JUDGED and c["call_step"]]
    if not starts:
        return []
    return [i + 1 for i in range(min(starts), len(steps))
            if steps[i][1] == "RESULT" and KEY_LINE.search(steps[i][2].split(": ", 1)[-1])]


def audit_key(calls, reports, order, sub_files, steps=(), before=None, group=None):
    """Which model wrote which report in the latest audit: what the session records once the arbiter has
    reported."""
    group, judged = latest_audit(calls, reports, before, group)
    if not judged:
        return "no audit with reviewers' reports in this transcript"
    n = order.index(group) + 1
    by_call = {subagent_meta(sf).get("toolUseId"): sf for sf in sub_files}
    out = [f"review {n} is an audit; its arbiter calls the reviewers:"]
    for r in judged:
        call = next((c for c in calls.values() if c["aid"] == r["aid"]), {})
        inp = call.get("input") or {}
        if r["kind"] == "outside":
            out.append(f"Reviewer {r['label']}: the outside opinion, {outside_name()} (report at step {r['step']}); "
                       "grade it with that name as its model and \"outside\" as its effort")
            continue
        sf = by_call.get(call.get("tid"))
        ran = f"; ran on {model_summary(subagent_stats(sf))}" if sf else ""
        out.append(f"Reviewer {r['label']}: model {inp.get('model') or '?'}, effort {inp.get('effort') or '?'} "
                   f"(report at step {r['step']}){ran}")
    # an arbiter started after the key was printed judged reports whose models it could read: its grades say
    # nothing about the models, so the retro, which compares them, mustn't count them
    arbiters = [c["call_step"] for c in calls.values() if c["group"] == group and c["kind"] == "arbiter"
                and c["call_step"]]
    keyed = [k for k in key_prints(list(steps), calls, group) if arbiters and k < max(arbiters)]
    if keyed:
        out.append(f"this audit's latest arbiter started after the key was printed (step {keyed[0]}), so it was not "
                   "blind: record the audit without grades, so that /architect:retro doesn't compare the models on it")
    return "\n".join(out)


def fit(steps, max_chars, keep_recent=40):
    """Shorten older steps until the total fits. USER, REVIEW and SUMMARY steps, and the most recent steps, stay
    whole."""
    total = sum(len(s) for _, _, s in steps)
    if total <= max_chars:
        return steps, False
    out = list(steps)
    for i in range(max(0, len(out) - keep_recent)):
        if total <= max_chars:
            break
        dt, kind, s = out[i]
        if kind not in ("USER", "REVIEW", "SUMMARY") and len(s) > 240:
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
    who = ap.add_mutually_exclusive_group()
    who.add_argument("--arbiter", action="store_true",
                     help="the digest an audit's arbiter reads: the reports it judges as Reviewer A, B (and C), who "
                          "wrote which hidden; written to a temp file named arbiter-digest-*.md unless --out names one")
    who.add_argument("--audit-key", action="store_true",
                     help="print which model was Reviewer A and which B in the latest audit, and stop")
    who.add_argument("--outside", action="store_true",
                     help="the digest an outside opinion reads: it is part of the review whose reviewers it runs beside "
                          "(the one --review names), so their reports are hidden, also when they came first")
    ap.add_argument("--reports", metavar="ID,ID",
                    help="with --arbiter: the calls whose reports the arbiter judges, by agent id (or tool-use id; "
                         "the outside opinion's comes with them), when --arbiter refuses because it counted a "
                         "reviewer run again as a review of its own. With --audit-key: the same ids (by default, "
                         "those the latest --arbiter run named)")
    ap.add_argument("--review", metavar="ID",
                    help="with --arbiter: the audit's review id, as its reviewers' briefs give it (by default, the "
                         "review started last). With --audit-key: the same (by default, what the latest --arbiter run "
                         "was given). With --outside: the id of the review it is part of")
    a = ap.parse_args()
    if a.reports is not None and not (a.arbiter or a.audit_key):
        ap.error("--reports goes with --arbiter or --audit-key")
    if a.review is not None and not (a.arbiter or a.audit_key or a.outside):
        ap.error("--review goes with --arbiter, --audit-key or --outside")
    path = a.transcript or find_transcript()

    stats = {"first": None, "last": None, "tools": Counter(), "calls": Counter(), "errors": 0}
    lines, own_from, fork_from, earlier, missing = stitched(path)
    marks = {i: name for i, name in ((own_from, "own_step"), (fork_from, "fork_step")) if earlier and i is not None}
    steps = parse(path, a.result_chars, stats, sidechain_ok=False, lines=lines if earlier else None, marks=marks)
    main_models = model_summary(stats)  # before any subagent transcript is added to the same stats
    main_usage = usage_summary(stats)
    # the main transcript's review calls and reports: a subagent transcript parsed below adds its own
    calls, reports, early = dict(stats["review_calls"]), list(stats["reports"]), list(stats["early"])
    runs = list(stats["arbiter_runs"])
    known = group_by_id(calls, reports)
    join_reruns(calls, reports, steps, audit=a.arbiter or a.audit_key, known=known)
    # the key reads the audit the arbiter's digest judged: that of the latest --arbiter run (of the review --review
    # names, where it does), by its own --review and --reports, unless the session gives them itself
    if a.audit_key and a.review is not None:
        runs = [r for r in runs if run_option(r["command"], "--review") in (a.review, None)]
    run = runs[-1] if a.audit_key and runs else None
    review = a.review if a.review is not None else run_option(run["command"], "--review") if run else None
    named = ID_GROUP + review if review is not None else None
    if named and named not in known and not a.outside:
        sys.exit(f"digest.py --review {review}: no reviewer's call in this transcript carries this review id. Ids "
                 "found: " + (", ".join(sorted(g[len(ID_GROUP):] for g in known)) or "none"))
    ids = a.reports if a.reports is not None else run_option(run["command"], "--reports") if run else None
    if ids is not None:
        wrong = name_audit(calls, reports, [i for i in re.split(r"[\s,]+", ids) if i] or [""])
        if wrong:
            sys.exit(f"digest.py --reports {ids}: {wrong}. {found_reports(reports)}")
    order = list(dict.fromkeys(r["group"] for r in reports))  # the session's reviews, in the order they reported
    wall = (stats["last"] - stats["first"]).total_seconds() if stats["first"] else 0
    sub_files = subagent_files(path, earlier, stats.get("tool_ids", ()))
    if a.audit_key:
        print(audit_key(calls, reports, order, sub_files, steps, run["step"] if run else None, named))
        return
    group, judged, hidden = None, [], None
    # a reviewer reading the session while its own call still waits for its report: the review it is part of is
    # the current one, and a report another reviewer of the same review has already handed in is hidden, since the
    # reviewers of one review work on their own (a deep review's two, an audit's two)
    newest = max((c for c in calls.values() if c["kind"] == "architect" and c["call_step"]),
                 key=lambda c: c["call_step"], default={}).get("group")
    have = {r["tid"] for r in reports}
    pending = [c for c in calls.values() if c["group"] == newest and c["kind"] == "architect"
               and c["tid"] not in have and not c.get("failed") and not c.get("empty")]
    # the review whose reviewer, or outside opinion, reads this
    ours = outside_group(calls, named, newest, stats.get("outside_reply")) if a.outside else None
    ours = ours or (newest if pending else None)
    if ours and not a.arbiter:
        for r in reports:
            if r["group"] == ours:
                steps[r["step"] - 1] = (steps[r["step"] - 1][0], "REVIEW", "REVIEW: another reviewer's report in "
                                        "this same review (hidden: the reviewers of one review work on their own)")
        # and a report handed back since this review started whose call has not returned: until it does, it can't
        # be told from another reviewer's
        start = min(c["call_step"] for c in calls.values() if c["group"] == ours and c["call_step"])
        for s in early:
            if s > start:
                steps[s - 1] = (steps[s - 1][0], "REVIEW", "REVIEW: a report handed back while this review's "
                                "reviewers work, before its call returned, so it may be another reviewer's (hidden: "
                                "the reviewers of one review work on their own)")
    keyed, unread, calls_of = [], [], calls
    if a.arbiter:
        group, judged = latest_audit(calls, reports, group=named)
        if group in known and ids is None and sum(r["kind"] == "architect" for r in judged) > 2:
            sys.exit(too_many(judged, reports))
        if sum(r["kind"] == "architect" for r in judged) < 2:
            # one report has nothing to be weighed against; and where the digest counted a reviewer run again as a
            # review of its own, the other's report would sit in the timeline
            sys.exit(too_few(judged, reports))
        # the audit is blind: every reviewer's call (whose input names the model), whichever review the digest
        # counts it in, so a call it put in another review can't name a judged report's model; their agent ids
        # (which tie a call to its report); and the judged reports' places in the timeline (the skill starts the two
        # in a fixed order). The reports are shown at the end, as Reviewer A and Reviewer B; earlier reviews' reports
        # stay in the timeline, unattributed
        hidden = {c["tid"]: c for c in calls.values() if c["kind"] in JUDGED}
        audit = [c for c in hidden.values() if c["group"] == group]
        for c in hidden.values():
            if c["call_step"]:
                d = steps[c["call_step"] - 1][0]
                which = "one of this audit's reviewers" if c in audit else "a reviewer in another review"
                steps[c["call_step"] - 1] = (d, "CALL", f"CALL: {which} (its model, effort and brief are hidden: the "
                                             "audit is blind)")
        for r in judged:
            d = steps[r["step"] - 1][0]
            steps[r["step"] - 1] = (d, "REVIEW", "REVIEW: a report this audit judges, shown at the end under its "
                                    "reviewer's letter")
        # what the session wrote while its reviewers worked ("the second reviewer's report is in"), or a compaction's
        # summary of it ("the fable reviewer's verdict: …"), can say which report came first, or which model wrote
        # it; and so can what it wrote after: it knows which report came from which call, and its answers to an
        # arbiter's findings (A:C1, a reviewer run again) can say so. Hidden from the first reviewer's call to the
        # end of the record, an arbiter's report or not: an arbiter run again reads the first one's report, which
        # was written blind, and not the session's words about it
        starts = [c["call_step"] for c in audit if c["call_step"]]
        # a later review's reviewers read a digest that shows this audit's calls, so their reports can say it too
        for r in reports:
            if starts and r["step"] > min(starts) and r["group"] != group:
                steps[r["step"] - 1] = (steps[r["step"] - 1][0], "REVIEW", "REVIEW: a later review's report (hidden: it "
                                        "could say which model wrote which of this audit's)")
        for i in stats["outside_looks"]:
            steps[i - 1] = (steps[i - 1][0], "RESULT", "RESULT: a look at the outside opinion's output (hidden: it could "
                            "say which report is the outside opinion's)")
        # the answer key printed after this audit's reviewers started: the arbiter is told the audit is no longer
        # blind, rather than refused, so a second look stays possible
        keyed = key_prints(steps, calls, group)
        if starts:
            came = max((r["step"] for r in judged), default=0)
            for i in range(min(starts), len(steps)):
                when = "while its reviewers worked" if i < came else "after this audit's reports came in"
                if steps[i][1] == "AGENT" or steps[i][2].startswith("REVIEW (executor's"):
                    steps[i] = (steps[i][0], "AGENT", f"AGENT: (what the session wrote {when} is hidden: it could "
                                "say which report came first, or which model wrote which)")
                elif steps[i][1] == "SUMMARY":
                    steps[i] = (steps[i][0], "SUMMARY", f"SUMMARY: (the app compacted the session {when}; the "
                                "summary is hidden: it could say which model wrote which report)")
        words = secrets(hidden.values())
        steps = [(d, k, hide(s, words)) for d, k, s in steps]
        # an outside opinion sent to the background whose output the session never read: its report isn't in the
        # transcript, so it isn't judged (its launch notice is no report)
        unread = [c for c in audit if c.get("background") and c["tid"] not in {r["tid"] for r in reports}]
    if a.include_subagents:
        for sf in sub_files:
            if hidden is not None and is_hidden_reviewer(sf, hidden):
                continue
            if ours and (calls_of.get(subagent_meta(sf).get("toolUseId")) or {}).get("group") == ours:
                continue  # the reviewers of one review work on their own
            steps.append((0, "EVENT", f"===== SUBAGENT TRANSCRIPT {os.path.basename(sf)} ====="))
            steps += parse(sf, a.result_chars, stats, sidechain_ok=True)
    # where the record before a compaction is in the digest, its summary repeats it: all but the latest (what the
    # session works from now) are shortened. Where the record is missing, the summary is all there is of the start
    summaries = [i for i, (_, k, s) in enumerate(steps) if k == "SUMMARY"]
    for i in summaries[:-1]:
        d, k, s = steps[i]
        if s.startswith(SUMMARY_AFTER_RECORD):
            steps[i] = (d, k, clip(s, len(SUMMARY_AFTER_RECORD) + 2500))
    steps, shortened = fit(steps, a.max_chars)

    tools, calls = stats["tools"], stats["calls"]
    # the arbiter isn't pointed at the raw transcript, which holds the reviewers' calls with their models
    source = "" if a.arbiter else f"source: {path}\n"
    raw = "" if a.arbiter else "; the raw transcript has them in full"
    out = [f"# Session digest\n{source}steps: {len(steps)}  wall time: {wall/60:.1f} min  "
           f"tool calls: {sum(tools.values())}  errors: {stats['errors']}"]
    if keyed:
        out.append(f"WARNING: this audit is no longer blind. The session printed its answer key (which model wrote "
                   f"which report) at step {', step '.join(map(str, keyed))}, after this audit's reviewers started, so "
                   "the steps since then can name the models. Say so at the top of your report, and judge the "
                   "reports on what they say, not on who wrote them")
    out.append("tool counts: " + ", ".join(f"{k}={v}" for k, v in tools.most_common()))
    out.append("model and effort (main session): " + main_models)
    own, fork = stats.get("own_step"), stats.get("fork_step")
    if earlier and own:
        # the arbiter isn't pointed at raw transcripts
        line = (f"this transcript is a fork, made after a compaction: steps 1 to {own - 1} are the session's record "
                "before the compaction, from the session's own transcript" +
                ("" if a.arbiter else f" ({', '.join(earlier)})"))
        if fork:
            if fork > own:
                line += f"; steps {own} to {fork - 1} are its record after the compaction, which the fork copied"
            line += (f"; the fork's own record starts at step {fork}: its first request is from whoever made the "
                     "fork, which may not be the session's user")
        else:
            line += f"; steps {own} on are its record after the compaction, which the fork copied"
        out.append(line)
    elif missing is not None:
        where = (f"it came from session {', '.join(missing)}, whose transcript is not here or does not reach that "
                 "compaction" if missing else "it names no session it came from")
        out.append(f"this transcript starts at a compaction, and the record from before it was not found ({where}): "
                   "the session's start is only its summary")
    usage_lines, total, size = main_usage
    if usage_lines:
        out.append(f"tokens and cost (main session; API list prices checked {PRICES_CHECKED}, from "
                   "platform.claude.com's pricing page; a subscription pays in usage limits instead): " +
                   "; ".join(usage_lines) + (f"; total ${total:.2f}" if total is not None else ""))
    if size:
        out.append(f"prompt size per call (main session; input, cache writes and cache reads): {size}")
    spent = [(sf, usage_summary(subagent_stats(sf))[1]) for sf in sub_files]
    if any(c is not None for _, c in spent):
        known = [(sf, c) for sf, c in spent if c is not None]
        reviews = sum(c for sf, c in known if is_reviewer(sf))
        both = f"; with the main session's, ${total + sum(c for _, c in known):.2f} in all" if total is not None else ""
        out.append(f"subagents' cost at list prices: ${sum(c for _, c in known):.2f} for {len(known)} of "
                   f"{len(spent)} subagents, ${reviews:.2f} of it the architect's reviewers (each subagent's own "
                   f"is on its line below){both}")
    reps = sum(v - 1 for v in calls.values() if v > 1)
    if reps:
        out.append(f"repeated identical calls: {reps}")
    # a gap before a USER step is the agent waiting on the person, and one before an EVENT is waiting on
    # background work: neither is agent speed
    slow = sorted(((d, i) for i, (d, k, _) in enumerate(steps, 1) if d > 0 and k not in ("USER", "EVENT", "SUMMARY")),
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
    relays = [i for i, (_, k, s) in enumerate(steps, 1) if s.startswith("REVIEW (executor's")]
    # count reports, one per reply that started the architect (a deep review's two reports are one review, and an
    # audit's arbiter joins its reviewers'). Only where no report was found (an older background run) fall back to
    # the relays: a later message can quote both a report's mark and "Executor response" without being a relay, so they
    # over-count
    current = group if a.arbiter else ours
    number = order.index(current) + 1 if current in order else len(order or relays) + 1
    earlier = number - 1
    shown = [r for r in reports if order.index(r["group"]) < earlier] if order else []
    if earlier:
        out.append(f"earlier architect reviews in this session: {earlier} (kept whole; check what became of each "
                   "finding): reports at " + (", ".join(f"step {r['step']}" for r in shown) or "none") +
                   "; executor responses at " + (", ".join(f"step {i}" for i in relays) or "none"))
    for n, g in enumerate(order[:earlier], 1):
        arbiter = [r["step"] for r in reports if r["group"] == g and r["kind"] == "arbiter"]
        if arbiter:
            judged_then = [r["step"] for r in reports if r["group"] == g and r["kind"] in JUDGED]
            out.append(f"review {n} was an audit: follow up its arbiter's findings (report at step {arbiter[-1]}), "
                       "not those of the reviewers it judged (" + (", ".join(f"step {i}" for i in judged_then)
                                                                  or "none found") + ")")
    if not a.arbiter:
        out.append(f"this review is number {number} in this session: number its findings R{number}.C1, "
                   f"R{number}.S1 and so on")
    else:
        out.append(f"this review is number {number} in this session, an audit, and you are its arbiter: number "
                   f"your own findings R{number}.C1, R{number}.S1 and so on, and cite a reviewer's finding by its "
                   f"letter and its id without the review number (A:C1 for Reviewer A's R{number}.C1). The "
                   f"{len(judged)} reports to judge are at the end, under \"Reports to judge\"")
    if unread:
        out.append("this audit's outside opinion ran in the background, and the session never read its output: its "
                   "report is not in the transcript, so it is not among the reports to judge")
    if sub_files:
        out.append(f"subagents ({len(sub_files)}" + (", transcripts appended in full" if a.include_subagents
                   else "; --include-subagents appends their transcripts") + "):")
        out.extend(subagent_line(sf, hidden) for sf in sub_files)
    size = sum(len(s) for _, _, s in steps)
    if shortened and size > a.max_chars:
        # requests, reviews and the last 40 steps are never shortened, so the steps can stay over the limit
        out.append(f"older steps were shortened, but the steps are still {size} chars, over the {a.max_chars} asked "
                   "for: requests, reviews and the last 40 steps are kept whole" +
                   ("" if a.arbiter else "; the raw transcript has everything"))
    elif shortened:
        out.append(f"older steps were shortened to fit {a.max_chars} chars{raw}")
    out.append("note: the agent's private reasoning is not stored; judge decisions by visible actions and stated rationale.\n")
    for i, (d, _, s) in enumerate(steps, 1):
        out.append(f"[{i}] (+{d:.0f}s) {s}" if d >= 1 else f"[{i}] {s}")
    if judged:
        out.append("\n# Reports to judge\nIn an order no one chose; which model wrote which is hidden.")
        words = secrets(hidden.values())
        for r in judged:
            out.append(f"\n## Reviewer {r['label']}\n{hide(clip(report_body(r['text'], r['message']), REVIEW_CHARS), words)}")
    # a string clipped mid-emoji (a lone surrogate) can't be written as UTF-8: it becomes "?"
    text = ("\n".join(out) + "\n").encode("utf-8", "replace").decode("utf-8")
    if a.arbiter and not a.out:
        # never onto the session's screen; the name is the one the blind hook lets the arbiter read
        fd, a.out = tempfile.mkstemp(prefix="arbiter-digest-", suffix=".md")
        os.close(fd)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"wrote {a.out} ({len(text)} chars, {len(steps)} steps)")
        for c in unread:
            print(f"note: the outside opinion ran in the background (task {c['background']}) and its output was never "
                  "read, so its report is not in the transcript, and the arbiter judges the reviewers' reports "
                  "without it. To include it, read the task's output and write this digest again")
    else:
        # a terminal or pipe whose encoding can't hold a character (a C or cp1252 locale) shows "?" for it
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(errors="replace")
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
