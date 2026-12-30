---
name: attack
description: Adversarial stress testing. Several red-team agents, each with a different attack lens, try to make one area of the software break its promises and prove each break with a failing test. A skeptical verifier then keeps only the real ones, and fixer agents open one pull request per confirmed break. Use when the user says /redteam:attack or asks to red-team, stress-test, break or attack some software. Argument is the area to attack, e.g. "the copy-and-delete step".
---

# Red-team attack

The aim is to find the ways an area of software breaks its promises **under conditions the real world produces**, and to fix each one with a reviewed PR. You coordinate the work; the agents do the attacking, verifying and fixing. Keep the user posted with one short line at each phase. They should see what is being attacked, what was found, and what was thrown out and why.

## 0. Set up

- **Repo:** a git checkout you can push from. For a GitHub repo in a cloud session, attach it with push access.
- **Base:** the branch PRs target. Use the repo's default branch, or what its `CLAUDE.md` says.
- **Out directory:** a scratch directory outside the repo, `<out>`, with subfolders `wt/`, `findings/`, `repro/` and `tmp/`.
- **Test command:** the project's, from its CI config or README.
- **PR status:** if the `agentops` plugin is installed, load its `prs` skill (`/agentops:prs`) for the full path of `prs_status.py`, and call it `prs-status` below. It prints one line per open PR with a verdict: ready, behind, checks running, failing, conflict or draft. On Windows, where `python3` can be the Microsoft Store's shortcut that runs no Python, use `python` in its place.
- **Ready check:** `python3 ${CLAUDE_SKILL_DIR}/scripts/ready_check.py <owner/name> <PR number> --repo-dir <repo>`, called `ready-check` below. It lists a PR's changed files and flags a symlink, a submodule or a gitignored file among them, a draft, a conflict, a base branch protection requires it to be up to date with, any check run or status that hasn't passed (required or not), and an empty description or a footer written twice; it prints the description's first and last lines. Exit 0 means nothing flagged.
- **Baseline:** run the tests for the area once on the base commit. Write down any that already fail, so nobody later blames them on a fix.

## 1. Contract

Read the target code, its docstrings, the repo's docs and its `CLAUDE.md`. Write `<out>/contract.md` with:
- **Promises:** what the area guarantees, numbered C1, C2 and so on, each with its source (file:line, or a doc). Take most care with promises about data: what is written, kept, deleted and reported.
- **Entry points:** how real use drives the area, such as CLI commands and public functions.
- **Agreed areas:** what the user agreed to have attacked, in their words, with every file each area covers. Step 5 checks the report against this list.
- **Out of scope:** for example, real hardware, or other modules.

Show the user the promises. They are what the red team will try to break.

**Agree a spending limit, in the same message.** Give an estimate and ask for a limit, in dollars at API list prices (a subscription pays in usage limits instead). From past runs: an attacker about $2 (at most $4), the verifier about $1.50, a fixer about $4 (at most $11), and your own session on top. So a first round is about $15, each confirmed break about $5 more to fix, and the same again when the fix is attacked. Suggest $40, as a checkpoint: two past runs that went on to fixes and new attacks came to $51 and $108, about $37 of each in the session itself, so tell the user to expect the question. If nobody is there to answer, use $40 and say so. Then, when `agentops` is installed, set it:

```bash
A=$(ls -d ~/.claude/plugins/cache/*/agentops/*/ 2>/dev/null | sort -V | tail -1)
A=${A:-$(ls -dt ~/.claude/plugins/synced/*/agentops*/ 2>/dev/null | head -1)}   # synced from claude.ai
python3 "${A}skills/ops/scripts/agentops.py" budget start --limit <dollars> --for redteam
```

From then on every start of an agent is checked, and every message that would start a finished one again: past the limit, the hook refuses them, and from 80% on it tells you. A session you start with `start_session` isn't counted, so don't move the run's work to one. **When it says "Not yet"**, the agents at work could take the run past the limit: wait until some finish, then start that one again; the user needn't decide anything. **When it says "Spending limit reached", stop and ask the user**: what was found so far, what is left, and about what that would cost. Only on their word run the same script with `budget raise --limit <dollars>`; never raise it yourself, or do the agents' work in your own session to get around it. Agents already running finish. `budget` alone prints what is spent, by agent, and what those at work are expected to add. At the end, `budget stop` closes it and records what the run cost. Without agentops, say that nothing enforces the limit, and keep to it yourself.

## 2. Attack (in parallel)

