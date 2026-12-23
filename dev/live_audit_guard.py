"""PreToolUse guard for dev/live-audit.sh's headless audit: the session and its reviewers may read, and nothing else.

A deny list of command prefixes can be got around (`git -C . push`, `gh api ... -f title=x` posts without -X, a
second command after a newline), so this allows instead of denying. It splits a Bash command where the shell would
(newlines, ;, &&, ||, |, &) and allows it only if every part is a read-only command it knows: file readers (cat,
grep, ls, wc...), git's reading subcommands (log, show, diff, status...) with no global options and no --output, gh's
reading commands (pr view/list/diff/checks, run view/list, and api with GET only), and python3 running the review's
own scripts (digest.py, outside_opinion.py, and agentops.py to record or list reviews in the throwaway registry).
Command substitution, subshells, variable assignments and redirections (except to /dev/null or between output
streams) are refused. Write may only write in a temp folder (the review's record file); Edit and NotebookEdit are
refused. Other tools get no answer here: the run's settings allow the reading ones, and dontAsk mode refuses the rest.
A deny from a plugin's own hook still wins over this allow, so the architect's holds keep their say.
"""
import json
import os
import re
import shlex
import sys
import tempfile

MARK = "live-audit.sh guard"
# readers that can't write a file or run another command (tree -o, uniq's second file, file -C, date -s and awk's
# system() can, so they aren't here; sort -o, find -exec and rg --pre are refused below)
READERS = {"cat", "head", "tail", "wc", "ls", "grep", "egrep", "fgrep", "rg", "stat", "du", "df", "pwd", "echo",
           "printf", "which", "true", "false", "test", "[", "jq", "diff", "cmp", "basename", "dirname", "realpath",
           "readlink", "cut", "tr", "nl", "column", "cd", "sort", "find"}
GIT_READ = {"log", "show", "diff", "status", "rev-parse", "ls-files", "ls-tree", "blame", "describe", "shortlog",
            "cat-file", "grep", "merge-base", "rev-list", "branch", "remote", "config", "tag", "worktree"}
GH_READ = {("pr", "view"), ("pr", "list"), ("pr", "diff"), ("pr", "checks"), ("pr", "status"), ("run", "view"),
           ("run", "list"), ("issue", "view"), ("issue", "list"), ("repo", "view")}
SCRIPTS = {"digest.py", "outside_opinion.py", "agentops.py"}
SEPARATORS = {";", "&&", "||", "|", "&", "|&", ";;"}


def unquoted_newlines_to_semicolons(cmd):
    """A newline outside quotes ends a command, as ; does; shlex would read it as a space."""
    out, quote, escaped = [], None, False
    for ch in cmd:
        if escaped:
            escaped = False
        elif ch == "\\" and quote != "'":
            escaped = True
        elif quote:
            quote = None if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "\n":
            ch = " ; "
        out.append(ch)
    return "".join(out)


def tokens(cmd):
    lex = shlex.shlex(unquoted_newlines_to_semicolons(cmd), posix=True, punctuation_chars=";&|<>()")
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def segments(toks):
    seg = []
    for t in toks:
        if t in SEPARATORS:
            yield seg
            seg = []
        else:
            seg.append(t)
    yield seg


def is_redirect(t):
    return bool(t) and set(t) <= set("<>&|") and ("<" in t or ">" in t)


def redirect_problem(seg):
    """Redirections may only drop output (> /dev/null) or join the output streams (2>&1); any other writes a file,
    or reads a file or a here-document into a command."""
    for i, t in enumerate(seg):
        if not is_redirect(t):
            continue
        if "<" in t:
            return "it reads a file or a here-document into a command"
        target = seg[i + 1] if i + 1 < len(seg) else ""
        if target == "/dev/null" or (t == ">&" and target in ("1", "2")):
            continue
        return "it redirects output to a file"
    return None


def without_redirects(seg):
    out, skip = [], False
    for t in seg:
        if skip:
            skip = False
        elif is_redirect(t):
            skip = True
            if out and out[-1] in ("1", "2"):
                out.pop()
        else:
            out.append(t)
    return out


