#!/usr/bin/env python3
"""Guard what the reviewer sends out: a PreToolUse hook on WebSearch, WebFetch and Bash.

The reviewer (agent type architect:architect) reads a whole private session record before it searches. When a call
comes from it, this refuses:
- WebSearch and WebFetch, unless its brief says `Mode: approach`: only an approach review reads the manuals of the tools
  a session uses. The mode is the first `Mode:` line of the subagent's first message, from its own transcript, so no
  later message can change it. A mode that can't be found is a refusal too;
- in every mode, one of those or a shell command that searches or fetches (below), when anything it sends (WebSearch's
  query and its lists of sites, WebFetch's url and prompt, the whole text of the shell command) holds one of the names
  below. Without one, a command may go out in any review: reviewers check facts with `curl` and `gh search`. The names:
  - one on the owner's list of private names, the one pr-standards keeps: $PR_STANDARDS_PRIVATE_NAMES, else
    ~/.claude/private-names.txt;
  - one on the owner's second list, of names that are fine in a pull request and not in a search (their projects,
    machines and accounts): $ARCHITECT_SEARCH_NAMES, else ~/.claude/architect/search-names.txt;
  - the owner or the name of the repository the session is in, from its remotes, or its folder's name without one;
  - this machine's user name, or its host name up to the first dot.
Both lists have one name per line, `name => what to write instead`, # for a comment. Names match as pr-standards'
pr_check.py matches them: in any capitals, with any spacing, dash or underscore between any two characters. Here a name
also matches with or without its accents, with any punctuation between its own words (quill.feather), and where %xx or +
stands for some of it. A name on the first list counts even inside a longer word; one on the second list and the
repository's count only as words of their own, or a project called das would refuse every search for a dashboard. A name
that says nothing (root, runner, localhost; a repository called docs or website) isn't private.

A shell command searches or fetches when it runs curl, wget or another fetcher, `gh search`, `gh api` with a search, a
package manager's search, or a script given in the command that opens an address. A command that only mentions one
(`grep curl`) doesn't, nor one that only talks to this machine (localhost). gh's other commands (`gh pr view`) stay as
they are: the rubric needs them in every mode, and they go to the host that has the repository already. So nothing reads
what `gh issue list --search` looks for or what `gh gist create` posts.

Only the command's text can be read for names. So one that goes out may hold nothing else, in every mode: each word it
sends is written out, or in a variable or a loop set in the same command from such words, or a count or a time
(`$(date +%s)`). `$HOME`, `$(cat notes.md)`, `cat urls | xargs curl`, an option that can send a file or data (-d, -F, -T,
-K), one it doesn't know, and code given in the command that opens an address are refused: `curl` does.

/architect:compare's searcher (architect:searcher) may run that skill's search script and nothing else: the script checks
the names itself, and the searcher reads what strangers wrote.

Any call from the session itself or another agent gets no answer, so it goes on as usual. So does an event this can't
read. Each refusal adds a line to ~/.claude/architect/web-guard.log: the time, the rule and the agent's id, never the
name, the query or the address; the reason given to the reviewer doesn't hold them either.

It reads names, not meaning: it can't tell that a search describes a private project in ordinary words, and doesn't
catch a name that is on no list, encoded (base64), misspelt, shortened, in another order or alphabet, or split over two
calls; nor another way out than a command that searches or fetches: a script in a file, or a program that connects by
itself (ssh, scp, nc, dig, git push). It keeps an honest reviewer from sending a name by mistake; it is no sandbox. The reviewer's instructions still
tell it what not to send.

Usage (from hooks.json): web_guard.py, with the hook's JSON on standard input.
"""
import codecs, getpass, html, json, os, re, shlex, socket, subprocess, sys, time, unicodedata
from urllib.parse import unquote

