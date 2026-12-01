---
name: review
description: Bring in the architect, an outside agent with no stake in the work, to review how this session is carrying out its task. It reports ways to get there faster and blind spots or tradeoffs nobody named. Use when the user says /architect:review or /architect, asks for an architect review, or asks for a fresh set of eyes on how the work is going. Also offer it to the user in one line, without running it, at these points: right after writing a plan and before building most of it; after going around the same problem two or three times; and before declaring a multi-step build done. Optional argument is a focus, e.g. "the retry design" or "retro".
---

# Architect review

The aim is a review that is **not anchored on your own view**. The architect reads the session transcript itself, so your part is only to start it and then respond to it.

## Steps

1. **Show the header first, before anything else.** If `~/.claude/architect-header.txt` exists (`cat ~/.claude/architect-header.txt 2>/dev/null`), your first output in this turn is its contents, verbatim, in a plain code block (no language tag), so it keeps its alignment, then one line saying the architect is reviewing the session and its report follows when it finishes. Write this text before you start the architect, so the user sees it while the review runs. If the file doesn't exist, skip the header and say only that one line.

2. **Spawn the architect** with the Agent tool: `subagent_type: "architect:architect"` (or `"architect"` if that is how it appears in your agent list) and `run_in_background: false`. Do **not** use a fork, because a fork inherits your reasoning and your blind spots. The whole brief is:

   ```
   Working directory: <cwd>
   Digest script: ${CLAUDE_SKILL_DIR}/scripts/digest.py
   Focus: <the skill argument, or "general review">
   ```

   Do not add your assessment, a summary, your plan's reasons or findings you expect. The architect builds the digest and takes the user's goal from the transcript itself. If the architect reports that it could not find the transcript, run it again with `Transcript: ~/.claude/projects/<cwd-slug>/<session-id>.jsonl` added to the brief.

3. **Relay and respond.** Don't repeat the header. Show the user the architect's report in full; do not summarize it. Then add a short section, **Executor response**, with one line for each finding: *adopt*, *decline* (with the reason) or *needs your call*. Be honest: if a finding is right, say so plainly.

4. **Do not change course on your own.** Speed-ups and fixes that keep the scope the same and that you marked *adopt* can be applied right away. Anything that changes the scope or the approach, or is listed under "Questions for the user", waits for the user's answer.
