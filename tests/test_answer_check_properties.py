"""Property tests for the architect's answer check, plugins/architect/skills/review/scripts/answer_check.py.

The hook holds a Bash command that records a review (`event review.run`) until the session has answered every
finding by its id. Its promises, each a property here:
- a command that only mentions the recording is never held: a commit message, an `echo`, a grep pattern, a comment,
  or a here-document written to a file nothing runs, whatever runs beside it;
- a command that does record is held while any id is unanswered, however it is wrapped: `sh -c`, `case`, `&&` and
  `;` chains, `$( )`, a pipe into a shell, a script written and then run, with a --data-file or an inline record;
- the hold names exactly the ids still unanswered: ids only in a tool call, in reasoning or before the report don't
  count as answers, and R1.C10 doesn't answer R1.C1;
- no command text makes it crash;
- a review whose record was held is never lost and never recorded twice, whatever is corrected, let through, refused by
  agentops or left unrun before its turn ends.
The commands are built from the shapes sessions really write (the past commands compare_holds.py gathers); every
name, path and host in them is made up.
Run: python -m pytest -q -p no:cacheprovider tests/test_answer_check_properties.py
"""
import atexit, base64, datetime, glob, hashlib, json, os, re, shlex, shutil, subprocess, sys, tempfile, threading, types
from unittest import mock

import pytest
from hypothesis import Phase, given, settings, strategies as st

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "plugins", "architect", "skills", "review", "scripts"))
import answer_check  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "plugins", "agentops", "skills", "ops", "scripts"))
import agentops  # noqa: E402

WINDOWS = os.name == "nt"
# A folder named after the checkout, not a random one: the paths in the commands are part of the inputs, which the
# ci profile must repeat exactly from run to run. Copies of the repository (the mutation harness's) get their own.
TMP = os.path.join(tempfile.gettempdir(), "answer-check-props-" + hashlib.sha1(ROOT.encode()).hexdigest()[:10])
shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP)
atexit.register(shutil.rmtree, TMP, True)
PENDING = os.path.join(TMP, "pending")  # where a held record is saved for the turn's end


def bash_path(p):
    """A path as a command in Git Bash names it: forward slashes (an unquoted backslash is an escape to Bash, and
    to the hook's reading of the command)."""
    return p.replace("\\", "/") if WINDOWS else p


def q(s):
    """Single-quoted for Bash."""
    return shlex.quote(s)


def dq(s):
    """Double-quoted for Bash: `$`, backticks, `"` and `\\` escaped, so nothing in it runs."""
    return '"' + re.sub(r'([$`"\\])', r"\\\1", s) + '"'


def delimiter(body, base="EOF"):
    """A here-document delimiter that no line of the body equals."""
    lines, n = {line.strip() for line in body.split("\n")}, 0
    while (base + (str(n) if n else "")) in lines:
        n += 1
    return base + (str(n) if n else "")


# ---------------------------------------------------------------- records and their ids

# ids as reviews write them; R1.C1 beside R1.C10 or R11.C1 tests that a longer id doesn't answer a shorter one
ID = st.builds(lambda r, k, n: f"R{r}.{k}{n}", st.sampled_from([1, 2, 11, 12]), st.sampled_from("CSTQ"),
               st.sampled_from([1, 2, 10, 11]))
IDS = st.lists(ID, min_size=1, max_size=5, unique=True)
CLAIMS = st.sampled_from(["a claim", "the retry loop sleeps 1 s — use the injected clock",
                          "`day 1 (pilot)` isn't read", "M12 [ChR2] → skipped", "Ratón_03's path"])
FOLDERS = st.sampled_from(["", "day 1 (pilot)", "M12 [ChR2]", "Ratón_03", ".cache"])


def record_of(ids, mode, claim):
    return {"architect": "0.1.31", "mode": mode, "focus": "general review",
            "reviewer": {"model": "sonnet", "effort": "medium"},
            "findings": [{"id": i, "kind": "correction", "severity": "minor", "confidence": "checked",
                          "claim": claim, "verdict": "adopt"} for i in ids],
            "followup": [{"finding": "R0.C9", "status": "done"}]}


_n = [0]


def record_file(record, folder):
    """Write the record where a session would, and return its path."""
    _n[0] += 1
    d = os.path.join(TMP, folder)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"architect-review-{_n[0]}.json")
    with open(path, "w") as f:
        json.dump(record, f)
    return bash_path(path)


# the program that records, as sessions name it
PROGRAMS = st.sampled_from([
    "python3 ~/.claude/plugins/cache/olinesn-tools/agentops/0.1.23/skills/ops/scripts/agentops.py",
    'python3 "$AGENTOPS"', '"$AGENTOPS"', "agentops", "python3 agentops.py",
    'python3 "${CLAUDE_PLUGIN_ROOT}/../agentops/skills/ops/scripts/agentops.py"',
    "~/sleap-bench/rig.sh run --log-dir /tmp/rig s1 rec -- python3 agentops.py",
    # the newest agentops installed, as most past recordings found it
    'A=$(ls -d ~/.claude/plugins/cache/*/agentops/*/ 2>/dev/null | sort -V | tail -1); '
    '[ -n "$A" ] && python3 "${A}skills/ops/scripts/agentops.py"'])
TAILS = st.sampled_from(["", " 2>&1 | tail -3", " && echo recorded", " >/dev/null", " 2>&1", "; echo $?"])


