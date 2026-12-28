#!/usr/bin/env python3
"""The agents' side of dev/trial.py: each test an agent starts takes the machine's test lock (`rig.sh run`) by itself.

dev/trial.py copies this file into the series' mailbox, a folder outside the agents' own, and starts it from there:

    trial_rig.py hook FOLDER         PreToolUse on Bash. Is the command a test, a build or a run like CI's? Then the hook
                                     asks for the lock, and answers when it has it: the command starts only then, in the
                                     agent's own shell, with a line before it and one after it. Any other command goes on
                                     at once, as it is.
    trial_rig.py hold JOB SECONDS    What `rig.sh run` runs, started by dev/trial.py: says that the lock is there, and keeps
                                     it until the command has ended, or its shell is gone.

The agent doesn't notice the wait: the command's own time limit, and what Claude Code does when it runs over it (it goes
on in the background), start with the command. Claude Code runs the Bash calls of one message one after another, each
after its own hook, so one that waits never keeps the lock from the one before it (2.1.357, 28 December 2026).

An agent in Claude Code's sandbox can't take the lock itself: rig.py writes beside itself and starts `ps`, and the
sandbox allows neither. Hooks run outside it. JOB is a path in the mailbox, with files beside it:
    JOB.json   the command, from the hook                            JOB.asked  the hook waits for the lock
    JOB.go     hold: the lock is there, since when, for which job    JOB.no     dev/trial.py: it won't come, and why
    JOB.pid    the command's shell                                   JOB.done   the command has ended

What counts as a test is the owner's rule, so the judge is the owner's own hook (~/.claude/hooks/rig-lock-check.py),
asked about each command with any `# rig: skip` taken out. MORE names what it can't see: scripts that put the command
they test with together as they run. On a machine without that hook, TESTS decides.

The command carries the lock's RIG_JOB, so rig.py counts it as the job's, and a `rig.sh run` inside it runs at once."""
import json
import os
import re
import subprocess
import sys
import time

JUDGE = os.environ.get("TRIAL_JUDGE") or os.path.expanduser("~/.claude/hooks/rig-lock-check.py")
MARKER = re.compile(r"#\s*rig:\s*(?:skip|ask-owner)\b", re.I)
# where a command starts, with what may come before its program: variables, and programs that start another one
START = (r"(?:^|[;&|(\n]|\bthen\b|\bdo\b)\s*(?:\w+=\S*\s+)*(?:[\"']?(?:env|bash|sh|zsh|time|nice|caffeinate|uv\s+run|timeout\s+\S+|"
         r"[^\s\"';&|]*python[\d.]*)[\"']?\s+(?:-\S+\s+)*)*[\"']?")
MORE = re.compile(START + r"(?:[^\s\"';&|]*/)?(?:(?:ci-local|trial-merge)\.sh\b|mutate\.py[\"']?\s+(?:baseline|run)\b|"
                  r"fuzz\.py[\"']?\s+(?:explore|check)\b|rig\.(?:sh|py)[\"']?\s+run\b)", re.M)
TESTS = re.compile(START + r"(?:-m\s+)?(?:[^\s\"';&|]*/)?(?:pytest|py\.test|unittest|make|cargo|(?:npm|yarn|pnpm)\s+(?:run\s+)?test|"
                   r"(?:node\s+(?:--\S+\s+)*(?:\S*/)?)?test[-_][\w.-]+\.(?:py|mjs|js|sh))\b", re.M)
START_S = 60  # how long the lock waits for a command that has it to start (the agent's permissions may refuse it)
POLL = 0.1


def spelled_out(command):
    """The command with the variables it sets itself filled in: `M=/p/mutate.py; python3 $M run`."""
    values = {n: v.strip("\"'") for n, v in re.findall(r"(?:^|[\s;&(])(\w+)=(\"[^\"]*\"|'[^']*'|[^\s;&|]+)", command)}
    return re.sub(r"\$(?:\{(\w+)\}|(\w+))", lambda m: values.get(m.group(1) or m.group(2), m.group(0)), command)


