"""Ledger entries from what the plugins already record: agentops' registry, and pr-standards' log of what it held. Both
are only read: nothing of the ledger is ever written to them.

An event becomes the same entry on every computer, since everything in the entry comes from the event itself: importing
it again, or on two computers, adds nothing. Its id is "agentops:" and the event's own. The event's data is kept whole
under "data", so the ledger is also a copy of the record; the fields beside it are what readers use.
"""
import glob
import json
import math
import os
import re
import subprocess
import time

from entries import COMMIT, PLUGINS, REPO, plain, read_stamp, sealed, stamp

# The version of the reading below. Raise it when an event should give different fields: the new reading is then added
# beside the old one, and readers use the newer (entries.chosen).
MAPPING = 1
REF = "refs/conductor/latest"
FROM_REGISTRY = "registry"     # the writer of an imported event: agentops doesn't say which computer recorded it

PLUGIN_OF = {"mutation": "mutation", "redteam": "redteam", "fuzz": "fuzz", "review": "architect", "compare": "architect",
             "loop": "loopguard", "cost": "agentops", "pr": "agentops", "pass": "conductor", "ledger": "conductor"}
COUNTS = ("scored", "caught", "survived", "equivalent", "invalid", "properties", "examples", "failures", "bugs", "pinned",
          "count", "level", "attempts", "agents", "minutes", "raised", "reviews", "findings", "loops", "escalated",
          "cleared", "adopted_followed_up", "adopted_unknown", "days")
CODE = ("bash bat c cc cfg cpp cs css go h hpp htm html ini ino ipynb java jl js json jsx kt lua m md mjs php pl ps1 py "
        "pyi r rb rs rst sh sql svg swift toml ts tsx txt xml yaml yml").split()
# A path inside a repository, as people write one in a sentence: whole, after a space, a quote or a bracket. One that
# starts at / or ~ or climbs out with .. isn't one.
PATH = re.compile(r"""(?:^|(?<=[\s(\[{,;+"'`]))((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:%s))(?=$|[\s)\]},;:+"'`]|\.(?:\s|$))"""
                  % "|".join(CODE))
PULL = re.compile(r"https?://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)(?:[/?#].*)?\Z")
NAMED_PULL = re.compile(r"(?<![\w./-])(?:https?://github\.com/)?([A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9._-]+?)"
                        r"(/pull/| ?#|,? (?:draft )?(?:pull request|PR) #?)(\d+)(?!\w)")
SHORT_PULL = re.compile(r"(?:([^/\s#]+/[^/\s#]+)#|#)?(\d+)\Z")  # a branch such as claude/fix-12 isn't one
# Signs of a path outside any repository, or of an address. Where one ends can't be told: its folders can have spaces,
# brackets and quotes in their names
OUTSIDE = re.compile(r"(?:^|[^\w.-])[/~]|\\|[A-Za-z]:/|[$%]|\.\.|://")
# A path that nothing but a bracket, a quote, a comma or a plus stands before: not one that a space can have cut in two
WHOLE = re.compile(PATH.pattern.replace(r"""(?<=[\s(\[{,;+"'`])""", r"""(?<=[(\[{,;+"'`])|(?<=[,;] )"""))