@st.composite
def recordings(draw, ids, variables=True):
    """(prefix, core, known, record): a command that records a review with these ids, the pinned findings it
    runs into, and the record. The prefix (a here-document writing the record) goes before the core at the top of the command, outside
    any wrapper."""
    record = record_of(ids, draw(st.sampled_from(["quick", "deep", "audit"])), draw(CLAIMS))
    prog, tail = draw(PROGRAMS), draw(TAILS)
    how = draw(st.sampled_from(["file", "file=", "inline", "inline=", "heredoc"]
                               + (["var", "dir var"] if variables else [])))
    if how in ("inline", "inline="):
        data = "--data " if how == "inline" else "--data="
        return "", f"{prog} event review.run {data}{q(json.dumps(record))}{tail}", set(), record
    if how == "heredoc":  # the file doesn't exist yet when the hook runs: the record is read from the command
        _n[0] += 1
        path = bash_path(os.path.join(TMP, f"architect-review-new-{_n[0]}.json"))
        body = json.dumps(record, indent=draw(st.sampled_from([None, 1])))
        return (f"cat > {q(path)} <<'EOF'\n{body}\nEOF\n",
                f"{prog} event review.run --data-file {q(path)}{tail}", set(), record)
    path = record_file(record, draw(FOLDERS))
    if how == "var":  # the path in a variable set earlier in the command: `F=…; … --data-file "$F"`
        sep = draw(st.sampled_from(["; ", " && ", "\n", " "]))
        ref = draw(st.sampled_from(['"$F"', "$F", '"${F}"']))
        return "", f"F={q(path)}{sep}{prog} event review.run --data-file {ref}{tail}", {"fuzz-4"}, record
    if how == "dir var":
        folder, name = path.rsplit("/", 1)
        return "", f"S={q(folder)} && {prog} event review.run --data-file \"$S/{name}\"{tail}", {"fuzz-4"}, record
    ref = f"--data-file {q(path)}" if how == "file" else f"--data-file={q(path)}"
    return "", f"{prog} event review.run {ref}{tail}", set(), record


# ---------------------------------------------------------------- shapes that run what they hold

SIDE = st.sampled_from(["git status --short", "cd /tmp", "ls -la", "gh pr ready 68", "git push -q",
                        "mkdir -p /tmp/rig", "export AGENTOPS=agentops.py", "true"])


def ends_in_heredoc(command):
    """Whether the command's last line ends a here-document. Bash takes only a line holding nothing but the
    delimiter as the end, so what follows it (`)`, `; fi`, `| tail`) must start on a new line."""
    last = command.rsplit("\n", 1)[-1].strip()
    return "\n" in command and re.search(r"<<-?\s*['\"]?" + re.escape(last) + r"\b", command) is not None


def ends_open(command):
    """Whether what follows the command must start on a new line: it ends a here-document, or its last line ends
    in a comment, which would take in a `)` or `; fi` written after it."""
    def split(text, comments):
        try:
            return shlex.split(text, comments=comments)
        except ValueError:  # an unclosed quote, as an apostrophe in a comment reads without comments
            return None
    last = command.rsplit("\n", 1)[-1]
    return ends_in_heredoc(command) or split(last, True) != split(last, False)


def run_shapes(inner, side):
    """The inner command, wrapped in each shape that still runs it: (name, command)."""
    nl = ends_open(inner)
    sep, end, gap = ("\n", "\n", "\n") if nl else ("; ", "", " ")  # before a keyword, before `)`, before `;;`
    shapes = [
        ("plain", inner),
        ("bash -c", f"bash -c {q(inner)}"),
        ("sh -c", f"sh -c {dq(inner)}"),
        ("zsh -lc", f"zsh -lc {q(inner)}"),
        ("eval", f"eval {q(inner)}"),
        ("ssh", f"ssh host {q(inner)}"),
        ("case", f"case \"$1\" in\n  run) {inner}{gap};;\n  *) echo usage ;;\nesac"),
        ("case one line", f"case $mode in a|b) {inner}{end};; (c) :;; esac"),
        ("for case", f"for x in a b; do case $x in a) {inner}{end};; esac; done"),
        ("&& after", f"{side} && {inner}"),
        ("; after", f"{side}; {inner}"),
        ("line after", f"{side}\n{inner}"),
        ("&& before", f"{inner}{sep if nl else ' && '}{side}"),
        ("|| after", f"{side} || {inner}"),
        ("if", f"if [ -f /tmp/x ]; then {inner}{sep}fi"),
        ("for", f"for i in 1 2; do {inner}{sep}done"),
        ("subshell", f"( {inner}{gap})"),
        ("group", f"{{ {inner}{sep}}}"),
        ("$( )", f"x=$({inner}{end})"),
        ("echo | sh", f"echo {q(inner)} | sh"),
        ("printf | bash", f"printf '%s\\n' {q(inner)} | bash"),
        ("bash <<<", f"bash <<< {q(inner)}"),
        ("bash <<EOF", (lambda d: f"bash <<'{d}'\n{inner}\n{d}")(delimiter(inner))),
        ("cat <<EOF | sh", (lambda d: f"cat <<'{d}' | sh\n{inner}\n{d}")(delimiter(inner))),
        ("script ./run", (lambda d, f: f"cat > {f} <<'{d}'\n#!/bin/sh\n{inner}\n{d}\nchmod +x {f} && {f}")(
            delimiter(inner), bash_path(os.path.join(TMP, "run.sh")))),
        ("script sh", (lambda d, f: f"cat > {f} <<'{d}'\n{inner}\n{d}\nsh {f}")(
            delimiter(inner), bash_path(os.path.join(TMP, "rec.sh")))),
        ("tee then run", (lambda f: f"echo {q(inner)} | tee {f} >/dev/null && bash {f}")(
            bash_path(os.path.join(TMP, "tee.sh")))),
        ("eval $( ; )", f'eval "$(echo {q(inner)}; true)"'),
        ("timeout", f"timeout 60 {inner}"),
        ("X=1", f"X=1 {inner}"),
        ("env", f"env A=1 {inner}"),
        ("time", f"time {inner}"),
    ]
    if "`" not in inner:
        shapes.append(("backticks", f"x=`{inner}{end}`"))
    if not re.search(r"[`\\\n]", inner):  # Bash runs a substitution in a here-document with an unquoted delimiter
        shapes.append(("cat <<EOF `…`", f"cat <<EOF\nnote: `{inner}`\nEOF"))
        shapes.append(("cat <<EOF $()", f"cat <<EOF\nnote: $({inner})\nEOF"))
    return shapes


@st.composite
def run_wrapped(draw, inner):
    """The inner command, wrapped in a shape that still runs it: (shape, command)."""
    return draw(st.sampled_from(run_shapes(inner, draw(SIDE))))


