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
tool's output. A command that only writes a recording command into a file (a here-document to a script nothing in
the command runs) records nothing and isn't held.

Before refusing it looks again for a few seconds, since the app can write the transcript a moment after the hook
starts. It lets the command through whenever it can't tell: no record it can read, no findings, no transcript, or no
report in it.

When it refuses and can read the whole record, it saves it (per session, under ~/.claude/architect/pending). As a Stop
hook, at the end of the turn, it records each saved review once the session's words, the closing message included,
answer every id, and asks once (a Stop block) when one is still missing. A session's full Executor response often
lands only in its closing message, after its last command. Run: answer_check.py hook|stop (the event on stdin)."""
import base64, binascii, glob, hashlib, json, os, re, shlex, subprocess, sys, time

REPORT = re.compile(r"<agent-message from=|<task-notification>")
AGENT_TOOLS = ("Agent", "Task")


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
    """Finding ids in a record's text as JSON, or as JSON quoted inside a shell command."""
    return re.findall(r'\\?"id\\?"\s*:\s*\\?"([^"\\]+)', text)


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


def data_files(command, cwd):
    """The --data-file paths the command names, resolved. A path the hook can't resolve is left out: a variable
    it can't see, or `$$` (the shell's process id) matching no file. `$$` gives the newest file that fits, and a
    `for` loop's variable gives one path per value."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)  # `;`, `&&` and `|` end a word
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except ValueError:
        words = command.split()
    loops = loop_values(command)
    out = []
    for i, w in enumerate(words):
        path = None
        if w == "--data-file" and i + 1 < len(words):
            path = words[i + 1]
        elif w.startswith("--data-file="):
            path = w.split("=", 1)[1]
        if path is None:
            continue
        paths = [path]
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
HEREDOC = re.compile(r"(?<!<)<<-?\s*(['\"]?)(\w+)\1")  # not `<<<`, a here-string
# commands that read, move or list a file without running it
NOT_RUN = {"cat", "chmod", "chown", "cp", "diff", "du", "echo", "file", "git", "grep", "head", "less", "ln", "ls",
           "mv", "printf", "rg", "rm", "sed", "shellcheck", "stat", "tail", "tee", "test", "touch", "wc", "["}


def heredocs(command):
    """The command's lines outside here-document bodies, and each here-document as (the line that starts it, its
    body)."""
    outside, docs, end, opener, body = [], [], None, None, []
    for line in command.split("\n"):
        if end is not None:
            if line.strip() == end:
                docs.append((opener, "\n".join(body)))
                end = None
            else:
                body.append(line)
            continue
        outside.append(line)
        m = HEREDOC.search(line)
        if m:
            end, opener, body = m.group(2), line, []
    if end is not None:
        docs.append((opener, "\n".join(body)))
    return outside, docs


def simple_commands(text):
    """Each simple command in shell text, as its words; a rough split at `;`, `&&`, `||`, `|`, `(`, `)` and line ends."""
    for part in re.split(r"&&|\|\||[;|()\n]|\$\(", text):
        try:
            words = shlex.split(part, comments=False)
        except ValueError:
            words = part.split()
        while words and re.match(r"^\w+=", words[0]):  # `VAR=x cmd`
            words = words[1:]
        if words:
            yield words


def written_to(opener):
    """The files a here-document is written to, when the command that starts it only writes it (`cat > f <<'EOF'`,
    `tee f <<EOF`); None when its body goes to a command, which may run it (`bash <<EOF`, `cat <<EOF | sh`)."""
    m = HEREDOC.search(opener)
    line = opener[:m.start()] + "\0" + opener[m.end():]
    pipeline = next(p for p in re.split(r"&&|\|\||;", line) if "\0" in p).replace("\0", " ")
    targets = []
    for stage in pipeline.split("|"):
        words = re.sub(r"\d*>+&?", " > ", stage).split()
        while words and re.match(r"^\w+=", words[0]):
            words = words[1:]
        if not words or words[0] not in ("cat", "tee"):
            return None
        for i, w in enumerate(words[1:], 1):
            if words[i - 1] == ">" or (words[0] == "tee" and w != ">" and not w.startswith("-")):
                targets.append(w.strip("'\""))
    targets = [t for t in targets if t not in ("/dev/null", "/dev/stdout", "/dev/stderr") and not t.isdigit()]
    return targets or None


def would_record(command):
    """Whether the command would run a recording: `event review.run` outside a here-document's body, or inside one
    that a command reads (`bash <<EOF`) or that is written to a file the command then runs. A here-document written to
    a file nothing runs (a script being written, a test's text) records nothing."""
    if not RECORDING.search(command):
        return False
    outside, docs = heredocs(command)
    rest = "\n".join(outside)
    if RECORDING.search(rest):
        return True
    for opener, body in docs:
        if not RECORDING.search(body):
            continue
        targets = written_to(opener)
        if targets is None:
            return True
        names = {os.path.basename(t) for t in targets}
        for words in simple_commands(rest):
            if words[0] not in NOT_RUN and any(os.path.basename(w) in names for w in words):
                return True  # run as a command, or handed to one (`sh f`, `rig.sh run … -- sh f`)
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
    try:
        words = shlex.split(command, comments=False)
    except ValueError:
        return None
    for i, w in enumerate(words):
        value = words[i + 1] if w == "--data" and i + 1 < len(words) else w[7:] if w.startswith("--data=") else None
        if value and '"findings"' in value:
            try:
                return json.loads(value)
            except ValueError:
                pass
    return None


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


def pending_path(session, ids):
    """The saved file for this review: the one already saved, or a new name that sorts by when it was saved, so
    two reviews held in one turn are recorded in their order (a name of the ids' hash alone recorded review 2 first
    in a fresh cloud session on 17 December)."""
    key = hashlib.sha1(" ".join(ids).encode()).hexdigest()[:12]
    found = sorted(glob.glob(os.path.join(pending_dir(session), "review-*" + key + ".json")))
    return found[0] if found else os.path.join(pending_dir(session), f"review-{time.time_ns():020d}-{key}.json")


def save_pending(session, ids, record):
    os.makedirs(pending_dir(session), exist_ok=True)
    with open(pending_path(session, ids), "w") as f:
        json.dump(record, f)


def clear_pending(session, ids):
    try:
        os.remove(pending_path(session, ids))
    except OSError:
        pass


def agentops_script():
    """agentops.py, from the newest agentops plugin installed; None when there is none."""
    if os.environ.get("ARCHITECT_AGENTOPS"):
        return os.environ["ARCHITECT_AGENTOPS"]
    root = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    found = glob.glob(os.path.join(root, "plugins", "cache", "*", "agentops", "*", "skills", "ops", "scripts",
                                   "agentops.py"))

    def version(path):
        v = path.split(os.sep)[-5]
        return [int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", v)]
    return max(found, key=version) if found else None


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


def unanswered(ids, transcript, last=""):
    """The ids the session hasn't named in its own words since the review's report arrived, `last` (the turn's
    closing message) included; None if it can't tell."""
    entries = []
    for line in open(transcript, encoding="utf-8", errors="replace"):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and not e.get("isSidechain") and not e.get("isCompactSummary"):
            entries.append(e)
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
        texts = [s for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"
                 and b.get("tool_use_id") in agent_calls for s in strings(b.get("content"))]
        texts += [s for s in delivered(e) if REPORT.search(s)]
        if any(named(fid, s) for s in texts for fid in ids):
            start = i  # the first place this review's ids show up: its report
            break
    if start is None:
        return None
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
        missing = [fid for ids, _ in records for fid in (unanswered(ids, transcript) or [])]
        if not missing:
            if session:  # it is recorded now: a copy saved when it was held earlier must not be recorded again
                for ids, _ in records:
                    clear_pending(session, ids)
            return None
        if attempt + 1 < tries:
            time.sleep(pause)
    missing = list(dict.fromkeys(missing))
    saved = bool(session) and all(record is not None for _, record in records)
    if saved:
        try:
            for ids, record in records:
                save_pending(session, ids, record)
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
    for path in files:
        try:
            with open(path) as f:
                record = json.load(f)
            ids = list(dict.fromkeys(ids_of(record)))
        except (OSError, ValueError):
            continue
        left = None
        for attempt in range(tries):  # the closing message can reach the transcript a moment late
            left = unanswered(ids, transcript, last) if transcript and os.path.exists(transcript) else None
            if not left or attempt + 1 == tries:
                break
            time.sleep(pause)
        if left:
            missing += left
            continue
        script = agentops_script()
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
        else:
            refused.append((path, script, " ".join(said_back.splitlines()[-3:])[:400]))
    note = ("architect: recorded " + ", ".join("review " + r for r in recorded) + " at the end of this turn."
            if recorded else "")
    if recorded:
        # agentops' own Stop hook runs beside this one and may have pushed the registry already: on 17 December it
        # pushed in the same second, without the records, and they reached the registry only a turn later. Commit
        # them now; in a cloud session, whose container can go at any time, push too, as agentops does each turn
        cmd = [sys.executable, agentops_script(), "sync", "-m", f"architect: reviews recorded at turn end {session}"]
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
