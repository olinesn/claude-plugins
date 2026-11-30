# Writing properties

A property is a rule the code must keep for **every** input of a kind, not just one example. Hypothesis generates the inputs, looks for one that breaks the rule, and shrinks it to the smallest input that still does. The work you do is choosing rules worth checking, and generators that produce inputs like the ones the code really meets.

## Independence

Write the properties from the code's **promises**: its docstrings, its docs, what its callers rely on, and the repo's contract if a red team wrote one. Don't take them from its current behavior. A property copied from what the code does today can only pass, so it finds nothing.

## What to target

In this order:
1. **Readers of outside data:** config files, CSV and JSON written by other programs, file names and paths, anything a person or another tool produced.
2. **Round-trips:** anything written and read back, such as `save` then `load`, `encode` then `decode`, or a header rewritten in place.
3. **Numeric code with invariants:** alignment, timing, counting, geometry.
4. **Code with a simpler reference:** a fast path that a slow, obviously correct version can check.

Skip code whose behavior depends on hardware, real time or another process. Those belong to the red team.

## Property catalog

| Kind | The rule | Example |
|---|---|---|
| **Round-trip** | Reading back what was written gives the same thing | `load(save(x)) == x` |
| **No crash** | For any input, the code returns or raises only the errors it documents | `parse(s)` raises nothing but `ConfigError` |
| **Invariant** | Something about the output always holds | sorted; same length as the input; every value in range; counts add up |
| **Reference** | It agrees with a simple, slow implementation | `fast_count(xs) == len([x for x in xs if p(x)])` |
| **Metamorphic** | A change to the input changes the output in a known way | shifting every timestamp by `d` shifts each result by `d`; reordering inputs doesn't change a set result |
| **Idempotent** | Doing it twice is the same as doing it once | `normalize(normalize(p)) == normalize(p)` |

Each property is a test function named after the rule: `test_frame_times_read_back_as_written`.

## Generators that find real bugs

Hypothesis's defaults find little in real code. Build inputs that look like the real thing, then widen them toward the edges:
- **Names and paths:** real recordings live in folders like `M12 [ChR2]`, `day 1 (pilot)`, `Ratón_03`. Include brackets and other glob characters (`[ ] * ?`), spaces, unicode, a backslash on Linux and macOS, leading dots, very long names, and names that differ only in case. Build paths from such names; don't use `text()` alone.
- **Numbers:** zero, one, negatives, the type's limits, NaN, infinities, `-0.0`, values just either side of every threshold the code compares against.
- **Collections:** empty, one element, duplicates, unsorted, very long.
- **Arrays:** zero rows, one row, NaN rows, the wrong dtype or shape where a caller could pass one.
- **Files:** empty, truncated, written by another tool, with extra or missing columns, with a byte-order mark.

### Every platform CI runs

A property runs on every OS in the repo's CI matrix, so its generators have to produce inputs that are real on each OS. Otherwise CI fails on inputs that can't occur. Names and paths differ the most:
- **Windows** can't hold `\ / : * ? " < > |`, control characters, a trailing dot or space, or device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`9`, `LPT1`–`9`, with or without an extension). By default a whole path is limited to 260 characters. A backslash is a separator there, not a character.
- **Windows and macOS** ignore case by default: `Camera0` and `camera0` are one folder. Two names in one tree must differ in more than case, and so must folders at every depth: `Camera0/a` and `camera0/b` land in one folder, so give each folder a single spelling.
- **Text encoding:** on Windows, `open(path, "w")` writes cp1252 by default, which can't hold `日` or most other scripts. Test helpers that write files have to use the encoding the code under test writes, for example `encoding="utf-8"`. Otherwise the helper crashes before the code is even tested.

Keep these inputs wherever they're real: they find bugs on Linux. Gate them, don't drop them:
```python
WINDOWS = os.name == "nt"
def same(name):  # the key that makes two names one file on this system
    return name.casefold() if WINDOWS or sys.platform == "darwin" else name
names = ....filter(_ok)  # _ok rejects what this OS can't hold
st.lists(names, unique_by=same)
```
A pinned `@example` that only exists on some systems, such as a name with a backslash, gets a guard in the test that returns early where it can't be built, with a comment saying why.

Use `@composite` or `builds()` to assemble realistic objects, and `assume()` only for rare exclusions. A filter that throws away most inputs makes Hypothesis fail its own health check.

## Two profiles: never flaky in CI

The repo's `conftest.py` registers two profiles (see `SKILL.md` for the code):
- **`ci`, the default:** `derandomize=True` (the same inputs every run, so a required check can't go red at random), `deadline=None` (slow runners don't fail examples), `database=None`, and a small `max_examples`.
- **`explore`, on request only:** random inputs and thousands of examples per property.

**Every failure `explore` finds is kept by pinning it**, as an `@example(...)` above the property, so `ci` checks it on every run from then on. Hypothesis's local database doesn't count: CI runners and cloud sessions start empty.

## Triage: bug, or wrong property?

For each failure, Hypothesis prints the smallest input that breaks the property. Then decide:
- **A real bug:** the code breaks a promise for an input that real use can produce. Keep the property, pin the example, and hand the bug to the fixer.
- **A wrong property:** the rule was stronger than the code promises. Fix the property and say why, for example "`load` is documented to drop trailing NaN rows". Never weaken a property just to make a failure go away.
- **An unrealistic input:** narrow the generator, and say in a comment why that input can't occur.

When unsure, it's a bug: say so, and let the verifier decide.
