---
name: write
description: The owner's standard for pull requests - open each as a draft, marked ready only once its checks have results - and for their descriptions - outcome title, what went wrong and how it was found, evidence with numbers, Change, Checks run, Not checked, Docs, Version, an AI disclosure, headings throughout. Read it before writing or opening any pull request, or checking or rewriting a pull request's description, in any repo. Use when the user says /pr-standards:write, or when the pr-standards hook held a pull request.
---

# Writing a pull request description

Read this before you open a pull request or rewrite one's description. A hook (`scripts/pr_check.py`) checks each pull request a session opens: if the body lacks a required heading, its first line isn't the AI disclosure (step 1's, exactly), or it still holds a placeholder from a template (an all-caps `CI_RESULT`, `TBD`, `TODO` or `RESULTS` in the prose), it denies the call once and lists what's missing. Rewrite the body, then open it again; a second call for the same pull request goes through even if something is still missing, so get it right rather than retrying. Write the description to a file with your file-writing tool and pass `--body-file` its full path, not a shell variable: the hook reads a file exactly, but has to cut a description out of a shell command, and can't always. Once it is opened or edited, a second hook reads the description back from GitHub and says what it lacks: fix that with `gh pr edit`.

Open a pull request only for the repository this session started in: the desktop app binds a pull request, and runs CI Auto-fix on it, only for that one. The hook holds, once, a pull request to any other repository (by `-R`, or from a `cd` into another repo's clone). For work in another repository, start a session in its checkout (`start_session` with that folder as its `cwd`) and do the pull request work there.

**Open every pull request as a draft**, in every repository: `gh pr create --draft` (with `gh api` or the GitHub MCP tools, `draft: true`). Mark it ready with `gh pr ready <n>` only once every check its "Checks run" lists has a result, CI included. A pull request opened ready while its CI still runs tells the owner it's finished when it isn't. If one went out ready by mistake, `gh pr ready <n> --undo` makes it a draft again; the hook that reads the description back after the call says so when GitHub has a new pull request as ready.

**Keep the description up with the commits.** After a push that changes what the pull request does, its results, its test counts or what isn't checked, update the description before you ask for the final review or mark it ready. The reviewer and the owner read the description first, and in one day seven sessions had one that was behind. A hook (`scripts/push_note.py`) names the commits newer than the description after a push, once for each version of it, and again if you mark the pull request ready with an older one.

**"Checks run" names the commit its checks ran on**, by its id, full or abbreviated (`CI on 21ae470: ruff, tests passed`), and when the pull request is marked ready that is its head commit. A hook (`scripts/checks_run_check.py`) refuses to mark a pull request ready (`gh pr ready`, `gh api -X POST repos/<owner>/<repo>/pulls/<n>/ccr/ready_for_review`, an MCP `update_pull_request` with `draft: false`), every time, while its "Checks run" doesn't name the head commit, or names no commit. It also holds, once for each commit, a push to a pull request that is already ready for review while "Checks run" doesn't name the commit pushed: run the push again, then update "Checks run" once CI has run on it. Pushes to a draft aren't held. If a commit after the one checked changes nothing the checks cover (wording only), say so in "Checks run" and name it.

**After a pull request is merged or closed, its branch takes no more pushes.** The owner merges pull requests on GitHub at any time. A push to a merged one's branch reaches no one: GitHub doesn't reopen it, nothing reaches its base branch, and the push only recreates the branch the merge deleted. Before pushing to a pull request opened earlier, check its state (`gh pr view <n> --json state`). If it is merged or closed, branch from the base (`git fetch origin && git switch -c <new-branch> origin/<base>`), cherry-pick the commits, and open a new draft pull request that links the old one. A hook (`scripts/merged_push_check.py`) asks GitHub before each `git push` and refuses one that writes a branch whose pull requests are all merged or closed.

## Which headings are required

- **The repo's own template**, if it has one (`.github/pull_request_template.md`, or `pull_request_template.md` at the root or in `docs/`): every heading in it, except those whose line says "optional". Fill in its sections; delete its `<!-- -->` hints.
- **Otherwise:** Why, Change, Checks run, Not checked.
- Plus the AI disclosure, always.

Fill in every slot a template leaves; a placeholder word you mean as written goes in backticks. The hook checks only headings, the disclosure and placeholders. The rest of this standard is yours to keep.

## The standard

1. **AI disclosure, as the first line, always exactly:** `🤖 *Auto-generated by Claude Code, not typed by olinesn.*`. The same line in every session and every repo, so every description starts the same way. A footer some environments add at the end (e.g. `_Generated by Claude Code_`) doesn't replace it; leave that footer as it is.
2. **A title that states the outcome in plain words**, with the key number when there is one. Good: "copy: robocopy with /J (unbuffered), not /Z: 25.6 → 114.8 MB/s on the Dell Pro Max Slim FCS1250". Bad: "Fix copy", "Update agentops".
3. **"Why", first, fitted to the kind of change.** Never a change without a reason, and never a heading forced to fit: a planned feature has nothing that "went wrong".
   - **A fix:** what went wrong, with its evidence, and how it was found ("Found by the mutation testing in #611", "Found on the GMKtec EVO-X2's real cameras on 30 November", "The owner saw every wrap-up end with ...").
   - **A feature, redesign or other planned change:** what it's for, who asked for it (quote their words when there are some, e.g. "Go with the modular design"), and what it makes possible that wasn't before.
4. **For larger changes, "In short"** in plain language: what it's for, why (what went wrong, or what was asked for), the change in one sentence (an analogy helps), and the result.
5. **Evidence with specifics:** measured numbers, in a table when there are several, with the date, time and machine (make and model). "Faster" is not evidence; "25.6 → 114.8 MB/s, 3 runs each, 30 November 14:10, GMKtec EVO-X2" is.
6. **"Change":** each concrete change as its own bullet, naming the files and functions.
7. **"Checks run"** (or "Tests"): each check on its own line with its result and test count. Say which platforms and Python versions it ran on, and which commit, by its id (`CI on 21ae470`): once the pull request is ready, its head commit. Explain any flaky CI rerun.
   - **A fix:** name its new test, and say that it fails before the fix and passes after.
   - **New behaviour:** name the test that runs it.
   - **Neither possible:** give the reason in one or two sentences. "N/A" or "none" is not a reason.
   - **No test and no reason needed** for docs-only changes, typo fixes, reverts (link the reverted pull request) and version bumps.
   - **Never skip, loosen or delete a test to make CI pass.** A test that is itself wrong is fixed in its own commit, which gives the reason, and "Checks run" says so.
8. **"Not checked":** an honest list of what wasn't tested: hardware, platforms, live sessions, other Python versions. "Nothing" is rarely true.
9. **"Docs":** what changed in the docs, or that nothing needed to (some repos' CLAUDE.md require this section).
10. **"Version"**, where plugins or packages are versioned: which versions changed, from what to what.
11. **Headings throughout** (`##`), with nothing crammed into one line: one check, one change, one fact per bullet.
12. **No private details, in the title, the description, comments or commit messages.** Name machines by make and model ("Dell Pro Max Slim FCS1250"), never by a rig's or a computer's internal name. No IP addresses, host names, user names, SSH routes, share paths, or lab, institution or people's names. An experiment or project name is fine; the computer it runs on is named by make and model. The hook holds, every time, any of these that contains a name from the owner's private list (`~/.claude/private-names.txt`), and says what to write instead. Names the list doesn't have are yours to catch.

## Shape

```markdown
🤖 *Auto-generated by Claude Code, not typed by olinesn.*

## In short            <!-- larger changes only -->
## Why               <!-- a fix: what went wrong and how it was found; otherwise: what it's for and who asked -->
## Evidence            <!-- when there are measurements -->
## Change
## Checks run
## Not checked
## Docs
## Version             <!-- versioned plugins or packages -->
```

## Examples

Good: olinesn/campy#621 (a large change), olinesn/campy#612 and #627, olinesn/claude-plugins#21 and #22. Read one with `gh api repos/<owner>/<repo>/pulls/<n> --jq .body` when unsure.

Bad, and why: a description that gives no reason for the change, has no headings, no "Not checked", and crams every check into one line run on one Python version only.

## Checking existing pull requests

The hooks check only the pull requests a session opens or edits. To check many open ones ("check all my open PRs follow my rules"):

- **Use the plugin's checker, not your own regexes,** which go out of date when the standard changes: add this skill's `scripts/` to `sys.path` and `import pr_check`.
- **Headings, disclosure and placeholders:** `pr_check.missing(body, template)`, with `template` from `pr_check.remote_template("owner/name")`.
- **First line:** `missing` checks this too: the disclosure is a gap unless the body's first line is step 1's, exactly (trailing spaces aside). A footer or a reworded line doesn't count.
- **Private names:** `pr_check.private_names()` reads `~/.claude/private-names.txt` and returns a list of tuples `(rx, name, instead)`: `rx` is already compiled and ignores case, so call `rx.search(text)` and never pass it to `re.compile`; `name` is the name as listed; `instead` is what to write in its place (`""` when the list gives nothing). Check each title and body as the hook does: `hits = [(name, instead) for rx, name, instead in pr_check.private_names() if rx.search(text)]`. `[]` from `private_names()` means no list here: say names weren't checked.
- **Still read them:** the checker doesn't judge plain language or catch names missing from the list.
- **Back up** each description before changing it, somewhere lasting, not `/tmp`. GitHub's edit history keeps every version too, private names included.
- **Older descriptions:** put the exact disclosure first; keep a note about the owner's own material (e.g. measurements from their recordings) as a separate italic line under it.