Create one worktree per lens with `git -C <repo> worktree add --detach <out>/wt/<lens> <base>`, and each attacker's own two folders, `<out>/repro/<lens>-r<round>` and `<out>/tmp/<lens>-r<round>` (`<round>` is 1 for the first). Then start **4 `red-team` agents in a single message**, all in the background, one each for the lenses `inputs`, `environment`, `lifecycle` and `contract`. Brief each one with exactly:

```
Worktree: <out>/wt/<lens>
Contract: <out>/contract.md
Lens: <lens>
Out: <out>
Repro: <out>/repro/<lens>-r<round>
TMPDIR: <out>/tmp/<lens>-r<round>
Test command: <command>
Budget: 5 findings
Claims: python3 "${CLAUDE_SKILL_DIR}/scripts/claims.py" "<out>/claims"
```

On Windows, write `python` for `python3` in the `Claims:` line too (step 0 says why).

**Each attacker works in its own folders and deletes nothing outside them.** Keep the `Repro:` and `TMPDIR:` lines, a different pair for each attacker and each round. In one run an attacker emptied the reproducer folder all four shared, and another deleted 50 folders by pattern in the machine's shared temp folder, of which about 7 were its own.

`claims.py` keeps the list the attackers share: each claims a break there before it proves it, so two of them don't prove the same one. Give every round its own folder (`<out>/claims-2` for the second). The verifier writes `<out>/verified.json` anew each round, so after each one copy it to `<out>/verified-<round>.json`. Tell the attackers of a later round what is already known: add a line `Known: <out>/verified-1.json, <out>/verified-2.json` to the brief, naming every round so far.

Don't add your own guesses about where the bugs are. Each agent's independent search is the point. While they work, tell the user which lenses are running.

## 3. Verify

When all four are done:

**First read what each attacker left out.** Most attackers fill their budget. Go through each summary and the claims list for every break an attacker saw happen and did not report. Send on to the verifier each one that would be S1 or S2 if true and that no finding covers: write it to `<out>/findings/left-out.json` in the findings' format, with the script that showed it. The attacker may have kept it, or left it in its temp folder; if there is none, write the test from its account, and if you can't make it fail, list it as not reproduced. "Over budget", "another promise allows it" and "something else should catch it" are not reasons to hold it back: the verifier decides. List the others in the final report, one line each.

- **Read the whole closing summary.** It isn't always the attacker's last message: one that a command of its own wakes once more ends on a few lines about that. If those are all you got, ask that attacker for its summary again (SendMessage).
- **The id** of each is `<lens>-r<round>-left-out-<n>`, with the lens of the attacker that saw it: no other finding of the run has that id, and its outcome event needs the lens.
- **The script** of each goes in a folder of its own, `<out>/repro/left-out-r<round>/<n>/`. Temp folders aren't kept.
- **Write `left-out.json` anew in every round,** `[]` when nothing goes into it: the verifier reads the whole folder, and would judge the last round's again.

Then make a clean worktree, `<out>/wt/verify`, at the base commit. Start one `verifier` agent in the foreground with:

```
Clean worktree: <out>/wt/verify
Contract: <out>/contract.md
Findings: <out>/findings/
Test command: <command>
```

**As soon as the verifier returns, save and share the results, after every round, before you ask the owner anything.** A question can wait for days, and a scratch folder can be cleared at any time: after one run the verified results stayed only there while the session waited for an answer, routine cleanup deleted them, and they had to be rebuilt from the agents' transcripts.

