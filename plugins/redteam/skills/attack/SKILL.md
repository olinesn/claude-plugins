---
name: attack
description: Adversarial stress testing. Several red-team agents, each with a different attack lens, try to make one area of the software break its promises and prove each break with a failing test. A skeptical verifier then keeps only the real ones, and fixer agents open one pull request per confirmed break. Use when the user says /redteam:attack or asks to red-team, stress-test, break or attack some software. Argument is the area to attack, e.g. "the copy-and-delete step".
---

# Red-team attack

The aim is to find the ways an area of software breaks its promises **under conditions the real world produces**, and to fix each one with a reviewed PR. You coordinate the work; the agents do the attacking, verifying and fixing. Keep the user posted with one short line at each phase. They should see what is being attacked, what was found, and what was thrown out and why.

## 0. Set up

- **Repo:** a git checkout you can push from. For a GitHub repo in a cloud session, attach it with push access.
- **Base:** the branch PRs target. Use the repo's default branch, or what its `CLAUDE.md` says.
- **Out directory:** a scratch directory outside the repo, `<out>`, with subfolders `wt/`, `findings/` and `repro/`.
- **Test command:** the project's, from its CI config or README.
- **PR status:** if the `agentops` plugin is installed, load its `prs` skill (`/agentops:prs`) for the full path of `prs_status.py`, and call it `prs-status` below. It prints one line per open PR with a verdict: ready, behind, checks running, failing, conflict or draft.
- **Baseline:** run the tests for the area once on the base commit. Write down any that already fail, so nobody later blames them on a fix.

## 1. Contract

Read the target code, its docstrings, the repo's docs and its `CLAUDE.md`. Write `<out>/contract.md` with:
- **Promises:** what the area guarantees, numbered C1, C2 and so on, each with its source (file:line, or a doc). Take most care with promises about data: what is written, kept, deleted and reported.
- **Entry points:** how real use drives the area, such as CLI commands and public functions.
- **Out of scope:** for example, real hardware, or other modules.

Show the user the promises. They are what the red team will try to break.

## 2. Attack (in parallel)

Create one worktree per lens with `git -C <repo> worktree add --detach <out>/wt/<lens> <base>`. Then start **4 `red-team` agents in a single message**, all in the background, one each for the lenses `inputs`, `environment`, `lifecycle` and `contract`. Brief each one with exactly:

```
Worktree: <out>/wt/<lens>
Contract: <out>/contract.md
Lens: <lens>
Out: <out>
Test command: <command>
Budget: 5 findings
```

Don't add your own guesses about where the bugs are. Each agent's independent search is the point. While they work, tell the user which lenses are running.

## 3. Verify

When all four are done, make a clean worktree, `<out>/wt/verify`, at the base commit. Start one `verifier` agent in the foreground with:

```
Clean worktree: <out>/wt/verify
Contract: <out>/contract.md
Findings: <out>/findings/
Test command: <command>
```

Show the user its verdict table: what was confirmed, rejected or duplicated, and why. Rejections are useful too; they show the attackers' ideas that didn't hold.

## 4. Fix (one PR per confirmed finding)

Fix confirmed findings rated S1–S3. At most 5 run at once; if there are more, tell the user and fix the most severe first. Leave S4 and `needs-human` items to the user, and list them in the final report.

For each finding to fix, run `git -C <repo> worktree add -b redteam/<id> <out>/wt/fix-<id> <base>`. Then start the `fixer` agents in a single message, in the background, each briefed with:

```
Worktree: <out>/wt/fix-<id>
Finding: <its entry from verified.json, pasted whole>
Contract: <out>/contract.md
Repo: <owner/name>   Base: <base branch>
Test command: <command>
PR status: python3 <path>/prs_status.py
```

Fixers open each PR as a **draft** and mark it ready for review only once the fix is final and its CI passes, so a temporary or diagnostic commit never sits on a PR the owner might merge. Tell the owner that only PRs marked ready are for review.

Fixers run at the same time on one machine, so keep their test workers together at or below its CPU count (`nproc`): tell each fixer how many it may use. The project's CI runs the full suite on each PR; fixers run their own reproducer and the area's tests.

If two fixes touch the same lines, say so in both PRs. The owner merges them one at a time.

While fixers run and the owner merges:
- **Every time the owner says a PR was merged, and at each check-in, run `prs-status <owner/name> --head-prefix redteam/`** (or, without agentops, read each PR's `behind_by`, check runs and `mergeable_state` with `gh api`). A merge can leave every other PR behind its base or in conflict, and a check can fail while nobody is looking: find these before the owner has to tell you. Report each PR's verdict in one line.
- **After each merge, tell every fixer still running that the base moved** (SendMessage), naming the files the merged PR touched, so it merges the new base before its PR. A fixer that has already finished doesn't hear this: for its PR, `behind: update` means merging the base in (`prs-status --update` does this when there's no conflict), and `conflict` means resolving it in that PR's worktree.
- **Follow the repo's rules for anything a merged PR changes beyond code.** Some repos publish pages from their docs and ask for a republish after each merge (campy's `CLAUDE.md` does).
- **Check each PR's CI.** When a fixer's PR fails CI, send the failure back to that fixer, with the log's failing assertion. Don't fix it yourself in parallel.

## 5. Report and clean up

Give the user:
- a table of findings, with id, severity, promise, verdict, and PR link (with its `prs-status` verdict) or reason;
- the ideas that held up, meaning where the code is strong;
- what is left: S4 findings, `needs-human` items and anything out of scope.

Never merge a PR. Then remove the worktrees with `git -C <repo> worktree remove --force <path>` for each one.

## Record the outcome

If the `agentops` plugin is installed, which you can tell because `~/.agentops/config.json` exists, record one `redteam.finding` event per finding with `id`, `lens`, `severity`, `verdict` and `area`, and one `pr.opened` event per PR with `source=redteam`. Then run `agentops sync`. The same attack can also run unattended as the registered workflow `redteam:attack` (`agentops run redteam:attack --dry-run ...`).
