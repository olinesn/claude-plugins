# pr-standards

The owner's standard for pull request descriptions, so sessions stop needing to be asked for it.

## Install

```
/plugin install pr-standards@olinesn-tools
```

## What it does

- **A skill, `/pr-standards:write`,** holding the full standard: an outcome title with its key number, what went wrong and how it was found first, evidence with specifics, then "Change", "Checks run", "Not checked", "Docs" and "Version" under headings, and an AI disclosure. Sessions read it before writing a pull request.
- **A hook** on every pull request a session opens: `gh pr create` (`--body`, `--body-file`, `-F`), `gh api .../pulls` POSTs (`-f body=`, `-F body=@file`, `--input`) and the GitHub MCP tools' `create_pull_request`. If the description lacks a required heading or an AI disclosure, it denies that call once, listing what's missing. The next call for the same pull request goes through, so it can't trap a session.

## Which headings are required

- **The target repo's own template** (`.github/pull_request_template.md`, or `pull_request_template.md` at the root or in `docs/`): each of its headings, except those whose line says "optional", e.g. `## In short <!-- optional: larger changes -->`. So each repo sets its own extra sections. For a pull request to another repo than the one the session is in, only that repo's `.github/pull_request_template.md` is fetched, with `gh api`; a template at its root or in `docs/` isn't found, so the default applies.
- **Otherwise:** Why, Change, Checks run, Not checked.
- A few other names count: "Tests" for "Checks run", "Changes" for "Change", "What went wrong" (a fix) for "Why", and the other way round, so templates from before 0.1.2 still work.

## Limits

- It checks pull requests as they're opened, not later edits to a description (`gh api -X PATCH .../pulls/N`).
- The deny message doesn't say that the next call goes through, so a session rewrites the description rather than resending it.
- It checks headings and the disclosure, not whether the content is good. The skill covers the rest.
- A body the shell fills in (`--body "$BODY"`, `--body-file -` fed from a pipe) can't be read beforehand: it goes through, and the hook notes it in its log.
- It never fails a session: it always exits 0, and problems go to `~/.pr-standards/hook.log`.

## Tests

```
python3 plugins/pr-standards/skills/write/scripts/test_pr_check.py
```