# shapes that hand the command to another shell as one quoted word (`eval $( ; )` quotes it twice: '…' in "…")
QUOTING = {"bash -c", "sh -c", "zsh -lc", "eval", "ssh", "echo | sh", "printf | bash", "bash <<<", "tee then run",
           "eval $( ; )"}
SPACED_PATH = re.compile(r"(?:--data-file[= ]|\b[FS]=)'[^']* [^']*'")  # a quoted path with a space in it
VAR_IN_QUOTES = re.compile(r'"\$\{?[FS]\b')  # a record path's variable in double quotes: "$F", "${F}", "$S/…"
PATH_THEN_SEMICOLON = re.compile(r"--data-file[= ](?:'[^']*'|\"[^\"]*\"|[^\s;'\"]+);")


@st.composite
def recording_commands(draw, ids):
    """(command, known): a command that records, and the pinned findings it runs into, if any."""
    prefix, command, known, _ = draw(recordings(ids))
    quoting, by_file = [], "--data-file" in command
    for _ in range(draw(st.integers(0, 2))):
        shape, wrapped = draw(run_wrapped(command))
        pinned_in(command, shape, quoting, by_file, known)
        command = wrapped
    return prefix + command, known


def pinned_in(inner, shape, quoting, by_file, known):
    """Add to known the pinned findings that wrapping inner in this shape runs into. quoting: the quoting shapes
    already applied, inside out; by_file: whether the record is named by --data-file."""
    if shape == "cat <<EOF $()" and re.search(r"\bcase\b", inner):
        known.add("fuzz-6")
    if shape in QUOTING:
        if PATH_THEN_SEMICOLON.search(inner + (";" if shape == "eval $( ; )" else "")):
            known.add("fuzz-2")
        if (quoting or shape == "eval $( ; )") and (by_file or quoting[-1:] == [shape] == ["sh -c"]):
            known.add("fuzz-3")
        if shape == "eval $( ; )" and by_file and (quoting or SPACED_PATH.search(inner)):
            known.add("fuzz-7")  # quoted three levels deep: `eval "$(echo '…')"` is two, a path in quotes the third
        if shape == "sh -c" and by_file and VAR_IN_QUOTES.search(inner):
            known.add("fuzz-8")  # `sh -c "…"` writes it \"\$F\"
        quoting.append(shape)


# ---------------------------------------------------------------- shapes that only mention it

PROSE = st.sampled_from([
    "the hook no longer holds {c}",
    "architect 0.1.32: `{c}` isn't held",
    "## Change\n- {c}\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
    "{c}",
    "it's held: \"{c}\" ran $HOME/x",
])


@st.composite
def mention_texts(draw):
    """Text that names a recording command without running it: a past command, in prose."""
    _, core, _, _ = draw(recordings(draw(IDS)))
    return draw(PROSE).replace("{c}", core)


@st.composite
def mentions(draw):
    """A command that hands the text to something that only reads, prints or stores it."""
    t = draw(mention_texts())
    one_line = t.replace("\n", " ")
    d = delimiter(t)
    notes, script = bash_path(os.path.join(TMP, "notes.md")), bash_path(os.path.join(TMP, "x.sh"))
    shapes = [
        lambda: f"git commit -m {dq(t)}",
        lambda: f"git commit -q -m {q(t)}",
        lambda: f"git add -A && git commit -q -m \"$(cat <<'{d}'\n{t}\n{d}\n)\" && git push -q",
        lambda: f"git commit -F - <<'{d}'\n{t}\n{d}",
        lambda: f"echo {dq(t)}",
        lambda: f"printf '%s\\n' {q(t)}",
        lambda: f"echo {q(one_line)} >> {q(notes)}; wc -l {q(notes)}",
        lambda: f"grep -rn {q(one_line)} plugins/ | head -3",
        lambda: "rg -n 'event\\s+review\\.run' plugins/architect | head -5",
        lambda: f"gh pr create --draft --title t --body {dq(t)}",
        lambda: f"gh pr comment 12 --body-file - <<'{d}'\n{t}\n{d}",
        lambda: f"cat > {q(script)} <<'{d}'\n#!/bin/sh\n{t}\n{d}\nchmod +x {q(script)}",
        lambda: f"tee {q(notes)} >/dev/null <<'{d}'\n{t}\n{d}",
        lambda: f"cat <<'{d}' > tests/test_x.py\nCMD = '''{t}'''\n{d}\nwc -l tests/test_x.py",
        lambda: f"git status --short  # {one_line}",
        lambda: f"case \"$1\" in\n  -h) echo {dq(t)} ;;\n  *) true ;;\nesac",
    ]
    if "$" not in t and "`" not in t:  # an unquoted delimiter: Bash would expand them
        shapes.append(lambda: f"git commit -m \"$(cat <<{d}\n{t}\n{d}\n)\"")
    return draw(st.sampled_from(shapes))()


# fuzz-1: a subshell whose commands only print or store the text, `(cd repo && git commit -m "…")`, is held: the
# hook takes the subshell itself for a command that may run what reaches it. Pinned below; the property leaves the
# subshell shapes out only while that is so.
SUBSHELL_PINNED = ['(git commit -m "note: event review.run")', '(cd repo && echo "event review.run") > notes.md']


def subshell_mentions_held():
    return any(answer_check.would_record(c) for c in SUBSHELL_PINNED)


SUBSHELL_BUG = subshell_mentions_held()


@st.composite
def mention_commands(draw):
    """A mention, beside commands that run nothing of it, or inside a shape that runs only the mention."""
    m, side = draw(mentions()), draw(SIDE)
    nl = ends_open(m)
    sep, gap = ("\n", "\n") if nl else ("; ", " ")  # what follows a here-document or a comment starts on a new line
    shapes = [m, f"{side} && {m}", f"{m}{sep}{side}", f"{m}\n{side}", f"cd /tmp && {m}",
              f"if true; then {m}{sep}fi", f"for x in a b; do {m}{sep}done", f"{{ {m}{sep}}}"]
    if not nl:
        shapes += [f"{m} 2>&1 | tail -1", f"{m} || true"]
    if not SUBSHELL_BUG:  # fuzz-1
        shapes += [f"( {m}{gap})", f"(cd /tmp && {m}{gap})", f"(cd /tmp && {m}{gap}) >/dev/null 2>&1"]
    return draw(st.sampled_from(shapes))


