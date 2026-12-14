#!/usr/bin/env python3
"""pr-standards' PostToolUse hook: after a session opens a pull request or changes one's description, reads the
description GitHub now has and says what it lacks, and, for one it opened, whether GitHub has it as a draft.

The check before the call (pr_check.py) has to cut the description out of a shell command, and can't always: a shell
variable, `--fill`, a file written by another program. This one reads GitHub's copy, so it needs no shell parsing. It
runs after the fact, so it only tells the session, and `gh pr edit` fixes it. Private names are not its job: they have
to be stopped before anything is sent, which pr_check.py does.

The owner's standard opens every pull request as a draft and marks it ready only once every check its "Checks run"
lists has a result. GitHub's own isDraft tells whether one was, however it was opened (`--draft`, `-d`, `draft: true`
in gh api or an MCP tool), so a new one GitHub has as ready for review gets a reminder with the command that makes it a
draft again. It reminds and never blocks: by the time it runs the pull request is open.

It learns which pull request from the call's output (the URL `gh pr create` and `gh pr edit` print, the html_url
`gh api` returns) or from the call itself (a `gh api` path, an MCP tool's arguments), then asks `gh pr view`.

It never fails the session: it always exits 0, and problems go to ~/.pr-standards/hook.log.

    python3 after_check.py < event.json
"""
import json, os, re, subprocess, sys, time

import pr_check

MAX_PRS = 10  # descriptions read after one call
BUDGET = 40  # seconds after which no further one is read; hooks.json gives the hook 60
URL = r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+"
OWN_LINE = re.compile(rf"(?m)^[ \t]*({URL})[ \t\r]*$")  # how gh prints the one it opened or edited; a link in prose isn't
HTML_URL = re.compile(rf'"html_url":\s*"({URL})"')
CREATE = re.compile(r"\bgh\s+pr\s+create\b")
EDIT = re.compile(r"\bgh\s+pr\s+edit\b[\s\S]*?(?<![\w-])(?:--body-file|--body|-b|-F)(?![\w-])")  # a label isn't one
# .../pulls and .../pulls/N, not .../pulls/N/comments or /reviews, whose body is something else
API_PULLS = re.compile(r"""\bgh\s+api\b[\s\S]*?(?<![\w.-])repos/([^\s'"]+?)/pulls(?:/([^\s'"/]+))?(?=[\s'"?]|$)""")
API_BODY = re.compile(r"""(?<![\w-])(?:-f|-F|--field|--raw-field)[\s=]*['"]?body=|(?<![\w-])--input(?![\w-])""")
MCP_TOOL = re.compile(r"^mcp__.*__(create|update)_pull_request$")


def text_of(response):
    """The strings in a tool's response, whatever its shape."""
    if isinstance(response, dict) and "stdout" in response:
        return str(response["stdout"])
    # the JSON itself (a parsed response's "html_url": keeps its name there) and the strings in it, unescaped
    return "\n".join(pr_check.json_strings([json.dumps(response, ensure_ascii=False)]))


def from_mcp(kind, args, response):
    owner, repo = args.get("owner"), args.get("repo")
    if not owner or not repo:
        return []
    if kind == "update":
        number = args.get("pullNumber") or args.get("pull_number")
        return [f"https://github.com/{owner}/{repo}/pull/{int(number)}"] if number and "body" in args else []
    own = rf"https://github\.com/{re.escape(owner)}/{re.escape(repo)}/pull/\d+"
    text = text_of(response)
    # the response's own link first: a whole pull request comes back with links in its body too
    found = re.search(rf'"(?:html_url|url)":\s*"({own})"', text, re.I) or re.search(rf"({own})", text, re.I)
    return [found.group(1)] if found else []


def from_bash(command, response):
    output = text_of(response)
    urls = OWN_LINE.findall(output) if CREATE.search(command) or EDIT.search(command) else []
    api = API_PULLS.search(command)
    if api and API_BODY.search(command):
        path, number = api.groups()
        if re.fullmatch(r"[\w.-]+/[\w.-]+", path) and number and number.isdigit():
            urls.append(f"https://github.com/{path}/pull/{number}")
        else:  # the response is the pull request: its own html_url comes before any link in its text
            urls += HTML_URL.findall(output)[:1] or OWN_LINE.findall(output)
    return urls


