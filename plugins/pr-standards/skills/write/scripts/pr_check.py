#!/usr/bin/env python3
"""pr-standards' PreToolUse hook: checks the description of each pull request a session opens.

It looks at `gh pr create`, `gh api .../pulls` POSTs and the GitHub MCP tools' create_pull_request calls. If the
body lacks a required heading or an AI disclosure, it denies that call once, saying what's missing; the next call for
the same pull request goes through. The required headings are those of the target repo's pull request template, or
DEFAULT_HEADINGS when it has none. A heading whose line says "optional" (e.g. `## In short <!-- optional -->`) is
not required.

Before that, it holds once a pull request to another repo than the session's own (other_repo): the desktop app binds
a pull request, and runs CI Auto-fix on it, only for the repo the session started in. A fork and its upstream, both
remotes of the session's checkout, count as one repo. When it can't tell either repo, the call goes on.

It also keeps private names out of what a session writes to GitHub or into a commit: pull request titles,
descriptions and comments, issues, and commit messages. The names are in a private file of the owner's
(~/.claude/private-names.txt, or $PR_STANDARDS_PRIVATE_NAMES), one per line as `name => what to write instead`;
never in a repository, which would publish them. A call that contains one is denied every time, not once, with what to
write instead. In a shell command line only the text its publishing commands publish is checked (published_parts),
not the ssh or cd beside them; a publishing command it can't read with confidence has the whole line checked, with the
files the line feeds to its commands (`< file`, `cat file |`, "$(cat file)", `xargs -a file`).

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
# How a private name may be written: between its words any spacing or none (spaces of any kind, line breaks, any
# dash, an underscore, an invisible zero-width space or soft hyphen, markdown's * ` ~ around one word), and, around
# it, anything but a Latin letter (a digit, punctuation, a space, other scripts), or a capital where CamelCase starts
# the next word. A small letter right before or after it makes another word: squillfeather isn't Quillfeather.
NAME_SPACING = r"[\s_*`~\-\u2010-\u2015\u2212\ufe58\ufe63\uff0d\u00ad\u200b-\u200f\u2060-\u2064\ufeff]*"
NAME_START = r"(?:(?<![A-Za-z])|(?<=(?-i:[a-z]))(?=(?-i:[A-Z])))"
NAME_END = r"(?:(?![A-Za-z])|(?<=(?-i:[a-z]))(?=(?-i:[A-Z])))"
# bash's $'...' strings, whose \n is a line break
ANSI_C = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.S)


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
    if os.path.exists(path) and not os.path.isfile(path):  # a pipe or device could block the hook
        raise OSError(f"not a regular file: {path}")  # as for a missing file: logged, and let through
    with open(path, errors="replace") as f:
        return f.read(MAX_FED)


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
        env = {}
        while words and re.match(r"^\w+=", words[0]):  # FOO=bar gh ...
            key, _, value = words[0].partition("=")
            env[key], words = value, words[1:]
        if len(words) >= 2 and words[0] == "cd":
            cwd = os.path.join(cwd, os.path.expanduser(words[1]))
        if len(words) >= 3 and words[0] == "gh" and words[1] == "pr" and words[2] == "create":
            pr = gh_pr_create(words, cwd, command)
            pr["repo"] = pr["repo"] or env.get("GH_REPO")  # gh's -R wins over $GH_REPO
            return pr, cwd
        if len(words) >= 3 and words[0] == "gh" and words[1] == "api":
            pr = gh_api_create(words, cwd, command)
            if pr:
                return pr, cwd
    return None, cwd


# ---------------------------------------------------------------- what's required

def git(cwd, *args):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=5)
    return r.stdout.strip() if r.returncode == 0 else ""


def repo_of_url(url):
    """owner/name, lower case, of a GitHub remote's URL, or None."""
    m = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(\.git)?/?$", url) or \
        re.search(r"/git/([^/\s]+)/([^/\s]+?)(\.git)?/?$", url)  # a cloud session's git proxy
    return f"{m.group(1)}/{m.group(2)}".lower() if m else None


def github_repo(root):
    """owner/name of the repo at root, from its origin remote, or None."""
    return repo_of_url(git(root, "remote", "get-url", "origin"))


