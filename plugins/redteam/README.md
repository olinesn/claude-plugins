# redteam

Adversarial stress testing with agents. Several red-team agents each try to make one area of your software break its promises, under conditions the real world produces. Every break has to come with a failing test that reproduces it. A skeptical verifier keeps only the real ones, and a fixer agent opens one pull request for each, for you to review and merge.

## Install

```
/plugin install redteam --marketplace olinesn/claude-plugins
```

## Use

```
/redteam:attack the copy-and-delete step
/redteam:attack campy/frametimes.py
```

## How it works

| Phase | Who | What |
|---|---|---|
| Contract | you + Claude | List the area's promises (C1, C2, …) with their sources, its entry points and what's out of scope |
| Attack | 4 `red-team` agents, in parallel, each in its own git worktree | **inputs** (hostile or edge-case data), **environment** (full disk, locked files, missing tools, dropped shares), **lifecycle** (killed partway, restarts, concurrency), **contract** (falsify each documented claim). Each finding needs a failing reproducer test |
| Read what was left out | Claude | An attacker reports at most 5 breaks. Claude reads what else each saw break, and sends the serious ones on to the verifier |
| Verify | 1 `verifier` agent | Reruns each reproducer three times on clean code and rejects test bugs, impossible states, faults specific to this machine and duplicates. It also re-rates severity |
| Fix | 1 `fixer` agent per confirmed S1–S3 finding; of what an attacker had left out, only S1 and S2 | Writes a regression test (red), fixes the root cause (green), runs the related tests, follows the repo's own rules, and opens one PR as a draft. It marks the PR ready for review only when the fix is final and CI passes, so no temporary commit sits on a PR you might merge |

Severity: **S1** silent data loss or corruption · **S2** a wrong result, or a false success or failure · **S3** a crash or hang with a visible error · **S4** a misleading message, or a minor problem.

## Why it's built this way

- **A failing test is the proof.** Without one, a finding is just an opinion. The reproducer also becomes the regression test, so a break that's been fixed stays fixed.
- **Realistic faults only.** Faults are injected where the world controls things (the filesystem, subprocesses, the clock, OS errors), not by monkeypatching internals into states real code can't reach.
- **Separate searches, no double proofs.** The attackers look for breaks on their own, since four views find more than one. But each claims a break in a shared list (`claims.py`) before it proves it, so nobody spends half an hour proving what another is proving, and each attacker's 5 findings go to 5 different breaks. Before this, about half of a first round's findings on a small area were duplicates (9 of 17, and 12 of 19).
- **What didn't fit is read too.** Of 35 recorded attackers, 29 reported the full 5 findings, and 14 of the 15 that worked alone named more breaks in their closing summary. Nobody read those, and the verifier never saw them.
- **Separate roles.** Attackers are rewarded for finding breaks, so a verifier that has no stake in them filters what they report before anything turns into a PR.
- **One PR per finding.** Each fix is small and can be reviewed on its own, and you merge.
- **Drafts until final.** Fixers often push diagnostic commits while chasing a CI failure. They revert them (no force-pushes), and the PR stays a draft until its final diff holds only the fix and its test and CI passes. A squash merge keeps the reverted commits out of your base branch; a merge commit or a rebase brings them in. A fixer says so in the PR when the repo allows more than squash merges, and the choice is yours.
- **Asked, not guessed: how you merge.** Before any fixer starts, the orchestrator asks how you'll merge the PRs (unless the repo allows only one way). Fixes to the same file are stacked only if you merge with merge commits; where you squash, each starts from the base after the one before is merged.
- **Own folders.** Each attacker has its own reproducer folder and `TMPDIR`, and every agent deletes only paths it made, by exact path.
- **Findings are kept and shared first.** As soon as the verifier returns, before you're asked anything, the contract, findings, reproducers and verdicts are copied from the scratch folder to a lasting one, and the confirmed faults are posted for the sessions and any open release pull request that depend on the code (on a public repo, without how to trigger them).
- **The report is checked against what you agreed.** It lists each agreed area with what was and wasn't attacked there.
- **Facts, not a merge order.** You're told what each PR is built on; what to merge, and when, is yours.
- **Checked before it's called ready.** The orchestrator runs `ready_check.py` on each PR and tells you it's ready only when nothing is flagged.
- **PR status after every merge.** With the `agentops` plugin installed, the orchestrator runs `/agentops:prs` each time you say a PR was merged, and brings PRs that fell behind up to date or reports their failing check before you have to.

## Contents

| Path | What it is |
|---|---|
| `skills/attack/SKILL.md` | The `/redteam:attack` workflow |
| `agents/red-team.md` | The attacker: the lenses, how to prove a break, the findings format |
| `agents/verifier.md` | The skeptic: reproduce, check realism, deduplicate, give verdicts |
| `agents/fixer.md` | Red/green fix and one PR, draft until final |
| `skills/attack/scripts/claims.py` | The list the attackers of one round share: each claims a break before it proves it, and is shown who already has one at that place |
| `skills/attack/scripts/ready_check.py` | Run by the orchestrator before it calls a PR ready: lists the PR's files and flags a symlink, submodule or gitignored file, a draft or conflict, a base it must be up to date with, any check that hasn't passed, and a missing or doubled description footer |

## License

BSD 3-Clause. See [LICENSE](../../LICENSE) at the repository root.
