# claude-plugins

## Changing this repo

- **All changes go through a pull request that the owner merges.** Work on a branch, push it, and open a PR. Never push to, merge into or force-push `main` unless the owner explicitly asks for that specific action. Don't suggest merging; leave it to the owner.
- Branches are deleted automatically on merge.

## Before opening a PR

- Run `claude plugin validate .` from the repository root. It must pass.
- A script or hook that maps a git remote to a GitHub repository must also accept a cloud session's remote, `http://local_proxy@127.0.0.1:<port>/git/<owner>/<repo>` (a local proxy to GitHub), with a test for it: matching only `github.com` makes it skip every cloud session without a word. `agentops`' `prs_status.parse_repo` and pr-standards' `merged_push_check.github_repo` accept it.
- Run `ruff check .` from the repository root. It must pass (bugs only, no style; `ruff.toml` lists the checks). CI runs it and each plugin's tests (`.github/workflows/checks.yml`).
- A status tool that flags a pull request as behind its base must first read what branch protection requires (`mergeable_state` `behind`, or `gh api repos/<owner>/<repo>/branches/<base>/protection`). On 21 December redteam's `ready_check.py` flagged every PR merely behind an unprotected `main`, and its own PR merged `main` in for nothing, restarting a macOS job that had waited 25 minutes for a runner.
- Once a draft pull request is open, show it to the owner right away and watch its CI in the background; decisions that don't depend on CI shouldn't wait for it. On 21 December a session showed its PR 25 minutes after opening it, after three foreground CI waits.
- Run CI's tests here with `dev/ci-local.sh python3 "$(uv python find 3.9)"`: every `python ...` step of `checks.yml`, on each Python named, in a throwaway environment with the workflow's test packages, then ruff and `claude plugin validate .`. It takes more than the Bash tool's 120 s: start it, and `dev/trial-merge.sh`, with `run_in_background: true`, and do other work until it reports.
  Once the pull request is open, later pushes need only the changed plugin's tests, ruff and validate here (seconds), plus any live check the change calls for, run before the slow suite: pushed CI runs the rest on Linux, macOS and Windows. On 20 December one session waited on `dev/ci-local.sh` six times after opening its pull request, about 30 minutes, and once ran it before a 1-minute live check that then found a bug, so it ran twice.
  Before the pull request too, when one rig script runs several checks, order them `claude plugin validate .`, then the live checks (`dev/live-*.sh`), then `dev/ci-local.sh` last, so a live check that fails costs one ci-local run, not two. `# rig: skip` never covers a run over about 30 s, a plugin's whole test file included: agentops' takes about 70 s. On 21 December the agentops session put ci-local ahead of five live checks, the only end-to-end test of its change, and ran agentops' 72 s test file outside the lock while another session held it.
- After adding a step to `checks.yml`, read its result in every job, macOS included, before moving on. `dev/ci-local.sh` runs on Linux only: on 19 December a new test passed there and failed in `tests-macos`, where a path that climbs out of `gettempdir()` with `..` is still under `/var/folders`.
- If you change anything in a plugin, bump its `version` in both `plugins/<name>/.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`. Installed copies only update when the version changes.
  A pull request that changes only a plugin's tests doesn't bump it: installed copies don't run tests, and a bump would make every machine reinstall for nothing. Say so in the PR's Version section.
  At most one open pull request bumps each plugin: if one is open, add your change to it. Two that bump the same plugin either share a version, whose identical lines merge without a conflict so the second never reaches installed copies, or need a rebase after the first merges.