def github_repos(root):
    """owner/name of every GitHub remote of the repo at root (origin, a fork, upstream), as a set; empty when root
    isn't a git repo or has none."""
    if not root or not os.path.isdir(root):
        return set()
    lines = git(root, "config", "--get-regexp", r"^remote\..*\.url$").splitlines()
    return {r for r in (repo_of_url(line.split(None, 1)[-1]) for line in lines) if r}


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
            # whole names, any case, any spacing or none between the words, a plural allowed (NAME_SPACING)
            out.append((re.compile(NAME_START + NAME_SPACING.join(words) + "s?" + NAME_END, re.I), name, instead))
    return out


class Unsure(Exception):
    """A command this hook can't read with confidence: it then checks the whole command line."""


SHELL_OPS = ("<<<", "<<-", "&>>", "&&", "||", "|&", ";;", "<<", ">>", ">|", "<>", "<&", ">&", "&>",
             "<", ">", "&", "|", ";", "\n", "(", ")")
SEPARATORS = ("&&", "||", "|&", ";;", "&", "|", ";", "\n", "(", ")")


class _Reader:
    """Reads a bash command line as far as this hook needs: its simple commands, with their words, redirects and
    heredocs. Raises Unsure where it can't follow the shell."""

    def __init__(self, s, i, close):
        self.s, self.i, self.close = s, i, close  # close: ")" inside $( ... ), else None
        self.segs, self.pending, self.depth = [], [], 0
        self.cur, self.target = None, None  # the word being read; a redirect waiting for its word
        self.seg = self._new(i, False)

    @staticmethod
    def _new(start, piped):
        return {"start": start, "end": start, "words": [], "redirects": [], "heredocs": [], "piped": piped}

    def _add(self, text, sure=True, quoted=False):
        if self.cur is None:
            self.cur = [[], True, False]
        self.cur[0].append(text)
        self.cur[1] = self.cur[1] and sure
        self.cur[2] = self.cur[2] or quoted

    def _end_word(self):
        if self.cur is None:
            return
        text, sure, quoted = "".join(self.cur[0]), self.cur[1], self.cur[2]
        self.cur = None
        if self.target in ("<<", "<<-"):  # its body starts after the next newline, expanded unless quoted
            self.pending.append((text, self.target == "<<-", not quoted, self.seg))
        if self.target:
            self.seg["redirects"].append((self.target, text, sure))
        else:
            self.seg["words"].append((text, sure))
        self.target = None

    def _end_seg(self, end):
        self._end_word()
        if self.target:
            raise Unsure("a redirect without its target")
        self.seg["end"] = end
        if self.seg["words"] or self.seg["redirects"]:
            self.segs.append(self.seg)

    def _heredocs(self):
        s = self.s
        for delim, strip, expands, seg in self.pending:
            lines = []
            while True:
                if self.i >= len(s):
                    raise Unsure("a heredoc without its end")
                j = s.find("\n", self.i)
                j = len(s) if j < 0 else j
                line, self.i = s[self.i:j], j + 1
                if (line.lstrip("\t") if strip else line) == delim:
                    break
                lines.append(line)
            body = "\n".join(lines)
            seg["heredocs"].append((body, not (expands and re.search(r"[$`]", body))))
        self.pending = []

    def _dollar(self, quoted=False):
        s, i = self.s, self.i
        nxt = s[i + 1:i + 2]
        if nxt == "(":
            inner, end = _Reader(s, i + 2, ")").run()
            self._add(s[i:end], sure=_cat_heredoc(inner))
            self.i = end
        elif nxt == "{":
            j, depth = i + 2, 1
            while depth:
                if j >= len(s):
                    raise Unsure("an open ${")
                depth += {"{": 1, "}": -1}.get(s[j], 0)
                j += 1
            self._add(s[i:j], sure=False)
            self.i = j
        elif nxt == "'" and not quoted:  # $'...'
            j = i + 2
            while j < len(s) and s[j] != "'":
                j += 2 if s[j] == "\\" else 1
            if j >= len(s):
                raise Unsure("an open $'")
            self._add(s[i:j + 1], sure=False)
            self.i = j + 1
        elif nxt == '"' and not quoted:  # $"...": a "..." string
            self.i += 1
        elif nxt and (nxt.isalnum() or nxt in "_@*#?$!-"):
            name = re.match(r"[A-Za-z_][A-Za-z0-9_]*|.", s[i + 1:]).group()
            self._add(s[i:i + 1 + len(name)], sure=False)
            self.i = i + 1 + len(name)
        else:
            self._add("$")
            self.i += 1

    def _backtick(self):
        s, j = self.s, self.i + 1
        while j < len(s) and s[j] != "`":
            j += 2 if s[j] == "\\" else 1
        if j >= len(s):
            raise Unsure("an open `")
        self._add(s[self.i:j + 1], sure=False)
        self.i = j + 1

    def _double(self):
        s = self.s
        self.i += 1
        self._add("", quoted=True)
        while True:
            if self.i >= len(s):
                raise Unsure('an open "')
            c = s[self.i]
            if c == '"':
                self.i += 1
                return
            if c == "\\" and s[self.i + 1:self.i + 2] in ('$', '`', '"', "\\", "\n"):
                if s[self.i + 1] != "\n":
                    self._add(s[self.i + 1])
                self.i += 2
            elif c == "$":
                self._dollar(quoted=True)
            elif c == "`":
                self._backtick()
            else:
                self._add(c)
                self.i += 1

    def run(self):
        """([simple command], the index after `close`)."""
        s, n = self.s, len(self.s)
        while self.i < n:
            c = s[self.i]
            if c in " \t\r":
                self._end_word()
                self.i += 1
            elif c == "\\":
                if self.i + 1 >= n:
                    raise Unsure("a trailing backslash")
                if s[self.i + 1] != "\n":  # else a line continuation
                    self._add(s[self.i + 1], quoted=True)
                self.i += 2
            elif c == "'":
                j = s.find("'", self.i + 1)
                if j < 0:
                    raise Unsure("an open '")
                self._add(s[self.i + 1:j], quoted=True)
                self.i = j + 1
            elif c == '"':
                self._double()
            elif c == "$":
                self._dollar()
            elif c == "`":
                self._backtick()
            elif c == "#" and self.cur is None:  # a comment, to the end of the line
                j = s.find("\n", self.i)
                self.i = n if j < 0 else j
            else:
                op = next((o for o in SHELL_OPS if s.startswith(o, self.i)), None)
                if op is None:
                    self._add(c)
                    self.i += 1
                    continue
                if op[0] in "<>" and self.cur is not None and not self.cur[2] and "".join(self.cur[0]).isdigit():
                    self.cur = None  # 2>&1: a file descriptor, not a word
                start, self.i = self.i, self.i + len(op)
                if op not in SEPARATORS:
                    self._end_word()
                    if self.target:
                        raise Unsure("two redirects in a row")
                    self.target = op
                    continue
                self._end_seg(start)
                if op == ")":
                    if not self.depth:
                        if self.close != ")" or self.pending:
                            raise Unsure("an unmatched )")
                        return self.segs, self.i
                    self.depth -= 1
                elif op == "(":
                    self.depth += 1
                if op == "\n" and self.pending:
                    self._heredocs()
                self.seg = self._new(self.i, op in ("|", "|&"))
        self._end_seg(n)
        if self.close or self.depth or self.pending:
            raise Unsure("an open $(, ( or heredoc")
        return self.segs, n


