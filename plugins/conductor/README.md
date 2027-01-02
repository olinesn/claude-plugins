# conductor

Back-end infrastructure for the other plugins. There is nothing to type: it is scripts and file formats that sessions and other plugins call, a skill that a session follows, and a hook that keeps the records current. It holds two things:

- **The ledger:** a backup of what each plugin did and of what it produced, kept in several folders. It is enough to see and run again what was found, with no GitHub and no Claude.
- **The pass:** an attack on one pull request's code, with bugs planted in it, before it is marked ready. `decide.py` says whether a change needs one, the skill `conductor:pass` runs it, and the ledger says which commits it covers.

**The ledger never goes to GitHub.** Nothing of it is committed, pushed, or written to agentops' registry. A folder inside a git working tree is refused each time, a folder that became one later included.

## Install

```
/plugin install conductor@olinesn-tools
```

It needs Python 3.9 and git. A pass also needs the redteam and mutation plugins, architect for its quick review, and fuzz for some changes. Where the agentops plugin has a registry, it imports what every plugin records there.

## Commands

`python3 plugins/conductor/scripts/ledger.py <command>` (`-h` after any of them for its options):

| Command | What it does | Exit code |
|---|---|---|
| `update` | Imports what is new, adds to every copy what it lacks, writes the two files. `--deep` also reads every kept file in full and replaces one that changed | 0, or 1 when something wasn't reached, read or kept |
| `verify` | Says which copy lacks which entries, and which of the files they keep, each checked by its sha256; also damaged lines, and a `LEDGER.md` or `SUMMARY.md` that is behind | 0 only when every copy was reached and has everything |
| `check --repo o/n --pr N --commit C` | Whether a completed pass covers a commit. Waits for no network. Run it in the checkout, to look up what the files are at that commit; the repository can be left out then | 0 only when one does; 1 when none does, with why; 2 when it can't tell, as when this computer's copy can't be read, or has a damaged line that could be a correction |
| `find` | Entries by `--repo`, `--pr`, `--plugin`, `--kind`, `--file`, `--since` and `--until` (days, this computer's own unless `--utc`); `--json` for whole entries | 0, or 1 when something couldn't be read, which it names |
| `pass-open`, `pass-complete` | The two entries of a pass, below | 0 once this computer's copy holds it |
| `pass-lines <id>` | A completed pass's two lines for the pull request's "Checks run" | 0 |
| `add` | Anything else a plugin did | the same |
| `correct <id>` | Says that an entry is wrong: `--void`, or what it should have said | the same |
| `accept-damage <line>` | Says that a damaged line, which no copy can restore, is lost for good, so that `verify` and `check` stop waiting for it | the same |
| `copies`, `add-copy <name> <folder>` | Where the copies are, and when each was last level; one more folder | |

**It keeps itself current.** At the end of a turn, in any session on this computer, a hook starts an `update` in the background when the last one was over half an hour ago. The session doesn't wait for it. Commands that record something update at once.

- **You hear of it when it stops working:** a copy that updates on three different days couldn't bring level (a drive that isn't connected, say) is named in a line at a turn's end, and so are updates started on three different days that never finished; again each week while it lasts. Days without a try don't count. `copies` shows how each one went last.
- **It stays out of** cloud sessions, which have no lasting folder; of sessions whose `AGENTOPS_HOME`, `AGENTOPS_REGISTRY` or `PR_STANDARDS_HOME` is set, since those are tests with made-up events (set `CONDUCTOR_HOME` too if yours isn't one); and of a home folder that is a git working tree.
- **A run's files are kept only when a session hands them over,** to `pass-open`, `pass-complete` or `add`: no other plugin does so yet. And until a second folder is added there is one copy, on this computer.

**A cloud session has no lasting folder:** what is recorded there is gone when it ends, and nothing else keeps it. The command says so. Record such a pass from one of your own computers.

## An entry

One JSON object on one line, always written the same way (its id first, so that a line that was cut off still says whose it was), with a checksum of itself (`sum`). Fields that hold nothing are left out.

| Field | What |
|---|---|
| `id`, `at` | its own id; when it happened, UTC |
| `writer` | the computer that wrote it: a random id from its config, never its name. `registry` for an imported event |
| `plugin`, `kind` | which plugin, and what it did: an agentops event's type, or `hold`, `pass.opened`, `pass.completed`, `correction` |
| `repo`, `pr`, `commit` | `owner/name`, the number, the full commit id |
| `area`, `files` | what it was about, in words; the paths in it |
| `counts`, `verdict`, `severity`, `cost_usd` | what came out |
| `evidence` | the files it keeps: their folder in the ledger, and each one's size and sha256. Or `none`, and why |
| `corrects`, `void`, `note` | the entry this one corrects, `void` when it only says that the other is wrong, and why |
| `recorded` | in a correction that takes another entry's place, when it was made; its `at` stays the day of what it describes |
| `source`, `data` | for an imported event: its file in the registry, and everything it holds |

**Entries are only ever added.** A line that was cut off or changed by hand no longer matches its checksum: it stays, it isn't read as an entry, the entry is added again from another copy, and `verify` names it when no copy has it.

**Corrections:** voiding an entry that took another's place brings the other back; voiding the first of a line takes all of it away. Voiding a void undoes it.

**Imported, and only read:** every event in agentops' registry (`review.*`, `redteam.finding`, `mutation.run`, `fuzz.run`, `loop.*`, `cost.run`, `pr.*`, `compare.run` and any new type), once each, however often and on however many computers. An event that names no repository gets the one its session worked in, from the session's trace. From pr-standards' own log: calls held for a private name or for going to another repository. A pull request held for its description leaves no line in that log, so those aren't here.

## Evidence

What a run produced: a red team's contract, findings, failing tests and verdicts; a mutation or fuzz run's planted bugs, results and report. `--evidence <path>`, with `pass-open`, `pass-complete` or `add`, copies one folder, or several files and folders, into `evidence/` in the ledger, under the entry's id. The entry points at that copy, never at the folder it came from.

- **Copied to every folder the ledger is copied to,** and compared by `verify`. A file that no longer matches is set aside as `<name>.damaged-…` and a good one from another copy takes its place.
- **Tied to its code:** such an entry has to name the repository and the commit, so its tests can be run again from any clone.
- **At most 25 MB and 1,000 files for one entry.** A red team's files are usually well under 1 MB. Past the limit nothing is recorded, and the command says so: give only what the run produced. A file is never cut short. `CONDUCTOR_EVIDENCE_MB` sets another limit.
- **Refused as well:** a folder with a git checkout in it, links, and names that macOS, Windows or a cloud drive can't hold.
- **From imported events:** when an event names its run's folder (`evidence`, `folder` or `kept`, or a comparison's name) and its session ran on this computer, the files are copied in. Otherwise the entry says why it keeps none. Today only `compare.run` events do.

