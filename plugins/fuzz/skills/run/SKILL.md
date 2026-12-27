---
name: run
description: Fuzz testing with Hypothesis property tests. Write rules the code must keep for every input (round-trips, never crashing, invariants, agreement with a simple reference) or every series of calls (state machines), check each rule is strong enough by planting bugs it must catch, let Hypothesis generate thousands of inputs to break them, pin every failure as a regression test, and leave the properties running in CI without flaking. Use when the user says /fuzz:run or asks for fuzz, fuzzing or property-based testing of some code. Argument is the module, file or function to target.
---

# Fuzz testing

Hypothesis generates inputs, looks for one that breaks a rule, and shrinks it to the smallest input that still breaks it. This skill leaves two things behind: **property tests that run in CI on every change**, and **a fix for each real bug they find**. Keep the user posted with one short line per step.

The CLI is `python3 ${CLAUDE_SKILL_DIR}/scripts/fuzz.py`, called **`fuzz`** below. Read `${CLAUDE_SKILL_DIR}/properties.md` before writing any property.

On Windows, where `python3` can be the Microsoft Store's shortcut that runs no Python, use `python` in its place.

## 0. Set the repo up, once (in the first PR)

1. **Hypothesis, pinned, for every Python the repo's CI runs.** Pinning matters because a new Hypothesis can generate different inputs, which in CI would mean new failures nobody changed code for. Pin it wherever the repo installs its test dependencies: the CI workflow's install line, a requirements file or a test extra. Read the CI matrix first, then check each of its Pythons against PyPI's `Requires-Python` for the version you pin. **Don't assume a pin works on a Python from the version number alone.** In November 2026 the newest release was 6.170.24, which needs Python 3.11 or newer; 3.10's newest was 6.168.5, and 3.9's was 6.141.1. If the matrix only has 3.11 and newer, one pin covers it: `hypothesis==6.170.24`. Otherwise add one marker per Python:
   `"hypothesis==6.170.24; python_version >= '3.11'" "hypothesis==6.168.5; python_version == '3.10'" "hypothesis==6.141.1; python_version < '3.10'"`
   To check a pin, run `pip download --no-deps "hypothesis==<v>" --python-version <x.y> --only-binary=:all: -d <scratch>` once for each Python in the matrix.
2. **Three profiles, in the tests' `conftest.py`:**
   ```python
   import os
   from hypothesis import HealthCheck, Phase, settings
   # ci (default): the same inputs every run, so a required check never goes red at random; no per-example deadline,
   # so a slow runner can't fail an example; no database, since CI runners start empty anyway
   settings.register_profile("ci", max_examples=100, derandomize=True, deadline=None, database=None,
                             suppress_health_check=[HealthCheck.too_slow])
   # explore: new random inputs every run, many more of them: on request only, never in CI. derandomize=False said
   # outright: where CI or GITHUB_ACTIONS is set, Hypothesis derandomizes a profile that doesn't say, and every seed
   # would try the same inputs
   settings.register_profile("explore", max_examples=5000, derandomize=False, deadline=None, database=None,
                             print_blob=True)
   # mutation: ci without shrinking, for step 3. The same inputs as ci, so the same verdicts, sooner
   settings.register_profile("mutation", parent=settings.get_profile("ci"), phases=set(Phase) - {Phase.shrink})
   settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))
   ```
   If other tests share this `conftest.py` and must still run where Hypothesis isn't installed, put these lines under `try:`, end them with `except ImportError: pass`, and start the property file with `pytest.importorskip("hypothesis")`. CI still installs it (1.).
3. **Follow the repo's own rules for the change.** Campy's `CLAUDE.md`, for example, wants `docs/development.md` updated whenever the test command or its dependencies change. Read the rules and do what they say.

## 1. Targets and properties

**Write down the agreed areas first,** in `<out>/agreed.md` (`<out>` is a scratch folder outside the repo, `<scratch>/fuzz/<repo>-<module>`): what the user agreed to have fuzzed, in their words, with every file each area covers. Step 8 checks the summary against it.