def targets(data):
    """The pull requests whose description this call wrote, each once."""
    tool = data.get("tool_name") or ""
    args = data.get("tool_input") or {}
    response = data.get("tool_response")
    mcp = MCP_TOOL.match(tool)
    if mcp:
        urls = from_mcp(mcp.group(1), args, response)
    elif tool == "Bash" and isinstance(args.get("command"), str):
        urls = from_bash(args["command"], response)
    else:
        urls = []
    return list(dict.fromkeys(urls))


def opens(data):
    """Whether this call opens pull requests, not only edits them: `gh pr create`, a `gh api` write to .../pulls
    with no number, an MCP create_pull_request. A line that both opens one and edits another counts as opening."""
    tool = data.get("tool_name") or ""
    mcp = MCP_TOOL.match(tool)
    if mcp:
        return mcp.group(1) == "create"
    command = (data.get("tool_input") or {}).get("command")
    if tool != "Bash" or not isinstance(command, str):
        return False
    api = API_PULLS.search(command)
    return bool(CREATE.search(command) or (api and not api.group(2) and API_BODY.search(command)))


def view(url):
    """{"body": the description GitHub has, "isDraft": True, False, or None when not given}, or None when it can't
    be read."""
    try:
        r = subprocess.run(["gh", "pr", "view", url, "--json", "body,isDraft"], capture_output=True,
                           encoding="utf-8", timeout=10)
        if r.returncode == 0:
            data = json.loads(r.stdout)
            return {"body": data["body"], "isDraft": data.get("isDraft")}
        pr_check.log(f"after: gh pr view {url}: exit {r.returncode}")
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        pr_check.log(f"after: gh pr view {url}: {type(e).__name__}")
    return None


def check(data):
    """The hook's JSON answer, or None when there is nothing to say."""
    urls = targets(data)
    cwd = data.get("cwd") or os.getcwd()
    opened = opens(data)
    start, lines, ready, left = time.monotonic(), [], [], 0
    for i, url in enumerate(urls):
        if i >= MAX_PRS or time.monotonic() - start > BUDGET:
            left = len(urls) - i
            break
        pr = view(url)
        if pr is None:
            continue
        repo = url.split("github.com/", 1)[1].rsplit("/pull/", 1)[0]
        gaps = pr_check.missing(pr["body"], pr_check.template_for(repo, cwd)[0])
        state = {True: "; opened as a draft", False: "; opened ready for review"}.get(pr["isDraft"], "")
        pr_check.log(f"after: {url}: " + (f"lacks {', '.join(gaps)}" if gaps else "passes") + (state if opened else ""))
        if gaps:
            lines.append(f"- {url} lacks {', '.join(gaps)}")
        if opened and pr["isDraft"] is False:  # None: GitHub didn't say, so nothing to remind
            ready.append(url)
    if left:
        lines.append(f"- {left} more were not checked: check them with pr_check.missing()")
    notes = []
    if lines:
        notes.append("pr-standards read back the description GitHub now has:\n" + "\n".join(lines) + "\nFix it with "
                     "`gh pr edit <url> --body-file <full path>`; the standard is in the pr-standards:write skill.")
    if ready:
        notes.append("pr-standards: GitHub has the pull request this call opened as ready for review, not as a "
                     "draft. The owner's standard (pr-standards:write skill): open every pull request as a draft, and "
                     "mark it ready (`gh pr ready`) only once every check its \"Checks run\" lists has a result, CI "
                     "included. Unless that is already so, make it a draft again now:\n"
                     + "\n".join(f"- `gh pr ready {url} --undo`" for url in ready))
    if not notes:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "\n\n".join(notes)}}


def main():
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        data = json.loads(raw) if raw.strip() else {}
        if isinstance(data, dict):
            answer = check(data)
            if answer:
                print(json.dumps(answer))
    except Exception as e:  # never fail the session
        pr_check.log(f"after: error: {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
