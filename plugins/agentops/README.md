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

## The pieces

| Piece | What it does | Where it lives in the registry repo |
|---|---|---|
| **Object store** | Every blob is named by its SHA-256 and never changes: definitions, trace digests, workflow outputs. Identical content is stored once, and a corrupt object is detected when it's read | `objects/` |
| **Registry** | Agents, skills, workflows and policies (`CLAUDE.md` files) as `name@version`, each pointing to an object. Publishing the same version with different content is refused | `refs/` |
| **Traces** | Hooks summarize every session in the repos the registry's policy lists (`agentops.json`, set with `agentops policy`): time, tokens, models, tools, errors, the subagents and skills used, and the plugin versions installed. The full transcript is kept as a *redacted digest* | `traces/` |
| **Metrics** | `agentops metrics`: usage, cost signals, each agent's performance, and outcomes over time (mutation scores, red-team confirm rates, PRs) | computed from `traces/` and `events/` |
| **PR status** | `/agentops:prs`: one line per open PR saying whether it is ready to merge, and if not why (behind its base, a check running or failing, a conflict, still a draft) | reads GitHub only |
| **Orchestration** | `agentops run <workflow>` runs a workflow definition from the registry. Steps fan out in parallel, each step is a headless Claude run pinned to an exact agent version, and every step is traced and linked to the run | `runs/` |

## Choices and why

- **Git rather than a bucket or a database:** every session can already reach GitHub, git history is a free audit log, and you only need one private repo. Each record is a file of its own, so pushes from different machines never conflict.
- **Digests, not raw transcripts:** a raw transcript is several MB and holds everything that passed through the session. The digest is about 5% of that size, and known secret patterns (tokens, keys, passwords, emails) are redacted before it is stored. A bucket for full transcripts can be added later as another backend.
- **Immutable versions:** a run that names `redteam:verifier@0.1.0` always means the same text, so metrics can compare agent versions fairly.

## Contents

| Path | What it is |
|---|---|
| `skills/ops/SKILL.md` | How Claude uses it (`/agentops:ops`) |
| `skills/ops/scripts/agentops.py` | The CLI: `init`, `put`/`get`, `publish`, `ls`/`show`/`diff`, `trace`, `hook`, `event`, `sync`, `metrics`, `run` |
| `skills/ops/scripts/test_agentops.py` | Its tests (`python3 test_agentops.py`), run against a local stand-in remote and a fake `claude` |
| `skills/prs/SKILL.md` | `/agentops:prs`: the status of every open PR, and when agents should check it |
| `skills/prs/scripts/prs_status.py` | One line per open PR: draft, `behind_by`, required checks, `mergeable_state`, verdict; `--update` brings behind PRs up to date. REST through `gh api`, standard library, Python 3.9+ |
| `skills/prs/scripts/test_prs_status.py` | Its tests (`python3 test_prs_status.py`), run against a stub `gh` with no network |
| `hooks/hooks.json` | SessionStart: say so when no registry is set up, and give the in-lab rule. Stop: update this session's trace, and remind once if a wrap-up has no `In the lab:` section. PreToolUse on `archive_session`: hold a session's first attempt to archive itself until it has written that section. SessionEnd: push the trace |
| `hooks/in-lab.md` | The in-lab rule; the same text as the architect plugin's copy (`tests/test_hooks.py` checks they match) |

## License

BSD 3-Clause. See [LICENSE](../../LICENSE) at the repository root.