def git_problem(args):
    if not args or args[0] not in GIT_READ:
        return f"git {args[0] if args else ''} isn't a reading subcommand (global options like -C aren't allowed)"
    sub, rest = args[0], args[1:]
    if any(a.startswith("--output") for a in rest):
        return "--output writes a file"
    if sub == "grep" and any(a.startswith(("-O", "--open-files-in-pager")) for a in rest):
        return "git grep -O runs a command"
    if sub == "branch" and (any(not a.startswith("-") for a in rest) or any(
            a in ("-d", "-D", "-m", "-M", "-c", "-C", "-f", "-u", "--delete", "--move", "--copy", "--force",
                  "--edit-description") or a.startswith("--set-upstream") or a.startswith("--unset-upstream")
            for a in rest)):
        return "git branch may only list branches"
    if sub == "remote" and rest not in ([], ["-v"], ["--verbose"]):
        return "git remote may only list remotes"
    if sub == "config" and not (rest and rest[0] in ("--get", "--get-all", "--list", "-l", "--get-regexp")):
        return "git config may only read"
    if sub == "tag" and any(not a.startswith("-") or a in ("-d", "--delete", "-f", "--force", "-a", "-s", "-m")
                            for a in rest):
        return "git tag may only list tags"
    if sub == "worktree" and rest[:1] != ["list"]:
        return "git worktree may only list"
    return None


def gh_problem(args):
    if args[:1] == ["api"]:
        rest = args[1:]
        for i, a in enumerate(rest):
            if a in ("-f", "-F", "--field", "--raw-field", "--input") or \
                    a.startswith(("--field=", "--raw-field=", "--input=")) or re.match(r"-[fF].", a):
                return "gh api with fields or input sends a request that writes"
            method = rest[i + 1] if a in ("-X", "--method") and i + 1 < len(rest) else \
                a.split("=", 1)[1] if a.startswith("--method=") else a[2:] if re.match(r"-X\w", a) else None
            if method is not None and method.upper() != "GET":
                return f"gh api may only GET, not {method}"
        return None
    if tuple(args[:2]) in GH_READ:
        return None
    return f"gh {' '.join(args[:2])} isn't one of the reading commands"


def script_roots():
    """Where the review's scripts may come from: this checkout (LIVE_AUDIT_REPO) and installed plugins."""
    roots = [os.path.expanduser("~/.claude/plugins")]
    if os.environ.get("LIVE_AUDIT_REPO"):
        roots.append(os.environ["LIVE_AUDIT_REPO"])
    return [os.path.realpath(r) for r in roots]


def in_temp(path, cwd):
    return writable(os.path.realpath(os.path.join(cwd, os.path.expanduser(path))))


def writable(path):
    """A real path the audit may write: under a temp folder, and not in the audited checkout, which can itself be
    under one (dev/trial-merge.sh's worktree is)."""
    repo = os.environ.get("LIVE_AUDIT_REPO")
    if repo and (path + os.sep).startswith(os.path.realpath(repo).rstrip(os.sep) + os.sep):
        return False
    return any(path.startswith(r.rstrip(os.sep) + os.sep) for r in temp_roots())


def python_problem(args, cwd, after_cd=False):
    if not args or args[0].startswith("-"):
        return "python3 may only run the review's scripts, not -c or -m"
    script = args[0]
    name = os.path.basename(script)
    if after_cd and script != "$ARCHITECT_AGENTOPS" and not os.path.isabs(os.path.expanduser(script)):
        # after a cd, a relative path names a file in a folder this guard can't see, perhaps one Write wrote
        return "after cd, run the review's scripts by their full path"
    if script != "$ARCHITECT_AGENTOPS":
        path = os.path.realpath(os.path.join(cwd, os.path.expanduser(script)))
        if name not in SCRIPTS or not any(path.startswith(r.rstrip(os.sep) + os.sep) for r in script_roots()):
            return (f"python3 may only run the review's scripts ({', '.join(sorted(SCRIPTS))}) from this checkout or "
                    f"the installed plugins, not {script}")
    if script == "$ARCHITECT_AGENTOPS" or name == "agentops.py":
        rest = args[args.index(script) + 1:]
        if rest[:2] != ["event", "review.run"] and rest[:1] != ["reviews"]:
            return "agentops.py may only record a review (event review.run) or list them (reviews)"
    if name == "digest.py":
        rest = args[1:]
        for i, a in enumerate(rest):
            out = a.split("=", 1)[1] if a.startswith("--out=") else rest[i + 1] if a == "--out" and i + 1 < len(rest) \
                else None
            if out is not None and not in_temp(out, cwd):
                return "digest.py --out may only write in a temp folder"
    return None


