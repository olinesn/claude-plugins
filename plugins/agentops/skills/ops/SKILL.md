---
name: ops
description: The agent registry and its tools. Publish agents, skills, workflows and policies as versioned entries; look up or compare their versions; see session traces and metrics (sessions, tokens, cost, agents, mutation scores, red-team verdicts, PRs, loops); hold a run to a spending limit; record an outcome; run a workflow from the registry. Use when the user says /agentops:ops, asks about the registry, traces, metrics, what sessions or agents cost, or how agents have been doing, wants to publish or compare agent versions, or wants to run a registered workflow.
---

# agentops

The CLI is `python3 ${CLAUDE_SKILL_DIR}/scripts/agentops.py <command>`, called **`agentops`** below. Its data lives in the user's private registry repo; `~/.agentops/config.json` says where the clone is. Tell the user what you ran and what it showed.

On Windows, where `python3` can be the Microsoft Store's shortcut that runs no Python, use `python` in its place.

## First time on a machine

```bash
agentops init --remote https://github.com/<owner>/agent-registry
```

It clones the registry (or starts it if empty) and writes the config. In a cloud session the registry repo must be attached to the session, or nothing can be pushed. `agentops doctor` checks the whole setup:
- the registry clone it actually uses (in a cloud session, its own clone), and whether its remote can be reached;
- that the clone is on the remote's default branch, since traces committed on any other branch are pushed where nothing reads them;
- that nothing is left unpushed;
- the installed plugins, and whether any is behind its marketplace as last fetched;
- the model and effort this session's replies ran on;
- whether the hooks have run, and whether the last one failed. At session start the plugin also says, in the session, when no registry is set up and so nothing is traced. Traces are still written into the local clone, and `agentops sync` pushes them once the repo is attached.

## Registry

- `agentops publish <plugins repo>` records every `plugins/*/agents/*.md`, skill folder, `workflows/*.json` and `CLAUDE.md` as `name@version`, with the plugin's version as the version. Versions are **immutable**: the same version with different content is refused, and the fix is to bump the plugin's version. Run it after each merge, from the plugins repo's default branch with nothing uncommitted, then `agentops sync`. It refuses anything else, because a version published from a work in progress wouldn't match what's released under that version. `--allow-unreleased` overrides this, for experiments in a throwaway registry.
- `agentops ls [agent|skill|workflow|policy] [--all]` lists entries.
- `agentops show <name>[@<version>]` prints one.
- `agentops diff <name>@<a> <name>@<b>` compares two versions.

## Traces

**Which sessions are traced** is set in the registry's `agentops.json`, so every machine follows the same rule:
- `agentops policy --trace-repos "olinesn/*"` traces only sessions in those repos. Patterns work as in a shell, and `none` stands for sessions outside a GitHub repo. A cloud session's repo is read from its remote, a local proxy to GitHub (`http://local_proxy@127.0.0.1:<port>/git/<owner>/<repo>`), so it is named as on GitHub.
- `agentops policy --trace-all` traces everything, which is also what happens when there's no policy.
- `agentops prune` removes the traces of sessions the policy no longer covers. Git history keeps them.
- **Every session start pulls the registry**, so a policy set on one machine applies on the others from their next session. A sync after a prune elsewhere accepts the deletions.

