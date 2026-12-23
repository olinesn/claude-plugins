# Writing properties

A property is a rule the code must keep for **every** input of a kind, not just one example. Hypothesis generates the inputs, looks for one that breaks the rule, and shrinks it to the smallest input that still does. The work you do is choosing rules worth checking, and generators that produce inputs like the ones the code really meets.

## Independence

Write the properties from the code's **promises**: its docstrings, its docs, what its callers rely on, and the repo's contract if a red team wrote one. Don't take them from its current behavior. A property copied from what the code does today can only pass, so it finds nothing.

## What to target

In this order:
1. **Readers of outside data:** config files, CSV and JSON written by other programs, file names and paths, anything a person or another tool produced.
2. **Round-trips:** anything written and read back, such as `save` then `load`, `encode` then `decode`, or a header rewritten in place.
3. **Objects whose result depends on the calls before:** save, restore, change and restore again; a cache; undo; a file appended to and reopened. Test these with a state machine ("Stateful tests" below).
4. **Numeric code with invariants:** alignment, timing, counting, geometry.
5. **Code with a simpler reference:** a fast path that a slow, obviously correct version can check.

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
| **Stateful** | After any series of calls, the object agrees with a simple model of it | after save, restore, change and restore again, the settings equal a plain dict's ("Stateful tests" below) |

Each property is a test function named after the rule: `test_frame_times_read_back_as_written`.

**A property that checks for hangs** ("returns within 10 s") needs a time limit it can enforce, and Hypothesis's shrinking makes that hard. Run the code in a thread with `join(10)`, and a loop that never ends leaves the thread running: Python can't stop a thread. When Hypothesis then shrinks the input, it replays the failure many times. Each replay of an input that still hangs waits out the limit and leaves one more thread spinning. That goes on for up to Hypothesis's 5-minute shrinking cap on each failing test, which can use up much of a CI job's time limit. Do one of two things:
- **Turn shrinking off on that test alone:** `@settings(phases=set(Phase) - {Phase.shrink})` above the `@given`. The failure it reports is the first one found, not the smallest: shorten it by hand before pinning it.
- **Run the code in a subprocess** with `subprocess.run(..., timeout=10)`. A subprocess can be killed, so shrinking works, but each example pays for starting a process.

In claude-plugins, answer_check's properties did the first (`NO_SHRINK` in `tests/test_answer_check_properties.py`), for the two tests that call the hook under a 10 s limit.

## Stateful tests: when a series of steps matters

Some bugs only show after a series of calls, each of which is right on its own. A property of one input can't reach them: `load(save(x)) == x` holds, and still the second restore after a change brings the change back. For those, Hypothesis runs a **state machine**: a random series of steps against the real object, checked after every step against a **model**, a plain dict, list or number that does the same thing in an obviously right way. On a failure it shrinks the series to the shortest that still fails, and prints it as code.

Use one when the code keeps state between calls and promises something about any order of them: settings with saved snapshots, a cache, undo and redo, a queue, a file written in parts and reopened. Keep single-input properties for functions whose result depends only on their arguments. The pieces, all in `hypothesis.stateful`:
- **`@initialize()`**: runs once at the start of each series. Make the object, its temp folder and the model here.
- **`@rule(...)`**: one step, its arguments drawn from strategies. `@rule(target=saved)` puts what the step returns into the `Bundle` `saved`, and `@rule(name=saved)` draws one of those values for a later step.
- **`@precondition(lambda self: ...)`**: the step only runs while the condition holds, e.g. while there is a key to remove.
- **`@invariant()`**: checked after every step. Compare the object with the model here.
- **`teardown(self)`**: runs after each series. Delete what `@initialize` made.