# ---------------------------------------------------------------- transcripts

def signed(kind):
    # how the app tags a thinking block: a status update the person sees ("narration") or reasoning ("thinking")
    return base64.b64encode(b"\x08\x04\x12\x9f\t\n\x11\x08$\x18\x028\x01B" + bytes([len(kind)]) + kind.encode()
                            + b"\x12\x0c" + bytes(range(40))).decode()


def says(*blocks):
    return {"type": "assistant", "message": {"role": "assistant", "content": list(blocks)}}


def text(t):
    return {"type": "text", "text": t}


def started():
    return [{"type": "user", "message": {"role": "user", "content": "please review"}},
            says({"type": "tool_use", "id": "t1", "name": "Agent",
                  "input": {"subagent_type": "architect:architect", "prompt": "brief"}}),
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1",
                 "content": [{"type": "text", "text": "This agent's report was delivered to you as a message."}]}]}}]


def hand_back(ids):
    report = "## Findings\n" + "\n".join(f"**{i}** a finding" for i in ids)
    return {"type": "attachment", "attachment": {"type": "queued_command",
                                                 "prompt": f'<agent-message from="a1b2c3">\n{report}\n</agent-message>'}}


TRANSCRIPT = os.path.join(TMP, "t.jsonl")


def hook(command, entries, session=None):
    """The hook's verdict on the command, as check() gives it (no pauses): the ids it names, or None when it lets
    the command through. With a session, a held record is saved under PENDING."""
    with open(TRANSCRIPT, "w", encoding="utf-8") as f:
        f.write("".join(json.dumps(e) + "\n" for e in entries))
    event = {"tool_name": "Bash", "tool_input": {"command": command}, "transcript_path": TRANSCRIPT,
             "cwd": bash_path(TMP)}
    if session:
        event["session_id"] = session
    saved = os.environ.get("ARCHITECT_PENDING_DIR")
    os.environ["ARCHITECT_PENDING_DIR"] = PENDING
    try:
        out = answer_check.check(event, pause=0)
    finally:
        if saved is None:
            del os.environ["ARCHITECT_PENDING_DIR"]
        else:
            os.environ["ARCHITECT_PENDING_DIR"] = saved
    if out is None:
        return None
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    return set(re.findall(r"\bR\d+\.[A-Z]\d+\b", reason))


def unanswered_transcript(ids):
    return started() + [hand_back(ids), says(text("Recording the review now."))]


# ---------------------------------------------------------------- the properties

@given(command=mention_commands(), ids=IDS)
def test_a_command_that_only_mentions_the_recording_is_never_held(command, ids):
    assert not answer_check.would_record(command), command
    assert hook(command, unanswered_transcript(ids)) is None, command


@given(data=st.data(), ids=IDS)
def test_a_command_that_records_is_held_while_its_ids_are_unanswered(data, ids):
    command, known = data.draw(recording_commands(ids))
    if "fuzz-6" not in known & OPEN_FINDINGS:  # fuzz-6, pinned below: the command isn't read as recording
        assert answer_check.would_record(command), command
    if known & OPEN_FINDINGS:  # fuzz-2, 3, 4, 6, 7, 8: pinned below; the record isn't found
        return
    assert hook(command, unanswered_transcript(ids)) == set(ids), command


SWEEP_FILE_CORE = ("python3 agentops.py event review.run --data-file "
                   + record_file(record_of(["R1.C1"], "quick", "a"), ""))
SWEEP_CORES = {
    "file": SWEEP_FILE_CORE,
    "inline": "python3 agentops.py event review.run --data " + q(json.dumps(record_of(["R1.C1"], "quick", "a"))),
    "here-document": "cat > /tmp/r.json <<'EOF'\n" + json.dumps(record_of(["R1.C1"], "quick", "a"))
                     + "\nEOF\npython3 agentops.py event review.run --data-file /tmp/r.json",
    # a command that ends in a here-document: what a shape puts after it starts on a new line
    "bash <<EOF": f"bash <<'EOF'\n{SWEEP_FILE_CORE}\nEOF",
}


@pytest.mark.parametrize("core", sorted(SWEEP_CORES))
def test_every_shape_that_runs_a_recording_holds_it(core):
    """Each shape once, so none is left to the draw: a plain recording in it is held."""
    for shape, command in run_shapes(SWEEP_CORES[core], "git status --short"):
        known = set()
        pinned_in(SWEEP_CORES[core], shape, [], '"findings' not in SWEEP_CORES[core], known)
        if "fuzz-6" not in known & OPEN_FINDINGS:
            assert answer_check.would_record(command), (shape, command)
        if not known & OPEN_FINDINGS:
            assert hook(command, unanswered_transcript(["R1.C1"])) == {"R1.C1"}, (shape, command)