- For the architect plugin, run `python3 plugins/architect/skills/review/scripts/test_digest.py`.
- Before changing how architect's `answer_check.py` decides to hold a command, run `plugins/architect/skills/review/scripts/compare_holds.py` on the owner's Mac (under the rig lock: it reads every transcript) and give its counts in the PR. It compares `origin/main`'s version with the checkout's on every past command that names the recording. On 18 December a shell reader that tests passed held a `case` statement `main` let through; only real commands show such gaps.
- Before changing how loopguard decides a note or a stop, run `plugins/loopguard/scripts/loopguard.py replay --compare <the installed loopguard.py> --context` on the owner's Mac (under the rig lock: it reads every transcript) and give its counts, and the owner's verdict on each note or stop that changes, in the PR. On 21 December the replay of 0.1.0 found 4 stops, 3 of them false alarms that only the real transcripts showed: edits refused because the file wasn't read first, known test failures run again to compare, and new tests failing somewhere new each run.
- If you change any plugin's hooks, run `python3 tests/test_hooks.py`.
- If you change what a hook does, also fire it for real with `dev/live-hook.sh <plugin> '<command>'` (a headless session runs the command with this checkout's plugin) and give what it printed in the PR's "Checks run".
- A new agent type (a new `agents/*.md`) can't be tried in the session that wrote it: a plugin's agent types load only when a session starts. Try it in a fresh one with this checkout's plugin, `claude -p ... --plugin-dir plugins/<name>`; for the architect's audit, `dev/live-audit.sh` runs a real one in a headless fork of a session and prints what happened.
- If you change how a hook records to the agent registry (the architect's review records, agentops' traces), also run `dev/live-registry.sh` and `dev/live-registry.sh --computer` (under the rig lock): a headless session with this checkout's architect and agentops plugins against a throwaway registry with a local remote. Give what they printed in the PR's "Checks run". A stand-in agentops can't show two Stop hooks committing and pushing one registry at once: on 17 December that race kept every turn-end review record out of the registry, and only the fresh-session check after the merge found it. For loopguard's loop records, run `dev/live-loopguard.sh`, `dev/live-loopguard.sh --computer` and `dev/live-loopguard.sh --computer --cleared` (under the rig lock) instead: two headless sessions with this checkout's loopguard and agentops against one throwaway registry, the second finding the first one's loop there.
- With other pull requests open, run `dev/trial-merge.sh` (all open ones, or the numbers you name): it merges them onto `main` in a throwaway worktree, flags conflicts and plugins bumped by more than one, and runs CI's checks on the result.
- Before changing how pr-standards' hook matches private names or reads pull request descriptions, run `plugins/pr-standards/skills/write/scripts/compare.py` on the owner's past commands (on their Mac, where the list is) and give the counts in the PR.
- Ask the owner before each run of `dev/live-audit.sh`, and say what it will cost: a real audit uses about $10 to $12 of their plan at API list prices (three runs on 19 December, agents and the fork's own turns). The owner decided this on 20 December, after a session had run one on its own call.
- Tests in one PR and the fix in another, both open: mark the failing test `xfail` only while the bug is there (a condition that runs the pinned inputs), never strict either way, or `main` goes red at the second merge. The fuzz skill's step 5 says how.
- A hook that judges a command by whether it failed must be tried on a failing command piped into a trimmer and on a non-zero exit that isn't a failure. The Bash tool reports a pipeline's last exit code, so a failing `pytest | tail` reaches hooks as a success; `grep` with no match also arrives as a success, while `gh pr checks` exits 8 while checks are still running. On 19 December loopguard's plan missed the first, which its architect review found.

## Splitting work across helpers

- Give each helper agent or session one plugin, not one step of a task that touches several: two helpers in one plugin collide on its version and its shared files.
- Name the owner of every file more than one helper touches (`tests/conftest.py`, `canaries.json`) in each brief; the others leave it alone.
- A helper that starts a cloud session reads that session's events itself (`list_events`); tell the session not to `send_message` its parent, since those messages reach the coordinator, not the helper.
- With a shared notes folder, a helper re-reads it just before its final report, and again before each push to its pull request after that, for notes that name its pull request or its plugin. It acts on each one, or says in the report why not. On 21 December the agentops session left a note for #84 at 12:36 PM, after #84's session had last read the folder at 12:20 PM; only an architect review found it.

## After a merge

Once per batch of merges (pull requests the owner merges within about an hour of each other), not after each one:

- **If a merged pull request bumped a plugin's version:** change the date on the first line of the Default cloud environment's setup script (`# plugin refresh: 2026-12-11d`: the day's date, with a letter after it from the second change of the day on), using `update_environment`, which the owner approves. New cloud sessions then install the latest plugins; containers that are already running keep the ones they have.
- **Give the owner the Mac update commands**, once, with an `update` line for each plugin whose version changed, then say that no relaunch is needed: desktop sessions, open ones included, pick up the new versions by themselves, and a terminal session needs `/reload-plugins` or a new session:
  ```bash
  claude plugin marketplace update olinesn-tools
  claude plugin update <plugin>@olinesn-tools
  ```
- **Check a fresh session**, once new cloud sessions install the new versions: run `/agentops:fresh-check`, and report PASS, or each FAIL line with its evidence. Until an agentops with that skill is installed, follow `plugins/agentops/skills/fresh-check/SKILL.md` from this repo instead.
- **Batch follow-up fixes:** fixes that come up within the same hour go into one pull request, so a batch costs one round of these chores.
