# pr-standards

The owner's standard for pull request descriptions, so sessions stop needing to be asked for it.

## Install

```
/plugin install pr-standards@olinesn-tools
```

## What it does

- **A skill, `/pr-standards:write`,** holding the full standard: an outcome title with its key number, what went wrong and how it was found first, evidence with specifics, then "Change", "Checks run", "Not checked", "Docs" and "Version" under headings, and an AI disclosure. Sessions read it before writing a pull request.
- **A hook** on every pull request a session opens: `gh pr create` (`--body`, `--body-file`, `-F`), `gh api .../pulls` POSTs (`-f body=`, `-F body=@file`, `--input`) and the GitHub MCP tools' `create_pull_request`. If the description lacks a required heading or an AI disclosure, it denies that call once, listing what's missing. The next call for the same pull request goes through, so it can't trap a session.
- **A pull request to another repository** than the session's own is held first, the same way: once, then the next call goes through. The desktop app binds a pull request, and runs CI Auto-fix on it, only for the repository the session started in, so the message names both repositories and says to start a session in the target's checkout (`start_session` with that folder as its `cwd`) and do the pull request work there. See below.

## Which repository

Since 0.1.7 the hook compares two repositories, each as `owner/name` on GitHub:

- **The session's own:** every GitHub remote of the folder Claude Code started the session in (`$CLAUDE_PROJECT_DIR`, or the event's `cwd` without it). A fork and its upstream, both remotes of that checkout (`origin` and `fork`, or `origin` and `upstream`), count as one repository.
- **The pull request's:** the one named by `-R`/`--repo` (`OWNER/REPO`, `HOST/OWNER/REPO` or a URL), `GH_REPO=` in front of the command, the `gh api repos/OWNER/REPO/pulls` path or the MCP tool's `owner` and `repo`. Without one, any GitHub remote of the folder the command runs in, after a `cd` earlier in the same command, as in `cd ~/scratch/other-clone && gh pr create`.
- **Held** when the pull request's repository is none of the session's. **Let through** when either can't be told: the session's folder isn't a git repository or has no GitHub remote, the command's folder isn't one, or `git` fails.

## Which headings are required

- **The target repo's own template** (`.github/pull_request_template.md`, or `pull_request_template.md` at the root or in `docs/`): each of its headings, except those whose line says "optional", e.g. `## In short <!-- optional: larger changes -->`. So each repo sets its own extra sections. For a pull request to another repo than the one the session is in, only that repo's `.github/pull_request_template.md` is fetched, with `gh api`; a template at its root or in `docs/` isn't found, so the default applies.
- **Otherwise:** Why, Change, Checks run, Not checked.
- A few other names count: "Tests" for "Checks run", "Changes" for "Change", "What went wrong" (a fix) for "Why", and the other way round, so templates from before 0.1.2 still work.

## Private names

The hook also keeps private names off GitHub and out of commit messages. It holds a session's pull request titles and descriptions, comments, issues, `git commit` messages and merge commit messages, every time, not once, while one contains a name from the owner's private list, and says what to write instead.

- **The list:** `~/.claude/private-names.txt` (or the file in `$PR_STANDARDS_PRIVATE_NAMES`), one name per line, with what to write instead after `=>`. Lines starting with `#` are comments. For example, with made-up names:

  ```
  # machines by make and model
  Bluefin rig => Acme Box 9000
  host-zeta
  ```

