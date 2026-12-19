# architect

An outside reviewer for agent sessions. Partway through a task, or at the end of one, the architect reads the session transcript cold. It has no stake in the work, and it reports two things:

1. **Amplify:** ways to reach the same result faster or with fewer steps. Examples are work done one step at a time that could run in parallel, repeated or wasted calls, existing tools that weren't used, and work the goal never needed.
2. **Expose:** blind spots, tradeoffs nobody named, assumptions nobody checked, scope that quietly shifted, claims that were never verified, and decisions that belonged to the user.

## Install

```
/plugin install architect --marketplace olinesn/claude-plugins
```

## Use

```
/architect:review
/architect:review the retry design
/architect:review quick
/architect:review deep the migration plan
/architect:review audit
/architect:retro
/architect:retro 30
```

**Modes:**

| Mode | For | Reviewer |
|---|---|---|
| quick | a routine checkpoint: a short digest, at most three findings | Sonnet 5.5 at Medium |
| standard | most reviews (no mode word) | Opus 5.5 at High |
| deep | a plan that is costly to undo, or work that went wrong | Fable 5.2 at High, with a second opinion from Opus 5.5 at High; findings both raise are the most reliable |
| audit | only when you ask for one: a check of the session's work and of both deep reviewers' | Deep's two reviewers, then an arbiter on Fable 5.2 at Extra |

**Audits.** An audit is the review's top level, and runs only when you ask for it: sessions never offer one, and keep offering deep before plans that are costly to undo. Deep's two reviewers report first, each blind to the other. Then the arbiter reads the session's digest and both reports, as Reviewer A and Reviewer B in random order with the models hidden. It checks the facts behind contested and important findings against the record and the repository before it weighs either reviewer's reasoning. It marks each finding confirmed, refuted or unverifiable, settles disagreements, adds what both missed, and grades each reviewer: findings upheld, overturned for a wrong fact, and upheld that only it raised. Its report is the one list: its own ids, citing the reviewers' (`A:C1`), and the session answers only those. It runs before the session answers anything, so the next review checks how the findings were handled. The two reviewers' reports stay in their cards for reference. The record keeps each reviewer's grades, and `/architect:retro` compares the models across audits, to tell whether deep's second reviewer earns its cost.

**An outside opinion (off by default).** Deep reviews can also ask a model from another provider, through its command-line tool. Audits don't, even where it's on: the arbiter judges exactly deep's two reports. It's off unless you turn it on, per machine: put one line naming a command that reads a prompt on standard input and prints its answer in `~/.claude/architect-outside-reviewer`, or set `ARCHITECT_OUTSIDE_REVIEWER`. Check the tool's documentation for the flags that make it read standard input. The command receives the architect's rubric and the session's digest: what you typed and what the tools printed, **not redacted**. Turning it on sends that to the provider that runs the model, so do it only on machines and for work where that's fine. `skills/review/scripts/outside_opinion.py` does the sending; it prints `off` when nothing is set.

Every finding has an id (`R2.C1`: the second review's first course correction), a severity (critical, important or minor) and a confidence (checked or inferred). Inferred minor findings are left out.

**Records and retro.** With the agentops plugin and a registry, each review is recorded as a `review.run` event: its findings, the executor's verdict on each, and, from the next review in the same session, what became of the last one's findings. `agentops reviews` shows the follow-through and answer rates. A hook holds the record until the session has answered each finding by id: an agentops command that records a `review.run` is refused while any of its finding ids is missing from the session's own messages since the review's report arrived, so the verdicts in the registry are answers the user saw. It reads each record the command names, one or several (a `for` loop over files, or `{1,2}`), and looks again for a few seconds before refusing, since the app can write the session's last words to the transcript a moment late. When it can't tell (no record it can read, no report in the transcript), it lets the command through. `/architect:retro [days]` reads a period's reviews, checks follow-through itself where no later review did (from the sessions' redacted digests), and reports what wasn't carried out, problems that recur across sessions, and where the reviewer is weak. It can run as a weekly scheduled task.

The working agent starts the architect with nothing but a focus. The architect builds a digest of the transcript and takes the goal word for word from the user's messages. That way the working agent's own summary of its work can't steer the review. The working agent shows the report in full and answers each finding with *adopt*, *decline* (with a reason) or *needs your call*. It checks a finding's facts before adopting it, and applies adopted fixes that keep the scope the same. Anything that changes scope goes to the user as a question with choices (at most 3, recommended option first).

