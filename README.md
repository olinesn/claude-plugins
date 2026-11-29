# claude-plugins

Personal Claude Code plugins for agent tool-building, published as the `olinesn-tools` marketplace.

## Install

```
/plugin marketplace add olinesn/claude-plugins
/plugin install architect@olinesn-tools
```

## Plugins

| Plugin | What it does |
|---|---|
| [architect](plugins/architect) | An outside reviewer for agent sessions. Run `/architect:review [focus]` and a fresh agent reads the session transcript cold, then reports speed-ups, blind spots and implicit tradeoffs. |

## Adding a plugin

1. Put it in `plugins/<name>/`, with `.claude-plugin/plugin.json` inside.
2. Add an entry to `.claude-plugin/marketplace.json`.
3. Run `claude plugin validate .` from the repository root.

## License

BSD 3-Clause. Copyright (c) 2026 The Trustees of Princeton University. See [LICENSE](LICENSE).
