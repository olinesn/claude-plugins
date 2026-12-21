---
name: review
description: Bring in the architect, an outside agent with no stake in the work, to review how this session is carrying out its task. It reports ways to get there faster and blind spots or tradeoffs nobody named, checks what became of the last review's findings, and records the review so its follow-through can be measured. Use when the user says /architect:review or /architect, asks for an architect review, or asks for a fresh set of eyes on how the work is going. Also offer it, without running it, at these points: when asking the user to approve a plan, as one of the choices ("Review the plan first"); after going around the same problem two or three times; and before marking a pull request ready or asking the user to merge it (or, with no pull request, before declaring a multi-step build done), not after it is merged. Optional argument: a mode (quick, deep or audit) and/or a focus, e.g. "deep the retry design", "quick" or "retro". Run an audit only when the user asks for one; never offer it.
---

# Architect review

The aim is a review that is **not anchored on your own view**. The architect reads the session transcript itself, so your part is only to start it, respond to it and record it.

## Steps

1. **Say the review has started, first, before anything else.** Your first output in this turn is one line saying the architect is reviewing the session (and in which mode, step 2) and its report follows when it finishes. **In deep and audit modes only,** put the header above that line: if `~/.claude/architect-header.txt` exists (`cat ~/.claude/architect-header.txt 2>/dev/null`), its contents, verbatim, in a plain code block (no language tag), so it keeps its alignment. Quick and standard reviews skip the header: you type it out yourself, which delays the review by about 20 seconds. Write this before you start the architect, so the user sees it while the review runs.

