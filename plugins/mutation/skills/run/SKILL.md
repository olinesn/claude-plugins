---
name: run
description: Mutation-test one source file. Plant realistic bugs (mutants) in it, run its tests against each, and report which bugs the tests miss, with the exact test that would catch each. Use when the user says /mutation:run, asks for mutation testing, or asks how good or strong a module's tests really are, beyond coverage. Argument is the file or module to target, optionally a function or area to focus on.
---

# Mutation testing

Coverage says which lines ran. Mutation testing asks whether the tests would **notice if those lines were wrong**. You plant small realistic bugs one at a time; a test failing means the bug was **killed**, and all tests passing means it **survived**, which shows a gap in the tests. The harness `${CLAUDE_SKILL_DIR}/scripts/mutate.py` does the mechanics. You choose the target, write the mutants and triage the results.

Keep the user posted with one short line as each step starts and ends. They should see what you are doing and why, not just a final score.

## 1. Pick the target and its tests

- **Target:** one source file, relative to the repo root. If the user named a module, find its file.
- **Agreed areas:** write down what the user agreed to have tested, in their words, with every file and function it covers, in `<out>/agreed.md`. Step 6 checks the report against it.
- **Tests:** the smallest set that covers the target. That is the test files that import it, plus any whose names match it. Use the project's own runner and options, which you can find in its CI config, `pytest.ini`/`pyproject.toml` or README.
  - Add fail-fast and quiet flags. For pytest: `<python> -m pytest -x -q -p no:cacheprovider <test files>`.
  - Remove in-run parallelism such as `-n`. The harness runs mutants in parallel instead.
  - Keep the project's marker filters, e.g. `-m "not alone"`.
  - Use the interpreter the project installs into, e.g. its venv's `python`.
  - **Check it can run the tests before you queue anything:** `<python> -c "import pytest"`, plus `coverage` if you will pass `--coverage`. It takes a second, so on a machine with a rig lock add `# rig: skip import check` to it rather than queuing it. If the import fails (a Homebrew `python3` often has no pytest), make a scratch venv outside the repo, e.g. `uv venv <scratch>/venv && uv pip install --python <scratch>/venv/bin/python pytest coverage` plus whatever the tests import, and use its `python` in the test command. A baseline that fails on a missing import only does so after waiting its turn in the queue.
  - **Node:** chain the test files with `&&`, so the run stops at the first failing file: `node tests/test-parse.mjs && node tests/test-io.mjs`. With the built-in runner, `node --test --test-concurrency=1 tests/test-parse.mjs tests/test-io.mjs` also works, but it runs every file before it reports, so `&&` is faster per mutant.
- **Shared folders:** the workspace copies leave out `node_modules` (and `.venv`, `venv`), so a JS test that loads a package, such as a Playwright browser tier, fails there. Pass `--link node_modules` to `baseline` to symlink the repo's own folder into each workspace instead. Linked folders are shared, so the target must not be inside one.
- **Out directory:** a scratch directory **outside the repo**, e.g. `<scratchpad>/mutation/<repo>-<file stem>/`. The harness never writes into the repo.

## 2. Baseline

On Windows, where `python3` can be the Microsoft Store's shortcut that runs no Python, use `python` in its place.

**Run it from a clean snapshot of the code under test**, not the checkout you work in. `baseline` copies `--root` when it starts, which can be long after you queued it, so tests you draft in your own checkout while it waits would end up in the "before" score.
- Make the snapshot with `git worktree add --detach <scratch>/snapshot <commit>`. For work on a branch, `<commit>` is `HEAD` (commit first). To score the base branch as it is, `git fetch` and use `origin/<base>`.
- A new worktree has none of the repo's untracked files. Before queuing, link or install what the tests need, e.g. `ln -s <repo>/node_modules <scratch>/snapshot/node_modules` (`--link node_modules` accepts the link), built extensions, or gitignored fixtures.
- Bring new tests in later with `--sync` (step 7), which copies from `--root`: copy each new test file into the snapshot first.

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/mutate.py baseline --root <snapshot> --target <file> \
  --tests "<test command>" --out <out> --jobs <N> --rounds 2 --coverage
```

Node example:

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/mutate.py baseline --root <snapshot> --target src/parse.mjs \
  --tests "node tests/test-parse.mjs && node tests/test-loader.mjs" --out <out> --jobs <N> --rounds 2 \
  --link node_modules
```

It copies the repo into N workspaces and runs the tests in all of them at once, twice, under the same load the mutants will see. It then empties the target, which the tests must fail; this is the **canary**. With `--coverage` it also records which lines of the target the tests run.

