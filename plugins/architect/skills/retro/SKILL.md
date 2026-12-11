---
name: retro
description: A look back across sessions at how the architect's reviews went - which findings were carried out, which were not, which questions went unanswered, and the problems that keep coming back - with recommendations for standing rules and for the reviewer itself. Reads the reviews recorded in the agent registry. Use when the user says /architect:retro, asks how the architect's reviews have been doing, or asks for a retro across sessions. Optional argument - how many days back (default 7).
---

# Architect retro

A review looks at one session. The retro looks at all the reviews recorded in the agent registry over a period, to find what one review can't see: advice that keeps being adopted and not carried out, the same problem in several sessions, and where the reviewer itself is weak.

## Steps

1. **Gather the reviews.** Days back: the argument if it is a number, else 7.
   ```
   A=$(ls -d ~/.claude/plugins/cache/*/agentops/*/ 2>/dev/null | sort -V | tail -1)
   python3 "${A}skills/ops/scripts/agentops.py" reviews --days <days> --json > /tmp/architect-retro-$$.json
   ```
   If agentops isn't installed or has no registry, say that the retro needs the agentops plugin and a registry, and stop. If the summary shows no reviews in the period, say so and stop.

2. **Spawn the retro agent** with the Agent tool: `subagent_type: "architect:retro"` (or `"retro"`), `model: "opus"`, `effort: "high"`, `run_in_background: false`. The whole brief is:
   ```
   Reviews: /tmp/architect-retro-<pid>.json
   Agentops: <path to agentops.py>
   Days: <days>
   ```

3. **Relay and respond.** Show the retro's report in full. Then an **Executor response**, one line per recommendation: *adopt*, *decline* (with the reason) or *needs your call*. A recommendation that changes a plugin, a skill or the user's CLAUDE.md is *needs your call*; ask about those with AskUserQuestion (at most 3, recommended option first).

4. **Record the retro:** `agentops event review.retro --data-file <file>` with `days`, the summary's numbers (`reviews`, `findings`, `follow_through`, `questions_answered`) and the recommendations (one line each). Skip silently if agentops has no registry.

## Running it every week

Ask Claude to create a scheduled task that runs `/architect:retro` weekly in a session with the registry attached; the report then waits for you each week. The registry is private, and the retro's report stays in that session.