## A pass

An attack on one pull request's code, with bugs planted in it, before it is marked ready. A session runs it by following the skill `conductor:pass`: a small one has one attacker, a full one four and a verifier. The session also reads what each attacker saw break and left out of its report, and has the serious ones judged. The fixes get an attack of their own, and a last quick architect review looks at the whole. It costs up to $20 or $70 at API list prices.

### Does a change need one?

```bash
decide.py --base origin/main --description <the pull request's description, in a file>
```

It needs one when, since it left the base, it touches a file on the repository's list, or adds a program file anywhere outside tests and docs. `decide.py -h` gives the rules in full.

- **The list is `.claude/pass-files.txt`,** one pattern a line, read at the base: a pull request can't take its own file off it. For example:
  ```
  # Files that can be wrong without saying so
  src/copy.py       # moves recordings
  src/timing/*
  ```
- **A repository with no list** gets no pass from this: it says so, and one runs there only when somebody asks.
- **Small** is up to 50 changed lines in listed files and no new program file. Anything else is full, also what git can't count: a file that isn't text, or a submodule that moves to another commit.
- **A reason instead of a pass** is a line in "Checks run": `No pass: a revert of #12`, `No pass: comments only` or `No pass: fixes red-team finding contract-1` for listed files, and `No pass (tools/new.py): can't be silently wrong: it prints a table that a person reads` for a new file, which it has to name. Only the form is checked.
- **Exit code:** 0 when nothing asks for a pass now, 1 when one is needed, 2 when it can't tell, which is never "not needed".

