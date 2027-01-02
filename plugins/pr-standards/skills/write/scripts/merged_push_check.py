#!/usr/bin/env python3
"""pr-standards' PreToolUse hook on Bash: refuse a `git push` to a branch whose pull request is already merged or closed.

Why: the owner merges pull requests on GitHub at any time. A push to a merged pull request's branch reaches no one:
GitHub doesn't reopen the pull request, nothing reaches its base branch, and the push only recreates the branch the
merge deleted. Sessions pushed to merged pull requests three times (campy #616, #710 and #736) despite a written rule
to check the state before pushing: in #736 the check ran in the same command (`gh pr view 736 --json state ... &&
git push`), printed MERGED, and the push went ahead. So this hook asks GitHub itself.

For each `git push` in the command (after `cd`, `git -C <dir>`, `bash -c '...'`, in && || ; | chains; heredoc bodies
are skipped) it:
  - finds the branch(es) the push writes: from the refspecs (`HEAD`, `src:dst`, `+src:refs/heads/dst`), or with none
    the current branch (its local name and its upstream's name) in the folder the command runs in;
  - finds the GitHub repository from the remote (pushRemote, remote.pushDefault, the branch's remote, origin; or a URL);
  - asks GitHub for pull requests from that branch of that repository, in the repository and in its parent when it
    is a fork: one `gh api graphql` call (~0.3 s); where that fails (no gh, signed out, GraphQL blocked as in cloud
    sessions, no network), GitHub's REST API instead (2 or 3 requests, with $GH_TOKEN or $GITHUB_TOKEN when set,
    else without a sign-in, which public repositories answer);
  - refuses the push when none of them is open and the newest is merged or closed.

It lets through: a push that deletes a branch (--delete, -d, `:branch`), --dry-run, tags only, --all/--mirror (not
judged), a branch with no pull request or with an open one, a non-GitHub remote. It never stops a command because it
broke or GitHub couldn't be reached: when neither gh nor the REST API answers (a private repository with no token,
another repository than a cloud session's own, the rate limit, no network), the push runs, the session is told once
per repository that its pushes there go unchecked, and each such push goes to ~/.pr-standards/hook.log.
A cloud session's remote (http://local_proxy@127.0.0.1:<port>/git/<owner>/<repo>) counts as GitHub.

    python3 merged_push_check.py < event.json         tests: test_merged_push_check.py
"""
import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

HOME = os.environ.get("PR_STANDARDS_HOME") or os.path.join(os.path.expanduser("~"), ".pr-standards")
GH = shutil.which("gh")
GIT = shutil.which("git") or "git"

SEPARATORS = {"&&", "||", ";", "|", "&", "(", ")", "|&", ";;", "{", "}"}
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "time", "fi", "done"}
WRAPPERS = {"env", "command", "nohup", "exec", "builtin", "noglob"}
GIT_OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix",
                     "--config-env"}
REDIRECT = re.compile(r"^\d*(>>?|>\||<<-?|<>?)(.*)$", re.S)
PUSH_OPTS_WITH_ARG = {"-o", "--push-option", "--receive-pack", "--exec", "--repo"}

_PULLS = ("pullRequests(headRefName:$head,first:20,orderBy:{field:CREATED_AT,direction:DESC}){nodes{number state url "
          "createdAt lastEditedAt mergedAt closedAt baseRefName headRefName headRefOid isDraft body "
          "headRepository{nameWithOwner}}}")
QUERY = ("query($owner:String!,$name:String!,$head:String!){repository(owner:$owner,name:$name){nameWithOwner "
         + _PULLS + " parent{nameWithOwner " + _PULLS + "}}}")
# A cloud session's remotes go through a local proxy to GitHub: http://local_proxy@127.0.0.1:<port>/git/<owner>/<repo>
CLOUD_PROXY = re.compile(r"^https?://(?:[^@/\s]+@)?(?:127\.0\.0\.1|localhost)(?::\d+)?/git/([^/\s]+)/([^/\s]+?)"
                         r"(?:\.git)?/?$")


