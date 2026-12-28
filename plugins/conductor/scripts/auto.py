#!/usr/bin/env python3
"""The conductor's Stop hook: keeps the ledger current without anybody asking.

At a turn's end it starts `ledger.py auto` in the background, at most every half hour on this computer, however many
sessions are open, and returns at once: the session never waits for a drive or for GitHub. That update notes how each copy
went (state.json, written by copies.note). When one has been behind for three days, the next turn's end says so in a line
the user sees, and again each week while it lasts: a backup that stopped without a word is no backup.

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
PATIENCE = 3 * 86400  # how long a copy may be behind before the user is told
AGAIN = 7 * 86400     # and told again, while it lasts
ELSEWHERE = ("AGENTOPS_HOME", "AGENTOPS_REGISTRY", "PR_STANDARDS_HOME")


def home():
    return os.environ.get("CONDUCTOR_HOME") or os.path.join(os.path.expanduser("~"), ".conductor")


def wanted(event):
    """Whether this session's turns are ones to keep the ledger current for."""
    if not isinstance(event, dict) or not event.get("session_id") or os.environ.get("CLAUDE_CODE_REMOTE"):
        return False
    return bool(os.environ.get("CONDUCTOR_HOME")) or not any(os.environ.get(k) for k in ELSEWHERE)


def claim(now):
    """Whether an update is due; then it counts as started from now on, for every session here."""
    path = os.path.join(home(), "auto")
    try:
        if 0 <= now - os.path.getmtime(path) < EVERY:  # one from the future is a clock that was put right: due
            return False
    except FileNotFoundError:
        pass
    import copies  # only now: most turns end before the next one is due
    if copies.in_git(home()):  # the ledger refuses to be there, and nothing of it may be written
        return False
    os.makedirs(home(), mode=0o700, exist_ok=True)
    with open(path, "w", encoding="utf-8"):
        pass
    os.utime(path, (now, now))
    return True


def start():
    """Starts the update on its own, so that it outlives the hook and the session."""
    apart = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
             else {"start_new_session": True})
    ledger = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ledger.py")
    # -E -s: not with a project's own PYTHONPATH; in the ledger's folder, so that it holds no worktree
    subprocess.Popen([sys.executable, "-E", "-s", "-X", "utf8", ledger, "auto"], cwd=home(), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **apart)


def read_json(name):
    try:
        with open(os.path.join(home(), name), encoding="utf-8") as f:
            value = json.load(f)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def overdue(now):
    """A line for the user on what has been wrong for long enough and wasn't said lately, or None."""
    parts = read_json("state.json").get("parts")
    told, lines = read_json("told.json"), []
    for name, part in (parts if isinstance(parts, dict) else {}).items():
        since = part.get("since") if isinstance(part, dict) else None
        if not isinstance(since, (int, float)) or now - since < PATIENCE:
            continue
        last = told.get(name)
        if isinstance(last, (int, float)) and since <= last and 0 <= now - last < AGAIN:
            continue
        told[name] = now
        t = time.localtime(since)
        what = {"(import)": "the import", "(update)": "the automatic update"}.get(name, f'the copy "{name}"')
        lines.append(f"{what} has had trouble since {t.tm_mday} {time.strftime('%B', t)} ({str(part.get('why'))[:200]})")
    if not lines:
        return None
    tmp = os.path.join(home(), "told.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(told, f)
    os.replace(tmp, os.path.join(home(), "told.json"))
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
