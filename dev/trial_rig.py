#!/usr/bin/env python3
"""The agents' side of dev/trial.py: each test an agent starts takes the machine's test lock (`rig.sh run`) by itself.

dev/trial.py copies this file into the series' mailbox, a folder outside the agents' own, and starts it from there:

    trial_rig.py hook FOLDER   PreToolUse on Bash. Is the command a test, a build or a run like CI's? Then the agent's
                               shell runs `take` in its place; any other command stays as it is.
    trial_rig.py take JOB      In the agent's sandbox: asks for the lock, waits, runs the command, says when it ended.
    trial_rig.py hold JOB      What `rig.sh run` runs, started by dev/trial.py outside the sandbox: says that the lock is
                               there, and keeps it until the command has ended or its `take` is gone.

An agent in Claude Code's sandbox can't take the lock itself: rig.py writes beside itself and starts `ps`, and the
sandbox allows neither. So `take` and `hold` meet in the mailbox. JOB is a path in it, with files beside it:
    JOB.json   the command and its time limit, from the hook         JOB.asked  take's process id
    JOB.go     hold: the lock is there, since when, for which job    JOB.no     dev/trial.py: it won't come, and why
    JOB.done   take: the command has ended                           JOB.cwd    the folder its shell ended in

What counts as a test is the owner's rule, so the judge is the owner's own hook (~/.claude/hooks/rig-lock-check.py),
asked about each command with any `# rig: skip` taken out. MORE names what it can't see: scripts that put the command
they test with together as they run. On a machine without that hook, TESTS decides.

The command's time limit starts when it has the lock. It runs in the shell the agent has, and the agent's shell then
goes to the folder it ended in, as after any command. The command carries the lock's RIG_JOB, so rig.py counts it as the
job's, and a `rig.sh run` inside it runs at once."""
import json
import os
import re
import signal
import subprocess
import sys
import time

JUDGE = os.environ.get("TRIAL_JUDGE") or os.path.expanduser("~/.claude/hooks/rig-lock-check.py")
MARKER = re.compile(r"#\s*rig:\s*(?:skip|ask-owner)\b", re.I)
START = r"(?:^|[;&|(\n]|\bthen\b|\bdo\b)\s*(?:\w+=\S*\s+)*(?:(?:env|bash|sh|zsh|time|nice|caffeinate|\S*python[\d.]*)\s+(?:-\S+\s+)*)*[\"']?"
MORE = re.compile(START + r"(?:[^\s\"';&|]*/)?(?:(?:ci-local|trial-merge)\.sh\b|mutate\.py[\"']?\s+(?:baseline|run)\b|"
                  r"fuzz\.py[\"']?\s+(?:explore|check)\b|rig\.(?:sh|py)[\"']?\s+run\b)", re.M)
TESTS = re.compile(START + r"(?:-m\s+)?(?:[^\s\"';&|]*/)?(?:pytest|py\.test|unittest|make|cargo|(?:npm|yarn|pnpm)\s+(?:run\s+)?test|"
                   r"(?:node\s+(?:--\S+\s+)*(?:\S*/)?)?test[-_][\w.-]+\.(?:py|mjs|js|sh))\b", re.M)
BACKGROUND_MS = 600_000  # Claude Code 2.1.357's own limit for a command in the background, when the agent gives none
GRACE = 5  # seconds between asking a command to end and killing it
POLL = 0.1


def judge(call):
    """(what to do with a Bash call: "lock", "deny" or None; the text for a deny)."""
    given = call.get("tool_input") or {}
    command = str(given.get("command") or "")
    if MORE.search(command):
        return "lock", ""
    if sys.platform == "darwin" and os.path.isfile(JUDGE):
        asked = dict(call, tool_input=dict(given, command=MARKER.sub("#", command)))
        try:
            r = subprocess.run([sys.executable, "-I", JUDGE], input=json.dumps(asked), capture_output=True, text=True,
                               timeout=30)
            said = json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else {}
            if r.returncode == 0:
                why = str(said.get("permissionDecisionReason") or "")
                if said.get("permissionDecision") not in ("deny", "ask"):
                    return None, ""
                # another machine's lock isn't this one's to take: the agent hears what any session would
                return ("deny", why) if why.startswith("The rig lock on") else ("lock", "")
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            pass
    return ("lock" if TESTS.search(command) else None), ""


