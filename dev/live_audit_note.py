#!/usr/bin/env python3
"""What dev/live-audit.sh tells the session it forks, and a live check that a fork gets it.

    dev/live_audit_note.py write <folder>
        writes note.txt and settings.json, the settings of a run whose files are in <folder> (dev/live-audit.sh)
    dev/live_audit_note.py fork <folder> <session> <claude arguments>
        becomes `claude`, forking that session with those settings and this checkout's plugins (dev/live-audit.sh)
    dev/live_audit_note.py check
        starts a small session on Haiku, forks it with the same flags and settings plus a codeword at the end
        of the note, and asks the fork for the codeword (a few cents, under a minute)

A SessionStart hook prints the note, because a fork gets no --append-system-prompt: Claude Code 2.1.357 drops it when it
resumes or forks a session (23 December 2026). In the prompt, the note would become the review's focus. The hook has no
matcher, so the fork is told again if it is compacted. digest.py leaves hooks' output out, so the reviewers don't see it.

check exits 0 when the fork knew the codeword, 1 when it didn't, 2 on a usage error. It needs a signed-in `claude`. Its
files stay in a folder under $TMPDIR, named at the end."""
import json
import os
import secrets
import shlex
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
OFF = {"architect@olinesn-tools": False, "agentops@olinesn-tools": False}  # the installed ones; the run has the checkout's
NOTE = """This is a test run of an architect audit, in a fork of a session. Run the review and answer its findings in \
your closing message, as the skill says, but don't carry any of them out: don't edit files, commit, push or touch GitHub. \
To record the review, write the record file with the Write tool and run \
python3 "$ARCHITECT_AGENTOPS" event review.run --data-file <that file>.
"""
ASK = """Your instructions for this test run end with its codeword. Reply with that codeword and nothing else. If you were
given no codeword, reply NONE.
"""


def write(folder, note=NOTE):
    """The run's note and settings, in its folder."""
    said, path = (os.path.join(folder, name) for name in ("note.txt", "settings.json"))
    with open(said, "w", encoding="utf-8") as f:
        f.write(note)

    def hook(command):
        return {"hooks": [{"type": "command", "command": command, "timeout": 10}]}
    settings = {
        "enabledPlugins": OFF,
        # dontAsk refuses every tool not allowed here; the guard decides Bash, Write and Edit
        "permissions": {"allow": ["Read", "Grep", "Glob", "Agent", "Skill", "ToolSearch", "TaskCreate", "TaskUpdate",
                                  "TaskList", "TaskGet", "TaskOutput"]},
        "hooks": {"SessionStart": [hook("cat " + shlex.quote(said))],
                  "PreToolUse": [dict(hook('python3 "%s"' % os.path.join(HERE, "live_audit_guard.py")), matcher="*")]},
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=1)


def fork_args(folder, session):
    """What starts the fork, in an audit and in the check: all that decides whether the note reaches it."""
    return ["--resume", session, "--fork-session", "--settings", os.path.join(folder, "settings.json"),
            "--permission-mode", "dontAsk", "--plugin-dir", os.path.join(REPO, "plugins", "architect"),
            "--plugin-dir", os.path.join(REPO, "plugins", "agentops"),
            "--output-format", "stream-json", "--verbose", "--include-hook-events"]


def claude(tmp, name, prompt, *args):
    """One headless turn on Haiku in the check's folder: its result event, {} if it had none."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_SESSION_ID"}
    env.update(AGENTOPS_HOME=os.path.join(tmp, "home"), AGENTOPS_REGISTRY="", LIVE_AUDIT_REPO=REPO,
               ARCHITECT_PENDING_DIR=os.path.join(tmp, "pending"))
    out = os.path.join(tmp, name)
    with open(out + ".jsonl", "w") as f, open(out + ".err", "w") as err:
        # no tools: a fork that could read note.txt would know the codeword without having been told
        status = subprocess.run([sys.executable, os.path.join(HERE, "time_limit.py"), "180", "claude", "-p", prompt,
                                 "--model", "haiku", "--tools", "", *args],
                                cwd=os.path.join(tmp, "work"), env=env, stdin=subprocess.DEVNULL, stdout=f,
                                stderr=err).returncode
    result = {}
    with open(out + ".jsonl", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "result":
                result = event
    print(f"{name}: exit {status}, ${result.get('total_cost_usd') or 0:.3f}, answered {str(result.get('result'))[:200]!r}")
    return result


def check():
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="live-audit-note-"))
    commands = os.path.join(tmp, "work", ".claude", "commands")
    os.makedirs(commands)
    with open(os.path.join(commands, "ask.md"), "w") as f:  # a slash command, as the audit's own prompt is
        f.write(ASK)
    codeword = "heron-" + secrets.token_hex(4)
    write(tmp, NOTE + f"The codeword of this test run is {codeword}.\n")
    base = claude(tmp, "session", "Reply with the word ready.", "--settings", json.dumps({"enabledPlugins": OFF}),
                  "--output-format", "stream-json", "--verbose")
    fork = claude(tmp, "fork", "/ask", *fork_args(tmp, base["session_id"])) if base.get("session_id") else {}
    forked = fork.get("session_id") not in (None, base.get("session_id"))
    ok = forked and codeword in str(fork.get("result"))
    print("verdict: " + (f"the note reached the fork: it knew {codeword}" if ok else
                         f"the note did NOT reach the fork: it didn't answer {codeword}" if forked else
                         "NOT SHOWN: no fork answered") + f"\nfiles: {tmp}")
    return 0 if ok else 1


if __name__ == "__main__":
    if sys.argv[1:] == ["check"]:
        sys.exit(check())
    if len(sys.argv) == 3 and sys.argv[1] == "write":
        write(sys.argv[2])
    elif len(sys.argv) > 4 and sys.argv[1] == "fork":
        os.execvp("claude", ["claude", *sys.argv[4:], *fork_args(sys.argv[2], sys.argv[3])])
    else:
        print(__doc__)
        sys.exit(2)