Pick 1–3 functions in the target, following "What to target" in `properties.md`. Where the bugs would be in a **series of calls** rather than in one call (save, restore, change and restore again; a cache; undo), pick the object and test it with a state machine instead ("Stateful tests" in `properties.md`). Write the properties in `tests/test_<module>_properties.py`, using the catalog, and **generators that look like real data**, paths and names above all. Show the user each property as one sentence: the rule, not the code.

**Agree a spending limit with the estimate.** Suggest one in dollars at API list prices (a subscription pays in usage limits instead): a session that fuzzed one hook, from the properties to two pull requests, cost about $28, so $30 when you have nothing better to go by. If nobody is there to answer, use $30 and say so. Then, when `agentops` is installed, set it:

```bash
A=$(ls -d ~/.claude/plugins/cache/*/agentops/*/ 2>/dev/null | sort -V | tail -1)
A=${A:-$(ls -dt ~/.claude/plugins/synced/*/agentops*/ 2>/dev/null | head -1)}   # synced from claude.ai
python3 "${A}skills/ops/scripts/agentops.py" budget start --limit <dollars> --for fuzz
```

Past the limit the hook refuses to start another agent, but most of this work runs in your own session, which it can't stop. So check it yourself before steps 3 and 4, and before each fix or new round of properties: `budget` alone prints what is spent, and exits 3 once the limit is reached. **Then stop and ask the user**: what the run has found, what is left, and about what that would cost. Only on their word run `budget raise --limit <dollars>`. When the work is done, `budget stop` closes it and records the cost: give its first line in your report. Without agentops, say that nothing measures the cost.

## 2. Check that CI can carry them

```bash
fuzz check --root <repo> --tests "<python> -m pytest -q -p no:cacheprovider tests/test_<module>_properties.py"
```

It runs the properties twice under `ci`. They must give the same result, and Hypothesis must try the same inputs, both times: otherwise they would flake in CI, and so would step 3's verdicts. If `ci` already fails, that's a finding: triage it in step 5 (pin it, keep CI green), then run `fuzz check` again and go on to step 3, which needs the properties green.

Then **check every platform in the CI matrix**: Windows and macOS runners as well as Linux. Generators that build file names or paths have to follow each platform's rules ("Every platform CI runs" in `properties.md`). If the session can only run Linux, test the other platforms' branch of the generators by forcing its flag on in a scratch copy of the test file. That checks the generators' filters only. It can't check the filesystem (case-insensitive names) or the default encoding, so watch the PR's checks on the real runners before you call the PR done.

## 3. Check that each property is strong enough

A property can hold for every input and still let a bug through, because it checks too little. So plant bugs in the targeted functions and run **the properties alone** against each one. A planted bug that every property lets through shows a property that is too weak, or one that is missing: strengthen it now, before exploring with it and before the PR.

This is mutation testing, with the `mutation` plugin's harness. Load its skill (`/mutation:run`, with the Skill tool): its text gives the full path of the harness, `mutate.py`, and of its guide `mutants.md`. Follow its steps 2–6 (baseline, mutants, run, triage, report), with these changes:
- **The test command is the property file alone, under `ci`:** `<python> -m pytest -x -q -p no:cacheprovider -m "not xfail" tests/test_<module>_properties.py --hypothesis-profile=ci`. Step 2 proved this profile tries the same inputs every run, so a mutant's verdict can't flake. Never use `explore` here. Leave out the repo's other tests, and (with `-m "not xfail"`) the tests that pin a known bug: they aren't properties, and a mutant that happened to fix their bug would count as caught. This measures the properties.
- **The baseline must be green.** If a property already fails under `ci`, triage it first (step 5).
- **The mutants are written blind.** You wrote the properties, so mutants you write now would aim where the properties already look. Start a helper agent to write them from the code alone, following `mutants.md`. Give it the target file, the functions you targeted and the path for `mutants.json`, never the property file. Without helper agents, write the mutants in step 1, after picking the targets and before writing any property, and say so in the PR.
- **Keep the run bounded.** Each mutant reruns every property, 100 examples each under `ci`, and a killed mutant also pays for Hypothesis shrinking its failure. So: 10–20 mutants, in the targeted functions only; only their property file; `-x`; and `--jobs 2` when other agents share the machine. The harness's budget line (mutants × median seconds ÷ jobs) is a floor: a killed mutant can take several times the baseline. That is the shrinking, which this step doesn't need, since only the verdict counts. When it adds up, use step 0's `mutation` profile, which leaves shrinking out: `--hypothesis-profile=mutation` in place of `ci`. It tries the same inputs as `ci`, so the verdicts don't change. A repo set up before that profile existed needs it added to the conftest.
- **Strengthen until no survivor is left.** Triage each one as `mutation` does: **equivalent**, with the reason no input can tell the versions apart, or a **gap**. A gap is a property that checks too little (a subset where the promise is equality), a generator that never reaches the input (the code fence always comes last; "optional" only ever in lower case), or a property that's missing. Fix it from the code's promises, not from the mutated line. Work out from the mutant's diff which input tells the two versions apart: the helper wrote its description blind, and it can be wrong. If only some platforms or filesystems can tell them apart (the order of a directory listing, case in names), say so in the PR. Then rerun the survivors with the new property file: `mutate.py run --out <out> --mutants <out>/mutants.json --only <ids> --sync tests/test_<module>_properties.py`. Repeat until every survivor is killed or shown to be equivalent. A stronger property that fails on the real code is a finding: step 5.
- Keep `<out>/report.md`. Its Rounds table gives the score of the properties alone, before and after, for the PR.