def _cat_heredoc(segs):
    """True for the inside of $(cat <<'EOF' ... EOF): its output is the heredoc's text, all there in the command."""
    return (len(segs) == 1 and segs[0]["words"] == [("cat", True)] and len(segs[0]["heredocs"]) == 1
            and segs[0]["heredocs"][0][1] and all(op in ("<<", "<<-") for op, _, _ in segs[0]["redirects"]))


def shell_segments(command):
    """The simple commands of a shell command line, split at && || ; | & ( ) and newlines outside quotes,
    substitutions and heredocs: [{"words": [(text, sure)], "redirects": [(op, text, sure)], "heredocs":
    [(text, sure)], "piped", "start", "end"}]. A word is sure when what the shell makes of it is all in its text: no
    variable or command substitution, except $(cat <<'EOF' ... EOF). Raises Unsure where it can't follow."""
    return _Reader(command, 0, None).run()[0]


ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
# Words in front of a command that leave it the same command
LEADING = {"!", "{", "if", "then", "elif", "else", "do", "while", "until", "time", "command", "exec"}
# Commands that change what later commands see in ways this hook can't follow
ENV_CHANGERS = {"export", "source", ".", "eval", "alias", "set", "declare", "typeset", "readonly", "local"}
GIT_GLOBAL_FLAGS = {"--no-pager", "-P", "-p", "--paginate", "--bare", "--no-replace-objects", "--literal-pathspecs",
                    "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs", "--no-optional-locks",
                    "--no-advice"}
