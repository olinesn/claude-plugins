#!/usr/bin/env python3
"""pr-standards' PreToolUse hook: checks the description of each pull request a session opens.

It looks at `gh pr create`, `gh api .../pulls` POSTs and the GitHub MCP tools' create_pull_request calls. If the
body lacks a required heading or an AI disclosure, it denies that call once, saying what's missing; the next call for
the same pull request goes through. The required headings are those of the target repo's pull request template, or
DEFAULT_HEADINGS when it has none. A heading whose line says "optional" (e.g. `## In short <!-- optional -->`) is
not required.

It also keeps private names out of what a session writes to GitHub or into a commit: pull request titles,
descriptions and comments, issues, and commit messages. The names are in a private file of the owner's
(~/.claude/private-names.txt, or $PR_STANDARDS_PRIVATE_NAMES), one per line as `name => what to write instead`;
never in a repository, which would publish them. A call that contains one is denied every time, not once, with what to
write instead. In a shell command line that publishes, the line is checked with the files it publishes from and the
files it feeds to its commands (`< file`, `cat file |`, "$(cat file)", `xargs -a file`).

It never fails the session: it always exits 0, and problems go to ~/.pr-standards/hook.log.

    python3 pr_check.py hook < event.json
"""
import json, os, re, shlex, subprocess, sys, time

HOME = os.environ.get("PR_STANDARDS_HOME") or os.path.join(os.path.expanduser("~"), ".pr-standards")
DEFAULT_HEADINGS = ["Why", "Change", "Checks run", "Not checked"]
# Other names a heading may go by in the body
ALIASES = {"checks run": ["tests", "checks", "tests run"], "change": ["changes"],
           "what went wrong": ["why", "problem"], "not checked": ["not tested"],
           # a fix says what went wrong; a planned change says what it's for: either fills "Why"
           "why": ["what went wrong", "problem", "motivation", "what its for", "background"]}
TEMPLATE_PATHS = [".github/pull_request_template.md", ".github/PULL_REQUEST_TEMPLATE.md",
                  "pull_request_template.md", "PULL_REQUEST_TEMPLATE.md",
                  "docs/pull_request_template.md", "docs/PULL_REQUEST_TEMPLATE.md"]
DISCLOSURE = re.compile(r"🤖|\bclaude code\b|(?<![a-z])(generated|written|drafted|authored)\b[^\n]{0,40}\b(claude|ai)\b",
                        re.I)
PULLS_PATH = re.compile(r"^/?repos/([^/\s]+)/([^/\s]+)/pulls/?$")
UNKNOWN = object()  # a body this hook can't read (a shell variable, stdin): let the call through
# One shell word, quotes and all
WORD = r"""(?:'[^']*'|"(?:[^"\\]|\\.)*"|\\.|[^\s'"\\;&|()<>`])+"""
# git's global options that take the next word as their value (`-c k=v`, `--git-dir .git`); the others are one word
GIT_VALUE_OPTIONS = r"(?:-[Cc]|--(?:git-dir|work-tree|namespace|super-prefix|config-env))(?=\s)"
# Commands whose text ends up on GitHub or in a commit message: gh pr merge's --subject and --body make the merge
# commit's message, close and reopen post their --comment, and git's global options may come before `commit`
PUBLISHING = re.compile(r"\bgh\s+(pr|issue|release)\s+(create|edit|comment|review|merge|close|reopen)\b"
                        r"|\bgh\s+api\b[^\n]*\b(pulls|issues|comments|releases)\b"
                        rf"|\bgit\s+(?:(?:{GIT_VALUE_OPTIONS}\s+{WORD}|(?!{GIT_VALUE_OPTIONS})-{WORD})\s+)*commit\b")
# Flags that name a file whose text is published: --body-file/-F (gh pr, git commit), -F body=@f, --input f, --file
FILE_FLAGS = ("--body-file", "-F", "--file", "--input")
# Files whose text a command line feeds to a command: on stdin (`< file`, not <<, <<< or <( )), through `cat` into a
# pipe, $( ), ` ` or <( ), and as xargs' argument file
STDIN_FILE = re.compile(rf"(?<![<>])<(?![<>&(])\s*({WORD})")
CAT_INTO = re.compile(rf"(?:^|(?<=[;&|(`\n]))\s*cat((?:\s+{WORD})+?)\s*(?=\|(?!\|)|\)|`)")
XARGS_FILE = re.compile(rf"\bxargs\b[^;&|\n]*?\s(?:-a\s*|--arg-file(?:=|\s+))({WORD})")
MAX_FED = 8 << 20  # characters read of each such file


def iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def log(msg):
    try:
        os.makedirs(HOME, exist_ok=True)
        with open(os.path.join(HOME, "hook.log"), "a") as f:
            f.write(f"{iso()} {msg}\n")
    except OSError:
        pass


# ---------------------------------------------------------------- reading the call

def segments(command):
    """The command's simple commands, each a list of words, split at && || ; | and newlines."""
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")  # an unquoted newline ends a command
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""
    out, cur = [], []
    for tok in lex:
        if set(tok) <= set(";&|()\n"):
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        out.append(cur)
    return out


def literal(value):
    """A body given on the command line, or UNKNOWN when the shell fills it in ("$BODY", "$(cat f)"). A heredoc
    in $(cat <<'EOF' ...) is readable: its text is right there."""
    if "<<" not in value and re.match(r"\s*(\$[A-Za-z_{(]|`)", value):
        return UNKNOWN
    return value


def read_file(path, cwd):
    path = os.path.expanduser(path)
    path = path if os.path.isabs(path) else os.path.join(cwd, path)
    with open(path, errors="replace") as f:
        return f.read()


def flag_values(words, i, names):
    """For words[i] a flag in names (`--body x`, `--body=x`, `-bx`), its value and the next index; else None."""
    w = words[i]
    for n in names:
        if w == n:
            return (words[i + 1] if i + 1 < len(words) else ""), i + 2
        if n.startswith("--") and w.startswith(n + "="):
            return w[len(n) + 1:], i + 1
        if not n.startswith("--") and w.startswith(n) and len(w) > len(n):
            return w[len(n):], i + 1
    return None


def gh_pr_create(words, cwd, command):
    """The pull request a `gh pr create ...` opens: {repo, head, body}."""
    pr = {"repo": None, "head": None, "body": ""}
    i = 3
    while i < len(words):
        for names, key in ((("--body", "-b"), "body"), (("--body-file", "-F"), "file"),
                           (("--repo", "-R"), "repo"), (("--head", "-H"), "head")):
            got = flag_values(words, i, names)
            if got:
                value, i = got
                if key == "file":
                    pr["body"] = UNKNOWN if value == "-" else read_file(value, cwd)
                    if value == "-" and "<<" in command:
                        pr["body"] = command  # a heredoc on stdin: its text is in the command
                else:
                    pr[key] = literal(value) if key == "body" else value
                break
        else:
            i += 1
    return pr


def gh_api_create(words, cwd, command):
    """The pull request a `gh api repos/o/r/pulls ...` POST opens, or None if the call isn't one."""
    path, method, fields, body, head, i = None, None, False, "", None, 2
    while i < len(words):
        w = words[i]
        got = flag_values(words, i, ("--method", "-X"))
        if got:
            method, i = got
            continue
        got = flag_values(words, i, ("--raw-field", "--field", "-f", "-F"))
        if got:
            value, i = got
            fields = True
            key, _, val = value.partition("=")
            typed = w.startswith(("-F", "--field"))
            if key == "body":
                if typed and val.startswith("@"):
                    body = UNKNOWN if val == "@-" else read_file(val[1:], cwd)
                    if val == "@-" and "<<" in command:
                        body = command
                else:
                    body = literal(val)
            elif key == "head":
                head = val
            continue
        got = flag_values(words, i, ("--input",))
        if got:
            value, i = got
            fields = True
            if value == "-":
                body = command if "<<" in command else UNKNOWN
            else:
                data = json.loads(read_file(value, cwd))
                body, head = data.get("body") or "", data.get("head")
            continue
        if flag_values(words, i, ("--header", "-H", "--jq", "-q", "--template", "-t", "--hostname", "--cache",
                                  "--preview", "-p")):
            i = flag_values(words, i, ("--header", "-H", "--jq", "-q", "--template", "-t", "--hostname",
                                       "--cache", "--preview", "-p"))[1]
            continue
        if not w.startswith("-") and path is None:
            path = w
        i += 1
    m = PULLS_PATH.match(path or "")
    if not m or (method or ("POST" if fields else "GET")).upper() != "POST":
        return None
    return {"repo": f"{m.group(1)}/{m.group(2)}", "head": head, "body": body}