# fuzz-4: a --data-file path held in a variable set earlier in the same command (`F=…; … --data-file "$F"`,
# `S=… && … --data-file "$S/review.json"`) isn't resolved, so the record isn't found and the command isn't held.
# 10 of 324 past recordings on the owner's Mac named their record only this way.
# fuzz-2: in a recording quoted for another shell (`bash -c "…"`, `ssh host '…'`), a `;` right after the
# --data-file path is read as part of the path, so the record isn't found and the command isn't held.
# fuzz-3: in a recording quoted two levels deep (`bash -c "bash -c \\"…\\""`), a --data-file isn't found, and
# an inline record in double quotes inside double quotes isn't read.
PINNED_RECORD = record_file(record_of(["R1.C1"], "quick", "a claim"), "")
PINNED_SPACED = record_file(record_of(["R1.C1"], "quick", "a claim"), "day 1 (pilot)")
PINNED = {
    "fuzz-2": [f'bash -c "python3 agentops.py event review.run --data-file {PINNED_RECORD}; echo ok"',
               f"ssh host 'cd /tmp; python3 agentops.py event review.run --data-file {PINNED_RECORD}; echo ok'"],
    "fuzz-4": [f'F={PINNED_RECORD}; python3 agentops.py event review.run --data-file "$F" 2>&1 | tail -2',
               f'S={PINNED_RECORD.rsplit("/", 1)[0]} && python3 agentops.py event review.run --data-file '
               f'"$S/{PINNED_RECORD.rsplit("/", 1)[1]}"',
               # set inside backticks: found by exploring the first fix's branch
               f'x=`S={PINNED_RECORD.rsplit("/", 1)[0]} && python3 agentops.py event review.run --data-file '
               f'"$S/{PINNED_RECORD.rsplit("/", 1)[1]}"`'],
    "fuzz-3": [f'bash -c "bash -c \\"python3 agentops.py event review.run --data-file {PINNED_RECORD}\\""',
               "sh -c " + dq("sh -c " + dq("python3 agentops.py event review.run --data "
                                           + q(json.dumps(record_of(["R1.C1"], "quick", "a claim")))))],
    # fuzz-7: a --data-file quoted three levels deep, as `eval "$(echo '…'; true)"` around a quoted path or another
    # quoting shell; found by exploring the red team's fix of fuzz-3, which reads two levels
    "fuzz-7": ['eval "$(echo ' + q(f"python3 agentops.py event review.run --data-file {q(PINNED_SPACED)}")
               + '; true)"',
               'eval "$(echo ' + q("bash -c " + q(f"python3 agentops.py event review.run --data-file {PINNED_RECORD}"))
               + '; true)"',
               'eval "$(echo ' + q(f"F={q(PINNED_SPACED)}; python3 agentops.py event review.run --data-file \"$F\"")
               + '; true)"'],
    # fuzz-8: in `sh -c "…"`, a record path's variable in double quotes, written \"\$F\", isn't resolved: the `\`
    # stays in the path. Found by exploring the red team's fix of fuzz-4 (seeds 601–606), which reads "$F" elsewhere.
    "fuzz-8": ["sh -c " + dq(f'F={PINNED_RECORD}; python3 agentops.py event review.run --data-file "$F"'),
               "sh -c " + dq(f'S={PINNED_RECORD.rsplit("/", 1)[0]} && python3 agentops.py event review.run '
                             f'--data-file "$S/{PINNED_RECORD.rsplit("/", 1)[1]}"')],
}


def still_let_through(finding):
    return any(hook(c, unanswered_transcript(["R1.C1"])) != {"R1.C1"} for c in PINNED[finding])


OPEN_FINDINGS = {f for f in PINNED if still_let_through(f)}


@pytest.mark.xfail("fuzz-2" in OPEN_FINDINGS, strict=True,
                   reason="fuzz-2: a `;` after the record's path in a quoted recording hides the record")
def test_a_semicolon_after_the_records_path_in_a_quoted_recording_still_holds_it():
    for command in PINNED["fuzz-2"]:
        assert hook(command, unanswered_transcript(["R1.C1"])) == {"R1.C1"}, command


@pytest.mark.xfail("fuzz-4" in OPEN_FINDINGS, strict=True,
                   reason="fuzz-4: a record path held in a variable set in the same command isn't read")
def test_a_record_path_in_a_variable_set_in_the_command_is_read():
    for command in PINNED["fuzz-4"]:
        assert hook(command, unanswered_transcript(["R1.C1"])) == {"R1.C1"}, command


@pytest.mark.xfail("fuzz-3" in OPEN_FINDINGS, strict=True,
                   reason="fuzz-3: a recording quoted two levels deep hides its record")
def test_a_recording_quoted_two_levels_deep_is_still_held():
    for command in PINNED["fuzz-3"]:
        assert hook(command, unanswered_transcript(["R1.C1"])) == {"R1.C1"}, command


# fuzz-7 is accepted as a known gap for now (the owner, 22 December): kept pinned as the record, for a later fix.
@pytest.mark.xfail("fuzz-7" in OPEN_FINDINGS, strict=True,
                   reason="fuzz-7, a known gap: a --data-file quoted three levels deep hides the record")
def test_a_record_quoted_three_levels_deep_is_still_held():
    for command in PINNED["fuzz-7"]:
        assert hook(command, unanswered_transcript(["R1.C1"])) == {"R1.C1"}, command


@pytest.mark.xfail("fuzz-8" in OPEN_FINDINGS, strict=True,
                   reason="fuzz-8: a record path's variable in double quotes inside sh -c \"…\" isn't resolved")
def test_a_quoted_variable_path_inside_sh_c_is_read():
    for command in PINNED["fuzz-8"]:
        assert hook(command, unanswered_transcript(["R1.C1"])) == {"R1.C1"}, command


@pytest.mark.xfail(SUBSHELL_BUG, reason="fuzz-1: a subshell that only prints or commits the text is held",
                   strict=True)
def test_a_subshell_that_only_mentions_the_recording_is_not_held():
    for command in SUBSHELL_PINNED:
        assert not answer_check.would_record(command), command