# git commit's options that take a value, as short letters where they have one
COMMIT_VALUES = {"--message": "m", "--file": "F", "--reuse-message": "C", "--reedit-message": "c",
                 "--template": "t", "--author": "", "--date": "", "--cleanup": "", "--fixup": "", "--squash": "",
                 "--trailer": "", "--pathspec-from-file": ""}
COMMIT_FLAGS = {"--all", "--patch", "--signoff", "--no-signoff", "--no-verify", "--verify", "--edit", "--no-edit",
                "--include", "--only", "--interactive", "--verbose", "--quiet", "--null", "--dry-run", "--short",
                "--branch", "--porcelain", "--long", "--status", "--no-status", "--amend", "--no-post-rewrite",
                "--allow-empty", "--allow-empty-message", "--reset-author", "--no-gpg-sign", "--pathspec-file-nul",
                "--ahead-behind", "--no-ahead-behind"}
COMMIT_OPTIONAL = {"--gpg-sign", "--untracked-files"}  # a value only after =
# The gh commands that publish: (short options that take a value, short options that don't)
GH_SHORT = {("pr", "create"): ("aBbFHlmprTtR", "defw"), ("pr", "edit"): ("BbFmtR", ""),
            ("pr", "comment"): ("bFR", "ew"), ("pr", "review"): ("bFR", "acr"),
            ("issue", "create"): ("abFlmpTtR", "ew"), ("issue", "edit"): ("bFmtR", ""),
            ("issue", "comment"): ("bFR", "ew"), ("release", "create"): ("nFtR", "dp"),
            ("release", "edit"): ("nFtR", ""), ("pr", "merge"): ("AbFtR", "dmrs"), ("pr", "close"): ("cR", "d"),
            ("pr", "reopen"): ("cR", ""), ("issue", "close"): ("crR", ""), ("issue", "reopen"): ("cR", "")}
# Long options whose meaning depends on the command: --comment is a flag of `gh pr review`, and takes the comment
# in close and reopen; merge's --subject and --author-email go into the merge commit
GH_LONG_EXTRA = {("pr", "merge"): {"--subject", "--author-email", "--match-head-commit"},
                 ("pr", "close"): {"--comment"}, ("pr", "reopen"): {"--comment"},
                 ("issue", "close"): {"--comment", "--reason", "--duplicate-of"}, ("issue", "reopen"): {"--comment"}}
GH_EXTRA_FLAGS = {("pr", "merge"): {"--admin", "--auto", "--delete-branch", "--disable-auto", "--merge", "--rebase",
                                    "--squash"}, ("pr", "close"): {"--delete-branch"}}
GH_LONG_VALUES = {"--assignee", "--base", "--body", "--body-file", "--head", "--label", "--milestone", "--project",
                  "--recover", "--reviewer", "--template", "--title", "--repo", "--add-assignee", "--add-label",
                  "--add-project", "--add-reviewer", "--remove-assignee", "--remove-label", "--remove-project",
                  "--remove-reviewer", "--discussion-category", "--notes", "--notes-file", "--notes-start-tag",
                  "--target", "--tag"}
GH_LONG_FLAGS = {"--draft", "--dry-run", "--editor", "--fill", "--fill-first", "--fill-verbose",
                 "--no-maintainer-edit", "--web", "--remove-milestone", "--create-if-none", "--delete-last",
                 "--edit-last", "--yes", "--approve", "--comment", "--request-changes", "--fail-on-no-commits",
                 "--generate-notes", "--latest", "--notes-from-tag", "--prerelease", "--verify-tag"}