def pull_request(data):
    """(the pull request this tool call opens {repo, head, body}, the directory it runs in), or (None, cwd)."""
    tool = data.get("tool_name") or ""
    args = data.get("tool_input") or {}
    cwd = data.get("cwd") or os.getcwd()
    if tool.endswith("create_pull_request"):
        repo = f"{args['owner']}/{args['repo']}" if args.get("owner") and args.get("repo") else None
        return {"repo": repo, "head": args.get("head"), "body": args.get("body") or ""}, cwd
    command = args.get("command") if tool == "Bash" else None
    if not isinstance(command, str) or "gh" not in command:
        return None, cwd
    try:
        segs = segments(command)
    except ValueError:  # unbalanced quotes: a shell would refuse it too
        return None, cwd
    for words in segs:
        while words and re.match(r"^\w+=", words[0]):  # FOO=bar gh ...
            words = words[1:]
        if len(words) >= 2 and words[0] == "cd":
            cwd = os.path.join(cwd, os.path.expanduser(words[1]))
        if len(words) >= 3 and words[0] == "gh" and words[1] == "pr" and words[2] == "create":
            return gh_pr_create(words, cwd, command), cwd
        if len(words) >= 3 and words[0] == "gh" and words[1] == "api":
            pr = gh_api_create(words, cwd, command)
            if pr:
                return pr, cwd
    return None, cwd


# ---------------------------------------------------------------- what's required

def git(cwd, *args):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=5)
    return r.stdout.strip() if r.returncode == 0 else ""


def github_repo(root):
    """owner/name of the repo at root, from its origin remote, or None."""
    url = git(root, "remote", "get-url", "origin")
    m = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(\.git)?/?$", url) or \
        re.search(r"/git/([^/\s]+)/([^/\s]+?)(\.git)?/?$", url)  # a cloud session's git proxy
    return f"{m.group(1)}/{m.group(2)}".lower() if m else None


def local_template(root):
    for p in TEMPLATE_PATHS:
        path = os.path.join(root, p)
        if os.path.isfile(path):
            with open(path, errors="replace") as f:
                return f.read()
    return None  # none, or several in .github/PULL_REQUEST_TEMPLATE/: the default applies


def remote_template(repo):
    try:
        r = subprocess.run(["gh", "api", f"repos/{repo}/contents/.github/pull_request_template.md",
                            "-H", "Accept: application/vnd.github.raw"], capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"template of {repo}: {type(e).__name__}")
        return None
    return r.stdout if r.returncode == 0 and r.stdout.strip() else None


def template_for(repo, cwd):
    """(the target repo's pull request template, or None; the local repo's root, or None)."""
    root = git(cwd, "rev-parse", "--show-toplevel") if os.path.isdir(cwd) else ""
    if root and (not repo or github_repo(root) in (None, repo.lower())):
        return local_template(root), root
    return (remote_template(repo) if repo else None), root or None


def headings(markdown, required_only=False):
    """The headings of a markdown text: `## Name` lines, and lines that are only `**Name**`. Text in code fences
    is skipped. With required_only, a heading whose line says "optional" is left out."""
    out, fenced = [], False
    for line in markdown.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:
            continue
        m = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line) or re.match(r"^\s*\*\*([^*]+)\*\*:?\s*$", line)
        if not m:
            continue
        if required_only and re.search(r"\boptional\b", line, re.I):
            continue
        text = re.sub(r"<!--.*?-->", "", m.group(1)).strip()
        if text:
            out.append(text)
    return out


def norm(s):
    return re.sub(r"[^a-z0-9 ]+", "", re.sub(r"[`*_:\"]", "", s.lower())).strip()


def has_heading(name, found):
    names = [n for n in (norm(p) for p in name.split("/")) if n]
    for n in list(names):
        names += ALIASES.get(n, [])
    found = [norm(f) for f in found]
    return any(f == n or f.startswith(n + " ") or f == n + "s" for f in found for n in names)


def missing(body, template):
    required = headings(template, required_only=True) if template else []
    required = required or DEFAULT_HEADINGS
    found = headings(body)
    out = [f'"{h}"' for h in required if not has_heading(h, found)]
    if not DISCLOSURE.search(body):
        out.append('an AI disclosure (as the first line: "🤖 *Auto-generated by Claude Code, not typed by olinesn.*")')
    return out


# ---------------------------------------------------------------- private names

def private_names():
    """[(regex, name, what to write instead)] from the owner's private file; [] when there is none."""
    path = os.environ.get("PR_STANDARDS_PRIVATE_NAMES") or os.path.join(os.path.expanduser("~"), ".claude",
                                                                          "private-names.txt")
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name, _, instead = (p.strip() for p in line.partition("=>"))
        words = [re.escape(w) for w in re.split(r"[\s_-]+", name) if w]
        if words:
            # whole words, any case, any spacing or hyphen between them, a plural allowed
            out.append((re.compile(r"(?<![A-Za-z0-9])" + r"[\s_-]+".join(words) + r"s?(?![A-Za-z0-9])", re.I),
                        name, instead))
    return out


