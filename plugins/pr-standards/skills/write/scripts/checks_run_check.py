#!/usr/bin/env python3
"""pr-standards' PreToolUse hook on Bash and on the GitHub MCP tools' update_pull_request: keep a pull request's
"Checks run" on its head commit.

Why: the architect's retro of 18-24 December 2026 counted about 40 review findings, in 27 sessions, that a pull
request's description or its "Checks run" had fallen behind its head commit, 6 of them after push_note.py's reminder
went in (it never blocks). The owner approved: refuse `git push` and `gh pr ready` on a branch with an open pull
request when its description's "Checks run" names a commit other than HEAD.

A push comes before the CI that "Checks run" reports, so a literal reading would refuse every push to a pull request.
So:
  - Marking one ready is refused, every time, while "Checks run" doesn't name the pull request's head commit (7 to 64
    of its hex digits, as a word): `gh pr ready`, its cloud form `gh api -X POST repos/<o>/<r>/pulls/<n>/ccr/
    ready_for_review`, and an MCP update_pull_request with `draft: false`. "Checks run" naming no commit at all counts
    as not naming it: the owner reads that section as what was checked on what they are about to review.
  - A `git push` to the branch of an open pull request that is ready for review (not a draft) is held once for each
    commit it pushes when "Checks run" doesn't name that commit, so the session knows to update it once CI has run on
    the new commit. The next try of the same push goes through. Pushes to a draft aren't held: a draft is work in
    progress, and it is checked when it is marked ready.

The head is GitHub's, or, when the same command pushes the pull request's branch first, the commit it pushes. The
description is GitHub's, or, when the same command writes a new one (`gh pr edit --body-file`/`--body`, `gh api -X
PATCH .../pulls/<n>` with `body=` or `--input`), that one; when this can't read the new one (stdin, a variable), the
call goes on. A description without a "Checks run" heading (or "Tests" or "Checks", as pr_check.py takes them) is
let through: a repository whose own template has none isn't held to it.

It reuses merged_push_check.py's reading of the command (`cd`, `git -C`, `bash -c`, chains, heredocs skipped), its
remote-to-repository mapping (a cloud session's http://local_proxy@127.0.0.1:<port>/git/<owner>/<repo> included) and
its questions to GitHub (`gh api graphql`, else the REST API). A pull request named by number or URL is read with
REST (`gh api repos/...`, else without gh), which cloud sessions allow. It never fails the session: with no network,
no GitHub remote or no pull request it lets the call go on, and problems go to ~/.pr-standards/hook.log.

    python3 checks_run_check.py < event.json         tests: test_checks_run_check.py
"""
import json
import os
import re
import subprocess
import sys

import merged_push_check as m
import pr_check

COMMIT = re.compile(r"(?<![0-9A-Za-z_])[0-9a-fA-F]{7,64}(?![0-9A-Za-z_])")  # a commit id, full or abbreviated
HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
BOLD = re.compile(r"^\s*\*\*([^*]+)\*\*:?\s*$")  # a line that is only **Name**, which pr_check.py takes as a heading
PR_URL = re.compile(r"^https?://github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)(?:[/#?].*)?$")
API = r"^(?:https://api\.github\.com)?/?repos/([^/\s{}]+)/([^/\s{}]+)/pulls/(\d+)"  # {owner} not filled: no match
API_READY = re.compile(API + r"/ccr/ready_for_review/?$")
API_PULL = re.compile(API + r"/?$")
EDIT_VALUES = {"-t", "--title", "-b", "--body", "-F", "--body-file", "-B", "--base", "-m", "--milestone", "-R",
               "--repo", "--add-label", "--remove-label", "--add-reviewer", "--remove-reviewer", "--add-assignee",
               "--remove-assignee", "--add-project", "--remove-project"}
API_VALUES = {"-H", "--header", "-q", "--jq", "-t", "--template", "--hostname", "--cache", "-p", "--preview"}
UNREAD = object()  # a new description this hook can't read


def log(msg):
    m.log("checks-run: " + msg)


# ---------------------------------------------------------------- the description