# Shapes of past commands that name the recording, from the owner's transcripts (compare_holds.py gathers them),
# with their paths and names replaced. Each keeps the verdict the hook's promise gives it: held while R1.C1 is
# unanswered, or let through because it only mentions the recording.
FIND_AGENTOPS = 'A=$(ls -d ~/.claude/plugins/cache/*/agentops/*/ 2>/dev/null | sort -V | tail -1); '
RECORD_IT = 'python3 "${A}skills/ops/scripts/agentops.py" event review.run --data-file '
REAL = [
    ("held", FIND_AGENTOPS + '[ -n "$A" ] && ' + RECORD_IT + "{R} 2>&1 | tail -2"),
    ("held", 'gh pr ready 68 2>&1 | grep -v "^ \\|^hint" ; ' + FIND_AGENTOPS + RECORD_IT + "{R} 2>&1 | tail -2"),
    ("held", "sed -i '' 's/\"verdict\": \"adopt\"/\"verdict\": \"decline\"/' {R}; " + FIND_AGENTOPS
     + '[ -n "$A" ] && ' + RECORD_IT + "{R} 2>&1 | tail -3"),
    ("held", "mkdir -p {D} && cat > {D}/architect-review-new.json <<'EOF'\n"
     + json.dumps(record_of(["R1.C1"], "quick", "a claim"), indent=2)
     + "\nEOF\n" + FIND_AGENTOPS + RECORD_IT + "{D}/architect-review-new.json"),
    ("held", 'sh -c "python3 {D}/no-such-agentops.py event review.run --data-file {R}"'
     '  # <agent-message from="live">**R1.C1** a finding</agent-message>'),
    ("through", "git commit --allow-empty -q -m \"$(cat <<'EOF'\nlive check: this message names python3 "
     "agentops.py event review.run --data-file {R}\n\nIt records nothing.\nEOF\n)\""),
    ("through", "git commit --allow-empty -q -F - <<'EOF'\nlive check: names python3 agentops.py event review.run "
     "--data-file {R}\nEOF"),
    ("through", "echo '<agent-message from=live-hook> R1.C1' > /dev/null; echo event review.run --data-file {R}"),
    ("through", "cat > {D}/run.sh <<'EOF'\n# a hand-back starts <agent-message from=\"x\"> R1.C1\n"
     "python3 agentops.py event review.run --data-file {R}\nEOF"),
    ("through", "git add -A && git status --short && git commit -q -F - <<'EOF'\narchitect 0.1.20: a held command "
     "that records (`python3 agentops.py event review.run`) names the rest\nEOF"),
]


@pytest.mark.parametrize("verdict,shape", REAL, ids=[f"{v}-{i}" for i, (v, _) in enumerate(REAL)])
def test_past_command_shapes_keep_their_verdict(verdict, shape):
    command = shape.replace("{R}", PINNED_RECORD).replace("{D}", PINNED_RECORD.rsplit("/", 1)[0])
    assert hook(command, unanswered_transcript(["R1.C1"])) == ({"R1.C1"} if verdict == "held" else None), command

ANSWER_STYLES = st.sampled_from(["- **{i}**: adopt.", "{i} adopt", "{i}: decline, because it's out of scope",
                                 "({i}) needs your call", "Done: {i}."])
NOT_ANSWERS = st.sampled_from(["tool", "reasoning", "before"])


@given(data=st.data(), ids=IDS)
def test_the_hold_names_exactly_the_ids_still_unanswered(data, ids):
    answered = data.draw(st.lists(st.sampled_from(ids), unique=True))
    style = data.draw(ANSWER_STYLES)
    blocks = [text("## Executor response\n" + "\n".join(style.replace("{i}", i) for i in answered))]
    before = []
    for i in ids:  # an unanswered id may still be named where it doesn't count as an answer
        if i not in answered and data.draw(st.booleans()):
            where = data.draw(NOT_ANSWERS)
            if where == "tool":
                blocks.append({"type": "tool_use", "id": "t9", "name": "AskUserQuestion",
                               "input": {"question": f"{i}: adopt or decline?"}})
            elif where == "reasoning":
                blocks.append({"type": "thinking", "thinking": f"{i} looks right", "signature": signed("thinking")})
            else:
                before.append(says(text(f"{i} adopt")))
    entries = started()[:1] + before + started()[1:] + [hand_back(ids), says(*blocks)]
    prefix, core, _, _ = data.draw(recordings(ids, variables=False))  # fuzz-4
    assert hook(prefix + core, entries) == ({i for i in ids if i not in answered} or None)


# spaces Python's str.split() and isspace() take as space but the shell (and shlex) doesn't
ODD_SPACES = ["\xa0", "\u2003", "\u2009", "\u202f", "\u3000", "\x0b", "\x0c", "\x1c", "\x85", "\u2028"]


def ends_soon(fn, *args, seconds=10):
    """Whether fn(*args) returns, or raises, within the time: a loop would otherwise hang the run until CI's limit."""
    t = threading.Thread(target=lambda: fn(*args), daemon=True)
    t.start()
    t.join(seconds)
    return not t.is_alive()


SHELL_BITS = st.sampled_from(ODD_SPACES + list("'\"`$(){}[];&|<>\\#\n \t*?!") + [
    "<<EOF\n", "<<'EOF'\n", "\nEOF\n", "$(", "${", "case ", " in ", " esac", ";;", "&&", "||", "2>&1", "<<<",
    "<(", " do ", " done", "event review.run", "python3 agentops.py ", "--data-file ", "--data ", "echo ",
    "git commit -m ", "sh -c ", "for x in a b; do ", "{", "}"])


# Without shrinking, where the hook runs under ends_soon: a thread can't be stopped, so each shrink of a loop that
# came back would wait out the limit and leave one more thread spinning, to CI's 15-minute limit.
NO_SHRINK = settings(phases=set(Phase) - {Phase.shrink})


# no NUL: Bash can't hand one to a command, so no command holds one
@NO_SHRINK
@given(st.lists(SHELL_BITS | st.text(st.characters(exclude_characters="\x00"), max_size=4), max_size=30).map("".join))
def test_no_command_text_makes_it_crash(command):
    assert answer_check.would_record(command + " event review.run") in (True, False)
    assert ends_soon(answer_check.records_in, command, TMP), command
    answer_check.other_commands(command)


UNREADABLE = st.sampled_from(['; echo "unclosed', "; echo 'unclosed", "; echo )", "; echo $(date", " `"])


@given(data=st.data(), ids=IDS)
def test_a_recording_it_cannot_read_is_held(data, ids):
    prefix, core, _, _ = data.draw(recordings(ids))
    command = prefix + core + data.draw(UNREADABLE)
    assert answer_check.would_record(command), command


