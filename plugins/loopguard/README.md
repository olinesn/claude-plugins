# loopguard

Notices when a session goes around in circles, the way an agent gets something wrong several times before it gets it right, and says so before more time goes into the same attempt. It never blocks or denies anything. Its one note at a turn's end (below) comes only while another Stop hook keeps blocking that turn's end.

## Install

```
/plugin install loopguard@olinesn-tools
```

Nothing else to set up. Loops are recorded in the agent registry when the agentops plugin has one; without it, the session still gets its notes, but its loops aren't recorded and other sessions' loops aren't seen. A cloud session whose environment sets up no registry is one of those: it isn't counted.

## What counts as a loop

After each command, edit, web fetch or MCP call, and at each turn's end, a hook adds one line to the session's own record (`~/.loopguard/sessions/<session>.jsonl`) and checks for:

| Loop | What it sees | Ends when |
|---|---|---|
| **The same check keeps failing** | The same command fails again and again since it last passed. Set-up (`cd`, variables), output trimming (`\| tail`, `\| grep`), redirections and flags (`-x`, `-q`) don't make another command. | That command passes. |
| **The same error keeps coming back** | The same error line ends several failures within 30 tool calls, even from different commands. pytest's `FAILED` lines, the last exception, or the last `error:` line, with numbers and temporary paths masked. | A command that gave the error passes, or the error doesn't come back within 30 tool calls. |
| **Undo, then redo** | The same edit is made again after it was undone (A → B, back to A, then B again), counted by how many times it was made. | Never: the notes say it once per level. |
| **A tool keeps failing** | An edit, fetch or MCP call fails again and again on the same file or target. | The same call works. |
| **CI keeps failing on a pull request** | The same check (`tests-macos`) fails on the same pull request in run after run, as `gh pr checks` shows it. Each push starts a run; a run counts once, however often it is looked at, and a rerun keeps its run, so it adds nothing. | That check passes in a run at least as new. |
| **A Stop hook keeps blocking** | Another plugin's Stop hook (the architect's, pr-standards') blocks the turn's end with the same message turn end after turn end: what the session did in between hasn't changed its answer. | A turn end it doesn't block with that message: another message, or none (the turn ended). |

What it leaves alone:
- **Red then green:** a test that fails once or twice and then passes. A pass starts the count again.
- **A flaky test** that passes on the next run.
- **CI that isn't failing:** checks still running (`gh pr checks` exits 8 then, even with one check already failed: that one still counts), a job GitHub found no runner for, once the session has read its annotation ("not acquired by Runner", through `gh api .../check-runs/<job>/annotations`), and the same check failing on different pull requests (a session watching several). Checks read from a file that no `gh pr checks` in the session wrote, and whose run no earlier `gh pr checks` showed, aren't counted: which pull request they belong to is unknown.
- **A Stop hook that blocks once and then lets the turn end**, as agentops' in-lab check does, or whose message changes as the session answers it.
- **Exits that are answers:** `test -f`, `diff`, `git diff --exit-code`, `ls` of a missing folder, `kill` of an ended process, `gh pr checks` while checks are still running (exit 8). A `grep` that finds nothing already reaches hooks as a success.
- **Reading a log:** `cat test.log | tail` is not judged by the failures it shows.
- **Interrupted commands**, and calls a hook or the user refused.
- **An edit refused before it ran** because the file wasn't read first, or changed since it was read: nothing was tried. No hook fires for it, but a transcript records it as a failed call, so the replay leaves it out too: 0.1.0's replay gave a stop to a past session whose 7 edits of one file were all refused this way.

A failing test piped into a trimmer (`pytest | tail -20`) reaches hooks as a success: the Bash tool reports the last command's exit code. So for a piped command, or one ending `|| true` or `; echo $?`, the output decides: a test runner's failure summary (pytest, unittest, jest, vitest, go, cargo, mocha), a Python traceback, or an `error:` line is a failure; a pass summary is a pass; anything else counts as neither.