- **`--coverage` works with pytest only** (the command must be `<python> -m pytest ...`). For other test commands it is skipped with a note, and the report has no "line not covered" detail. Read the target's tests yourself to see what they reach.
- **Syntax check:** before the tests, each mutated file must parse: `.py` is compiled and `.js`/`.mjs`/`.cjs` goes through `node --check`. For other languages pass `--check "<command> {file}"` (non-zero exit means it doesn't parse), e.g. `--check "npx tsc --noEmit --allowJs {file}"`. A mutant that fails it is **invalid**, never killed, so a syntax error can't inflate the score.

- **NOT READY (flaky or failing):** a test that fails without a mutant would also "kill" mutants falsely.
  - If it is the project's own failure, stop and tell the user.
  - If a few tests are timing-sensitive under load, try fewer `--jobs` first. Otherwise exclude those tests (`--deselect`) and say which ones you excluded.
- **Canary PROBLEM:** the tests pass with the target emptied, so they don't exercise this file, or they import an installed copy. Fix the test selection before going on.
- **Time:** about the number of mutants × median seconds ÷ jobs. Tell the user the estimate.

**Agree a spending limit with the estimate.** Suggest one in dollars at API list prices (a subscription pays in usage limits instead): a session that mutation-tested one file and wrote the missing tests cost about $7, so $15 when you have nothing better to go by. If nobody is there to answer, use $15 and say so. Then, when `agentops` is installed, set it:

```bash
A=$(ls -d ~/.claude/plugins/cache/*/agentops/*/ 2>/dev/null | sort -V | tail -1)
A=${A:-$(ls -dt ~/.claude/plugins/synced/*/agentops*/ 2>/dev/null | head -1)}   # synced from claude.ai
python3 "${A}skills/ops/scripts/agentops.py" budget start --limit <dollars> --for mutation
```

Past the limit the hook refuses to start another agent, but most of this work runs in your own session, which it can't stop. So check it yourself before each `run`, and before you write tests for the survivors: `budget` alone prints what is spent, and exits 3 once the limit is reached. **Then stop and ask the user**: what the run has found, what is left, and about what that would cost. Only on their word run `budget raise --limit <dollars>`. When the work is done, `budget stop` closes it and records the cost: give its first line in your report. Without agentops, say that nothing measures the cost.

## 3. Write the mutants

Read `${CLAUDE_SKILL_DIR}/mutants.md` and follow it. Most importantly, **write the mutants from the target code before reading its tests**. Save them as `<out>/mutants.json`, a list of `{id, file, line, operator, description, find, replace}`. Show the user a compact list: id, line, operator and description.

## 4. Run

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/mutate.py run --out <out> --mutants <out>/mutants.json
```

Each mutant is applied in a workspace, syntax-checked, tested with a timeout, and restored. Outcomes are **killed**, **timeout** (counted as caught), **survived**, or **invalid** (didn't apply or didn't parse; not counted). Re-run single mutants with `--only M3,M7`.

Each `run` is kept as a **round** in `<out>/rounds.json`. `results.json` holds every mutant's latest outcome, and the report shows the score after each round, so re-running survivors later doesn't lose the earlier score.

**Two tiers when the full test set is slow.** Look at each test file's time first: run the set once with `--junitxml`, or use timings you already have. Don't start a long baseline before you know you need it.
1. Baseline the target's own fast unit tests and run every mutant against them. Most mutants die here in seconds.
2. Only if some survive, baseline the full set in the background, which proves it green and stable. Then re-run just the survivors against it, with `--only <survivors> --tests "<full command>" --timeout <s>`.

A mutant that survives both is a real gap. One that only the full set kills is caught, but by slow integration tests, so a fast unit test for it may still be worth writing. `results.json` records which command decided each mutant.

## 5. Triage survivors

Now read the tests. For each survivor, mark it in `mutants.json` as **equivalent** (with a reason why no input can tell the versions apart) or as a **gap** (what a test would need to do to catch it). The rules are in `mutants.md`. Don't mark a survivor equivalent to raise the score.

## 6. Report

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/mutate.py report --out <out> --mutants <out>/mutants.json
```

Show the user the score and the survivors, each with its diff and gap. Call it a **targeted** mutation score: it is measured on the mutants written for this run, so it can't be compared with the exhaustive score of a tool such as mutmut. Explain the score plainly: **caught ÷ (caught + survived)**, leaving out equivalent and invalid mutants. Don't compare scores between files as if they meant the same thing, because each score depends on which mutants were written. Gaps are the useful output. 100% only means these particular bugs would be caught.

**Compare the report with what was agreed.** For each file and function in `<out>/agreed.md`, say what was tested and what wasn't: a function no mutant was planted in has not been tested, and neither has an agreed file that got no run. Read this off `mutants.json` and the results, not from memory. Step 7 does this again once there are PRs. On campy a closing summary said all four agreed areas had been tested, when the file named first in one of them had not been tested at all; only an architect audit caught it.

**Keep the results somewhere lasting:** copy `mutants.json`, `results.json`, `rounds.json`, the report and any `findings/` to a lasting folder: the session's shared notes folder if it has one, otherwise `~/claude-findings/mutation/<repo>-<area>-<date>/`, and name that folder in your report. Copy them again after step 7. A scratch folder can be cleared at any time: after one campy run, 13 unfixed findings rested on files in `/private/tmp`. Never commit them to a public repo, since an unfixed finding can say how to break the software. In a cloud session the disk goes away with the session, so also give each unfixed finding in full in the report.

## 7. Close the gaps (when the user wants it)

For each real gap, write a test in the project's style that checks **behavior**, not the mutated line itself. Then verify it:
1. It passes on the real code: run it in the repo.
2. It kills its mutant: `mutate.py run --out <out> --mutants <out>/mutants.json --only <id> --sync <test file>`. `--sync` takes paths relative to the baseline's `--root` or absolute paths inside it, and copies the file from there, so if that is a snapshot (step 2), copy the test file into it first. If the new test lives in a file the test command doesn't run yet, pass `--tests` with it added.

Name every new test file in `--sync`: `--sync a b` and `--sync a --sync b` both work, and `run` prints a line for each file it copied. Check those lines, because a file left out runs in its old version.

Then run `report` again: its **Rounds** table shows the score before and after, and which mutants the new tests killed.

A new test that doesn't kill its mutant isn't finished.

**A new test that fails on the real code** either expects the wrong thing or has found a bug. Read the code's docs and callers to tell which. For a bug:
- **Have it verified before anyone fixes it.** Write it as a finding, in `redteam`'s format, in `<out>/findings/mutation.json`: id `mutation-<n>`, title, severity S1–S4, the promise it breaks, `realistic`, a reproducer path, `run`, `observed` and `expected`. If the `redteam` plugin is installed, give it to its `verifier`, then one `fixer` per confirmed S1–S3 finding, as `/redteam:attack` steps 3–4 describe, with a one-paragraph contract naming the promise if the repo has none. Without `redteam`, report the bug to the user, and fix it only if they ask. Don't fix it in the tests PR.
- **Mark the test so CI stays green while the bug is there.** `@pytest.mark.xfail(strict=True, reason="<one line>: <finding id>")` works only when the tests PR has merged before the fix's PR opens. **When both are open at once,** make the mark conditional: `@pytest.mark.xfail(<the bug is still there>, strict=True, reason=...)`, with the condition a small function that runs the failing input once when the tests load. The test is then expected to fail while the bug is there and is an ordinary test once the fix is in, whichever of the two PRs merges first. A plain strict mark turns the base branch red at the second merge; on campy one had to be redone for that. Outside pytest, use the repo's own way to list a known failure, with the finding id.
- **Leave marked tests out of the mutant runs** (`-m "not xfail"` in `--tests`): a mutant that happened to fix the bug would count as caught. The gap that led you here still needs a test that passes on the real code and kills its mutant.

Follow the target repo's own rules (its `CLAUDE.md`) for branches, PRs and docs.

**In your closing summary, do step 6's comparison with `<out>/agreed.md` again,** now that the PRs exist: what was and wasn't tested in each agreed file and function, with each PR's "Not checked" gaps.

## 8. Record the outcome

If the `agentops` plugin is installed, which you can tell because `~/.agentops/config.json` exists, record the run so metrics can follow the score over time:

```bash
python3 <agentops plugin>/skills/ops/scripts/agentops.py event mutation.run --set target=<file> score=<0..1> caught=<n> scored=<n> survived=<n>
```

Record it again after the gap-closing tests are in.

Record each PR as `pr.opened` with `source=mutation` **right after `gh pr create`**, in the same step, not as a chore for later, where it gets forgotten:

```bash
python3 <agentops plugin>/skills/ops/scripts/agentops.py event pr.opened --set url=<pr url> repo=<owner/repo> source=mutation
```
