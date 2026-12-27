# conductor

Back-end infrastructure for the other plugins. There is nothing to type and no hook: it is scripts and file formats that sessions and other plugins call. This version holds one thing, the **ledger**: a record of what each plugin did, kept in several places, that can still be read when the session, its scratch folder and the tools that wrote it are gone.

It doesn't decide which checks a change needs. That part comes later.

## Install

```
/plugin install conductor@olinesn-tools
```

It needs Python 3.9 and git. With the agentops plugin and its registry it imports what every plugin records there, and keeps a copy on GitHub; without them, the other copies go on.

## Commands

`python3 plugins/conductor/scripts/ledger.py <command>` (`-h` after any of them for its options):

| Command | What it does | Exit code |
|---|---|---|
| `update` | Imports what is new, adds to every copy what it lacks, writes the two files | 0, or 1 when something wasn't reached or isn't level |
| `verify` | Says which copy lacks which entries. For the registry it asks GitHub, not this computer's clone | 0 only when every copy was reached and has every entry |
| `check --repo o/n --pr N --commit C` | Whether a completed pass covers a commit. Reads this computer's copy and the registry's clone, and waits for no network. The repository can be left out inside a checkout | 0 only when one does; 1 when none does, with why; 2 when it can't tell |
| `find` | Entries by `--repo`, `--pr`, `--plugin`, `--kind`, `--file`, `--since` and `--until` (days, this computer's own unless `--utc`); `--json` for whole entries | 0 |
| `pass-open`, `pass-complete` | The two entries of a pass, below | 0 once this computer's copy holds it |
| `add` | Anything else a plugin did | the same |
| `correct <id>` | Says that an entry is wrong: `--void`, or what it should have said | the same |
| `copies`, `add-copy <name> <folder>` | Where the copies are; one more folder | |

**What keeps it current:** the commands themselves. `check` and `find` read new events from the registry's clone as they are asked, and every command that records something runs `update` afterwards. Between those, nothing runs by itself, so a cloud-drive copy is as new as the last `update`.

## An entry

One JSON object on one line, always written the same way, with a checksum of itself (`sum`). Fields that hold nothing are left out.

| Field | What |
|---|---|
| `id`, `at` | its own id; when it happened, UTC |
| `writer` | the computer that wrote it: a random id from its config, never its name. `registry` for an imported event |
| `plugin`, `kind` | which plugin, and what it did: an agentops event's type, or `hold`, `pass.opened`, `pass.completed`, `correction` |
| `repo`, `pr`, `commit` | `owner/name`, the number, the full commit id |
| `area`, `files` | what it was about, in words; the paths in it |
| `counts`, `verdict`, `severity`, `cost_usd` | what came out |
| `evidence`, `session`, `note` | where the full evidence is |
| `corrects`, `void` | the entry this one corrects; `void` when it only says that the other is wrong |
| `data` | an imported event's own data, whole |

**Entries are only ever added.** A line that was cut off or changed by hand no longer matches its checksum: it stays, it isn't read as an entry, the entry is added again from another copy, and `verify` names it when no copy has it.

**Imported:** every event in agentops' registry (`review.*`, `redteam.finding`, `mutation.run`, `fuzz.run`, `loop.*`, `cost.run`, `pr.*`, `compare.run` and any new type), once each, however often and on however many computers: an entry comes from its event alone, so it is the same line everywhere. An event that names no repository gets the one its session worked in, from the session's trace. From pr-standards' own log: calls held for a private name or for going to another repository. A pull request held for its description leaves no line in that log, so those aren't here.

## A pass

An attack on one pull request's code, with bugs planted in it, before it is marked ready.

```bash
ledger.py pass-open --pr 12 --commit HEAD --size full --attacker inputs --attacker contract --findings verified.json
ledger.py pass-complete <id> --final HEAD --fix contract-1=<commit> --first 14/18 --after 18/18 --fresh 9/10
```

- **`pass-open`** when the attack is back, before anything else: the commit attacked, who attacked what, each finding with its severity and verdict (redteam's `verified.json` as it is).
- **`pass-complete`** when it is done: the commit that fixed each finding, the planted-bug scores (the first batch, the same batch after new tests, a fresh batch), the final commit. It is refused while a confirmed S1 or S2 finding has no fix, or one still waits for the owner. Confirmed findings without a fix that are less serious are listed in it as follow-ups. The ledger takes no view on the scores.
- **`check`** says yes for the commit attacked, a commit listed as a fix, and the final commit, of that repository and pull request, and no other. It answers from what this computer knows: a pass, or a correction, recorded elsewhere counts once `update` has brought it in. A doubt is a no: an opening that isn't in this copy, two versions of one entry, a voided or corrected entry, a later correction that makes a finding real.

## The copies

`~/.conductor/config.json` lists them. The first command makes it, with a random writer id, this computer's own copy (`~/.conductor/ledger`) and the registry. `add-copy "cloud drive" "<folder>"` adds a folder; to stop using one, take it out of the file (its entries stay where they are).

- **Merging is a union of lines:** any order, any number of times, gives the same ledger.
- **A folder** has a file in `entries/` for each computer that writes there, so two computers never write the same file and a drive that syncs has nothing to choose between.
- **The registry** is reached only through agentops' own commands. An entry of the ledger's own goes in as an event (`ledger.entry`), a new file that nothing else writes, and `agentops sync` pushes it with the rest. Events that are already there aren't written again.
- **A copy that can't be reached is skipped** and gets what it lacks the next time. A folder is known by a marker file, so an unmounted drive's empty mount point is never written to.

## The two files

Both are made again from the entries at every `update`, in every folder.

- **`LEDGER.md`: the full record, private.** It starts with what it is, how to answer from it and what each column means, so one sentence is enough for any model: "Read LEDGER.md and tell me what was found in `src/copy.py`".
- **`share/SUMMARY.md`: what may be given to another company's model.** Days, repositories, pull requests, plugins, counts, severities, verdicts and file paths. Each value has to be a number, a word from a fixed list, a repository's name or a path inside it: text that somebody wrote never gets in. It isn't written, and an older one is taken away, when a name from `~/.claude/private-names.txt` is in it; where that file doesn't exist, names aren't checked. **Share the `share` folder, never the one above it.**

A file that would pass 150,000 characters is split by year, then month, and `LEDGER.md` then holds the newest rows and a list of the parts.

## Tests

```bash
python3 plugins/conductor/scripts/test_ledger.py
python3 -m pytest -q -p no:cacheprovider tests/test_conductor_properties.py   # needs pytest and hypothesis
```

The first runs this repository's agentops and pr-standards for real, against a throwaway registry with a local remote. If you change how an event is read (`event_entry` in `importer.py`), raise `MAPPING`: a test holds the lines the present version gives.