How it reads CI: from the rows `gh pr checks` prints (name, state, time, link), wherever they show up: its own output, piped through `tail` or `grep`, or a file a background `gh pr checks --watch` wrote, read later with `cat`; or from `gh pr checks --json` with the `link` field. The link names the repo, the run and the job. The pull request is the one the command names (`gh pr checks 84`, or the branch's own with no number); for a file, the one whose `gh pr checks` wrote it; else the one an earlier `gh pr checks` showed that run for.

How it reads Stop hooks: Claude Code records each turn's end in the session's transcript, with the messages Stop hooks blocked it with. The hook after a tool call reads what the transcript added since it last looked. When the session answers a block in words only, with no tool call, the next turn's end reads it: loopguard's own Stop hook. There, the note can only reach the session by keeping the turn going, which the other hook is doing anyway; if that hook let the turn end this time, the note says so and the session ends the turn. Claude Code itself ends a turn after 8 Stop-hook continuations in a row with no tool call.

A retry that changes the command a little (another `-k` filter, another test) is another command. The same-error rule is what catches that loop.

Every count needs a way to end when the session moves on, or work spread over hours adds up to a loop. A failing command's count ends when that command passes. The same error from different commands has no such command, so only its hits within the last 30 tool calls count: the same missing module three times in an afternoon of other work is no loop. The tests put the same error far apart to check it.

## What it does

| When | The session is told | The user |
|---|---|---|
| **3rd time** | It looks like a loop: what failed, how often, the last error, and what was edited since. Change the approach, not the details: re-read the error and question the assumption; step up the model or effort (the architect's model guide's advice for debugging after failed tries, read from the installed architect plugin; Fable 5.2 at High, or Opus 5.6 at Max, without it); offer `/architect:review deep`; or stop and ask. Carry on if the repeats are expected. If another session of the same repo hit the same loop in the last 14 days, it says so, and whether that session got past it. | Nothing yet. |
| **5th time**, or at the 3rd when another session of the same repo hit the same loop with **the same error and never got past it** (likely something only the user can give: access, a host, a key) | Stop retrying. Tell the user what is being retried, how many times, what was tried, and what is needed; send an app notification if the session has the PushNotification tool; tell the session that started it, if one is waiting. | A line in the app saying the session is going in circles and has been told to stop and ask. |

Each level is said once per loop. A loop that ends and starts again gets its notes again.

The stop is held back, so the session gets only the note, when the failures don't look stuck:
- **A failure unlike the loop's earlier ones:** each run fails somewhere new, which is progress. The stop comes once the same failure repeats.
- **Tests run again with no change to the project since the last failure:** tests that already failed, run again on another Python or on the base branch to compare. A change is an edit of a file in the working folder, or a command that writes into it (`sed -i`, a redirection, `git checkout`, a script that opens a file to write).

A command that fails the same way on plain retries, such as a push the server refuses each time, still gets the stop: that is a loop only the user can end.

For an undone edit, the count is how many times the same edit was made: the note the 3rd time, the stop the 5th.

## Records

With the agentops plugin and a registry, each loop is recorded with `agentops event`:

| Event | Data |
|---|---|
| `loop.detected` | `kind` (command, error, edit, tool, ci, stop), `level` 1, `count`, `sig`, `err_sig`, `label`, `repo`, and `also` (the other session's event) when the note mentions one |
| `loop.escalated` | the same, `level` 2 |
| `loop.cleared` | `kind`, `sig`, `label`, `repo`, `attempts`: a loop that had a note, then passed |

- `sig` is a hash of the loop's kind and its normalized command or error. It is the same on every machine, which is how another session's loop is found. `err_sig` is a hash of the loop's last error (empty when there is none), which says whether that session hit the same error.
- `label` is short and masked: the program and the files or tests it ran (`pytest tests/test_calc.py`), the exception's name, the file's name, the check and its pull request (`tests-macos on #84`), or the Stop hook's message's first words, without paths. Never the whole command or error, which can hold tokens or private paths.

To find another session's loop, the hook reads the registry clone's own events and fetches the registry's newest ones into a ref of its own (`refs/loopguard/latest`), since agentops pulls only at session start. That happens only when a loop first gets a note. The fetch writes no `FETCH_HEAD` and leaves the clone's files and branch as they were.

A loop is seen by other sessions once agentops has pushed it. A cloud session's agentops pushes at the end of every turn. On a computer, agentops pushes every 15 minutes or at the session's end, so another computer sees a loop only after that push; sessions on the same computer share the clone and see it at once.

The other session's loop got past it when a `loop.cleared` from that session came after its newest note. A loop that came back after it was cleared counts as not got past.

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
python3 plugins/loopguard/scripts/loopguard.py replay --stops     # also each stop, with its date and folder, to look at yourself
```

For warn thresholds 2 to 6 it prints how many notes and stops each would have given, by kind. It also says how each loop behind a first note ended: passed on the next try (that note likely wasn't needed), passed later, or never passed in that session; and how many first notes would have mentioned the same loop in another session of the same project in the 14 days before, and how many would have stopped at once. A project there is the session's working folder: transcripts don't record the GitHub repo the hook goes by. At the current thresholds it also tries the same-error rule with a window of 15, 30 and 60 tool calls and with none, so one run shows what the window changes. On a terminal it says how far it has read every 5 seconds.

Run it under the rig lock, as for architect's `compare_holds.py`: it reads every transcript.

Before changing how it decides a note or a stop, compare the new rules with the installed ones on the same transcripts:

```bash
python3 loopguard.py replay --compare ~/.claude/plugins/cache/olinesn-tools/loopguard/<version>/scripts/loopguard.py --context
```

It prints how many notes and stops each version gives, then every one only one of them gives, with what happened around it: the session's first request, the tool calls before and after (marked when they change the project), and what the user and the session said between them. That is for you to judge whether each was a loop. It isn't masked, so keep it to yourself.

## Contents

| Path | What it is |
|---|---|
| `hooks/hooks.json` | PostToolUse and PostToolUseFailure on Bash, the edit tools, WebFetch and MCP calls, and Stop: run the detector, add a note when a loop is found |
| `hooks/python.sh` | The launcher every plugin's Python hooks share: picks a Python that runs, on Windows too |
| `scripts/loopguard.py` | The detector, the hook (`hook`) and the replay (`replay`). Standard library only, Python 3.9 or later |
| `scripts/test_loopguard.py` | Its tests (`python3 test_loopguard.py`) |
| `scripts/testdata/` | Session transcripts in Claude Code's own format, written by `make_transcripts.py`: a real loop, red-then-green TDD, a flaky test, polling, an undone edit made again, one error from several commands, edits refused because the file wasn't read, known test failures run again to compare, new tests failing somewhere new each run, a push the server refuses each time, a check failing on a pull request push after push, CI that isn't failing (no runner, other pull requests, still running), a Stop hook blocking with the same message, and Stop hooks that don't; `gh_pr_checks_69.*` is gh's own output |
| `../../dev/live-loopguard.sh` | The check before a merge: two headless sessions with this checkout's loopguard and agentops against a throwaway registry, as cloud sessions or (`--computer`) on computers; `--kinds` runs headless sessions through a CI loop (a stand-in `gh`) and a Stop-hook loop, answered with tool calls and in words only |

Problems go to `~/.loopguard/hook.log`, never to the session. The session files are kept for 7 days.

## License

BSD 3-Clause. See [LICENSE](../../LICENSE) at the repository root.
