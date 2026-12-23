#!/usr/bin/env python3
"""loopguard: notice when a session is going around in circles, and say so.

A loop is the same thing tried again and again without success:
  command  the same command (or check) fails again and again since it last passed
  error    the same error comes back from several failures, even from different commands
  edit     an edit that was undone is made again (A -> B, back to A, then B again)
  tool     another tool (an edit, a fetch, an MCP call) fails again and again on the same target

At the warn threshold (3 by default) the session gets a note: it is looping, and how to change approach. At the
escalate threshold (5), or when another session in the same repo hit the same loop in the last 14 days, it is told
to stop and tell the user, and the user sees a line in the app too. Not every repeat is stuck, so some only get
the note, never the stop: a failure unlike the loop's earlier ones (the session is getting somewhere), and a
test failure when no file in the project changed since the last one (a run to compare, not a fix that failed).
An edit Claude Code refused because the file wasn't read first never ran, and isn't counted at all. Each loop is recorded in the agent registry
through agentops' `event` command (loop.detected, loop.escalated, loop.cleared), when agentops has a registry.
It never blocks or denies anything, and it never fails the session: problems go to ~/.loopguard/hook.log.

Commands:
  hook     entry point for the PostToolUse and PostToolUseFailure hooks: reads the event on stdin
  replay   run the detector over past session transcripts and count the notes each threshold would give;
           with --compare OLD.py, list every note and stop this version gives that OLD.py doesn't, and the reverse

Settings (environment, e.g. under "env" in ~/.claude/settings.json): LOOPGUARD_WARN (default 3),
LOOPGUARD_ESCALATE (default 5), LOOPGUARD_OFF=1 to turn it off.

Standard library only; Python 3.9 or later; macOS, Linux and Windows (Git Bash).
"""
import argparse, bisect, datetime as dt, glob, hashlib, importlib.util, json, os, re, shlex, subprocess, sys
import tempfile, time, uuid
from collections import Counter

HOME = os.environ.get("LOOPGUARD_HOME") or os.path.join(os.path.expanduser("~"), ".loopguard")
WARN, ESCALATE = 3, 5
ERROR_WINDOW = 30         # tool calls: the same error counts as a loop only when it comes back within these
CROSS_SESSION_DAYS = 14
FETCH_TIMEOUT = 8          # s: the registry fetch at a loop's first note (the hook's own limit is 30 s)
KEEP_SESSION_FILES_DAYS = 7


def thresholds():
    def num(name, default):
        try:
            v = int(os.environ.get(name, ""))
        except ValueError:
            return default
        return v if v >= 2 else default
    warn = num("LOOPGUARD_WARN", WARN)
    return warn, max(num("LOOPGUARD_ESCALATE", ESCALATE), warn + 1)


def log(msg):
    try:
        os.makedirs(HOME, exist_ok=True)
        with open(os.path.join(HOME, "hook.log"), "a", encoding="utf-8") as f:
            f.write(f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}\n")
    except OSError:
        pass


def short_hash(text, n=12):
    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()[:n]


# ---------------------------------------------------------------- reading a shell command

# A pipeline's later commands that only trim or reshape the output. The exit code the Bash tool reports is the last
# one's (pipefail is off), so `pytest | tail -20` that fails reads as a success: its output decides instead.
TRIMMERS = {"tail", "head", "tee", "cat", "less", "more", "grep", "egrep", "fgrep", "rg", "sed", "awk", "cut", "sort",
            "uniq", "wc", "tr", "column", "jq", "fold", "nl"}
# Words in front of the real command
PREFIXES = {"env", "time", "nice", "nohup", "sudo", "exec", "stdbuf"}
# Commands that only set up the shell: left out of the key
SETUP = {"cd", "pushd", "popd", "export", "source", ".", "set", "unset", "sleep", "true", ":", "echo", "printf"}
# Commands whose non-zero exit is an answer, not a failure: `test -f x`, a `diff` that differs, a `grep` that finds
# nothing (the Bash tool reports that one as a success anyway), a `kill` of a process that already ended
ANSWERS = {"test", "[", "[[", "diff", "cmp", "grep", "egrep", "fgrep", "rg", "ag", "which", "type", "pgrep",
           "pidof", "ls", "stat", "kill", "pkill", "killall", "false", "wait", "find", "file", "readlink",
           "realpath", "command"}
GIT_ANSWERS = {"diff", "merge-base", "rev-parse", "show-ref", "ls-remote", "check-ignore", "config", "cat-file",
               "symbolic-ref", "describe", "grep"}