def checks_run(body):
    """The text under the description's "Checks run" heading (or what pr_check.py takes for one: Tests, Checks), up to
    the next heading of its level or higher; None when it has none. A heading-like line in a code fence isn't one."""
    out, level, found, fenced = [], None, False, False
    for line in (body or "").replace("\r\n", "\n").split("\n"):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced:
            h, b = HEADING.match(line), BOLD.match(line)
            if h or b:
                rank = len(h.group(1)) if h else 7  # a **Name** line ranks below every # heading
                if level is not None and rank <= level:
                    level = None
                if level is None and pr_check.has_heading("Checks run", [h.group(2) if h else b.group(1)]):
                    level, found = rank, True
                    continue
        if level is not None:
            out.append(line)
    return "\n".join(out) if found else None


def stale(body, sha):
    """None when the description's "Checks run" names commit `sha` (a word of 7 to 64 hex digits that starts its id),
    or it has no "Checks run"; else the other ids it names, [] for none. An id there is such a word with a digit and a
    letter, or one alone in backticks (`6074516`): a number (1234567 rows) or a word (defaced) isn't one."""
    section = checks_run(body)
    if section is None:
        log("no \"Checks run\" in the description; let through")
        return None
    found = list(COMMIT.finditer(section))
    if any(sha.lower().startswith(f.group(0).lower()) for f in found):
        return None

    def an_id(f):
        quoted = section[f.start() - 1:f.start()] == "`" == section[f.end():f.end() + 1]
        return quoted or bool(re.search(r"\d", f.group(0)) and re.search(r"[a-fA-F]", f.group(0)))
    return list(dict.fromkeys(f.group(0) for f in found if an_id(f)))


def names(others, head):
    """What "Checks run" names, said against the head commit: "names no commit", or "names `a1b2c3d` but not ..."."""
    if not others:
        return "names no commit"
    shown = ", ".join("`%s`" % w[:12] for w in others[:3]) + (" and %d more" % (len(others) - 3) if len(others) > 3
                                                               else "")
    return "names %s but not %s" % (shown, head[:7])


# ---------------------------------------------------------------- asking GitHub