What the architect checks besides speed and blind spots:

- **Follow-through on the last review.** A second review in the same session starts with what became of the first one: adopted findings that were never done, user answers that weren't followed, and questions still unanswered. The digest keeps earlier reviews whole for this.
- **Pull requests and checks.** Every pull request the session opened: passing, up to date, watched.
- **The user's standing rules.** The user's and project's CLAUDE.md and memory, especially for pull requests and privacy.
- **Model and effort.** Which model and effort each phase and subagent ran on (from the digest), mismatches that mattered, and a recommendation for the next phase. The table it judges by is in `skills/review/model-guide.md` (dated; update it when models change): briefly, Fable 5.2 for brainstorming and hard debugging, Opus 5.5 at Extra for planning and building, Sonnet 5.5 or Haiku 5.5 for reading, CI and routine upkeep.
- **Facts.** Each finding that rests on a checkable fact says whether the architect checked it or is inferring.
- **Lessons.** A lesson "for next time" counts only once it is written where a later session will read it.

The skill also tells the working agent to suggest a review at three points: as a choice when asking the user to approve a plan, after going around the same problem two or three times, and before marking a pull request ready or asking for a merge (not after it is merged).

In a cloud session the plugin must be installed by the environment's setup script. Without it, `/architect:review` says the plugin is missing rather than improvising a reviewer.

## In-lab steps

The in-lab rule (list steps that need the owner in person under `In the lab:` before wrapping up) comes from the agentops plugin. The architect only checks for it when it reviews a session that is wrapping up.

## Contents

| Path | What it is |
|---|---|
| `hooks/session-start.md` | The rule every session is given at start: when to offer a review |
| `skills/review/scripts/answer_check.py` | The hooks that hold a review's record until each finding has an answer by id in the session's own messages (its text and status updates, not its reasoning), naming any other commands the refusal stopped, and save a held record (a report counts only where one arrives, not in a file read; a command that only mentions a recording command, in a commit message, an `echo`, a grep pattern or a script it writes and doesn't run, isn't held); at the end of the turn, a Stop hook records held reviews in the order they were saved, once the session's messages answer every id, and commits the registry (and pushes it, in a cloud session) |
| `skills/review/scripts/compare_holds.py` | For changing `answer_check.py`: which past Bash commands that name the recording two versions of it would hold (`origin/main`'s against the checkout's, over `~/.claude/projects`), with each command whose hold changes |
| `agents/architect.md` | The reviewer's rubric: how it works, its modes, finding ids, what it must do, and the report format |
| `agents/arbiter.md` | The audit's arbiter: checks both reviewers' reports and the session's work, grades the reviewers, and gives the one list the session answers |
| `agents/retro.md` | The retro's rubric: reading a period's reviews across sessions |
| `skills/retro/SKILL.md` | The `/architect:retro` command |
| `skills/review/SKILL.md` | The `/architect:review` command |
| `skills/review/model-guide.md` | Starting points for model and effort in each phase of the work, and what a switch trades |
| `skills/review/scripts/outside_opinion.py` | The opt-in outside opinion for deep reviews; prints `off` unless this machine names a command |
| `skills/review/scripts/digest.py` | Condenses a `.jsonl` transcript into a numbered timeline. It adds timing gaps, repeated-call flags, error counts and optional subagent transcripts, keeps earlier architect reviews whole (`REVIEW` steps), counts an audit's reviewers and arbiter as one review, reports the model and effort of the session and each subagent, and caps the size. `--arbiter` writes the arbiter's blind view; `--audit-key` says which model was Reviewer A and which B |

`digest.py` can also run on its own, as a quick look back at any session:

```bash
python3 skills/review/scripts/digest.py ~/.claude/projects/<slug>/<session>.jsonl --include-subagents
```

## Notes

- The transcript does not store the agent's private reasoning. The digest shows the agent's status updates (what the app shows the person while it works) as AGENT steps. The architect judges each decision by what the agent did and what it said, and it flags decisions with no stated reason as implicit.
- The architect has Bash so that it can inspect diffs and files. It is told to stay read-only, but nothing enforces that.
- It runs on `model: opus` at `effort: high`. Change these in `agents/architect.md` for cheaper, faster reviews.

## License

BSD 3-Clause. See [LICENSE](../../LICENSE) at the repository root.
