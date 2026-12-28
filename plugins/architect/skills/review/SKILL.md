---
name: review
description: Bring in the architect, an outside agent with no stake in the work, to review how this session is carrying out its task. It reports ways to get there faster, blind spots and unnamed tradeoffs, and what became of the last review's findings. Use when the user says /architect:review or /architect, or asks for a fresh set of eyes. Also offer it, without running it, at these points: when asking the user to approve a plan, as one of the choices ("Review the plan first"); when asking the user to choose between ways of solving something new, or proposing one (approach mode: is a better way already known?); after going around the same problem two or three times; and before marking a pull request ready or declaring a multi-step build done. Optional argument: a mode (quick, approach, deep or audit) and/or a focus, e.g. "deep the retry design". Run an audit only when the user asks for one; never offer it.
---

# Architect review

The aim is a review that is **not anchored on your own view**. The architect reads the session transcript itself, so your part is only to start it, respond to it and record it.

What the user typed after `/architect:review` is on the next line, after the colon. Nothing there means no mode and no focus: a standard review.

ARGUMENTS: $ARGUMENTS

## Steps

1. **Say the review has started, first, before anything else.** Your first output in this turn is one line saying the architect is reviewing the session (and in which mode, step 2) and its report follows when it finishes. Write it before you start the architect (the same message will do), so the user sees it while the review runs.

   **In every mode but quick,** run the mode's command first, by itself. A picture at the top is the user's header for this kind of review: put it above your one line, verbatim, in a plain code block. The page it prints says how the mode differs from the steps here. A quick review has no header.

   ```
   cat ~/.claude/architect-header-standard.txt 2>/dev/null || true      # standard
   cat ~/.claude/architect-header-approach.txt 2>/dev/null; cat "${CLAUDE_SKILL_DIR}/approach-review.md"      # approach
   cat ~/.claude/architect-header-<mode>.txt 2>/dev/null || cat ~/.claude/architect-header.txt 2>/dev/null; date +%s; cat "${CLAUDE_SKILL_DIR}/deep-and-audit.md"      # deep, audit
   ```

2. **Pick the mode** from the argument's first word: `quick`, `approach`, `deep` or `audit`. With no argument, or any other first word, the mode is **standard**, and the argument is the focus.

   | Mode | For | Architect's model and effort |
   |---|---|---|
   | quick | a routine checkpoint | `model: "sonnet"`, `effort: "medium"` |
   | standard | most reviews | `model: "opus"`, `effort: "high"` |
   | approach | a way just chosen for something new, before it is built on | standard's |
   | deep | a plan that is costly to undo, or work that went wrong | `model: "fable"`, `effort: "high"`, plus a second opinion (step 4) |
   | audit | only when the user asks for one: a check of the session's work and of both deep reviewers' | `model: "fable"`, `effort: "high"`, plus a second opinion (step 4), then the arbiter on `model: "fable"`, `effort: "xhigh"` (step 4b) |

   When no mode is given and the session is about to build a plan that would be costly to undo, offer deep instead in one line, and go ahead with standard if the user doesn't take it up. Never offer or start an audit unasked.

3. **Spawn the architect** with the Agent tool: `subagent_type: "architect:architect"` (or `"architect"` if that is how it appears in your agent list), the mode's `model` and `effort`, and `run_in_background: false`. Do **not** use a fork, because a fork inherits your reasoning and your blind spots. The whole brief is:

   ```
   Working directory: <cwd>
   Digest script: ${CLAUDE_SKILL_DIR}/scripts/digest.py
   Mode: <standard, or: quick (at most three findings; none about model or effort unless critical)>
   Focus: <the focus, or "general review">
   ```

   Do not add your assessment, a summary, your plan's reasons or findings you expect. The architect builds the digest and takes the user's goal from the transcript itself. If the architect reports that it could not find the transcript, run it again with `Transcript: ~/.claude/projects/<cwd-slug>/<session-id>.jsonl` added to the brief.

   - **If the result says the report "was delivered to you as a message",** the report is not in the result: it arrives as a separate hand-back message from that agent (`<agent-message from="…">`), often while you are still in this turn. That message is the report: read it there. The app shows it to the user in full as a "Report from subagent" card. "Delivered" is not done: step 5 still applies.
   - **If it comes back as started in the background anyway,** wait for its report: do no other work on the task and change no files until the report arrives, then go on.
   - **If no architect agent type is in your agent list,** the plugin isn't installed where this session runs (common in a fresh cloud session). Say so in one line, with the fix: install it with `/plugin install architect@olinesn-tools`, or for cloud sessions add it to the environment's setup script. Don't stand in for it with another agent type and the rubric: the user should know which reviewer they got.

4. **Deep and audit modes only:** the second opinion, the outside opinion and (4b) an audit's arbiter, as `deep-and-audit.md` says. Quick and standard reviews go on to step 5. If the conversation was compacted during a deep review or an audit, print that file again by itself (step 1's `cat`, without its `date`) and keep the id already in the reviewers' briefs: a second id would split the review in two.

