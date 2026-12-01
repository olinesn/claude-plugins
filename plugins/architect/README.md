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
/architect:review retro
```

The working agent starts the architect with nothing but a focus. The architect builds a digest of the transcript and takes the goal word for word from the user's messages. That way the working agent's own summary of its work can't steer the review. The working agent shows the report in full and answers each finding with *adopt*, *decline* (with a reason) or *needs your call*. It applies adopted fixes that keep the scope the same, and leaves anything that changes scope for the user.

The skill also tells the working agent to suggest a review at three points: after writing a plan, after going around the same problem two or three times, and before calling a multi-step build done.

## In-lab steps

The plugin also gives every session one rule (`hooks/in-lab.md`, read at session start). An *in-lab step* is anything only the owner can do in person: a cable or other hardware, a calibration or recording at a rig, a console login, or something they must see on site. Steps done over SSH or Remote Desktop don't count. Before a session wraps up, archives itself or reports that nothing is left on its side, it:

1. Lists each open in-lab step in its final message under a section titled exactly `In the lab:`. Each item gives the task, the rig or place, what to tell which session afterwards, and the date it was first asked.
2. If any step is open, sends that same section with `send_message` to the cloud session titled "Coordinator: work across agents", if one exists. It looks with the claude-code-remote `list_sessions` (`mine: true`), reading every page: the desktop app's own session list only shows sessions on that computer. The coordinator keeps the owner's in-lab list. With nothing open, the section is just `In the lab: none.`, with no lookup.
3. Does not archive itself while an in-lab step is open and not handed off.

Why: a session that archived itself with an open step at the rig left that step in no list anywhere, and the owner had to remember it alone. The architect also checks for this when it reviews a session that is wrapping up.

With no open step, the session writes `In the lab: none.` The agentops plugin gives sessions the same rule and also reminds them at the moment it applies: once when a final message wraps up without the section, and once when a session first tries to archive itself. `tests/test_hooks.py` keeps the two copies of the rule the same.

## Contents

| Path | What it is |
|---|---|
| `hooks/session-start.md`, `hooks/in-lab.md` | The rules every session is given at start: when to offer a review, and how to hand off in-lab steps |
| `agents/architect.md` | The reviewer's rubric: how it works, what it must do, and the report format |
| `skills/review/SKILL.md` | The `/architect:review` command |
| `skills/review/scripts/digest.py` | Condenses a `.jsonl` transcript into a numbered timeline. It adds timing gaps, repeated-call flags, error counts and optional subagent transcripts, and caps the size |

`digest.py` can also run on its own, as a quick look back at any session:

```bash
python3 skills/review/scripts/digest.py ~/.claude/projects/<slug>/<session>.jsonl --include-subagents
```

## Notes

- The transcript does not store the agent's private reasoning. The architect judges each decision by what the agent did and what it said, and it flags decisions with no stated reason as implicit.
- The architect has Bash so that it can inspect diffs and files. It is told to stay read-only, but nothing enforces that.
- It runs on `model: opus`. Change this to `inherit` in `agents/architect.md` for cheaper, faster reviews.

## License

BSD 3-Clause. See [LICENSE](../../LICENSE) at the repository root.