Example: settings with snapshots saved as JSON files in a folder (`set`, `remove`, `save` returns the snapshot's name, `restore(name)`, `as_dict`):
```python
import shutil, tempfile
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, initialize, invariant, precondition, rule

KEYS = st.sampled_from(["fps", "exposure", "gain", "pixel format"])
VALUES = st.integers(-5, 5) | st.text(max_size=5)

class SettingsMachine(RuleBasedStateMachine):
    saved = Bundle("saved")  # the names save() returned, for restore() to draw from

    @initialize()
    def start(self):
        self.folder = tempfile.mkdtemp()  # a new folder for every series: no files left from the last one
        self.settings = Settings(self.folder)
        self.model, self.snapshots = {}, {}  # the model: a plain dict, and a copy of it for each save

    @rule(key=KEYS, value=VALUES)
    def change(self, key, value):
        self.settings.set(key, value)
        self.model[key] = value

    @precondition(lambda self: self.model)  # only when there is a key to remove
    @rule(data=st.data())
    def remove(self, data):
        key = data.draw(st.sampled_from(sorted(self.model)))
        self.settings.remove(key)
        del self.model[key]

    @rule(target=saved)
    def save(self):
        name = self.settings.save()
        self.snapshots[name] = dict(self.model)
        return name

    @rule(name=saved)
    def restore(self, name):
        self.settings.restore(name)
        self.model = dict(self.snapshots[name])

    @invariant()
    def same_as_the_model(self):
        assert self.settings.as_dict() == self.model

    def teardown(self):
        shutil.rmtree(self.folder, ignore_errors=True)

TestSettings = SettingsMachine.TestCase  # pytest runs the machine as this test
```
Against a `restore` that keeps each snapshot it reads and hands out that same dict, the `ci` profile fails within 2 seconds and prints:
```
state = SettingsMachine()
state.start()
saved_0 = state.save()
state.restore(name=saved_0)
state.change(key='fps', value=0)
state.restore(name=saved_0)
state.teardown()
```
(with a `state.same_as_the_model()` after each step, left out here). The change after the first restore went into the kept snapshot, so restoring again brought it back: save, restore, change and restore again. Hypothesis 6.141.1 prints a variant with `remove` as the change.

**The two profiles.** The machine's test takes the profile that's loaded when the test file is imported: under `ci`, 100 series, derandomized; under `explore`, 5000. Each series runs up to `stateful_step_count` steps (50 by default). To change a setting for one machine, build on its own settings, which keep the profile's: `TestSettings.settings = settings(TestSettings.settings, stateful_step_count=20)`. A fresh `settings(max_examples=50, ...)` would fix 50 series under `explore` too, and bring back the health checks the machine's test turns off. The example above takes about 1 s under `ci`, and 45–60 s per `explore` round at 50 steps or 27 s at 20 (Python 3.13, Hypothesis 6.170.24; on 3.9 with 6.141.1: 2 s, 85–100 s and 54 s).

**Pin a failing series as a plain test.** A state machine takes no `@example`, and Hypothesis's database doesn't count. So write the printed steps as an ordinary test of the real object, with the invariant as an assertion at the end. A `Draw 1: 'fps'` line above a step is a value that step drew with `st.data()`.
```python
def test_a_change_after_a_restore_leaves_the_snapshot_alone(tmp_path):
    s = Settings(str(tmp_path))
    name = s.save()
    s.restore(name)
    s.set("fps", 0)
    s.restore(name)
    assert s.as_dict() == {}
```
It fails before the fix and passes after. Until the fix lands, mark it `xfail` as `SKILL.md`'s triage step says.

**Pitfalls:**
- **State leaking between series.** Each series gets a new machine, but not a new folder unless the machine makes one. Make temp folders, files and objects in `@initialize` and delete them in `teardown`. A folder made once, at import, as a class attribute or by a pytest fixture such as `tmp_path` (one per test, however many series it runs), keeps files from earlier series: a failure can then depend on a series that isn't in the printed steps, and the steps won't reproduce it. Module-level caches and singletons leak the same way: reset them in `@initialize`.
- **Slow steps.** A machine runs up to 100 × 50 steps under `ci` and 5000 × 50 under `explore`. Keep files small and in a temp folder, lower `stateful_step_count` as above, and keep invariants cheap, since they run after every step: check the cheap thing there and the expensive one in a rule.
- **A model as complex as the code.** Then it shares the code's bugs. A dict, a list, a counter: if the model needs its own tests, it's too clever.

## Generators that find real bugs

Hypothesis's defaults find little in real code. Build inputs that look like the real thing, then widen them toward the edges:
- **Names and paths:** real recordings live in folders like `M12 [ChR2]`, `day 1 (pilot)`, `Ratón_03`. Include brackets and other glob characters (`[ ] * ?`), spaces, unicode, a backslash on Linux and macOS, leading dots, very long names, and names that differ only in case. Build paths from such names; don't use `text()` alone. Put a name with glob characters beside names its pattern matches (`rig*2` beside `rigx2`, `day ?` beside `day 2`): alone, it can only show that nothing is found, never that another recording's files are taken in.
- **Numbers:** zero, one, negatives, the type's limits, NaN, infinities, `-0.0`, values just either side of every threshold the code compares against.
- **Collections:** empty, one element, duplicates, unsorted, very long.
- **Arrays:** zero rows, one row, NaN rows, the wrong dtype or shape where a caller could pass one.
- **Files:** empty, truncated, written by another tool, with extra or missing columns, with a byte-order mark.
- **Shell commands:** wrap the core in the shapes real commands take (`&&`, `;`, a pipe into `tail`, `sh -c "…"`, `$( )`, a here-document, a trailing `# comment`). **Whatever follows a here-document or a comment starts on a new line.** A here-document ends only at a line that holds nothing but its delimiter, and a comment runs to the end of its line. A shape that joins with `; ` or `&&`, or closes a `)` on the same line, puts the next piece inside the here-document or the comment, and the result is a command Bash can't even read. A property then fails on an input no one could run. Check whether the inner command ends in either, and join with a newline when it does. answer_check's properties hit this when `)` and `; fi` landed on a here-document's last line: the hook holds a command it can't read, on purpose, so the "never holds a mere mention" property failed on a wrong input.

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
A pinned input that only exists on some systems, such as a name with a backslash, gets a guard where it can't be built, with a comment saying why. In a test marked `xfail(strict=True)` the guard calls `pytest.skip()`: returning early would pass, and strict turns that pass into a red CI. Anywhere else it returns early, since in a property `pytest.skip()` skips every other input too.

Use `@composite` or `builds()` to assemble realistic objects, and `assume()` only for rare exclusions. A filter that throws away most inputs makes Hypothesis fail its own health check.

## Two profiles: never flaky in CI

The repo's `conftest.py` registers two profiles (see `SKILL.md` for the code):
- **`ci`, the default:** `derandomize=True` (the same inputs every run, so a required check can't go red at random), `deadline=None` (slow runners don't fail examples), `database=None`, and a small `max_examples`.
- **`explore`, on request only:** random inputs and thousands of examples per property. It sets `derandomize=False` outright: wherever a CI variable such as `CI` or `GITHUB_ACTIONS` is set, Hypothesis derandomizes every profile that doesn't say, so each round would try the same inputs whatever its seed.

A third, `mutation`, is `ci` without shrinking, only for judging planted bugs (`SKILL.md` step 3): the same inputs, so the same verdicts, sooner.

**Every failure `explore` finds is kept by pinning it**, as an `@example(...)` above the property, so `ci` checks it on every run from then on. Hypothesis's local database doesn't count: CI runners and cloud sessions start empty.

## Triage: bug, or wrong property?

For each failure, Hypothesis prints the smallest input that breaks the property. Then decide:
- **A real bug:** the code breaks a promise for an input that real use can produce. Keep the property, pin the example, and hand the bug to the fixer.
- **A wrong property:** the rule was stronger than the code promises. Fix the property and say why, for example "`load` is documented to drop trailing NaN rows". Never weaken a property just to make a failure go away.
- **An unrealistic input:** narrow the generator, and say in a comment why that input can't occur.

When unsure, it's a bug: say so, and let the verifier decide.
