# pr-standards

The owner's standard for pull request descriptions, so sessions stop needing to be asked for it.

## Install

```
/plugin install pr-standards@olinesn-tools
```

## What it does

- **A skill, `/pr-standards:write`,** holding the full standard: an outcome title with its key number, what went wrong and how it was found first, evidence with specifics, then "Change", "Checks run", "Not checked", "Docs" and "Version" under headings, and an AI disclosure. Sessions read it before writing a pull request.
- **A hook** on every pull request a session opens: `gh pr create` (`--body`, `--body-file`, `-F`), `gh api .../pulls` POSTs (`-f body=`, `-F body=@file`, `--input`) and the GitHub MCP tools' `create_pull_request`. If the description lacks a required heading, its first line isn't the standard's AI disclosure, or it still holds a placeholder left from a template (`- CI: CI_RESULT`), it denies that call once, listing what's missing. The next call for the same pull request goes through, so it can't trap a session.
- **A pull request to another repository** than the session's own is held first, the same way: once, then the next call goes through. The desktop app binds a pull request, and runs CI Auto-fix on it, only for the repository the session started in, so the message names both repositories and says to start a session in the target's checkout (`start_session` with that folder as its `cwd`) and do the pull request work there. See below.
- **A second hook, after the call,** reads back the description GitHub now has and tells the session what it lacks, and reminds it when a pull request it opened isn't a draft. See below.
- **A third hook, before each `git push`,** asks GitHub about the branch the push writes and refuses the push when that branch's pull requests are all merged or closed. See below.
- **A fourth hook, after each `git push` and `gh pr ready`,** says when the open pull request's description is older than the commits on it. See below.
- **A fifth hook, before marking a pull request ready or pushing to one that is,** refuses the first, every time, while its "Checks run" doesn't name its head commit, and holds the second once for each commit pushed. See below.

## After the call

The check before a call has to cut the description out of a shell command, and can't always: a shell variable, `--fill`, a file written by another program. So once a pull request is opened or its description changed, `after_check.py` asks `gh pr view` for the description GitHub has and runs the same check on it, with no shell parsing. It can't stop anything by then: it says which headings, first line or filled-in placeholders are missing, and the session fixes them with `gh pr edit`.

- **After:** `gh pr create`; `gh pr edit` with `--body`, `-b`, `--body-file` or `-F`; a `gh api` write to `.../pulls` or `.../pulls/N` (`body=` or `--input`); and the GitHub MCP tools that create a pull request, or update one's body.
- **Which pull request:** the URL `gh` prints on its own line, the `html_url` `gh api` returns, or the number in the `gh api` path or the MCP tool's arguments. Up to 10 after one call.
- **Not seen:** a command that exits non-zero (even after the pull request was made), one run in the background, output sent elsewhere (`>/dev/null`, a variable never printed), edits made by a script that calls `gh` itself, and any session without `gh`. These go unchecked; problems are in `~/.pr-standards/hook.log`.
- Private names aren't its job: they have to be stopped before anything is sent, which the check before the call does.

## Drafts

The owner's standard opens every pull request as a draft (`gh pr create --draft`) and marks it ready (`gh pr ready <n>`) only once every check its "Checks run" lists has a result, CI included. Since 0.1.10:

- **The skill** says so where it tells a session to open the pull request, and the check before the call says so when it holds one for missing headings.
- **After the call,** the same `gh pr view` that reads back the description asks GitHub whether the pull request is a draft (`isDraft`). When a call opened one that GitHub has as ready for review, the session is told, with `gh pr ready <url> --undo` to make it a draft again. GitHub's answer covers every way of opening one (`--draft`, `-d`, `draft: true` in `gh api` or an MCP tool), so no command line is parsed for it.
- **It reminds, it doesn't hold:** a reminder can only reach the session after the call has run, and holding every pull request opened without `--draft` would also stop the rare one that should be open for review at once, or a repository that has no drafts. Edits to a pull request's description get no reminder: it may have been marked ready on purpose.
- **Not seen:** the calls the read-back doesn't see ("After the call", above), and a pull request whose `gh pr view` answer has no `isDraft`.

## Pushes to a merged pull request's branch