API_SHORT = {"X": "--method", "H": "--header", "q": "--jq", "t": "--template", "p": "--preview",
             "f": "--raw-field", "F": "--field"}
API_LONG_VALUES = set(API_SHORT.values()) | {"--hostname", "--cache", "--input"}
API_LONG_FLAGS = {"--include", "--paginate", "--silent", "--slurp", "--verbose"}


def _options(rest, short_values, short_flags, long_values, long_flags, short_optional="", gh=False):
    """Walks a command's arguments: yields (option, value) for each option that takes a value, (option, None) for
    each that doesn't, and (None, word) for each other argument. Short options are their letter, and may be grouped
    (-qam). short_optional letters take the rest of their word, if any (git's -S[keyid]); with gh, -F=file is
    -F file. Raises Unsure on an option it doesn't know."""
    j = 0
    while j < len(rest):
        a = rest[j]
        j += 1
        if a == "--":
            for w in rest[j:]:
                yield None, w
            return
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            if name in long_flags:
                yield name, None
                continue
            if name not in long_values:
                raise Unsure(f"an option it doesn't know: {name}")
            if not eq:
                if j >= len(rest):
                    raise Unsure(f"{name} without its value")
                val, j = rest[j], j + 1
            yield name, val
        elif a.startswith("-") and len(a) > 1:
            for k in range(1, len(a)):
                ch = a[k]
                if ch in short_values:
                    val = a[k + 1:]
                    if gh and val.startswith("="):
                        val = val[1:]
                    if not val:
                        if j >= len(rest):
                            raise Unsure(f"-{ch} without its value")
                        val, j = rest[j], j + 1
                    yield ch, val
                    break
                if ch in short_optional:
                    yield ch, None
                    break
                if ch not in short_flags:
                    raise Unsure(f"an option it doesn't know: -{ch}")
                yield ch, None
        else:
            yield None, a


