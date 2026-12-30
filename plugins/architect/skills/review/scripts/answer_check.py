#!/usr/bin/env python3
"""Hold the recording of an architect review until the session has answered each finding by id.

Step 5 of /architect:review asks for an Executor response, one line per finding by its id, before step 7 records the
review. A session can skip it and record straight after the report arrives (a fresh-session check caught one doing so),
and the record's verdicts are then the session's private notes, not answers the user saw.

As a PreToolUse hook on Bash, this looks at a command that records a `review.run` event, reads the finding ids from
the record (the command's own text when it holds the record, else its --data-file), finds in the transcript where the
review's report arrived, and denies the command, every time, while any id is missing from the session's own words
written since then: its text blocks and its status updates. A status update is a thinking block the app shows the
person as it is ("narration" in the block's signature, where the app's thinking display is "updates"); on 17 December
a session wrote its answers in one, in the same reply as a Bash call, and the hook held its record four times. Ids in
a tool call (the record itself, a question card) or in reasoning (a thinking block of any other kind) don't count.
When it refuses a command that does more than record, it names the other commands, since none of them ran either.
A report arrives as a hand-back, a task notification or an Agent call's result, never in a file read or another
tool's output. A command that only mentions a recording command records nothing and isn't held: a commit message, an
`echo`, a grep pattern, or a here-document written to a script nothing in the command runs.

An audit (/architect:review audit) has three reports: deep's two reviewers', then the arbiter's, which is the one list
the session answers. Its record (mode "audit") holds the arbiter's findings only, and their ids are the same strings
as the reviewers' own (R3.C1 in each report), so for an audit the session's words count from the arbiter's report on:
an answer to a reviewer's R3.C1 written before it is not an answer to the arbiter's.

Before refusing it looks again for a few seconds, since the app can write the transcript a moment after the hook
starts. It lets the command through whenever it can't tell: no record it can read, no findings, no transcript, or no
report in it.

When it refuses and can read the whole record, it saves it (per session, under ~/.claude/architect/pending). As a Stop
hook, at the end of the turn, it records each saved review once the session's words, the closing message included,
answer every id, and asks once (a Stop block) when one is still missing. A session's full Executor response often
lands only in its closing message, after its last command. When agentops refuses a saved record only because this
machine has no agent registry, the record is left saved, without a word, for a later turn's end once one is set up.
A saved copy goes only once the registry holds its review. A command that records it can be let through and still not
record it (agentops refuses the record, or the person refuses the command), so letting one through deletes nothing: the
copy becomes what the command was about to write, and the end of the turn asks agentops whether the review is in.
Run: answer_check.py hook|stop (the event on stdin)."""
import base64, binascii, datetime, glob, hashlib, json, os, re, shlex, subprocess, sys, time

REPORT = re.compile(r"<agent-message from=|<task-notification>")
AGENT_TOOLS = ("Agent", "Task")
FROM = re.compile(r'<agent-message from="([^"]+)"|<task-id>([^<]+)</task-id>')  # the agent a hand-back is from


def is_arbiter(block):
    """An Agent call that starts an audit's arbiter ("architect:arbiter", or "arbiter" without the plugin prefix)."""
    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
    return str(inp.get("subagent_type", "")).split(":")[-1] == "arbiter"


def strings(x):
    """Every string inside a transcript entry, for finding where an id was mentioned."""
    if isinstance(x, str):
        yield x
    elif isinstance(x, list):
        for v in x:
            yield from strings(v)
    elif isinstance(x, dict):
        for v in x.values():
            yield from strings(v)


def is_update(block):
    """A status update: a thinking block the app shows the person as it is, which its signature tags "narration"
    (reasoning is tagged "thinking"). The tag is near the start of the decoded signature."""
    sig = block.get("signature")
    if block.get("type") != "thinking" or not isinstance(sig, str):
        return False
    head = sig[:96]
    try:
        head = base64.b64decode(head + "=" * (-len(head) % 4))
    except (binascii.Error, ValueError):
        return False
    return b"narration" in head


def said(entry):
    """The session's own words in an assistant entry: its text blocks and status updates, not its reasoning or
    tool calls."""
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join((b.get("text") if b.get("type") == "text" else b.get("thinking")) or ""
                         for b in content if isinstance(b, dict) and (b.get("type") == "text" or is_update(b)))
    return ""


def named(fid, text):
    return re.search(r"(?<![0-9A-Za-z.])" + re.escape(fid) + r"(?![0-9A-Za-z])", text) is not None


def ids_in(text):
    """Finding ids in a record's text as JSON, or as JSON quoted inside a shell command, at any depth (`sh -c "sh -c
    \\"…\\""` puts three backslashes before each quote)."""
    return re.findall(r'\\*"id\\*"\s*:\s*\\*"([^"\\]+)', text)


