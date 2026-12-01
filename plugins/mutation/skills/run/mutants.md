# Writing mutants

A mutant is one small, deliberate bug. If the tests still pass with it in place, they would also miss that bug if someone made it for real. The aim is not to have many mutants but to have **each one be a bug worth catching**.

## Independence

Write the mutants **from the target code alone, before reading its tests**. A mutant chosen after reading the tests tends to be one they already catch, and that hides exactly the gaps you are looking for. Read the tests later, when you triage what survived.

## Where to put them

Mutate code that decides results:
- comparisons and boundaries, such as `<` against `<=`, inclusive or exclusive ranges, and off-by-one in slices and loop bounds;
- arithmetic, units and conversions, such as ms against s, a sign, rounding or integer division;
- indexing and ordering, such as which element, sort direction, or `[0]` against `[-1]`;
- branches and conditions, such as a negated condition, `and`/`or`, or an `elif` that falls through;
- state updates, such as a counter not incremented, an accumulator reset in the wrong place, or a flag never cleared;
- defaults and constants that change behavior, such as a timeout, a threshold or a retry count;
- error and edge handling, such as an exception swallowed, an empty input or `None` taken down the wrong path, or validation skipped;
- return values, such as returning the input unchanged, the wrong variable, or a value from an early return.

Leave out **arid** code, where a change is either harmless or caught by anything at all: logging, print and message text, docstrings, comments, type hints, `__repr__`, imports, plumbing that only passes arguments along, and debug-only paths. Don't skip a line just because coverage says it never ran. A mutant there that survives points to a missing test, which is a finding in its own right.

## Operators (record the code in `operator`)

| Code | Change | Example |
|---|---|---|
| ROR | relational operator | `>=` → `>`, `==` → `!=` |
| AOR | arithmetic operator | `+` → `-`, `//` → `/`, `* 1000` → `* 100` |
| LCR | logical connector | `and` → `or` |
| NEG | negate a condition | `if ok:` → `if not ok:` |
| BND | boundary / off-by-one | `range(n)` → `range(n - 1)`, `x[1:]` → `x[2:]` |
| CRP | constant replacement | `timeout=5` → `timeout=0`, `1e-6` → `1e-3` |
| RVR | return value | `return total` → `return 0`, `return x` → `return None` |
| SDL | delete a statement | drop `count += 1`, drop `f.flush()` |
| ARG | wrong or swapped argument | `f(a, b)` → `f(b, a)`, `axis=0` → `axis=1` |
| VAR | wrong variable of the same type | `start` → `end` |
| EXC | error handling | `raise ValueError(...)` → `pass`, catch-all added |
| IDX | wrong element or order | `[0]` → `[-1]`, `reverse=True` → `reverse=False` |

## Rules for each mutant

1. **One change only.** It is a first-order mutant: a single plausible slip, not a rewrite.
2. **Realistic.** It is a bug a careful developer could write and a reviewer could miss. Don't break syntax; the harness checks each mutated file parses (Python, JavaScript, or your `--check` command) and marks the ones that don't as invalid.
3. **Not equivalent by design.** Before writing it, name one input whose observable result changes. If you can't name one, choose a different mutant. Common equivalent traps:
   - changing a value that is never used, or is overwritten right after;
   - swapping two statements that don't depend on each other;
   - changing `<` to `<=` where both branches give the same result at equality;
   - mutating code that can't be reached.
4. **Small, unique `find`.** Use the shortest text that occurs once in the file, or give `line` when it occurs more than once. Keep the indentation exact.
5. **Plain description.** Say what is now wrong in one line, in terms of behavior: "a gap of exactly the limit is no longer flagged", not "changed >= to >".

## How many

Aim for about one mutant per 15–25 lines of real logic, usually **10–30 per run**. That means at most 2 on any one line, spread across the functions, with more on the code whose failure would hurt most (data loss, wrong timing, silent corruption). If a run's time budget (mutants × baseline seconds ÷ jobs) is too long, cut mutants from arid areas first.

## Triage after the run

Now read the tests. For every survivor, decide one of these and record it in `mutants.json`:
- **Equivalent:** set `"equivalent": true` and `"reason"` to *why no input can tell the two versions apart*. Be strict: if you are unsure, it is a gap.
- **Gap:** set `"gap"` to what a test would have to do to catch it, e.g. "no test passes a gap equal to the limit" or "tests check the count but not the order".

If a survivor sits on a line coverage says never ran, the problem is a missing test, not a weak assertion. Say so in `gap`.