class Unreachable(Exception):
    """No signed-in gh here, and GitHub's REST API didn't answer either: nothing the session could check with."""


def log(msg):
    try:
        os.makedirs(HOME, exist_ok=True)
        with open(os.path.join(HOME, "hook.log"), "a", encoding="utf-8") as f:
            f.write("%s merged-push: %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg))
    except OSError:
        pass


# ---------------------------------------------------------------- reading the command

def strip_heredocs(cmd):
    """Drop heredoc bodies, so text in them (a PR body that mentions `git push`) isn't read as commands."""
    out, ends = [], []
    for line in cmd.split("\n"):
        if ends:
            if line.strip() == ends[0] or (line.lstrip("\t") == ends[0]):
                ends.pop(0)
            continue
        out.append(line)
        for m in re.finditer(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1", line):
            ends.append(m.group(2))
    return "\n".join(out)


def tokens(text):
    lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()")
    lex.whitespace_split = True
    lex.commenters = "#"
    return list(lex)


def segments(cmd):
    """Split a shell command into simple commands (lists of words). Newlines separate commands."""
    cmd = strip_heredocs(cmd)
    segs = []
    try:
        toks = tokens(cmd.replace("\n", " ; "))
    except ValueError:
        toks = []
        for line in cmd.split("\n"):
            try:
                toks += tokens(line) + [";"]
            except ValueError:
                toks += [";"]
    cur, i = [], 0
    while i < len(toks):
        t = toks[i]
        i += 1
        if t in SEPARATORS or (t and set(t) <= set(";&|()")):
            if cur:
                segs.append(cur)
            cur = []
            continue
        m = REDIRECT.match(t)
        if m:  # a redirection is no argument: drop it and, when it stands alone, its target (2>&1 = 2>, &, 1)
            if not m.group(2):
                if i < len(toks) and toks[i] == "&":
                    i += 1
                i += 1
            continue
        cur.append(t)
    if cur:
        segs.append(cur)
    return segs


def unwrap(words):
    """Skip shell keywords, VAR=value assignments and wrappers (env, nohup, timeout N, ...)."""
    i = 0
    while i < len(words):
        w = words[i]
        if w in KEYWORDS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            i += 1
        elif w in WRAPPERS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[i])):
                i += 1
        elif w in ("timeout", "gtimeout"):
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 1
            i += 1  # the duration
        else:
            break
    return words[i:]


def resolve(cwd, path):
    path = os.path.expanduser(path)
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(cwd, path))


def commands(cmd, cwd, depth=0):
    """Yield (cwd, words, {VAR: value} set in front of it) for each simple command in the command line, following `cd`
    and `bash -c '...'`; `cd` and the shell itself aren't yielded. Keywords and wrappers are dropped (unwrap)."""
    for seg in segments(cmd):
        words = unwrap(seg)
        if not words:
            continue
        env = dict(w.split("=", 1) for w in seg[:len(seg) - len(words)] if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w))
        prog = os.path.basename(words[0])
        if prog in ("cd", "pushd") and len(words) >= 2 and not words[1].startswith("-"):
            cwd = resolve(cwd, words[1])
            continue
        if prog in ("cd", "pushd") and len(words) == 1:
            cwd = os.path.expanduser("~")
            continue
        if prog in ("bash", "sh", "zsh") and "-c" in words[1:]:
            k = words.index("-c")
            if k + 1 < len(words) and depth < 3:
                yield from commands(words[k + 1], cwd, depth + 1)
            continue
        yield cwd, words, env


def find_pushes(cmd, cwd):
    """Return [(cwd, push_args)] for each `git push` in the command, following `cd` and `git -C`."""
    found = []
    for wcwd, words, _ in commands(cmd, cwd):
        if os.path.basename(words[0]) not in ("git", "git.exe"):
            continue
        i, gcwd = 1, wcwd
        while i < len(words) and words[i].startswith("-"):
            o = words[i]
            if o == "-C" and i + 1 < len(words):
                gcwd = resolve(gcwd, words[i + 1])
                i += 2
            elif o in GIT_OPTS_WITH_ARG:
                i += 2
            else:
                i += 1
        if i < len(words) and words[i] == "push":
            found.append((gcwd, words[i + 1:]))
    return found