# not a bare "architect": this hook runs only where the plugin is installed, and there the reviewer has the prefix, so a
# bare one is somebody's own agent, whose searches are theirs
REVIEWER = "architect:architect"
SEARCHER = "architect:searcher"  # /architect:compare's
SEARCH = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "compare", "scripts", "github_search.py")
WEB_TOOLS = ("WebSearch", "WebFetch")
MODE = re.compile(r"^Mode:[ \t]*([\w-]*)", re.M)
# as in pr-standards' pr_check.py (each plugin is installed alone, so this is a copy): what may stand between any two
# characters of a name. Spaces of any kind, any dash, an underscore, markdown's * ` ~ (fold drops the invisible ones)
NAME_SPACING = r"[\s_*`~\-\u2010-\u2015\u2212\ufe58\ufe63\uff0d]*"
WORD_SPACING = r"[\W_]*"  # and between a name's own words: any punctuation (quill.feather, quill/feather)
# user and host names that every machine of a kind has: they name nobody, and "mac" or "user" would refuse most searches
GENERIC = set("""root user users admin administrator guest nobody default test home me ubuntu debian fedora centos alpine
    docker container node vscode codespace codespaces runner runneradmin jenkins ec2user azureuser vagrant pi claude
    sandbox localhost local host server computer desktop laptop pc vm mac macbook macbookpro macbookair macmini macstudio
    imac windows linux runsc""".split())
# names that so many repositories have that they name none, and that searches need
COMMON_REPOS = set("""docs doc documentation website site web blog app apps api server client backend frontend core lib
    library utils tools scripts test tests testing demo example examples sample data dataset models notebooks config
    dotfiles code project projects repo src main template templates plugins plugin package packages analysis paper thesis
    manuscript figures python""".split())
FETCHERS = {"curl", "wget", "http", "https", "xh", "aria2c", "lynx", "w3m"}
SEARCHERS = {"npm": {"search", "s", "find"}, "yarn": {"search"}, "pnpm": {"search"}, "brew": {"search"},
             "cargo": {"search"}, "docker": {"search"}, "pip": {"search"}, "pip3": {"search"}, "conda": {"search"}}
INTERPRETERS = re.compile(r"(python[\d.]*|node|deno|bun|ruby|perl|php|osascript)$")
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "eval"}
LOOKUPS = {"man", "which", "type", "whatis", "apropos", "hash", "whereis"}  # with answer_check's NOT_RUN: only name one
OPENS = re.compile(r"urllib\.request|urlopen|requests\.|http\.client|httpx|\bsocket\b|fetch\(|Net::HTTP|LWP|"
                   # or runs curl; code that only holds the word is somebody reading a log
                   r"(?s:(subprocess|system|popen|exec\w*|spawn\w*)\b.{0,80}\b(curl|wget)\b)")
LOCAL = re.compile(r"(?:https?://)?(?:localhost|127\.0\.0\.1|\[::1\]|0\.0\.0\.0)(?=[:/]|$)")
WAITS = (0.1, 0.2, 0.4, 0.8)  # seconds: Claude Code writes transcripts in the background, so one can be late


class Unknown(Exception):
    """Something this must know to let the call through, and can't find out. Its text is safe to show."""


# ---------------------------------------------------------------- private names

def fold(text):
    """Text as names are compared: lower case, wide letters as plain ones, no accents, no invisible characters."""
    return "".join(c for c in unicodedata.normalize("NFKD", text)
                   if unicodedata.category(c) not in ("Mn", "Me", "Cf")).casefold()


def pattern(name):
    """A regex for a private name, or None when it has no characters to match."""
    # a dot splits too (jane.doe is also jane-doe), unless a single letter stands beside it
    words = [w for w in re.split(r"[\s_-]+|(?<=[^\W_]{2})\.(?=[^\W_]{2})", fold(name)) if w]
    return re.compile(WORD_SPACING.join(NAME_SPACING.join(re.escape(c) for c in w) for w in words)) if words else None


def own_folder():
    return os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "architect")


def listed_names(variable, usual, what):
    """The names on one of the owner's lists; [] when there is none. Raises Unknown when there is one this can't
    read."""
    chosen = os.environ.get(variable)
    path = chosen or usual
    try:
        with open(path, "rb") as f:
            raw = f.read()
        utf16 = raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))  # what PowerShell's > writes
        lines = raw.decode("utf-16" if utf16 else "utf-8-sig").splitlines()
    except FileNotFoundError:
        if not chosen:
            return []
        raise Unknown(f"the owner's list of {what} isn't where {variable} says") from None
    except (OSError, UnicodeDecodeError):
        raise Unknown(f"the owner's list of {what} can't be read") from None
    return [name for name in (line.split("#", 1)[0].partition("=>")[0].strip() for line in lines) if name]


