---
name: compare
description: Compare the user's project with another open project that has the same goal, to surface choices nobody questioned. It can find such projects on GitHub first (the user picks one), then two agents each profile one project and a third compares them, with its claims checked in both projects' code. Use when the user says /architect:compare, or asks to compare their project with a similar one or to find out who else has built the same thing. It costs about 8 dollars, so never start it unasked; you may offer it in one line when the user wonders whether others solved the same problem differently. Optional arguments - the project's folder, "with" a GitHub repository or folder, and a focus.
---

# Architect compare

Two projects with the same goal, built apart, are a cheap way to see which choices were choices. This finds the other project if the user doesn't name one, profiles both without either profiler seeing the other project, and compares them.

What the user typed after `/architect:compare` is on the next line, after the colon: maybe a folder (without one, the project you are in), maybe `with` a repository or folder, maybe a focus.

ARGUMENTS: $ARGUMENTS

On Windows, where `python3` can be the Microsoft Store's shortcut that runs no Python, use `python`. If the architect's agents aren't in your agent list, the plugin isn't installed where this session runs: say so, and stop.

## Steps

1. **Write the need** in general words, 5 lines at most: what the program does, for whom, on what, and what makes it hard. It goes to an agent that searches GitHub with it, so no person, project, repository, machine or unpublished result in it. Read the project's README and enough else to get it right.

2. **Prepare the run,** with what else people call the project (a former name, a nickname in your instructions) as `--also`. Give `--ref origin/main` after a `git fetch` when the checkout may be behind.

   ```
   python3 "${CLAUDE_SKILL_DIR}/scripts/compare.py" prepare <project's folder> [--ref <ref>] [--also <name>]... <<'NEED'
   <the need>
   NEED
   ```

   It prints the run's folder (`<run>` below) and the names it keeps out of searches. **Show the user the need** in your next message, and go on: they can stop you. When they named the other project, nothing will be asked later, so say the price in that message too: **about 7 dollars for one, about 12 for two**, at API list prices.

3. **Find candidates.** Skip this when the user named the other project. Start one agent, `subagent_type: "architect:searcher"`, `model: "opus"`, `effort: "high"`, `run_in_background: false`, with this brief and nothing else, so not which project it is for:

   ```
   Need: <the need>
   Search command: python3 "${CLAUDE_SKILL_DIR}/scripts/github_search.py" --run "<run>"
   Focus: <the focus, in general words; leave the line out without one>
   ```

   Then print what it sent: `python3 "${CLAUDE_SKILL_DIR}/scripts/github_search.py" --run "<run>" log`.

4. **The user picks.** Show the whole group the searcher calls closest (a sentence or two each, with links, and what tells them apart), the rest of the candidates as one line each, and the queries as a short list. When it says the field is crowded, say so. Read the README of each of the closest yourself before you recommend one. Ask which one or two to compare, and say the price: **about 7 dollars more for one, about 12 for two**, at API list prices. That is the only question you ask. If the searcher found no close twin, say so and stop here; don't talk a weak match up.

5. **Make the copies and the headings.**

   ```
   python3 "${CLAUDE_SKILL_DIR}/scripts/compare.py" copies "<run>" <OWNER/REPO or folder> [<a second one>]
   ```

   It gives each project a letter at random. It copies a GitHub repository's main branch and names the branches changed last. When one of those looks like the work this need is about, and the main one is older or far behind, make the copy from it instead (`OWNER/REPO@BRANCH`); a run is copied once, so for that prepare a new run first. Write `<run>/headings.md`, a numbered list. These seven always: 1. Purpose, user, and what normal use looks like from the user's side. 2. Inputs and outputs. 3. The main design: its parts, and what runs where. 4. What happens when something fails, and what the user learns of it. 5. How it is tested. 6. Speed and size limits, with the machine they were measured on. 7. Install, dependencies, licence, signs of maintenance. Then up to six that this need calls for: the questions any program for it has to answer. Write them from the need, not from what you know of the user's project, and give each a line on what to look for.

6. **Profile both,** in one message: one agent for each letter, `subagent_type: "architect:profiler"`, `model: "opus"`, `effort: "high"`. The whole brief:

   ```
   Project: <letter>
   Copy: <its folder>
   Headings: <run>/headings.md
   Need: <the need>
   ```

   When both are done, save their reports: `python3 "${CLAUDE_SKILL_DIR}/scripts/compare.py" collect "<run>"`. If it says one lacks something, ask that agent once for the whole profile again with it in (SendMessage; its last message is what counts), and collect again.

7. **Compare.** One agent, `subagent_type: "architect:comparer"`, `model: "opus"`, `effort: "high"`; for two other projects, one agent for each pair with the user's:

   ```
   Projects: <letter> and <letter>
   Run: <run>
   Copies: <letter>: <its folder>; <letter>: <its folder>
   Need: <the need>
   Focus: <the focus; leave the line out without one>
   ```

   Don't say which is the user's, or what you expect. Then `collect` again.

8. **Tell the user,** with the letters turned back into names: the three differences that matter most to *their* project, in full (what each does, the evidence, the recommendation, the cheapest test); every other difference in one line; then the gaps in both and the note on licences. Link the comparison's file. Say which branch of the other project was read and how old it is, and name its newer branches: what they hold wasn't read. Say what else wasn't checked. For each difference their project could adopt, say whether it came up before, if you know. Change nothing in their project: what to take up is theirs to say.

   An agent's report that "was delivered to you as a message" is in that message; `collect` finds it either way.

9. **Record it,** if agentops is set up; otherwise skip this silently. Write a JSON file with `architect` (this plugin's version: `0.1.41`), `run` (the run's folder name), `other` (the public repository), `differences` (one each: `{"claim", "recommendation": adopt|other could adopt|each fits|test first, "checked": both|one|no}`, claims at most 120 characters), then:

   ```
   A=$(ls -d ~/.claude/plugins/cache/*/agentops/*/ 2>/dev/null | sort -V | tail -1)
   A=${A:-$(ls -dt ~/.claude/plugins/synced/*/agentops*/ 2>/dev/null | head -1)}   # synced from claude.ai
   python3 "${A}skills/ops/scripts/agentops.py" event compare.run --data-file <the file>
   ```