def parse_push(args):
    """Return (remote or None, [refspecs], skip_reason or None)."""
    positional, remote = [], None
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            positional += args[i + 1:]
            break
        if a.startswith("--repo="):
            remote = a.split("=", 1)[1]
        elif a in ("--delete", "-d"):
            return None, [], "delete"
        elif a in ("--dry-run", "-n"):
            return None, [], "dry-run"
        elif a in ("--all", "--mirror", "--branches"):
            return None, [], "all"
        elif a in PUSH_OPTS_WITH_ARG and "=" not in a:
            if a == "--repo" and i + 1 < len(args):
                remote = args[i + 1]
            i += 1
        elif a.startswith("-") and len(a) > 1 and not a.startswith("--") and "d" in a[1:] and "=" not in a:
            return None, [], "delete"  # combined short options such as -fd
        elif a.startswith("-") and len(a) > 1:
            pass
        else:
            positional.append(a)
        i += 1
    if positional:
        remote = positional[0]
    refspecs = positional[1:]
    if "--tags" in args and not refspecs:
        return None, [], "tags"
    return remote, refspecs, None


# ---------------------------------------------------------------- the repository and branch

def git(cwd, *args):
    try:
        r = subprocess.run([GIT, "-C", cwd] + list(args), capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def short(ref):
    return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref


def targets(cwd, remote, refspecs):
    """Return (remote_name_or_url, [branch names written]); the current branch when no refspec is given."""
    remote, written = writes(cwd, remote, refspecs)
    return remote, [branch for branch, _ in written]


def writes(cwd, remote, refspecs):
    """Return (remote_name_or_url, [(branch name written, the local revision written there)]); the current branch
    and HEAD when no refspec is given."""
    cur = git(cwd, "symbolic-ref", "--short", "-q", "HEAD")
    names = []
    if refspecs:
        for r in refspecs:
            r = r.lstrip("+")
            if r.startswith(":"):
                continue  # deletes a branch
            src, _, dst = r.partition(":")
            if not dst:
                dst = src
            if dst in ("HEAD", "@"):
                if not cur:
                    continue
                dst = cur
            if dst.startswith("refs/") and not dst.startswith("refs/heads/"):
                continue  # tags, notes
            names.append((short(dst), src))
    elif cur:
        names.append((cur, "HEAD"))
        up = git(cwd, "config", "--get", "branch.%s.merge" % cur)
        if up and short(up) != cur:
            names.append((short(up), "HEAD"))
    if remote is None:
        for key in (("branch.%s.pushRemote" % cur) if cur else None, "remote.pushDefault",
                    ("branch.%s.remote" % cur) if cur else None):
            if key:
                v = git(cwd, "config", "--get", key)
                if v:
                    remote = v
                    break
        remote = remote or "origin"
    return remote, names


def github_repo(cwd, remote):
    url = remote if ("/" in remote or ":" in remote) else git(cwd, "remote", "get-url", "--push", remote)
    if not url:
        return None
    m = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url) or CLOUD_PROXY.match(url)
    return (m.group(1), m.group(2)) if m else None


# ---------------------------------------------------------------- asking GitHub

def mine(me, nodes):
    """The pull requests whose head is in repository `me`, newest first."""
    me = me.lower()
    own = [n for n in nodes if ((n.get("headRepository") or {}).get("nameWithOwner") or "").lower() == me]
    return sorted(own, key=lambda n: n.get("createdAt") or "", reverse=True)


def from_graphql(data):
    repo = data["data"]["repository"]
    if repo is None:
        return []
    nodes = list(repo["pullRequests"]["nodes"])
    if repo.get("parent"):
        nodes += [dict(n, inParent=repo["parent"]["nameWithOwner"]) for n in repo["parent"]["pullRequests"]["nodes"]]
    return mine(repo["nameWithOwner"], nodes)


