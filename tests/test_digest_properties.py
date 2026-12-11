"""Property tests for the architect's transcript digest, plugins/architect/skills/review/scripts/digest.py.

Two promises: no transcript line crashes it, and each earlier architect review counts as exactly one review,
whatever shape its report arrives in. The transcripts are built from the shapes the app writes (and that
test_digest.py uses); all their content is made up.
Run: python -m pytest -q -p no:cacheprovider tests/test_digest_properties.py
"""
import contextlib, copy, io, json, os, re, sys, tempfile

import pytest
from hypothesis import example, given, strategies as st

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "plugins", "architect", "skills", "review", "scripts"))
import digest  # noqa: E402


def run_digest(lines):
    """Write the lines (bytes or str) as a transcript, run digest.py on it the way the architect does (--out), and
    return the digest."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "0f0e0d0c-0b0a-4908-8706-050403020100.jsonl")
        with open(path, "wb") as f:
            f.write(b"".join((x if isinstance(x, bytes) else x.encode("utf-8")) + b"\n" for x in lines))
        out = os.path.join(d, "digest.md")
        saved = sys.argv, digest.PROJECTS
        sys.argv, digest.PROJECTS = ["digest.py", path, "--out", out], os.path.join(d, "projects")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                digest.main()
        finally:
            sys.argv, digest.PROJECTS = saved
        with open(out, encoding="utf-8", errors="replace") as f:
            return f.read()


def dumps(entry):
    """One transcript line as the app writes it: UTF-8 JSON; a lone surrogate (a string clipped mid-emoji) escaped."""
    try:
        return json.dumps(entry, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(entry).encode("ascii")


# ---------------------------------------------------------------- realistic transcripts

class Ids:
    """Distinct ids in the app's formats. Derived from a counter, so shrinking can't make two of them equal."""

    def __init__(self, salt):
        self.n, self.salt = 0, salt

    def next(self):
        self.n += 1
        return f"{self.salt:08x}{self.n:08x}"

    def agent(self):
        return "a" + self.next()  # "a" and 16 hex digits

    def tool(self):
        return "toolu_01" + self.next().upper() + "Xy"

    def msg(self):
        return "msg_01" + self.next() + "Qz"

    def uuid(self):
        h = self.next() + "0" * 16
        return f"{h[:8]}-{h[8:12]}-4{h[13:16]}-8{h[17:20]}-{h[20:32]}"


WORDS = ["the", "plan", "tests", "pass", "fix", "retry", "digest", "R1.C1", "adopt", "Ratón_03", "日本語", "naïve",
         "M12 [ChR2]", "day 1 (pilot)", "→", "✓", "🙂", "\u200b", "\u202e", "'", '"', "\\", "<b>", "</agent-message>",
         "{}", "\t", "\n", "## Notes", "- item", "`code`", "<system-reminder>note</system-reminder>"]
# Free text. No "[", so no line of it can pass for a digest step ("[12] "). No lone surrogates: damaged() covers
# those, and the review properties are about counting. Not the words that mark a report ("Verdict") or a relay
# ("Executor response"): the digest takes any architect text that holds "Verdict" for its report, so a generated
# "stopped early" hand-back that happened to say it would be a report by that definition (found while exploring)
prose = st.lists(st.sampled_from(WORDS) | st.text(st.characters(blacklist_categories=("Cs",), blacklist_characters="["),
                                                  min_size=1, max_size=10),
                 max_size=25).map(" ".join).filter(lambda s: "Verdict" not in s and "Executor response" not in s)


class Clock:
    def __init__(self):
        self.s = 0

    def __call__(self):
        self.s += 7
        return f"2026-03-01T{self.s // 3600 % 24:02d}:{self.s // 60 % 60:02d}:{self.s % 60:02d}.{self.s % 1000:03d}Z"


def assistant(ids, t, blocks, msg_id=None, sidechain=False):
    return {"parentUuid": None, "isSidechain": sidechain, "type": "assistant", "uuid": ids.uuid(), "timestamp": t(),
            "message": {"id": msg_id or ids.msg(), "type": "message", "role": "assistant", "content": blocks}}


def user(ids, t, content, sidechain=False, **extra):
    return dict({"parentUuid": None, "isSidechain": sidechain, "type": "user", "uuid": ids.uuid(), "timestamp": t(),
                 "message": {"role": "user", "content": content}}, **extra)


def tool_use(tid, name, inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp, "caller": {"type": "direct"}}


def agent_input(subagent_type):
    return {"description": "Review the session", "subagent_type": subagent_type, "prompt": "Focus: general review",
            "run_in_background": False}


def tool_result(tid, content, is_error=False):
    return {"tool_use_id": tid, "type": "tool_result", "content": content, "is_error": is_error}


def delivered(aid):
    # what the Agent result says when the report came back as a hand-back message (the desktop app, 2026-12)
    return f'This agent\'s report was delivered to you as a message from "{aid}". Read it there; it is not repeated here.'


def handback_text(aid, report):
    body = "\n".join("  " + line for line in report.splitlines())
    return f'<agent-message from="{aid}">\n[Subagent hand-back] The report follows:\n{body}\n</agent-message>'


@st.composite
def report_lines(draw, ids, t, tid, aid, report, sidechain=False):
    """The lines that carry one Agent call's result and its report, in an order the app can write them."""
    shape = draw(st.sampled_from(["inline", "inline-blocks", "stored", "stored-dict+message", "message-after",
                                  "message-before", "queued-after", "queued-before", "message+queued"]))
    meta = {"status": "completed", "agentId": aid, "agentType": "architect:architect", "totalDurationMs": 61000}

    def result(text, stored=None):
        m = dict(meta)
        if stored is not None:
            m.update(handback="send", handbackReport=stored)
        content = text if shape == "inline" else [{"type": "text", "text": text}]
        return user(ids, t, [tool_result(tid, content)], sidechain=sidechain, toolUseResult=m,
                    sourceToolAssistantUUID=ids.uuid())

    def message():
        hb = handback_text(aid, report)
        form = draw(st.sampled_from(["string", "blocks"]))
        return user(ids, t, hb if form == "string" else [{"type": "text", "text": hb}], sidechain=sidechain,
                    isSynthetic=True)

    def queued():
        att = {"type": "queued_command", "prompt": handback_text(aid, report), "commandMode": "task-notification"}
        if draw(st.booleans()):
            att["origin"] = {"kind": "task-notification"}
        return {"parentUuid": None, "isSidechain": sidechain, "type": "attachment", "uuid": ids.uuid(),
                "timestamp": t(), "attachment": att}

    if shape in ("inline", "inline-blocks"):
        return [result(report)]
    if shape == "stored":
        return [result(delivered(aid), draw(st.sampled_from([report, {"text": report}])))] + (
            [message()] if draw(st.booleans()) else [])
    if shape == "stored-dict+message":
        return [result(delivered(aid), {"text": report}), message()]
    if shape == "message-after":
        return [result(delivered(aid)), message()]
    if shape == "message-before":
        return [message(), result(delivered(aid))]
    if shape == "queued-after":
        return [result(delivered(aid)), queued()]
    if shape == "queued-before":
        return [queued(), result(delivered(aid))]
    return [result(delivered(aid)), queued(), message()]  # delivered while a turn ran, then again as a message


