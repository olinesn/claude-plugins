# fuzz

Fuzz testing with [Hypothesis](https://hypothesis.readthedocs.io): property-based testing for Python.

You state a rule the code must keep for **every** input, for example "frame times read back exactly as written" or "a recording's cameras are found whatever its folder is called". Hypothesis then generates thousands of inputs to break it, and shrinks any failure to the smallest input that still fails. It finds the inputs nobody thinks to write a test for: an empty array, NaN, a folder named `M12 [ChR2]`, a backslash in a file name. Where a bug needs a series of calls, such as save, restore, change and restore again, it runs a state machine: random series of steps, checked after each against a simple model.

## Install

```
/plugin install fuzz@olinesn-tools
```

## Use

```
/fuzz:run campy/frametimes.py
/fuzz:run campy/post.py the copy step's folder handling
```

## What it leaves behind

- **Property tests in the repo that run in CI on every change.** The CI profile is deterministic: the same inputs every run, no per-example time limit and no stored database. So they can't go red at random on a required check. Hypothesis is pinned for each Python version CI runs.
- **Properties checked for strength.** Bugs are planted in the targeted functions (mutation testing, with the `mutation` plugin's harness), and the properties alone must catch each one. A planted bug that every property lets through shows a property that is too weak, or a missing one; it's strengthened before the PR, which gives the score of the properties alone.
- **Every failure pinned** as an `@example`, a regression test that never goes away. Hypothesis's own database doesn't count, since CI runners and cloud sessions start empty.
- **A fix for each real bug.** Failures are written as findings in `redteam`'s format and handed to its verifier and fixers, one PR each. Until the fix merges, the pinned property is marked `xfail(strict=True)`: CI stays green, then goes red once the bug is fixed, forcing the mark's removal. When the tests PR and the fix's PR are open at the same time, the mark applies only while a pinned input still fails, so either can merge first.
- **The findings in a lasting folder,** and a summary checked against what you agreed: what was and wasn't fuzzed in each area.

## Why it's built this way

- **Hypothesis, not a coverage-guided fuzzer like Atheris:** this targets Python code whose bugs are in logic and edge cases, not in parsing untrusted binary data. Hypothesis needs no compiled tooling, and its tests live alongside the rest.
- **Deterministic in CI, random only on request:** `fuzz check` proves the CI profile gives the same result, and tries the same inputs, on two runs before a property is trusted in CI or used to judge planted bugs.
- **Strength measured on the properties alone:** a property can pass every input and still check too little. Planted bugs show which ones, and the mutants are written by a helper that never sees the properties, so they don't aim where the properties already look.
- **Proven on known bugs first:** `canaries.json`, at the repo's root, lists bugs from commits before their fixes. A new or changed version has to find them again without being told what they are.

## Contents

| Path | What it is |
|---|---|
| `skills/run/SKILL.md` | The `/fuzz:run` workflow: setup, properties, check, strength (mutation), explore, triage, PR |
| `skills/run/properties.md` | How to write properties: what to target, the property catalog, stateful tests, realistic generators, the two profiles, triage |
| `skills/run/scripts/fuzz.py` | `explore` (repeated runs with new seeds until a time limit; distinct failures, smallest inputs or a state machine's steps, reproducing seeds; a round cut off at the limit isn't counted as one, or as a failure) and `check` (the CI profile gives the same result and tries the same inputs on two runs) |
| `skills/run/scripts/test_fuzz.py` | Its tests |

## License

BSD 3-Clause. See [LICENSE](../../LICENSE) at the repository root.
