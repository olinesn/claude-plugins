# claude-plugins

## Changing this repo

- **All changes go through a pull request that the owner merges.** Work on a branch, push it, and open a PR. Never push to, merge into or force-push `main` unless the owner explicitly asks for that specific action. Don't suggest merging; leave it to the owner.
- Branches are deleted automatically on merge.

## Before opening a PR

- Run `claude plugin validate .` from the repository root. It must pass.
- Run `ruff check .` from the repository root. It must pass (bugs only, no style; `ruff.toml` lists the checks). CI runs it and each plugin's tests (`.github/workflows/checks.yml`).
- If you change anything in a plugin, bump its `version` in both `plugins/<name>/.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`. Installed copies only update when the version changes.
- For the architect plugin, run `python3 plugins/architect/skills/review/scripts/test_digest.py`.
- If you change any plugin's hooks, run `python3 tests/test_hooks.py`.