### Small changes can wait for the release

Where users only get what is in a release, many small changes to one area can share one attack before it. The list says so, in comment lines of exactly these forms:

```
# at once: new program files in src/
# at once: more than 150 changed lines
# size: small
# area: copies
src/copy.py
# area: timing
src/timing/*
```

| Line | With it | Without it |
|---|---|---|
| `# at once: new program files in <folder>/` (one for each folder) | a new program file elsewhere needs a pass only when a pattern names it | a new program file anywhere needs one |
| `# at once: more than <n> changed lines` | up to so many in files that the list names wait for the release | every change to a listed file needs one |
| `# size: small` | every pass is a small one | small or full, as above |
| `# area: <name>` | what the patterns below it are about, up to the next such line | they are in "other listed files" |

- **Nothing of this changes a list without these lines.** While an `at once` line can't be read, none of them counts; while the folder in one holds no file, a new program file anywhere does. A note names the line or the folder. A comment that starts with "at once", or speaks of "new program files" or "changed lines", is taken for such a line; so is one without its "#", or behind a pattern. A mistake in them means more passes, never fewer.
- **A new settings or data file** that a pattern names counts like a changed one where changed lines can wait, since the release looks at every listed file. In a list without that line, a new file counts only when it is a program.
- **A change that waits** gets a line for its "Checks run", which the command prints: `Attack left for the release: copies`.
- **Before the release:** `decide.py --base origin/main --release v1.2.0`, with the last release's tag, gives each area with a listed file that changed since then, and which of them still need an attack (exit code 1). An area is covered when completed passes lead, one from where another ended, from what each of its files was at that release to what it is now. So a small change merged before or after a large one that had its pass is still a gap. So is what one file became when two changes to it were merged side by side; two changes to different files are judged each by itself.
- **It says what it couldn't count:** a pass on these files that was never completed (finish that one, rather than attack the same again), one whose entry fell, and damaged lines in the ledger. In a shallow clone that lacks the commits between that release and the head, it can't tell which came first, so it never says there that nothing is left (exit code 2).
- **Each such area gets a small pass,** on the pull request that makes the release: `pass-open --release v1.2.0 --area copies`. It covers a file while that is exactly what was attacked, or what its own fixes (the commits given with `--fix`) made of it, one after the other. Whatever else changed the file after the attack, a merge, another commit or an edit in a merge, leaves something else in it, and the command names its area again. Make each fix a commit of its own: a merge given with `--fix` is refused. To attack only what came since, give the commit that was attacked as `--release`.

### What is recorded

```bash
ledger.py pass-open --pr 12 --commit HEAD --base origin/main --size full --attacker inputs --attacker contract --findings verified.json --evidence <the run's folder>
ledger.py pass-complete <id> --final HEAD --fix contract-1=<commit> --fix-attack fixes-verified.json --first 14/18 --after 18/18 --fresh 9/10 --evidence <the planted bugs' folder>
```