1. **Save.** Copy `contract.md`, `findings/`, `repro/` and `verified.json` into `round-<round>/` in a lasting folder: `redteam-<repo>-<area>-<date>/` in the session's shared notes folder if it has one, otherwise `~/claude-findings/redteam/<repo>-<area>-<date>/`. The paths in `verified.json` point into `<out>`; the same files are at the same places under `round-<round>/`. Never commit them to a public repo, since an unfixed finding can say how to break the software.
2. **Post the confirmed faults,** with any `needs-human` ones, where those who depend on that code will read them. Write them to `faults.md` in the lasting folder: id, severity, broken promise, root cause, and that no fix is in yet. Send it to each session you know of that depends on the code, such as the one that started this run (SendMessage): its path, or the faults themselves when that session may be on another machine. Then look for an open release pull request (`gh pr list --repo <owner/name> --state open`) that would ship the code, and comment the faults on it. Where the repo isn't the owner's (or their organisation's), don't post: give the owner the drafted comment with the verdicts. On a public repo, or when you can't tell, the comment gives only how many faults there are, their severities and the files, never how to trigger one and never a local path. If you found nobody to tell, or couldn't post, say so to the owner.
3. **In a cloud session nothing on disk is lasting:** it goes away with the session. Unless the lasting folder is a shared notes folder that outlives it, also give each confirmed fault in full in the chat (broken promise, root cause and the reproducer's code) before you ask anything.

Only then go on.

Show the user its verdict table: what was confirmed, rejected or duplicated, and why. Say how many were duplicates, and look at any two that share a root cause in `claims.py` (`python3 "${CLAUDE_SKILL_DIR}/scripts/claims.py" "<out>/claims" list`): it shows whether the second attacker claimed it as something different, or never claimed it. Rejections are useful too; they show the attackers' ideas that didn't hold.

## 4. Fix (one PR per confirmed finding)

Fix confirmed findings rated S1–S3. Leave S4 and `needs-human` items to the user, and list them in the final report. **A fault that an attacker had left out (step 3) is fixed only when the verifier confirms it as S1 or S2;** a confirmed S3 is listed there too. Whenever you ask about one, say what the last round found and cost (below).

**How many at once.** Fixers share this machine, so tie their number to its CPUs. Give each fixer a number of test workers (1 is usually right: CI runs the full suite), then run at most `nproc` ÷ that number of fixers at once, and never more than 5. With 4 CPUs and 1 worker each, that's 4. If there are more findings than that, tell the user and fix the most severe first.

**Fixes that touch the same file go one after another; how depends on how the repo merges.** First list, for each finding, every file a complete fix will have to change, not only the file in its `root_cause`. That includes the code that shows the result to the user (a status line, a message), the callers that must handle a new error, and the tests. Group the findings that share any of these files. Different groups run in parallel. Within a group, fixers run **one after another**, or each PR conflicts with the one before it: on luc3d, six fixes to one parser and one docs paragraph cost four extra rounds of conflict fixing. Grouping by the `root_cause` file alone isn't enough. On calibrat3, a fix to the worker pool also needed the top bar's status line, in a file another fixer was editing. Its fixer left that file alone, and the status line took one more round: a question to the owner, another commit and another test run. If a fixer reports that it needs a file another fixer holds, run its last part after that fixer, with the whole fix in scope.

**A doc paragraph that several fixes would edit is left out of all of them.** When two or more fixes would change the same paragraph of a shared doc (one module's entry in a module list, a changelog section, a table of error messages), give each of those fixers a `Leave out:` line naming it, and don't let that paragraph group them. After the last of them is merged, make **one** doc commit yourself, in its own PR off the base, that describes every merged fix there. On luc3d several fixers each edited MODULES.md's entry for `file-io.js`, and every merge put the next PR in conflict over the same lines.

**Before starting any fixer, ask the owner how they will merge these PRs.** The repo's settings say only what GitHub allows: `gh api repos/<owner>/<repo> --jq '{merge_commit: .allow_merge_commit, squash: .allow_squash_merge, rebase: .allow_rebase_merge}'`. When exactly one method is allowed, that's the answer. Otherwise, or when the fields don't print (a token that can't read them), ask the owner in one question, with what the settings allow, before you plan any group. If you can't ask, treat the repo as squash-merging. On luc3d nobody asked: the fixes were stacked, the owner squash-merged, and every PR stacked on another one conflicted again once its base merged, about 6 extra fixer rounds, each with a full CI run.
- **Squash or rebase merges: don't stack.** Each fixer in a group starts from the base, and the next one starts only after the owner has merged the previous PR, from the base as it is then. A squash or rebase merge writes the stacked branch's commits again as new ones, so a PR stacked on it still carries the old commits and conflicts, even when merged strictly in order: two later sessions lost time rebuilding stacks by hand after squash merges. While a group waits for a merge, other groups keep going. Tell the owner which fixes are waiting and on what, as a fact: "the next fix in this group starts once #11 is in the base".
- **Merge commits, confirmed by the owner: stack.** Each fixer in a group is stacked on the previous one: its worktree starts from the previous fixer's branch and its PR targets that branch. Tell the owner what each stacked PR rests on, as facts: "#12 is built on #11's branch and contains its commits"; merged while #11 is open, #12 goes into #11's branch and not the base; if #11 is squashed or rebased, #12 conflicts. When the PR below is merged, its branch is deleted and GitHub retargets the next PR to the base.

**Never give the owner an order to merge in, and never recommend merging.** Say what each PR contains, what it's built on, whether it conflicts and what its checks say; what to merge, and when, is theirs to decide.

**A stacked PR whose base was squash-merged anyway: repair it yourself.** Don't resume its fixer for this. Once that fixer has finished, note the commit its branch was stacked on: the head of the PR below as it was when merged (`gh api repos/<owner>/<repo>/pulls/<n below> --jq .head.sha`). Then, in the stacked fix's worktree, replay only its own commits onto the new base and push:

```
git -C <out>/wt/fix-<id> fetch origin <base>
git -C <out>/wt/fix-<id> rebase --onto origin/<base> <old base tip>
git -C <out>/wt/fix-<id> push --force-with-lease origin redteam/<id>
```

Fixers never rewrite a pushed branch, but this rewrite is the way out: it drops only the commits the squash merge already put on the base. If GitHub hasn't retargeted the PR (its old base branch still exists), set its base: `gh api -X PATCH repos/<owner>/<repo>/pulls/<n> -f base=<base>`. Then wait for its CI, and run `ready-check` on it.

**If you come back to the run and `<out>` is gone** (a question can wait for days), copy `contract.md`, `findings/`, `repro/` and `verified.json` back from the lasting folder's `round-<round>/` to the same places under `<out>`, and recreate the worktrees. Each `round-<n>/verified.json` there is that round's `verified-<n>.json`.

For each finding to fix, run `git -C <repo> worktree add -b redteam/<id> <out>/wt/fix-<id> <start>`, where `<start>` is the base, or, only where the owner merges with merge commits, for a stacked fix the previous fixer's branch once that fixer has pushed it.

**Never add a file to a fixer's worktree that git would track.** No symlinked dependency folders, copied build output or scratch notes: a fixer stages what it sees, and a file it didn't make can ride into its PR. A symlink is the usual trap: `.gitignore`'s `node_modules/` matches only a directory, so a symlink named `node_modules` is an untracked file git will commit. Install dependencies inside the worktree with the project's own command, or check first that `git -C <worktree> check-ignore <path>` prints the path.

Then start the `fixer` agents for the first finding of each group in a single message, in the background, each briefed with:

```
Worktree: <out>/wt/fix-<id>
Finding: <its entry from verified.json, pasted whole>
Contract: <out>/contract.md
Repo: <owner/name>   Base: <base branch>
Test command: <command>
Test workers: <n>
PR status: python3 <path>/prs_status.py
```

and for a stacked fix also `Stacked on: redteam/<previous id> (PR #<n>)`, and where a shared doc paragraph is left out, `Leave out: <file>: <the paragraph> (one doc PR after the series)`. Start the next fixer in a group when the previous one has opened its PR (a stack), or when the owner has merged it (a repo that squash-merges).

Fixers open each PR as a **draft** and mark it ready for review only once the fix is final and its CI passes, so a temporary or diagnostic commit never sits on a PR the owner might merge. Tell the owner that only PRs marked ready are for review.

**Before you call any PR ready** (to the owner, in a check-in or in the final report), run `ready-check` on it and read all of its output: the file list, mergeability, every check run, and the description's first and last lines. A fixer marking its PR ready isn't enough. Tell the owner a PR is ready only when `ready-check` exits 0; otherwise give its flags. Look at the file list yourself as well: every file should belong to that fix. On luc3d a symlink reached the main branch through #558, in a PR that had been called ready.

**The fix itself must also have been attacked once before then,** above all for whether somebody else can use up the legitimate user's allowance (a rate limit, a lockout, a quota, a connection cap). On crab-robot, a limit of one PIN guess a second per address let any website open on the owner's phone send guesses from that address and lock the phone out, and the red team missed it. The fixer does this in its step 7; if its PR description doesn't say what it tried, do it yourself.

**Know when to stop.** A round is one attack by `red-team` agents and the `verifier`'s verdicts on it: steps 2 and 3 are the first, and each later attack on the fixes is another. (A fixer's own attack in its step 7 isn't a round.) Attacking each fix once stays the norm, but the rounds must converge. When a later round confirms as many breaks as the round before it, or more, or when a break a later round found would give one function its third fix, stop fixing and attacking. Tell the user, offer `/architect:review deep` on that code's design (offer it, don't run it), and go on only as they choose. Breaks that keep coming usually point at the design, not the last patch. On claude-plugins, six rounds on one audit digest confirmed 7, 2, 3, 4, 3 and 3 breaks, one fix made two cases worse than the base, and the whole task cost about $119 at API list prices against a first estimate of $15 to $30.

**Every question about whether to fix a break or leave it as a known gap** gives the last round's number of confirmed breaks and its cost. The cost comes from `agentops budget` (step 1), which lists what each agent cost since the run began, and your own session's part: add up that round's `red-team` agents and `verifier`, and the fixers whose fixes it attacked (the first round has none, so say fixing is extra). Name the round in each of those agents' descriptions so you can tell them apart. Give the run's total against its limit too. Without agentops, give the count and say the cost isn't known.

The project's CI runs the full suite on each PR; fixers run their own reproducer and the area's tests.

**If the project's CI runs no tests** (only a build or a preview, say), nothing checks the PRs together. Once every fix PR is open, merge all their branches onto the base in a scratch worktree and run the full suite there. That combined run is the only test check, so run it again whenever a commit is added to any of the PRs afterwards, and whenever the base moves. A patch that still applies is not a test. Tell the owner what each combined run covered.

While fixers run and the owner merges:
- **Every time the owner says a PR was merged, and at each check-in, run `prs-status <owner/name> --head-prefix redteam/`** (or, without agentops, read each PR's `behind_by`, check runs and `mergeable_state` with `gh api`). A merge can leave every other PR behind its base or in conflict, and a check can fail while nobody is looking: find these before the owner has to tell you. Report each PR's verdict in one line.
- **After each merge, tell every fixer still running that the base moved** (SendMessage), naming the files the merged PR touched, so it merges the new base before its PR. A fixer that has already finished doesn't hear this: for its PR, `behind: update` means merging the base in (`prs-status --update` does this when there's no conflict), and `conflict` means resolving it in that PR's worktree.
- **Follow the repo's rules for anything a merged PR changes beyond code.** Some repos publish pages from their docs and ask for a republish after each merge (campy's `CLAUDE.md` does).
- **Check each PR's CI.** When a fixer's PR fails CI, send the failure back to that fixer, with the log's failing assertion. Don't fix it yourself in parallel. A check that keeps running far longer than usual is a hang: tell its fixer, which finds the test that hangs.
- **After a batch of PRs is merged, check the base branch's own CI** (`gh api repos/<owner>/<repo>/commits/<base>/check-runs --jq '.check_runs[] | [.name, .status, .conclusion] | @tsv'`). PRs that each pass CI alone can break the base once merged together; on campy this needed a follow-up fix. If the base fails, tell the owner which merged PRs touched the failing tests, and fix it in a new PR.

## 5. Report and clean up

Give the user:
- **if the user asked about security** (threats, attacks, whether something can be exploited), first a one-line answer before anything else: exploitable or not. If it is, say who can exploit it, with what input, and the worst outcome. If it isn't, say what the worst finding needs to happen. The severity scale measures harm to data and results, not exploitability, so a table headed "S1" doesn't answer the question. On calibrat3 the user had to ask "was there a security risk or not?" after reading one;
- **each agreed area, beside what was done there**: go down the contract's list of agreed areas and say for each file what was attacked, by which lens, and what was not. Read this off the findings, the attackers' reports and the fix PRs' "Not checked" parts, not from memory, and carry those parts' gaps over. An area nobody attacked is reported as not tested, first. On campy a closing summary said all four agreed areas had been tested, when the file named first in one of them had not been tested at all; only an architect audit caught it.
- a table of findings, with id, severity, promise, verdict, and PR link (with its `ready-check` verdict) or reason;
- the doc PR for any shared paragraph left out of the fixes, or, if the series isn't all merged yet, that it comes after;
- the ideas that held up, meaning where the code is strong;
- what is left: S4 findings, `needs-human` items, the left-out faults you didn't fix or didn't send on (step 3), and anything out of scope;
- the lasting folder that holds the findings and their reproducers (step 3), by its full path, with a `round-<round>/` for every round. In a cloud session the disk goes away with the session, so also give each unfixed finding in full in the report.
- what the run cost, against its limit: run `budget stop` (step 1) and give its first line.

Never merge a PR. Then remove the worktrees with `git -C <repo> worktree remove --force <path>` for each one.

## Record the outcome

If the `agentops` plugin is installed, which you can tell because `~/.agentops/config.json` exists, record one `redteam.finding` event per finding with `id`, `lens`, `severity`, `verdict`, `area`, `round` (1 for the first) and, for a duplicate, `duplicate_of`. Record each finding once, at the end of the run: one session recorded its first round twice, and its duplicates counted double. Record one `pr.opened` event per PR with `source=redteam` too. Then run `agentops sync`. The same attack can also run unattended as the registered workflow `redteam:attack` (`agentops run redteam:attack --dry-run ...`).