Without the `mutation` plugin, ask the user to install it (`/plugin install mutation@olinesn-tools`). If they'd rather not, do the same by hand in a scratch copy of the repo (`git worktree add`): apply one mutant at a time, run the same command, write down killed or survived, and restore the file. If neither, skip this step and say under the PR's "Not checked" that the properties' strength wasn't measured.

## 4. Explore

```bash
fuzz explore --root <repo> --tests "<same command>" --minutes 10 --out <scratch>/fuzz/<repo>-<module>
```

This reruns the properties with new random inputs each round until the time is up. Each distinct failure is listed with its smallest input (for a state machine, its shortest failing series of steps) and the seed that reproduces it. A round still running a minute past the time limit is stopped and reported as cut off: unfinished, not a failure, and not counted. Use longer runs, say 30–60 minutes, only when the user asks for one.

## 5. Triage every failure

Follow "Triage" in `properties.md`: is it a **real bug**, a **wrong property**, or an **unrealistic input**? For each real bug:
- **Pin it:** add `@example(<the smallest input>)` above the property. A state machine takes no `@example`: write its failing steps as a plain test ("Stateful tests" in `properties.md`).
- **Keep CI green:** mark that property `@pytest.mark.xfail(strict=True, reason="<one line>: <finding id>")`. CI stays green while the bug is there and goes red once the bug is fixed, which forces the mark's removal in the fix's PR. That works only when the tests PR has merged before the fix's PR opens. **When both are open at once,** make the mark conditional instead: `@pytest.mark.xfail(<a pinned input still fails>, strict=True, ...)`, with the condition a small function that runs the pinned inputs once when the tests load. A mark that is strict either way turns `main` red at whichever merge changes the answer: each PR is tested without the other, so neither can carry the mark's removal. The conditional mark expects the failure while the bug is there and turns into an ordinary test once the fix is in, in either order. But a property marked xfail as a whole catches nothing until the fix: every bug step 3 planted would get past it. So when the bug's inputs are easy to tell apart, mark only a test of its own: put the smallest input in a plain test marked xfail, and keep the property running on the other inputs with a filter whose comment names the finding. Where no filter can tell the bug's inputs apart, put a condition around the one assertion they break instead, with the same comment. The bug stays pinned, so this doesn't weaken anything; the fix's PR removes both the mark and the filter or condition.
- **Write it as a finding**, in `redteam`'s format, in `<out>/findings/fuzz.json`: id `fuzz-<n>`, title, severity S1–S4, the promise it breaks, `realistic`, a reproducer path, `run`, `observed` and `expected`. The reproducer is the pinned property.
- **Keep it somewhere lasting:** copy `<out>/findings/`, `<out>/agreed.md` and the files the reproducers need to a lasting folder: the session's shared notes folder if it has one, otherwise `~/claude-findings/fuzz/<repo>-<area>-<date>/`. A scratch folder can be cleared at any time: after one campy run, 13 unfixed findings rested on files in `/private/tmp`. Never commit them to a public repo, since an unfixed finding can say how to break the software.
- **Hand it on:** if the `redteam` plugin is installed, give the findings to its `verifier`, then one `fixer` per confirmed S1–S3 finding, as `/redteam:attack` steps 3–4 describe. Write a one-paragraph contract naming the promises if the repo has none. Without `redteam`, report the bugs to the user, and fix one only if they ask.