def interleave(draw, seqs):
    """Merge the lists, keeping each one's own order."""
    seqs = [list(s) for s in seqs if s]
    out = []
    while seqs:
        i = draw(st.integers(0, len(seqs) - 1))
        out.append(seqs[i].pop(0))
        if not seqs[i]:
            seqs.pop(i)
    return out


@st.composite
def a_review(draw, ids, t, k):
    """One architect review: quick or standard (one call) or deep (two calls in one reply, one review).
    Returns the call line(s), the lines that follow, and the last line of each report, which the digest keeps."""
    n = draw(st.sampled_from([1, 1, 2]))
    agent = draw(st.sampled_from(["architect:architect", "architect"]))
    msg_id = ids.msg()
    calls = [(ids.tool(), ids.agent()) for _ in range(n)]
    blocks = [tool_use(tid, "Agent", agent_input(agent)) for tid, _ in calls]
    if n == 2 and draw(st.booleans()):
        # the app writes each block of a reply as its own line: same message id, a new uuid each
        head = [assistant(ids, t, [b], msg_id) for b in blocks]
    else:
        head = [assistant(ids, t, blocks, msg_id)]
    tails, ends = [], []
    for j, (tid, aid) in enumerate(calls):
        end = f"END OF REPORT {k}.{j}"
        report = "## Verdict\n" + draw(prose) + "\n" + "x" * draw(st.sampled_from([0, 50, 3000])) + "\n" + end
        tails.append(draw(report_lines(ids, t, tid, aid, report)))
        ends.append(end)
    tail = interleave(draw, tails)
    if draw(st.booleans()):
        # the executor's relay: the report again, then its answers
        relay = "## Verdict\n" + draw(prose) + "\n**Executor response**\n- R1.C1: adopt"
        tail.append(assistant(ids, t, [{"type": "text", "text": relay}]))
    return head, tail, ends


