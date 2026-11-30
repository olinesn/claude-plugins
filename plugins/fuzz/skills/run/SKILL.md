---
name: run
description: Fuzz testing with Hypothesis property tests. Write rules the code must keep for every input (round-trips, never crashing, invariants, agreement with a simple reference), let Hypothesis generate thousands of inputs to break them, pin every failure as a regression test, and leave the properties running in CI without flaking. Use when the user says /fuzz:run or asks for fuzz, fuzzing or property-based testing of some code. Argument is the module, file or function to target.
---

# Fuzz testing

Hypothesis generates inputs, looks for one that breaks a rule, and shrinks it to the smallest input that still breaks it. This skill leaves two things behind: **property tests that run in CI on every change**, and **a fix for each real bug they find**. Keep the user posted with one short line per step.

The CLI is `python3 ${CLAUDE_SKILL_DIR}/scripts/fuzz.py`, called **`fuzz`** below. Read `${CLAUDE_SKILL_DIR}/properties.md` before writing any property.

## 0. Set the repo up, once (in the first PR)

1. **Hypothesis, pinned, for every Python the repo's CI runs.** The newest Hypothesis differs across Python versions: in November 2026, 3.9 tops out at 6.141.1, while 3.10 and later have 6.170.x. Pin with markers wherever the repo installs its test dependencies (the CI workflow's install line, a requirements file or a test extra):
   `"hypothesis==6.170.24; python_version >= '3.10'" "hypothesis==6.141.1; python_version < '3.10'"`
   Pinning matters because a new Hypothesis can generate different inputs, which in CI would mean new failures nobody changed code for.
2. **Two profiles, in the tests' `conftest.py`:**
   ```python
   import os
   from hypothesis import HealthCheck, settings
   # ci (default): the same inputs every run, so a required check never goes red at random; no per-example deadline,
   # so a slow runner can't fail an example; no database, since CI runners start empty anyway
   settings.register_profile("ci", max_examples=100, derandomize=True, deadline=None, database=None,
                             suppress_health_check=[HealthCheck.too_slow])
   # explore: new random inputs every run, many more of them: on request only, never in CI
   settings.register_profile("explore", max_examples=5000, deadline=None, database=None, print_blob=True)
   settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))
   ```
3. **Follow the repo's own rules for the change.** Campy's `CLAUDE.md`, for example, wants `docs/development.md` updated whenever the test command or its dependencies change. Read the rules and do what they say.

## 1. Targets and properties

Pick 1–3 functions in the target, following "What to target" in `properties.md`. Write the properties in `tests/test_<module>_properties.py`, using the catalog, and **generators that look like real data**, paths and names above all. Show the user each property as one sentence: the rule, not the code.

## 2. Check that CI can carry them

```bash
fuzz check --root <repo> --tests "<python> -m pytest -q -p no:cacheprovider tests/test_<module>_properties.py"
```

It runs the properties twice under `ci`. They must give the same result both times, or they would flake. If `ci` already fails, that's a finding: go to step 4.

## 3. Explore

```bash
fuzz explore --root <repo> --tests "<same command>" --minutes 10 --out <scratch>/fuzz/<repo>-<module>
```

This reruns the properties with new random inputs each round until the time is up. Each distinct failure is listed with its smallest input and the seed that reproduces it. Use longer runs, say 30–60 minutes, only when the user asks for one.

## 4. Triage every failure

Follow "Triage" in `properties.md`: is it a **real bug**, a **wrong property**, or an **unrealistic input**? For each real bug:
- **Pin it:** add `@example(<the smallest input>)` above the property.
- **Keep CI green:** mark that property `@pytest.mark.xfail(strict=True, reason="<one line>: <finding id>")`. CI stays green while the bug is there and goes red once the bug is fixed, which forces the mark's removal in the fix's PR.
- **Write it as a finding**, in `redteam`'s format, in `<out>/findings/fuzz.json`: id `fuzz-<n>`, title, severity S1–S4, the promise it breaks, `realistic`, a reproducer path, `run`, `observed` and `expected`. The reproducer is the pinned property.
- **Hand it on:** if the `redteam` plugin is installed, give the findings to its `verifier`, then one `fixer` per confirmed S1–S3 finding, as `/redteam:attack` steps 3–4 describe. Write a one-paragraph contract naming the promises if the repo has none. Without `redteam`, report the bugs to the user, and fix one only if they ask.

## 5. The properties PR

Open one tests-only PR per module: the properties, any pinned examples, and the `xfail` marks with their finding ids. It's green in CI by construction. If it's the repo's first one, it also carries step 0's setup. Describe each property in one plain sentence, list what exploring found, and give its seeds.

## 6. Canaries: before trusting a new or changed version

`canaries.json`, at the root of the `claude-plugins` repo, lists known bugs at commits from before their fixes. When this skill or its generators change, run the skill on each canary marked `"fuzz"`. Brief whoever runs it with **only the repo, the commit and the target**, never the bug. If the run doesn't find the bug again, the plugin isn't ready: fix it, usually its generators, first.

## 7. Record the outcome

If `agentops` is set up, check that the repo is in the registry's trace policy (`agentops policy`). Only then record:

```bash
agentops event fuzz.run --set target=<file> properties=<n> examples=<n> failures=<n> bugs=<n> pinned=<n>
```

Record each PR too, as `pr.opened` with `source=fuzz`.