def get_json(path):
    """GET a REST path of GitHub's API: through `gh api` (signed in, and allowed in cloud sessions), else without gh
    (merged_push_check.rest). Raises merged_push_check.Unreachable when neither answers."""
    why = []
    if m.GH:
        try:
            r = subprocess.run([m.GH, "api", path], capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                return json.loads(r.stdout)
            why.append("gh: " + (r.stderr or r.stdout).strip()[:200])
        except Exception as e:  # gh doesn't start, takes too long, or answers something else
            why.append("gh: %s: %s" % (type(e).__name__, str(e)[:200]))
    try:
        return m.rest(path)
    except Exception as e:
        raise m.Unreachable("; ".join(why + ["REST API: %s: %s" % (type(e).__name__, str(e)[:200])])) from None


def pull(owner, name, number):
    """Pull request owner/name#number as merged_push_check.rest_node gives it, with "repo" (owner/name) added."""
    p = get_json("repos/%s/%s/pulls/%d" % (owner, name, number))
    return dict(m.rest_node(p), repo=(((p.get("base") or {}).get("repo") or {}).get("full_name") or
                                      "%s/%s" % (owner, name)))


def open_pull(owner, name, branches):
    """The open pull request from one of these branches of owner/name (in it, or in its parent for a fork), or None."""
    for branch in branches:
        for p in m.pulls(owner, name, branch):
            if p["state"] == "OPEN":
                return dict(p, repo=p.get("inParent") or "%s/%s" % (owner, name))
    return None


def repo_of(value):
    """(owner, name) of a repository as gh's -R or $GH_REPO take it ([HOST/]OWNER/REPO, or a URL), or None."""
    name = pr_check.repo_name(value)
    return tuple(name.split("/")) if name else None


def base_repo(cwd):
    """(owner, name) of the repository gh works on in this folder: the remote `gh repo set-default` chose, else
    upstream, github, origin, else any GitHub remote; None when there is none."""
    for line in (m.git(cwd, "config", "--get-regexp", r"^remote\..*\.gh-resolved$") or "").splitlines():
        key, _, value = line.partition(" ")
        value = value.strip()
        found = repo_of(value) if "/" in value else (m.github_repo(cwd, key[len("remote."):-len(".gh-resolved")])
                                                     if value == "base" else None)
        if found:
            return found
    remotes = (m.git(cwd, "remote") or "").split()
    for remote in [r for r in ("upstream", "github", "origin") if r in remotes] + sorted(remotes):
        found = m.github_repo(cwd, remote)
        if found:
            return found
    return None


# ---------------------------------------------------------------- reading the command

def gh(words):
    """The words after `gh`, or None for any other program."""
    return words[1:] if os.path.basename(words[0]) in ("gh", "gh.exe") else None


def pr_command(args, verb):
    """(the rest of the words, -R's value) of `gh pr <verb> ...`, or None. -R may come before the verb."""
    if args[:1] != ["pr"]:
        return None
    i, repo = 1, None
    while i < len(args) and args[i].startswith("-"):
        a = args[i]
        if a in ("-R", "--repo"):
            repo, i = (args[i + 1] if i + 1 < len(args) else None), i + 2
            continue
        if a.startswith("--repo="):
            repo = a.split("=", 1)[1]
        elif a.startswith("-R"):
            repo = a[2:]
        i += 1
    if args[i:i + 1] != [verb]:
        return None
    return args[i + 1:], repo


def options(rest, values, repo):
    """(the first positional word, {option: value}, -R's value) of a gh command's words after its verb."""
    first, found, i = None, {}, 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            first = first or (rest[i + 1] if i + 1 < len(rest) else None)
            break
        if a.startswith("--") and "=" in a:
            found[a.split("=", 1)[0]] = a.split("=", 1)[1]
        elif a in values:
            found[a] = rest[i + 1] if i + 1 < len(rest) else ""
            i += 1
        elif re.match(r"^-[A-Za-z]", a) and a[:2] in values and len(a) > 2:
            found[a[:2]] = a[2:]  # -R o/r written -Ro/r
        elif not a.startswith("-") and first is None:
            first = a
        else:
            found[a] = True
        i += 1
    repo = found.get("-R") or found.get("--repo") or repo
    return first, found, repo


def api_call(args):
    """(path, method, {field: (typed, value)}, --input's file) of a `gh api` call, or None."""
    if args[:1] != ["api"]:
        return None
    path, method, fields, given, i = None, None, {}, None, 1
    while i < len(args):
        a, value = args[i], args[i + 1] if i + 1 < len(args) else ""
        if a in ("-X", "--method"):
            method, i = value.upper(), i + 1
        elif a.startswith("--method="):
            method = a.split("=", 1)[1].upper()
        elif a.startswith("-X"):
            method = a[2:].upper()
        elif a in ("-f", "--raw-field", "-F", "--field"):
            key, _, v = value.partition("=")
            fields[key], i = (a in ("-F", "--field"), v), i + 1
        elif a.startswith(("--raw-field=", "--field=")):
            key, _, v = a.split("=", 1)[1].partition("=")
            fields[key] = (a.startswith("--field="), v)
        elif a.startswith(("-f", "-F")) and len(a) > 2:
            key, _, v = a[2:].partition("=")
            fields[key] = (a.startswith("-F"), v)
        elif a == "--input":
            given, i = value, i + 1
        elif a.startswith("--input="):
            given = a.split("=", 1)[1]
        elif a in API_VALUES:
            i += 1
        elif not a.startswith("-") and path is None:
            path = a
        i += 1
    return path, method or ("POST" if fields or given else "GET"), fields, given


def fill(path, cwd, env):
    """gh api's {owner} and {repo} filled in as gh does: from $GH_REPO, else the folder's repository."""
    if "{owner}" not in path and "{repo}" not in path:
        return path
    repo = repo_of(env.get("GH_REPO")) or base_repo(cwd)
    return path.replace("{owner}", repo[0]).replace("{repo}", repo[1]) if repo else path


def read(path, cwd):
    """A file's text, or UNREAD for stdin, a shell expansion, or a file that can't be read."""
    if not path or path == "-" or "$" in path or "`" in path:
        return UNREAD
    path = os.path.expanduser(path)
    try:
        with open(path if os.path.isabs(path) else os.path.join(cwd, path), encoding="utf-8", errors="replace") as f:
            return f.read(8 << 20)
    except OSError:
        return UNREAD


def literal(text):
    return UNREAD if "$" in text or "`" in text else text


def edit_body(args, cwd, env):
    """(whom: ("pr", selector, repo) or ("api", owner, name, number), the new description or UNREAD) when this gh
    command writes a pull request's description; else None."""
    edit = pr_command(args, "edit")
    if edit:
        selector, found, repo = options(edit[0], EDIT_VALUES, edit[1])
        repo = repo or env.get("GH_REPO")
        if "--body-file" in found or "-F" in found:
            body = read(found.get("--body-file") or found.get("-F"), cwd)
        elif "--body" in found or "-b" in found:
            body = literal(found.get("--body") or found.get("-b") or "")
        else:
            return None
        return ("pr", selector, repo), body
    api = api_call(args)
    if not api or api[1] != "PATCH":
        return None
    hit = API_PULL.match(fill(api[0] or "", cwd, env))
    if not hit or ("body" not in api[2] and api[3] is None):
        return None
    whom = ("api", hit.group(1), hit.group(2), int(hit.group(3)))
    if "body" in api[2]:
        typed, value = api[2]["body"]
        return whom, read(value[1:], cwd) if typed and value.startswith("@") else literal(value)
    text = read(api[3], cwd)
    try:
        body = json.loads(text)["body"] if text is not UNREAD else UNREAD
    except (ValueError, KeyError, TypeError):
        return None  # no description in it
    return whom, body if isinstance(body, str) else UNREAD


def ready_call(args, cwd, env):
    """("pr", selector, repo) for a `gh pr ready` that marks a pull request ready, or ("api", owner, name, number) for
    a POST to .../ccr/ready_for_review; else None."""
    ready = pr_command(args, "ready")
    if ready:
        selector, found, repo = options(ready[0], {"-R", "--repo"}, ready[1])
        return None if "--undo" in found else ("pr", selector, repo or env.get("GH_REPO"))
    api = api_call(args)
    hit = api and api[1] == "POST" and API_READY.match(fill(api[0] or "", cwd, env))
    return ("api", hit.group(1), hit.group(2), int(hit.group(3))) if hit else None


def rev(cwd, revision):
    return m.git(cwd, "rev-parse", "-q", "--verify", revision + "^{commit}")


class Command:
    """What a command line does that matters here, in order of appearance: pushes, descriptions written and pull
    requests marked ready."""

    def __init__(self, cmd, cwd):
        self.cmd, self.readies, self.edits = cmd, [], []
        for ccwd, words, env in m.commands(cmd, cwd) if "gh" in cmd else ():
            args = gh(words)
            if args is None:
                continue
            ready = ready_call(args, ccwd, env)
            if ready:
                self.readies.append((ccwd, ready))
            edit = edit_body(args, ccwd, env)
            if edit:
                self.edits.append((ccwd,) + edit)
        self.pushes = []  # [(cwd, (owner, name), branch, commit)]
        for pcwd, push in m.find_pushes(cmd, cwd) if "push" in cmd else ():
            remote, refspecs, skip = m.parse_push(push)
            if skip:
                continue
            remote, written = m.writes(pcwd, remote, refspecs)
            repo = m.github_repo(pcwd, remote)
            for branch, src in written if repo else ():
                self.pushes.append((pcwd, repo, branch, rev(pcwd, src)))

    def head(self, pr):
        """The pull request's head once this command's pushes have run."""
        mine = ((pr.get("headRepository") or {}).get("nameWithOwner") or "").lower()
        for _, repo, branch, commit in self.pushes:
            if commit and ("%s/%s" % repo).lower() == mine and branch == pr.get("headRefName"):
                return commit
        return pr.get("headRefOid")

    def body(self, pr):
        """The pull request's description once this command has run: the last one it writes there, or GitHub's."""
        for cwd, whom, body in reversed(self.edits):
            if is_pr(whom, pr, cwd):
                return body
        return pr.get("body") or ""


def is_pr(whom, pr, cwd):
    """Whether ("pr", selector, repo) or ("api", owner, name, number) names this pull request."""
    if whom[0] == "api":
        return ("%s/%s" % whom[1:3]).lower() == pr["repo"].lower() and whom[3] == pr["number"]
    _, selector, repo = whom
    if repo and pr_check.repo_name(repo) != pr["repo"].lower():
        return False
    url = PR_URL.match(selector or "")
    if url:
        return ("%s/%s" % url.group(1, 2)).lower() == pr["repo"].lower() and int(url.group(3)) == pr["number"]
    if selector and selector.lstrip("#").isdigit():
        return int(selector.lstrip("#")) == pr["number"]
    return (selector or m.git(cwd, "symbolic-ref", "--short", "-q", "HEAD")) == pr.get("headRefName")


def find_ready(cwd, whom):
    """The pull request a ready call names, or None when it can't be told."""
    if whom[0] == "api":
        return pull(whom[1], whom[2], whom[3])
    _, selector, repo = whom
    url = PR_URL.match(selector or "")
    if url:
        return pull(url.group(1), url.group(2), int(url.group(3)))
    repo = repo_of(repo)
    if selector and selector.lstrip("#").isdigit():
        repo = repo or base_repo(cwd)
        return pull(repo[0], repo[1], int(selector.lstrip("#"))) if repo else None
    remote, branches = m.targets(cwd, None, [])  # with no selector, gh's pull request for the current branch
    branches = [selector] if selector else branches
    repo = repo or m.github_repo(cwd, remote)
    return open_pull(repo[0], repo[1], branches) if repo and branches else None


# ---------------------------------------------------------------- the verdicts

def ready_text(pr, head, others):
    short, n = head[:7], pr["number"]
    return ("Not marked ready: %s#%d (%s) has head commit %s, and its description's \"Checks run\" %s. Mark a pull "
            "request ready only once \"Checks run\" gives each check's result on its head commit, CI included, and "
            "names that commit, full or abbreviated (e.g. `CI on %s: ruff, tests passed`). Once CI has run on %s, "
            "update the description (`gh pr edit %d --body-file <full path>`; in a cloud session `gh api -X PATCH "
            "repos/%s/pulls/%d -F body=@<full path>`), then mark it ready again. If a commit after the one checked "
            "changes nothing the checks cover (wording only), say so in \"Checks run\" and name it. Until \"Checks "
            "run\" names %s, this is refused each time. The rule is in the pr-standards:write skill (\"Checks run\")."
            % (pr["repo"], n, pr["url"], short, names(others, head), short, short, n, pr["repo"], n, short))


def push_text(pr, head, others):
    short, n = head[:7], pr["number"]
    return ("Held once: this `git push` puts %s on %s#%d (%s), which is open for review, not a draft, and its "
            "description's \"Checks run\" %s: after the push it reports on an older commit than the one the owner "
            "reviews. Run the push again to go ahead; this hold comes once for each commit pushed. Then, once CI has "
            "run on %s, update \"Checks run\" with each check's result on it, naming %s (`gh pr edit %d --body-file "
            "<full path>`; in a cloud session `gh api -X PATCH repos/%s/pulls/%d -F body=@<full path>`). The rule is "
            "in the pr-standards:write skill (\"Keep the description up with the commits\")."
            % (short, pr["repo"], n, pr["url"], names(others, head), short, short, n, pr["repo"], n))


def first_hold(session, key):
    """Whether this session hasn't been held for this key yet; marks it held. False when the mark can't be kept: a
    hold the next try can't pass would trap the session."""
    folder = os.path.join(m.HOME, "checks-run-held")
    mark = re.sub(r"[^A-Za-z0-9_.-]", "_", "%s--%s" % (session or "no-session", key))[-200:]
    try:
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, mark), "x"):
            pass
    except FileExistsError as e:
        if os.path.isdir(folder):
            return False  # held before
        log("couldn't keep the hold's mark (%s); let through" % e)
        return False
    except OSError as e:
        log("couldn't keep the hold's mark (%s); let through" % e)
        return False
    return True