@given(data=st.data(), ids=IDS)
def test_a_held_record_is_saved_whole_for_the_turns_end(data, ids):
    prefix, core, _, record = data.draw(recordings(ids, variables=False))  # fuzz-4: a variable's record isn't read
    _n[0] += 1
    session = f"0f0e0d0c-0b0a-4908-8706-{_n[0]:012d}"
    assert hook(prefix + core, unanswered_transcript(ids), session=session) == set(ids)
    if "fuzz-5" in OPEN_FINDINGS and INLINE_THEN_SEMICOLON.search(core):  # fuzz-5: pinned below
        return
    saved = glob.glob(os.path.join(PENDING, session, "review-*.json"))
    assert len(saved) == 1, saved
    with open(saved[0]) as f:
        assert json.load(f) == record


def report(ids):
    return "## Findings\n" + "\n".join(f"**{i}** a finding" for i in ids)


def result(tid, text, **kw):
    return dict({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "content": [{"type": "text", "text": text}]}]}}, **kw)


def agent_call(tid, kind):
    return {"type": "tool_use", "id": tid, "name": "Agent", "input": {"subagent_type": kind, "prompt": "Mode: audit"}}


@given(data=st.data(), ids=IDS)
def test_an_audit_counts_answers_from_the_arbiters_report_on(data, ids):
    """An audit's record holds the arbiter's findings, whose ids are the reviewers' own: answers written before the
    arbiter's report answer the reviewers, not the arbiter."""
    early = data.draw(st.lists(st.sampled_from(ids), unique=True))
    late = data.draw(st.lists(st.sampled_from(ids), unique=True))
    entries = [{"type": "user", "message": {"role": "user", "content": "/architect:review audit"}},
               says(agent_call("t1", "architect:architect"), agent_call("t2", "architect:architect")),
               result("t1", report(ids)), result("t2", report(ids)),
               says(text("First thoughts:\n" + "\n".join(f"- {i}: adopt" for i in early))),
               says(agent_call("t3", "architect:arbiter"))]
    if data.draw(st.booleans()):  # the report as the call's result
        entries.append(result("t3", report(ids)))
    else:  # handed back as a message, before the call's result says so
        entries += [{"type": "attachment", "attachment": {"type": "queued_command", "prompt":
                     f'<agent-message from="arb9">\n{report(ids)}\n</agent-message>'}},
                    result("t3", 'This agent\'s report was delivered to you as a message from "arb9".',
                           toolUseResult={"agentId": "arb9"})]
    entries.append(says(text("\n".join(f"- {i}: adopt" for i in late) or "Recording it.")))
    path = record_file(record_of(ids, "audit", "a claim"), "")
    command = f"python3 agentops.py event review.run --data-file {path}"
    assert hook(command, entries) == ({i for i in ids if i not in late} or None)


# fuzz-5: an inline record followed straight by `;` (`--data '{…}'; echo $?`) is held but not saved for the turn's
# end: the `;` is read as part of the JSON, so the hook can't read the record whole and asks for the command again.
INLINE_THEN_SEMICOLON = re.compile(r"""--data[ =]'(?:[^']|'"'"')*';""")  # shlex.quote writes ' as '"'"'


def saved_after_hold(command):
    _n[0] += 1
    session = f"0f0e0d0c-0b0a-4908-8706-{_n[0]:012d}"
    held = hook(command, unanswered_transcript(["R1.C1"]), session=session)
    return held == {"R1.C1"} and len(glob.glob(os.path.join(PENDING, session, "review-*.json"))) == 1


PINNED["fuzz-5"] = ["python3 agentops.py event review.run --data "
                    + q(json.dumps(record_of(["R1.C1"], "quick", "a claim"))) + "; echo $?"]
if not all(saved_after_hold(c) for c in PINNED["fuzz-5"]):
    OPEN_FINDINGS.add("fuzz-5")


@pytest.mark.xfail("fuzz-5" in OPEN_FINDINGS, strict=True,
                   reason="fuzz-5: an inline record followed by `;` is held but not saved for the turn's end")
def test_an_inline_record_followed_by_a_semicolon_is_saved_when_held():
    for command in PINNED["fuzz-5"]:
        assert saved_after_hold(command), command


# fuzz-6: a `case` inside `$( )` in double quotes or a here-document: the first pattern's `)` closes the `$(`, so
# the branch that records is read as text and the command isn't held.
PINNED["fuzz-6"] = [f'echo "$(case $m in a) python3 agentops.py event review.run --data-file {PINNED_RECORD} ;; esac)"',
                    f"cat <<EOF\nnote: $(case $m in a|b) python3 agentops.py event review.run --data-file "
                    f"{PINNED_RECORD} ;; esac)\nEOF"]
if still_let_through("fuzz-6"):
    OPEN_FINDINGS.add("fuzz-6")


@pytest.mark.xfail("fuzz-6" in OPEN_FINDINGS, strict=True,
                   reason="fuzz-6: a case pattern's `)` closes a `$(` in quotes, hiding the recording")
def test_a_case_inside_a_quoted_substitution_that_records_is_held():
    for command in PINNED["fuzz-6"]:
        assert hook(command, unanswered_transcript(["R1.C1"])) == {"R1.C1"}, command


@NO_SHRINK
@given(space=st.sampled_from(ODD_SPACES), data=st.data(), ids=IDS)
def test_a_quoted_recording_with_another_kind_of_space_ends(space, data, ids):
    """A space the shell doesn't split on, beside --data-file in a recording quoted for another shell: the hook
    still answers, and at once. (A fix that split such a word again until it had no space in it looped forever.)"""
    _, core, _, _ = data.draw(recordings(ids, variables=False))
    at = data.draw(st.sampled_from(["before", "after", "both"]))
    odd = core.replace("--data-file", {"before": space + "--data-file", "after": "--data-file" + space,
                                       "both": space + "--data-file" + space}[at], 1)
    command = data.draw(st.sampled_from([f"bash -c {q(odd)}", f"sh -c {dq(odd)}", f"ssh host {q(odd)}",
                                         "bash -c " + q("bash -c " + q(odd))]))
    assert ends_soon(hook, command, unanswered_transcript(ids)), command


# ---------------------------------------------------------------- a held record's saved copy

REVIEWS = (0, 1, 2)
NUMBER = (1, 1, 2)  # three reviews of one session, two of which it gave the same number


