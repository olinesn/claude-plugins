#!/usr/bin/env python3
"""Hold the recording of an architect review until the session has answered each finding by id.

Step 5 of /architect:review asks for an Executor response, one line per finding by its id, before step 7 records the
review. A session can skip it and record straight after the report arrives (a fresh-session check caught one doing so),
and the record's verdicts are then the session's private notes, not answers the user saw.

As a PreToolUse hook on Bash, this looks at a command that records a `review.run` event, reads the finding ids from
the record (the command's own text when it holds the record, else its --data-file), finds in the transcript where the
review's report arrived, and denies the command, every time, while any id is missing from the session's own text
written since then. Text only: ids in a tool call (the record itself, a question card) don't count.

It lets the command through whenever it can't tell: no record it can read, no findings, no transcript, or no report
in it. Run: answer_check.py hook (the event on stdin)."""
import glob, json, os, re, shlex, sys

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


def data_file(command, cwd):
    """The --data-file path the command names, resolved; None when it names none or the hook can't resolve it."""
    try:
        words = shlex.split(command, comments=False, posix=True)
    except ValueError:
        words = command.split()
    for i, w in enumerate(words):
        path = None
        if w == "--data-file" and i + 1 < len(words):
            path = words[i + 1]
        elif w.startswith("--data-file="):
            path = w.split("=", 1)[1]
        if path is None:
            continue
        path = os.path.expanduser(os.path.expandvars(path.replace("$$", "\0")))
        if not os.path.isabs(path):
            path = os.path.join(cwd or os.getcwd(), path)
        if "\0" in path:  # the shell's process id, which the hook can't know: take the newest file that fits
            hits = glob.glob(glob.escape(path).replace("\0", "*"))
            return max(hits, key=os.path.getmtime) if hits else None
        return None if "$" in path else path
    return None


def finding_ids(command, cwd):
    if '"findings' in command or '\\"findings' in command:  # the record is in the command (--data, a heredoc)
        return ids_in(command.split("findings", 1)[1])
    path = data_file(command, cwd)
    if not path:
        return []
    try:
        with open(path) as f:
            record = json.load(f)
        return [f["id"] for f in record.get("findings") or [] if isinstance(f, dict) and isinstance(f.get("id"), str)]
    except Exception:
        return []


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


def check(event):
    command = (event.get("tool_input") or {}).get("command") or ""
    if not re.search(r"\bevent\s+review\.run\b", command):
        return None
    ids = list(dict.fromkeys(finding_ids(command, event.get("cwd"))))
    transcript = event.get("transcript_path")
    if not ids or not transcript or not os.path.exists(transcript):
        return None
    missing = unanswered(ids, transcript)
    if not missing:
        return None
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
        out = check(json.loads(raw or "{}"))
    except Exception:
        out = None  # never block a command because this check broke
    if out:
        print(json.dumps(out))


if __name__ == "__main__":
    main()