Within the policy, the plugin's hooks save a trace of each session automatically:
- **Each turn (Stop):** the session's trace is updated in the local clone.
- **At the end (SessionEnd), or when the last push is over 15 minutes old:** the trace is committed and pushed. **In a cloud session it's pushed every turn**, because its container can be reclaimed at any time without a SessionEnd.
- **In a cloud session, agentops works in its own clone** (`~/.agentops/registry`, made once from the configured registry's remote), never in the checkout the config names. That checkout is often the repo the session itself works in, and the environment's Stop check flags any change there, so writing traces into it set off a false "unpushed commit" alarm every turn. A session the app starts also has that checkout on a branch of its own, so traces committed there went to that branch instead of `main`. The checkout is left as it was (it can fall behind; `agentops` commands read the clone). `AGENTOPS_REGISTRY` still overrides this.
- **The clone is a depth-1 clone** (only the current files: about 6.5 MB and under 2 s today, against 26 MB for the full history), made in a temporary folder and moved into place, within the hooks' time limits. If it can't be made, the session uses the checkout that turn and `hook.log` says why.

A trace holds the numbers (time, tokens, models, tools, errors, the skills and subagents used, and the versions of the installed plugins) plus a **redacted digest** of the transcript, stored as an object. Raw transcripts are never stored. Hook problems go to `~/.agentops/hook.log` and never fail the session.

The hooks also carry the **in-lab rule** (`hooks/in-lab.md`, with or without a registry): every session gets it at start; a final message that reads like a wrap-up but has no `In the lab:` section is sent back once, to add the section if a step is open (and nothing if none is); and a cloud session's first call to archive itself is held once, for the same check. A session with no open step writes nothing about it. Archiving another session is never held.

`agentops trace --session <id>` traces a session by hand.

`agentops reviews [--days N] [--json]` lists the architect plugin's recorded reviews (`review.run` events): each finding with its severity, confidence, the executor's verdict and what a later review of the same session found became of it, plus the follow-through rate (adopted findings carried out, of those checked) and the share of questions the user answered, and, from audits, how each reviewer model's findings held up when an arbiter checked them (the share upheld and overturned, and its unique upheld findings per audit). A review that a `review.exclude` event names, such as a fresh-session check's, is left out of both and of metrics. `agentops metrics` shows the same in one line. `agentops event <type> --data-file <file>` records an event whose data is too long for `--data`.

`agentops effort [<session id>]` shows which model, effort and per-turn effort each reply actually ran on, for the session and each of its subagents, read from the transcript (default: this session; `--transcript <path>` for a file). Use it to check that an effort chosen in the app reached the session.

Each trace also keeps, for every subagent, the effort it was asked to run at (`effort`) and the models and efforts its replies actually ran on (`ran_on`), so a check can read them from the registry without the transcript.

`agentops fresh-check --marker <text> --plugins-repo <clone>` checks what a fresh session's architect reviews left in the registry: recorded, numbered, shown and answered by id, on the mode's model and effort, with the newest plugins. The plugin's `fresh-check` skill (`/agentops:fresh-check`) starts that session and runs it.

## Cost, and a spending limit

All in dollars at API list prices (`costs.py` has the table and the day it was checked); a subscription pays in usage limits instead.

- `agentops cost [--days N] [--json]` (7 days by default): what sessions and their agents spent in that period, in all, by project and by technique (the architect's reviewers, the red team's agents…), the dearest sessions, and the runs held to a limit. The sessions' own part is separate from their agents': it is usually most of the total. Sessions traced before 0.1.31 have no cost by day: those that started in the period are estimated in full, and the report says how many older ones were active in it and aren't counted.
- `agentops cost --session [<id>]`: one session now, from its transcript, with each agent's part (default: this session).
- `agentops budget start --limit <dollars> --for <technique>`: a limit for a run in this session, from now on, the session's own tokens included. A hook checks it each time the session starts an agent, or sends a message that starts a finished one again: from 80% it tells the session, and past the limit it refuses until the user raises it (`budget raise --limit`) or stops it (`budget stop`, which records what the run cost). It counts agents at work for what they are still expected to cost, and says "Not yet" to one more when together they could pass the limit: wait until some finish, and start it again; that needs no word from the user. An agent is expected to cost what nine in ten of its kind did in this session (same type and model, and for general-purpose agents the same description up to the first comma), or, for a kind that hasn't finished here yet, $6 on Fable, $4 on Opus, $1 on Sonnet and $0.10 on Haiku. So start one or two of a new kind first, and the rest once those finish. `agentops budget` alone shows what is spent and what the agents at work are expected to add, and exits 3 past the limit. Only the user sets or raises a limit. The red-team, fuzz and mutation skills use it. It can't stop agents already running or the session's own work, and doesn't count a session started with `start_session`. `dev/live-budget.sh` in the plugins repo tries it in a real session.

## Metrics

`agentops metrics [--days N] [--json]` reports:
- sessions, hours and tokens, by project and model;
- tool use and the tool error rate;
- the cost, in all and by technique (`agentops cost` has the details);
- each agent's runs, median time, output tokens and error rate;
- how often each skill was used;
- outcome metrics from events;
- loopguard's records: first notes, stops (told the session to stop) and clears (the session got past the loop), in all and by kind and repo (`unknown` outside a GitHub repo). These count records; `/architect:retro` counts the loops themselves.

## Recording outcomes (events)

Tools and skills record their outcomes so metrics can follow them over time:

| Event | Data | Recorded by |
|---|---|---|
| `mutation.run` | `target`, `score`, `caught`, `scored`, `survived`, `tests` | `/mutation:run`, after its report |
| `redteam.finding` | **all required:** `id` (e.g. `inputs-1`), `lens`, `severity` (S1–S4), `verdict` (`confirmed`, `rejected`, `duplicate` or `needs-human`), `area` (the area attacked) | `/redteam:attack`, after the verifier |
| `review.run` | **required:** `architect` (its version), `mode`, `reviewer` (`{"model", "effort"}`), `findings` (each with `id`, `kind`, `severity`, `confidence`, `claim` and `verdict`: `adopt`, `decline` or `needs-your-call`); **when there is one:** `focus`, `second_opinion` (deep reviews), `grades` (audits: one per reviewer the arbiter judged, each with `model`, `effort` and the counts `findings`, `upheld`, `overturned` and `unique_upheld`, where upheld plus overturned is at most findings and unique_upheld at most upheld; `reviewer`, its letter, optional; an outside opinion's grade has its model's name as `model` and `outside` as `effort`), `followup` (each with `finding` and `status`: `done`, `not done`, `not followed`, `answered`, `still open` or `moot`) | `/architect:review`, after its report |
| `review.exclude` | **all required:** `review` (a `review.run` event's id), `reason` | `agentops fresh-check`, for the test reviews it checked; by hand for any other test review |
| `loop.detected`, `loop.escalated` | **required:** `kind` (any text: `command`, `tool`, `error`, `edit` and kinds loopguard adds later), `level`, `count`, `sig` (the loop's signature); **when there is one:** `err_sig`, `label`, `repo` (`owner/name`), `also` (another session's loop event) | loopguard's hook, at a loop's first note and at its stop |
| `loop.cleared` | **required:** `kind`, `sig`, `attempts`; **when there is one:** `label`, `repo` | loopguard's hook, when the session gets past the loop |
| `pr.opened` | `url`, `repo`, `source` (mutation, redteam, …) | whoever opened it |

Record one with `agentops event <type> --set key=value ...`, or pass `--data '<json>'` or `--data-file <file>`. Then run `agentops sync`.

**`redteam.finding`, `review.run`, `review.exclude` and the `loop.*` types are checked**, because metrics and `agentops reviews` count them: a record that lacks a required field, has one of the wrong type, or a verdict or status not in the lists above is refused, nothing is recorded, and the command exits non-zero with a message naming each field (`findings[1].verdict`) and the shape the type takes. Fix the data and record it again. Other event types are free-form. Findings recorded before this check may have no verdict: metrics shows them as `no verdict` and leaves them out of the confirm rate.

## Open pull requests

The plugin's `prs` skill (`/agentops:prs`) prints one line per open PR in a repo: draft or not, how far behind its base, each required check, mergeability and a verdict. **Run it every time the owner says a PR was merged, and at each check-in while PRs you opened are open**, so you find a PR that fell behind or failed a check before the owner has to tell you. Its skill says how.

## Workflows (orchestration)

`agentops run <workflow>[@<version>] -i key=value ... [--dry-run]` runs a registered workflow.
- **Steps run in order of `needs`.**
- **`foreach` / `foreach_json`** fan a step out over items in parallel, filtered by `where`, capped by `max_items` and `max_parallel`.
- **Each item is a headless `claude -p` call** whose system prompt is the registered agent's text, with that agent's tools and model, **pinned to the exact registry version**.
- **Outputs feed later prompts** through `{{steps.<id>.result}}`.
- **Each step's session is traced and linked to the run**, and the run record goes in `runs/`.

Always do a `--dry-run` first and show the user the plan: workflows can start many agents. The first workflow is `redteam:attack`.