def judge_ready(command, cwd, whom):
    try:
        pr = find_ready(cwd, whom)
    except Exception as e:  # Unreachable, or a fault of this hook's own
        log("ready %s not checked: %s: %s" % (whom, type(e).__name__, e))
        return None
    if not pr or pr["state"] != "OPEN" or not command.head(pr):
        return None
    body, head = command.body(pr), command.head(pr)
    if body is UNREAD:
        log("%s#%d: its new description can't be read from the command; let through" % (pr["repo"], pr["number"]))
        return None
    others = stale(body, head)
    if others is None:
        return None
    log("%s#%d: refused ready: \"Checks run\" %s" % (pr["repo"], pr["number"], names(others, head)))
    return ready_text(pr, head, others)


def judge_push(command, session, pcwd, repo, branch, commit):
    try:
        pr = open_pull(repo[0], repo[1], [branch])
    except Exception as e:
        log("push of branch %s of %s/%s not checked: %s: %s" % (branch, repo[0], repo[1], type(e).__name__, e))
        return None
    if not pr or pr.get("isDraft") is not False:  # a draft, or GitHub didn't say
        return None
    body = command.body(pr)
    if body is UNREAD:
        log("%s#%d: its new description can't be read from the command; let through" % (pr["repo"], pr["number"]))
        return None
    others = stale(body, commit)
    if others is None:
        return None
    if not first_hold(session, "%s#%d@%s" % (pr["repo"], pr["number"], commit)):
        log("%s#%d: push of %s let through, held once already" % (pr["repo"], pr["number"], commit[:7]))
        return None
    log("%s#%d: held a push: \"Checks run\" %s" % (pr["repo"], pr["number"], names(others, commit)))
    return push_text(pr, commit, others)