def machine_names():
    """[(what it is, name)]: the machine's user name and short host name, without those that name nobody."""
    users = {os.environ.get(k) or "" for k in ("LOGNAME", "USER", "USERNAME")}
    try:
        users.add(getpass.getuser())
    except Exception:  # no such variable and no password database entry (a container's numeric user)
        pass
    names = [("this machine's user name", u) for u in sorted(users)]
    names.append(("this machine's host name", socket.gethostname().split(".")[0]))
    return [(what, n) for what, n in names if n and re.sub(r"[\W_]+", "", fold(n)) not in GENERIC]


def repository_names(cwd):
    """The owner and the name of the repository in this folder, from every remote it has (a fork's upstream too), or
    its main folder's name when it has none; [] outside a repository. A remote's last two parts are its owner and name
    on any host, a cloud session's proxy (http://local_proxy@127.0.0.1:<port>/git/<owner>/<repo>) included."""
    def git(*args):
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=3, encoding="utf-8",
                           errors="replace")
        return r.stdout.splitlines() if r.returncode == 0 else []
    if not isinstance(cwd, str) or not os.path.isdir(cwd):
        return []
    try:
        urls = [ln.split()[1] for ln in git("remote", "-v") if len(ln.split()) > 1]
        names = {p for u in urls if re.match(r"\w[\w+.-]*://(?!/)|[^/\\]+@?[^/\\]+:(?![/\\]{2})", u)
                 and not u.startswith("file:") for p in re.split(r"[/:]", re.sub(r"(\.git)?/*$", "", u))[-2:]}
        if not names:
            names = {os.path.basename(os.path.dirname(os.path.realpath(os.path.join(cwd, g))))
                     for g in git("rev-parse", "--git-common-dir")[:1]}
    except FileNotFoundError:
        return []  # no git here, so no repository either
    except (OSError, subprocess.SubprocessError):
        raise Unknown("the current repository's name can't be read") from None
    return sorted(n for n in names if len(n) > 2 and fold(n) not in GENERIC | COMMON_REPOS)


def forms(text):
    """The ways to read a query, address or prompt: as written, and with its %xx (even twice encoded), + and HTML
    entities turned into what they stand for."""
    out = [text]
    for _ in range(3):
        text = html.unescape(unquote(text))
        if text == out[-1]:
            break
        out.append(text)
    return [fold(t) for t in out + [t.replace("+", " ") for t in out]]


def private_kinds(texts, cwd=None, project=()):
    """What kinds of private name these texts hold, in plain words; never the names themselves. project: the names of a
    project being compared (../../compare/scripts/), which count as the repository's do."""
    read = [form for t in texts for form in forms(t)]
    home = os.path.join(os.path.expanduser("~"), ".claude")
    private = listed_names("PR_STANDARDS_PRIVATE_NAMES", os.path.join(home, "private-names.txt"), "private names")
    unsaid = listed_names("ARCHITECT_SEARCH_NAMES", os.path.join(own_folder(), "search-names.txt"),
                          "names to keep out of searches")
    names = [("a name on the owner's private list", n, False) for n in private]
    names += [("a name on the owner's list of names to keep out of searches", n, True) for n in unsaid]
    names += [("the current repository's owner or name", n, True) for n in repository_names(cwd)]
    names += [("a name of the project being compared", n, True) for n in project]
    # a machine's name of 1 to 3 letters inside longer words would refuse nearly every search
    names += [(what, n, len(re.sub(r"[\W_]+", "", n)) < 4) for what, n in machine_names()]
    kinds = []
    for what, name, as_word in names:
        rx = pattern(name)
        if rx and as_word:
            rx = re.compile(rf"(?<![^\W_]){rx.pattern}(?![^\W_])")
        if rx and what not in kinds and any(rx.search(t) for t in read):
            kinds.append(what)
    return kinds