The owner merges pull requests on GitHub at any time. A push to a merged pull request's branch reaches no one: GitHub doesn't reopen it, nothing reaches its base branch, and the push only recreates the branch the merge deleted. Sessions did this three times (campy #616, #710 and #736) despite a written rule to check the state first; in #736 the check ran in the same command (`gh pr view 736 --json state && git fetch && git push`), printed MERGED, and the push went ahead. So since 0.1.15 `merged_push_check.py` asks GitHub itself, before the push runs.

- **Which pushes:** each `git push` in the command, also after `cd`, `git -C <dir>`, `bash -c '...'`, env assignments, `timeout`, in `&&`, `||`, `;` and `|` chains and with redirections. Text in a heredoc (a description that mentions `git push`) isn't read as a command.
- **Which branch:** each one the refspecs write (`HEAD`, `src:dst`, `+src:refs/heads/dst`), or with none the current branch, by its local name and its upstream's name. The repository is the remote's (the branch's `pushRemote`, `remote.pushDefault`, the branch's remote, `origin`, or a URL given instead of a remote). A cloud session's remote, `http://local_proxy@127.0.0.1:<port>/git/<owner>/<repo>`, goes to GitHub through a local proxy and counts as GitHub.
- **Which pull requests:** those whose head is that branch of that repository, in it and, when it is a fork, in its parent. With `gh`, one `gh api graphql` call (about 0.3 s).
- **Refused** when none of them is open and the newest is merged or closed. The message names the pull request, when it was merged or closed, and how to carry the work over: a new branch from the base, the commits cherry-picked onto it, and a new draft pull request that links the old one. A closed one may be reopened only if the owner asks.
- **Let through:** a push that deletes a branch (`--delete`, `-d`, `:branch`), `--dry-run`, tags only, `--all` and `--mirror` (not judged), a branch with no pull request or with an open one, and a remote that isn't on GitHub.
- **When `gh` can't answer** (none installed, signed out, or a cloud session, whose `gh` has a token but whose GitHub GraphQL API is blocked), it asks GitHub's REST API instead: two requests, three for a fork, signed in with `$GH_TOKEN` or `$GITHUB_TOKEN` when one is set. Without a token, GitHub answers for public repositories only, 60 requests an hour from one address.
- **When neither answers** (a private repository with no token, a repository other than a cloud session's own, past the rate limit, no network), the push runs. The session is told once per repository that its pushes there go unchecked, with the REST command to check a pull request's state itself, and every such push goes to `~/.pr-standards/hook.log`.
- **Not seen:** a push from a script or an alias the command runs (`./ship.sh`, `git p`), and one inside `ssh`, `xargs` or `eval`.

## Descriptions behind the commits

The retro of 23 December 2026 found seven sessions in one day whose pull request description was behind its commits, or wrong; reviews flagged it again and again. So since 0.1.16 `push_note.py` compares the two:

- **After a `git push`** to the branch of an open pull request, it lists the commits on that branch that are newer than the description's last edit, up to 6 by name, and says to update the description before the final review if they change what it says. Merges and the base branch's own commits don't count. It speaks once per session for each version of the description, so a draft pushed ten times gets one note.
- **After `gh pr ready`** it checks again, each time: that is when the owner starts reading. Here an edit that changed only "Checks run" doesn't count, since CI's result is written there just before: GitHub keeps the text of each edit, so the hook finds the last one that changed anything else.
- **It reminds, it doesn't hold.** Only the session knows whether a commit changes what the description says. A commit made before the description's last edit counts as described, even when it was pushed after it.
- **A failed push** says nothing, also when its exit code is lost in a pipe (`git push | tail -1`): it reads the remote-tracking branch, which git updates only when the push succeeds.
- **In a cloud session,** where GitHub's GraphQL API is blocked, GitHub doesn't say when a description was edited: the note comes after every push, not once per version, and names what that push sent; `gh pr ready` gets none.
- **Not seen:** a push to a URL instead of a remote, one from a script or an alias, and work pushed by another session.

## "Checks run" on the head commit

The architect's retro of 18–24 December 2026 counted about 40 review findings, in 27 sessions, that a pull request's description or its "Checks run" had fallen behind its head commit; 6 came after the reminder above went in, which never holds anything. The owner approved: refuse `git push` and `gh pr ready` on a branch with an open pull request when its description's "Checks run" names a commit other than HEAD. A push comes before the CI that "Checks run" reports, so taken literally that would refuse every push to a pull request. Since 0.1.17 `checks_run_check.py` refuses this way:

- **Marking a pull request ready is refused, every time,** while its "Checks run" doesn't name its head commit: `gh pr ready` (by number, URL, branch or none, with `-R`/`--repo` or `GH_REPO=`), its cloud form `gh api -X POST repos/<owner>/<repo>/pulls/<n>/ccr/ready_for_review` (`{owner}/{repo}` too), and a GitHub MCP `update_pull_request` with `draft: false`. The message says to name the head commit once CI has run on it, and how to update the description, locally and in a cloud session.
- **A push to a pull request that is ready for review, not a draft, is held once for each commit pushed,** while "Checks run" doesn't name that commit. The next try of the same push goes through. The message says to update "Checks run" once CI has run on the new commit. Pushes to a draft aren't held: a draft is work in progress, and it is checked when it is marked ready.
- **Naming a commit** is 7 to 64 of its hex digits as a word, in the "Checks run" section: `` `21ae470` ``, the full id, or a link to the commit. Other sections don't count. A section that names no commit at all doesn't name the head either: the standard (step 7) now asks for the commit's id there. A commit after the one checked that changes nothing the checks cover can be named there with that said, which lets it through.
- **The head** is GitHub's, or, when the same command pushes the pull request's branch first (`git push && gh pr ready`), the commit it pushes. **The description** is GitHub's, or, when the same command writes a new one first (`gh pr edit --body-file`, `--body`, or `gh api -X PATCH .../pulls/<n>` with `body=` or `--input`), that one.
- **Let through:** a description with no "Checks run" heading (nor "Tests" or "Checks", which the description check takes for it), since a repository's own template may have none; a closed or merged pull request; and a new description in the same command that can't be read (stdin, a shell variable), noted in the log.
- **Asking GitHub:** a pull request named by number or URL is read with one REST request (`gh api repos/...`, or without `gh` as `merged_push_check.py` asks), which cloud sessions allow; a branch's pull request is found as `merged_push_check.py` finds it, whose question now also asks for each pull request's head commit, whether it is a draft and its description. A cloud session's remote, `http://local_proxy@127.0.0.1:<port>/git/<owner>/<repo>`, counts as GitHub.
- **It never fails a session:** with no network, no GitHub remote or no pull request, the call goes on, and what went wrong is in `~/.pr-standards/hook.log`.
- **Not seen:** marking ready through `gh api graphql` (`markPullRequestReadyForReview`) or GitHub's web page, a pull request opened ready (`gh pr create` without `--draft`; the reminder after the call covers it), a new description written by a script, and a push from a script or an alias. A description file that the same command writes before passing it on (`cat > body.md <<'EOF' … EOF && gh pr edit --body-file body.md && gh pr ready`) is read as it was before the command ran: an older file can get the ready refused once, and then the ready on its own goes through.

## The first line

Since 0.1.9 the description's first line must be `🤖 *Auto-generated by Claude Code, not typed by olinesn.*`, exactly; trailing spaces and Windows line endings are allowed. Before, any 🤖, "Claude Code" or "written by … AI" anywhere counted, so a description whose only disclosure was an environment's footer went through.

A description in a heredoc (`--body "$(cat <<'EOF' … EOF)"`, or a heredoc on `--body-file -`, `-F body=@-` or `--input -`) is read as the shell passes it. A description file that the command writes before it opens the pull request (`cat > body.md <<'EOF' … EOF`, `tee`, `>>`, `cat a.md b.md > body.md`) is read as the command writes it, for `--body-file`, `-F body=@file` and `--input`: it doesn't exist yet when the hook runs, or holds an older text. When the hook can't cut the description out of the command (say `$(sed … <<'EOF' … EOF)`), the line may be on any line of what it has.

Since 0.1.9 an apostrophe or quote in a heredoc, in a `$'…'` string or in a comment no longer makes the hook skip the whole check, and a pull request opened inside `$( )`, as in `url=$(gh pr create …)`, is checked too.

## Placeholders left from a template

talmolab/luc3d#612 went out with `- CI: CI_RESULT` in its description: the template's slot for the CI result, never filled in. So the check also counts as missing each all-caps token in the prose that is a placeholder word, or joins one with underscores: `TODO`, `TBD`, `TBA`, `TBC`, `TKTK`, `FIXME`, `XXX`, `PLACEHOLDER`, `FILL`, `INSERT`, `RESULT(S)`, `OUTCOME`, `VALUE(S)`, `NUMBER(S)`, `DETAILS`, `SUMMARY`, `DESCRIPTION`, as in `CI_RESULT` or `TODO_FILL`. It names each one, at most five, with the line it is on.

Other all-caps words pass (`CI`, `API`, `SLEAP`, `RIG_CLEAN`, `PASS`, `CHANGES`): none of these words was in any of 300 of the owner's descriptions from 2026-11-30 to 2026-12-15, across 17 repositories. Text in code (fences, `` `inline` ``), HTML comments, link targets and URLs is skipped, and so are headings (a template's own `## SUMMARY` isn't a slot to fill), a table's header row and `<summary>` labels, as is a token that is part of a path, a file name or a `$VARIABLE`. A placeholder word meant as written goes in backticks. `testdata/descriptions/` holds five of those descriptions, which the tests check still pass.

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
- Before a call, it checks pull requests only as they're opened. Later edits to a description are checked after the fact (above).
- The deny message doesn't say that the next call goes through, so a session rewrites the description rather than resending it.
- It checks headings, the disclosure and template placeholders, not whether the content is good. The skill covers the rest.
- A body the shell fills in (`--body "$BODY"`, `--body-file -` fed from a pipe) can't be read beforehand: it goes through, and the hook notes it in its log.
- A few command lines still aren't checked at all, for headings or the first line. The hook reads a line two ways, with a reader that follows heredocs and quoting and with a plain word splitter. When the splitter trips on an apostrophe in a heredoc and the reader can't follow the line either (a `case … in a)` earlier in it), the call goes through, noted in the log. `gh pr create` written in a heredoc fed to a shell (`bash <<'EOF'`) whose text the splitter can't pair up also goes through, without a log line.
- A description file that the same command writes other than through `cat` or `tee` isn't read. With a redirect (`echo … > body.md`, `gh pr view … > body.md`), the call goes through, noted in the log. Without one (a Python script, `cp`, `mv`), the hook sees what is on disk before the command runs: no file, so it goes through, or an older file's text. The same when the two places spell a variable path differently (`$f`, `${f}`).
- It never fails a session: it always exits 0, and problems go to `~/.pr-standards/hook.log`.
- **Private names:** commits made before the list existed, or with a message the hook can't read (an editor, a variable), aren't checked; neither is `git push` of commits already made. Nor are: a file that reaches the command through something other than `cat` or `<` (`tail f | gh pr comment 3 -F -`), when the whole line is checked, a file named relative to a `cd` earlier on the same line, a git alias for `commit` (`git ci`), tag and notes messages (`git tag -m`, `git notes add -m`), `gh api graphql` mutations, and the GitHub MCP tool that merges a pull request.

## Tests

```
python3 plugins/pr-standards/skills/write/scripts/test_pr_check.py
python3 plugins/pr-standards/skills/write/scripts/test_merged_push_check.py   # offline: gh and GitHub's API are stood in for
python3 plugins/pr-standards/skills/write/scripts/test_checks_run_check.py    # the same
```

Before changing the private-names check or how descriptions are read, compare what the hook holds before and after. `compare.py` runs command lines through `pr_check.py` at a git ref (default `origin/main`) and through the working copy. It prints how many each holds, then each command whose verdict changed (first for private names, then for the description check, with the default headings), with every private name masked as `<NAME>`, so its output is safe to paste into a pull request:

```
python3 plugins/pr-standards/skills/write/scripts/compare.py --cwd <dir> commands.json   # ["cmd", …] or {"group": ["cmd", …]}
python3 plugins/pr-standards/skills/write/scripts/compare.py --transcripts 2             # Bash commands from the last 2 GB of session transcripts
```

`--transcripts` reads a lot of disk, so on a shared machine run it under that machine's test lock.