def loop_values(command):
    """The values a shell `for VAR in a b c; do` gives each of its variables, as the command line spells them."""
    out = {}
    for var, values in re.findall(r"\bfor\s+(\w+)\s+in\s+([^;\n]*?)\s*;\s*do\b", command):
        words = values.split()
        if words and not any(c in values for c in "$`*?["):
            out[var] = words
    return out


def braces(path):
    """A path with one {a,b} in it, as the shell expands it."""
    m = re.search(r"\{([^{}]*,[^{}]*)\}", path)
    if not m:
        return [path]
    return [p for v in m.group(1).split(",") for p in braces(path[:m.start()] + v + path[m.end():])]


# a single-quoted string, a double-quoted one, or a backslash and the character it escapes, as shlex reads them
QUOTED = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.""", re.S)


def in_double_quotes(m):
    """A double-quoted string without the backslash the shell takes off before `$` and a backtick, which shlex keeps
    (it takes it off only before `"` and `\\`): `sh -c "… --data-file \\"\\$F\\""` hands on "$F", not "\\$F"."""
    s = m.group(0)
    if not s.startswith('"'):
        return s
    return re.sub(r"\\(.)", lambda e: e.group(1) if e.group(1) in "$`" else e.group(0), s, flags=re.S)


def shell_words(text):
    """The command's words, as the shell splits them: `;`, `&&` and `|` end a word, and quotes are taken off."""
    try:
        lexer = shlex.shlex(QUOTED.sub(in_double_quotes, text), posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        return list(lexer)
    except ValueError:
        return text.split()


# NAME=value, also as the first command in backticks (`x=\`S=/tmp && … "$S/r.json"\``), where the backtick sticks
# to the word; in `$( )` the `(` is a word of its own
SET = re.compile(r"^(?:[A-Za-z_]\w*=)?`?([A-Za-z_]\w*)=([^$`\0]*)$")


def data_files(command, cwd):
    """The --data-file paths the command names, resolved. A path the hook can't resolve is left out: a variable
    it can't see, or `$$` (the shell's process id) matching no file. `$$` gives the newest file that fits, a `for`
    loop's variable gives one path per value, and a variable set earlier in the command (`F=/tmp/r.json; …
    --data-file "$F"`) its value."""
    words, i = shell_words(command), 0
    while i < len(words):  # a recording handed to another command as one word (`bash -c "… --data-file f"`,
        w = words[i]       # `ssh host '…'`), at any depth (`bash -c "bash -c \\"…\\""`)
        # only the shell's own blanks split a word: one that holds another kind of space (U+00A0) comes back whole,
        # and splitting it again and again never ended (the fuzz session's timing found it)
        if "--data-file" in w and any(c in " \t\n" for c in w):
            more = shell_words(w)
            if more != [w]:
                words += more
        i += 1
    loops = loop_values(command)
    out, sets = [], {}
    for i, w in enumerate(words):
        m = SET.match(w)
        if m:
            sets[m.group(1)] = m.group(2)
        path = None
        if w == "--data-file" and i + 1 < len(words):
            path = words[i + 1]
        elif w.startswith("--data-file="):
            path = w.split("=", 1)[1]
        if path is None:
            continue
        for var, value in sets.items():
            path = re.sub(r"\$(?:" + var + r"\b|\{" + var + r"\})", lambda _, v=value: v, path)
        paths = [path.rstrip("`)")]  # `… --data-file f` in backticks, `$(… --data-file f)`
        for var, values in loops.items():
            pattern = re.compile(r"\$(?:" + var + r"\b|\{" + var + r"\})")
            paths = [pattern.sub(v, p) for p in paths for v in values] if any(pattern.search(p) for p in paths) \
                else paths
        for p in [b for q in paths for b in braces(q)]:
            p = os.path.expanduser(os.path.expandvars(p.replace("$$", "\0")))
            if not os.path.isabs(p):
                p = os.path.join(cwd or os.getcwd(), p)
            if "\0" in p:  # the shell's process id, which the hook can't know: take the newest file that fits
                hits = glob.glob(glob.escape(p).replace("\0", "*"))
                p = max(hits, key=os.path.getmtime) if hits else None
            if p and "$" not in p:
                out.append(p)
    return out


SETUP = re.compile(r"^(?:\w+=\S*|export|cd|mkdir|\[|\[\[|test|true|:)$")
RECORD_HEREDOC = "<<RECORD"


def without_heredocs(command):
    """The command with each here-document's body taken out. One whose body holds the record (`cat > f <<'EOF'`
    then the JSON) has its `<<` written as <<RECORD, so the command that writes it counts as part of recording."""
    out, end, opener = [], None, None  # opener: (the line that starts the here-document, its `<<` text)
    for line in command.split("\n"):
        if end is not None:
            if line.strip() == end:
                end = None
            elif '"findings"' in line and opener is not None:
                out[opener[0]] = out[opener[0]].replace(opener[1], RECORD_HEREDOC, 1)
                opener = None
            continue
        out.append(line)
        m = re.search(r"<<-?\s*['\"]?(\w+)['\"]?", line)
        end, opener = (m.group(1), (len(out) - 1, m.group(0))) if m else (None, None)
    return "\n".join(out)


RECORDING = re.compile(r"\bevent\s+review\.run\b")
# commands that read, move or list a file without running it
NOT_RUN = {"cat", "chmod", "chown", "cp", "diff", "du", "echo", "file", "git", "grep", "head", "less", "ln", "ls",
           "mv", "printf", "rg", "rm", "sed", "shellcheck", "stat", "tail", "tee", "test", "touch", "wc", "["}
# commands that can be handed a recording command's text (an argument, a here-document) without running it
MENTION = NOT_RUN | {"gh"}
KEYWORDS = {"!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "time", "esac"}
ASSIGN = re.compile(r"^\w+(\[[^]]*\])?\+?=")
OPERATOR = re.compile(r"&&|\|\||;;&|;;|;&|\|&|[;&|\n]")
REDIRECT = re.compile(r"\d*(&>>|&>|>>|>\||>&|<<<|<<-|<<|<>|<&|>|<)")
QUIET = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty")


class Cmd:
    """One simple command: its words (a substitution's place written as \0), the scripts substituted into them
    (`$( )`, backticks, `<( )`, a subshell), the text fed to its stdin (here-documents, here-strings), the files its
    output is written to, and whether its output stays on stdout."""

    def __init__(self):
        self.words, self.subs, self.stdin, self.targets, self.stdout = [], [], [], [], True
        self.subshell = False  # `( … )`: what its commands print is its output, as a MENTION command's is


class Shell:
    """A rough reading of a Bash command, enough to tell which command each piece of text goes to: quotes, `$( )`,
    backticks, here-documents (also inside `$( )`, as in `git commit -m "$(cat <<'EOF' … EOF)"`), here-strings,
    redirections, pipes, command lists and `case` patterns. Raises ValueError (or IndexError) on text it can't
    read."""

    def __init__(self, text):
        self.s, self.i, self.pending, self.commands = text, 0, [], []
        self.cases, self.pattern = 0, False  # open `case … esac`s, and whether a pattern (`a|b)`) comes next

    def script(self, end=None):
        """The pipelines (lists of Cmd) up to `end` (`)` or a backtick), or to the end of the text."""
        s, out, pipe, cmd = self.s, [], [], Cmd()
        while True:
            if self.i >= len(s):
                if end:
                    raise ValueError("unclosed " + end)
                break
            c = s[self.i]
            if self.pattern and c in "()":  # a `case` pattern's brackets, also in `$(case …)`: no command, no end
                self.i += 1
                if c == ")":
                    self.pattern, cmd = False, Cmd()
                continue
            if c == end:
                self.i += 1
                break
            if c in " \t":
                self.i += 1
            elif s.startswith("\\\n", self.i):
                self.i += 2
            elif c == "#":  # a comment, to the line's end
                nl = s.find("\n", self.i)
                self.i = len(s) if nl < 0 else nl
            elif c == "(" or s.startswith(("<(", ">("), self.i):  # a subshell or a process substitution
                if c == "(" and not [w for w in cmd.words if w not in KEYWORDS]:
                    cmd.subshell = True
                self.i += 1 if c == "(" else 2
                cmd.words.append("\0")
                cmd.subs.append(self.script(")"))
            elif c == ")":
                raise ValueError("unopened )")
            elif REDIRECT.match(s, self.i):
                self.redirect(REDIRECT.match(s, self.i), cmd, end)
            elif OPERATOR.match(s, self.i):
                op = OPERATOR.match(s, self.i).group(0)
                self.i += len(op)
                self.close(cmd, pipe)
                cmd = Cmd()
                if op not in ("|", "|&"):
                    if pipe:
                        out.append(pipe)
                    pipe = []
                if op in (";;", ";&", ";;&") and self.cases:
                    self.pattern = True
                if op == "\n":
                    self.bodies()
            else:
                word, subs, _ = self.word(end)
                head = [w for w in cmd.words if w not in KEYWORDS]  # `do case $x in`
                if word == "esac" and self.cases and not head:
                    self.cases, self.pattern = self.cases - 1, False
                elif word == "in" and len(head) == 2 and head[0] == "case":
                    self.cases, self.pattern, cmd = self.cases + 1, True, Cmd()
                    continue
                cmd.words.append(word)
                cmd.subs.extend(subs)
        self.close(cmd, pipe)
        if pipe:
            out.append(pipe)
        return out

    def close(self, cmd, pipe):
        if cmd.words or cmd.subs or cmd.stdin or cmd.targets or any(p[3] is cmd for p in self.pending):
            pipe.append(cmd)
            self.commands.append(cmd)

    def redirect(self, m, cmd, end):
        op, fd = m.group(1), m.group(0)[:-len(m.group(1))]
        self.i = m.end()
        while self.i < len(self.s) and self.s[self.i] in " \t":
            self.i += 1
        word, subs, quoted = self.word(end)
        if op in ("<<", "<<-"):  # its body starts on the next line
            self.pending.append((word, op == "<<-", not quoted, cmd))
            return
        cmd.subs.extend(subs)
        if op == "<<<":
            cmd.stdin.append(word)
        elif op in (">", ">>", ">|", "&>", "&>>") or (op == ">&" and not (word.isdigit() or word == "-")):
            if word not in QUIET:
                cmd.targets.append(word)
            if fd in ("", "1"):
                cmd.stdout = False

    def bodies(self):
        """Read the here-documents started on the line just ended."""
        pending, self.pending, s = self.pending, [], self.s
        for delim, _, expand, cmd in pending:
            lines = []
            while self.i < len(s):
                nl = s.find("\n", self.i)
                nl = len(s) if nl < 0 else nl
                line, self.i = s[self.i:nl], min(nl + 1, len(s))
                if line.strip() == delim:
                    break
                lines.append(line)
            body = "\n".join(lines)
            cmd.stdin.append(body)
            if expand and ("$(" in body or "`" in body):  # an unquoted delimiter: Bash runs these
                inner = Shell(body)
                inner.quoted(None, cmd.subs)
                self.commands.extend(inner.commands)

    def word(self, end=None):
        """One word: its text without quotes, the scripts substituted into it, and whether any of it was quoted."""
        s, text, subs, quoted = self.s, [], [], False
        while self.i < len(s):
            c = s[self.i]
            if c in " \t\n;&|<>()" or c == end:
                break
            if c == "\\":
                if not s.startswith("\\\n", self.i):
                    text.append(s[self.i + 1:self.i + 2])
                self.i += 2
            elif c == "'":
                j = s.index("'", self.i + 1)
                text.append(s[self.i + 1:j])
                self.i, quoted = j + 1, True
            elif c == '"':
                self.i += 1
                text.append(self.quoted('"', subs))
                quoted = True
            elif s.startswith("$'", self.i):
                j = self.i + 2
                while s[j] != "'":
                    j += 2 if s[j] == "\\" else 1
                text.append(s[self.i + 2:j])
                self.i, quoted = j + 1, True
            elif c in "$`":
                self.expansion(text, subs)
            else:
                text.append(c)
                self.i += 1
        return "".join(text), subs, quoted

    def quoted(self, close, subs):
        """Text in double quotes up to `close`, or a here-document's body (close None)."""
        s, text = self.s, []
        while True:
            if self.i >= len(s):
                if close:
                    raise ValueError("unclosed quote")
                break
            c = s[self.i]
            if c == close:
                self.i += 1
                break
            if c == "\\" and s[self.i + 1:self.i + 2] in ('$', '`', '"', '\\', '\n'):
                text.append(s[self.i + 1] if s[self.i + 1] != "\n" else "")
                self.i += 2
            elif c in "$`":
                self.expansion(text, subs)
            else:
                text.append(c)
                self.i += 1
        return "".join(text)

    def expansion(self, text, subs):
        s = self.s
        if s.startswith("$(", self.i) or s[self.i] == "`":
            self.i += 2 if s[self.i] == "$" else 1
            subs.append(self.script(")" if s[self.i - 1] == "(" else "`"))
            text.append("\0")
        elif s.startswith("${", self.i):
            j = s.index("}", self.i)
            text.append(s[self.i:j + 1])
            self.i = j + 1
        else:
            text.append("$")
            self.i += 1


def command_at(cmd):
    """Where the command's name is among its words (after `if`, `do`, `X=1` …), or None when it only sets a variable."""
    return next((i for i, w in enumerate(cmd.words) if w not in KEYWORDS and not ASSIGN.match(w)), None)


def command_name(cmd):
    at = command_at(cmd)
    return None if at is None else os.path.basename(cmd.words[at])


def runs(script, targets):
    """Whether the script runs a recording, and whether a recording's text reaches its output. A command that only
    mentions one (`echo`, `git commit -m`, `cat` of a here-document) passes the text on, to its output or the files it
    writes, which are added to targets; any other command handed the text (`bash`, `sh -c`, `eval`, `python3`, a
    variable) may run it."""
    printed = False
    for pipe in script:
        flowing = False
        for cmd in pipe:
            text = flowing or bool(RECORDING.search(" ".join(cmd.words))) or any(RECORDING.search(b)
                                                                                for b in cmd.stdin)
            printed_inside = False
            for sub in cmd.subs:
                ran, out = runs(sub, targets)
                if ran:
                    return True, False
                printed_inside = printed_inside or out
            if not (text or printed_inside):
                flowing = False
                continue
            name = command_name(cmd)
            # a subshell passes on what its own commands print; text piped or fed into it may be run there
            if name not in MENTION and not (cmd.subshell and not text):
                return True, False
            targets.extend(cmd.targets)
            if name == "tee":
                targets.extend(w for w in cmd.words[command_at(cmd) + 1:] if not w.startswith("-"))
            flowing = cmd.stdout
        printed = printed or flowing
    return False, printed


def would_record(command):
    """Whether the command would run a recording: `event review.run` as a command's own words (`python3 agentops.py
    event review.run`, `rig.sh run … -- …`), or as text handed to a command that may run it (`bash <<EOF`,
    `cat <<EOF | sh`, `sh -c "…"`, `X=$(cat <<EOF)`), or written to a file the command then runs. Text that only
    mentions it records nothing: a commit message (`git commit -m "$(cat <<'EOF' …)"`), `echo "…"`, a grep pattern,
    a comment, or a here-document written to a file nothing runs (a script being written, a test's text). Held when
    the command can't be read."""
    if not RECORDING.search(command):
        return False
    shell = Shell(command)
    try:
        script = shell.script()
    except (ValueError, IndexError, RecursionError):
        return True
    targets = []
    ran, _ = runs(script, targets)
    if ran:
        return True
    names = {os.path.basename(t) for t in targets if t not in QUIET}
    for cmd in shell.commands:
        name = command_name(cmd)
        if names and name and name not in NOT_RUN and any(os.path.basename(w) in names for w in cmd.words):
            return True  # run as a command, or handed to one (`sh f`, `./f`, `rig.sh run … -- sh f`)
    return False


def other_commands(command):
    """The commands that run beside the recording in the same Bash call (`gh pr ready 68; ... event review.run`),
    which the hook's refusal stops too. Setting a variable, writing the record or testing a path only serve the
    recording, so they are left out. None when the command can't be split."""
    text = without_heredocs(command)
    parts, start, i, quote, depth = [], 0, 0, None, 0
    while i < len(text):  # split at `;`, `&&`, `||` and line ends outside quotes, `$( )` and `( )`
        c = text[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 1
            elif c == quote:
                quote = None
        elif c == "\\":
            i += 1
        elif c in "'\"`":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif depth == 0 and (c in ";\n" or text[i:i + 2] in ("&&", "||")):
            parts.append(text[start:i])
            i += 1 if c in ";\n" else 2
            start = i
            continue
        i += 1
    if quote or depth:
        return None
    parts.append(text[start:])
    out = []
    for part in (" ".join(p.split()) for p in parts):
        if part and not re.search(r"\bevent\s+review\.run\b", part) and not SETUP.match(part.split()[0]) \
                and RECORD_HEREDOC not in part:
            out.append(part)
    return out


def inline_record(command):
    """The record a command holds in its own text: a here-document's body, or the value of --data."""
    for m in re.finditer(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n(.*?)\n\s*\1\s*(?:\n|$)", command, re.S):
        if '"findings"' in m.group(2):
            try:
                return json.loads(m.group(2))
            except ValueError:
                pass
    words = shell_words(command)  # `--data '{…}'; echo $?`: the `;` is a word of its own
    for i, w in enumerate(words):
        value = words[i + 1] if w == "--data" and i + 1 < len(words) else w[7:] if w.startswith("--data=") else None
        if value and '"findings"' in value:
            try:
                return json.loads(value)
            except ValueError:
                pass
    return None


def is_audit(record):
    return isinstance(record, dict) and record.get("mode") == "audit"


def ids_of(record):
    return [f["id"] for f in record.get("findings") or [] if isinstance(f, dict) and isinstance(f.get("id"), str)]


def records_in(command, cwd):
    """Each record the command holds or names: (its finding ids, the record itself or None when the hook can't
    read it whole)."""
    if '"findings' in command or '\\"findings' in command:  # the record is in the command (--data, a heredoc)
        record = inline_record(command)
        if isinstance(record, dict):
            return [(ids_of(record), record)]
        return [(ids_in(command.split("findings", 1)[1]), None)]
    out = []
    for path in data_files(command, cwd):
        try:
            with open(path) as f:
                record = json.load(f)
            out.append((ids_of(record), record))
        except Exception:
            continue
    return out


# --- a held record is saved, and recorded when the turn ends. On 17 December a fresh cloud session answered each
# finding by id only in its turn's closing message: its words beside its commands were short status updates. The
# closing message comes after the last command, so the record was held every time and never written.

def pending_dir(session):
    root = os.environ.get("ARCHITECT_PENDING_DIR") or os.path.join(
        os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "architect", "pending")
    return os.path.join(root, re.sub(r"[^\w.-]", "_", session))


def claims_of(record):
    """(id, claim) of each finding that has a claim; its id is None where it has none."""
    return [(f["id"] if isinstance(f.get("id"), str) else None, f["claim"]) for f in record.get("findings") or []
            if isinstance(f, dict) and isinstance(f.get("claim"), str) and f["claim"].strip()]


def same_review(a, b):
    """Whether two records are of one review, one of them corrected since: a finding added, an id or a field put
    right. The claims tell. On 30 December 2026 the owner's registry held 835 pairs of reviews that shared a session,
    and only the one review recorded twice had a claim in common. The review's number alone doesn't: 10 of the pairs
    were different reviews with one number, two of them recorded within the same minute, and taking one for the other
    loses a record."""
    mine, theirs = claims_of(a), claims_of(b)
    if mine and [c for _, c in mine] == [c for _, c in theirs]:
        return True  # only ids or other fields differ, the review's number perhaps
    ids = set(ids_of(a)), set(ids_of(b))
    if not {i.split(".")[0] for i in ids[0]} & {i.split(".")[0] for i in ids[1]}:
        return False
    if {c for _, c in mine} & {c for _, c in theirs}:
        return True
    # no claim in common, with ids that are: another review of that number, unless the claims are what was missing
    shared = ids[0] & ids[1]
    return bool(shared) and not shared & {i for i, _ in mine} & {i for i, _ in theirs}


def saved_copy(session, record):
    """The file this review's record was saved in when it was held earlier, or None."""
    for path in sorted(glob.glob(os.path.join(pending_dir(session), "review-*.json"))):
        try:
            with open(path) as f:
                if same_review(json.load(f), record):
                    return path
        except (OSError, ValueError, AttributeError, TypeError):
            continue  # a copy that can't be read as a record is none of this review
    return None


def write_record(path, record):
    """Write a saved copy whole, or leave the one that is there as it was."""
    with open(path + ".tmp", "w") as f:
        json.dump(record, f)
    os.replace(path + ".tmp", path)


def save_pending(session, record):
    """Save a held record: over the copy of the same review where there is one, or under a new name that sorts by when
    it was saved, so two reviews held in one turn are recorded in their order (a name of the ids' hash alone recorded
    review 2 first in a fresh cloud session on 17 December)."""
    os.makedirs(pending_dir(session), exist_ok=True)
    key = hashlib.sha1(json.dumps(record, sort_keys=True).encode()).hexdigest()[:12]
    write_record(saved_copy(session, record)
                 or os.path.join(pending_dir(session), f"review-{time.time_ns():020d}-{key}.json"), record)


def about_to_record(session, record):
    """A command that records this review was let through. It hasn't run yet, and agentops can still refuse its record
    (a missing field), so a copy saved when it was held earlier stays: it becomes what the command is about to write.
    The turn's end drops it once the registry holds the review, recorded since the copy was last written. So a copy
    that already says the same is left alone: the same command may have run before."""
    path = saved_copy(session, record)
    if not path:
        return
    with open(path) as f:
        same = json.load(f) == record
    if not same:
        write_record(path, record)


def agentops_script():
    """agentops.py, from the newest agentops plugin installed, or else the newest synced from the claude.ai account
    (plugins/synced/<bucket>/agentops, or agentops~g<generation>); None when there is neither."""
    if os.environ.get("ARCHITECT_AGENTOPS"):
        return os.environ["ARCHITECT_AGENTOPS"]
    plugins = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "plugins")
    tail = ("skills", "ops", "scripts", "agentops.py")

    def number(v):
        return [int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", v)]

    found = glob.glob(os.path.join(plugins, "cache", "*", "agentops", "*", *tail))
    if found:
        return max(found, key=lambda p: number(p.split(os.sep)[-5]))

    def synced_version(p):
        try:
            top = p
            for _ in tail:
                top = os.path.dirname(top)
            with open(os.path.join(top, ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
                return number(str(json.load(f).get("version")))
        except (OSError, ValueError, AttributeError):
            return []

    found = [p for name in ("agentops", "agentops~g*")
             for p in glob.glob(os.path.join(plugins, "synced", "*", name, *tail))]
    return max(found, key=synced_version) if found else None


def recorded_reviews(script, session, days):
    """This session's reviews in the agent registry over the last days: [(when, the record)], from agentops' own list.
    The registry is what tells whether a command that was let through recorded its review: its output can be cut,
    redirected or gone. Empty when agentops can't say: a review recorded twice is better than one lost."""
    try:
        r = subprocess.run([sys.executable, script, "reviews", "--json", "--days", str(days)], capture_output=True,
                           text=True, timeout=10)
        return [(datetime.datetime.fromisoformat(review["at"].replace("Z", "+00:00")).timestamp(), review)
                for review in json.loads(r.stdout)["reviews"] if review["session"] == session]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return []


def no_registry(said_back):
    """Whether agentops refused a record only because this machine has no agent registry: its last line is
    agentops' own `no registry: run `agentops init --remote <git url>` first`. agentops looks for the registry
    before it reads the record, so nothing is known yet to be wrong with the record. A field agentops quotes in its
    refusal can hold those words, but never on the last line, which then says to fix the data."""
    lines = said_back.strip().splitlines()
    return bool(lines) and lines[-1].startswith("no registry: run `agentops init")


def delivered(entry):
    """The text of a hand-back or a notice the app delivers to the session: a queued command, or the user turn's own
    text. Not a tool's result: on 18 December a file the session read (dev/live-registry.sh) held a sample report, and
    the hook took it for the review's."""
    if entry.get("type") == "attachment":
        att = entry.get("attachment") or {}
        return list(strings(att.get("prompt"))) if att.get("type") == "queued_command" else []
    if entry.get("type") != "user":
        return []
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return [content]
    return [b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"
            and isinstance(b.get("text"), str)] if isinstance(content, list) else []


def unanswered(ids, transcript, last="", audit=False):
    """The ids the session hasn't named in its own words since the review's report arrived, `last` (the turn's
    closing message) included; None if it can't tell. For an audit, the report is the arbiter's; where no arbiter's
    report names an id, the first report that does, as for any review."""
    entries = []
    for line in open(transcript, encoding="utf-8", errors="replace"):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and not e.get("isSidechain") and not e.get("isCompactSummary"):
            entries.append(e)
    # the arbiter's calls, and its agent ids, which a hand-back names; a hand-back can arrive before its call's result
    arbiter_calls, arbiters = set(), set()
    for e in entries if audit else []:
        for b in (e.get("message") or {}).get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in AGENT_TOOLS and is_arbiter(b):
                arbiter_calls.add(b.get("id"))
            elif isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in arbiter_calls \
                    and isinstance(e.get("toolUseResult"), dict):
                arbiters.add(e["toolUseResult"].get("agentId"))
    agent_calls = set()
    start = None
    for i, e in enumerate(entries):
        content = (e.get("message") or {}).get("content")
        blocks = content if isinstance(content, list) else []
        if e.get("type") == "assistant":
            agent_calls.update(b.get("id") for b in blocks
                               if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in AGENT_TOOLS)
            continue
        # where a report can arrive: an Agent call's result, or a hand-back or task notification
        results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"
                   and b.get("tool_use_id") in (arbiter_calls if audit else agent_calls)]
        texts = [s for b in results for s in strings(b.get("content"))]
        for s in delivered(e):
            sender = FROM.search(s[:400])
            if REPORT.search(s) and (not audit or (sender and (sender.group(1) or sender.group(2).strip()) in arbiters)):
                texts.append(s)
        if any(named(fid, s) for s in texts for fid in ids):
            start = i  # the first place this review's ids show up: its report
            break
    if start is None:
        return unanswered(ids, transcript, last) if audit else None
    text = "\n".join([said(e) for e in entries[start:] if e.get("type") == "assistant"] + [last or ""])
    return [fid for fid in ids if not named(fid, text)]


def check(event, tries=4, pause=1.0):
    command = (event.get("tool_input") or {}).get("command") or ""
    if not would_record(command):
        return None
    session = event.get("session_id")
    records = [(list(dict.fromkeys(ids)), record) for ids, record in records_in(command, event.get("cwd")) if ids]
    transcript = event.get("transcript_path")
    if not records or not transcript or not os.path.exists(transcript):
        return None
    for attempt in range(tries):
        # The app can write the transcript a moment after the hook starts: text the session wrote just before
        # this command, in the same message, may not be there yet. Look again before refusing.
        missing = [fid for ids, record in records for fid in (unanswered(ids, transcript, audit=is_audit(record))
                                                               or [])]
        if not missing:
            for _, record in records if session else []:
                if record is not None:
                    about_to_record(session, record)
            return None
        if attempt + 1 < tries:
            time.sleep(pause)
    missing = list(dict.fromkeys(missing))
    saved = bool(session) and all(record is not None for _, record in records)
    if saved:
        try:
            for _, record in records:
                save_pending(session, record)
        except OSError:
            saved = False
    if saved:
        reason = ("Not recorded yet, but saved: it will be recorded when this turn ends, once your messages answer "
                  "each of the review's findings by its id. " + ("Finding " if len(missing) == 1 else
                  "Findings ") + ", ".join(missing) + (" has" if len(missing) == 1 else " have") + " no "
                  "answer in your messages since its report arrived. Don't run this command again. Write the answers "
                  "in your closing message, the one that ends this turn (step 5 of /architect:review): if the report "
                  "came back as a message, one line saying the full report is in its card; then the Executor "
                  "response, one line per finding, by its id (adopt, decline with the reason, or needs your call). "
                  "Not beside a command: words written with a tool call can reach the transcript only as a short "
                  "status update, without the ids.")
    else:
        reason = ("Not recorded yet: the review's findings " + ", ".join(missing) + " have no answer in your "
                  "messages since its report arrived. Step 5 of /architect:review comes first: an Executor response "
                  "with one line per finding, by its id (adopt, decline with the reason, or needs your call), as text "
                  "in your message to the user, not only in the record, a question card or your reasoning. Then run "
                  "this command again.")
    rest = other_commands(command)
    if rest:
        reason += (" None of this command ran, " + ", ".join("`" + c + "`" for c in rest) + " included: run "
                   + ("it" if len(rest) == 1 else "them") + " on " + ("its" if len(rest) == 1 else "their") + " own.")
    elif rest is None:
        reason += " None of this command ran: if it did more than record the review, run the rest on its own."
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def stop(event, tries=4, pause=1.0):
    """At the end of a turn, record each review this session's hook held, once the closing message answers it."""
    # dev/live-registry.sh --late sets this, to run agentops' own Stop hook (commit and push) before this one, as on
    # 17 December
    time.sleep(float(os.environ.get("ARCHITECT_STOP_DELAY") or 0))
    session, transcript = event.get("session_id"), event.get("transcript_path")
    folder = pending_dir(session) if session else None
    if not folder or not os.path.isdir(folder):
        return None
    files = sorted(glob.glob(os.path.join(folder, "review-*.json")))
    if not files:
        return None
    last = event.get("last_assistant_message") or ""
    recorded, missing, refused = [], [], []
    script = agentops_script()
    oldest = time.time() - min(map(os.path.getmtime, files))
    done = recorded_reviews(script, session, int(oldest // 86400) + 2) if script else []
    for path in files:
        try:
            with open(path) as f:
                record = json.load(f)
            ids = list(dict.fromkeys(ids_of(record)))
            saved = os.path.getmtime(path)
        except (OSError, ValueError):
            continue
        if any(when >= saved and same_review(r, record) for when, r in done):
            os.remove(path)  # a command the hook let through recorded it, since this copy was last written
            continue
        left = None
        for attempt in range(tries):  # the closing message can reach the transcript a moment late
            left = unanswered(ids, transcript, last, is_audit(record)) if transcript and os.path.exists(transcript) \
                else None
            if not left or attempt + 1 == tries:
                break
            time.sleep(pause)
        if left:
            missing += left
            continue
        if not script:  # agentops isn't installed: the review isn't recorded anywhere (step 7 skips it)
            os.remove(path)
            continue
        try:
            r = subprocess.run([sys.executable, script, "event", "review.run", "--data-file", path],
                               capture_output=True, text=True, timeout=15,
                               env=dict(os.environ, CLAUDE_CODE_SESSION_ID=session))
            ok, said_back = r.returncode == 0, (r.stdout + r.stderr).strip()
        except (OSError, subprocess.SubprocessError) as e:
            ok, said_back = False, str(e)
        if ok:
            os.remove(path)
            recorded.append(ids[0].split(".")[0] if ids else "a review")
        elif no_registry(said_back):
            # 19 December, a cloud session with no registry: refused for that at six turn ends in a row, each one
            # blocked asking for a fix the session couldn't make. Step 7 skips recording there; keep the file for a
            # later turn's end, once a registry is set up (`agentops init`)
            continue
        else:
            refused.append((path, script, " ".join(said_back.splitlines()[-3:])[:400]))
    note = ("architect: recorded " + ", ".join("review " + r for r in recorded) + " at the end of this turn."
            if recorded else "")
    if recorded:
        # agentops' own Stop hook runs beside this one and may have pushed the registry already: on 17 December it
        # pushed in the same second, without the records, and they reached the registry only a turn later. Commit
        # them now; in a cloud session, whose container can go at any time, push too, as agentops does each turn
        cmd = [sys.executable, script, "sync", "-m", f"architect: reviews recorded at turn end {session}"]
        if not os.environ.get("CLAUDE_CODE_REMOTE"):
            cmd.append("--no-push")
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
            if r.returncode != 0 or "failed" in r.stdout:
                note += " The registry wasn't pushed: " + " ".join((r.stdout + r.stderr).split())[-200:]
        except (OSError, subprocess.SubprocessError) as e:
            note += f" The registry wasn't pushed: {e}"
    if (missing or refused) and not event.get("stop_hook_active"):
        reason = []
        if missing:
            missing = list(dict.fromkeys(missing))
            reason.append("The architect review's record is saved, not recorded yet: "
                          + ("finding " if len(missing) == 1 else "findings ") + ", ".join(missing)
                          + (" has" if len(missing) == 1 else " have") + " no answer in your messages. Write the "
                          "Executor response now, as text in your closing message: one line per finding, by its id "
                          "(adopt, decline with the reason, or needs your call). It is recorded when your turn "
                          "ends; don't run the recording command.")
        for path, script, said_back in refused:
            reason.append(f"agentops refused the saved review record {path}: {said_back} Fix the file, then run "
                          f"`python3 {script} event review.run --data-file {path}`.")
        if note:
            reason.append(note)
        return {"decision": "block", "reason": " ".join(reason)}
    return {"systemMessage": note} if note else None


def main():
    if sys.argv[1:] not in (["hook"], ["stop"]):
        sys.exit("usage: answer_check.py hook|stop  (a PreToolUse or Stop event on stdin)")
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        pause = float(os.environ.get("ARCHITECT_ANSWER_CHECK_PAUSE") or 1.0)  # tests shorten it
        out = (check if sys.argv[1] == "hook" else stop)(json.loads(raw or "{}"), pause=pause)
    except Exception:
        out = None  # never block a command, or a turn's end, because this check broke
    if out:
        print(json.dumps(out))


if __name__ == "__main__":
    main()