def _file(path, cwd, command):
    """The text of a file a command publishes. Unsure when it can't be read, or when the command line might write
    it first: its name appears elsewhere in the line."""
    name = os.path.basename(path.rstrip("/"))
    if not name or len(re.findall(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", command)) > 1:
        raise Unsure(f"the command line may write {name} first")
    full = os.path.expanduser(path)
    if not os.path.isabs(full):
        if cwd is None:
            raise Unsure("a relative path from a directory it can't follow")
        full = os.path.join(cwd, full)
    if os.path.exists(full) and not os.path.isfile(full):  # a pipe or device could block the hook
        raise Unsure("a published file that isn't a regular file")
    try:
        with open(full, errors="replace") as f:
            return f.read(MAX_FED)
    except OSError as e:
        raise Unsure(f"{type(e).__name__} on a published file") from e


def _stdin(seg, cwd, command):
    """The text a command reads on stdin: its heredoc, here-string or `< file`, or the files or heredoc of a
    `cat` piped into it."""
    texts = [b for b, _ in seg["heredocs"]] + [t for op, t, _ in seg["redirects"] if op == "<<<"]
    texts += [_file(t, cwd, command) for op, t, _ in seg["redirects"] if op == "<"]
    if seg["piped"]:  # both, when a redirect comes with the pipe: bash takes the redirect, and either may be read
        texts += _cat_before(seg, cwd, command)
    if not texts:
        raise Unsure("stdin from outside the command line")
    return texts


def _cat_before(seg, cwd, command):
    """The text of `cat [options] file... |` or `cat <<EOF |` piped into seg: its files or heredoc. Unsure for
    anything else before the pipe, or a cat that reads its own stdin (`-`, or no file and no heredoc)."""
    before = seg.get("before")
    if not before or before["piped"] or not all(ok for _, ok in before["words"]) \
            or not all(ok for *_, ok in before["redirects"]) or not all(ok for _, ok in before["heredocs"]):
        raise Unsure("stdin from the command before it")
    words = [w for w, _ in before["words"]]
    files = [w for w in words[1:] if w == "-" or not w.startswith("-")]
    if words[:1] != ["cat"] or "-" in files or any(op not in ("<<", "<<-") for op, _, _ in before["redirects"]):
        raise Unsure("stdin from the command before it")
    texts = [_file(f, cwd, command) for f in files] + [b for b, _ in before["heredocs"]]
    if not texts:
        raise Unsure("cat reads stdin from outside the command line")
    return texts


def _cd(path, cwd):
    """The directory after `cd path`, or None when it can't tell."""
    if not path or path.startswith("-"):
        return None
    path = os.path.expanduser(path)
    return path if os.path.isabs(path) else (os.path.join(cwd, path) if cwd else None)


def _git_commit(args, seg, cwd, command):
    """What `git [global options] commit ...` publishes (args after "git"): its message, from -m, -F and a
    heredoc, and its other values: --author, --trailer, pathspecs. Not -C's directory."""
    out, i = [], 0
    while i < len(args) and args[i].startswith("-"):
        a, name = args[i], args[i].partition("=")[0]
        if a in GIT_GLOBAL_FLAGS:
            i += 1
        elif a in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"):
            if i + 1 >= len(args):
                raise Unsure(f"git {a} without its value")
            if a == "-C":
                cwd = _cd(args[i + 1], cwd)
            elif a in ("-c", "--config-env"):  # config can set the author
                out.append(args[i + 1])
            i += 2
        elif name in ("--git-dir", "--work-tree", "--namespace", "--super-prefix"):
            i += 1
        elif name == "--config-env":
            out.append(a)
            i += 1
        else:
            raise Unsure(f"git {a}")
    if args[i:i + 1] != ["commit"]:
        raise Unsure("a git command other than commit")
    given = edit = False
    long_values = {k: v or k for k, v in COMMIT_VALUES.items()}
    for opt, val in _options(args[i + 1:], "mFCct", "apsneiovqz", set(long_values), COMMIT_FLAGS | COMMIT_OPTIONAL,
                             short_optional="Su"):
        opt = long_values.get(opt, opt)
        if opt is None:
            out.append(val)  # a pathspec: committed as a path
        elif val is None:  # a flag
            edit |= opt in ("e", "--edit")
            given |= opt == "--no-edit"
        elif opt == "m":
            out.append(val)
            given = True
        elif opt == "F":
            out += _stdin(seg, cwd, command) if val == "-" else [_file(val, cwd, command)]
            given = True
        elif opt == "c":
            raise Unsure("a message edited in an editor")
        else:
            out.append(val)
            given |= opt == "C" or (opt == "--fixup" and not val.startswith(("amend:", "reword:")))
    if edit or not given:
        raise Unsure("the message comes from an editor")
    return out


def _gh(args, seg, cwd, command):
    """What `gh pr|issue|release <action> ...` publishes (args after "gh"): every value but the repo it goes to,
    and the text of its body or notes file."""
    if (args[0], args[1]) not in GH_SHORT:
        raise Unsure(f"gh {args[0]} {args[1]}")
    values, flags = GH_SHORT[(args[0], args[1])]
    extra = GH_LONG_EXTRA.get((args[0], args[1]), set())
    long_flags = (GH_LONG_FLAGS - extra) | GH_EXTRA_FLAGS.get((args[0], args[1]), set())
    out = []
    for opt, val in _options(args[2:], values, flags, GH_LONG_VALUES | extra, long_flags, gh=True):
        if val is None or opt in ("R", "--repo"):  # a flag; where it goes, not what it says
            continue
        if opt in ("F", "--body-file", "--notes-file"):
            out += _stdin(seg, cwd, command) if val == "-" else [_file(val, cwd, command)]
        else:
            out.append(val)
    return out


def _gh_api(args, seg, cwd, command):
    """What `gh api ...` publishes (args after "gh api"): its fields and --input. Not the endpoint, the method,
    headers or --jq."""
    out, endpoint = [], False
    for opt, val in _options(args, "XHqtpfF", "i", API_LONG_VALUES, API_LONG_FLAGS, gh=True):
        if val is None:
            continue
        opt = API_SHORT.get(opt, opt)
        if opt is None:
            if endpoint:
                out.append(val)
            endpoint = True
        elif opt == "--field" and val.partition("=")[2].startswith("@"):
            path = val.partition("=")[2][1:]
            out += _stdin(seg, cwd, command) if path == "-" else [_file(path, cwd, command)]
        elif opt in ("--raw-field", "--field"):
            out.append(val)
        elif opt == "--input":
            out += json_strings(_stdin(seg, cwd, command) if val == "-" else [_file(val, cwd, command)])
    return out


def _segment_publishes(seg, lead, cwd, command):
    """What one publishing command publishes. Unsure when any of it is in a variable or a substitution, or the
    command isn't one it can read."""
    if not all(ok for _, ok in seg["words"]) or not all(ok for *_, ok in seg["redirects"]) \
            or not all(ok for _, ok in seg["heredocs"]):
        raise Unsure("a variable or command substitution")
    words = [w for w, _ in seg["words"]]
    out = [w for w in words[:lead] if ASSIGNMENT.match(w)]  # GIT_EDITOR=... can change the message
    out += [b for b, _ in seg["heredocs"]] + [t for op, t, _ in seg["redirects"] if op == "<<<"]
    args = words[lead:]
    if args[:1] == ["git"]:
        return out + _git_commit(args[1:], seg, cwd, command)
    if args[:2] == ["gh", "api"]:
        return out + _gh_api(args[2:], seg, cwd, command)
    if len(args) >= 3 and args[0] == "gh":
        return out + _gh(args[1:], seg, cwd, command)
    raise Unsure("a publishing command inside another command")


def published_parts(command, cwd):
    """The texts the publishing commands of a shell command line publish: commit messages, titles, bodies,
    comments and the files they're read from. Commands that publish nothing (ssh, scp, cd) aren't included.
    Raises Unsure when it can't read a publishing command with confidence."""
    out, publishes, env, before = [], False, False, None
    for seg in shell_segments(command):
        seg["before"], before = before, seg  # what a pipe feeds it
        words = [w for w, _ in seg["words"]]
        lead = 0
        while lead < len(words) and (ASSIGNMENT.match(words[lead]) or words[lead] in LEADING):
            lead += 1
        first = words[lead] if lead < len(words) else ""
        env |= first in ENV_CHANGERS
        raw = command[seg["start"]:seg["end"]] + "".join("\n" + b for b, _ in seg["heredocs"])
        if PUBLISHING.search(raw) or PUBLISHING.search(" ".join(words)):
            publishes = True
            out += _segment_publishes(seg, lead, cwd, command)
        elif first in ("cd", "pushd"):
            ok = all(sure for _, sure in seg["words"])
            cwd = _cd(words[lead + 1] if ok and lead + 1 < len(words) else "", cwd)
        elif first == "popd":
            cwd = None
    if not publishes or env:
        raise Unsure("no publishing command found" if not publishes else "a command that changes the environment")
    return out


def published_text(data, cwd):
    """The text this tool call would publish, or None. For a shell command line: only what its publishing commands
    publish (published_parts), or, when it can't read one of them with confidence, the whole line and the files
    it names, as before 0.1.5."""
    tool = data.get("tool_name") or ""
    args = data.get("tool_input") or {}
    if tool.startswith("mcp__") and re.search(r"(pull_request|issue|comment|review)", tool):
        return "\n".join(json_strings([json.dumps(args, ensure_ascii=False)]))
    command = args.get("command") if tool == "Bash" else None
    if not isinstance(command, str) or not PUBLISHING.search(command):
        return None
    try:
        return "\n".join(published_parts(command, cwd))
    except Unsure:
        pass
    except Exception as e:  # a fault here must not let a name through: check the whole line
        log(f"published_parts: {type(e).__name__}: {e}; checking the whole command")
    return whole_command_text(command, cwd)


def json_strings(texts):
    """texts, and for each that is JSON (gh api --input's file, an MCP tool's arguments) the strings in it, as
    published: in JSON a line break is \\n and a quote or dash may be \\u201c, which would hide a name."""
    out = list(texts)
    for t in texts:
        try:
            stack = [json.loads(t)]
        except (ValueError, RecursionError):  # not JSON, or nested too deep to read: its text is checked as it is
            continue
        while stack:
            v = stack.pop()
            if isinstance(v, str):
                out.append(v)
            elif isinstance(v, dict):
                stack += list(v.keys()) + list(v.values())
            elif isinstance(v, list):
                stack += v
    return out


def ansi_c(body):
    """The text of bash's $'body': its escapes (\\n, \\t, \\xHH, \\uHHHH, ...) turned into what they stand for."""
    def one(m):
        e = m.group(1)
        if e[0] in "xuU" and len(e) > 1 or e[0] in "01234567":
            code = int(e[1:], 16) if e[0] in "xuU" else int(e, 8)
            return chr(code) if code <= 0x10FFFF else m.group(0)
        return {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "e": "\x1b",
                "E": "\x1b"}.get(e, e)
    return re.sub(r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}|[0-7]{1,3}|.)", one, body, flags=re.S)


def whole_command_text(command, cwd):
    """A command line, its $'...' strings as bash reads them, and the text of the files it publishes from
    (--body-file, -F, --file, --input), with the strings of a JSON file."""
    text = [command] + [ansi_c(m.group(1)) for m in ANSI_C.finditer(command)]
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
            text += json_strings([fed_text(value, cwd)])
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


def repo_name(value):
    """owner/name, lower case, of a repo as gh's -R takes it ([HOST/]OWNER/REPO, or a URL), or None. None too for
    gh api's {owner}/{repo} placeholders, which gh fills in from the folder it runs in."""
    if not value or "{" in value:
        return None
    parts = [p for p in re.sub(r"\.git/*$", "", value.strip().rstrip("/")).split("/") if p]
    return "/".join(parts[-2:]).lower() if len(parts) >= 2 else None


def session_root(data):
    """The session's own folder: where Claude Code started it ($CLAUDE_PROJECT_DIR, set for hooks), else the
    event's cwd."""
    return os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd") or os.getcwd()


def other_repo(pr, cwd, data):
    """(the repo this pull request goes to, the session's own repo) when they differ, else None. The target is the
    named repo (-R, $GH_REPO, the gh api path, the MCP tool's owner/repo), or else any GitHub remote of the folder
    the command runs in. It counts as the session's own when it is any GitHub remote of the session's folder, so a
    fork and its upstream are one repo. None when either can't be told: the call goes on as before."""
    own = github_repos(session_root(data))
    if not own:
        return None
    named = repo_name(pr["repo"])
    targets = {named} if named else github_repos(cwd)
    if not targets or targets & own:
        return None
    root = git(session_root(data), "rev-parse", "--show-toplevel")
    return named or sorted(targets)[0], (github_repo(root) if root else None) or sorted(own)[0]


def other_repo_check(pr, cwd, data):
    """A deny reason, the first time in a session, for a pull request to another repo than the session's own; else
    None. Fails open: a fault here lets the call go on to the other checks."""
    try:
        found = other_repo(pr, cwd, data)
    except Exception as e:
        log(f"other_repo: {type(e).__name__}: {e}; let through")
        return None
    if not found:
        return None
    target, own = found
    key = f"{data.get('session_id') or 'unknown'}-other-repo-{target}"
    if not remind_once(key):
        log(f"{key}: a pull request to {target} from a session in {own}; let through, as held once already")
        return None
    log(f"{key}: held a pull request to {target} from a session in {own}")
    return (f"Not opened yet: this pull request goes to {target}, but this session works in {own}. The desktop app "
            f"binds a pull request, and runs CI Auto-fix on it, only for the session's own repository. Start a "
            f"session in {target}'s checkout (start_session with that folder as its `cwd`) and do the pull request "
            f"work there.")


def check(data):
    """The hook's JSON answer, or None to let the call through."""
    private = private_check(data, data.get("cwd") or os.getcwd())
    if private:  # every time, not once: a private name never goes through
        log(f"{data.get('session_id')}: held for a private name")
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": private}}
    pr, cwd = pull_request(data)
    if not pr:
        return None
    elsewhere = other_repo_check(pr, cwd, data)
    if elsewhere:  # before the body: no point rewriting it for the wrong repo
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": elsewhere}}
    if pr["body"] is UNKNOWN:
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