def put(path, text):
    """Write a file so that whoever waits for it never sees half of it."""
    with open(path + ".part", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(path + ".part", path)


def new_job(folder, job):
    """The path of a new job in an agent's part of the mailbox. Two calls at once get two."""
    n = 1
    while True:
        path = os.path.join(folder, f"{n:03d}")
        try:
            os.close(os.open(path + ".taken", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            n += 1
            continue
        put(path + ".json", json.dumps(job))
        return path


def quoted(text):
    return "'" + text.replace("'", "'\\''") + "'"


def hook(folder, call=None):
    """The hook's answer, or None when the command may stay as it is."""
    call = json.load(sys.stdin) if call is None else call
    given = call.get("tool_input") or {}
    # dev/trial.py raises the tool's longest time limit, so that a command can wait in line; these are the real ones
    usual, longest = int(os.environ["TRIAL_DEFAULT_MS"]), int(os.environ["TRIAL_MAX_MS"])
    asked = given.get("timeout")
    own = min(asked or (max(usual, BACKGROUND_MS) if given.get("run_in_background") else usual), longest)
    what, why = judge(call)
    answer = {"hookEventName": "PreToolUse"}
    if what == "deny":
        answer.update(permissionDecision="deny", permissionDecisionReason=why)
    elif what == "lock":
        path = new_job(folder, {"command": given["command"], "seconds": own / 1000,
                                "background": bool(given.get("run_in_background"))})
        take_it = " ".join(quoted(x) for x in (sys.executable, os.path.abspath(__file__), "take", path))
        cwd = quoted(path + ".cwd")
        answer["updatedInput"] = dict(given, timeout=int(os.environ["BASH_MAX_TIMEOUT_MS"]), command=(
            f'{take_it}; trial_code=$?; [ -s {cwd} ] && cd "$(cat {cwd})"; (exit $trial_code)'))
    elif asked and asked > longest:
        answer["updatedInput"] = dict(given, timeout=longest)
    else:
        return None
    return {"hookSpecificOutput": answer}


def end(process):
    """End a command and everything it started, as Claude Code's own time limit does."""
    for sig, wait in ((signal.SIGTERM, GRACE), (signal.SIGKILL, None)):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):  # macOS refuses a signal to a group with only a zombie left
            pass
        try:
            process.wait(wait)
        except subprocess.TimeoutExpired:
            continue


def shell():
    """The shell Claude Code runs an agent's commands in: the user's own, when it is bash or zsh."""
    own = os.environ.get("CLAUDE_CODE_SHELL") or os.environ.get("SHELL") or ""
    return own if os.path.basename(own) in ("bash", "zsh") and os.access(own, os.X_OK) else "/bin/bash"


def left_running(group, path, until):
    """The command put something in the background (`pytest &`) and ended: keep the lock while that runs, though not
    past the command's time limit. In a process of its own, since the agent's shell call is over."""
    try:
        os.killpg(group, 0)
    except (ProcessLookupError, PermissionError):  # nothing is left, or on macOS only a zombie
        return False
    if os.fork():
        time.sleep(3 * POLL)  # until the new process has given `hold` its id
        return True
    os.setsid()
    put(path + ".asked", str(os.getpid()))
    quiet = os.open(os.devnull, os.O_RDWR)
    for stream in (0, 1, 2):  # the agent's shell call ends when nobody has its output open
        os.dup2(quiet, stream)
    try:
        while time.monotonic() < until:
            os.killpg(group, 0)
            time.sleep(POLL)
    except (ProcessLookupError, PermissionError):
        pass
    except SystemExit:  # the agent has ended, or was stopped
        os.killpg(group, signal.SIGTERM)
    finally:
        put(path + ".done", "")
        os._exit(0)


def take(path):
    """Wait for the lock, then run the job's command: its exit code."""
    with open(path + ".json", encoding="utf-8") as f:
        job = json.load(f)

    def stop(number, _frame):  # the agent's shell call was stopped: end the command, and give the lock back
        raise SystemExit(128 + number)
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, stop)
    process, over = None, False
    try:
        put(path + ".asked", str(os.getpid()))
        if job["background"]:  # its output is read while it runs: silence would look like a hang
            print("(waiting for this computer's test lock; the command's own time limit starts after that)",
                  file=sys.stderr, flush=True)
        while not os.path.exists(path + ".go"):
            if os.path.exists(path + ".no"):
                with open(path + ".no", encoding="utf-8") as f:
                    print("not run: " + f.read(), file=sys.stderr)
                return 75
            time.sleep(POLL)
        with open(path + ".go", encoding="utf-8") as f:
            env = dict(os.environ, RIG_JOB=json.load(f)["job"])
        text = job["command"] + "\ntrial_code=$?\npwd -P > " + quoted(path + ".cwd") + "\nexit $trial_code\n"
        until = time.monotonic() + job["seconds"]
        process = subprocess.Popen([shell(), "-c", text], env=env, start_new_session=True)
        try:
            status = process.wait(job["seconds"])
            over = True
            return status if status >= 0 else 128 - status
        except subprocess.TimeoutExpired:
            print(f"Command timed out after {job['seconds']:g} s", file=sys.stderr)
            return 143
    finally:
        if process and not over:
            end(process)
        if not (over and left_running(process.pid, path, until)):
            put(path + ".done", "")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def held_since(busy):
    """When the lock was taken, in seconds since 1970, from RIG_BUSY's line: `<owner> <tag> since 2026-12-28 13:40:31
    rigpid=...`. rig.py has it a little before the job starts, while it waits for the machine to be quiet."""
    m = re.search(r" since (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) rigpid=\d+", busy)
    return time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) if m else None


def hold(path, sleep=time.sleep):
    """Keep the lock while the job's command runs."""
    def there():
        with open(path + ".asked", encoding="utf-8") as f:
            return alive(int(f.read()))
    try:
        with open(os.path.join(os.path.expanduser(os.environ.get("RIG_ROOT") or "~/sleap-bench"), "RIG_BUSY"),
                  encoding="utf-8") as f:
            busy = f.read()
    except OSError:
        busy = ""
    now = time.time()
    since = held_since(busy) if f"job={os.environ.get('RIG_JOB')} " in busy else None
    put(path + ".go", json.dumps({"job": os.environ.get("RIG_JOB", ""), "since": min(since or now, now)}))
    while not os.path.exists(path + ".done") and there():
        sleep(POLL)


def main(args):
    if len(args) != 2 or args[0] not in ("hook", "take", "hold"):
        print(__doc__, file=sys.stderr)
        return 2
    if args[0] == "hook":
        answer = hook(args[1])
        if answer:
            print(json.dumps(answer))
        return 0
    return {"take": take, "hold": hold}[args[0]](args[1]) or 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