def judge(call):
    """(what to do with a Bash call: "lock", "deny" or None; the text for a deny)."""
    given = call.get("tool_input") or {}
    command = str(given.get("command") or "")
    if MORE.search(command) or MORE.search(spelled_out(command)):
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


def wrapped(command, path, job):
    """The command, saying that it has started and ended. It runs in the agent's own shell, so a `cd` in it lasts. Should
    the lock have been given back before it starts, it doesn't run."""
    mark = quoted(path)
    return (f"if [ -e {mark}.done ]; then echo 'not run: the test lock was given back before it started' >&2; exit 75; fi; "
            f"echo $$ > {mark}.pid; export RIG_JOB={quoted(job)}\n{command}\n"
            f"trial_code=$?; : > {mark}.done; (exit $trial_code)")


def hook(folder, call=None, sleep=time.sleep):
    """The hook's answer, or None when the command may go on as it is. FOLDER/../runner has dev/trial.py's process id: when
    that is gone, nobody gets in line for this any more."""
    call = json.load(sys.stdin) if call is None else call
    given = call.get("tool_input") or {}
    what, why = judge(call)
    answer = {"hookEventName": "PreToolUse"}
    if what is None:
        return None
    if what == "lock":
        path = new_job(folder, {"command": given["command"]})
        put(path + ".asked", "")
        with open(os.path.join(os.path.dirname(folder), "runner"), encoding="utf-8") as f:
            runner = int(f.read())
        while not os.path.exists(path + ".go") and not os.path.exists(path + ".no"):
            if not alive(runner):
                put(path + ".no", "the series has ended")
            sleep(POLL)
        if os.path.exists(path + ".go"):
            with open(path + ".go", encoding="utf-8") as f:
                answer["updatedInput"] = dict(given, command=wrapped(given["command"], path, json.load(f)["job"]))
            return {"hookSpecificOutput": answer}
        with open(path + ".no", encoding="utf-8") as f:
            why = "This command didn't run: " + f.read()
    answer.update(permissionDecision="deny", permissionDecisionReason=why)
    return {"hookSpecificOutput": answer}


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


def group_alive(leader):
    """Whether anything is left of the process group a command's shell led. Its own id names it after it has ended."""
    try:
        os.killpg(leader, 0)
    except (ProcessLookupError, PermissionError):  # on macOS a group with only a zombie left refuses the signal
        return False
    return True


def shell_of(path):
    """The process id of a job's shell, or None while there is none."""
    try:
        with open(path + ".pid", encoding="utf-8") as f:
            return int(f.read())
    except (FileNotFoundError, ValueError):  # not there yet, or not written yet
        return None


def hold(path, seconds, clock=time):
    """Keep the lock while the job's command runs, and while what it left in the background does (`pytest &`), though
    that not for longer than `seconds`: it may be a server that never ends."""
    try:
        with open(os.path.join(os.path.expanduser(os.environ.get("RIG_ROOT") or "~/sleap-bench"), "RIG_BUSY"),
                  encoding="utf-8") as f:
            busy = f.read()
    except OSError:
        busy = ""
    now, job = time.time(), os.environ.get("RIG_JOB", "")
    since = held_since(busy) if f"job={job} " in busy else None
    put(path + ".go", json.dumps({"job": job, "since": min(since or now, now)}))
    began = clock.monotonic()
    while not os.path.exists(path + ".done"):
        pid = shell_of(path)
        if not alive(pid) if pid else clock.monotonic() - began > START_S:
            break
        clock.sleep(POLL)
    until, pid = clock.monotonic() + seconds, shell_of(path)
    while pid and group_alive(pid) and clock.monotonic() < until:
        clock.sleep(POLL)
    put(path + ".done", "")


def main(args):
    if len(args) == 2 and args[0] == "hook":
        try:
            answer = hook(args[1])
        except Exception as e:  # exit 2 keeps the command from running; any other error would let it run without the lock
            print(f"trial_rig.py: {type(e).__name__}: {e}", file=sys.stderr)
            return 2
        if answer:
            print(json.dumps(answer))
        return 0
    if len(args) == 3 and args[0] == "hold":
        hold(args[1], float(args[2]))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