- **`pass-open`** when the attack is back, before anything else: the commit attacked, who attacked what, each finding with its severity and verdict (redteam's `verified.json` as it is).
- **`pass-complete`** when it is done: how many attacks the fixes got (`--fix-attack`, once for each), whether an architect's quick review of the final version ran and how many findings it had (`--review final=0`; `--review fixes=3` for one of the fixes; each once, with the findings of all such reviews together), the commit that fixed each finding, the planted-bug scores (the first batch, the same batch after new tests, a fresh batch), the final commit. It is refused while a confirmed S1 or S2 finding has no fix, or one still waits for the owner. A fix is a commit that the final one holds and the attacked one doesn't. Confirmed findings without a fix that are less serious are listed in it as follow-ups. The ledger takes no view on the scores.
- **`--base`** is what the pull request goes into. With it, both entries keep which files the pass answers for (`held`: the listed files the change touches and the program files it adds; every program file it changes, where neither rule holds any), and what each one is. A pass opened with it that fixed something also has to say what an attack on its fixes found (`--fix-attack`), which counts like the first one's findings.
- **`check`** says yes for the final commit, and for any other commit of that pull request at which those files are the same and it holds no others. So the attacked commit is covered when the pass changed none of them, and no longer once a fix did. A merge from the base that leaves them alone changes nothing. A pass on an area before a release says nothing of its pull request's own change, so `check` passes it over. A pass opened without `--base`, or one that answers for no file (the change has none that is listed or a program), covers its final commit alone.
- **A change made after a pass** needs one of its own, on that change: `decide.py --since <a commit the earlier pass covers>` says how large, and `pass-open --since` records it. It counts as long as the earlier one does. Where the pull request had changed a file by then that the later one holds and the earlier one doesn't answer for (the list grew, or the pull request goes into another branch now), `pass-open` refuses it and `check` says no: the whole change needs a pass then.
- **A pass on an area that was recorded wrong:** `correct` with another `area`, `release`, `commit` or `attacked` looks the files up again, so run it in the checkout. When the opening is corrected after the pass was completed, the completed entry needs the same correction: until the two agree the pass isn't counted, and `--release` says why.
- **It answers from what this computer knows:** a pass, or a correction, recorded elsewhere counts once `update` has brought it in. A doubt is a no: an opening that isn't in this copy, two versions of one entry, a voided or corrected entry, a later correction that makes a finding real.

## The copies

`~/.conductor/config.json` lists them. The first command makes it, with a random writer id and this computer's own copy (`~/.conductor/ledger`). `add-copy "cloud drive" "<folder>"` adds a folder; to stop using one, take it out of the file (what it holds stays). Adding the same folder again gives it back a marker that was lost.

- **Merging is a union of lines:** any order, any number of times, gives the same ledger.
- **Two computers meet in a folder they both list,** such as a cloud drive's. In it, each writes a file of its own in `entries/`, so a drive that syncs has nothing to choose between.
- **A copy that can't be reached is skipped** and gets what it lacks the next time. A folder is known by a marker that each computer writes there for itself, so an unmounted drive's empty mount point is never written to. A drive that hangs is given up after 30 seconds, and keeps nobody from recording.

## The two files

Both are made again from the entries at every `update`: `LEDGER.md` in every folder, `SUMMARY.md` in a folder that others share only by a computer that has the list of private names.

- **`LEDGER.md`: the full record, private.** It starts with what it is, how to answer from it and what each column means, so one sentence is enough for any model: "Read LEDGER.md and tell me what was found in `src/copy.py`".
- **`share/SUMMARY.md`: what may be given to another company's model.** Days, repositories, pull requests, plugins, counts, severities, verdicts and file paths. Each value has to be a number, a word from a fixed list, a repository's name or a path inside it: text that somebody wrote, and evidence, never get in. From an event that describes its area in words, a path is taken only when nothing there could be a path outside the repository. It isn't written, and an older one is taken away, when a name from `~/.claude/private-names.txt` is in it; a computer where that file doesn't exist can't check, so it writes one only in its own folder, and never in one that others share. **A summary is checked against the list of the computer that wrote it last, whatever that list holds:** give every computer that uses a shared folder the same list, and don't make an empty one to turn writing on unless there is nothing to hide. **Share the `share` folder, never the one above it.**

A file that would pass 150,000 characters is split by year, then month, and `LEDGER.md` then holds the newest rows and a list of the parts.

## Tests

```bash
python3 plugins/conductor/scripts/test_ledger.py
python3 plugins/conductor/scripts/test_ledger_faults.py   # the faults its red team found before the first release
python3 plugins/conductor/scripts/test_pass.py            # deciding, coverage and the skill's commands
python3 -m pytest -q -p no:cacheprovider tests/test_conductor_properties.py tests/test_conductor_pass_properties.py tests/test_conductor_release_properties.py   # needs pytest and hypothesis
```

The first two run this repository's agentops and pr-standards for real, against a throwaway registry with a local remote. If you change how an event is read (`event_entry` in `importer.py`), raise `MAPPING`: a test holds the lines the present version gives.