def rest(path):
    """GET https://api.github.com/<path>, as JSON. Signed in with $GH_TOKEN or $GITHUB_TOKEN when one is set."""
    import urllib.request
    req = urllib.request.Request("https://api.github.com/" + path, headers={
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "pr-standards-merged-push-check"})
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def rest_node(p):
    """A REST pull request in the GraphQL answer's shape."""
    state = "MERGED" if p.get("merged_at") else ("OPEN" if p.get("state") == "open" else "CLOSED")
    head = ((p.get("head") or {}).get("repo") or {}).get("full_name") or ""
    return {"number": p["number"], "state": state, "url": p.get("html_url") or "", "createdAt": p.get("created_at"),
            "mergedAt": p.get("merged_at"), "closedAt": p.get("closed_at"),
            "baseRefName": (p.get("base") or {}).get("ref"), "headRefName": (p.get("head") or {}).get("ref"),
            "headRefOid": (p.get("head") or {}).get("sha"), "isDraft": p.get("draft"), "body": p.get("body"),
            "headRepository": {"nameWithOwner": head}}


def from_rest(owner, name, branch):
    from urllib.parse import quote
    try:
        info = rest("repos/%s/%s" % (quote(owner, safe=""), quote(name, safe="")))
        me = info["full_name"]
        query = "/pulls?state=all&sort=created&direction=desc&per_page=20&head=" + quote(
            "%s:%s" % (me.split("/")[0], branch), safe="")
        nodes = [rest_node(p) for p in rest("repos/" + me + query)]
        parent = (info.get("parent") or {}).get("full_name")
        if parent:
            nodes += [dict(rest_node(p), inParent=parent) for p in rest("repos/" + parent + query)]
    except Exception as e:  # HTTP errors (404 for a private repository, 403 past the rate limit), no network, odd JSON
        raise Unreachable("%s: %s" % (type(e).__name__, str(e)[:200])) from None
    return mine(me, nodes)


