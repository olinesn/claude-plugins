#!/usr/bin/env python3
"""pr-standards' PostToolUse hook on Bash: after a `git push` to an open pull request, or a `gh pr ready`, say when the
pull request's description is older than the commits it describes.

Why: the retro of 23 December 2026 found seven sessions in one day whose description was behind their commits, or
wrong, and reviews that flagged it again and again. after_check.py reads a description back when it is written; nothing
looked at it when the code changed after that.

After a push it takes the open pull request of the branch pushed (merged_push_check.py reads the command and asks
GitHub), and the commits on that branch, by the remote-tracking branch git updates when a push succeeds, that are newer
than the description's last edit. Merges and the base branch's own commits don't count. It says so once per session
for each version of the description, so work in progress pushed ten times gets one note. After `gh pr ready` it asks
GitHub for the pull request's own commits and says it each time: that is when the owner starts reading. There an edit
that changed only "Checks run" doesn't count: the owner's rule writes CI's result there just before.

It reminds and never blocks. A commit made before the description's last edit is taken as described, even when it was
pushed after it. GitHub's REST API doesn't say when a description was edited, so where gh's GraphQL API is blocked (a
cloud session) a push's note names what that push sent, and `gh pr ready` gets none.

It never fails the session: it always exits 0, and problems go to ~/.pr-standards/hook.log.

    python3 push_note.py < event.json         tests: test_merged_push_check.py
"""
import datetime
import json
import os
import re
import subprocess
import sys

import merged_push_check as m

SHOWN = 6  # commits named in a note
QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:"
         "$number){url state body createdAt lastEditedAt userContentEdits(first:50){nodes{editedAt diff}} commits(last:50){nodes{commit{abbreviatedOid committedDate "
         "messageHeadline parents{totalCount}}}}}}}")
READY = re.compile(r"\bgh\s+pr\s+ready\b(?![^\n;&|]*--undo)")
MARKED = re.compile(r"[Pp]ull request ([\w.-]+)/([\w.-]+)#(\d+) is marked as \"ready for review\"")


CHECKS = re.compile(r"(?ms)^##[ \t]+(?:Checks run|Tests)\b.*?(?=^##[ \t]|\Z)")


def described(pr):
    """When the description last changed outside "Checks run", from GitHub's record of its edits (each holds the whole
    text). The owner's rule writes CI's result there just before `gh pr ready`, which says nothing of the rest."""
    def rest(body):
        return CHECKS.sub("", (body or "").replace("\r\n", "\n")).strip()
    edited = pr["lastEditedAt"] or pr["createdAt"]
    for e in sorted((e for e in pr["userContentEdits"]["nodes"] if e.get("diff")), key=lambda e: e["editedAt"],
                    reverse=True):
        if rest(e["diff"]) != rest(pr["body"]):
            break
        edited = e["editedAt"]
    return edited


def seconds(iso):
    return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def pushed_commits(cwd, remote, branch, base, since):
    """["<short id> <subject>"], newest first: the commits on the pushed branch newer than `since`; or, with None, those
    the last push sent."""
    ref = "refs/remotes/%s/%s" % (remote, branch)
    if m.git(cwd, "rev-parse", "-q", "--verify", ref) is None:
        return []  # pushed to a URL, or never: nothing here says what GitHub has
    args = ["log", "--no-merges", "--format=%ct %h %s", "-200"]
    if since is None:
        before = m.git(cwd, "rev-parse", "-q", "--verify", ref + "@{1}")
        if before is None:
            return []  # the branch's first push: the description comes after it
        args += ["%s..%s" % (before, ref)]
    else:
        args += [ref]
    base_ref = "refs/remotes/%s/%s" % (remote, base)
    if base and m.git(cwd, "rev-parse", "-q", "--verify", base_ref):
        args += ["--not", base_ref]
    lines = [line.split(" ", 1) for line in (m.git(cwd, *args) or "").splitlines()]
    return [rest for stamp, rest in lines if since is None or int(stamp) > since]


