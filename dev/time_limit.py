#!/usr/bin/env python3
"""Run a command and stop it, with its process group, after a time limit.

    time_limit.py <seconds> <command> [argument ...]

macOS has no `timeout`, and a hung run would hold the rig lock without end. The command runs in a process group of its
own: at the limit, or when this is itself interrupted or terminated, the whole group is asked to end, then killed 10
seconds later. A process that started a session of its own (Claude Code's shell commands do) isn't in the group: it
ends only if the command ends it when asked. Exits with the command's own status (128 + the signal's number when a signal ended it), or 124 at the
limit, as GNU timeout does.
"""
import os
import signal
import subprocess
import sys

GRACE = 10  # seconds between asking the group to end and killing it


def end(process):
    for sig, wait in ((signal.SIGTERM, GRACE), (signal.SIGKILL, None)):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):  # macOS refuses a signal to a group that has only a zombie left
            pass
        try:
            process.wait(wait)
        except subprocess.TimeoutExpired:
            continue


def main():
    if len(sys.argv) < 3 or not sys.argv[1].isdigit():
        print(__doc__, file=sys.stderr)
        return 2
    limit = int(sys.argv[1])

    def stop(number, _frame):
        raise SystemExit(128 + number)
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, stop)
    process = subprocess.Popen(sys.argv[2:], start_new_session=True)
    try:
        status = process.wait(limit)
        return status if status >= 0 else 128 - status
    except subprocess.TimeoutExpired:
        print(f"time_limit.py: stopped after {limit} s: {sys.argv[2]}", file=sys.stderr)
        return 124
    finally:
        end(process)


if __name__ == "__main__":
    sys.exit(main())