@st.composite
def noise(draw, ids, t):
    """Lines that are not an architect review, some of which look like one."""
    kind = draw(st.sampled_from(["prompt", "text", "bash", "other-agent", "other-agent-handback", "failed-architect",
                                 "stopped-architect", "notification", "queued-human", "compaction", "summary",
                                 "sidechain-review", "misc"]))
    if kind == "prompt":
        return [user(ids, t, draw(prose), promptId=ids.uuid())]
    if kind == "text":
        return [assistant(ids, t, [{"type": "text", "text": draw(prose)}])]
    if kind == "bash":
        tid = ids.tool()
        return [assistant(ids, t, [tool_use(tid, "Bash", {"command": "ls", "description": draw(prose)})]),
                user(ids, t, [tool_result(tid, draw(prose))], toolUseResult={"stdout": "", "stderr": ""})]
    if kind in ("other-agent", "other-agent-handback"):
        # another agent, including the architect plugin's retro, whose report may well have a Verdict in it
        tid, aid = ids.tool(), ids.agent()
        sub = draw(st.sampled_from(["general-purpose", "Explore", "architect:retro", "architecture-notes"]))
        report = "## Verdict\n" + draw(prose)
        call = assistant(ids, t, [tool_use(tid, "Agent", agent_input(sub))])
        if kind == "other-agent":
            return [call, user(ids, t, [tool_result(tid, [{"type": "text", "text": report}])],
                               toolUseResult={"status": "completed", "agentId": aid})]
        return [call, user(ids, t, [tool_result(tid, [{"type": "text", "text": delivered(aid)}])],
                           toolUseResult={"status": "completed", "agentId": aid}),
                user(ids, t, handback_text(aid, report), isSynthetic=True)]
    if kind == "failed-architect":
        tid = ids.tool()
        return [assistant(ids, t, [tool_use(tid, "Agent", agent_input("architect:architect"))]),
                user(ids, t, [tool_result(tid, "Agent stopped: the API returned an error", is_error=True)])]
    if kind == "stopped-architect":
        # an architect that handed back without a report
        tid, aid = ids.tool(), ids.agent()
        return [assistant(ids, t, [tool_use(tid, "Agent", agent_input("architect:architect"))]),
                user(ids, t, [tool_result(tid, [{"type": "text", "text": delivered(aid)}])],
                     toolUseResult={"status": "completed", "agentId": aid}),
                user(ids, t, handback_text(aid, "Stopped early: " + draw(prose)), isSynthetic=True)]
    if kind == "notification":
        text = f"<task-notification>\n<task-id>b{ids.next()}</task-id>\n<status>completed</status>\n" \
               f"<summary>{draw(prose)}</summary>\n</task-notification>"
        if draw(st.booleans()):
            return [user(ids, t, text)]
        return [{"type": "attachment", "timestamp": t(), "uuid": ids.uuid(), "isSidechain": False,
                 "attachment": {"type": "queued_command", "prompt": text, "origin": {"kind": "task-notification"}}}]
    if kind == "queued-human":
        return [{"type": "attachment", "timestamp": t(), "uuid": ids.uuid(), "isSidechain": False,
                 "attachment": {"type": "queued_command", "prompt": draw(prose), "origin": {"kind": "human"}}}]
    if kind == "compaction":
        # the summary may well quote an earlier review's Verdict and the executor's response
        summary = ("This session is being continued from a previous conversation that ran out of context. "
                   "The summary below covers the earlier portion of the conversation.\n" + draw(prose) +
                   "\nThe architect's Verdict was on track; Executor response: adopted R1.C1.")
        return [{"type": "system", "subtype": "compact_boundary", "timestamp": t(), "uuid": ids.uuid(),
                 "content": "Conversation compacted", "compactMetadata": {"trigger": "auto", "preTokens": 160000}},
                user(ids, t, summary, isCompactSummary=True, isVisibleInTranscriptOnly=True)]
    if kind == "summary":
        return [{"type": "summary", "summary": draw(prose), "leafUuid": ids.uuid()}]
    if kind == "sidechain-review":
        # a review run inside a subagent, written to the main transcript as sidechain lines: not this session's
        tid, aid = ids.tool(), ids.agent()
        lines = [assistant(ids, t, [tool_use(tid, "Agent", agent_input("architect:architect"))], sidechain=True)]
        return lines + draw(report_lines(ids, t, tid, aid, "## Verdict\n" + draw(prose), sidechain=True))
    return [draw(st.sampled_from([
        {"type": "queue-operation", "operation": "enqueue", "timestamp": t(), "content": "next"},
        {"type": "attachment", "timestamp": t(), "uuid": ids.uuid(), "attachment": {"type": "task_reminder",
                                                                                     "content": [], "itemCount": 0}},
        {"type": "last-prompt", "lastPrompt": "go on", "leafUuid": ids.uuid()},
        {"type": "system", "subtype": "stop_hook_summary", "timestamp": t(), "hookCount": 1, "hookErrors": []},
        {"type": "user", "isSidechain": False, "isMeta": True, "timestamp": t(), "uuid": ids.uuid(),
         "message": {"role": "user", "content": "<local-command-caveat>Caveat</local-command-caveat>"}},
        {"type": "assistant", "isSidechain": False, "timestamp": t(), "uuid": ids.uuid(),
         "message": {"id": ids.msg(), "role": "assistant", "content": [{"type": "thinking", "thinking": "",
                                                                         "signature": "c2ln"}]}},
    ]))]


