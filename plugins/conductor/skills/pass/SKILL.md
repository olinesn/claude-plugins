---
name: pass
description: The check a pull request gets before it is marked ready when its code can be wrong without saying so - it judges, it times, or it moves or removes recorded data. Attackers try to break what the change promises, bugs are planted to see whether its tests notice, the serious faults are fixed in the same pull request, and the ledger keeps the result. A session starts it by itself, with nothing for the user to type - before marking any pull request ready, in a repository that has a list in .claude/pass-files.txt, when the change touches a listed file, adds a new program file or makes a release. Its first step says whether one is needed and how large. In a repository with no list, only when somebody asks for a pass.
---

# A pass

You run this on your own pull request once its code is written, its tests pass and it is open as a draft, before it is marked ready. You coordinate; helpers attack, verify and plant, because you wrote the code and would look where you already looked. Post one short line as each step starts.

`<decide.py>` below is `${CLAUDE_SKILL_DIR}/../../scripts/decide.py`, and `<ledger.py>` is `${CLAUDE_SKILL_DIR}/../../scripts/ledger.py`: write the paths out in every command. On Windows, `python` for `python3`.

**The order matters:** attack, record, fix, review and attack the fixes, plant bugs, review the whole. Bugs planted before the last fix would test code that is gone.

## 1. Is one needed, and how large

Commit everything. Save the pull request's description to a file (`gh pr view <n> --json body --jq .body > <out>/body.md`), `git fetch origin`, then:

```bash
python3 <decide.py> --base origin/<the branch it goes into> --description <out>/body.md
```

- **Exit 0:** no pass. Say in one line what it said, and stop here. That includes a repository with no list, unless somebody asked for a pass: then take the files and the size it gives for "if one is asked for".
  - **When it says that the change waits for the release,** put the line it prints in "Checks run", as it is.
  - **When this pull request makes a release,** go on with "Before a release" below all the same.
- **Exit 1:** it gives the size, small or full, and the files it is about: the **held files** below.
- **Exit 2:** it can't tell. Fix what it names. Never take it for "not needed".

**A reason instead of a pass** goes in "Checks run", on a line of its own: `No pass: a revert of #12`, `No pass: comments only`, or `No pass: fixes red-team finding contract-1` for listed files; `No pass (tools/new.py): can't be silently wrong: <why>` for a new file. Give one only when it is true: the script checks its form, and the reviewer whether it holds. A small or careful change is not a reason.

**When this pull request had a pass before,** and changed since: `python3 <ledger.py> check --pr <n> --commit HEAD` says whether that one still covers it. If not, add `--since <the final commit of that pass>` to `decide.py`, attack only that change, and give `pass-open` the same `--since`. When `check` names a file that `decide.py --since` doesn't, or the list has grown since that pass, or the pull request goes into another branch now, there can be a file that no pass attacked: leave `--since` out of both, and attack the whole change.

## 2. Set up

