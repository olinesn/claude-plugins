#!/usr/bin/env python3
"""The conductor's Stop hook: keeps the ledger current without anybody asking.

At a turn's end it starts `ledger.py auto` in the background, at most every half hour on this computer, however many
sessions are open, and returns at once: the session never waits for a drive or for GitHub. That update notes how each copy
went (state.json, written by copies.note). When updates on three different days couldn't bring one level, or those started
on three different days never came to their end, a turn's end says so in a line the user sees, and again each week while
it lasts: a backup that stopped without a word is no backup.

It stays out of two kinds of session:
  - a cloud session, which has no lasting folder;
  - one whose agentops registry or pr-standards log was pointed elsewhere by the environment. Such a session is a test, its
    events are made up, and the ledger would keep them for good. Setting CONDUCTOR_HOME as well says that it is meant.
It never fails the session, and prints nothing or one JSON object.
"""
import json
import os
import subprocess
import sys
import time

EVERY = 30 * 60       # seconds between two updates
DAYS = 3              # on how many days tries have to fail before the user is told. Days without a try don't count
AGAIN = 7 * 86400     # and told again, while it lasts
ELSEWHERE = ("AGENTOPS_HOME", "AGENTOPS_REGISTRY", "PR_STANDARDS_HOME")


def home():
    return os.environ.get("CONDUCTOR_HOME") or os.path.join(os.path.expanduser("~"), ".conductor")


def wanted(event):
    """Whether this session's turns are ones to keep the ledger current for."""
    if not isinstance(event, dict) or not event.get("session_id") or os.environ.get("CLAUDE_CODE_REMOTE"):
        return False
    return bool(os.environ.get("CONDUCTOR_HOME")) or not any(os.environ.get(k) for k in ELSEWHERE)


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def day_of(t):
    return time.strftime("%Y-%m-%d", time.localtime(t))


def unanswered():
    """What auto.json says of the updates started since one last came to its end: {"first", "last": when, "days": on how
    many days, "day": the last of those}. Without "first" when the last one did; {} when none was ever started. The very
    last start isn't counted yet: it can still be running."""
    started, tried = read_json("auto.json"), read_json("state.json").get("tried")
    if not number(started.get("last")):
        return {}
    if not number(started.get("first")) or number(tried) and tried >= started["first"]:
        return {"last": started["last"]}
    return dict(started, days=started["days"] if number(started.get("days")) else 0)


def claim(now):
    """Whether an update is due; then it counts as started from now on, for every session here."""
    open_since = unanswered()
    if "last" in open_since and 0 <= now - open_since["last"] < EVERY:  # one from the future: a clock put right, so due
        return False
    import copies  # only now: most turns end before the next one is due
    if copies.in_git(home()):  # the ledger refuses to be there, and nothing of it may be written
        return False
    os.makedirs(home(), mode=0o700, exist_ok=True)
    if "first" in open_since and open_since["first"] <= now:  # the one before this never came to its end
        day = day_of(open_since["last"])
        write_json("auto.json", {"first": open_since["first"], "last": now, "day": day,
                                 "days": open_since["days"] + (day != open_since.get("day"))})
    else:
        write_json("auto.json", {"first": now, "last": now, "days": 0})
    return True


def apart(system=os.name):
    """What starts a process on its own, so that it outlives the hook and the session. On Windows with a console of its own
    that isn't shown: with none (DETACHED_PROCESS), each git it runs would open one."""
    if system == "nt":
        return {"creationflags": 0x08000000 | 0x00000200}  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    return {"start_new_session": True}


def start():
    """Starts the update, and waits for nothing."""
    ledger = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ledger.py")
    # -E -s: not with a project's own PYTHONPATH; in the ledger's folder, so that it holds no worktree
    subprocess.Popen([sys.executable, "-E", "-s", "-X", "utf8", ledger, "auto"], cwd=home(), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **apart())


def read_json(name):
    try:
        with open(os.path.join(home(), name), encoding="utf-8") as f:
            value = json.load(f)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_json(name, value):
    tmp = os.path.join(home(), f"{name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f)
    os.replace(tmp, os.path.join(home(), name))


def overdue(now):
    """A line for the user on what has been wrong for long enough and wasn't said lately, or None."""
    state, told, lines = read_json("state.json"), read_json("told.json"), []
    parts, wrong = state.get("parts"), []  # wrong: (what, since when, on how many days, the words for it)
    for name, part in (parts if isinstance(parts, dict) else {}).items():
        if isinstance(part, dict) and number(part.get("since")) and number(part.get("days")):
            what = {"(import)": "the import", "(update)": "the automatic update"}.get(name, f'the copy "{name}"')
            wrong.append((name, part["since"], part["days"], f"{what} has had trouble since %s ({str(part.get('why'))[:200]})"))
    open_since = unanswered()
    if "first" in open_since:
        wrong.append(("(started)", open_since["first"], open_since["days"], "no automatic update has come to its end since %s, though they were started: "
                                                "running `ledger.py update` by hand shows why"))
    for name, since, days, words in wrong:
        before = told.get(name)
        if days < DAYS or number(before) and since <= before and 0 <= now - before < AGAIN:
            continue
        told[name], t = now, time.localtime(since)
        lines.append(words.replace("%s", f"{t.tm_mday} {time.strftime('%B', t)}", 1))  # not %: `why` can hold one
    if not lines:
        return None
    write_json("told.json", told)
    return "conductor's ledger: " + "; ".join(lines) + ". It catches up by itself once that is put right."


def main():
    try:
        event = json.loads(sys.stdin.read() or "{}")
        if not wanted(event):
            return
        now = time.time()
        said = overdue(now)
        if said:
            print(json.dumps({"systemMessage": said}))
        if claim(now):
            start()
    except Exception as e:  # never the session's trouble
        print(f"conductor: {type(e).__name__}: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