# ---------------------------------------------------------------- shell commands that search or fetch

def reaches_out(command):
    """Whether a Bash command searches or fetches from another machine (see the top of this file)."""
    import answer_check as shell  # its reader of shell commands
    if not isinstance(command, str):
        return False
    try:
        reader = shell.Shell(command)
        reader.script()
        return any(sends(cmd, shell) or hidden(cmd, reader.commands, shell) for cmd in reader.commands)
    except (ValueError, IndexError, RecursionError):  # it can't be read: take one that names a fetcher as one
        return re.search(r"\b(curl|wget)\b|\bgh\s+search\b|\bsearch/|https?://", command) is not None


# What a command that goes out may hold besides its own words. The rule allows and doesn't deny: a list of what sends a
# file is never complete (`$HOME`, `$(echo "$(cat notes.md)")` and `wget -qi list` all got through one on 24 December 2026).
COUNTS = {"date", "mktemp", "seq", "wc", "nproc", "md5", "md5sum", "shasum", "sha256sum", "cksum"}  # these print a number, a
# time, a checksum or a new file's name, whatever is piped into them
SPELLS = {"echo", "printf", "seq"}  # and those that print the words they are given
CURL = ("sSLfkIivgOJN#02346", "omAwHerCyYX", """silent show-error location fail fail-with-body insecure head include verbose
    globoff remote-name remote-header-name no-buffer compressed create-dirs http1.1 http2 ipv4 ipv6 tlsv1.2 tlsv1.3 progress-bar
    no-progress-meter retry-all-errors get""", """output max-time user-agent write-out header referer range request retry
    retry-delay retry-max-time connect-timeout max-redirs max-filesize output-dir url continue-at""")
WGET = ("qSckNvd46", "OoTtUPwl", """quiet no-verbose verbose spider server-response content-on-error no-check-certificate
    no-clobber continue timestamping no-cache""", """output-document output-file timeout tries user-agent directory-prefix wait
    header max-redirect read-timeout connect-timeout dns-timeout compression""")
GH_API = ("i", "XfFHqt", "include paginate slurp silent", "method raw-field field header jq template cache")
XARGS = ("0rt", "nIPL", "null no-run-if-empty verbose", "max-args max-procs replace")
# names the shell sets by itself, or that hold what a command read: never a word written out in the command
SHELL_SETS = re.compile(r"HOST(NAME|TYPE)?|(OLD)?PWD|HOME|USER(NAME)?|LOGNAME|E?UID|PATH|REPLY|RANDOM|MACHTYPE|OSTYPE|VENDOR|TTY|_|"
                        r"argv|status|history|commands|aliases|functions|parameters|nameddirs|userdirs|BASH\w*|ZSH\w*|PS\d")
NAMES_A_FETCH = re.compile(r"\b(curl|wget)\b|\bgh\s+(search|api)\b|https?://")
MARK, GLOB = "\1", "\2"  # in a word: a variable stood here (a $ in single quotes stays a $); at its end: the shell reads it as
# a pattern or a home folder (*, ~), because that part stood outside quotes


