---
name: prs
description: Status of every open pull request in a repo, one line each - draft or open, how far behind its base, each required check, mergeability, and a verdict (ready, behind, checks running, failing, conflict, draft). Optionally brings behind PRs up to date. Use when the user says /agentops:prs, asks which PRs are ready, out of date or failing, says a PR was merged, or at each check-in while PRs you opened are waiting for review.
---

# PR status

The script is `python3 ${CLAUDE_SKILL_DIR}/scripts/prs_status.py`, called **`prs-status`** below. It reads GitHub through `gh api` (REST only, so it also works in cloud sessions where `gh pr` and GraphQL are blocked). It needs only Python 3.9+ and a logged-in `gh`, so it runs the same on macOS and Linux.

On Windows, where `python3` can be the Microsoft Store's shortcut that runs no Python, use `python` in its place.

```bash
prs-status [owner/repo] [--author LOGIN] [--head BRANCH] [--head-prefix PREFIX] [--base BRANCH] [--update] [--json]
```

With no `owner/repo` it uses the current checkout's `origin`. It prints the base branch's required checks, then one line per open PR:

```
olinesn/campy into dev: required checks: tests (ubuntu), tests (windows)
#579 redteam/r7 3f2a9c1 open behind=0 merge=clean tests (ubuntu)=success tests (windows)=success -> ready (as of dev@8e01d4b)
#581 redteam/r9 a41c0d2 open behind=2 merge=behind tests (ubuntu)=success tests (windows)=success -> behind: update
#582 redteam/r11 77b9e10 draft behind=0 merge=draft tests (ubuntu)=running tests (windows)=missing -> draft; checks running
```

Each line is: number, head branch, short head sha, `draft` or `open` (open means not a draft; only the verdict says whether it can be merged), `behind_by` against the base, GitHub's `mergeable_state`, each required check's conclusion, and the verdict.

| Verdict | Meaning | What to do |
|---|---|---|
| `ready (as of <base>@<sha>)` | Up to date with that base commit, required checks pass, no conflict | Tell the owner it can be merged |
| `behind: update` | The base moved since the branch was last updated | Merge the base into the branch, or run with `--update` |
| `checks running` | A required check is still running or hasn't reported yet (`missing`) | Wait and check again |
| `failing: <check>` | A required check failed or timed out | Read that check's log and fix the cause |
| `cancelled: <check> (re-run)` | A required check was cancelled: usually no runner was free, or a newer push replaced it | Re-run it (`gh api -X POST repos/<o>/<r>/actions/runs/<run_id>/rerun-failed-jobs`); don't change code for it |
| `behind: unknown` | GitHub couldn't compare the branch with its base | Check the branch by hand |
| `blocked: review or rule` | Checks pass and the branch is current, but a required review or a branch rule still holds it | Tell the owner what it waits for |
| `conflict` | The branch conflicts with the base | Merge the base in and resolve the conflict |
| `draft; ...` | The PR is still a draft; the rest says how its CI is doing | Finish the fix, then mark it ready |

**Which checks count:** the base branch's required checks, read from its rulesets and its branch protection. When neither can be read (an unprotected branch, or a token without admin rights), every check run and commit status on the head commit counts, and the first line says so. A check that was re-run counts by its latest run.

## When to run it

- **Every time the owner says a PR was merged**, run it for the repo straight away: each merge can put the other open PRs behind their base or into conflict. Report what changed, and fix or update the PRs you opened before the owner has to ask.
- **At each check-in** while PRs you opened are open, and before you tell the owner any PR is ready. Say a PR is ready only when its line says `ready`, and quote the base commit it is ready against.
- Narrow it to your own PRs with `--head-prefix` (for example `redteam/`) or `--author`, or to one PR's branch with `--head`.

## Updating behind PRs

`--update` asks GitHub to merge the base into each PR that is behind it and has no conflict (`PUT repos/<o>/<r>/pulls/<n>/update-branch` with `expected_head_sha`, so a branch that moved in the meantime is left alone). It pushes a merge commit to the PR's branch, which starts CI again. Anyone with a local checkout of that branch must pull before pushing again. Don't use it on branches another agent is working on without telling that agent.
