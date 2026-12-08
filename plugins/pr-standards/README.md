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

## Private names

The hook also keeps private names off GitHub and out of commit messages. It holds a session's pull request titles and descriptions, comments, issues and `git commit` messages, every time, not once, while one contains a name from the owner's private list, and says what to write instead.

- **The list:** `~/.claude/private-names.txt` (or the file in `$PR_STANDARDS_PRIVATE_NAMES`), one name per line, with what to write instead after `=>`. Lines starting with `#` are comments. For example, with made-up names:

  ```
  # machines by make and model
  Bluefin rig => Acme Box 9000
  host-zeta
  ```

- **Matching:** whole words, in any case, with spaces, hyphens or underscores between them, plural allowed. "Bluefin rig" matches "bluefin-rig" and "Bluefin rigs", but not "Bluefin session".
- **What's checked:** only what a command publishes. In a shell command line that means, in each `git commit`, `gh pr|issue|release create|edit|comment|review` and `gh api` call: the commit message (`-m`, `-F`, a heredoc on `-F -`, `--author`, `--trailer`, pathspecs), a title, body, notes or comment (`--title`, `--body`, `--body-file`, `-f`/`-F body=`, `-F body=@file`, `--input`), and the files and heredocs they read it from. The rest of the line isn't checked: `ssh host-zeta … && git commit -m "clean"` goes through. Neither is where the text goes: a `cd` or `git -C` directory, `--repo`, the `gh api` endpoint, headers or `--jq`. Before 0.1.5 the whole line was checked, so such a line was held.
- **When it can't tell, it checks the whole line**, as before 0.1.5: a variable or command substitution in a publishing command (other than `$(cat <<'EOF' … EOF)`, whose text is all there), a heredoc that expands, stdin from a pipe, a file the same line names elsewhere (it may write it first), a message from an editor (`--amend` alone), an option it doesn't know, a publishing command inside another (`ssh host 'git commit …'`, `sudo`, `xargs`), a line that runs `export`, `source` or `eval`, and quoting it can't follow.
- **Keep the list private:** on your own machines, never in a repository, since a list in a public repo would publish the names it protects. Cloud sessions can get it from the environment's setup script.
- **Without the file,** nothing is checked for names.

## Limits

- It checks pull requests as they're opened, not later edits to a description (`gh api -X PATCH .../pulls/N`).
- The deny message doesn't say that the next call goes through, so a session rewrites the description rather than resending it.
- It checks headings and the disclosure, not whether the content is good. The skill covers the rest.
- A body the shell fills in (`--body "$BODY"`, `--body-file -` fed from a pipe) can't be read beforehand: it goes through, and the hook notes it in its log.
- It never fails a session: it always exits 0, and problems go to `~/.pr-standards/hook.log`.
- **Private names:** commits made before the list existed, or with a message the hook can't read (an editor, a variable), aren't checked; neither is `git push` of commits already made, nor a file fed on stdin from a pipe or into `xargs`.

## Tests

```
python3 plugins/pr-standards/skills/write/scripts/test_pr_check.py
```
