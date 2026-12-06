---
name: review
description: Bring in the architect, an outside agent with no stake in the work, to review how this session is carrying out its task. It reports ways to get there faster and blind spots or tradeoffs nobody named, and checks what became of the last review's findings. Use when the user says /architect:review or /architect, asks for an architect review, or asks for a fresh set of eyes on how the work is going. Also offer it, without running it, at these points: when asking the user to approve a plan, as one of the choices ("Review the plan first"); after going around the same problem two or three times; and before marking a pull request ready or asking the user to merge it (or, with no pull request, before declaring a multi-step build done), not after it is merged. Optional argument is a focus, e.g. "the retry design" or "retro".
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

   - **If it comes back as started in the background anyway,** wait for its report: do no other work on the task and change no files until the report arrives, then go on to step 3.
   - **If no architect agent type is in your agent list,** the plugin isn't installed where this session runs (common in a fresh cloud session). Say so in one line, with the fix: install it with `/plugin install architect@olinesn-tools`, or for cloud sessions add it to the environment's setup script. Don't stand in for it with another agent type and the rubric: the user should know which reviewer they got.

3. **Relay and respond.** Don't repeat the header. Show the user the architect's report in full; do not summarize it. Then add a short section, **Executor response**, with one line for each finding (including each line under "Since the last review"): *adopt*, *decline* (with the reason) or *needs your call*. Be honest: if a finding is right, say so plainly.
   - **Check before you adopt.** If a finding rests on a fact you can check in a command or two, check it first and say what you found. Decline a finding whose fact turns out wrong, and say so.
   - **"Adopt for next time" needs a home.** A lesson for later sessions counts as adopted only once it is written where they will read it. If it concerns this project or how the user likes to work, add it to the project's or the user's memory or CLAUDE.md now, and name the file. If it concerns a plugin, skill or shared script, name the file it should change and mark it *needs your call*, so the user can send it to whoever maintains that file.

4. **Ask the user's questions as choices.** Put the report's "Questions for the user" and every *needs your call* item into one question to the user with the AskUserQuestion tool, if you have it. Ask at most 3 questions in plain words, with your recommended option first and marked "(Recommended)". If there are more, list the rest after it under **Still open**. The next review checks whether they were answered. Without AskUserQuestion, end your message with the same questions as a numbered list, each with its options.

5. **Do not change course on your own.** Speed-ups and fixes that keep the scope the same and that you marked *adopt* can be applied right away. Anything that changes the scope or the approach, or that went to the user in step 4, waits for the user's answer. When the user answers, do what they chose; if you later think a different choice is needed, ask again rather than quietly reversing it.