- **`<out>`:** a scratch folder outside the repository. In it `run/findings`, `run/repro`, `planted`, `wt`, `tmp`. What is in `run` and `planted` is kept in the ledger, so nothing else goes there.
- **Tools:** `python3 ${CLAUDE_SKILL_DIR}/scripts/find_tools.py` prints where the other plugins' tools are. If it exits 1, or you have no agent type `redteam:red-team`, say what is missing and stop: the pull request stays a draft.
- **The limit:** $20 for a small pass and $70 for a full one, at API list prices, your own turns included. `python3 <agentops.py> budget start --limit <20 or 70> --for pass`. **If it says that a limit is open already, leave that one as it is:** don't stop, raise or replace it. Say so, write down what `budget` says is spent now, and keep to your own figure from there. Look at `budget` before each step. At your figure, stop: say what was found and what is left, to whoever asked for the work. The ledger entry stays open and the pull request a draft.
- **The change:** `git diff $(git merge-base origin/<base> HEAD) HEAD -- . ':(exclude)<tests and docs>' > <out>/run/change.patch` (from the earlier pass's final commit instead, with `--since`).
- **The attacked commit** is HEAD now. Each helper that runs code gets its own worktree at it: `git worktree add --detach <out>/wt/<name> HEAD`. Where a sandbox keeps git from adding one, a clone does as well: `git clone -q --no-hardlinks . <out>/wt/<name>`.
- **The computer's own rules,** such as a lock for test runs, hold for the helpers too: put them in their briefs.

## 3. Attack

**Start every helper with `run_in_background: false`,** those that work side by side in one message, and give each the model and effort named here. If one comes back as started in the background all the same, wait for its report: do nothing else on the pass until it is there.

### Small: one attacker, all four lenses

Agent `redteam:red-team`, model `opus`, effort `high`:

```
Worktree: <out>/wt/all
Target: what one pull request changed: "<its title>". Its program code is in <out>/run/change.patch. Attack the functions it added or changed, and how the rest of the program uses them.
Contract: <out>/run/contract.md
Lens: all four, one after another: inputs, environment, lifecycle, contract. You are the only attacker, so give each of them a real try before you go deeper into one.
Out: <out>/run
Repro: <out>/run/repro/all
TMPDIR: <out>/tmp/all
Test command: <command>
Budget: 5 findings
The contract doesn't exist yet. Before anything else, read the target, its docstrings, and the docs and CLAUDE.md where they speak of it, and write it: the promises the change makes, numbered C1, C2 and so on, each with its source (file:line, or a doc); the entry points real use goes through; and what is out of scope. Take most care with promises about data: what is written, kept, deleted, timed, graded and reported.
- A test you hand over must run by itself from a clean checkout, placed in <test folder>. It finds the code from its own place in the repository, never by this worktree's path.
- Other work is running on this computer: take free ports, and stop only processes you started. <the computer's rules>
- Report as findings only what could plausibly happen in real use. List every other break you saw in your summary, one line each, with how serious it would be.
- In a finding's id, use the lens you found it with. Write all of them to <out>/run/findings/all.json.
- End your summary with the list of promises and which lens tried each, or "none".
```

### Full: the promises, four attackers side by side, and fuzzing where it applies

1. **The promises,** by a helper who didn't write the code: agent `general-purpose`, `opus`, `high`. Give it the Target line and the contract paragraph above, and: "Write that one file and nothing else. Say nothing in it of where you think a bug is."
2. **Four `redteam:red-team` agents in one message,** `opus`, `high`, one each for `inputs`, `environment`, `lifecycle` and `contract`: the brief above with its own worktree, `Repro:` and `TMPDIR:`, `Lens: <lens>`, no contract paragraph, findings in `<out>/run/findings/<lens>.json`, and two more lines:
   ```
   Claims: python3 "<claims.py>" "<out>/claims"
   - Last, plant about 5 bugs in the functions the change adds or touches, for its tests to notice: follow <mutants.md>, and write them to <out>/planted/<lens>.json. Change no file in your worktree for it.
   ```
3. **Fuzzing, when the change reads a file format or does arithmetic on times:** in the same message, agent `general-purpose`, `opus`, `high`: "Use the skill `fuzz:run` on <the functions>. Nobody is there to answer. Do its steps 1 to 5 only, in <out>/wt/fuzz: open no pull request, start no verifier or fixer, change no program code, record nothing. Its <out> is <out>/tmp/fuzz. Explore for 5 minutes. Spend at most about $8. Write each real bug to <out>/run/findings/fuzz.json as your skill says, each with a plain test that fails because of it, in <out>/run/repro/fuzz/<id>/." The properties it leaves go into this pull request.

## 4. Verify, save, and open the entry: at once

**First read what each attacker left out.** Most attackers fill their budget. Go through each summary and the claims list for every break an attacker saw happen and did not report. Send on to the verifier each one that would be S1 or S2 if true and that no finding covers: write it to `<out>/run/findings/left-out.json` in the findings' format, with the script that showed it. The attacker may have kept it, or left it in its temp folder; if there is none, write the test from its account, and if you can't make it fail, list it as not reproduced. "Over budget", "another promise allows it" and "something else should catch it" are not reasons to hold it back: the verifier decides. List the others in the final report, one line each.

- **Read the whole closing summary.** It isn't always the attacker's last message: one that a command of its own wakes once more ends on a few lines about that. If those are all you got, ask that attacker for its summary again (SendMessage).
- **The id** of each is `<lens>-left-out-<n>`, with the lens it was found with. The ledger refuses two findings with one id.
- **The script** of each goes in a folder of its own, `<out>/run/repro/left-out/<n>/`. Temp folders aren't kept.
- **A break that the attacker calls unlikely** is one of these too: if it would be S1 or S2, the verifier says whether it can happen.

Results that wait in a scratch folder get lost. So do these three next, before anything else, also when nothing was found:

1. **Verdicts,** in `<out>/run/verified.json`, one entry for each finding (`id`, `title`, `verdict`, `severity`, `root_cause`, `reason`, `repro`, `run`), or `[]`.
   - **Full:** one `redteam:verifier`, `opus`, effort `xhigh`, on a fresh worktree: `Clean worktree:`, `Contract:`, `Findings:`, `Test command:`, and `Write: <out>/run/verified.json`.
   - **Small:** the same agent, only for the findings rated S1 or S2, every one in `left-out.json` and any you don't believe. Run the others' tests yourself on a clean worktree: it fails as described, `confirmed`; else `rejected`. Never reject a serious one yourself.
2. **Which attacker tried each promise,** from their summaries, in `<out>/run/promises.md`. "None" for a promise nobody tried: try it now, or say so in the report.
3. **The entry:**
   ```bash
   python3 <ledger.py> pass-open --pr <n> --commit <attacked commit> --base origin/<base> --size <small|full> --attacker <lens>:opus … \
     --findings <out>/run/verified.json --area "<what was attacked>" --evidence <out>/run
   ```
   `--attacker all:opus` for the one attacker of a small pass; one `--attacker` each otherwise. It prints the pass's id. With `--base` it keeps what each held file is, which is how it tells later which commits are covered.

## 5. Fix what is serious, here

- **S1 and S2, confirmed:** fix each in this pull request, in a commit of its own, with a test that fails before the fix and passes after it. The attacker's test is a start.
- **S3 and S4, confirmed:** don't fix them here. List them in the pull request, for a follow-up. On a public repository, say what they are about, not how to trigger them.
- **`needs-human`:** ask the user once, and put the question at the top of the pull request's description too. While a serious one waits, the pull request stays a draft and the entry open. With the answer, `python3 <ledger.py> correct <id> --set-file <json with the whole "findings" list> --note "<the answer>"`.

## 6. Review the fixes, then attack them, once

**Only when step 5 fixed something.**

1. **Review them:** `/architect:review quick` with this focus: "the commits <commits>, which fix what an attack found (<out>/run/verified.json). Only this: can the same fault still happen by another route, or did a fix move it somewhere else?" Fix what is clearly right, with a test. Write its other points to `<out>/run/review.md`, one line each.
2. **Attack them.** One `redteam:red-team`, `opus`, `high`, with step 3's small brief, except:

   ```
   Target: the commits that fixed what an attack found: <commits>. Their diff is <out>/run/fixes.patch. Attack those fixes and nothing else: whether each mends its fault for every input, and what each one broke.
   Known: <out>/run/verified.json
   - When your own search is done, and not before, read <out>/run/review.md: a reviewer's doubts about these fixes. Look there too.
   ```

   Its worktree is at HEAD as it is now; its ids begin with `fixes-`; its findings go to `<out>/run/findings/fixes.json`. The contract is there already. Read what it left out, as in step 4, but into `<out>/run/findings/fixes-left-out.json`, with ids `fixes-left-out-<n>` and scripts in `<out>/run/repro/fixes-left-out/<n>/`. Give verdicts as in step 4, in `<out>/run/fixes-verified.json` (`[]` when it found nothing).
3. **Handle what it found as in step 5. One round:** what these last fixes need is a test each, not another attack.

## 7. Plant bugs

`<mutate.py>` applies one bug at a time to copies of the repository and runs the tests. Its guide for writing bugs is `<mutants.md>`.

1. **First batch.** Make a copy without tests, `git worktree add --detach <out>/wt/blind HEAD`, and delete its test files. Agent `general-purpose`, `opus`, `high`:
   ```
   Plant bugs, to find out later whether the tests notice them. You are not shown the tests: they were taken out of this copy on purpose, so don't look for them.
   The code: <out>/wt/blind. Plant them in the functions that this diff adds or touches: <out>/run/change.patch, and the fixes in <out>/run/fixes.patch.
   Follow <mutants.md>; its part about triage isn't yours. Write 10 bugs to <out>/planted/<first|fresh>.json: a list of {"id", "file", "line", "operator", "description", "find", "replace", "input"}. "input" is one input or situation whose result changes: if you can't name one, choose another bug.
   Check with a script that every "find" applies and every changed file still parses. Leave the code itself unchanged. Judge by the code alone.
   ```
   In a full pass the attackers' bugs join this batch, each id with its lens in front; leave out one whose `find` is gone since the fixes.
2. **Run it** in a clean worktree, never your own checkout: `git worktree add --detach <out>/wt/tests HEAD`, then `mutate.py baseline --root <out>/wt/tests --target <the held file with most bugs> --tests "<the tests of the held files>" --out <out>/tmp/first --jobs <n> --rounds 2`, then `mutate.py run --out <out>/tmp/first --mutants <out>/planted/first.json`. Copy its `results.json` to `<out>/planted/first-results.json` at once: the first score is read from there. A baseline that isn't ready is repaired first.
3. **Each bug the tests missed** gets a test that catches it, or a written reason why no input can tell the difference (`"equivalent": true` and `"reason"` in the file). In doubt, it is a gap. The test checks what the code promises, not the changed line. A new test that fails on the real code has found a fault: see below.
4. **Run the missed ones again** with the new tests, until every bug is caught or shown to change nothing: copy each changed test file into `<out>/wt/tests` first, since `--sync` takes it from there, then `mutate.py run --out <out>/tmp/first --mutants <out>/planted/first.json --only <ids> --sync <test files>`. Commit the tests.
5. **The fresh batch, once.** A new helper, the same brief, `fresh.json`, and one line more: "These were planted before. Yours must be other mistakes, not the same line changed another way:" with each one's line and description. A new baseline first, `--out <out>/tmp/fresh`, in `<out>/wt/tests` moved to HEAD (`git -C <out>/wt/tests checkout --detach -f <HEAD's id>`), so that it has the new tests. Run the batch once. **That first score is the honest one, and it is what you report.** Then items 3 and 4 of this list for what it missed. No score keeps the pull request a draft.

**A score** is bugs caught out of those that change something: the ones shown to change nothing, and the ones that didn't apply, are left out of both numbers.

**A fault that planting bugs brought to light** gets into the record like the attackers' ones: a severity, an id such as `planted-1`, and `python3 <ledger.py> correct <id> --set-file <json with the whole "findings" list, this one added> --note "found by planting bugs"`. Then step 5 says what to do with it. If you fix it here, attack that fix as step 6 says when step 6 hasn't run in this pass; when it has, don't start another round: say in the report and under the two lines that this fix wasn't attacked.

**When a held file changes after a batch ran,** run the bugs of both batches again on the new code. Plant no new ones, and the fresh batch's first score stays the one you report.

Keep each batch's `results.json` and `report.md` in `<out>/planted/`, not its copies of the repository.

## 8. Complete it

1. **Commit, run the project's tests, and bring the pull request's description up to date.**
2. **Review the whole:** `/architect:review quick` with this focus: "pull request <n> as it is now. Only this: does its description match the code, and did anything change after the last attack, at <commit>, that nobody looked at?" Answer every finding. What you change in a held file now is under "When a held file changes" in step 7.
3. **Record it:**

```bash
python3 <ledger.py> pass-complete <id> --final HEAD --fix <finding>=<commit> … --fix-attack <out>/run/fixes-verified.json \
  --review fixes=<how many findings it had> --review final=<how many> \
  --first <c>/<n> --after <c>/<n> --fresh <c>/<n> --cost <dollars, from budget> --evidence <out>/planted --evidence <out>/run
python3 <ledger.py> check --pr <n> --commit HEAD
python3 <ledger.py> pass-lines <id>
```

- `--fix` and `--fix-attack` only when something was fixed (`--fix-attack` once for each attack on the fixes, should somebody have asked for another); `--after` only when the first batch missed something; `--review` only for one that ran.
- **`check` has to say "covered".** If it doesn't, it says why: the pull request isn't ready.
- **`pass-lines` prints the two lines for "Checks run",** `Red team (…)` and `Planted bugs (…)`. Put them there as they are. Add after the second what became of the bugs the fresh batch missed.

Push. The pass is done; whatever else the repository asks for before a pull request is ready still holds.

## 9. Report, and clean up

- Tell the user: what was found and fixed here; what is listed for a follow-up, and the pull request that will carry it; the left-out faults that you didn't send on, one line each; promises nobody tried; the two scores; the cost.
- `python3 <agentops.py> budget stop`, only if step 2 opened the limit.
- If agentops has a registry on this computer (`~/.agentops/config.json`), record one `redteam.finding` for each finding and one `mutation.run`, as those plugins' skills say under "Record the outcome".
- Remove the worktrees: `git worktree remove --force <out>/wt/<name>`, each by its path.

**If you come back to a pass that stopped,** `python3 <ledger.py> find --pr <n> --kind pass.opened` names it, and its folder in the ledger holds everything `<out>/run` did. Go on from the first step that isn't done.

## Before a release

Where the list leaves small changes for the release, they are attacked before the version's own pull request is ready:

```bash
python3 <decide.py> --base origin/<the branch it goes into> --release <the last release's tag>
```

Exit 0: nothing is left. Exit 1: each area it calls "needed" gets a small pass of its own, steps 2 to 9, on this pull request. Their attackers work side by side. What differs:

- **The change** is `git diff <tag> HEAD -- <the area's files>`, and the target "what changed in <area> since <tag>".
- **`pass-open`** also gets `--release <tag> --area "<the area's name>"`.
- **Fixes go into this pull request,** and every area's pass is completed at the same last commit. When step 1 asks for a pass because of them, `No pass: fixes red-team finding <id>` is true: their area's pass attacked them.
- **In step 8,** the command above has to say that no attack is left, instead of `check`.

Merge the base in before you attack. A file of the area that a later merge changes, or a later commit that is no `--fix`, was attacked by nobody as it is then, so the command names its area again: give that area one more pass, on what came since the commit that was attacked (`git diff <that commit> HEAD -- …`, and `pass-open --release <that commit>`).
