# claude-plugins

Personal Claude Code plugins for agent tool-building, published as the `olinesn-tools` marketplace.

## Install

```
/plugin marketplace add olinesn/claude-plugins
/plugin install architect@olinesn-tools
/plugin install mutation@olinesn-tools
/plugin install redteam@olinesn-tools
/plugin install agentops@olinesn-tools
/plugin install fuzz@olinesn-tools
/plugin install pr-standards@olinesn-tools
/plugin install loopguard@olinesn-tools
/plugin install conductor@olinesn-tools
```

The plugins need Python 3.9 or later. **On Windows**, install [Git for Windows](https://git-scm.com/downloads/win) first: the hooks run in its Git Bash, and without it they don't run (a failed hook never blocks anything). There, where `python3` is the Microsoft Store's shortcut that runs no Python, the hooks use `python`. If neither is a real Python in Git Bash, set `PLUGINS_PYTHON` to python.exe's full path, under `"env"` in `~/.claude/settings.json`, for example `"PLUGINS_PYTHON": "C:/Users/<you>/miniconda3/python.exe"`.

## Plugins

| Plugin | What it does |
|---|---|
| [architect](plugins/architect) | An outside reviewer for agent sessions. Run `/architect:review [focus]` and a fresh agent reads the session transcript cold, then reports speed-ups, blind spots and implicit tradeoffs. `/architect:compare` sets your project beside another with the same goal. |
| [mutation](plugins/mutation) | Targeted mutation testing. Run `/mutation:run <file>` to plant realistic bugs in one file, run its tests against each, and see which bugs they miss, with the test that would catch each one. |
| [redteam](plugins/redteam) | Adversarial stress testing. Run `/redteam:attack <area>`: 4 red-team agents try to break the area's promises and prove each break with a failing test, a verifier keeps the real ones, and fixers open one PR per break. |
| [agentops](plugins/agentops) | Your agent registry, object store, session traces, metrics and workflow runner, in a private git repo. `/agentops:ops`, or the `agentops` CLI. It also gives every session the in-lab rule: list steps that need you in person under `In the lab:` and hand them off before wrapping up. |
| [fuzz](plugins/fuzz) | Fuzz testing with Hypothesis. Run `/fuzz:run <module>` to write rules the code must keep for every input, let thousands of generated inputs try to break them, pin each failure, and leave the properties running in CI without flaking. |
| [pr-standards](plugins/pr-standards) | The owner's standard for pull request descriptions. `/pr-standards:write` holds it; a hook holds each pull request once if its description lacks the repo template's headings (or the default ones) or an AI disclosure, and says what's missing. |
| [loopguard](plugins/loopguard) | Notices when a session goes around in circles: the same check failing again and again, the same error after several fixes, an undone edit made again. At the 3rd time it tells the session to change approach; at the 5th, or at the 3rd when another session of the repo hit the same error and never got past it, to stop and tell you, and you see a line too. Each loop is recorded in the agent registry. It never blocks anything. |
| [conductor](plugins/conductor) | Back-end infrastructure, with nothing to type: a ledger of what every plugin did, with the files it produced. Entries are only ever added, and copies are kept in plain folders (each computer's own, and any you name, such as a cloud drive's) and compared; none ever goes to GitHub. It also says whether a change needs a pass (an attack on it, with bugs planted in it, before its pull request is ready), has the skill that a session runs one with, and tells which commits a completed one covers. The ledger is written out as two plain files: a full private record that any model can read, and a summary with nothing private in it. |

## Adding a plugin

1. Put it in `plugins/<name>/`, with `.claude-plugin/plugin.json` inside.
2. Add an entry to `.claude-plugin/marketplace.json`.
3. Run `claude plugin validate .` and `ruff check .` from the repository root.
4. If it has scripts, give them tests and add them to `.github/workflows/checks.yml`. Hooks are tested by `tests/test_hooks.py`, which runs every plugin's hooks: SessionStart must print, the others must print nothing or JSON. A hook that runs a Python script calls it through the plugin's own copy of `hooks/python.sh` (`sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh" "${CLAUDE_PLUGIN_ROOT}/<script>.py"`), which picks a Python that runs on Windows too, and sets `"onFailure": "continue"`.
5. If it's a testing plugin, run it on the canaries in `canaries.json` that name it: it has to find those known bugs again without being told what they are.

## License

BSD 3-Clause. Copyright (c) 2026 The Trustees of Princeton University. See [LICENSE](LICENSE).