def parse_repo(url):
    """owner/name from a git remote: GitHub over https or ssh, or a cloud session's local proxy to GitHub
    (http://local_proxy@127.0.0.1:<port>/git/<owner>/<name>). None for anything else. The same rule as agentops'."""
    url = (url or "").strip()
    m = (re.match(r"^(?:https?://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
                  r"([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url)
         or re.match(r"^https?://(?:[^@/]+@)?(?:127\.0\.0\.1|localhost)(?::\d+)?/git/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url))
    return f"{m.group(1)}/{m.group(2)}" if m else None


def git_env():
    """The environment for git on a repository named by its folder: without the variables that name another one. git sets
    them for the hooks it runs, and they win over -C."""
    return {k: v for k, v in dict(os.environ, GIT_TERMINAL_PROMPT="0").items() if k not in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE", "GIT_PREFIX", "GIT_QUARANTINE_PATH", "GIT_CEILING_DIRECTORIES")}


def repo_here(cwd):
    """owner/name of the GitHub repository a folder is in, or None."""
    try:
        r = subprocess.run(["git", "-C", cwd, "remote", "get-url", "origin"], capture_output=True, text=True, timeout=10, env=git_env())
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_repo(r.stdout) if r.returncode == 0 else None


def paths_in(text, sure=False):
    """The files that a piece of text names, in its order. In words, a path outside the repository can look like one
    inside it ("Google Drive/x.md"): with sure, only what can't be part of one, for what may be shared."""
    if sure and (not isinstance(text, str) or OUTSIDE.search(text)):
        return []
    out = []
    for p in (WHOLE if sure else PATH).findall(text if isinstance(text, str) else ""):
        if ".." not in p.split("/") and p not in out:
            out.append(p)
    return out


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and abs(value) < 2 ** 63


def words(value):
    """value when it is text that says something, else None."""
    return value if isinstance(value, str) and value.strip() else None


def id_time(eid):
    """The time an agentops event id starts with (20260102T030405123456-...), or None."""
    m = re.match(r"(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)(\d\d)(\d{6})?(?!\d)", eid)
    return read_stamp("%s-%s-%sT%s:%s:%s.%sZ" % (*m.groups()[:6], m.group(7) or "0")) if m else None


def pull_request(data, kind=""):
    """(owner/name, number) of the pull request an event names, each None when it doesn't say."""
    repo = data.get("repo") if isinstance(data.get("repo"), str) and REPO.match(data["repo"]) else None
    for value in (data.get("url"), data.get("pr"), data.get("number") if kind.startswith("pr.") else None):
        if number(value) and value == int(value) and 0 < value < 2 ** 31:
            return repo, int(value)
        if not isinstance(value, str):
            continue
        m = PULL.match(value.strip()) or SHORT_PULL.match(value.strip())
        if m and len(m.group(2)) < 10 and int(m.group(2)) > 0 and (m.group(1) is None or REPO.match(m.group(1))):
            return m.group(1) or repo, int(m.group(2))
    return repo, None


def pull_request_in(text, session_repo=None):
    """The one pull request a piece of text names in full, or (None, None) when it names none, or more than one. Its
    address, or owner/name#12, names one by itself. "owner/name pull request 12" or "owner/name #12" does only for the
    repository the session worked in: "plugins/architect PR #89" and "the fuzz/mutation PR" look the same."""
    found = {}
    for repo, how, n in NAMED_PULL.findall(text):
        sure = how in ("/pull/", "#") or session_repo and repo.lower() == session_repo.lower()
        if REPO.match(repo) and len(n) < 10 and int(n) > 0 and sure:
            found[(repo.lower(), int(n))] = repo
    if len(found) != 1:
        return None, None
    [((_, n), repo)] = found.items()
    return repo, n


def tally(counts, items, field):
    for item in items:
        value = item.get(field) if isinstance(item, dict) else None
        if isinstance(value, str) and value.strip():
            counts[value.strip()] = counts.get(value.strip(), 0) + 1


def run_folder(kind, data):
    """The lasting folder an event says its run left its files in, as it is written there, or None."""
    if kind == "compare.run" and isinstance(data.get("run"), str) and re.fullmatch(r"\d{4}-\d\d-\d\d-\d+", data["run"]):
        return "architect's comparison " + data["run"]
    for name in ("evidence", "folder", "kept"):
        value = data.get(name)
        if isinstance(value, str) and re.match(r"~?/\S|[A-Za-z]:[\\/]", value.strip()):
            return value.strip()
    return None


def here_on_disk(entry):
    """The folder of this computer that holds the files of an imported entry's run, or None. The same path, or the same
    comparison's name, can stand for another run on another computer: so only when the session that recorded the event
    left its transcript on this one."""
    data, session = entry.get("data"), entry.get("session")
    named = run_folder(entry.get("kind"), data) if isinstance(data, dict) else None
    if not named or not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", session):
        return None
    claude = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    if not glob.glob(os.path.join(glob.escape(claude), "projects", "*", session + ".jsonl")):
        return None
    if entry["kind"] == "compare.run":
        root = os.environ.get("ARCHITECT_COMPARISONS") or os.path.join(claude, "architect", "comparisons")
        named = os.path.join(root, data["run"])
    path = os.path.abspath(os.path.expanduser(named))
    return path if os.path.isdir(path) else None


def event_entry(event, path, session_repo=None):
    """The entry an agentops event gives. path is its file's in the registry; session_repo is the repository its session
    worked in, used only when the event doesn't name one."""
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    kind = event.get("type") if isinstance(event.get("type"), str) and event["type"].strip() else "unknown"
    eid = event.get("id") if isinstance(event.get("id"), str) and event["id"].strip() else path.rsplit("/", 1)[-1][:-len(".json")]
    at = read_stamp(event.get("at")) or id_time(eid)
    plugin = PLUGIN_OF.get(kind.split(".")[0], "agentops")
    if kind.startswith("pr.") and data.get("source") in PLUGINS:
        plugin = data["source"]
    repo, pr = pull_request(data, kind)
    counts = {k: data[k] for k in COUNTS if number(data.get(k))}
    entry = {"id": "agentops:" + eid, "writer": FROM_REGISTRY, "mapping": MAPPING, "plugin": plugin, "kind": kind,
             "at": stamp(at) if at else None, "repo": repo, "pr": pr, "source": "registry: " + path,
             "data": plain(event.get("data"))}
    entry.update({k: words(event.get(k)) for k in ("session", "run")})
    area = data.get("target") or data.get("area") or data.get("technique") or data.get("label")
    if isinstance(area, str) and area.strip():
        entry["area"] = area
        entry["files"] = paths_in(area) if kind.split(".")[0] in ("mutation", "fuzz", "redteam") else []
    if isinstance(data.get("commit"), str) and COMMIT.match(data["commit"].lower()):
        entry["commit"] = data["commit"].lower()
    if kind == "redteam.finding":
        entry.update({k: words(data.get(k)) for k in ("verdict", "severity")})
    elif kind == "review.run":
        found = data.get("findings") if isinstance(data.get("findings"), list) else []
        counts["findings"] = len(found)
        tally(counts, found, "severity")
        tally(counts, found, "verdict")
        if isinstance(data.get("focus"), str):
            entry["area"] = data["focus"]
            if pr is None:  # a review says what it looked at in words
                named, n = pull_request_in(data["focus"], repo or session_repo)
                if n and (repo is None or repo.lower() == named.lower()):
                    entry.update(repo=named, pr=n)
    elif kind == "review.exclude":  # that review was a test: it says so by voiding it
        if isinstance(data.get("review"), str) and data["review"].strip():
            entry.update(corrects="agentops:" + data["review"], void=True, note=words(data.get("reason")))
    elif kind == "compare.run" and isinstance(data.get("differences"), list):
        counts["differences"] = len(data["differences"])
    elif kind == "cost.run" and number(data.get("usd")) and data["usd"] >= 0:
        entry["cost_usd"] = data["usd"]
    named = run_folder(kind, data)
    entry["evidence"] = {"none": f"the event names {named}, which isn't copied here" if named else "the event names no folder"}
    if isinstance(data.get("corrects"), str) and data["corrects"].strip():
        entry["corrects"] = "agentops:" + data["corrects"]
    if not entry.get("repo") and session_repo:
        entry["repo"] = session_repo
    return sealed(dict(entry, counts=counts))


# ---------------------------------------------------------------- the registry's files

class NoRegistry(Exception):
    """The registry can't be read now."""


class Folder:
    """The registry as it is in a clone's files."""

    def __init__(self, reg):
        self.reg = reg

    def names(self, top):
        out, unread = [], []
        for folder, _, files in os.walk(os.path.join(self.reg, top), onerror=unread.append):
            rel = os.path.relpath(folder, self.reg).replace(os.sep, "/")
            out += [f"{rel}/{f}" for f in files if f.endswith(".json")]
        if any(not isinstance(e, FileNotFoundError) for e in unread):  # a folder that can't be listed isn't an empty one
            raise NoRegistry(f"{unread[0].filename} can't be listed: {unread[0].strerror}")
        return sorted(out)

    def read(self, names):
        for n in names:
            try:
                with open(os.path.join(self.reg, *n.split("/")), "rb") as f:
                    yield n, f.read()
            except OSError:
                yield n, None


class Commit:
    """The registry as it is in a commit, such as the last one fetched from GitHub."""

    def __init__(self, reg, ref):
        self.reg, self.ref = reg, ref

    def git(self, *args, **kw):
        r = subprocess.run(["git", "-C", self.reg, *args], capture_output=True, timeout=60, env=git_env(), **kw)
        if r.returncode:
            raise OSError(r.stderr.decode("utf-8", "replace").strip()[:200] or f"git {args[0]} failed")
        return r.stdout

    def names(self, top):
        out = self.git("ls-tree", "-r", "-z", "--name-only", self.ref, "--", top + "/").decode("utf-8", "replace")
        return sorted(n for n in out.split("\0") if n.endswith(".json"))

    def read(self, names):
        names = [n for n in names if "\n" not in n]
        if not names:
            return
        data = self.git("cat-file", "--batch", input="".join(f"{self.ref}:{n}\n" for n in names).encode())
        pos = 0
        for n in names:
            end = data.index(b"\n", pos)
            head = data[pos:end].rsplit(b" ", 2)
            pos = end + 1
            if len(head) == 3 and head[1] == b"blob" and head[2].isdigit():
                size = int(head[2])
                yield n, data[pos:pos + size]
                pos += size + 1
            else:
                yield n, None


def registry_path():
    """The registry's clone, as agentops finds it; None when there is none. A cloud session works in agentops' own clone
    of the configured registry, once agentops has made it. Raises NoRegistry when one is configured and isn't there."""
    def there(p):
        if not os.path.isdir(p):
            raise NoRegistry(f"{p} isn't there now")
        return p
    p = os.environ.get("AGENTOPS_REGISTRY")
    if p:
        return there(p)
    ahome = os.environ.get("AGENTOPS_HOME") or os.path.join(os.path.expanduser("~"), ".agentops")
    try:
        with open(os.path.join(ahome, "config.json"), encoding="utf-8") as f:
            p = json.load(f).get("registry")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError) as e:
        raise NoRegistry(f"agentops' config can't be read ({type(e).__name__})") from None
    clone = os.path.join(ahome, "registry")
    if os.environ.get("CLAUDE_CODE_REMOTE") and os.path.isdir(os.path.join(clone, ".git")):
        return clone
    return there(p) if isinstance(p, str) and p else None


def from_clone(reg, wait=10):
    """What the registry's clone on this computer gives. While agentops rebases it, files that aren't on GitHub yet are
    gone from it for a moment: then it is read again."""
    def rebasing():
        return any(os.path.isdir(os.path.join(reg, ".git", d)) for d in ("rebase-merge", "rebase-apply"))

    def head():
        return subprocess.run(["git", "-C", reg, "rev-parse", "HEAD"], capture_output=True, text=True, env=git_env()).stdout

    end = time.monotonic() + wait
    while True:
        before, busy = head(), rebasing()
        if not busy:
            found = registry_entries(Folder(reg))
            if not rebasing() and head() == before:
                return found
        if time.monotonic() >= end:
            raise NoRegistry("agentops has been rebasing its clone all the while")
        time.sleep(0.1)


def from_github(reg, wait=60):
    """What GitHub has now. agentops brings the clone up to date only as a session starts, and one clone was once found
    1,439 commits behind. The fetch goes to a ref of this plugin's own (refs/conductor/latest), as loopguard's does, and
    touches nothing agentops works with. It only reads: nothing is ever pushed."""
    try:
        if not subprocess.run(["git", "-C", reg, "remote"], capture_output=True, text=True, timeout=10, env=git_env()).stdout.strip():
            return [], []  # a registry that is on this computer only
        r = subprocess.run(["git", "-C", reg, "fetch", "-q", "--no-write-fetch-head", "origin", "+HEAD:" + REF],
                           capture_output=True, text=True, timeout=wait, env=git_env())
        if r.returncode:
            raise NoRegistry("GitHub: " + (r.stderr.strip().splitlines() or ["git fetch failed"])[-1][:200])
        return registry_entries(Commit(reg, REF))
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        raise NoRegistry(f"GitHub: {type(e).__name__}: {e}") from None


def load(raw):
    """The JSON object in a file's bytes, or None."""
    try:
        value = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def registry_entries(tree):
    """(the entries a registry gives, the files that can't be read as events). tree is a Folder or a Commit."""
    out, unread, events = [], [], []
    for name, raw in tree.read(tree.names("events")):
        event = load(raw)
        if event is None:
            unread.append(name)
        else:
            events.append((name, event))
    # an event that names no repository takes its session's, from the session's trace
    homeless = {e["session"] for _, e in events if isinstance(e.get("session"), str)
                and not (isinstance(e.get("data"), dict) and pull_request(e["data"])[0])}
    repos = {}
    if homeless:
        for name, raw in tree.read([n for n in tree.names("traces") if n.rsplit("/", 1)[-1][:-5] in homeless]):
            project = (load(raw) or {}).get("project")
            repo = project.get("repo") if isinstance(project, dict) else None
            if isinstance(repo, str) and REPO.match(repo):
                repos[name.rsplit("/", 1)[-1][:-5]] = repo
    for name, event in events:
        try:
            session = event.get("session") if isinstance(event.get("session"), str) else None
            out.append(event_entry(event, name, repos.get(session)))
        except (ValueError, RecursionError):
            unread.append(name)
    return out, unread


# ---------------------------------------------------------------- pr-standards' log

HOLDS = (  # what pr_check.py writes when it holds a call; the time is the computer's own, without a zone
    (re.compile(r"(\S+) (\S+): held for a private name\Z"), "a private name"),
    (re.compile(r"(\S+) (\S+)-other-repo-\S+: held a pull request to (\S+) from a session in (\S+)\Z"), "another repository"),
)


def log_entries(path, writer):
    """The holds pr-standards' hook.log records: a private name, and a pull request to another repository than the
    session's. (A description that lacks a heading is held without a line in the log, so those aren't here.)"""
    import datetime as dt
    import hashlib
    try:
        with open(path, "rb") as f:
            lines = f.read().decode("utf-8", "replace").split("\n")
    except FileNotFoundError:
        return []
    out, seen = [], {}
    for line in lines:
        line = line.rstrip("\r")
        for rx, what in HOLDS:
            m = rx.match(line)
            if not m:
                continue
            try:
                at = stamp(dt.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").astimezone(dt.timezone.utc))
            except (ValueError, OverflowError, OSError):
                break
            seen[line] = seen.get(line, 0) + 1  # the same line twice is two holds in one second
            digest = hashlib.sha256(f"{line}\n{seen[line]}".encode()).hexdigest()[:20]
            repo = m.group(4) if len(m.groups()) > 3 and REPO.match(m.group(4)) else None
            out.append(sealed({"id": "pr-standards:" + digest, "at": at, "writer": writer, "mapping": MAPPING,
                               "plugin": "pr-standards", "kind": "hold", "verdict": "held", "area": what,
                               "session": m.group(2), "repo": repo, "source": "pr-standards' hook.log",
                               "evidence": {"none": "a hold leaves only its line in the log"}}))
            break
    return out