def told(session, url, edited):
    """Whether this session was already told about this version of the description; marks it told."""
    folder = os.path.join(m.HOME, "push-notes")
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", "%s--%s--%s" % (session or "no-session", url.split("github.com/")[-1], edited))
    try:
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, key[-200:]), "x"):
            return False
    except FileExistsError:
        return True
    except OSError:
        return False  # can't keep the mark: tell it anyway


def text(url, edited, commits, ready):
    named = "\n".join("- " + c for c in commits[:SHOWN])
    if len(commits) > SHOWN:
        named += "\n- and %d more" % (len(commits) - SHOWN)
    n = "%d commit%s" % (len(commits), "" if len(commits) == 1 else "s")
    head = ("pr-standards: %s's description%s was last written on %s, before %s now on it:"
            % (url, ", apart from its checks," if ready else "", m.when(edited), n)
            if edited else "pr-standards: this push added %s to %s, whose description may be older:" % (n, url))
    return ("%s\n%s\nIf they change what it says (what changed, results and test counts, what isn't checked), update it "
            "with `gh pr edit <url> --body-file <full path>` %s. If it still holds, carry on."
            % (head, named, "now: it is marked ready, so the owner may be reading it" if ready else
               "before you ask for the final review or mark it ready"))


def after_push(command, cwd, session):
    notes = []
    for pcwd, args in m.find_pushes(command, cwd):
        remote, refspecs, skip = m.parse_push(args)
        if skip:
            continue
        remote, names = m.targets(pcwd, remote, refspecs)
        repo = m.github_repo(pcwd, remote)
        for branch in dict.fromkeys(names) if repo else []:
            try:
                pr = next((p for p in m.pulls(repo[0], repo[1], branch) if p["state"] == "OPEN"), None)
            except m.Unreachable as e:
                m.log("push note: branch %s of %s/%s: %s" % (branch, repo[0], repo[1], e))
                continue
            if pr is None:
                continue
            # lastEditedAt is null for a description never edited, and missing from the REST API's answer
            edited = (pr["lastEditedAt"] or pr["createdAt"]) if "lastEditedAt" in pr else None
            commits = pushed_commits(pcwd, remote, branch, pr.get("baseRefName"), seconds(edited) if edited else None)
            if commits and not (edited and told(session, pr["url"], edited)):
                notes.append(text(pr["url"], edited, commits, False))
    return notes


def after_ready(output):
    notes = []
    for owner, name, number in dict.fromkeys(MARKED.findall(output)):
        if not m.GH:
            break
        r = subprocess.run([m.GH, "api", "graphql", "-f", "owner=" + owner, "-f", "name=" + name, "-F",
                            "number=" + number, "-f", "query=" + QUERY], capture_output=True, text=True, timeout=10)
        if r.returncode:
            m.log("push note: %s/%s#%s: %s" % (owner, name, number, (r.stderr or r.stdout).strip()[:200]))
            continue
        pr = json.loads(r.stdout)["data"]["repository"]["pullRequest"]
        edited = described(pr)
        new = [c["commit"] for c in reversed(pr["commits"]["nodes"])
               if c["commit"]["parents"]["totalCount"] < 2 and seconds(c["commit"]["committedDate"]) > seconds(edited)]
        if new:
            notes.append(text(pr["url"], edited, ["%s %s" % (c["abbreviatedOid"], c["messageHeadline"]) for c in new],
                              True))
    return notes


def answer(data):
    """The hook's JSON answer to a PostToolUse event, or None to say nothing."""
    if not isinstance(data, dict) or data.get("tool_name") != "Bash":
        return None
    command = (data.get("tool_input") or {}).get("command")
    if not isinstance(command, str):
        return None
    notes, response = [], data.get("tool_response")
    if "push" in command and "git" in command:
        notes += after_push(command, data.get("cwd") or os.getcwd(), data.get("session_id"))
    if READY.search(command):
        out = "%s\n%s" % (response.get("stdout"), response.get("stderr")) if isinstance(response, dict) else str(response)
        notes += after_ready(out)
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "\n\n".join(notes)}} \
        if notes else None


def main():
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        out = answer(json.loads(raw) if raw.strip() else {})
        if out:
            print(json.dumps(out))
    except Exception as e:  # never fail the session
        m.log("push note: error: %s: %s" % (type(e).__name__, e))


if __name__ == "__main__":
    main()