@st.composite
def sessions(draw):
    """A session with some architect reviews among other work. Returns (entries, reviews, report ends)."""
    ids, t = Ids(draw(st.integers(0, 2**32 - 1))), Clock()
    n = draw(st.integers(0, 3))
    entries = [user(ids, t, "Build the thing. " + draw(prose), promptId=ids.uuid())]
    ends = []
    for k in range(n):
        entries += [line for chunk in draw(st.lists(noise(ids, t), max_size=3)) for line in chunk]
        head, tail, e = draw(a_review(ids, t, k + 1))
        ends += e
        # other work can land between a call and its report, e.g. a task notification
        between = [line for chunk in draw(st.lists(noise(ids, t), max_size=2)) for line in chunk]
        entries += head + interleave(draw, [tail, between])
    entries += [line for chunk in draw(st.lists(noise(ids, t), max_size=3)) for line in chunk]
    if draw(st.booleans()):
        # a line written twice, e.g. a hand-back delivered again
        i = draw(st.integers(0, len(entries) - 1))
        entries.insert(i + 1, copy.deepcopy(entries[i]))
    return entries, n, ends


# ---------------------------------------------------------------- corruption: what a damaged transcript can hold

json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) |
    st.text(st.characters(blacklist_categories=())),  # includes lone surrogates
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=8), inner, max_size=3),
    max_leaves=8)


