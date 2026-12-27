# mutation

Targeted mutation testing for one file at a time.

Coverage tells you which lines your tests ran. Mutation testing asks whether the tests would **notice if those lines were wrong**. It plants small, realistic bugs (*mutants*) one at a time and runs the tests against each:

- **Killed:** a test failed, so the tests catch this bug.
- **Survived:** every test passed, so a bug like this could ship unnoticed. Each survivor points to a specific missing test.

## Install

```
/plugin install mutation --marketplace olinesn/claude-plugins
```

## Use

```
/mutation:run campy/frametimes.py
/mutation:run campy/syncmatch.py the matching window
/mutation:run src/loader.mjs
```

It works for Python and JavaScript/Node out of the box, and for other languages with a `--check` command that tells whether a file parses. Line coverage (`--coverage`) works with pytest only.

Claude goes through these steps:
1. Picks the tests that cover the file.
2. Checks that they pass reliably. This is the **baseline**: two rounds, under the same parallel load the mutants will run with.
3. Checks that they actually exercise this file. This is the **canary**: the tests must fail when the file is emptied.
4. Writes 10–30 realistic mutants **from the code alone, before reading the tests**.
5. Runs each mutant in an isolated copy of the repo.
6. Reads the tests to sort the survivors into real gaps and equivalent mutants, which change no behavior.
7. Reports the score and each gap, with the diff. It says what was and wasn't tested of what you agreed, and keeps the results in a lasting folder. On request, it also writes the tests that catch the gaps and confirms each one kills its mutant. A test that finds a real bug is marked as a known failure, and the bug is verified before anyone fixes it.

## Why written mutants rather than a mechanical tool

Tools such as mutmut generate every mechanical mutant they can (thousands per file) and rerun the suite for each. On a large codebase whose tests wait on real recordings and subprocesses, that takes days, and most of those mutants are trivial or equivalent. Here an agent writes fewer mutants, but each one is a bug a developer could actually make. The same approach is used in recent industrial practice: Meta's LLM-based mutation-guided test generation, and Google's targeted mutants that leave out "arid" code.

## Contents

| Path | What it is |
|---|---|
| `skills/run/SKILL.md` | The `/mutation:run` workflow |
| `skills/run/mutants.md` | How to write good mutants: where to put them, the operator catalog, the rules, and how to triage survivors |
| `skills/run/scripts/mutate.py` | The harness: `baseline`, `run`, `report`. Standard-library Python and language-agnostic: syntax checks for Python and JS (or your own command), `--link` for `node_modules`, rounds kept for before-and-after reports, coverage for pytest only |
| `skills/run/scripts/test_mutate.py` | The harness's own tests (`python3 test_mutate.py`) |

## License

BSD 3-Clause. See [LICENSE](../../LICENSE) at the repository root.
