#!/usr/bin/env python3
"""Hold the recording of an architect review until the session has answered each finding by id.

Step 5 of /architect:review asks for an Executor response, one line per finding by its id, before step 7 records the
review. A session can skip it and record straight after the report arrives (a fresh-session check caught one doing so),
and the record's verdicts are then the session's private notes, not answers the user saw.

As a PreToolUse hook on Bash, this looks at a command that records a `review.run` event, reads the finding ids from
the record (the command's own text when it holds the record, else its --data-file), finds in the transcript where the
review's report arrived, and denies the command, every time, while any id is missing from the session's own text
written since then. Text only: ids in a tool call (the record itself, a question card) don't count.

Before refusing it looks again for a few seconds, since the app can write the transcript a moment after the hook
starts. It lets the command through whenever it can't tell: no record it can read, no findings, no transcript, or no
report in it. Run: answer_check.py hook (the event on stdin)."""
import glob, json, os, re, shlex, sys, time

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


def said(entry):
    """The session's own words in an assistant entry: its text blocks, not its thinking or tool calls."""
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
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


def finding_ids(command, cwd):
    """The finding ids of each record the command holds or names, one list per record."""
    if '"findings' in command or '\\"findings' in command:  # the record is in the command (--data, a heredoc)
        return [ids_in(command.split("findings", 1)[1])]
    out = []
    for path in data_files(command, cwd):
        try:
            with open(path) as f:
                record = json.load(f)
            out.append([f["id"] for f in record.get("findings") or []
                        if isinstance(f, dict) and isinstance(f.get("id"), str)])
        except Exception:
            continue
    return out


def unanswered(ids, transcript):
    """The ids the session hasn't named in its own text since the review's report arrived; None if it can't tell."""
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
        texts += [s for s in strings(e) if REPORT.search(s)]
        if any(named(fid, s) for s in texts for fid in ids):
            start = i  # the first place this review's ids show up: its report
            break
    if start is None:
        return None
    text = "\n".join(said(e) for e in entries[start:] if e.get("type") == "assistant")
    return [fid for fid in ids if not named(fid, text)]


def check(event, tries=4, pause=1.0):
    command = (event.get("tool_input") or {}).get("command") or ""
    if not re.search(r"\bevent\s+review\.run\b", command):
        return None
    records = [list(dict.fromkeys(ids)) for ids in finding_ids(command, event.get("cwd")) if ids]
    transcript = event.get("transcript_path")
    if not records or not transcript or not os.path.exists(transcript):
        return None
    for attempt in range(tries):
        # The app can write the transcript a moment after the hook starts: text the session wrote just before
        # this command, in the same message, may not be there yet. Look again before refusing.
        missing = [fid for ids in records for fid in (unanswered(ids, transcript) or [])]
        if not missing:
            return None
        if attempt + 1 < tries:
            time.sleep(pause)
    missing = list(dict.fromkeys(missing))
    reason = ("Not recorded yet: the review's findings " + ", ".join(missing) + " have no answer in your messages "
              "since its report arrived. Step 5 of /architect:review comes first: an Executor response with one line "
              "per finding, by its id (adopt, decline with the reason, or needs your call), in your message to the "
              "user, not only in the record. Then run this command again.")
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def main():
    if sys.argv[1:] != ["hook"]:
        sys.exit("usage: answer_check.py hook  (a PreToolUse event on stdin)")
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        pause = float(os.environ.get("ARCHITECT_ANSWER_CHECK_PAUSE") or 1.0)  # tests shorten it
        out = check(json.loads(raw or "{}"), pause=pause)
    except Exception:
        out = None  # never block a command because this check broke
    if out:
        print(json.dumps(out))


if __name__ == "__main__":
    main()