def unread(command):
    """Why what a searching or fetching command sends can't all be read in its text, or None when it can: every word that
    goes out is written in the command, as itself, in a variable or a loop set there from such words, or as a count or a
    time; and no option can send a file. Nobody could check the rest for names, and a public fact needs none of it."""
    import answer_check as shell

    class Reader(shell.Shell):
        def expansion(self, text, subs):
            n, start = len(text), self.i
            super().expansion(text, subs)
            if text[n] != "\0":
                text[n] = MARK + text[n][1:]
            elif self.s[start] == "`" and "\\" in self.s[start:self.i]:
                raise ValueError  # `echo \$HOME`: backticks take one backslash off first, and then it is read

        def word(self, end=None):
            start = self.i
            text, subs, quoted = super().word(end)
            bare = re.sub(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*\"""", "", self.s[start:self.i], flags=re.S)
            return text + (GLOB if re.search(r"[*?~]|\[.*\]", bare) else ""), subs, quoted
    try:
        if MARK in command or GLOB in command:
            raise ValueError
        pipes = Reader(command).script()
        reader = Reader(command)
        reader.script()
    except (ValueError, IndexError, RecursionError):
        return "it can't be read as a shell command"
    known = written_variables(reader.commands, shell)
    todo = [pipes]
    while todo:
        for pipe in todo.pop():
            todo += [sub for c in pipe for sub in c.subs]
            for n, c in enumerate(pipe):
                if hidden(c, reader.commands, shell):
                    return "the program that fetches isn't written out as a command of its own"
                why = sends(c, shell) and unread_part(c, pipe[:n], command, known, shell)
                if why:
                    return why
    return None


def hidden(cmd, commands, shell):
    """Whether a command may be a fetch that it doesn't name: the shell fills its program in (`c=curl; $c -s …`), it holds a
    command as text that runs later (trap, alias, `source <(echo …)`), or it opens an address in a browser (open)."""
    at = shell.command_at(cmd)
    if at is None or cmd.subshell:
        return False
    if "{" in cmd.words[at:at + 4]:  # k() { trap …: a function's first command stands in the same words as its name
        at += cmd.words[at:at + 4].index("{") + 1
        if at >= len(cmd.words):
            return False
    program, rest = re.split(r"[/\\]", cmd.words[at])[-1], cmd.words[at + 1:]
    inside = [w for script in cmd.subs for pipe in script for c in pipe for w in c.words + c.stdin]
    if program in ("trap", "alias", ".", "source", "open", "xdg-open"):
        return any(NAMES_A_FETCH.search(LOCAL.sub("", w)) for w in rest + cmd.stdin + inside)
    if not re.search(rf"[$\0{MARK}]", program):
        return False
    held = [w.partition("=")[2] for c in commands for w in c.words if shell.ASSIGN.match(w)] + inside
    return rest[:1] in (["search"], ["api"]) or any(re.search(r"https?://", LOCAL.sub("", w)) for w in rest) or any(
        re.search(r"\b(curl|wget)\b", w) for w in held)


def program_of(cmd, shell):
    at = shell.command_at(cmd)
    return None if at is None else re.split(r"[/\\]", cmd.words[at])[-1]


def spelled(cmd, known, shell):
    """Whether a command's words hold only what is written in the command."""
    for w in cmd.words + cmd.stdin:
        w = re.sub(MARK + r"(?:\{(\w+)\}|(\w+))", lambda m: "" if (m.group(1) or m.group(2)) in known else MARK, w)
        if MARK in w:
            return False
    return not any(re.search(r"[`]|\$[\w({]", body) for body in cmd.stdin) and all(counted(s, known, shell) for s in cmd.subs)


def counted(script, known, shell):
    """Whether a substitution prints only a count, a time, a checksum or a new file's name: `$(date +%s)`, `$(echo a | md5)`.
    Only a pipeline's last command prints. -f and -p could have one print a file or what it was given, and a word of its
    own can come out as more than a word: `$(mktemp -u "*")`, `$(date "+-d @notes.md")`."""
    last = [pipe[-1] for pipe in script]
    return bool(last) and all(program_of(c, shell) in COUNTS and spelled(c, known, shell) and not any(
        files(w) or re.match(r"-\w*[fprs]|--(file|reference|check|string)", w) or unfit(re.sub(r"^\+|^-[\w-]+", "", w))
        for w in c.words) for c in last)


def written_variables(commands, shell):
    """The variables that hold only words written in the command, wherever it sets them."""
    values, spoiled = {}, set()  # {name: [the commands' words that set it]}
    for c in commands:
        at, program = shell.command_at(c), program_of(c, shell)
        words = [w for w in c.words if w not in shell.KEYWORDS]
        if program in ("source", ".", "eval", "getopts", "select", "set"):
            return set()
        if program == "for" and len(words) > 1:
            (values.setdefault(words[1], []).append((c, words[3:])) if words[2:3] == ["in"] else spoiled.add(words[1]))
            continue
        plain = program in ("export", "local", "readonly") and not any(w.startswith("-") for w in words)
        for w in c.words:
            m = re.match(r"([A-Za-z_]\w*)(=|\+=|\[)", w)
            if m and (at is None or plain) and m.group(2) == "=":
                values.setdefault(m.group(1), []).append((c, [w[m.end():]]))
            elif m:  # `X=1 curl "$X"` reads the X from before; x+=…, x[1]=…, declare -n x=HOME
                spoiled.add(m.group(1))
            elif program in ("read", "mapfile", "readarray", "printf", "declare", "typeset", "let", "vared"):
                spoiled.add(w)
    known = {n for n in values if n not in spoiled and n not in os.environ and not SHELL_SETS.fullmatch(n)}
    while True:  # one that holds another is only as good as that one
        bad = {n for n in known for c, words in values[n] if any(map(unfit, words)) or not spelled(c, known, shell)}
        if not bad:
            return known
        known -= bad


def unfit(value):
    """Whether a variable's value could be more than words when `$x` stands outside quotes: file names (~, notes/*.md) or an
    option (-d @notes.md)."""
    return re.search(r"(^|\s)[-@~]", value) is not None or (not re.match("https?://", value) and re.search(r"[*?\[~]", value) is not None)


def files(word):
    """Whether the shell may put file names in a word's place."""
    return word.endswith(GLOB) and not re.match("https?://", word)


def unread_part(cmd, before, command, known, shell):
    """unread() for one command that goes out; before: the commands that pipe into it."""
    if not spelled(cmd, known, shell):
        return "a variable or another command's output is part of it"
    if any(map(files, cmd.words)):  # also an option's value: curl -H ~
        return "the shell would put file names or the home folder in it"
    words, start = cmd.words, 0
    if program_of(cmd, shell) == "xargs":
        start = shell.command_at(cmd) + 1
        rest = options(words[start:], XARGS, first=True)
        if isinstance(rest, str):
            return rest
        if not before or re.search(r"(?<!<)<(?![<(])", command) or not all(
                program_of(c, shell) in SPELLS and spelled(c, known, shell) and not any(unfit(w) or files(w) for w in c.words[1:]) for c in before):
            return "xargs gives it what a file or another command holds"
    for k, w in enumerate(words):
        program, rest = re.split(r"[/\\]", w)[-1], words[k + 1:]
        if k < start:
            continue
        if program in ("curl", "wget"):
            left = options(rest, CURL if program == "curl" else WGET)
            if isinstance(left, str):
                return left
            address = re.compile(rf"https?://|{MARK}|[\w.-]+\.[a-z]{{2,}}(?=[:/?]|$)|localhost\b|127\.|\[::1\]", re.I)
            return None if all(address.match(x) or not x or (start and x == "{}") for x in left) else (
                "one of its addresses isn't written out")
        if program == "gh":
            left = options(rest[1:], GH_API) if rest[:1] == ["api"] else None
            return left if isinstance(left, str) else None
        if program in SEARCHERS:
            return None
        if program in SHELLS:
            # it reads its words as a command again, so a $ that was only a word comes to life in what a variable, a
            # substitution or xargs puts there: x='$HOME'; eval "curl https://x.org/$x"
            if start or any(c in w for w in rest for c in (MARK, "\0")):
                return f"{program} reads as a command what something else puts there"
            if program == "eval":
                return unread(" ".join(rest))
            return next(filter(None, (unread(x) for x in rest + cmd.stdin if reaches_out(x))), None)
        if program in FETCHERS or INTERPRETERS.match(program):
            return "it opens the address with something else than curl, wget or gh"
    return "it can't be read"


def options(words, table, first=False):
    """The words that are no option and no option's value (first: only up to the first), or why an option may not go out. table: its letters without a
    value, its letters with one, its long names without and with one."""
    flags, takes, long_flags, long_takes = table[0], table[1], table[2].split(), table[3].split()
    left, words = [], list(words)
    while words:
        w = words.pop(0)
        if not re.match(r"-[^\s-]|--\w", w):
            left.append(w)
            if first:
                return left
            continue
        name, value = w, None
        if w.startswith("--"):
            name, joined, value = w[2:].partition("=")
            if name in long_flags and not joined:
                continue
            ok, value = name in long_takes, value if joined else None
        else:
            letters = w[1:]
            if table is WGET and letters in ("nv", "nc", "nd", "nH"):
                continue
            while letters and letters[0] in flags:
                letters = letters[1:]
            if not letters:
                continue
            name, ok, value = letters[0], letters[0] in takes, letters[1:] or None
        if not ok:
            return f"its option {('--' if w.startswith('--') else '-') + name[:20]} could send a file or data, or isn't known here"
        value = (words.pop(0) if words else "") if value is None else value
        if value.startswith("@") or re.match(r"[\w\[\]]+=@", value) and name not in ("f", "raw-field"):
            return "an option's value is a file (@)"
        if name in ("X", "request", "method") and value.upper() not in ("GET", "HEAD"):
            return "it isn't a GET"
    return left


def sends(cmd, shell):
    at = shell.command_at(cmd)
    if at is None:
        return False
    words = [re.split(r"[/\\]", w)[-1] if k == 0 else w for k, w in enumerate(cmd.words[at:])]
    name = words[0]
    if name in shell.NOT_RUN or name in LOOKUPS or (name == "command" and words[1:2] in (["-v"], ["-V"])):
        return False
    for k, w in enumerate(words):  # not only the first: `timeout 20 curl …`, `xargs -n1 curl`, `env X=1 curl …`
        rest, w = words[k + 1:], re.split(r"[/\\]", w)[-1]
        if w in FETCHERS and (k == 0 or name not in FETCHERS):
            hosts = [x for x in rest if "://" in x or LOCAL.match(x)]
            others = [x for x in rest if not x.startswith("-") and re.match(r"[\w-]+(\.[\w-]+)*\.[a-z]{2,}(?=[:/]|$)", x)]
            return not hosts or bool(others) or not all(LOCAL.match(h) for h in hosts)
        if w == "gh" and k <= 3:
            plain = [x for x in rest if not x.startswith("-")]
            if plain[:1] == ["search"] or (plain[:1] == ["api"] and any(
                    re.search(r"(^|/)search/|\bsearch\s*\(", x) for x in rest + cmd.stdin)):
                return True
        if w in SEARCHERS and k <= 3 and SEARCHERS[w] & set(rest[:3]):
            return True
        if w in SHELLS and any(reaches_out(x) for x in rest + cmd.stdin):
            return True
        if INTERPRETERS.match(w) and (cmd.stdin or any(re.match(r"-\w*[ce]$|--eval$", x) for x in rest)) and any(
                OPENS.search(re.sub(LOCAL.pattern.replace("(?:https?://)?", "https?://"), "", x))
                for x in rest + cmd.stdin):
            return True
    return False


def only_searches(command):
    """Whether each line of a command runs /architect:compare's search script and nothing else. The searcher reads what
    strangers wrote, so it gets no shell: that script checks what it sends, and reads nothing of this machine."""
    if not isinstance(command, str) or not command.strip():
        return False
    for line in command.strip().splitlines():
        # outside quotes nothing that the shell reads as more than a word; inside double ones nothing it replaces (a
        # backslash there is only one, as in a Windows path, unless $ ` " \ or the line's end follows)
        if not re.fullmatch(r"[\w \t./:=@%+,-]*", re.sub(r"""'[^']*'|"(?:[^"$`\\!]|\\(?=[^"$`\\!]))*\"""", "", line)):
            return False
        words = shlex.split(line)
        if words and not (len(words) > 1 and re.fullmatch(r"python3?|py", words[0])
                          and os.path.realpath(words[1]) == os.path.realpath(SEARCH)):
            return False
    return True


# ---------------------------------------------------------------- the reviewer's mode

def brief(event, sleep=time.sleep):
    """The first message the calling subagent got. Raises Unknown when its transcript doesn't give it.

    The event names the session's transcript, <session>.jsonl, and the subagent's id; the subagent's own transcript is
    <session>/subagents/agent-<id>.jsonl. Its brief is the first `user` entry, not always the first line: messages the
    user had queued stand before it, as attachments."""
    session, agent = event.get("transcript_path"), event.get("agent_id")
    if not (isinstance(session, str) and session.endswith(".jsonl") and isinstance(agent, str)
            and re.fullmatch(r"[\w-]+", agent)):
        raise Unknown("the call doesn't say which transcript is yours")
    path = os.path.join(os.path.expanduser(session[:-len(".jsonl")]), "subagents", f"agent-{agent}.jsonl")
    for wait in (*WAITS, None):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue  # a line still being written
                    if isinstance(entry, dict) and entry.get("type") == "user":
                        content = (entry.get("message") or {}).get("content")
                        if isinstance(content, str):
                            return content
                        return "\n".join(str(b.get("text", "")) for b in content or [] if isinstance(b, dict))
        except OSError:
            pass
        if wait:
            sleep(wait)
    raise Unknown("your transcript, which holds your brief, couldn't be read")


# ---------------------------------------------------------------- the hook

def strings(value):
    """Every string in a tool's input, at any depth: whatever it is called, it is sent."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = list(value.values())
    return [s for v in value for s in strings(v)] if isinstance(value, list) else []


def refusal(event, sleep=time.sleep):
    """(rule for the log, reason for the reviewer) when this call may not go out, else None."""
    tool, given = event.get("tool_name"), event.get("tool_input")
    if event.get("agent_type") == SEARCHER and (tool in WEB_TOOLS or tool == "Bash"):
        return None if tool == "Bash" and isinstance(given, dict) and only_searches(given.get("command")) else (
            "searcher", "Refused: you can run only the search command of your brief, with its arguments in single quotes: no "
                        "other program, no pipe, no redirection, no variable. Several searches can stand on lines of their own.")
    if event.get("agent_type") != REVIEWER:
        return None
    by_shell = tool == "Bash"
    if by_shell:
        given = given.get("command") if isinstance(given, dict) else None  # its description isn't sent
        if not reaches_out(given):
            return None
    elif tool not in WEB_TOOLS:
        return None
    try:
        mode = None if by_shell else MODE.search(brief(event, sleep))  # a command may check a fact in any review
        if not by_shell and (not mode or mode.group(1).lower() != "approach"):
            return "mode", ("Refused: web tools are for approach reviews, and your brief doesn't say `Mode: approach`. "
                            "Go on without them: judge from the session's record and the repository, check a public fact "
                            "with `curl` or `gh search`, and say in a finding what you couldn't check.")
        why = by_shell and unread(given)
        if why:
            return "unread", (f"Not sent: not everything this command would send can be read in its text for private names: {why}. "
                              "Fetch with plain `curl` options or `gh search`, the address or the words written out in the "
                              "command. Loops over addresses you write out, and a variable you set to one, are fine.")
        kinds = private_kinds(strings(given), event.get("cwd"))
    except Unknown as e:
        why = str(e)
    except Exception as e:
        why = f"the check itself failed ({type(e).__name__})"
    else:
        if not kinds:
            return None
        return "private name", (f"Not sent: this {'command' if by_shell else 'search or address'} names something private "
                                f"({', '.join(kinds)}). Describe it by what it is instead (\"a computer that records "
                                "video\"); names of commercial products and open-source tools are fine. "
                                + ("The whole command is read, local paths included: give the part that goes out a "
                                   "command of its own. " if by_shell else "")
                                + "The name also counts with spaces or dashes in it. This doesn't say which word it was.")
    what = "a shell command that searches or fetches may not" if by_shell else "web tools are for approach reviews and may not"
    return "unknown", (f"Refused: {what} send a private name, and that can't be checked for this call: {why}. Go on "
                       "without it, and say in a finding what you couldn't check.")


def log(rule, agent):
    """One line per refusal: the time, the rule and the agent's id. Never what was refused."""
    folder = own_folder()
    agent = agent if isinstance(agent, str) and re.fullmatch(r"[\w-]{1,64}", agent) else "-"
    try:
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "web-guard.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {rule} {agent}\n")
    except OSError:
        pass


def main():
    try:
        event = json.loads(sys.stdin.buffer.read())
    except Exception:
        return 0  # fail open, as every hook here does: it can't tell whose call this is
    refused = refusal(event) if isinstance(event, dict) else None
    if refused:
        rule, reason = refused
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
        log(rule, event.get("agent_id"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