def published_text(data, cwd):
    """The text this tool call would publish (a command and the files it reads its text from), or None."""
    tool = data.get("tool_name") or ""
    args = data.get("tool_input") or {}
    if tool.startswith("mcp__") and re.search(r"(pull_request|issue|comment|review)", tool):
        return json.dumps(args, ensure_ascii=False)
    command = args.get("command") if tool == "Bash" else None
    if not isinstance(command, str) or not PUBLISHING.search(command):
        return None
    text = [command]
    try:
        words = shlex.split(command, comments=False)
    except ValueError:
        words = command.split()
    for i, w in enumerate(words):
        value = None
        for flag in FILE_FLAGS:
            if w == flag and i + 1 < len(words):
                value = words[i + 1]
            elif flag.startswith("--") and w.startswith(flag + "="):
                value = w[len(flag) + 1:]
        if value and "=@" in value:
            value = value.split("=@", 1)[1]  # -F body=@file
        elif value and "=" in value:
            value = None  # -F key=value: the value is in the command already
        if value and value != "-":
            try:
                text.append(read_file(value, cwd))
            except OSError:
                pass
    for path in fed_files(command):
        text.append(fed_text(path, cwd))
    return "\n".join(text)


def fed_files(command):
    """The files a command line feeds to its commands, whose text a publishing command may publish:
    `cat f | gh pr comment 3 -F -`, `xargs git commit -m < f`, `git commit -m "$(cat f)"`, `xargs -a f ...`."""
    words = [m.group(1) for rx in (STDIN_FILE, XARGS_FILE) for m in rx.finditer(command)]
    words += [w for m in CAT_INTO.finditer(command) for w in re.findall(WORD, m.group(1))]
    out = []
    for w in words:
        try:
            parts = shlex.split(w)
        except ValueError:
            parts = [w]
        if len(parts) == 1 and parts[0] and not parts[0].startswith("-"):  # not an option or `-`, stdin itself
            out.append(parts[0])
    return out


def fed_text(path, cwd):
    """The text of a file fed to a command, or "" when it isn't a regular file: a pipe or device could block."""
    path = os.path.expanduser(path)
    path = path if os.path.isabs(path) else os.path.join(cwd, path)
    try:
        if os.path.isfile(path):
            with open(path, errors="replace") as f:
                return f.read(MAX_FED)
    except OSError:
        pass
    return ""


def private_check(data, cwd):
    """A deny reason naming each private name this call would publish, or None."""
    names = private_names()
    if not names:
        return None
    text = published_text(data, cwd)
    if not text:
        return None
    found = [(name, instead) for rx, name, instead in names if rx.search(text)]
    if not found:
        return None
    said = "; ".join(f'"{n}": write "{i}" instead' if i else f'"{n}"' for n, i in found)
    return ("Not sent: this would put a private name on GitHub or in a commit message (" + said + "). Name machines "
            "by make and model, and leave out lab, people's and host names. Rewrite it, then run it again.")


# ---------------------------------------------------------------- the hook

def remind_once(key):
    """True the first time for this key, False after that."""
    d = os.path.join(HOME, "held")
    os.makedirs(d, exist_ok=True)
    mark = os.path.join(d, re.sub(r"[^\w.-]", "_", key)[:200])
    if os.path.exists(mark):
        return False
    with open(mark, "w") as f:
        f.write(iso())
    return True


def check(data):
    """The hook's JSON answer, or None to let the call through."""
    private = private_check(data, data.get("cwd") or os.getcwd())
    if private:  # every time, not once: a private name never goes through
        log(f"{data.get('session_id')}: held for a private name")
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": private}}
    pr, cwd = pull_request(data)
    if not pr or pr["body"] is UNKNOWN:
        if pr:
            log(f"{data.get('session_id')}: body not readable from the command; let through")
        return None
    template, root = template_for(pr["repo"], cwd)
    gaps = missing(pr["body"], template)
    if not gaps:
        return None
    head = pr["head"] or (git(root, "rev-parse", "--abbrev-ref", "HEAD") if root else "")
    key = f"{data.get('session_id') or 'unknown'}-{pr['repo'] or github_repo(root or cwd) or 'repo'}-{head}"
    if not remind_once(key):
        log(f"{key}: still missing {', '.join(gaps)}; let through, as held once already")
        return None
    source = "its pull request template" if template else "the default standard"
    reason = (f"Not opened yet: the description lacks {', '.join(gaps)} (required by {source}). "
              "Rewrite it to the standard in the pr-standards:write skill, then open the pull request again.")
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def main():
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        data = json.loads(raw) if raw.strip() else {}
        if isinstance(data, dict):
            answer = check(data)
            if answer:
                print(json.dumps(answer, ensure_ascii=False))
    except Exception as e:  # never fail the session
        log(f"error: {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
