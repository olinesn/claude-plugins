---
name: retro
description: A look back across sessions at how the architect's reviews went - which findings were carried out, which were not, which questions went unanswered, the problems that keep coming back, and, from audits, how each reviewer model's findings hold up - with recommendations for standing rules and for the reviewer itself. Reads the reviews recorded in the agent registry. Use when the user says /architect:retro, asks how the architect's reviews have been doing, or asks for a retro across sessions. Optional argument - how many days back (default 7).
---

# Architect retro

A review looks at one session. The retro looks at all the reviews recorded in the agent registry over a period, and the loops loopguard recorded there, to find what one review can't see: advice that keeps being adopted and not carried out, the same problem in several sessions, and where the reviewer itself is weak.

## Steps

1. **Gather the reviews.** Days back: the argument if it is a number, else 7. Write the file with `mktemp`, which uses the session's own temporary folder (`$TMPDIR`) when it has one: On Windows, where `python3` can be the Microsoft Store's shortcut that runs no Python, use `python` in its place.
   ```
   A=$(ls -d ~/.claude/plugins/cache/*/agentops/*/ 2>/dev/null | sort -V | tail -1)
   A=${A:-$(ls -dt ~/.claude/plugins/synced/*/agentops*/ 2>/dev/null | head -1)}   # synced from claude.ai
   F=$(mktemp "${TMPDIR:-/tmp}/architect-retro-XXXXXX")
   python3 "${A}skills/ops/scripts/agentops.py" reviews --days <days> --json > "$F"
   L=$(mktemp "${TMPDIR:-/tmp}/architect-retro-loops-XXXXXX")
   python3 "${CLAUDE_SKILL_DIR}/scripts/loops.py" --days <days> --reviews "$F" > "$L"
   D=$(mktemp "${TMPDIR:-/tmp}/architect-retro-drafts-XXXXXX")
   python3 "${CLAUDE_SKILL_DIR}/scripts/drafts.py" > "$D"
   ```
   The second file holds the loops loopguard recorded in the period (its "you are going in circles" notes, its stops and the loops that cleared), each linked to its session's reviews; it is empty when loopguard isn't installed. The third lists the user's open draft pull requests whose description carries a question for them, with how long each has waited, whatever the period. It needs only `gh`, signed in.

   If agentops isn't installed or has no registry, say that the retro needs the agentops plugin and a registry. If the period has neither reviews nor loops, say so. Either way, list the waiting drafts yourself, as `Drafts waiting on you` in the retro agent's report format does (the link, how long, the question), or say why they couldn't be read (`failed`), and stop.

2. **Spawn the retro agent** with the Agent tool: `subagent_type: "architect:retro"` (or `"retro"`), `model: "opus"`, `effort: "high"`, `run_in_background: false`. The whole brief is:
   ```
   Reviews: <the file from step 1>
   Loops: <the loops file from step 1>
   Drafts: <the drafts file from step 1>
   Agentops: <path to agentops.py>
   Days: <days>
   ```
   - **If the result says the report "was delivered to you as a message",** the report isn't in the result: it arrives as a separate hand-back message from that agent (`<agent-message from="…">`), often while you are still in this turn. That message is the report. Wait for it; "delivered" is not done.

3. **Relay and respond.** Show the retro's report in full, in chat, even when the app also shows it as a "Report from subagent" card: a scheduled run's report is read later, from the session's messages. Then an **Executor response**, one line per recommendation: *adopt*, *decline* (with the reason) or *needs your call*. A recommendation that changes a plugin, a skill or the user's CLAUDE.md is *needs your call*.

4. **Record the retro**, before asking anything, so a question nobody answers can't hold up the record: `agentops event review.retro --data-file <file>` with `days`, the summary's numbers (`reviews`, `findings`, `follow_through`, `questions_answered`, and from the loops file `loops`, `escalated`, `cleared`) and the recommendations (one line each). Skip silently if agentops has no registry.

5. **Ask about the needs-your-call ones.**
   - **The user started this retro in the session** (they typed `/architect:retro`): ask with AskUserQuestion, at most 3, recommended option first.
   - **A scheduled task or another session started it**, so nobody is there to answer: don't use AskUserQuestion, which would leave the session waiting. End the report with the questions written out instead, recommended option first, and stop.

## Running it every week

Ask Claude to create a scheduled task that runs `/architect:retro` weekly in a session with the registry attached; the report then waits for you each week. The registry is private, and the retro's report stays in that session.