def version(review, how):
    """The review's record as the session writes it: whole, or with something still to put right."""
    out = dict(record_of([f"R{NUMBER[review]}.{k}1" for k in "CST"], "quick", None), focus=f"review {review}")
    for k, f in enumerate(out["findings"]):  # the third review raises what the first did, in the same words
        f["claim"] = f"claim {k} of {review % 2}"
    first, last = out["findings"][0], out["findings"][-1]
    if how == "a finding left out":  # agentops takes this one: it can't know
        out["findings"].pop()
    elif how == "another claim":
        last["claim"] += " in other words"
    elif how == "another id":
        last["id"] = last["id"].replace("T1", "T2")
    elif how == "no id":
        del last["id"]
    elif how == "no claim":
        del first["claim"]
    elif how == "a wrong verdict":
        first["verdict"] = "agree"
    return out


def review_of(record):
    return int(record["focus"].split()[1])


HOW = st.sampled_from(["whole", "a finding left out", "another claim", "another id", "no id", "no claim",
                       "a wrong verdict"])
REVIEW = st.sampled_from(REVIEWS)
# run: the session writes the record to a file of its own and runs the command on it; fix: it writes it over the saved
# copy, as the turn's end asks when agentops refused that, and runs the command on the copy. The last value: whether a
# command this hook lets through runs (the person, or another hook, can still refuse it)
STEPS = st.lists(st.one_of(st.tuples(st.sampled_from(["run", "run", "fix"]), REVIEW, HOW, st.booleans()),
                           st.tuples(st.just("answer"), st.sampled_from([1, 2])), st.just(("end",))),
                 min_size=1, max_size=12)


@given(steps=STEPS)
def test_a_held_review_is_never_lost_nor_recorded_twice(steps):
    _n[0] += 1
    session, registry = f"0f0e0d0c-0b0a-4908-8707-{_n[0]:012d}", os.path.join(TMP, f"registry-{_n[0]}")
    ids = [f"R{n}.{k}" for n in (1, 2) for k in ("C1", "S1", "T1", "T2")]
    entries = started() + [hand_back(ids)]
    waiting = {}  # each held review's record that isn't in the registry yet, as last written
    # simulated time, one second an event: the clock's and the file system's own times differ by milliseconds
    clock, stamps = [1_800_000_000], {}

    def tick():
        clock[0] += 1
        return clock[0]

    def now():
        return datetime.datetime.fromtimestamp(tick(), datetime.timezone.utc)

    def stamp():
        """Give each copy that was just written the simulated time."""
        for path in glob.glob(os.path.join(PENDING, session, "review-*.json")):
            if os.path.getmtime(path) != stamps.get(path):
                stamps[path] = tick()
                os.utime(path, (stamps[path], stamps[path]))

    def run(argv, **_):
        """agentops itself, in this process, with a registry of its own."""
        if argv[2] == "event":
            with open(argv[-1]) as f:
                data = json.load(f)
            problem = agentops.event_problems("review.run", data)
            if not problem:
                agentops.record_event(registry, "review.run", data)
            return types.SimpleNamespace(returncode=1 if problem else 0, stdout="", stderr=problem or "")
        out = json.dumps({"reviews": agentops.review_records(registry)}) if argv[2] == "reviews" else ""
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    def recorded():
        return [review_of(r) for r in agentops.review_records(registry)]

    def saved():
        out = {}
        for path in glob.glob(os.path.join(PENDING, session, "review-*.json")):
            with open(path) as f:
                record = json.load(f)
            assert review_of(record) not in out, "two copies of one review"
            out[review_of(record)] = (path, record)
        return out

    def record_with(path, review, record, runs):
        """The recording command on this file, as the hook answers it."""
        had = review in saved()
        held = hook(f"python3 agentops.py event review.run --data-file {q(bash_path(path))}", entries, session)
        stamp()
        if held:
            waiting[review] = record
        else:
            if had and (review in waiting or saved()[review][1] != before.get(review, (None, None))[1]):
                waiting[review] = record
            if runs and run(["python3", "agentops.py", "event", path]).returncode == 0:
                waiting.pop(review, None)

    def end_turn():
        was = recorded()
        with open(TRANSCRIPT, "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(e) + "\n" for e in entries))
        answer_check.stop({"session_id": session, "transcript_path": TRANSCRIPT}, tries=1, pause=0)
        for review in REVIEWS:
            new = recorded().count(review) - was.count(review)
            assert new <= (review in waiting), f"review {review} was recorded again"
            if new:
                del waiting[review]
        assert set(saved()) == set(waiting), "a copy of a recorded review is left, or a waiting one is gone"

    with mock.patch.dict(os.environ, ARCHITECT_PENDING_DIR=PENDING, ARCHITECT_AGENTOPS="agentops.py",
                         CLAUDE_CODE_SESSION_ID=session), mock.patch.object(agentops, "now", now), \
            mock.patch.object(answer_check, "subprocess", types.SimpleNamespace(
                run=run, SubprocessError=subprocess.SubprocessError)):
        ever = set()
        for step in steps + [("answer", 1), ("answer", 2), ("end",), ("mend",), ("end",)]:
            before = saved()
            if step[0] == "answer":
                entries.append(says(text("\n".join(f"- **{i}**: adopt." for i in ids if i[1] == str(step[1])))))
            elif step[0] == "end":
                end_turn()
            elif step[0] == "mend":  # what agentops still refuses is put right, in the saved copy
                for review, (path, _) in saved().items():
                    waiting[review] = version(review, "whole")
                    with open(path, "w") as f:
                        json.dump(waiting[review], f)
                stamp()
            elif step[0] == "run":
                record = version(*step[1:3])
                record_with(record_file(record, ""), step[1], record, step[3])
            elif step[1] in before:  # fix
                path, record = before[step[1]][0], version(*step[1:3])
                with open(path, "w") as f:
                    json.dump(record, f)
                stamp()
                waiting[step[1]] = record
                record_with(path, step[1], record, step[3])
            ever |= set(waiting)
            for review, record in waiting.items():
                assert saved()[review][1] == record, f"review {review}'s record is neither saved nor recorded"
        assert not saved() and ever <= set(recorded())
