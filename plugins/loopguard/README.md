# loopguard

Notices when a session goes around in circles, the way an agent gets something wrong several times before it gets it right, and says so before more time goes into the same attempt. It never blocks or denies anything.

## Install

```
/plugin install loopguard@olinesn-tools
```

Nothing else to set up. Loops are recorded in the agent registry when the agentops plugin has one; without it, the session still gets its notes.

## What counts as a loop

After each command, edit, web fetch or MCP call, a hook adds one line to the session's own record (`~/.loopguard/sessions/<session>.jsonl`) and checks for:

| Loop | What it sees | Ends when |
|---|---|---|
| **The same check keeps failing** | The same command fails again and again since it last passed. Set-up (`cd`, variables), output trimming (`\| tail`, `\| grep`), redirections and flags (`-x`, `-q`) don't make another command. | That command passes. |
| **The same error keeps coming back** | The same error line ends several failures, even from different commands. pytest's `FAILED` lines, the last exception, or the last `error:` line, with numbers and temporary paths masked. | A command that gave the error passes. |
| **Undo, then redo** | An edit that was undone is made again (A → B, back to A, then B again). | Never: the notes say it once per level. |
| **A tool keeps failing** | An edit, fetch or MCP call fails again and again on the same file or target. | The same call works. |

What it leaves alone:
- **Red then green:** a test that fails once or twice and then passes. A pass starts the count again.
- **A flaky test** that passes on the next run.
- **Exits that are answers:** `test -f`, `diff`, `git diff --exit-code`, `ls` of a missing folder, `kill` of an ended process, `gh pr checks` while checks are still running (exit 8). A `grep` that finds nothing already reaches hooks as a success.
- **Reading a log:** `cat test.log | tail` is not judged by the failures it shows.
- **Interrupted commands**, and calls a hook or the user refused.

A failing test piped into a trimmer (`pytest | tail -20`) reaches hooks as a success: the Bash tool reports the last command's exit code. So for a piped command, or one ending `|| true` or `; echo $?`, the output decides: a test runner's failure summary (pytest, unittest, jest, vitest, go, cargo, mocha), a Python traceback, or an `error:` line is a failure; a pass summary is a pass; anything else counts as neither.

A retry that changes the command a little (another `-k` filter, another test) is another command. The same-error rule is what catches that loop.

## What it does

| When | The session is told | The user |
|---|---|---|
| **3rd time** | It looks like a loop: what failed, how often, the last error, and what was edited since. Change the approach, not the details: re-read the error and question the assumption; step up the model or effort (Fable 5.2 at High, or Opus 5.5 at Max, per the architect's model guide); offer `/architect:review deep`; or stop and ask. Carry on if the repeats are expected. | Nothing yet. |
| **5th time**, or the same loop in **another session of the same repo** in the last 14 days | Stop retrying. Tell the user what is being retried, how many times, what was tried, and what is needed; send an app notification if the session has the PushNotification tool; tell the session that started it, if one is waiting. | A line in the app saying the session is going in circles and has been told to stop and ask. |

Each level is said once per loop. A loop that ends and starts again gets its notes again.

For an undone edit made again, the note comes the first time it is made again, and the stop the second time.

## Records

With the agentops plugin and a registry, each loop is recorded with `agentops event`:

| Event | Data |
|---|---|
| `loop.detected` | `kind` (command, error, edit, tool), `level` 1, `count`, `sig`, `label`, `repo` |
| `loop.escalated` | the same, `level` 2, and `also` (the other session's event) when another session's loop raised it |
| `loop.cleared` | `kind`, `sig`, `label`, `repo`, `attempts`: a loop that had a note, then passed |

- `sig` is a hash of the loop's kind and its normalized command or error. It is the same on every machine, which is how another session's loop is found.
- `label` is short and masked: the program and the files or tests it ran (`pytest tests/test_calc.py`), the exception's name, or the file's name. Never the whole command or error, which can hold tokens or private paths.

To find another session's loop, the hook reads the registry clone's own events and fetches the registry's newest ones into a ref of its own (`refs/loopguard/latest`), since agentops pulls only at session start. That happens only when a loop first gets a note. The fetch writes no `FETCH_HEAD` and leaves the clone's files and branch as they were.

## Thresholds

The defaults are 3 and 5. To change them, set these under `"env"` in `~/.claude/settings.json`:

| Setting | Default | |
|---|---|---|
| `LOOPGUARD_WARN` | 3 | failures before the first note (at least 2) |
| `LOOPGUARD_ESCALATE` | 5 | failures before the stop (above `LOOPGUARD_WARN`) |
| `LOOPGUARD_OFF` | | `1` turns loopguard off |

To choose them from your own sessions, replay your past transcripts. It reads them on your machine only and prints counts:

```bash
python3 plugins/loopguard/scripts/loopguard.py replay            # every transcript under ~/.claude/projects
python3 plugins/loopguard/scripts/loopguard.py replay --list      # also each note, with masked labels
```

For warn thresholds 2 to 6 it prints how many notes and stops each would have given, by kind. It also says how each loop behind a first note ended: passed on the next try (that note likely wasn't needed), passed later, or never passed in that session.

## Contents

| Path | What it is |
|---|---|
| `hooks/hooks.json` | PostToolUse and PostToolUseFailure on Bash, the edit tools, WebFetch and MCP calls: run the detector, add a note when a loop is found |
| `hooks/python.sh` | The launcher every plugin's Python hooks share: picks a Python that runs, on Windows too |
| `scripts/loopguard.py` | The detector, the hook (`hook`) and the replay (`replay`). Standard library only, Python 3.9 or later |
| `scripts/test_loopguard.py` | Its tests (`python3 test_loopguard.py`) |
| `scripts/testdata/` | Session transcripts in Claude Code's own format, written by `make_transcripts.py`: a real loop, red-then-green TDD, a flaky test, polling, an undone edit made again, one error from several commands |

Problems go to `~/.loopguard/hook.log`, never to the session. The session files are kept for 7 days.

## License

BSD 3-Clause. See [LICENSE](../../LICENSE) at the repository root.