- **Matching:** a name is held wherever it appears, in any capitals, with any spacing or none between any two of its characters: spaces of any kind, line breaks, any dash (– — ‑), an underscore, an invisible zero-width space or soft hyphen, markdown's `*`, `` ` `` or `~`. Whatever surrounds it, even small letters: "Bluefin rig" matches "bluefin-rig", "Bluefin rigs", "BluefinRig", "bluefin–rig", "bluefin-rig2", "MyBluefinRigLogs" and "labbluefinrig.local", and also "bluefinrigging": an ordinary word that holds a name is rewritten. Its words apart ("Bluefin session", "Bluefin; then the rig") go through. Text in JSON (the GitHub MCP tools' arguments, a `gh api --input` file) and in bash's `$'...'` is read as it will be published, with its `\n` a line break. Before 0.1.8 the words needed a space, hyphen or underscore between them, and a digit or a letter on either side hid the name.
- **Which commands:** `git commit`, also with git's global options before it (`git -c k=v commit`, `git --no-pager commit`, `git -C dir commit`); `gh pr` and `gh issue` `create`, `edit`, `comment`, `close` and `reopen` (their `--comment`); `gh pr review` and `gh pr merge` (its `--subject` and `--body` make the merge commit's message); `gh release create` and `edit`; `gh api` calls to pulls, issues, comments or releases; and the GitHub MCP tools that write pull requests, issues and comments. Before 0.1.6, global options before `commit`, `gh pr merge`, `close` and `reopen` weren't checked at all.
- **What's checked:** only what a command publishes. In a shell command line that means, in each of those commands: the commit message (`-m`, `-F`, a heredoc on `-F -`, `--author`, `--trailer`, pathspecs, `-c` config), a title, body, subject, notes or comment (`--title`, `--body`, `--subject`, `--comment`, `--body-file`, `-f`/`-F body=`, `-F body=@file`, `--input`), and the files and heredocs they read it from, including stdin from `< file` or from a `cat file` or `cat <<'EOF'` piped into it (`cat f | gh pr comment 3 -F -`). The rest of the line isn't checked: `ssh host-zeta … && git commit -m "clean"` goes through. Neither is where the text goes: a `cd` or `git -C` directory, `--repo`, the `gh api` endpoint, headers or `--jq`. Before 0.1.5 the whole line was checked, so such a line was held.
- **When it can't tell, it checks the whole line**, as before 0.1.5: a variable or command substitution in a publishing command (other than `$(cat <<'EOF' … EOF)`, whose text is all there), a heredoc that expands, stdin from a pipe other than `cat`, a file the same line names elsewhere (it may write it first), a message from an editor (`--amend` alone), an option it doesn't know, a publishing command inside another (`ssh host 'git commit …'`, `sudo`, `xargs`), a line that runs `export`, `source` or `eval`, and quoting it can't follow. It then also reads, since 0.1.6, the files the line feeds to a command: on stdin (`xargs git commit -m < f`), through `cat` into a pipe or a substitution (`cat f | xargs git commit -m`, `git commit -m "$(cat f)"`, `$(< f)`, `<(cat f)`), and as xargs' argument file (`xargs -a f`). Only regular files are read, up to 8 MiB each: a pipe or device could block the hook. It reads every file fed on the line, not only those fed to a publishing command, so it fails closed: `wc -l < notes.md && git commit -m "$MSG"` is held when notes.md has a private name, though `wc` publishes nothing. With a message it can read (`-m clean`) the same line goes through.
- **Keep the list private:** on your own machines, never in a repository, since a list in a public repo would publish the names it protects. Cloud sessions can get it from the environment's setup script.
- **Without the file,** nothing is checked for names.

## Limits

- **Another repository:** a `GH_REPO` set by `export` on an earlier line, or `gh repo set-default`, isn't seen: the folder's remotes decide. A fork that isn't a remote of the session's checkout counts as another repository.
- It checks pull requests as they're opened, not later edits to a description (`gh api -X PATCH .../pulls/N`).
- The deny message doesn't say that the next call goes through, so a session rewrites the description rather than resending it.
- It checks headings and the disclosure, not whether the content is good. The skill covers the rest.
- A body the shell fills in (`--body "$BODY"`, `--body-file -` fed from a pipe) can't be read beforehand: it goes through, and the hook notes it in its log.
- It never fails a session: it always exits 0, and problems go to `~/.pr-standards/hook.log`.
- **Private names:** commits made before the list existed, or with a message the hook can't read (an editor, a variable), aren't checked; neither is `git push` of commits already made. Nor are: a file that reaches the command through something other than `cat` or `<` (`tail f | gh pr comment 3 -F -`), when the whole line is checked, a file named relative to a `cd` earlier on the same line, a git alias for `commit` (`git ci`), tag and notes messages (`git tag -m`, `git notes add -m`), `gh api graphql` mutations, and the GitHub MCP tool that merges a pull request.

## Tests

```
python3 plugins/pr-standards/skills/write/scripts/test_pr_check.py
```

Before changing the private-names check, compare what it holds before and after. `compare.py` runs command lines through `pr_check.py` at a git ref (default `origin/main`) and through the working copy. It prints how many each holds, then each command whose verdict changed, with every private name masked as `<NAME>`, so its output is safe to paste into a pull request:

```
python3 plugins/pr-standards/skills/write/scripts/compare.py --cwd <dir> commands.json   # ["cmd", …] or {"group": ["cmd", …]}
python3 plugins/pr-standards/skills/write/scripts/compare.py --transcripts 2             # Bash commands from the last 2 GB of session transcripts
```

`--transcripts` reads a lot of disk, so on a shared machine run it under that machine's test lock.