**A PR that fixes a bug found by fuzzing stays a draft until a `fuzz explore` run with new seeds has finished on the fixed code with no failure.** The pinned example and CI aren't enough: on crab-robot, a gait fix marked ready early needed another round, after a later exploring run found a planted foot 61 mm out of place (limit 50 mm). A `fixer` marks its own PR ready, so add `Keep it a draft` to its brief, and mark it ready yourself after that run. `explore` starts at seed 1 every time, so give it `--first-seed` above the last seed already used. Run it on the fix together with the properties (a scratch merge when they're in another PR), with any filter for this bug removed; at least one round must finish.

**What that run still finds is a new finding**, with the next id (`fuzz-<n+1>`): its own pinned inputs and its own conditional mark. It doesn't join the finding being fixed, even when the two look alike. Otherwise that finding's mark stays expected-to-fail after a fix that is right for what it first described, and nobody can tell an unfinished fix from a gap the owner accepted for later. In claude-plugins, exploring the fix for fuzz-3 and fuzz-4 (answer_check, quoted recordings) found a record quoted three levels deep that was still missed. It was first filed under fuzz-3, then split off as fuzz-7, which the owner accepted as a known gap. A later explore found a quoted variable path inside `sh -c`: that became fuzz-8, fixed in the same PR.

**Keep the filters honest.** Where a property skips an open finding's inputs, give the filter one tag per finding id and skip only inputs whose findings are still open (the conditional marks' condition says which). Then a generated input that fails with no open finding's tag is a new bug, not hidden by another finding's filter. Once a finding's tag is gone, its inputs run like any other. answer_check's `pinned_in()` works this way.

## 6. The properties PR

Open one tests-only PR per module: the properties, any pinned examples, and the `xfail` marks with their finding ids. It's green in CI by construction. If it's the repo's first one, it also carries step 0's setup. Describe each property in one plain sentence, list what exploring found, and give its seeds.

Give the **score of the properties alone** from step 3: how many planted bugs they caught before and after strengthening (e.g. "3 of 16 → 16 of 16"), what each survivor showed and how it was closed, and each equivalent mutant with its reason. Call it a targeted score, as `mutation` does. If triage changed or marked a property after step 3, rerun the mutants first (`mutate.py run` again: a new round), so the score is that of the properties the PR commits.

## 7. Canaries: before trusting a new or changed version

`canaries.json`, at the root of the `claude-plugins` repo, lists known bugs at commits from before their fixes. When this skill or its generators change, run the skill on each canary marked `"fuzz"`. Brief whoever runs it with **only the repo, the commit and the target**, never the bug. If the run doesn't find the bug again, the plugin isn't ready: fix it, usually its generators, first.

## 8. Report and record the outcome

**Compare your summary with what was agreed.** For each file in `<out>/agreed.md`, say which of its promises have a property, how long it was explored, and what wasn't tested. Read this off the property files and the explore results, not from memory, and carry over each PR's "Not checked" gaps. An agreed file with no property is reported as not tested, first. On campy a closing summary said all four agreed areas had been tested, when the file named first in one of them had not been tested at all; only an architect audit caught it.

Name the lasting folder that holds the findings (step 5) by its full path, copied once more at the end. In a cloud session the disk goes away with the session, so also give each unfixed finding in full in the report.

If `agentops` is set up, check that the repo is in the registry's trace policy (`agentops policy`). Only then record:

```bash
agentops event fuzz.run --set target=<file> properties=<n> examples=<n> failures=<n> bugs=<n> pinned=<n> mutation_score=<0..1>
```

`mutation_score` is step 3's final score of the properties alone. Record each PR too, as `pr.opened` with `source=fuzz`.