5. **Relay and respond.** Where the report arrived decides how it reaches the user:
   - **In the Agent result:** show it to the user in full; do not summarize it.
   - **As a hand-back message** (step 3): the app already shows it in full as a "Report from subagent" card, so don't paste it again. Say in one line that the full report is in that card.
   - **Answer it in your turn's closing message**, the one that ends the turn with no tool call. When the report arrives with nothing else left to do in this turn, that is your next message. When you go on working, write the answer at the end, not in a message that also runs a command: words written beside a tool call can reach the transcript only as a short status update, without the finding ids. Don't end the turn without it, either: a session that only records the review leaves the user with no answer.

   Either way, always add a short section, **Executor response**, even for a single minor finding: one line per finding, by its id (including the lines under "Since the last review"): *adopt*, *decline* (with the reason) or *needs your call*. Follow-ups under "Since the last review" that are done may share one line ("Done: R1.C4, R1.C5, R1.S2"); give one line each only to those not done, not followed or still open. Never fold the findings into a summary sentence instead: the user needs each id and your answer to it. With no findings, say so in one line. Be honest: if a finding is right, say so plainly.
   - **Check before you adopt.** If a finding rests on a fact you can check in a command or two, check it first and say what you found. Decline a finding whose fact turns out wrong, and say so.
   - **"Adopt for next time" needs a home.** A lesson for later sessions counts as adopted only once it is written where they will read it. If it concerns this project or how the user likes to work, add it to the project's or the user's memory or CLAUDE.md now, and name the file. If it concerns a plugin, skill or shared script, name the file it should change and mark it *needs your call*, so the user can send it to whoever maintains that file.

6. **Ask the user's questions as choices.** Put the report's "Questions for the user" and every *needs your call* item into one question to the user with the AskUserQuestion tool, if you have it. Ask at most 3 questions in plain words, with your recommended option first and marked "(Recommended)". If there are more, list the rest after it under **Still open**. The next review checks whether they were answered. Without AskUserQuestion, end your message with the same questions as a numbered list, each with its options.

7. **Record the review**, with the verdicts you will give in your Executor response (step 5), in the agent registry, if agentops is set up, so its follow-through can be measured (`agentops reviews`, and `/architect:retro` across sessions). If agentops isn't installed or has no registry, skip this step silently. In one message, write the record to a file and run the command that passes it with `--data-file`, as two calls, the file first: a message for each would re-read the whole conversation once more (on Windows, where `python3` can be the Microsoft Store's shortcut that runs no Python, use `python`):

   ```
   A=$(ls -d ~/.claude/plugins/cache/*/agentops/*/ 2>/dev/null | sort -V | tail -1)
   A=${A:-$(ls -dt ~/.claude/plugins/synced/*/agentops*/ 2>/dev/null | head -1)}   # synced from claude.ai
   python3 "${A}skills/ops/scripts/agentops.py" event review.run --data-file /tmp/architect-review-$$.json
   ```

   The file holds one JSON object: `architect` (this plugin's version: `0.1.42`), `mode`, `focus`, `reviewer` (`{"model", "effort"}`), `findings` (one per finding: `{"id", "kind": correction|speedup|tradeoff|question|model|reusable, "severity", "confidence", "claim": "<one line, at most 120 characters, no secrets>", "verdict": adopt|decline|needs-your-call}`) and `followup` (one per line under "Since the last review": `{"finding": "<id>", "status": done|not done|not followed|answered|still open|moot}`). A deep review's and an audit's records hold more (`deep-and-audit.md`).

   - **Give the recording command a Bash call of its own:** when this plugin's hook holds it, nothing else in the same Bash call runs either.
   - **The hook usually holds it** ("Not recorded yet", naming the finding ids with no answer in your messages since the report), because your answer comes later, in the closing message. That is harmless. When it adds "but saved", don't run the command again: go on, and in your closing message write one line saying the full report is in its card (if the report came back as a message), then the Executor response, one line per finding by its id. The plugin records the review when your turn ends, once your messages answer every id, and asks once more if one is still missing. When it doesn't say "saved" (the hook couldn't read the whole record), write the missing lines in your closing message and run the command again at the start of your next turn.
   - **If you believe you already answered them,** check before you argue with the hook or run the command again: the hook and the user see your text and your status updates, never your reasoning. In the session's `.jsonl` since the report, look for the ids in `text` blocks and in status updates (`thinking` blocks whose base64 `signature` decodes to bytes holding `narration`; reasoning holds `thinking` there).
   - **If agentops refuses the record** ("review.run not recorded", listing the fields that are missing or wrong), here or at the turn's end, fix the file and run the command again; if it fails for any other reason, say so in one line.

8. **Do not change course on your own.** Speed-ups and fixes that keep the scope the same and that you marked *adopt* can be applied right away. When it makes sense (it is more than wording), a change made on an *adopt* then gets its own quick review. Anything that changes the scope or the approach, or that went to the user in step 6, waits for the user's answer. When the user answers, do what they chose; if you later think a different choice is needed, ask again rather than quietly reversing it.