2. **Pick the mode** from the argument's first word: `quick`, `deep` or `audit`; anything else is the focus, in **standard** mode.

   | Mode | For | Architect's model and effort |
   |---|---|---|
   | quick | a routine checkpoint | `model: "sonnet"`, `effort: "medium"` |
   | standard | most reviews | `model: "opus"`, `effort: "high"` |
   | deep | a plan that is costly to undo, or work that went wrong | `model: "fable"`, `effort: "high"`, plus a second opinion (step 4) |
   | audit | only when the user asks for one: a check of the session's work and of both deep reviewers' (and the outside opinion's, where this machine runs one) | `model: "fable"`, `effort: "high"`, plus a second opinion (step 4), then the arbiter on `model: "fable"`, `effort: "xhigh"` (step 4b) |

   With no mode given, use standard; when the session is about to build a plan that would be costly to undo, offer deep instead in one line, and go ahead with standard if the user doesn't take it up. Never offer an audit, or start one, on your own initiative: it adds a third agent, on Fable at Extra, to a deep review, and runs only when the user asks for it.

3. **Spawn the architect** with the Agent tool: `subagent_type: "architect:architect"` (or `"architect"` if that is how it appears in your agent list), the mode's `model` and `effort`, and `run_in_background: false`. Do **not** use a fork, because a fork inherits your reasoning and your blind spots. The whole brief is:

   ```
   Working directory: <cwd>
   Digest script: ${CLAUDE_SKILL_DIR}/scripts/digest.py
   Mode: <quick | standard | deep>
   Focus: <the focus, or "general review">
   ```

   In an audit, the two reviewers get exactly deep's brief, `Mode: deep`, and both calls the same description, `Audit reviewer`: a description that says which is which would reach the arbiter in each report's notification (the digest hides it too). Do not add your assessment, a summary, your plan's reasons or findings you expect. The architect builds the digest and takes the user's goal from the transcript itself. If the architect reports that it could not find the transcript, run it again with `Transcript: ~/.claude/projects/<cwd-slug>/<session-id>.jsonl` added to the brief.

   - **If the result says the report "was delivered to you as a message",** the report is not in the result: it arrives as a separate hand-back message from that agent (`<agent-message from="…">`), often while you are still in this turn. That message is the report: read it there. The app shows it to the user in full as a "Report from subagent" card. "Delivered" is not done: step 5 still applies.
   - **If it comes back as started in the background anyway,** wait for its report: do no other work on the task and change no files until the report arrives, then go on.
   - **If no architect agent type is in your agent list,** the plugin isn't installed where this session runs (common in a fresh cloud session). Say so in one line, with the fix: install it with `/plugin install architect@olinesn-tools`, or for cloud sessions add it to the environment's setup script. Don't stand in for it with another agent type and the rubric: the user should know which reviewer they got.

4. **Deep and audit modes: a second opinion.** Start a second architect in the same message as the first, with the same brief, `model: "opus"`, `effort: "high"` and `run_in_background: false`, so the two run side by side on different models and neither sees the other. **In an audit,** that is all for now: wait until both reports are back (a report handed back as a message counts once its message arrives), say nothing about them, and go to step 4b. **In deep mode,** show the first report in full (step 5); after it, add a short **Second opinion** section: the ids of the first report's findings the second reviewer also raised ("agreed: R2.C1, R2.S2"), then each finding only the second reviewer raised, one line each, renumbered `R<n>.X1`, `R<n>.X2` and so on, with its severity and confidence. Findings both raised are the most reliable; say so where it matters.

   **An outside opinion, in deep and audit modes, and only where this machine turned it on.** In the same message, also run `python3 ${CLAUDE_SKILL_DIR}/scripts/outside_opinion.py --mode <deep or audit> --focus "<focus>"`, with the Bash call's `timeout` at `600000` (a local model can take minutes; the script stops itself at 570 s). It prints `off` unless the user has named an outside reviewer on this machine (see the README); then say nothing about it. Otherwise it prints that reviewer's report. **In deep mode,** add an **Outside opinion** section the same way as the second opinion (agreed ids, then its own findings as `R<n>.O1`, `R<n>.O2`…, all marked inferred unless the digest shows them). **In an audit,** say nothing about it yet: it is a third report, which the arbiter judges and grades with the other two, blind. If it fails, say so in one line (in an audit, after the arbiter's report). Never turn it on or name a reviewer yourself: unless it runs on the user's own machines, it sends the session's record to another company.

   On Windows, where `python3` can be the Microsoft Store's shortcut that runs no Python, use `python` in its place.

4b. **Audit only: the arbiter.** Once both reports are back (and the outside opinion's, where it ran), and before you show, weigh or answer any of them:

   1. Write the arbiter's digest: `python3 ${CLAUDE_SKILL_DIR}/scripts/digest.py --arbiter`, from the working directory. It prints `wrote <file> (…)`: a temp file named `arbiter-digest-….md`, with the reports at the end as Reviewer A, B (and C) and who wrote which hidden. Don't open it: the arbiter has no shell, so this file is its view of the session, and the architect plugin's hook lets it read no other digest.
   2. Start the arbiter with the Agent tool: `subagent_type: "architect:arbiter"` (or `"arbiter"`), `model: "fable"`, `effort: "xhigh"`, `run_in_background: false`. The whole brief is:

   ```
   Working directory: <cwd>
   Digest: <the file digest.py wrote>
   Digest script: ${CLAUDE_SKILL_DIR}/scripts/digest.py
   Mode: audit
   Focus: <the focus, or "general review">
   ```

   - Add nothing: no view of the reports, and no word of which model wrote which. It reads the reports from its digest, in random order, with the models hidden, and checks the facts in contested and important findings against the record and the repository before it weighs any reviewer's reasoning. It has Read, Grep and Glob, no shell: what only a command could show (git history, a pull request's state on GitHub) it can check only where the digest shows that command's output.
   - The arbiter runs before you answer any finding, so your answers are to its list, and the next review is what checks how you handled them.
   - Its report is the one list: its own ids (`R<n>.C1`…), each citing the reviewers' findings it keeps (`A:C1`, `B:S2`, `C:C1`), the findings it overturned, and a grade for each reviewer.
   - Hand-back messages, and an architect type missing from your agent list, work as in step 3.

5. **Relay and respond.** Don't repeat the header. Where the report arrived decides how it reaches the user:
   - **In the Agent result:** show it to the user in full; do not summarize it.
   - **As a hand-back message** (step 3): the app already shows it in full as a "Report from subagent" card, so don't paste it again. Say in one line that the full report is in that card.
   - **Answer it in your turn's closing message**, the one that ends the turn with no tool call. When the report arrives with nothing else left to do in this turn, that is your next message. When you go on working, write the answer at the end, not in a message that also runs a command: in the app, words written beside a tool call can reach the transcript only as a short status update. On 18 December a fresh cloud session answered right before a command, as it was told; the transcript kept a 196-character status update without the finding ids, and only its closing message answered every id. Don't end the turn without it, either: in fresh-session checks on 11 December, sessions recorded every hand-back review and went on, and in one of them the user never saw an answer to 5 of its 6 findings.

   In deep mode, the same goes for each of the two reports. **In an audit,** only the arbiter's report is relayed this way: say in one line that the two reviewers' reports are in their cards (or, if they came back in the Agent result, that you can show them on request) for reference; don't paste or answer them. Then run `python3 ${CLAUDE_SKILL_DIR}/scripts/digest.py --audit-key` and say in one line which model was Reviewer A, which B (and which C, the outside opinion, where it ran).

   Either way, always add a short section, **Executor response**, even for a single minor finding: one line per finding, by its id (including the lines under "Since the last review" and any second-opinion findings; in an audit, the arbiter's ids only): *adopt*, *decline* (with the reason) or *needs your call*. Follow-ups under "Since the last review" that are done may share one line ("Done: R1.C4, R1.C5, R1.S2"); give one line each only to those not done, not followed or still open. Never fold the findings into a summary sentence instead: the user needs each id and your answer to it. With no findings, say so in one line. Be honest: if a finding is right, say so plainly.
   - **Check before you adopt.** If a finding rests on a fact you can check in a command or two, check it first and say what you found. Decline a finding whose fact turns out wrong, and say so.
   - **"Adopt for next time" needs a home.** A lesson for later sessions counts as adopted only once it is written where they will read it. If it concerns this project or how the user likes to work, add it to the project's or the user's memory or CLAUDE.md now, and name the file. If it concerns a plugin, skill or shared script, name the file it should change and mark it *needs your call*, so the user can send it to whoever maintains that file.

6. **Ask the user's questions as choices.** Put the report's "Questions for the user" and every *needs your call* item into one question to the user with the AskUserQuestion tool, if you have it. Ask at most 3 questions in plain words, with your recommended option first and marked "(Recommended)". If there are more, list the rest after it under **Still open**. The next review checks whether they were answered. Without AskUserQuestion, end your message with the same questions as a numbered list, each with its options.

7. **Record the review**, with the verdicts you will give in your Executor response (step 5), in the agent registry, if agentops is set up, so its follow-through can be measured (`agentops reviews`, and `/architect:retro` across sessions). Write the record to a file and pass it with `--data-file`:

   ```
   A=$(ls -d ~/.claude/plugins/cache/*/agentops/*/ 2>/dev/null | sort -V | tail -1)
   python3 "${A}skills/ops/scripts/agentops.py" event review.run --data-file /tmp/architect-review-$$.json
   ```

   The file holds one JSON object: `architect` (this plugin's version, from `${CLAUDE_SKILL_DIR}`'s path), `mode`, `focus`, `reviewer` (`{"model", "effort"}`), `second_opinion` (`{"model", "agreed": [ids], "added": n}`, deep only; with an outside opinion also `"outside": {"command": "<its first word>", "agreed": [ids], "added": n}`), `findings` (one per finding, second-opinion ones included: `{"id", "kind": correction|speedup|tradeoff|question|model|reusable, "severity", "confidence", "claim": "<one line, at most 120 characters, no secrets>", "verdict": adopt|decline|needs-your-call}`) and `followup` (one per line under "Since the last review": `{"finding": "<id>", "status": done|not done|not followed|answered|still open|moot}`). **An audit's record** has `mode: "audit"`, the arbiter as `reviewer` (`{"model": "fable", "effort": "xhigh"}`), the arbiter's findings and follow-ups only, no `second_opinion`, and `grades`: one per reviewer, from the arbiter's grade table, with the model and effort `--audit-key` printed: `{"reviewer": "A", "model": "opus", "effort": "high", "findings": n, "upheld": n, "overturned": n, "unique_upheld": n}`. An outside opinion's grade has the name `--audit-key` gives as its `model` and `"outside"` as its `effort`. `/architect:retro` compares the grades across audits. If agentops isn't installed or has no registry, skip this step silently. Run the recording command on its own: when the hook holds it, nothing else in the same Bash call runs either. Since the answer belongs in your closing message and the command must run before it, the hook will usually hold it, and that is harmless. If this plugin's hook holds the command ("Not recorded yet", naming finding ids), those findings have no answer in your messages since the report, as the transcript has them. When it adds "but saved", don't run the command again: go on, and in your closing message write one line saying the full report is in its card (if the report came back as a message), then the Executor response, one line per finding by its id. The plugin records the review when your turn ends, once your messages answer every id, and asks once more if one is still missing. On 18 December a session that answered mid-turn instead, as the hold then asked, left only a status update without the ids; its closing message answered them, and both records were written at the turn's end. When the hold doesn't say "saved" (the hook couldn't read the whole record), write the missing lines in your closing message and run the command again at the start of your next turn. If you believe you already answered them, check before you argue with the hook: the hook and the user see your text and your status updates, never your reasoning. List each assistant block's type in the session's `.jsonl` since the report, `thinking` included, and look for the ids in `text` blocks and in status updates (`thinking` blocks whose base64 `signature` decodes to bytes holding `narration`; reasoning holds `thinking` there). In one session on 15 December, three Executor responses were status updates, which the hook didn't read yet; the session retried the record four times unchanged and blamed the app, and a later review, not telling status updates from reasoning, wrongly found them to be reasoning. If agentops refuses the record ("review.run not recorded", listing the fields that are missing or wrong), here or at the turn's end, fix the file and run the command again; if it fails for any other reason, say so in one line. With no registry on the machine, the turn's end leaves a saved record as it is, without a word, and records it at a later turn's end if one is set up.

8. **Do not change course on your own.** Speed-ups and fixes that keep the scope the same and that you marked *adopt* can be applied right away. Anything that changes the scope or the approach, or that went to the user in step 6, waits for the user's answer. When the user answers, do what they chose; if you later think a different choice is needed, ask again rather than quietly reversing it.