def check(cmd, cwd, session=None):
    """The deny text, or None to let the command run. A ready refused comes first: it is refused every time, so a
    push's one hold isn't spent on a command that won't run anyway."""
    if not (("gh" in cmd and "ready" in cmd) or ("git" in cmd and "push" in cmd)):
        return None
    command = Command(cmd, cwd)
    for rcwd, whom in command.readies:
        text = judge_ready(command, rcwd, whom)
        if text:
            return text
    for pcwd, repo, branch, commit in command.pushes:
        text = commit and judge_push(command, session, pcwd, repo, branch, commit)
        if text:
            return text
    return None


def check_mcp(args):
    """The deny text for a GitHub MCP update_pull_request that marks a pull request ready, or None."""
    if args.get("draft") not in (False, "false"):
        return None
    number = args.get("pullNumber") or args.get("pull_number")
    if not (args.get("owner") and args.get("repo") and str(number or "").isdigit()):
        return None
    try:
        pr = pull(args["owner"], args["repo"], int(number))
    except Exception as e:
        log("MCP ready of %s/%s#%s not checked: %s: %s" % (args["owner"], args["repo"], number, type(e).__name__, e))
        return None
    if pr["state"] != "OPEN" or not pr.get("headRefOid"):
        return None
    body = args["body"] if isinstance(args.get("body"), str) else pr.get("body") or ""
    others = stale(body, pr["headRefOid"])
    if others is None:
        return None
    log("%s#%d: refused an MCP ready: \"Checks run\" %s" % (pr["repo"], pr["number"], names(others, pr["headRefOid"])))
    return ready_text(pr, pr["headRefOid"], others)


def answer(data):
    """The hook's JSON answer to a PreToolUse event, or None to say nothing."""
    if not isinstance(data, dict):
        return None
    tool, args = data.get("tool_name") or "", data.get("tool_input") or {}
    if not isinstance(args, dict):
        return None
    if tool == "Bash" and isinstance(args.get("command"), str):
        deny = check(args["command"], data.get("cwd") or os.getcwd(), data.get("session_id"))
    elif re.match(r"^mcp__.*__update_pull_request$", tool):
        deny = check_mcp(args)
    else:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": deny}} if deny else None


def main():
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        out = answer(json.loads(raw) if raw.strip() else {})
        if out:
            print(json.dumps(out))
    except Exception as e:  # never fail the session
        log("error: %s: %s" % (type(e).__name__, e))


if __name__ == "__main__":
    main()