def strip_heredocs(cmd):
    """The command without its here-documents' bodies (`cat > x.py <<'EOF' ... EOF`) or their markers."""
    out, end = [], None
    for ln in cmd.split("\n"):
        if end is not None:
            if ln.strip() == end:
                end = None
            continue
        m = re.search(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1", ln)
        if m:
            end = m.group(2)
            ln = ln[:m.start()] + ln[m.end():]
        out.append(ln)
    return "\n".join(out)


def split_segments(cmd):
    """[(operator before it, text)] for a shell command split on unquoted &&, ||, |, |&, ; and newlines.
    Here-documents' bodies are left out."""
    if "<<" in cmd:
        cmd = strip_heredocs(cmd)
    out, cur, quote, i, op = [], [], None, 0, ""
    while i < len(cmd):
        c = cmd[i]
        if quote:
            cur.append(c)
            if c == "\\" and quote == '"' and i + 1 < len(cmd):
                cur.append(cmd[i + 1])
                i += 1
            elif c == quote:
                quote = None
        elif c == "\\" and i + 1 < len(cmd):
            cur.append(c + cmd[i + 1])
            i += 1
        elif c in "'\"":
            quote = c
            cur.append(c)
        else:
            for o in ("&&", "||", "|&", "|", ";", "\n"):
                if cmd.startswith(o, i) and not (o == "|" and i > 0 and cmd[i - 1] == ">"):
                    out.append((op, "".join(cur)))
                    cur, op = [], o
                    i += len(o) - 1
                    break
            else:
                cur.append(c)
        i += 1
    out.append((op, "".join(cur)))
    return [(o, s.strip()) for o, s in out if s.strip()]


def words_of(segment):
    try:
        ws = shlex.split(segment, posix=True)
    except ValueError:
        ws = segment.split()
    out, skip = [], False
    for w in ws:  # drop redirections: 2>&1, >/dev/null, > out.txt
        if skip:
            skip = False
            continue
        if re.fullmatch(r"\d*(>>?|<)&?", w):
            skip = True
            continue
        if re.fullmatch(r"\d*(>>?|<)&?\S+", w):
            continue
        out.append(w)
    while out:  # FOO=1 env timeout 60 nice ...
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", out[0]) or out[0] in PREFIXES:
            out = out[1:]
        elif out[0] in ("timeout", "gtimeout"):
            out = out[1:]
            while out and out[0].startswith("-"):
                out = out[2:] if out[0] in ("-k", "-s", "--kill-after", "--signal") else out[1:]
            if out and re.fullmatch(r"\d+(\.\d+)?[smhd]?", out[0]):
                out = out[1:]
        else:
            break
    if not out:
        return out
    prog = re.split(r"[\\/]", out[0])[-1]
    if re.fullmatch(r"python(\d(\.\d+)?)?(\.exe)?", prog):
        prog = "python"
    out = [prog] + out[1:]
    if prog == "python" and len(out) > 2 and out[1] == "-m":
        out = out[2:]
    elif prog in ("uv", "poetry", "pipenv", "pdm", "hatch") and len(out) > 2 and out[1] == "run":
        out = words_of(" ".join(shlex.quote(w) for w in out[2:])) or out
    elif prog in ("npx", "bunx", "pnpx") and len(out) > 1:
        out = out[1:]
    return out


def parse_command(cmd, cwd="", home=""):
    """What a shell command is, for comparing runs: {"key", "programs", "hidden", "piped", "echoes_status"}.
    key: the command with the shell set-up, output trimming, redirections and flags left out, and this machine's
    working directory and home folder replaced, so a retry with `-x` or `| tail -50` is the same command.
    hidden: its exit code may not be its own (piped into a trimmer, `|| true`, `; echo $?`)."""
    segs = split_segments(cmd or "")
    keep, programs, hidden, piped, echoes = [], [], False, False, False
    for op, text in segs:
        ws = words_of(text)
        if not ws:
            continue
        prog = ws[0]
        if op in ("|", "|&") and prog in TRIMMERS:
            hidden = piped = True
            continue
        if prog in ("echo", "printf") and ("$?" in text or "PIPESTATUS" in text):
            hidden = echoes = True
            continue
        if op == "||" and prog in ("true", ":", "echo", "printf"):
            hidden = True
            continue
        if prog in SETUP:
            continue
        programs.append(ws)
        keep.append(" ".join([prog] + [w for w in ws[1:] if not w.startswith("-")]))
    key = " && ".join(keep)
    for root, mark in ((cwd, ""), (home, "~/")):  # a path in the project reads as the relative path it is
        if root and len(root) > 1:
            root = root.rstrip("/\\")
            key = key.replace(root + "/", mark).replace(root, mark.rstrip("/") or ".")
    return {"key": re.sub(r"\s+", " ", key).strip()[:400], "programs": programs, "hidden": hidden,
            "piped": piped, "echoes_status": echoes}


# Commands that change files named in their arguments, git commands that change the working tree, and a script's
# file writes (`python3 - <<'EOF' ... open(p, "w").write(s)`, as sessions often fix code through Bash)
FILE_WRITERS = {"mv", "cp", "rm", "touch", "mkdir", "rmdir", "ln", "patch", "install", "rsync", "truncate"}
GIT_WRITERS = {"apply", "checkout", "restore", "switch", "stash", "reset", "merge", "rebase", "pull", "cherry-pick",
               "revert", "am", "mv", "rm"}
SCRIPT_WRITE = re.compile(r"""\bopen\([^()]*,\s*['"][wax]|\.write_(?:text|bytes)\(|writeFileSync\(|\bfs\.writeFile""")


def writes_project(cmd, cwd="", home=""):
    """Whether a shell command may change the project's files: a redirection or `tee` into the working folder, an
    in-place edit (`sed -i`, `perl -i`), a file command on a path in it, a git command that changes the working tree,
    or a script that writes files. Writing to a temporary folder, a log (.log, .out) or /dev/null doesn't count."""
    if not cmd:
        return False
    if SCRIPT_WRITE.search(cmd):
        return True
    names = {m.group(1): m.group(2).strip("'\"") for m in
             re.finditer(r"(?:^|[\s;&|(])([A-Za-z_]\w*)=('[^']*'|\"[^\"]*\"|[^\s;&|]+)", cmd)}

    def in_project(path):
        for name, value in names.items():
            path = path.replace("${%s}" % name, value).replace("$" + name, value)
        if not path or path.startswith(("$", "&", "/dev/")) or path.endswith((".log", ".out")):
            return False
        if path.startswith("~") and home:
            path = home + path[1:]
        if os.path.isabs(path) or re.match(r"[A-Za-z]:[\\/]", path):
            root = (cwd or "").rstrip("/\\")
            return bool(root) and (path == root or path.startswith(root + "/") or path.startswith(root + "\\"))
        return not path.startswith("..")

    for _op, text in split_segments(cmd):
        try:
            toks = shlex.split(text, posix=True)
        except ValueError:
            toks = text.split()
        for j, w in enumerate(toks):
            m = re.fullmatch(r"\d*&?>>?(.*)", w)
            if m:
                target = m.group(1) or (toks[j + 1] if j + 1 < len(toks) else "")
                if not target.startswith("&") and in_project(target):
                    return True
        ws = words_of(text)
        if not ws:
            continue
        prog, flags = ws[0], [w for w in ws[1:] if w.startswith("-")]
        args = [w for w in ws[1:] if not w.startswith("-")]
        if prog in ("sed", "gsed") and any(f.startswith(("-i", "--in-place")) for f in flags):
            return True
        if prog == "perl" and any(not f.startswith("--") and "i" in f[1:] for f in flags):
            return True
        if prog in ("cp", "install", "rsync", "ln"):  # only the destination changes
            args = args[-1:]
        if prog in FILE_WRITERS or prog == "tee":
            if any(in_project(a) for a in args):
                return True
        if prog == "git":
            rest = ws[1:]
            while rest and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in ("-C", "-c") else rest[1:]
            if rest and rest[0] in GIT_WRITERS:
                return True
    return False


def in_project_path(path):
    """For a path as rel_path gives it: whether it is in the working folder (not ~/..., an absolute path or ../)."""
    return bool(path) and not path.startswith(("~", "/", "\\", "..")) and not re.match(r"[A-Za-z]:", path)


def command_label(programs):
    """A short label for the registry: the main (last) command's program and up to two of its words that are
    subcommands or files and tests (`pytest tests/test_calc.py`, `gh pr checks`). A quoted argument with spaces
    (`python -c '<code>'`) ends it: code and messages can hold anything."""
    if not programs:
        return ""
    ws = programs[-1]
    keep = [ws[0]]
    for w in ws[1:]:
        if len(keep) >= 3 or re.search(r"\s", w):
            break
        if w.startswith("-"):
            continue
        if re.fullmatch(r"[a-z][a-z-]{0,19}", w) or (re.fullmatch(r"[\w./:\[\]-]{1,80}", w) and
                                                      ("/" in w or "::" in w or re.search(r"\.\w{1,5}$", w))):
            keep.append(w)
    return mask(" ".join(keep))


def expected_exit(parsed, code):
    """Whether a non-zero exit is an answer rather than a failure: every command in it is one that answers with its
    exit code (test, diff, grep, `git diff --exit-code`, ...), or `gh pr checks` saying checks are still running."""
    progs = parsed["programs"]
    if not progs:
        return True
    for ws in progs:
        sub = next((w for w in ws[1:] if not w.startswith("-")), "")
        if ws[0] == "gh" and ws[1:3] == ["pr", "checks"] and code == 8:  # 8: some checks are still running
            continue
        if ws[0] == "git" and sub in GIT_ANSWERS:
            continue
        if ws[0] not in ANSWERS:
            return False
    return True


# ---------------------------------------------------------------- reading output

FAIL_MARKS = re.compile("|".join((
    r"^=+ .*\b\d+ (failed|errors?)\b.*=+\s*$",           # pytest's summary bar
    r"^\d+ failed\b", r"^FAILED \S", r"^ERROR \S+::",       # pytest -q; its short summary; unittest's FAILED (...)
    r"^\s*Tests?:?\s+\d+ failed", r"^\s*Test Files\s+\d+ failed",  # jest; vitest, whose labels are indented
    r"^--- FAIL: ", r"^FAIL\s+\S",                         # go
    r"test result: FAILED",                                # cargo
    r"^\s*\d+ failing\s*$",                                # mocha
    r"^Traceback \(most recent call last\):",              # a Python crash
    r"^npm ERR! ", r"^make(\[\d+\])?: \*\*\* ", r"^error(\[\w+\])?: ", r"^fatal: ", r"\berror TS\d+:",
    r"^BUILD FAILED",
)), re.M)
PASS_MARKS = re.compile("|".join((
    r"\b\d+ passed\b", r"^OK(\s*\(.*\))?\s*$", r"^Tests?:\s+\d+ passed", r"^ok\s+\S", r"test result: ok",
    r"^\s*\d+ passing\s*$", r"^PASS\b", r"^All checks passed!?$",
)), re.M)
CRASH_LINE = re.compile(r"^(?:[a-z_]\w*\.)*[A-Z]\w*(?:Error|Exception)(?::\s.*)?$")  # an uncaught exception, ending the output
STATUS_ECHO = re.compile(r"^\s*(?:exit(?:[ _]?code)?|rc|status|returncode|code)\s*[=:]?\s*(-?\d+)\s*$", re.I | re.M)


def output_verdict(out, parsed):
    """For a command whose exit code may not be its own: "fail", "pass", or None when the output doesn't say.
    A command that only shows files or searches them (`cat test.log | tail`) is not judged by what it shows."""
    if all(ws[0] in TRIMMERS or ws[0] in ANSWERS for ws in parsed["programs"]):
        return None
    if FAIL_MARKS.search(out):
        return "fail"
    last = next((ln.rstrip() for ln in reversed(out.splitlines()) if ln.strip()), "")
    if CRASH_LINE.match(last):  # `python x.py 2>&1 | tail -3` can cut off the "Traceback" line, never the last one
        return "fail"
    m = STATUS_ECHO.findall(out) if parsed["echoes_status"] else []
    if m and m[-1] != "0":
        return "fail"
    if PASS_MARKS.search(out):
        return "pass"
    if m and m[-1] == "0" and not parsed["piped"]:  # `cmd; echo $?`: the status is the command's own
        return "pass"
    return None


ERROR_LINE = re.compile(r"\b[A-Z]\w*(?:Error|Exception|Failure|Interrupt)\b")
# A test runner's report of failing tests, for each runner FAIL_MARKS knows (a test pins the two together)
TEST_FAIL = re.compile("|".join((
    r"^(?:FAILED|ERROR) \S+::\S+", r"^=+ .*\b\d+ failed\b.*=+\s*$", r"^\d+ failed\b",  # pytest
    r"^FAILED \((?:failures|errors)=\d+", r"^FAIL: test\w*",                           # unittest
    r"^\s*Tests?:?\s+\d+ failed", r"^\s*Test Files\s+\d+ failed",                    # jest, vitest
    r"^--- FAIL: \S+", r"^FAIL\s+\S",                                                  # go, and jest's file line
    r"test result: FAILED",                                                            # cargo
    r"^\s*\d+ failing\s*$",                                                            # mocha
)), re.M)
# Claude Code's refusal of an edit before it runs: one Read fixes it, and a batch of edits sent together is refused
# all at once (seen on 14 October: 7 edits of one file, all refused, then a Read and they worked). No hook fires for
# it (tried on 21 December), but a transcript records it as a failed call, so the replay leaves it out as well
REFUSED_EDIT = re.compile(r"File has not been read yet|File has been (?:modified since read|unexpectedly modified)")


def error_signature(text, cwd="", home=""):
    """The error a failure ended with, normalized so the same error compares equal across runs: pytest's FAILED
    lines (the set of tests that failed, with their errors), else the last exception line, else the last line that
    starts with error or fatal. None when there is none (the error rule then leaves the failure out)."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if lines and re.fullmatch(r"(Error: )?Exit code -?\d+", lines[0]):
        lines = lines[1:]
    failed = sorted({ln for ln in lines if re.match(r"(FAILED|ERROR) \S+::\S+", ln)})
    if failed:
        pick = " | ".join(failed)
    else:
        pick = next((ln for ln in reversed(lines) if ERROR_LINE.search(ln) and not ln.startswith(("File ", "at "))),
                    None)
        if pick is None:
            pick = next((ln for ln in reversed(lines) if re.match(
                r"(error|fatal|ERROR|FATAL|npm ERR!|E\s)|.*\berror TS\d+:", ln)), None)
    if not pick:
        return None
    s = pick
    for root, mark in ((cwd, "."), (home, "~")):
        if root and len(root) > 1:
            s = s.replace(root.rstrip("/\\"), mark)
    s = re.sub(r"0x[0-9a-fA-F]+", "0x_", s)
    s = re.sub(r"(/private)?/(tmp|var/folders)/\S*", "<tmp>", s)
    s = re.sub(r"\b[0-9a-f]{7,40}\b", "<hash>", s)
    s = re.sub(r"\d+(\.\d+)?", "N", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:300] or None


# ---------------------------------------------------------------- reading CI results

# A row of `gh pr checks` (its output when not on a terminal): name, state, elapsed, link, description. The link
# names the repo, the workflow run and the job. A push starts a new run; a rerun keeps the run and starts a new job
CHECK_ROW = re.compile(r"^(?P<name>[^\t\n]+?)\t(?P<state>pass|fail|pending|skipping|cancel)\t[^\t\n]*\t"
                       r"https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/actions/runs/(?P<run>\d+)/job/(?P<job>\d+)",
                       re.M)
JOB_LINK = re.compile(r"github\.com/(?P<repo>[\w.-]+/[\w.-]+)/actions/runs/(?P<run>\d+)/job/(?P<job>\d+)")
JSON_STATES = {"SUCCESS": "pass", "FAILURE": "fail", "ERROR": "fail", "TIMED_OUT": "fail", "STARTUP_FAILURE": "fail",
               "ACTION_REQUIRED": "fail", "PENDING": "pending", "QUEUED": "pending", "IN_PROGRESS": "pending",
               "WAITING": "pending", "REQUESTED": "pending", "EXPECTED": "pending", "SKIPPED": "skipping",
               "NEUTRAL": "skipping", "STALE": "skipping", "CANCELLED": "cancel"}
# GitHub found no machine to run the job on: its annotation says so, and a rerun, not a code change, is the fix
NOT_ACQUIRED = re.compile(r"not acquired by Runner", re.I)
# A command started in the background: where its output goes (the session reads that file later)
BACKGROUND = re.compile(r"running in background with ID: (\w+)")
GH_FLAGS_WITH_VALUE = {"-R", "--repo", "-i", "--interval", "--json", "-q", "--jq", "-t", "--template"}


def check_rows(text):
    """The checks a `gh pr checks` output shows: [{"repo", "name", "state", "run", "job"}], from its rows or from
    `--json` output that keeps each check's link. Run and job ids are numbers, so a later run sorts after."""
    out = [{"repo": m["repo"], "name": m["name"].strip(), "state": m["state"], "run": int(m["run"]),
            "job": int(m["job"])} for m in CHECK_ROW.finditer(text or "")]
    if out or '"link"' not in (text or ""):
        return out
    for m in re.finditer(r"\[\s*\{.*?\}\s*\]", text, re.S):  # `gh pr checks --json name,state,link`
        try:
            items = json.loads(m.group(0))
        except ValueError:
            continue
        for it in items if isinstance(items, list) else []:
            link = JOB_LINK.search(str(it.get("link") or "")) if isinstance(it, dict) else None
            state = (it.get("bucket") or JSON_STATES.get(str(it.get("state") or "").upper())) if link else None
            if link and it.get("name") and state in ("pass", "fail", "pending", "skipping", "cancel"):
                out.append({"repo": link["repo"], "name": str(it["name"]).strip(), "state": state,
                            "run": int(link["run"]), "job": int(link["job"])})
    return out


def checked_prs(programs):
    """The pull requests a command's `gh pr checks` look at: their numbers ("current" for the branch's own, None
    when it can't be told, as for `gh pr checks $n`), each with the repo named by --repo, if any. A URL counts by
    its number."""
    out = []
    for ws in programs:
        while ws and ws[0] in ("do", "then", "else", "{", "(", "!"):  # `for n in ...; do gh pr checks $n; done`
            ws = ws[1:]
        if ws[:3] != ["gh", "pr", "checks"]:
            continue
        pr, repo, rest = "current", None, ws[3:]
        i = 0
        while i < len(rest):
            w = rest[i]
            if w in ("-R", "--repo") and i + 1 < len(rest):
                repo = rest[i + 1]
            if w in GH_FLAGS_WITH_VALUE:
                i += 2
                continue
            if w.startswith("--repo="):
                repo = w.split("=", 1)[1]
            elif not w.startswith("-"):
                m = re.fullmatch(r"#?(\d+)|https?://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)\S*", w)
                if m:
                    pr = m.group(1) or m.group(3)
                    repo = repo or m.group(2)
                else:  # `gh pr checks $n` in a loop over several, or a branch name: no number to go by
                    pr = None
            i += 1
        out.append({"pr": pr, "repo": repo})
    return out


def ci_info(cmd, parsed, text, resp):
    """What a Bash call says about CI, or None: the checks its output shows ("checks"), the pull request they belong
    to when the command names one ("pr"), the files or background tasks a `gh pr checks` writes to, which the
    session reads later ("writes_to"), the ones this command reads ("reads"), and the jobs GitHub found no runner for
    ("no_runner": job ids the command names, when its output has that annotation)."""
    prs = checked_prs(parsed["programs"])
    rows = check_rows(text)
    info = {}
    if rows:
        info["checks"] = rows
    if len({p["pr"] for p in prs}) == 1 and prs[0]["pr"]:
        info["pr"] = prs[0]["pr"]
        targets = [t.strip("'\"") for t in re.findall(r"(?:^|[^\d&<>])>>?\s*([^\s;&|<>]+)", cmd)]
        targets = [t for t in targets if t and not t.startswith("/dev/")]
        bg = BACKGROUND.search(text or "") or (re.match(r"\w+$", str(resp.get("backgroundTaskId") or ""))
                                                if isinstance(resp, dict) else None)
        if bg:
            targets.append(f"task:{bg.group(1) if bg.re is BACKGROUND else bg.group(0)}")
        if targets:
            info["writes_to"] = targets
    reads = [t for t in re.findall(r"[^\s'\";|&<>]+", cmd) if "/" in t or "." in t]
    reads += [f"task:{m}" for m in re.findall(r"/tasks/(\w+)\.output", cmd)]
    if reads and rows and "pr" not in info:
        info["reads"] = reads[:20]
    if NOT_ACQUIRED.search(text or ""):
        jobs = re.findall(r"(?:check-runs|actions/jobs|/job)/(\d+)|--job[= ](\d+)", cmd)
        ids = sorted({int(a or b) for a, b in jobs})
        if ids:
            info["no_runner"] = ids
    if not set(info) - {"pr"}:  # a pull request named, but no checks shown and nothing to read them from later
        return None
    return info


# ---------------------------------------------------------------- reading Stop hooks' blocks from a transcript

def stop_blocks(entry):
    """The messages Stop hooks blocked a turn's end with, from a transcript's stop_hook_summary entry (one per turn
    end: an empty list when nothing blocked it, and the turn ended), or None for any other entry."""
    if not (isinstance(entry, dict) and entry.get("type") == "system" and entry.get("subtype") == "stop_hook_summary"):
        return None
    errors = entry.get("hookErrors") if isinstance(entry.get("hookErrors"), list) else []
    failed = set(entry.get("failedHookErrorIndexes") or [])  # a hook that crashed blocks nothing
    return [re.sub(r"\s+", " ", str(e)).strip()[:400] for n, e in enumerate(errors) if n not in failed and str(e).strip()]


def stop_events(lines, sid=""):
    """The turn ends a transcript's lines record, as events for step_of: {"hook_event_name": "Stop", "blocks", ...}."""
    for line in lines:
        if "stop_hook_summary" not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        blocks = stop_blocks(e)
        if blocks is not None:
            yield {"session_id": e.get("sessionId") or sid, "cwd": e.get("cwd") or "", "hook_event_name": "Stop",
                   "tool_name": "", "tool_input": {}, "blocks": blocks, "uuid": e.get("uuid") or "",
                   "at": str(e.get("timestamp") or "")}


# ---------------------------------------------------------------- one tool call -> one step

EDIT_TOOLS = ("Edit", "MultiEdit", "Write", "NotebookEdit")


def rel_path(path, cwd, home):
    if not path:
        return ""
    if cwd and path.startswith(cwd.rstrip("/\\") + os.sep):
        return os.path.relpath(path, cwd)
    if cwd and path.startswith(cwd.rstrip("/\\") + "/"):
        return path[len(cwd.rstrip("/\\")) + 1:]
    if home and path.startswith(home):
        return "~" + path[len(home):]
    return path


def response_text(resp):
    if isinstance(resp, dict):
        return "\n".join(str(resp.get(k) or "") for k in ("stdout", "stderr"))
    return str(resp or "")


def step_of(event, home=None):
    """What one PostToolUse or PostToolUseFailure event means for loops, or None when it means nothing:
    {"k": "fail" | "pass" | "edit", "kind", "key", "label", "err", ...}."""
    home = os.path.expanduser("~") if home is None else home
    name = event.get("tool_name") or ""
    inp = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    cwd = event.get("cwd") or ""
    failed = event.get("hook_event_name") == "PostToolUseFailure"
    if failed and event.get("is_interrupt"):
        return None
    if event.get("hook_event_name") == "Stop" and isinstance(event.get("blocks"), list):
        return {"k": "stop", "kind": "stop", "blocks": event["blocks"], "src": event.get("uuid") or ""}
    if name == "Bash":
        cmd = inp.get("command") or ""
        p = parse_command(cmd, cwd, home)
        if not p["key"]:
            return None
        resp = event.get("tool_response")
        ci = ci_info(cmd, p, str(event.get("error") or "") if failed else response_text(resp), resp)
        step = bash_step(event, cmd, p, cwd, home, failed)
        if not ci:
            return step
        if ci.get("checks") or not step:  # CI's own state is judged check by check, not by gh's exit code
            return {"k": "ci", "kind": "ci", "key": p["key"], "label": command_label(p["programs"]), "ci": ci}
        return dict(step, ci=ci)
    return other_step(event, name, inp, cwd, home, failed)


def bash_step(event, cmd, p, cwd, home, failed):
    """step_of for a shell command, by its exit code or, when that may not be its own, by its output."""
    base = {"kind": "command", "key": p["key"], "label": command_label(p["programs"])}
    if writes_project(cmd, cwd, home):
        base["writes"] = True
    if failed:
        err = str(event.get("error") or "")
        m = re.match(r"(?:Error: )?Exit code (-?\d+)", err)
        if m and expected_exit(p, int(m.group(1))):
            return None
        return dict(base, k="fail", err=error_signature(err, cwd, home), test=bool(TEST_FAIL.search(err)))
    resp = event.get("tool_response")
    if isinstance(resp, dict) and resp.get("interrupted"):
        return None
    if p["hidden"]:
        out = response_text(resp)
        verdict = output_verdict(out, p)
        if verdict is None:
            return None
        if verdict == "fail":
            return dict(base, k="fail", err=error_signature(out, cwd, home), test=bool(TEST_FAIL.search(out)))
    return dict(base, k="pass")


def other_step(event, name, inp, cwd, home, failed):
    """step_of for the edit tools, WebFetch and MCP calls."""
    if name in EDIT_TOOLS:
        path = rel_path(inp.get("file_path") or inp.get("notebook_path") or "", cwd, home)
        if not path:
            return None
        if failed:  # a later edit of the same file that works ends the streak
            text = str(event.get("error") or "")
            if REFUSED_EDIT.search(text):  # refused before it ran: not a try
                return None
            first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            return {"k": "fail", "kind": "tool", "key": "file:" + path, "err": None,
                    "why": mask(re.sub(r"</?tool_use_error>", "", first))[:160] or None,
                    "label": mask(os.path.basename(path))}
        pairs, write = [], None
        if name == "Edit":
            pairs = [[short_hash(inp.get("old_string")), short_hash(inp.get("new_string"))]]
        elif name == "MultiEdit":
            pairs = [[short_hash(e.get("old_string")), short_hash(e.get("new_string"))]
                     for e in inp.get("edits") or [] if isinstance(e, dict)]
        elif name == "Write":
            write = short_hash(inp.get("content"))
        return {"k": "edit", "kind": "edit", "key": "file:" + path, "file": path, "pairs": pairs, "write": write,
                "label": mask(os.path.basename(path))}
    if name == "WebFetch" or name.startswith("mcp__"):
        target = inp.get("url") if name == "WebFetch" else json.dumps(inp, sort_keys=True, default=str)
        key = f"{name} {short_hash(target)}"
        err = error_signature(str(event.get("error") or ""), cwd, home) if failed else None
        return {"k": "fail" if failed else "pass", "kind": "tool", "key": key, "err": err,
                "label": name.split("__")[-1] if name.startswith("mcp__") else name}
    return None


# ---------------------------------------------------------------- the detector

class Detector:
    """Feeds on steps, in order; says when a loop reaches the warn or the escalate threshold, once per level.
    A pass of a command ends its streak, and that of every error it produced.

    A loop past the escalate threshold is held at the note, not the stop, while it doesn't look stuck: when this
    failure is unlike every earlier one in the streak (it fails somewhere new: progress), or when it is a test
    failure and nothing in the project changed since the loop's last failure (a run to compare, such as the same
    known failures on another Python, not a fix that didn't work). The stop comes at the next failure that is
    neither. Plain retries of anything else, such as a push GitHub keeps refusing, still reach the stop."""

    def __init__(self, warn=WARN, escalate=ESCALATE, window=ERROR_WINDOW):
        self.warn, self.escalate, self.window = warn, escalate, window
        self.steps = []
        self.fails = {}      # key -> [step index] failures since it last passed
        self.errs = {}       # error -> [(step index, key)]
        self.level = {}      # loop id -> the highest level already said (or covered by another loop's note)
        self.noted = set()   # the loop ids a note was given for
        self.labels = {}     # key -> the label its steps carry
        self.applied = {}    # file -> [(a, b)] edits made, in order
        self.first_made = {}  # (file, a, b) -> the step that first made that edit
        self.content = {}    # file -> hash of what Write last put there
        self.fail_whys = {}  # key -> the failures' errors since it last passed, in order
        self.changes = []    # the steps that changed the project's files
        self.ci_fails = {}   # "repo#pr check" -> {run id: (step index, {failed job ids})} since the check last passed
        self.ci_names = {}   # "repo#pr check" -> (check name, pr)
        self.run_pr = {}     # (repo, run id) -> the pull request a `gh pr checks` showed that run for
        self.files_pr = {}   # a file or background task a `gh pr checks` wrote to -> its pull request
        self.no_runner = set()  # job ids GitHub found no runner for
        self.stop_streak = {}   # a Stop hook's block message -> [step index] of the turn ends it blocked in a row
        self.seen_src = set()   # the transcript entries already counted (hooks that run side by side read the same)
        self.call_at = []    # step index -> how many tool calls came up to it: turn ends don't count toward the window

    def lvl(self, n, held=False):
        """The level n repeats reach; held at the note when the loop doesn't look stuck."""
        level = 2 if n >= self.escalate else 1 if n >= self.warn else 0
        return min(level, 1) if held and n >= self.warn else level

    def unchanged_test(self, step, before):
        """A test failure with no change to the project's files since the step before (the loop's last failure)."""
        if not step.get("test") or before is None:
            return False
        now = len(self.steps) - 1
        return not any(before < c <= now for c in self.changes)

    def feed(self, step):
        """-> {"alarm": {...} or None, "cleared": [...]}"""
        i = len(self.steps)
        self.steps.append(step)
        k = step.get("k")
        self.call_at.append((self.call_at[-1] if self.call_at else 0) + (k != "stop"))
        if k == "mark":  # a level raised outside the detector (another session's loop)
            self.level[step["loop"]] = max(self.level.get(step["loop"], 0), step.get("level", 0))
            return {"alarm": None, "cleared": []}
        if step.get("writes") or (k == "edit" and in_project_path(step.get("file"))):
            self.changes.append(i)
        if step.get("key") and step.get("label"):
            self.labels[step["key"]] = step["label"]
        if k == "stop":
            return self.stopped(step, i)
        ci = self.ci_seen(step["ci"], i) if step.get("ci") else {"alarm": None, "cleared": []}
        if k in ("pass", "edit"):
            cleared = self.passed(step.get("key"))
            alarm = self.edited(step) if k == "edit" else None
            return {"alarm": alarm, "cleared": cleared + ci["cleared"]}
        if k != "fail":
            return ci
        key = step["key"]
        streak = self.fails.setdefault(key, [])
        streak.append(i)
        err = step.get("err")
        why = err or step.get("why")
        whys = self.fail_whys.setdefault(key, [])
        new = why is not None and len(whys) > 0 and why not in whys
        whys.append(why)
        if err and step.get("kind") == "command":  # a tool's error is kept only to compare with other sessions
            hits = self.errs.setdefault(err, [])
            if self.window:  # only the hits of the last `window` tool calls: the same error far apart is no loop
                kept = [h for h in hits if self.call_at[h[0]] > self.call_at[i] - self.window]
                if not kept and hits:  # every earlier hit is out of the window: a new streak, which may be noted
                    self.level.pop(f"error|{err}", None)
                    self.noted.discard(f"error|{err}")
                hits[:] = kept
            hits.append((i, key))
        n = len(streak)
        e = self.errs.get(err) or []
        held = new or self.unchanged_test(step, streak[-2] if n > 1 else None)
        loops = [(self.lvl(n, held), "command" if step.get("kind") == "command" else "tool", key, n, streak[0])]
        if err and step.get("kind") == "command":
            held = self.unchanged_test(step, e[-2][0] if len(e) > 1 else None)
            loops.append((self.lvl(len(e), held), "error", err, len(e), e[0][0]))
        level, kind, lkey, count, first = max(loops, key=lambda x: (x[0], x[1] != "error"))
        ids = [f"command|{key}", f"tool|{key}"] + ([f"error|{err}"] if err else [])
        if level <= max(self.level.get(x, 0) for x in ids):
            return {"alarm": None, "cleared": []}
        for x in ids:  # one note for the command and its error, not two
            self.level[x] = max(self.level.get(x, 0), level)
        self.noted.add(f"{kind}|{lkey}")
        commands = sorted({kk for _, kk in e}) if kind == "error" else [key]
        return {"alarm": {"kind": kind, "level": level, "count": count, "key": lkey, "err": err,
                          "label": self.labels.get(lkey),
                          "commands": commands, "loop": f"{kind}|{lkey}", "tried": self.tried(first, key)},
                "cleared": []}

    def ci_seen(self, ci, i):
        """The checks a `gh pr checks` output shows. A check's loop is the same check failing on the same pull
        request run after run (each push starts a run): a run counts once however often it is looked at, and a
        rerun, which keeps its run, adds nothing. A job GitHub found no runner for is no failure. A pass in a run at
        least as new as its failures ends the loop."""
        pr = ci.get("pr")
        for t in ci.get("writes_to") or []:
            if pr:
                self.files_pr[t] = pr
        if not pr:  # a file a `gh pr checks` wrote to earlier, read now
            pr = next((self.files_pr[t] for t in ci.get("reads") or [] if t in self.files_pr), None)
        self.no_runner.update(ci.get("no_runner") or [])
        for runs in self.ci_fails.values():
            for run in [r for r, (_i, jobs) in runs.items() if jobs <= self.no_runner]:
                del runs[run]
        hits, cleared = {}, []
        for row in ci.get("checks") or []:
            known = self.run_pr.get((row["repo"], row["run"]))
            row_pr = pr if pr and pr != "current" else known or pr
            if not row_pr:
                continue  # no way to tell which pull request it is
            self.run_pr.setdefault((row["repo"], row["run"]), row_pr)
            key = f"{row['repo']}#{row_pr} {row['name']}"
            self.ci_names[key] = (row["name"], row_pr)
            runs = self.ci_fails.setdefault(key, {})
            if row["state"] == "pass":
                if not runs or row["run"] >= max(runs):
                    cleared += self.passed("ci:" + key)
                continue
            if row["state"] != "fail" or row["job"] in self.no_runner:
                continue
            if row["run"] in runs:
                runs[row["run"]][1].add(row["job"])
                continue
            runs[row["run"]] = (i, {row["job"]})
            hits[key] = len(runs)
        alarm = None
        if hits:
            n = max(hits.values())
            level = self.lvl(n)
            keys = sorted(k for k, c in hits.items() if self.lvl(c) == level and level > self.level.get(f"ci|{k}", 0))
            if keys:
                for k in keys:
                    self.level[f"ci|{k}"] = level
                    self.noted.add(f"ci|{k}")
                key = keys[0]
                first = min(ix for ix, _jobs in self.ci_fails[key].values())
                name, pr_ = self.ci_names[key]
                alarm = {"kind": "ci", "level": level, "count": hits[key], "key": key, "err": None,
                         "label": mask(f"{name} on #{pr_}" if pr_ != "current" else name),
                         "commands": keys, "loop": f"ci|{key}", "tried": self.tried(first, None)}
        return {"alarm": alarm, "cleared": cleared}

    def stopped(self, step, i):
        """A turn's end: the messages Stop hooks blocked it with. A loop is the same message blocking turn end after
        turn end; a turn end it doesn't block (another message, or none: the turn ended) ends it."""
        src = step.get("src")
        if src and src in self.seen_src:
            return {"alarm": None, "cleared": []}
        if src:
            self.seen_src.add(src)
        blocks = list(dict.fromkeys(step.get("blocks") or []))
        cleared = []
        for msg in [m for m in self.stop_streak if m not in blocks]:
            n = len(self.stop_streak.pop(msg))
            lid = f"stop|{msg}"
            self.level.pop(lid, None)
            if lid in self.noted:
                self.noted.discard(lid)
                cleared.append({"kind": "stop", "key": msg, "attempts": n, "label": self.labels.get("stop:" + msg)})
        alarm = None
        for msg in blocks:
            streak = self.stop_streak.setdefault(msg, [])
            streak.append(i)
            self.labels["stop:" + msg] = stop_label(msg)
            level, lid = self.lvl(len(streak)), f"stop|{msg}"
            if level > self.level.get(lid, 0) and (alarm is None or level > alarm["level"]):
                alarm = {"kind": "stop", "level": level, "count": len(streak), "key": msg, "err": None,
                         "commands": [], "label": self.labels["stop:" + msg], "loop": lid,
                         "tried": self.tried(streak[0], None)}
        if alarm:
            self.level[alarm["loop"]] = alarm["level"]
            self.noted.add(alarm["loop"])
        return {"alarm": alarm, "cleared": cleared}

    def passed(self, key):
        cleared = []
        if key and key.startswith("ci:"):
            key = key[3:]
            n = len(self.ci_fails.pop(key, {}))
            self.level.pop(f"ci|{key}", None)
            if f"ci|{key}" in self.noted:
                self.noted.discard(f"ci|{key}")
                name, pr = self.ci_names.get(key, (key, ""))
                cleared.append({"kind": "ci", "key": key, "attempts": n,
                                "label": mask(f"{name} on #{pr}" if pr and pr != "current" else name)})
            return cleared
        self.fail_whys.pop(key, None)
        if key and self.fails.get(key):
            n = len(self.fails.pop(key))
            for kind in ("command", "tool"):
                lid = f"{kind}|{key}"
                self.level.pop(lid, None)
                if lid in self.noted:
                    self.noted.discard(lid)
                    cleared.append({"kind": kind, "key": key, "attempts": n, "label": self.labels.get(key)})
        for err in [x for x, lst in self.errs.items() if any(kk == key for _, kk in lst)]:
            n = len(self.errs.pop(err))
            lid = f"error|{err}"
            self.level.pop(lid, None)
            if lid in self.noted:
                self.noted.discard(lid)
                cleared.append({"kind": "error", "key": err, "attempts": n})
        return cleared

    def edited(self, step):
        """An edit undone and then made again: A -> B, B -> A, A -> B. Counted by how many times the same edit has
        been made, with the same thresholds as failures: by default a note the 3rd time, a stop the 5th."""
        path = step["file"]
        pairs = [tuple(p) for p in step.get("pairs") or []]
        if step.get("write"):
            before = self.content.get(path)
            self.content[path] = step["write"]
            if before:
                pairs.append((before, step["write"]))
        done = self.applied.setdefault(path, [])
        worst = None
        for a, b in pairs:
            if a == b:
                continue
            self.first_made.setdefault((path, a, b), len(self.steps) - 1)
            last_ab = max((j for j, p in enumerate(done) if p == (a, b)), default=None)
            last_ba = max((j for j, p in enumerate(done) if p == (b, a)), default=None)
            done.append((a, b))
            if last_ab is None or last_ba is None or last_ba < last_ab:
                continue  # not a redo of an undone edit
            times = done.count((a, b))
            level = self.lvl(times)
            if level and (worst is None or level > worst[0]):
                worst = (level, times, a, b)
        if not worst:
            return None
        level, times, a, b = worst
        lid = f"edit|{path}|{min(a, b)}|{max(a, b)}"  # A -> B and B -> A are the same flip-flop
        if level <= self.level.get(lid, 0):
            return None
        self.level[lid] = level
        return {"kind": "edit", "level": level, "count": times, "key": path, "err": None, "commands": [],
                "label": self.labels.get("file:" + path),
                "loop": lid, "tried": self.tried(self.first_made[(path, a, b)], None)}

    def tried(self, first, key):
        """What happened since the loop's first failure: files edited, and other commands run."""
        edits, other = Counter(), set()
        for s in self.steps[first:]:
            if s.get("k") == "edit":
                edits[s.get("file")] += 1
            elif s.get("key") and s.get("key") != key and s.get("kind") == "command":
                other.add(s["key"])
        return {"edits": edits.most_common(), "other_commands": len(other)}


# ---------------------------------------------------------------- what the session and the user are told

def clip(text, n):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[:n - 1] + "…"


def what(alarm):
    n, kind = alarm["count"], alarm["kind"]
    if kind == "command":
        s = f"`{clip(alarm['key'], 120)}` has failed {n} times since it last passed"
        return s + (f", ending with: {clip(alarm['err'], 160)}" if alarm.get("err") else "")
    if kind == "error":
        cmds = alarm.get("commands") or []
        return (f"the same error has come back {n} times"
                + (f", from {len(cmds)} different commands" if len(cmds) > 1 else "")
                + f": {clip(alarm['key'], 160)}")
    if kind == "edit":
        return f"an edit to {alarm['key']} that was undone has now been made {n} times"
    if kind == "ci":
        names = [ci_name(k) for k in alarm.get("commands") or [alarm["key"]]]
        checks = ", ".join(f"`{x}`" for x in names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
        pr = ci_pr(alarm["key"])
        return (f"CI check{'s' if len(names) > 1 else ''} {checks} {'have each' if len(names) > 1 else 'has'} "
                f"failed on {n} runs of {'pull request #' + pr if pr != 'current' else 'this branch' + chr(39) + 's pull request'}"
                " since last passing (each push starts a run; a run looked at again or rerun counts once)")
    if kind == "stop":
        return (f"a Stop hook has blocked the end of the turn {n} times in a row with the same message: "
                f"\"{clip(alarm['key'], 200)}\". What you did in between hasn't changed its answer")
    if alarm["key"].startswith("file:"):
        return f"editing {alarm['key'][5:]} has failed {n} times in a row"
    return f"`{clip(alarm['key'], 120)}` has failed {n} times in a row"


def ci_name(key):
    """The check's name in a CI loop's key ("owner/repo#12 tests-macos")."""
    return key.split(" ", 1)[1] if " " in key else key


def ci_pr(key):
    return key.split(" ", 1)[0].rsplit("#", 1)[-1]


HINTS = {
    "ci": "Before pushing again, read the failing job's own log (`gh run view <run> --log-failed`) and its "
          "annotations (`gh api repos/<owner>/<repo>/check-runs/<job>/annotations`): \"not acquired by Runner\" "
          "means rerun it (`gh run rerun <run> --failed`), not change code. Reproduce the failure where it fails "
          "(that platform, that Python) before the next fix.",
    "stop": "Re-read exactly what the hook asks for and do that, not something near it. If it asks for something "
            "you can't do, or it looks wrong, say so to the user instead of trying again. If this note is the only "
            "message at a turn's end, that hook let the turn end: end it without more work.",
}


def tried_text(t):
    parts = []
    if t.get("edits"):
        parts.append("edited " + ", ".join(f"{os.path.basename(f)} ({c}×)" if c > 1 else os.path.basename(f)
                                           for f, c in t["edits"][:6]))
    if t.get("other_commands"):
        parts.append(f"ran {t['other_commands']} other command{'s' if t['other_commands'] > 1 else ''}")
    return ("Since the first try you " + " and ".join(parts) + ".") if parts else ""


def also_text(also):
    """What the session is told about another session's loop with the same command (or error, or edit)."""
    if not also:
        return ""
    s = f"Another session in this repo hit the same loop on {also['at'][:10]}"
    if also["cleared"]:
        return s + " and got past it: its commits or pull request may show how."
    if also["stuck"]:
        return (s + ", with the same error, and never got past it: this likely needs something only the user can "
                "give (access, a host, a key, a decision).")
    return s + (" and hasn't got past it yet." if also["same_error"] else
                ", with a different error, and hasn't got past it yet.")


MODEL_ADVICE = "Fable 5.2 at High, or Opus 5.6 at Max"  # a copy of the guide's row, for when it is missing


def model_advice(cache=None):
    """The model guide's advice for "Debugging after two or three failed tries", from the newest architect
    installed, or else synced from the claude.ai account, so the note keeps up when the guide changes; the copy
    above when there is neither."""
    cache = cache or os.path.join(os.path.expanduser("~"), ".claude", "plugins", "cache")
    tail = ("skills", "review", "model-guide.md")
    found = glob.glob(os.path.join(cache, "*", "architect", "*", *tail))

    def number(v):
        return [int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", v)]

    def version(p):  # <cache>/<marketplace>/architect/<version>/skills/review/model-guide.md
        return number(p.split(os.sep)[-4])
    if not found:  # <plugins>/synced/<bucket>/architect[~g<generation>]/, its version in its plugin.json
        synced = os.path.join(os.path.dirname(cache), "synced")
        found = [p for name in ("architect", "architect~g*") for p in glob.glob(os.path.join(synced, "*", name, *tail))]

        def version(p):
            top = os.path.dirname(os.path.dirname(os.path.dirname(p)))
            try:
                with open(os.path.join(top, ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
                    return number(str(json.load(f).get("version")))
            except (OSError, ValueError, AttributeError):
                return []
    for p in sorted(found, key=version, reverse=True)[:1]:
        try:
            with open(p, encoding="utf-8") as f:
                for ln in f:
                    cells = [c.strip() for c in ln.strip().strip("|").split("|")]
                    if len(cells) >= 2 and cells[0].lower().startswith("debugging after"):
                        advice = re.sub(r"(?i)^step up:\s*", "", cells[1]).strip()
                        if advice:
                            return clip(advice, 120)
        except OSError:
            pass
    return MODEL_ADVICE


def tidy(text):
    return re.sub(r" {2,}", " ", text).strip()


def note(alarm):
    w = what(alarm)
    tried = tried_text(alarm.get("tried") or {})
    also = also_text(alarm.get("also"))
    hint = HINTS.get(alarm["kind"], "")
    if alarm["level"] == 1:
        return tidy(f"loopguard: this looks like a loop: {w}. {also} {tried} {hint} Change the approach, not the details, "
                    "before trying again: re-read the error and question the assumption behind the fixes so far; "
                    f"step up the model or effort ({model_advice()}, per the architect's model guide); offer the "
                    "user `/architect:review deep` in one line; or stop and ask the user. If the repeats are expected "
                    "(polling, a known flaky test), carry on.")
    if alarm["kind"] == "stop":
        hint = "If this note is the only message at a turn's end, that hook let the turn end: end it."
    return tidy(f"loopguard: stop retrying: {w}. {also} {tried} {hint if alarm['kind'] == 'stop' else ''} "
                "Tell the user now, in a few lines: what is being "
                "retried, how many times, what you tried, and what you need from them; then wait for their answer "
                "instead of trying again. If you have a PushNotification tool, also send them a one-line "
                "notification. If another session started you and is waiting on your result, tell it too.")


def owner_line(alarm):
    also, n, kind = alarm.get("also"), alarm["count"], alarm["kind"]
    if kind == "error":
        w = f"the same error ({label(alarm)}) came back {n} times"
    elif kind == "edit":
        w = f"an undone edit to {os.path.basename(alarm['key'])} was made {n} times"
    elif kind == "ci":
        pr = ci_pr(alarm["key"])
        w = f"CI check `{clip(ci_name(alarm['key']), 60)}` failed on {n} runs" + (f" of #{pr}" if pr != "current" else "")
    elif kind == "stop":
        w = f"a Stop hook blocked the turn's end {n} times in a row with the same message"
    else:
        w = f"`{clip(alarm['key'][5:] if alarm['key'].startswith('file:') else alarm['key'], 60)}` failed {n} times"
    return (f"loopguard: this session is going in circles: {w}"
            + (f"; another session hit it on {also['at'][:10]} and never got past it" if also and also.get("stuck")
               else "")
            + ". It has been told to stop and tell you.")


# ---------------------------------------------------------------- records in the agent registry

def mask(text):
    """A label safe to keep in the registry: no URLs, emails, long opaque strings (tokens, keys) or home folders."""
    s = text or ""
    s = re.sub(r"[a-z][a-z0-9+.-]*://\S+", "<url>", s)
    s = re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "<email>", s)
    s = re.sub(r"(?i)\b(token|key|secret|password|passwd|auth\w*|bearer)\b\s*[=:]?\s*\S+", r"\1 <secret>", s)
    s = re.sub(r"[A-Za-z0-9_\-+/=]{24,}", "<secret>", s)
    s = re.sub(r"(/Users|/home|[A-Za-z]:\\Users)[\\/][^\\/\s]+", "~", s)
    return clip(s, 80)


def label(alarm):
    """A short label for the registry: the program and the files or tests it ran, the exception's name, or the
    file edited. Never the whole command or error, which can hold tokens and private paths."""
    kind, key = alarm["kind"], alarm["key"]
    if kind == "error":
        m = ERROR_LINE.search(key)
        return m.group(0) if m else ("test failure" if key.startswith(("FAILED", "ERROR")) else "error")
    if alarm.get("label"):
        return mask(alarm["label"])
    if kind == "ci":
        return mask(f"{ci_name(key)} on #{ci_pr(key)}")
    if kind == "stop":
        return mask(stop_label(key))
    if kind == "edit" or key.startswith("file:"):
        return mask(os.path.basename(key.split(":", 1)[-1]))
    return mask(key.split()[0]) if key.split() else kind


def stop_label(msg):
    """A Stop hook's message, short, for a label: its first words, with paths left out."""
    return clip("Stop hook: " + re.sub(r"\S*[\\/]\S*", "<path>", msg or ""), 80)


def signature(alarm):
    """The same loop in any session and on any machine: its kind and its normalized key."""
    return short_hash(f"{alarm['kind']}\n{alarm['key']}", 16)


def agentops_script():
    """agentops.py, from the newest agentops plugin installed, or else the newest synced from the claude.ai account
    (plugins/synced/<bucket>/agentops, or agentops~g<generation>); None when there is neither."""
    if os.environ.get("LOOPGUARD_AGENTOPS"):
        p = os.environ["LOOPGUARD_AGENTOPS"]
        return p if os.path.isfile(p) else None
    plugins = os.path.join(os.path.expanduser("~"), ".claude", "plugins")
    tail = ("skills", "ops", "scripts", "agentops.py")

    def number(v):
        return [int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", v)]

    found = glob.glob(os.path.join(plugins, "cache", "*", "agentops", "*", *tail))
    if found:
        return max(found, key=lambda p: number(p.split(os.sep)[-5]))

    def synced_version(p):
        try:
            top = p
            for _ in tail:
                top = os.path.dirname(top)
            with open(os.path.join(top, ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
                return number(str(json.load(f).get("version")))
        except (OSError, ValueError, AttributeError):
            return []

    found = [p for name in ("agentops", "agentops~g*")
             for p in glob.glob(os.path.join(plugins, "synced", "*", name, *tail))]
    return max(found, key=synced_version) if found else None


def record(etype, data, session):
    """Record an event through agentops' `event` command. Quietly nothing when agentops or its registry is missing."""
    script = agentops_script()
    if not script:
        return False
    fd, path = tempfile.mkstemp(prefix="loopguard-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        env = dict(os.environ, CLAUDE_CODE_SESSION_ID=session or "")
        r = subprocess.run([sys.executable, script, "event", etype, "--data-file", path], capture_output=True,
                           text=True, timeout=20, env=env)
        if r.returncode:
            log(f"{etype} not recorded: {clip(r.stderr or r.stdout, 200)}")
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError) as e:
        log(f"{etype} not recorded: {type(e).__name__}: {e}")
        return False
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def parse_repo(url):
    """owner/name from a git remote: GitHub over https or ssh, or a cloud session's local proxy
    (http://local_proxy@127.0.0.1:<port>/git/<owner>/<name>). None for anything else."""
    url = (url or "").strip()
    m = (re.match(r"^(?:https?://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
                  r"([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url)
         or re.match(r"^https?://(?:[^@/]+@)?(?:127\.0\.0\.1|localhost)(?::\d+)?/git/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$",
                     url))
    return f"{m.group(1)}/{m.group(2)}" if m else None


def github_repo(cwd):
    try:
        r = subprocess.run(["git", "-C", cwd or ".", "remote", "get-url", "origin"], capture_output=True, text=True,
                           timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_repo(r.stdout) if r.returncode == 0 else None


def registry_path():
    """The agent registry's clone, the way agentops finds it (its registry_path and private_clone); None when there
    is none. A cloud session works in agentops' own clone of the configured registry, once agentops has made it."""
    p = os.environ.get("AGENTOPS_REGISTRY")
    if p:
        return p if os.path.isdir(p) else None
    ahome = os.environ.get("AGENTOPS_HOME") or os.path.join(os.path.expanduser("~"), ".agentops")
    try:
        with open(os.path.join(ahome, "config.json"), encoding="utf-8") as f:
            p = json.load(f).get("registry")
    except (OSError, ValueError, AttributeError):
        return None
    if not p:
        return None
    clone = os.path.join(ahome, "registry")
    if os.environ.get("CLAUDE_CODE_REMOTE") and os.path.isdir(os.path.join(clone, ".git")):
        return clone
    return p if os.path.isdir(p) else None


def err_sig(alarm):
    """The loop's error, hashed: two sessions' loops can be compared without keeping the error itself."""
    return short_hash(alarm.get("err"), 16) if alarm.get("err") else ""


def earlier_loops(reg, sig, repo, session, days=CROSS_SESSION_DAYS):
    """Other sessions' loops with this signature and repo in the last days, newest first: for each session, its
    newest loop.detected or loop.escalated ({"at", "event", "session", "err_sig"}), and "cleared": whether a
    loop.cleared from that session came after it. Reads the clone's own events and the remote's newest ones:
    agentops pulls only at session start, so a fetch here is what sees sessions running now. The fetch goes to a ref
    of loopguard's own (refs/loopguard/latest) and writes no FETCH_HEAD, so it touches nothing agentops works with."""
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days))
    stamp = since.strftime("%Y%m%dT%H%M%S")
    months = sorted({(since + dt.timedelta(days=d)).strftime("%Y/%m") for d in range(days + 1)})

    def git(*args, timeout=10):
        return subprocess.run(["git", "-C", reg, *args], capture_output=True, text=True, timeout=timeout)

    seen, found, cleared = set(), {}, {}

    def consider(name, ev):
        seen.add(name)
        d = ev.get("data") if isinstance(ev, dict) else None
        if not (isinstance(d, dict) and d.get("sig") == sig and d.get("repo") == repo
                and ev.get("session") and ev.get("session") != session):
            return
        at, who = str(ev.get("at") or ""), ev["session"]
        if ev.get("type") in ("loop.detected", "loop.escalated"):
            if at >= found.get(who, {}).get("at", ""):
                found[who] = {"at": at, "event": ev.get("id"), "session": who, "err_sig": d.get("err_sig") or ""}
        elif ev.get("type") == "loop.cleared":
            cleared[who] = max(cleared.get(who, ""), at)

    for m in months:
        for p in glob.glob(os.path.join(reg, "events", *m.split("/"), "*.json")):
            name = os.path.basename(p)
            if name[:15] >= stamp:
                try:
                    with open(p, encoding="utf-8") as f:
                        consider(name, json.load(f))
                except (OSError, ValueError):
                    pass
    try:
        r = git("fetch", "-q", "--no-write-fetch-head", "origin", "+HEAD:refs/loopguard/latest",
                timeout=FETCH_TIMEOUT)
        if r.returncode:
            log(f"registry fetch: {clip(r.stderr, 200)}")
        r = git("ls-tree", "-r", "--name-only", "refs/loopguard/latest", "--", *[f"events/{m}" for m in months])
        names = [n for n in r.stdout.split() if r.returncode == 0 and n.endswith(".json")
                 and os.path.basename(n)[:15] >= stamp and os.path.basename(n) not in seen]
        if names:
            r = subprocess.run(["git", "-C", reg, "cat-file", "--batch"], capture_output=True, timeout=10,
                               input="".join(f"refs/loopguard/latest:{n}\n" for n in names).encode())
            data, pos = r.stdout, 0
            for n in names:
                head_end = data.find(b"\n", pos)
                head = data[pos:head_end].split()
                if len(head) < 3 or head[1] != b"blob":
                    pos = head_end + 1
                    continue
                size = int(head[2])
                body = data[head_end + 1:head_end + 1 + size]
                pos = head_end + 1 + size + 1
                try:
                    consider(os.path.basename(n), json.loads(body.decode("utf-8")))
                except ValueError:
                    pass
    except (OSError, subprocess.SubprocessError) as e:
        log(f"registry read: {type(e).__name__}: {e}")
    out = [dict(f, cleared=who in cleared and cleared[who] >= f["at"]) for who, f in found.items()]
    return sorted(out, key=lambda f: f["at"], reverse=True)


def other_session(found, err):
    """Which of the other sessions' loops to tell about: one that hit the same error and never got past it ("stuck":
    likely something only the user can give, such as access or a host), else the newest. None when there is none."""
    for f in found:
        if err and f["err_sig"] == err and not f["cleared"]:
            return dict(f, stuck=True, same_error=True)
    return dict(found[0], stuck=False, same_error=bool(err) and found[0]["err_sig"] == err) if found else None


# ---------------------------------------------------------------- the hook

def session_file(sid):
    d = os.path.join(HOME, "sessions")
    path = os.path.join(d, re.sub(r"[^\w.-]", "_", sid)[:100] + ".jsonl")
    if not os.path.exists(path):
        os.makedirs(d, exist_ok=True)
        cutoff = time.time() - KEEP_SESSION_FILES_DAYS * 86400
        for old in glob.glob(os.path.join(d, "*.jsonl")) + glob.glob(os.path.join(d, "*.read")):
            try:
                if os.path.getmtime(old) < cutoff:
                    os.remove(old)
            except OSError:
                pass
    return path


def append(path, obj):
    """One line per step, appended: tool calls that run side by side each add theirs, and nothing is rewritten."""
    line = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def read_steps(path):
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


TRANSCRIPT_TAIL = 20 * 1024 * 1024  # bytes: the most of a transcript read at once (a session's first hook call)


def transcript_stops(event, path):
    """The turn ends the session's transcript recorded since this hook last read it, as events for step_of. It
    keeps how far it has read beside the session's file. Hooks running side by side may read the same ones; the
    detector counts each once."""
    tp = event.get("transcript_path")
    if not tp or not os.path.isfile(tp):
        return []
    mark = path[:-len(".jsonl")] + ".read"
    try:
        with open(mark, encoding="utf-8") as f:
            start = int(f.read().strip() or 0)
    except (OSError, ValueError):
        start = 0
    try:
        size = os.path.getsize(tp)
        if size < start:  # a new transcript under the same name
            start = 0
        start = max(start, size - TRANSCRIPT_TAIL)
        with open(tp, "rb") as f:
            f.seek(start)
            data = f.read(size - start)
        end = data.rfind(b"\n") + 1  # whole lines only: the last may still be being written
        with open(mark, "w", encoding="utf-8") as f:
            f.write(str(start + end))
    except OSError as e:
        log(f"transcript read: {type(e).__name__}: {e}")
        return []
    if b"stop_hook_summary" not in data[:end]:
        return []
    return list(stop_events(data[:end].decode("utf-8", "replace").splitlines(), str(event.get("session_id") or "")))


def handle(event, home=None):
    """The hook's answer to one event (a dict to print as JSON), or None to say nothing. A tool call's own step is
    fed with the turn ends the transcript recorded before it, so a Stop hook blocking turn end after turn end is
    seen at the next tool call, or at the next turn's end when there is none in between."""
    sid = event.get("session_id")
    if not sid or os.environ.get("LOOPGUARD_OFF"):
        return None
    path = session_file(str(sid))
    steps = [step_of(ev, home) for ev in transcript_stops(event, path)]
    if event.get("hook_event_name") != "Stop":
        steps.append(step_of(event, home))
    steps = [s for s in steps if s]
    if not steps:
        return None
    for s in steps:
        s["id"] = uuid.uuid4().hex[:12]
        append(path, s)
    ids = {s["id"] for s in steps}
    det = Detector(*thresholds())
    alarms, cleared = [], []
    for s in read_steps(path):
        r = det.feed(s)
        if s.get("id") in ids:
            cleared += r["cleared"]
            if r["alarm"]:
                alarms.append(r["alarm"])
            ids.discard(s["id"])
            if not ids:
                break
    if not alarms and not cleared:
        return None
    cwd = event.get("cwd") or os.getcwd()
    repo = github_repo(cwd)
    for c in cleared:
        a = {"kind": c["kind"], "key": c["key"], "label": c.get("label")}
        record("loop.cleared", {"kind": c["kind"], "sig": signature(a), "label": label(a), "repo": repo,
                                "attempts": c["attempts"]}, sid)
    notes, to_user = [], []
    for alarm in alarms:
        if alarm["level"] == 1 and repo:  # the first note says whether another session hit the same loop
            reg = registry_path()
            also = other_session(earlier_loops(reg, signature(alarm), repo, sid), err_sig(alarm)) if reg else None
            if also:
                alarm["also"] = also
                if also["stuck"]:  # same error, never got past it: retrying here won't help either
                    alarm["level"] = 2
                    append(path, {"k": "mark", "loop": alarm["loop"], "level": 2, "id": uuid.uuid4().hex[:12]})
        data = {"kind": alarm["kind"], "level": alarm["level"], "count": alarm["count"], "sig": signature(alarm),
                "err_sig": err_sig(alarm), "label": label(alarm), "repo": repo}
        if alarm.get("also"):
            data["also"] = alarm["also"]["event"]
        record("loop.escalated" if alarm["level"] == 2 else "loop.detected", data, sid)
        notes.append(note(alarm))
        if alarm["level"] == 2:
            to_user.append(owner_line(alarm))
    if not notes:
        return None
    # At a turn's end the note goes with the next turn's end: the Stop hook that keeps blocking it holds the turn
    # open anyway (and if that hook let the turn end this time, the note says to end it)
    out = {"hookSpecificOutput": {"hookEventName": event.get("hook_event_name") or "PostToolUse",
                                  "additionalContext": "\n\n".join(notes)}}
    if to_user:
        out["systemMessage"] = " ".join(to_user)
    return out


def cmd_hook(_a):
    try:
        event = json.load(sys.stdin)
    except Exception:
        return
    if not isinstance(event, dict):
        return
    try:
        out = handle(event)
    except Exception as e:  # never fail the session
        log(f"hook error: {type(e).__name__}: {e}")
        return
    if out:
        print(json.dumps(out))


# ---------------------------------------------------------------- replay

SKIP_RESULTS = ("PreToolUse:", "<tool_use_error>Hook", "The user doesn't want to proceed",
                "User rejected", "Permission to use", "[Request interrupted")


def result_text(content):
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return str(content or "")


def transcript_events(path):
    """The PostToolUse and PostToolUseFailure events a session's transcript implies, and its turn ends (with the
    messages Stop hooks blocked them with), in order. Calls a hook or the user refused are left out: they never ran."""
    uses, sid = {}, os.path.splitext(os.path.basename(path))[0]
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if "stop_hook_summary" in line:
                yield from stop_events([line], sid)
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            content = (e.get("message") or {}).get("content") if isinstance(e, dict) else None
            if not isinstance(content, list):
                continue
            if e.get("type") == "assistant":
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        uses[b.get("id")] = (b.get("name"), b.get("input") or {})
            elif e.get("type") == "user":
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_result":
                        continue
                    use = uses.pop(b.get("tool_use_id"), None)
                    if not use:
                        continue
                    text = result_text(b.get("content"))
                    ev = {"session_id": e.get("sessionId") or sid, "cwd": e.get("cwd") or "", "tool_name": use[0],
                          "tool_input": use[1], "at": str(e.get("timestamp") or "")}
                    if b.get("is_error"):
                        if text.lstrip().startswith(SKIP_RESULTS) or "hook error:" in text[:200]:
                            continue
                        ev.update(hook_event_name="PostToolUseFailure", error=text)
                    else:
                        tur = e.get("toolUseResult")
                        ev.update(hook_event_name="PostToolUse",
                                  tool_response=tur if isinstance(tur, dict) else {"stdout": text})
                    yield ev


def transcripts(paths):
    for p in paths:
        if os.path.isdir(p):
            for root, _dirs, files in os.walk(p):
                for name in sorted(files):
                    if name.endswith(".jsonl"):
                        yield os.path.join(root, name)
        elif os.path.isfile(p):
            yield p


def other_sessions(detections, clears, days=CROSS_SESSION_DAYS):
    """What the first notes would have said about other sessions' loops, the way the hook reads the registry: for
    each level-1 note, the same loop (same signature) in another session of the same project in the days before it.
    detections: [{"at", "session", "project", "sig", "err_sig", "level"}]; clears: [{"at", "session", "project",
    "sig"}]. -> {index of a detection: other_session(...)} for the notes that would mention one. Each note looks
    only at the notes and clears of its own project and loop, so thousands of sessions take seconds."""
    out, same, cleared_at = {}, {}, {}
    for i, d in enumerate(detections):
        same.setdefault((d["project"], d["sig"]), []).append(i)
    for c in clears:
        cleared_at.setdefault((c["project"], c["sig"], c["session"]), []).append(c["at"])
    for times in cleared_at.values():
        times.sort()

    def before(at):
        try:
            t = dt.datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError:
            return ""
        return (t - dt.timedelta(days=days)).isoformat().replace("+00:00", "Z")
    for i, d in enumerate(detections):
        if d["level"] != 1 or not d["at"]:
            continue
        since, newest = before(d["at"]), {}
        for j in same[(d["project"], d["sig"])]:
            o = detections[j]
            if (o["session"] != d["session"] and since <= o["at"] < d["at"]
                    and o["at"] >= newest.get(o["session"], {}).get("at", "")):
                newest[o["session"]] = o
        found = []
        for who, o in newest.items():
            times = cleared_at.get((d["project"], d["sig"], who), [])
            k = bisect.bisect_left(times, o["at"])  # a clear at or after that note, and before this one
            found.append({"at": o["at"], "session": who, "err_sig": o["err_sig"],
                          "cleared": k < len(times) and times[k] < d["at"]})
        also = other_session(sorted(found, key=lambda f: f["at"], reverse=True), d["err_sig"])
        if also:
            out[i] = also
    return out


def replay(paths, warns=(2, 3, 4, 5, 6), escalate=None, home=None, progress=None, windows_at=None,
           windows=(15, ERROR_WINDOW, 60, None)):
    """Run the detector over transcripts at each warn threshold. Per threshold: the notes it would give (by kind and
    level), how each first note turned out (passed on the next try: the note likely wasn't needed; passed later; or
    never passed in that session), and how many first notes would mention the same loop in another session of the
    same project, and stop at once because that session hit the same error and never got past it. A project here is
    the session's working folder: the hook goes by the GitHub repo, which a transcript doesn't record."""
    files = list(transcripts(paths))
    steps_by_file, calls = [], 0
    for n, p in enumerate(files):
        if progress:
            progress(n, len(files))
        steps, project = [], None
        for ev in transcript_events(p):
            calls += 1
            project = project or ev.get("cwd") or os.path.dirname(p)
            s = step_of(ev, home)
            if s:
                s["at"] = ev.get("at") or ""
                steps.append(s)
        steps_by_file.append((p, project, steps))
    out = {"transcripts": len(files), "tool_calls": calls, "by_warn": {}}
    for w in warns:
        esc = escalate if escalate and escalate > w else w + 2
        notes, outcome, listed, detections, clears = Counter(), Counter(), [], [], []
        for p, project, steps in steps_by_file:
            det = Detector(w, esc)
            open_notes = {}   # loop id -> failures after its first note
            for s in steps:
                r = det.feed(s)
                for c in r["cleared"]:
                    lid = f"{c['kind']}|{c['key']}"
                    if lid in open_notes:
                        outcome["next try" if open_notes.pop(lid) == 0 else "later"] += 1
                    clears.append({"at": s["at"], "session": p, "project": project,
                                   "sig": signature({"kind": c["kind"], "key": c["key"]})})
                if s.get("k") == "fail":
                    for lid in list(open_notes):
                        if lid.split("|", 1)[1] in (s["key"], s.get("err")):
                            open_notes[lid] += 1
                a = r["alarm"]
                if a:
                    notes[f"{a['kind']} level {a['level']}"] += 1
                    if a["level"] == 1 or a["loop"] not in open_notes:
                        open_notes.setdefault(a["loop"], 0)
                    listed.append({"transcript": os.path.basename(p), "kind": a["kind"], "level": a["level"],
                                   "count": a["count"], "label": label(a), "at": s["at"][:16],
                                   "folder": os.path.basename(str(project).rstrip("/\\"))})
                    detections.append({"at": s["at"], "session": p, "project": project, "sig": signature(a),
                                       "err_sig": err_sig(a), "level": a["level"]})
            outcome["never passed"] += len([x for x in open_notes if not x.startswith("edit|")])
        also = other_sessions(detections, clears)
        for i, a in also.items():
            listed[i]["other_session"] = "stop at once" if a["stuck"] else "mention"
        others = {"mention": sum(1 for a in also.values() if not a["stuck"]),
                  "stop at once": sum(1 for a in also.values() if a["stuck"])}
        out["by_warn"][w] = {"escalate": esc, "notes": dict(notes), "outcome": dict(outcome),
                             "other_sessions": others, "list": listed}
    if windows_at:  # the same-error rule with other windows, at one warn threshold
        esc = escalate if escalate and escalate > windows_at else windows_at + 2
        out["windows"] = {}
        for win in windows:
            c = Counter()
            for _p, _project, steps in steps_by_file:
                det = Detector(windows_at, esc, window=win)
                for s in steps:
                    a = det.feed(s)["alarm"]
                    if a:
                        c["notes" if a["level"] == 1 else "stops"] += 1
                        if a["kind"] == "error":
                            c["error notes" if a["level"] == 1 else "error stops"] += 1
            out["windows"][str(win) if win else "none"] = dict(c)
    return out


def load_loopguard(path):
    """Another version of this script, loaded as a module of its own, to compare its rules with these."""
    spec = importlib.util.spec_from_file_location("loopguard_" + short_hash(path, 8), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def alarms_in(step_of_fn, detector, events, home=None):
    """{(event index, level): alarm} that a detector gives on one transcript's events."""
    out = {}
    for i, ev in enumerate(events):
        s = step_of_fn(ev, home)
        if s:
            a = detector.feed(s)["alarm"]
            if a:
                out[(i, a["level"])] = a
    return out


def said_in(path):
    """[(timestamp, "USER" | "SAID", text)]: the user's typed messages and the session's replies."""
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("type") not in ("user", "assistant") or e.get("isMeta"):
                continue
            content = (e.get("message") or {}).get("content")
            parts = [content] if isinstance(content, str) else [
                b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"]
            for t in parts:
                if t.strip() and not t.lstrip().startswith(("<command-", "<local-command", "<system-reminder")):
                    out.append((str(e.get("timestamp") or ""), "USER" if e["type"] == "user" else "SAID", t))
    return out


def context(path, events, i, said, home=None, before=8, after=4):
    """What happened around a transcript's i-th tool call, for a person to judge whether it was a loop: the calls
    (what ran, and whether it failed) with the user's and the session's words between them. Not masked: it is
    printed only on the machine that has the transcripts."""
    lo, hi = max(0, i - before), min(len(events) - 1, i + after)
    t0, t1 = str(events[lo].get("at") or ""), str(events[hi].get("at") or "")
    if hi == len(events) - 1:
        t1 = "9999"
    rows = [(str(events[n].get("at") or ""), 0, n) for n in range(lo, hi + 1)]
    rows += [(ts, 1, (who, t)) for ts, who, t in said if t0 <= ts <= t1]
    first = next((t for _ts, who, t in said if who == "USER"), "")
    out = [f"  The session's first request: {clip(first, 200)}"]
    for _ts, kind, item in sorted(rows, key=lambda x: (x[0], x[1])):
        if kind:
            out.append(f"     {item[0]}: {clip(item[1], 240)}")
            continue
        ev = events[item]
        if ev.get("hook_event_name") == "Stop":
            blocks = ev.get("blocks") or []
            out.append(f"  {'>>' if item == i else '  '} {item:>4} turn end: "
                       + ("blocked by a Stop hook: " + clip(" | ".join(blocks), 200) if blocks else "not blocked"))
            continue
        inp = ev.get("tool_input") if isinstance(ev.get("tool_input"), dict) else {}
        did = inp.get("command") or inp.get("file_path") or inp.get("url") or json.dumps(inp)
        step = step_of(ev, home)
        if ev.get("hook_event_name") == "PostToolUseFailure":
            lines = [x for x in str(ev.get("error") or "").splitlines() if x.strip()]
            result = "FAILED: " + clip(lines[-1] if lines else "", 100)
        elif step and step.get("k") == "fail":
            result = "failed (by its output): " + clip(step.get("err") or "", 100)
        else:
            result = "ok"
        changed = " (changes the project)" if step and (step.get("writes") or (
            step.get("k") == "edit" and in_project_path(step.get("file")))) else ""
        out.append(f"  {'>>' if item == i else '  '} {item:>4} {ev.get('tool_name')}: {clip(did, 110)}{changed}")
        out.append(f"            -> {result}")
    return out


def compare(paths, old_path, warn=WARN, escalate=ESCALATE, home=None, progress=None, with_context=False):
    """The notes and stops this version gives over transcripts against another version's (old_path), at the same
    thresholds: how many each gives, and every one only one of them gives, with where it is (and what happened
    around it, with_context)."""
    old = load_loopguard(old_path)
    files = list(transcripts(paths))
    totals, changed = {"old": Counter(), "new": Counter()}, []
    for n, p in enumerate(files):
        if progress:
            progress(n, len(files))
        events = list(transcript_events(p))
        found = {"old": alarms_in(old.step_of, old.Detector(warn, escalate), events, home),
                 "new": alarms_in(step_of, Detector(warn, escalate), events, home)}
        for name, alarms in found.items():
            for _i, level in alarms:
                totals[name]["stops" if level == 2 else "notes"] += 1
        said = None
        for key in sorted(set(found["old"]) ^ set(found["new"])):
            only = "old" if key in found["old"] else "new"
            a, ev = found[only][key], events[key[0]]
            x = {"transcript": p, "index": key[0], "level": key[1], "only": only, "kind": a["kind"],
                 "count": a["count"], "label": label(a), "at": str(ev.get("at") or "")[:16],
                 "folder": os.path.basename(str(ev.get("cwd") or "").rstrip("/\\"))}
            if with_context:
                said = said if said is not None else said_in(p)
                x["context"] = context(p, events, key[0], said, home)
            changed.append(x)
    return {"transcripts": len(files), "old": dict(totals["old"]), "new": dict(totals["new"]), "changed": changed}


def print_compare(res, old_path, warn, escalate):
    o, n = res["old"], res["new"]
    print(f"loopguard replay --compare: {res['transcripts']} transcripts, a note at {warn} and a stop at {escalate}")
    print(f"- {old_path} (old): {o.get('notes', 0)} notes, {o.get('stops', 0)} stops")
    print(f"- this version (new): {n.get('notes', 0)} notes, {n.get('stops', 0)} stops")
    gone = [x for x in res["changed"] if x["only"] == "old"]
    new = [x for x in res["changed"] if x["only"] == "new"]
    print(f"Only the old rules give {len(gone)} ({sum(x['level'] == 2 for x in gone)} stops); only the new give "
          f"{len(new)} ({sum(x['level'] == 2 for x in new)} stops). Each one, for you to judge (folders and commands "
          "are your own, so keep them out of anything you share):")
    for x in res["changed"]:
        what_ = "stop" if x["level"] == 2 else "note"
        print(f"\n=== {'Only the old' if x['only'] == 'old' else 'Only the new'} rules give a {what_}: {x['at']}  "
              f"{x['folder']}  {os.path.basename(x['transcript'])[:8]}: {x['kind']} loop, {x['count']} times: "
              f"{x['label']}")
        for line in x.get("context") or []:
            print(line)


def cmd_replay(a):
    warn, esc = thresholds()
    paths = a.paths or [os.path.join(os.path.expanduser("~"), ".claude", "projects")]
    shown = [time.time()]

    def progress(n, total):  # on the terminal only, every few seconds, so a long read doesn't look stuck
        if sys.stderr.isatty() and time.time() - shown[0] > 5:
            shown[0] = time.time()
            print(f"loopguard replay: read {n} of {total} transcripts…", file=sys.stderr, flush=True)
    if a.compare:
        res = compare(paths, a.compare, warn, a.escalate or esc, progress=progress, with_context=a.context)
        if a.json:
            print(json.dumps(res, indent=2))
        else:
            print_compare(res, a.compare, warn, a.escalate or esc)
        return
    res = replay(paths, escalate=a.escalate or esc, progress=progress, windows_at=warn)
    if a.json:
        print(json.dumps(res, indent=2))
        return
    print(f"loopguard replay: {res['transcripts']} transcripts, {res['tool_calls']} tool calls")
    print("Notes each threshold would have given (level 1: change approach; level 2: stop and tell the user), and "
          "how the loop behind each first note ended:")
    for w, r in res["by_warn"].items():
        n1 = sum(v for k, v in r["notes"].items() if k.endswith("level 1"))
        n2 = sum(v for k, v in r["notes"].items() if k.endswith("level 2"))
        kinds = ", ".join(f"{k} {v}" for k, v in sorted(r["notes"].items())) or "none"
        oc = r["outcome"]
        print(f"- warn at {w}, escalate at {r['escalate']}{'  (current)' if w == warn else ''}: "
              f"{n1} notes, {n2} escalations ({kinds}); passed on the next try {oc.get('next try', 0)}, "
              f"later {oc.get('later', 0)}, never {oc.get('never passed', 0)}; another session's loop mentioned "
              f"{r['other_sessions']['mention']}, a stop at once {r['other_sessions']['stop at once']}")
    print(f"The same-error rule at warn {warn}, by how many tool calls apart the same error may come back and "
          "still count (first notes and stops in all, and how many of them are the same error):")
    for win, c in res.get("windows", {}).items():
        print(f"- {'with no limit' if win == 'none' else f'within {win}'}{' (current)' if win == str(ERROR_WINDOW) else ''}: "
              f"{c.get('notes', 0)} notes "
              f"({c.get('error notes', 0)} same error), {c.get('stops', 0)} stops ({c.get('error stops', 0)} same error)")
    if a.stops:
        print(f"\nThe stops at warn {warn}, escalate {res['by_warn'].get(warn, {}).get('escalate')}, for you to look at "
              "here (labels masked; folders and dates are your own, so keep them out of anything you share):")
        for x in res["by_warn"].get(warn, {}).get("list", []):
            if x["level"] == 2:
                print(f"- {x['at'] or '?'} {x['folder']} {x['transcript'][:8]}: {x['kind']}, {x['count']} times: "
                      f"{x['label']}")
    if a.list:
        print(f"\nThe notes at warn {warn} (labels masked):")
        for x in res["by_warn"].get(warn, {}).get("list", []):
            print(f"- {x['transcript'][:12]} {x['kind']} level {x['level']} after {x['count']}: {x['label']}"
                  + (f" (another session: {x['other_session']})" if x.get("other_session") else ""))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("hook", help="the PostToolUse / PostToolUseFailure hook (event on stdin)")
    p.set_defaults(fn=cmd_hook)
    p = sub.add_parser("replay", help="count the notes each threshold would have given on past sessions")
    p.add_argument("paths", nargs="*", help="transcripts (.jsonl) or folders of them (default: ~/.claude/projects)")
    p.add_argument("--escalate", type=int, help="escalate threshold to try (default: LOOPGUARD_ESCALATE, or 5)")
    p.add_argument("--list", action="store_true", help="also list each note at the current threshold, masked")
    p.add_argument("--stops", action="store_true",
                   help="also list each stop at the current thresholds, with its date and folder, to look at yourself")
    p.add_argument("--compare", metavar="OLD.py",
                   help="another loopguard.py (an installed or older version): list every note and stop only one "
                        "of the two gives, at the current thresholds")
    p.add_argument("--context", action="store_true",
                   help="with --compare: what happened around each one that differs (the calls, and the words)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_replay)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