def pulls(owner, name, branch):
    """Pull requests whose head is this branch of owner/name, newest first, from the repo and its parent.

    First gh's GraphQL API; when that fails for any reason (no gh, signed out, GraphQL blocked as in cloud sessions,
    no network, a timeout), GitHub's REST API. Raises Unreachable, saying why each failed, when neither answers."""
    why = []
    if not GH:
        why.append("no gh")
    else:
        try:
            r = subprocess.run([GH, "api", "graphql", "-f", "owner=" + owner, "-f", "name=" + name, "-f",
                                "head=" + branch, "-f", "query=" + QUERY], capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                return from_graphql(json.loads(r.stdout))
            err = (r.stderr or r.stdout).strip()
            why.append("gh: " + (err[4:] if err.startswith("gh: ") else err)[:200])  # gh's own start with "gh: "
        except subprocess.TimeoutExpired:
            why.append("gh api graphql took over 10 s")
        except Exception as e:  # gh doesn't start, or its answer isn't the one asked for
            why.append("gh: %s: %s" % (type(e).__name__, str(e)[:200]))
    try:
        return from_rest(owner, name, branch)
    except Unreachable as e:
        raise Unreachable("; ".join(why + ["REST API: %s" % e])) from None


# ---------------------------------------------------------------- the verdict

def when(iso):
    try:
        t = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
        return "%d %s %d at %s" % (t.day, t.strftime("%B"), t.year, t.strftime("%I:%M %p").lstrip("0"))
    except Exception:
        return iso


def verdict(owner, name, branch, prs):
    """The deny text, or None when the push may go ahead."""
    if not prs or any(p["state"] == "OPEN" for p in prs):
        return None
    p = prs[0]
    where = p.get("inParent") or "%s/%s" % (owner, name)
    ref = "%s#%d" % (where, p["number"])
    base = p.get("baseRefName") or "the base branch"
    if p["state"] == "MERGED":
        what = "was merged on %s" % when(p.get("mergedAt") or "")
        after = ("A push there reaches no one: GitHub doesn't reopen a merged pull request, nothing reaches %s, and "
                 "the push only recreates the branch the merge deleted." % base)
    else:
        what = "was closed without merging on %s" % when(p.get("closedAt") or "")
        after = ("A push there reaches no one while it is closed. Reopen it only if the owner asks you to "
                 "(`gh pr reopen %d`)." % p["number"])
    return ("Refused: this `git push` writes branch `%s` of %s/%s, whose pull request %s (%s) %s, and no pull "
            "request from it is open. %s Put the work on a new branch from the base instead: `git fetch origin && git "
            "switch -c <new-branch> origin/%s`, cherry-pick your commits, push that branch and open a new draft pull "
            "request that links %s. If this is new work that only reuses an old branch name, push it under a new name. "
            "The rule is in the pr-standards:write skill (\"After a pull request is merged or closed\")."
            % (branch, owner, name, ref, p["url"], what, after, base, ref))


def first_time(session, owner, name):
    """Whether this session hasn't yet been told that its pushes to owner/name go unchecked; marks it told."""
    d = os.path.join(HOME, "merged-push-unchecked")
    key = "%s--%s--%s" % (session or "no-session", owner, name)
    marker = os.path.join(d, re.sub(r"[^A-Za-z0-9_.-]", "_", key)[:150])
    try:
        os.makedirs(d, exist_ok=True)
        with open(marker, "x"):
            pass
    except FileExistsError:
        return False
    except OSError:
        pass  # can't keep the mark: tell it anyway
    return True


def check(cmd, cwd, session=None):
    """Return (deny_text or None, note or None)."""
    if "push" not in cmd or "git" not in cmd:
        return None, None
    notes = []
    for pcwd, args in find_pushes(cmd, cwd):
        remote, refspecs, skip = parse_push(args)
        if skip:
            continue
        remote, names = targets(pcwd, remote, refspecs)
        repo = github_repo(pcwd, remote)
        if not repo or not names:
            continue
        for branch in dict.fromkeys(names):
            try:
                prs = pulls(repo[0], repo[1], branch)
            except Exception as e:  # Unreachable, or a fault of this hook's own: the push goes ahead either way
                log("not checked: branch %s of %s/%s: %s" % (branch, repo[0], repo[1], e))
                if first_time(session, repo[0], repo[1]):
                    notes.append("merged-push check couldn't ask GitHub about branch `%s` of %s/%s (%s), so it let "
                                 "the push run unchecked, and won't say so again for %s/%s in this session. Before "
                                 "pushing to the branch of a pull request opened earlier, check that it is still open "
                                 "(`gh api 'repos/%s/%s/pulls?head=%s:%s&state=all' --jq '.[] | [.number, .state, "
                                 ".merged_at]'`, or your GitHub tools); if it was merged or closed, put the work on a "
                                 "new branch from the base and open a new draft pull request."
                                 % (branch, repo[0], repo[1], e, repo[0], repo[1], repo[0], repo[1], repo[0], branch))
                continue
            text = verdict(repo[0], repo[1], branch, prs)
            if text:
                return text, None
    return None, (" ".join(notes) or None)


def answer(data):
    """The hook's JSON answer to a PreToolUse event, or None to say nothing."""
    if not isinstance(data, dict) or data.get("tool_name") != "Bash":
        return None
    cmd = (data.get("tool_input") or {}).get("command") or ""
    if not isinstance(cmd, str):
        return None
    deny, note = check(cmd, data.get("cwd") or os.getcwd(), data.get("session_id"))
    if deny:
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": deny}}
    if note:
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": note}}
    return None


def main():
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        out = answer(json.loads(raw) if raw.strip() else {})
        if out:
            print(json.dumps(out))
    except Exception as e:  # fail open: never stop a command because the hook broke
        log("error: %s: %s" % (type(e).__name__, e))


if __name__ == "__main__":
    main()