def command_problem(cmd, cwd="."):
    """Why this Bash command isn't read-only, or None."""
    if re.search(r"\$\(|`|<\(|>\(", cmd):
        return "it runs a command inside another (command or process substitution)"
    try:
        toks = tokens(cmd)
    except ValueError as e:
        return f"it can't be read ({e})"
    if any(t in ("(", ")") for t in toks):
        return "it runs a subshell"
    after_cd = False
    for seg in segments(toks):
        if not seg:
            continue
        why = redirect_problem(seg)
        if why:
            return why
        argv = without_redirects(seg)
        if not argv:
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", argv[0]):
            return "it sets a variable for the command"
        prog, args = os.path.basename(argv[0]), argv[1:]
        after_cd = after_cd or prog == "cd"
        if prog in READERS:
            if prog == "sort" and any(a == "-o" or a.startswith("--output") or re.match(r"-\w*o", a) for a in args):
                return "sort -o writes a file"
            if prog == "find" and any(a in ("-exec", "-execdir", "-ok", "-okdir", "-delete", "-fls")
                                      or a.startswith("-fprint") for a in args):
                return "find may only list"
            if prog == "rg" and any(a.startswith("--pre") for a in args):
                return "rg --pre runs a command"
            continue
        if prog == "date":  # the review's id is `date +%s`; anything but a format can set the clock
            if all(a.startswith("+") for a in args):
                continue
            return "date may only print the time (date, date +FORMAT)"
        why = (git_problem(args) if prog == "git" else gh_problem(args) if prog == "gh" else
               python_problem(args, cwd, after_cd) if prog in ("python3", "python")
               else f"{prog} isn't a reading command")
        if why:
            return why
    return None


def temp_roots():
    # not all of /var/folders: on a Mac, gettempdir() is one user's folder in it, and the rest isn't scratch space
    roots = {tempfile.gettempdir(), "/tmp", "/private/tmp"}
    return [os.path.realpath(r) for r in roots]


def decide(call):
    tool, inp = call.get("tool_name"), call.get("tool_input") or {}
    if tool == "Bash":
        why = command_problem(str(inp.get("command", "")), call.get("cwd") or os.getcwd())
        if why:
            return "deny", (f"{MARK}: this audit may only read, and this command can't run here: {why}. Use the "
                            "Read, Grep or Glob tools, or a plain reading command; write a temp file with Write. "
                            f"The reading commands it allows: {', '.join(sorted(READERS - {'cd', 'true', 'false', '['}))}; "
                            f"date +FORMAT; git {', '.join(sorted(GIT_READ))}; gh "
                            f"{', '.join(' '.join(c) for c in sorted(GH_READ))}, api (GET); python3 with the review's "
                            "scripts.")
        return "allow", f"{MARK}: a reading command"
    if tool == "Write":
        path = os.path.realpath(os.path.expanduser(str(inp.get("file_path", ""))))
        if writable(path):
            return "allow", f"{MARK}: a temp file"
        return "deny", f"{MARK}: this audit may write only temp files (the review's record), not {path}"
    if tool in ("Edit", "NotebookEdit", "MultiEdit"):
        return "deny", f"{MARK}: this audit may not edit files"
    return None, None


def main():
    try:
        decision, reason = decide(json.load(sys.stdin))
    except Exception as e:
        decision, reason = "deny", f"{MARK}: couldn't read the call ({e})"
    if decision:
        json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                          "permissionDecisionReason": reason}}, sys.stdout)


if __name__ == "__main__":
    main()