def slots(value, path=()):
    """Every (path, key) inside a parsed line, where a value can be swapped or removed."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield path, k
            yield from slots(v, path + (k,))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield path, i
            yield from slots(v, path + (i,))


def at(value, path):
    for k in path:
        value = value[k]
    return value


@st.composite
def damaged(draw, entry):
    """One line, damaged in one of the ways a transcript can be: bytes, not a dict."""
    how = draw(st.sampled_from(["any-json", "truncated", "wrong-type", "missing-key", "huge", "empty", "unicode",
                                "timestamp", "bom", "blank", "not-json"]))
    if how == "any-json":
        return dumps(draw(json_values))
    if how == "truncated":
        raw = dumps(entry)
        return raw[:draw(st.integers(0, max(0, len(raw) - 1)))]
    if how == "blank":
        return draw(st.sampled_from([b"", b" ", b"\r", b"\t"]))
    if how == "not-json":
        return draw(st.sampled_from([b"\xff\xfe", b"\x00", b"{", b"}", b"[[", b"\xe6\x97", b"NaN", b"Infinity",
                                     b'{"type": "user", "message": {"content": "\\ud800"}}']))
    if how == "bom":
        return b"\xef\xbb\xbf" + dumps(entry)
    e = copy.deepcopy(entry)
    places = list(slots(e))
    if how == "timestamp" or not places:
        e["timestamp"] = draw(st.sampled_from(["2026-03-01T00:00:00", "2026-03-01T00:00:00+05:30", "yesterday",
                                               "", "2026-03-01", 1772323200, None]))
        return dumps(e)
    path, key = draw(st.sampled_from(places))
    holder = at(e, path)
    if how == "wrong-type":
        holder[key] = draw(json_values)
    elif how == "missing-key":
        del holder[key]
    elif how == "huge":
        holder[key] = draw(st.sampled_from(["x", "日", "<agent-message from=\"a\">", "## Verdict "])) * 100_000
    elif how == "empty":
        holder[key] = draw(st.sampled_from(["", [], {}, None, 0]))
    else:  # unicode: a string clipped mid-emoji (a lone surrogate), control and direction characters
        holder[key] = draw(st.sampled_from(["\ud83d", "\udc00 tail", "\x00", "\u202e\u2066", "\ufeff", "e\u0301",
                                            "\U0001f600" * 3, "\r\n", "\u2028"]))
    return dumps(e)


@st.composite
def damaged_sessions(draw):
    entries, _, _ = draw(sessions())
    lines = [dumps(e) for e in entries]
    for _ in range(draw(st.integers(1, 4))):
        i = draw(st.integers(0, len(entries) - 1))
        lines[i] = draw(damaged(entries[i]))
    return lines


# ---------------------------------------------------------------- properties

def header_count(out):
    for line in out.splitlines():
        if line.startswith("this review is number "):
            return int(line.split()[4]) - 1
    raise AssertionError("no review number in the digest header")


# a line cut mid-character, as the app leaves it when it stops while writing
CUT = json.dumps({"type": "user", "message": {"content": "\u65e5\u672c"}}, ensure_ascii=False).encode("utf-8")[:-4]


# the inputs that crashed the digest when these properties were written, kept as fixed examples
PINNED = [
    [b"null"],  # fuzz-1: valid JSON of another shape (here not an object)
    [b'{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "Bash", '
     b'"input": null}]}}'],  # fuzz-1: a field of the wrong type
    [CUT],  # fuzz-2: a line cut inside a multi-byte character
    [b'{"type": "user", "message": {"content": "\\ud83d"}}'],  # fuzz-3: half an emoji
    [b'{"type": "user", "timestamp": "2026-03-01T00:00:00"}',  # fuzz-4: a time without a zone
     b'{"type": "user", "timestamp": "2026-03-01T00:00:07Z"}'],
]


def crashes_on_a_pinned_input():
    """True while digest.py still crashes on a pinned input. The fix and these tests came in separate pull requests:
    until the fix is in, the property is expected to fail, and then it runs as an ordinary test, with no mark to
    remove by hand. A mark that is strict either way would turn CI red at whichever merge changed the answer."""
    for lines in PINNED:
        try:
            run_digest(lines)
        except Exception:
            return True
    return False


def with_pinned(test):
    for lines in reversed(PINNED):
        test = example(lines=lines)(test)
    return test


@pytest.mark.xfail(crashes_on_a_pinned_input(), strict=True,
                   reason="a damaged or odd line stops the whole digest: fuzz-1 to fuzz-4, not yet fixed")
@given(damaged_sessions())
@with_pinned
def test_no_transcript_line_crashes_the_digest(lines):
    out = run_digest(lines)
    assert "this review is number " in out


@given(sessions())
def test_each_review_counts_once(session):
    entries, n, _ = session
    out = run_digest([dumps(e) for e in entries])
    assert header_count(out) == n
    assert (f"earlier architect reviews in this session: {n} " in out) == (n > 0)


@given(sessions())
def test_each_review_report_is_kept_whole(session):
    entries, _, ends = session
    out = run_digest([dumps(e) for e in entries])
    steps = re.split(r"\n(?=\[\d+\] )", out)
    reports = [s for s in steps if re.match(r"\[\d+\] (\(\+\d+s\) )?REVIEW \(architect's report\)", s)]
    for end in ends:
        assert any(end in r for r in reports), end
