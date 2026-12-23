# agentops

Your agent registry, object store, traces, metrics and a workflow runner, all kept in a **private git repo** that every machine and cloud session can reach. It needs no server and no database, just Python's standard library and git.

## Install

```
/plugin install agentops --marketplace olinesn/claude-plugins
```

Then, once per machine:

```bash
python3 ~/.claude/plugins/cache/olinesn-tools/agentops/*/skills/ops/scripts/agentops.py init --remote https://github.com/olinesn/agent-registry
```

A copy synced from your claude.ai account is in `~/.claude/plugins/synced/*/agentops*/` instead. A cloud environment's setup script runs before synced plugins arrive, so there run `init` from a clone of this repository, such as the marketplace's in `~/.claude/plugins/marketplaces/olinesn-tools/plugins/agentops/`.

## The pieces

| Piece | What it does | Where it lives in the registry repo |
|---|---|---|
| **Object store** | Every blob is named by its SHA-256 and never changes: definitions, trace digests, workflow outputs. Identical content is stored once, and a corrupt object is detected when it's read | `objects/` |
| **Registry** | Agents, skills, workflows and policies (`CLAUDE.md` files) as `name@version`, each pointing to an object. Publishing the same version with different content is refused | `refs/` |
| **Traces** | Hooks summarize every session in the repos the registry's policy lists (`agentops.json`, set with `agentops policy`): time, tokens, models, tools, errors, the subagents and skills used, and the plugin versions installed. The full transcript is kept as a *redacted digest* | `traces/` |
| **Metrics** | `agentops metrics`: usage, cost at API list prices, each agent's performance, and outcomes over time (mutation scores, red-team confirm rates, PRs, loopguard's loops by kind and repo) | computed from `traces/` and `events/` |
| **Cost and limits** | `agentops cost`: what sessions and their agents cost, by project and technique, and the dearest sessions. `agentops budget`: a spending limit for one run, such as a red-team attack; past it a hook refuses to start another agent until the user decides, and it holds a start back while the agents at work could take the run past it | computed from `traces/`; a run's cost is kept in `events/` as `cost.run` |
| **PR status** | `/agentops:prs`: one line per open PR saying whether it is ready to merge, and if not why (behind its base, a check running or failing, a conflict, still a draft) | reads GitHub only |
| **Orchestration** | `agentops run <workflow>` runs a workflow definition from the registry. Steps fan out in parallel, each step is a headless Claude run pinned to an exact agent version, and every step is traced and linked to the run | `runs/` |

## Choices and why

- **Git rather than a bucket or a database:** every session can already reach GitHub, git history is a free audit log, and you only need one private repo. Each record is a file of its own, so pushes from different machines never conflict.
- **Digests, not raw transcripts:** a raw transcript is several MB and holds everything that passed through the session. The digest is about 5% of that size, and known secret patterns (tokens, keys, passwords, emails) are redacted before it is stored. A bucket for full transcripts can be added later as another backend.
- **Immutable versions:** a run that names `redteam:verifier@0.1.0` always means the same text, so metrics can compare agent versions fairly.
- **Checked records where metrics count them:** `agentops event` refuses a `redteam.finding`, `review.run` or `loop.*` record that lacks a field its readers need, or has a verdict or status they wouldn't recognize, and names each one (the fields are listed in `skills/ops/SKILL.md`). Fourteen red-team findings were once recorded with only their area, and metrics counted them as findings the verifier hadn't confirmed. Other event types stay free-form.
- **Test reviews left out:** a `review.exclude` event names a `review.run` that was a test; `agentops reviews`, metrics and retros leave it out. `agentops fresh-check` records one for each review it checks.

## Sessions on older plugins

A desktop app session reloads its plugins by itself after an update. A terminal session keeps the versions it loaded until `/reload-plugins` or a new session, so a long-running one misses later updates. On each prompt the plugin compares when the running terminal sessions started (Claude Code's `~/.claude/sessions/`) with when each user-scope plugin was last installed or updated (`installed_plugins.json`), with or without a registry:

- A session behind is told once per update.
- Other open terminal sessions that are behind are named too, once per update in each session.
- The message is shown by the app and also given to the session to tell you.
- `agentops stale` lists them all.

A session that ran `/reload-plugins` still shows as behind, and a disabled plugin's update still counts. Not covered: plugins synced from the claude.ai account, and a marketplace release this machine hasn't installed yet.

## In-lab steps

The plugin gives every session one rule (`hooks/in-lab.md`, read at session start), with or without a registry. An *in-lab step* is anything only the owner can do in person: a cable or other hardware, a calibration or recording at a rig, a console login, or something they must see on site. Steps done over SSH or Remote Desktop don't count. Before a session wraps up, archives itself or reports that nothing is left on its side, it:

1. Lists each open in-lab step in its final message under a section titled exactly `In the lab:`. With none open, it writes nothing about it: no section, no `In the lab: none.` Each item gives the task, the rig or place, what to tell which session afterwards, and the date it was first asked.
2. If any step is open, sends that same section with `send_message` to the cloud session titled "Coordinator: work across agents", if one exists. It looks with the claude-code-remote `list_sessions` (`mine: true`), reading every page: the desktop app's own session list only shows sessions on that computer. The coordinator keeps the owner's in-lab list. With nothing open, there's no lookup.
3. Does not archive itself while an in-lab step is open and not handed off.

Why: a session that archived itself with an open step at the rig left that step in no list anywhere, and the owner had to remember it alone.

The hooks also remind a session at the moment the rule applies: once when a final message wraps up without the section, and once when a cloud session first tries to archive itself. Each reminder asks it to add the section only if a step is open. The architect plugin's reviewer checks for open in-lab steps too.

## Contents

| Path | What it is |
|---|---|
| `skills/ops/SKILL.md` | How Claude uses it (`/agentops:ops`) |
| `skills/ops/scripts/agentops.py` | The CLI: `init`, `put`/`get`, `publish`, `ls`/`show`/`diff`, `trace`, `hook`, `event`, `sync`, `metrics`, `run`, `fresh-check` |
| `skills/ops/scripts/test_agentops.py` | Its tests (`python3 test_agentops.py`), run against a local stand-in remote and a fake `claude` |
| `skills/fresh-check/SKILL.md` | `/agentops:fresh-check`: starts a fresh cloud session that does a small task and two quick architect reviews (or, with `audit`, two audits), with no person involved, then checks the registry (`agentops fresh-check`): both reviews recorded, numbered 1 and 2, shown and answered by finding id, on the right model and effort, with the newest plugins. Run it after merges that bump plugin versions |
| `skills/prs/SKILL.md` | `/agentops:prs`: the status of every open PR, and when agents should check it |
| `skills/prs/scripts/prs_status.py` | One line per open PR: draft, `behind_by`, required checks, `mergeable_state`, verdict; `--update` brings behind PRs up to date. REST through `gh api`, standard library, Python 3.9+ |
| `skills/prs/scripts/test_prs_status.py` | Its tests (`python3 test_prs_status.py`), run against a stub `gh` with no network |
| `hooks/hooks.json` | SessionStart: say so when no registry is set up, and give the in-lab rule. Stop: update this session's trace, and remind once if a wrap-up has no `In the lab:` section (to add it only if a step is open). PreToolUse on `archive_session`: hold a session's first attempt to archive itself once, for the same check. UserPromptSubmit: say when this terminal session, or other open ones, started before a plugin's last update. SessionEnd: push the trace |
| `hooks/in-lab.md` | The in-lab rule, printed at session start; only this plugin prints it |

## License

BSD 3-Clause. See [LICENSE](../../LICENSE) at the repository root.
