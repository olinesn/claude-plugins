#!/usr/bin/env python3
"""agentops: an agent registry, object store, traces, metrics and workflow runner, kept in a git repository.

Data lives in a registry repository (a private git repo), laid out as:
  objects/<aa>/<sha256 rest>              content-addressed blobs: definitions, trace digests, step outputs
  refs/<kind>/<name>/<version>.json        a name@version -> an object, immutable once published
  traces/<yyyy>/<mm>/<id>.json             one summary per session (or workflow step); its digest in objects/
  events/<yyyy>/<mm>/<id>.json             outcomes tools record (a mutation score, a red-team verdict, a PR)
  runs/<yyyy>/<mm>/<run-id>.json           workflow runs: each step, its items, their traces

Commands (`agentops <command> -h` for each):
  init       clone (or start) the registry repo and write ~/.agentops/config.json
  put/get    store a file as an object / print an object
  publish    record every agent, skill, workflow and policy of a plugins repo as name@version
  ls/show/diff   browse the registry
  trace      summarise a session transcript into a trace (redacted digest + numbers)
  hook       entry point for Claude Code hooks (Stop, SessionEnd): trace, and sync at the end
  event      record an outcome
  sync       commit and push the registry repo
  metrics    report from traces, events and runs
  cost       what sessions and agents cost at API list prices: over a period, or one session now
  budget     a spending limit for one run in this session: past it, no new agent starts
  run        run a workflow from the registry
  policy     show or set which repos' sessions are traced (agentops.json, in the registry)
  prune      remove traces of sessions the policy no longer traces
  doctor     check this machine's setup: registry, remote, plugins, hooks
  fresh-check  check what a fresh session's architect reviews left in the registry (skills/fresh-check)
"""
import argparse, concurrent.futures as cf, datetime as dt, glob, hashlib, json, os, re, shlex
import shutil, statistics, subprocess, sys, time, uuid
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import costs  # noqa: E402  (beside this script)
try:
    import fcntl  # macOS, Linux
except ImportError:  # Windows
    fcntl = None
    import msvcrt

HOME = os.environ.get("AGENTOPS_HOME", os.path.expanduser("~/.agentops"))
CONFIG = os.path.join(HOME, "config.json")
KINDS = ("agent", "skill", "workflow", "policy")


# ---------------------------------------------------------------- basics

def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t=None):
    return (t or now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def config():
    try:
        with open(CONFIG) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def registry_path(required=True):
    p = os.environ.get("AGENTOPS_REGISTRY") or config().get("registry")
    if p and os.environ.get("CLAUDE_CODE_REMOTE") and not os.environ.get("AGENTOPS_REGISTRY"):
        p = private_clone(p)
    if required and (not p or not os.path.isdir(p)):
        sys.exit("no registry: run `agentops init --remote <git url>` first")
    return p


# Making the private clone must finish inside the hooks' own time limits (hooks.json: SessionStart 15 s, Stop 60 s),
# or the hook is killed part-way. A depth-1 clone holds only the current files, so it stays small as history grows.
CLONE_TIMEOUT = 10


def hook_log(msg):
    try:
        os.makedirs(HOME, exist_ok=True)
        with open(os.path.join(HOME, "hook.log"), "a") as f:
            f.write(f"{iso()} {msg}\n")
    except OSError:
        pass


def private_clone(checkout):
    """In a cloud session, the registry the config names is often a checkout the session itself works in, and the
    environment's Stop check flags every change in that checkout (uncommitted, untracked or unpushed). agentops
    writes a trace there at each Stop, so it raced that check every turn and set off a false alarm. And a session the
    app starts has that checkout on a branch of its own, so traces committed there were pushed to that branch, not
    to main. Work in a clone of our own instead, of the remote's default branch, made once; the checkout stays as it
    was. The clone is made in a temporary folder and renamed into place, so a hook killed part-way never leaves a
    broken clone. Falls back to the checkout, with a line in hook.log, if the clone can't be made."""
    clone = os.path.join(HOME, "registry")
    if os.path.realpath(checkout) == os.path.realpath(clone) or os.path.isdir(os.path.join(clone, ".git")):
        return clone
    for old in glob.glob(clone + ".tmp-*"):  # left by a hook that was killed: older than any live attempt
        try:
            if time.time() - os.path.getmtime(old) > 6 * CLONE_TIMEOUT:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    r = subprocess.run(["git", "-C", checkout, "remote", "get-url", "origin"], capture_output=True, text=True)
    url = r.stdout.strip() if r.returncode == 0 else ""
    if not url:
        hook_log(f"private clone: {checkout} has no remote; using it as the registry")
        return checkout
    tmp = f"{clone}.tmp-{os.getpid()}"
    try:
        r = subprocess.run(["git", "clone", "-q", "--depth", "1", url, tmp], capture_output=True, text=True,
                           timeout=CLONE_TIMEOUT)
        why = "" if r.returncode == 0 else (r.stderr.strip().splitlines() or ["git clone failed"])[-1][:200]
    except subprocess.TimeoutExpired:
        why = f"git clone took over {CLONE_TIMEOUT} s"
    if not why:
        try:
            os.rename(tmp, clone)
            return clone
        except OSError as e:
            why = f"could not move the clone into place: {e}"
    shutil.rmtree(tmp, ignore_errors=True)
    if os.path.isdir(os.path.join(clone, ".git")):  # another hook made it meanwhile
        return clone
    hook_log(f"private clone failed ({why}); using {checkout} as the registry this time")
    return checkout


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def git(reg, *args, check=True):
    return subprocess.run(["git", "-C", reg, *args], capture_output=True, text=True, check=check)


# ---------------------------------------------------------------- object store

def put_bytes(reg, data):
    """Store bytes; returns their sha256. Objects never change: one already there is left as it is."""
    digest = hashlib.sha256(data).hexdigest()
    path = os.path.join(reg, "objects", digest[:2], digest[2:])
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    return digest


def get_bytes(reg, digest):
    path = os.path.join(reg, "objects", digest[:2], digest[2:])
    with open(path, "rb") as f:
        data = f.read()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"object {digest} is corrupt")
    return data


def put_tree(reg, root, files):
    """A directory as an object: a manifest of path -> object, itself stored. Returns the manifest's digest."""
    manifest = {"type": "tree", "files": {}}
    for rel in sorted(files):
        with open(os.path.join(root, rel), "rb") as f:
            manifest["files"][rel] = put_bytes(reg, f.read())
    return put_bytes(reg, json.dumps(manifest, sort_keys=True, indent=1).encode())


# ---------------------------------------------------------------- registry

def safe(part):
    # one path component, whatever the name holds: no "/" or ".." can lead out of the registry
    from urllib.parse import quote
    q = quote(part, safe="@+-_.,=")
    return "%2E" + q[1:] if q.startswith(".") else q


def ref_path(reg, kind, name, version):
    return os.path.join(reg, "refs", kind, safe(name), safe(version) + ".json")


def publish_ref(reg, kind, name, version, digest, source):
    """name@version -> digest. Immutable: the same version with other content is refused (bump the version)."""
    path = ref_path(reg, kind, name, version)
    old = read_json(path)
    if old:
        if old["object"] == digest:
            return "unchanged"
        return "conflict"
    write_json(path, {"kind": kind, "name": name, "version": version, "object": digest,
                      "source": source, "published": iso()})
    return "new"


def refs(reg, kind=None):
    out = []
    for path in glob.glob(os.path.join(reg, "refs", kind or "*", "**", "*.json"), recursive=True):
        r = read_json(path)
        if r:
            out.append(r)
    return sorted(out, key=lambda r: (r["kind"], r["name"], version_key(r["version"])))


def version_key(v):
    return [int(x) if x.isdigit() else x for x in re.split(r"[.\-]", v)]


def resolve(reg, spec, kind=None):
    """'name' (newest version) or 'name@version' -> its ref."""
    name, _, version = spec.partition("@")
    cands = [r for r in refs(reg, kind) if r["name"] == name and (not version or r["version"] == version)]
    if not cands:
        sys.exit(f"not in the registry: {spec}")
    return cands[-1]


def frontmatter(text):
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        k, sep, v = line.partition(":")
        if sep and not line.startswith(" "):
            meta[k.strip()] = v.strip()
    return meta, m.group(2)


def unreleased(src):
    """Why src isn't what was released (uncommitted changes, or not its default branch's tip), or None.
    A version published from a work in progress would no longer match what the version means once released."""
    def g(*args):
        r = subprocess.run(["git", "-C", src, *args], capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None
    if g("rev-parse", "--git-dir") is None:
        return None
    if g("status", "--porcelain"):
        return "it has uncommitted changes"
    if not g("remote"):
        return None
    default = g("symbolic-ref", "--short", "refs/remotes/origin/HEAD") or "origin/main"
    tip, head = g("rev-parse", default), g("rev-parse", "HEAD")
    if tip and head != tip:
        return f"HEAD is not {default} (a branch or an unpushed commit)"
    return None


def cmd_publish(a):
    reg = registry_path()
    src = os.path.abspath(a.repo)
    why = unreleased(src)
    if why and not a.allow_unreleased:
        sys.exit(f"not publishing {src}: {why}. Publish what was merged, or pass --allow-unreleased.")
    remote = subprocess.run(["git", "-C", src, "remote", "get-url", "origin"], capture_output=True, text=True).stdout.strip()
    commit = subprocess.run(["git", "-C", src, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    source = {"repo": parse_repo(remote) or os.path.basename(src), "commit": commit or None}
    results = Counter()
    conflicts = []

    def pub(kind, name, version, digest, path):
        r = publish_ref(reg, kind, name, version, digest, dict(source, path=os.path.relpath(path, src)))
        results[r] += 1
        if r == "conflict":
            conflicts.append(f"{kind} {name}@{version}")
        elif r == "new" or a.verbose:
            print(f"  {r:9} {kind:8} {name}@{version}")

    for pj in sorted(glob.glob(os.path.join(src, "plugins", "*", ".claude-plugin", "plugin.json"))):
        proot = os.path.dirname(os.path.dirname(pj))
        meta = read_json(pj)
        plugin, version = meta["name"], meta.get("version", "0.0.0")
        for f in sorted(glob.glob(os.path.join(proot, "agents", "*.md"))):
            data = open(f, "rb").read()
            name = frontmatter(data.decode())[0].get("name") or os.path.basename(f)[:-3]
            pub("agent", f"{plugin}:{name}", version, put_bytes(reg, data), f)
        for d in sorted(glob.glob(os.path.join(proot, "skills", "*"))):
            if not os.path.isfile(os.path.join(d, "SKILL.md")):
                continue
            files = [os.path.relpath(os.path.join(r, n), d) for r, _, ns in os.walk(d) for n in ns
                     if "__pycache__" not in r and not n.endswith(".pyc")]
            pub("skill", f"{plugin}:{os.path.basename(d)}", version, put_tree(reg, d, files), d)
        for f in sorted(glob.glob(os.path.join(proot, "workflows", "*.json"))):
            data = open(f, "rb").read()
            wf = json.loads(data)
            pub("workflow", f"{plugin}:{wf.get('name') or os.path.basename(f)[:-5]}", version, put_bytes(reg, data), f)
    # policies: the repo's CLAUDE.md files; unversioned, so named by their content
    for f in sorted(glob.glob(os.path.join(src, "**", "CLAUDE.md"), recursive=True)):
        if "/." in os.path.relpath(f, src):
            continue
        data = open(f, "rb").read()
        digest = put_bytes(reg, data)
        rel = os.path.relpath(f, src)
        pub("policy", f"{source['repo']}/{rel}", "sha-" + digest[:12], digest, f)
    print("published: " + ", ".join(f"{v} {k}" for k, v in results.items()))
    if conflicts:
        print("REFUSED (same version, different content; bump the plugin's version):\n  " + "\n  ".join(conflicts))
        sys.exit(1)


def cmd_ls(a):
    reg = registry_path()
    rows = refs(reg, a.kind)
    if not a.all:
        newest = {}
        for r in rows:
            newest[(r["kind"], r["name"])] = r
        rows = list(newest.values())
    for r in rows:
        print(f"{r['kind']:8} {r['name']}@{r['version']}  {r['object'][:12]}  {r['published']}")


def object_text(reg, digest):
    data = get_bytes(reg, digest)
    try:
        obj = json.loads(data)
        if isinstance(obj, dict) and obj.get("type") == "tree":
            return "\n".join(f"=== {p}\n{get_bytes(reg, d).decode(errors='replace')}" for p, d in obj["files"].items())
    except (json.JSONDecodeError, UnicodeDecodeError):
        pass
    return data.decode(errors="replace")


def cmd_show(a):
    reg = registry_path()
    r = resolve(reg, a.spec)
    print(json.dumps(r, indent=2))
    if not a.meta:
        print(object_text(reg, r["object"]))


def cmd_diff(a):
    import difflib
    reg = registry_path()
    x, y = resolve(reg, a.a), resolve(reg, a.b)
    sys.stdout.writelines(difflib.unified_diff(object_text(reg, x["object"]).splitlines(True),
                                               object_text(reg, y["object"]).splitlines(True),
                                               f"{x['name']}@{x['version']}", f"{y['name']}@{y['version']}"))


def cmd_put(a):
    print(put_bytes(registry_path(), open(a.file, "rb").read()))


def cmd_get(a):
    sys.stdout.write(object_text(registry_path(), a.digest))


# ---------------------------------------------------------------- traces

REDACT = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED private key]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED github token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED github token]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"), "[REDACTED anthropic key]"),
    (re.compile(r"\bsk-[A-Za-z0-9]{32,}"), "[REDACTED api key]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED aws key]"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"), "[REDACTED slack token]"),
    (re.compile(r"(?i)(authorization:\s*(?:bearer|token|basic)\s+)[A-Za-z0-9._~+/=\-]{12,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b((?:password|passwd|secret|token|api[_-]?key|access[_-]?key)\s*[=:]\s*)['\"]?[^\s'\"]{8,}"),
     r"\1[REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"), "[email]"),
]
REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
# Turns the harness writes as user messages: a background task finished, another agent reported back. Not the person.
EVENT_STARTS = ("<task-notification>", "<agent-message", "Another Claude session sent a message",
                "[SYSTEM NOTIFICATION", "<local-command-caveat>")


def is_event(text):
    return text.lstrip().startswith(EVENT_STARTS) or "[SYSTEM NOTIFICATION - NOT USER INPUT]" in text[:300]


def redact(text):
    n = 0
    for rx, rep in REDACT:
        text, k = rx.subn(rep, text)
        n += k
    return text, n


def find_transcript(session_id):
    hits = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session_id}.jsonl"))
    return max(hits, key=os.path.getmtime) if hits else None


def model_effort(path):
    """{(model, effort, per-turn effort): replies} for one transcript: what each reply actually ran on."""
    out = Counter()
    with open(path, errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("type") == "assistant":
                out[((e.get("message") or {}).get("model") or "?", e.get("effort") or "?",
                     e.get("perTurnEffort") or "?")] += 1
    return out


def ran_on(path):
    """[[model, effort, replies], ...] for one transcript, most replies first: what a subagent actually ran on (its
    meta file only says what it was asked to run on). Kept in each trace, so a check needs no transcript."""
    pairs = Counter()
    for (m, e, _), n in model_effort(path).items():
        pairs[(m, e)] += n
    return [[m, e, n] for (m, e), n in pairs.most_common()]


def cmd_effort(a):
    """Which model and effort a session's replies (and its subagents') actually ran on, from its transcript: to
    check that a setting chosen in the app reached the session."""
    sid = a.session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    path = a.transcript or (sid and find_transcript(sid))
    if not path or not os.path.exists(path):
        sys.exit("no transcript: pass a session id, --transcript, or run inside a session")

    def show(label, counts):
        print(label)
        for (model, effort, turn), n in counts.most_common():
            print(f"  {model}  effort {effort}  per-turn {turn}  ({n} replies)")
        if not counts:
            print("  (no replies)")
    show(f"session {os.path.basename(path)[:-len('.jsonl')]}", model_effort(path))
    for sf in sorted(glob.glob(os.path.join(path[:-len(".jsonl")], "subagents", "*.jsonl"))):
        try:
            meta = json.load(open(sf[:-len(".jsonl")] + ".meta.json"))
        except (OSError, ValueError):
            meta = {}
        show(f"subagent {meta.get('agentType', '?')}: {meta.get('description', os.path.basename(sf))}",
             model_effort(sf))


def clip(s, n):
    s = s.strip()
    return s if len(s) <= n else s[:n] + f" …[+{len(s) - n}]"


def read_events(path):
    out = []
    with open(path, errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(e, dict):  # a damaged line can hold another shape
                out.append(e)
    return out


def summarize(path, result_chars=400):
    """(numbers, digest text) for one transcript file."""
    ev = read_events(path)
    lines, tools, errors, models = [], Counter(), 0, Counter()
    tok = Counter()
    skills, agents, replies, stamps, turns = [], [], {}, [], 0
    briefed = False
    for e in ev:
        queued = e.get("type") == "attachment" and (e.get("attachment") or {}).get("type") == "queued_command"
        briefed = briefed or e.get("type") in ("user", "assistant")
        # a subagent's transcript starts with the user's earlier messages, with the times they were first sent at,
        # often long before it started: its time starts at its brief
        if e.get("timestamp") and (briefed or not (queued and e.get("isSidechain"))):
            stamps.append(e["timestamp"])
        if queued:
            # typed while a turn ran: kept as an attachment, and often a change of scope
            att = e["attachment"]
            text = REMINDER.sub("", str(att.get("prompt") or "")).strip()
            if (att.get("origin") or {}).get("kind") == "human":
                turns += 1
                lines.append(f"USER (sent while a turn ran): {clip(text, 3000)}")
            elif text:
                lines.append(f"EVENT: {clip(text, 300)}")
            continue
        if e.get("type") not in ("user", "assistant"):
            continue
        msg = e.get("message", {})
        if e["type"] == "assistant":
            if msg.get("model"):
                models[msg["model"]] += 1
            u = msg.get("usage") or {}
            # each streamed piece of one message repeats its usage, which can grow while it is written: count a
            # message id once, at each count's largest
            seen = replies.setdefault(msg.get("id") or e.get("uuid"), Counter())
            for key, field in (("input", "input_tokens"), ("output", "output_tokens"),
                               ("cache_read", "cache_read_input_tokens"), ("cache_write", "cache_creation_input_tokens")):
                seen[key] = max(seen[key], costs.count(u.get(field)))
        content = msg.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
        for b in blocks:
            t = b.get("type")
            if t == "text":
                txt = REMINDER.sub("", b.get("text", "")).strip()
                if txt:
                    who = "AGENT" if e["type"] == "assistant" else "EVENT" if is_event(txt) else "USER"
                    turns += who == "USER" and not e.get("isMeta")
                    lines.append(f"{who}: {clip(txt, {'USER': 3000, 'AGENT': 1500, 'EVENT': 300}[who])}")
            elif t == "tool_use":
                name, inp = b.get("name", "?"), b.get("input") or {}
                tools[name] += 1
                if name == "Skill":
                    skills.append(inp.get("skill", "?"))
                if name == "Agent":
                    agents.append(inp.get("subagent_type") or "general-purpose")
                brief = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("skill") \
                    or inp.get("description") or json.dumps(inp)[:300]
                lines.append(f"CALL {name}: {clip(str(brief), 600)}")
            elif t == "tool_result":
                c = b.get("content")
                c = c if isinstance(c, str) else "\n".join(x.get("text", "") for x in (c or []) if isinstance(x, dict))
                errors += bool(b.get("is_error"))
                lines.append(f"RESULT{'[ERROR]' if b.get('is_error') else ''}: {clip(c, result_chars)}")
    for seen in replies.values():
        for key, n in seen.items():
            tok[key] += n
    days, unpriced = costs.cost_days(path)
    first, last = (min(stamps), max(stamps)) if stamps else (None, None)
    wall = None
    if first:
        f = dt.datetime.fromisoformat(first.replace("Z", "+00:00"))
        l = dt.datetime.fromisoformat(last.replace("Z", "+00:00"))
        wall = round((l - f).total_seconds(), 1)
    nums = {"started": first, "ended": last, "wall_s": wall, "user_turns": turns, "models": dict(models),
            "tokens": dict(tok), "tools": dict(tools), "tool_errors": errors, "skills": skills,
            "agents": agents, "steps": len(lines), "cost_usd": round(sum(days.values()), 4),
            "cost_days": {day: round(d, 4) for day, d in days.items()}}
    if unpriced:
        nums["unpriced"] = sorted(unpriced)  # models with no price in costs.py: their part isn't in cost_usd
    return nums, "\n".join(f"[{i}] {s}" for i, s in enumerate(lines, 1)) + "\n"


POLICY = "agentops.json" # in the registry: rules every machine follows


def policy(reg):
    return read_json(os.path.join(reg, POLICY), {}) or {}


def parse_repo(url):
    """owner/name from a git remote: GitHub over https or ssh, or a cloud session's local proxy to GitHub
    (http://local_proxy@127.0.0.1:<port>/git/<owner>/<name>). None for anything else. The same rule as loopguard's
    parse_repo, so both name a cloud session's repo the same way in the registry."""
    url = (url or "").strip()
    m = (re.match(r"^(?:https?://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
                  r"([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url)
         or re.match(r"^https?://(?:[^@/]+@)?(?:127\.0\.0\.1|localhost)(?::\d+)?/git/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$",
                     url))
    return f"{m.group(1)}/{m.group(2)}" if m else None


def github_repo(cwd):
    """owner/name of the GitHub repo cwd is in, or None (no repo, or another host). A cloud session's remote is a
    local proxy to GitHub: matching github.com alone made every cloud session "outside a GitHub repo", so a
    trace_repos policy that doesn't list "none" left every one of them untraced."""
    r = subprocess.run(["git", "-C", cwd, "remote", "get-url", "origin"], capture_output=True, text=True)
    return parse_repo(r.stdout) if r.returncode == 0 else None


def traced(reg, repo):
    """Whether the registry's policy traces sessions in repo ("owner/name", or None outside one). Patterns as in a
    shell ("olinesn/*"); "none" stands for sessions outside a GitHub repo. With no trace_repos, everything is."""
    import fnmatch
    allowed = policy(reg).get("trace_repos")
    if allowed is None:
        return True
    return any(p == "none" if repo is None else fnmatch.fnmatchcase(repo, p) for p in allowed)


def git_info(cwd):
    def g(*args):
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None
    repo = parse_repo(g("remote", "get-url", "origin"))
    return {"repo": repo or (os.path.basename(cwd) if cwd else None),
            "branch": g("rev-parse", "--abbrev-ref", "HEAD"), "commit": g("rev-parse", "HEAD")}


def synced_plugins():
    """{name: version} of the plugins synced from the claude.ai account, which installed_plugins.json doesn't list.
    Each bucket's manifest.json names what it syncs; its "version" is claude.ai's own count ("0001"), so the version
    comes from the synced copy's plugin.json. That copy's folder is the plugin's name, or name~g<generation> once
    claude.ai has synced it again (fuzz~g2, seen on 23 December 2026)."""
    out, stamp = {}, {}
    for path in glob.glob(os.path.expanduser("~/.claude/plugins/synced/*/manifest.json")):
        m = read_json(path, {}) or {}
        for p in m.get("plugins") or []:
            name = p.get("name")
            if not name:
                continue
            folder = os.path.join(os.path.dirname(path), f"{name}~g{p.get('generation')}")
            if not os.path.isdir(folder):
                folder = os.path.join(os.path.dirname(path), name)
            own = read_json(os.path.join(folder, ".claude-plugin", "plugin.json"), {}) or {}
            when = m.get("lastUpdated") or 0
            if own.get("version") and when >= stamp.get(name, 0):
                out[name], stamp[name] = own["version"], when
    return out


def installed_plugins():
    """{"name@marketplace": version}; a synced plugin is "name@synced", unless an installed copy of that name takes
    its place."""
    d = read_json(os.path.expanduser("~/.claude/plugins/installed_plugins.json"), {}) or {}
    out = {}
    for key, installs in (d.get("plugins") or {}).items():
        if installs:
            out[key] = installs[0].get("version")
    installed = {k.partition("@")[0] for k in out}
    out.update({f"{n}@synced": v for n, v in synced_plugins().items() if n not in installed})
    return out


def build_trace(reg, transcript, session_id=None, cwd=None):
    nums, digest = summarize(transcript)
    digest, redactions = redact(digest)
    sid = session_id or os.path.basename(transcript)[:-len(".jsonl")]
    subs = []
    # a session whose working folder changed has a folder per project: gather its subagents from all of them
    found = {}
    for d in [transcript[:-len(".jsonl")]] + glob.glob(os.path.expanduser(f"~/.claude/projects/*/{sid}")):
        for sf in glob.glob(os.path.join(d, "subagents", "*.jsonl")):
            found.setdefault(os.path.basename(sf), sf)
    for sf in sorted(found.values()):
        meta = read_json(sf[:-len(".jsonl")] + ".meta.json", {}) or {}
        sn, _ = summarize(sf)
        subs.append({"agent_type": meta.get("agentType", "?"), "description": meta.get("description"),
                     "model": meta.get("model"), "effort": meta.get("effort"), "ran_on": ran_on(sf),
                     "wall_s": sn["wall_s"], "tokens": sn["tokens"], "cost_usd": sn["cost_usd"],
                     "cost_days": sn["cost_days"],
                     "tool_calls": sum(sn["tools"].values()), "tool_errors": sn["tool_errors"]})
    trace = {"id": sid, "kind": "step" if os.environ.get("AGENTOPS_RUN_ID") else "session",
             "run": os.environ.get("AGENTOPS_RUN_ID"), "step": os.environ.get("AGENTOPS_STEP"),
             "item": os.environ.get("AGENTOPS_ITEM"), "project": git_info(cwd) if cwd else None,
             "host": "cloud" if os.environ.get("CLAUDE_CODE_REMOTE") else "local",
             "plugins": installed_plugins(), "subagents": subs, "redactions": redactions,
             "digest": put_bytes(reg, digest.encode()), "digest_chars": len(digest), "updated": iso(), **nums}
    month = (nums["started"] or iso())[:7].replace("-", "/")
    tpath = os.path.join(reg, "traces", month, sid + ".json")
    old = (read_json(tpath) or {}).get("digest")
    write_json(tpath, trace)
    if old and old != trace["digest"]:
        # a digest is this session's alone: once replaced, nothing points at it (git history keeps it)
        try:
            os.remove(os.path.join(reg, "objects", old[:2], old[2:]))
        except FileNotFoundError:
            pass
    return trace


def cmd_trace(a):
    reg = registry_path()
    path = a.transcript or find_transcript(a.session or os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
    if not path:
        sys.exit("no transcript found; pass --transcript")
    cwd = a.cwd or os.getcwd()
    if not traced(reg, github_repo(cwd)):
        print(f"note: {github_repo(cwd) or 'a session outside a GitHub repo'} isn't in the registry's trace_repos "
              f"({policy(reg).get('trace_repos')}); tracing it because you asked", file=sys.stderr)
    t = build_trace(reg, path, a.session, cwd)
    print(json.dumps({k: t[k] for k in ("id", "wall_s", "tokens", "tool_errors", "redactions", "digest")}, indent=1))


# ---------------------------------------------------------------- sync

class Lock:
    def __init__(self, reg, name="lock"):
        self.path = os.path.join(HOME, name)
        os.makedirs(HOME, exist_ok=True)

    def __enter__(self):
        if fcntl:
            self.f = open(self.path, "w")
            fcntl.flock(self.f, fcntl.LOCK_EX)
        else:  # Windows: lock the file's first byte (without truncating it under another holder's lock);
            self.f = open(self.path, "a")  # LK_LOCK gives up after 10 s, so wait on, as flock does
            while True:
                self.f.seek(0)
                try:
                    msvcrt.locking(self.f.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    pass
        return self

    def __exit__(self, *exc):
        if fcntl:
            fcntl.flock(self.f, fcntl.LOCK_UN)
        else:
            self.f.seek(0)
            msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
        self.f.close()


DATA = ("traces/", "objects/", "events/", "runs/")


def rebase(reg, branch):
    """Rebase this clone's commits onto origin/<branch>. Data files settle themselves: one deleted upstream (a prune,
    or a digest a newer trace replaced) stays deleted; otherwise this machine's version wins. A conflict anywhere
    else stops the rebase, which is undone. Returns None, or why it failed."""
    env = dict(os.environ, GIT_EDITOR="true")
    r = subprocess.run(["git", "-C", reg, "rebase", "-q", f"origin/{branch}"], capture_output=True, text=True, env=env)
    for _ in range(1000):
        if r.returncode == 0:
            return None
        paths = git(reg, "diff", "--name-only", "--diff-filter=U", check=False).stdout.split()
        if not paths or any(not p.startswith(DATA) for p in paths):
            git(reg, "rebase", "--abort", check=False)
            return (r.stderr or r.stdout).strip()[:300]
        for path in paths:
            upstream = git(reg, "cat-file", "-e", f"origin/{branch}:{path}", check=False).returncode == 0
            if upstream:
                git(reg, "checkout", "--theirs", "--", path, check=False) # the commit being replayed: this machine's
                git(reg, "add", "--", path, check=False)
            else:
                git(reg, "rm", "-q", "--", path, check=False)
        nothing = git(reg, "diff", "--cached", "--quiet", check=False).returncode == 0
        r = subprocess.run(["git", "-C", reg, "rebase", "--skip" if nothing else "--continue"],
                           capture_output=True, text=True, env=env)
    git(reg, "rebase", "--abort", check=False)
    return "rebase did not settle"


def sync(reg, message=None, push=True):
    """Commit everything new and push, rebasing on what other sessions pushed. Returns what happened."""
    with Lock(reg):
        git(reg, "add", "-A")
        if git(reg, "diff", "--cached", "--quiet", check=False).returncode == 0:
            status = "nothing to commit"
        else:
            git(reg, "commit", "-q", "-m", message or f"agentops: {iso()}")
            status = "committed"
        if not push or not git(reg, "remote", check=False).stdout.strip():
            return status
        branch = git(reg, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        for attempt in range(4):
            # name where the branch goes: a clone of a repo that was empty has no fetch refspec, and a plain
            # `fetch origin <branch>` would then update only FETCH_HEAD, never origin/<branch>
            git(reg, "fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", check=False)
            if git(reg, "rev-parse", "-q", "--verify", f"origin/{branch}", check=False).returncode == 0:
                # objects, traces and events are files of their own; a prune deletes some, which rebase() settles
                why = rebase(reg, branch)
                if why:
                    return status + "; rebase failed: " + why
            p = git(reg, "-c", "push.negotiate=true", "push", "-q", "-u", "origin", branch, check=False)
            if p.returncode == 0:
                return status + "; pushed"
            if attempt < 3:  # no pause after the last try: a failing hook ends sooner, inside its time limit
                time.sleep(2 ** attempt)
        return status + "; push failed: " + p.stderr.strip()[-300:]


def pull(reg, timeout=20):
    """Bring the clone up to date with the remote (commit what's pending first, then rebase), without pushing: so
    a policy set on another machine applies here from this session on. Quiet, and bounded in time."""
    with Lock(reg):
        git(reg, "add", "-A")
        if git(reg, "diff", "--cached", "--quiet", check=False).returncode:
            git(reg, "commit", "-q", "-m", f"agentops: {iso()}")
        branch = git(reg, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        try:
            subprocess.run(["git", "-C", reg, "fetch", "-q", "origin",
                            f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
                           capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return "fetch timed out"
        if git(reg, "rev-parse", "-q", "--verify", f"origin/{branch}", check=False).returncode == 0:
            why = rebase(reg, branch)
            if why:
                return "rebase failed: " + why
        return "up to date"


def cmd_sync(a):
    print(sync(registry_path(), a.message, push=not a.no_push))


# ---------------------------------------------------------------- in-lab steps
# The rule (hooks/in-lab.md, read at session start): a session lists each open step that needs the owner in
# person under `In the lab:` before it wraps up or archives itself, and writes nothing about it when none is open.
# These two checks remind it once each, at the moments the rule is about; after that they let it be.
LAB_TITLE = "In the lab:"
ADD_SECTION = ("If a step needs the owner there in person, add the `In the lab:` list and the hand-off to the "
               "coordinator, as the in-lab rule from session start says. If none does, add nothing.")
# Archiving counts only when it's about this session ("archiving this session", "can be archived"), not any
# mention of the word ("the archive reminders", "archive_session")
WRAP_UP = re.compile(r"\b(archiv(e|ing) (this|the) session|(this |the )?session (can|could|may|will) be archived|"
                     r"(ready|safe|fine|ok) to (be )?archive|i('ll| will) archive( it)?\b|archiving (it )?now)|"
                     r"nothing (else |more )?(is )?(left|remaining|to do)|"
                     r"no (more|further) (work|steps)|\bwrap(ping)? (this |it )?up\b|that'?s everything|"
                     r"all (\w+ )?(prs|pull requests) (are |have been )?merged|"
                     r"(work|task|everything) is (done|complete|finished)", re.I)


# ---------------------------------------------------------------- sessions behind on plugin updates

# A terminal session keeps the plugin versions it loaded until `/reload-plugins` or a new session. A desktop app
# session reloads them by itself after an update, so it is never behind: in the 8 days to 23 December 2026, 67 skill
# loads in desktop sessions used a version installed after the session started, and none an older one.

def alive(pid):
    if os.name == "nt":  # os.kill(pid, 0) on Windows sends the process a Ctrl+C
        import ctypes
        k = ctypes.windll.kernel32
        handle = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(handle, ctypes.byref(code))
        k.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def open_sessions():
    """The terminal sessions running on this machine, from Claude Code's own record of its sessions
    (~/.claude/sessions/<pid>.json). Not a documented format: whatever doesn't look as expected is left out."""
    out = []
    for path in glob.glob(os.path.expanduser("~/.claude/sessions/*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, ValueError):
            continue
        if (isinstance(s, dict) and s.get("entrypoint") == "cli" and type(s.get("pid")) is int and s["pid"] > 0
                and isinstance(s.get("startedAt"), (int, float)) and alive(s["pid"])):
            out.append(s)
    return out


def plugin_updates():
    """[(name, version, when in seconds since 1970)] of each plugin installed for the user: its last install or
    update."""
    d = read_json(os.path.expanduser("~/.claude/plugins/installed_plugins.json"), {}) or {}
    out = []
    for key, installs in sorted((d.get("plugins") or {}).items()):
        for i in installs or []:
            if i.get("scope", "user") != "user":
                continue  # a project's own plugin: other sessions never had it
            try:
                at = dt.datetime.fromisoformat(str(i.get("lastUpdated")).replace("Z", "+00:00"))
            except ValueError:
                continue
            out.append((key.partition("@")[0], i.get("version"), at.timestamp()))
    return out


def behind(session, updates):
    """The updates that came after the session's process started, so it doesn't run them."""
    return [u for u in updates if u[2] > session["startedAt"] / 1000]


def versions(updates):
    return ", ".join(f"{n} {v}" for n, v, _ in updates)


def session_label(s):
    return str(s.get("name") or s.get("sessionId") or s["pid"])


def told(key, newest):
    """True, and remembered, when `newest` is later than any update already told of under this key."""
    path = os.path.join(HOME, "stale", re.sub(r"[^\w.-]", "_", key))
    try:
        with open(path) as f:
            seen = float(f.read())
    except (OSError, ValueError):
        seen = 0.0
    if newest <= seen:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(repr(newest))
    return True


def stale_notice(sid, shown=5):
    """What to tell the user about plugin updates that open sessions don't run yet, or None. Each session says its
    own and the other sessions' once per update: a machine-wide "already said" would be used up by whichever
    session prompted first, a headless one the user never reads included."""
    updates = plugin_updates()
    mine, others = [], []
    for s in open_sessions():
        missed = behind(s, updates)
        if not missed:
            continue
        if sid and s.get("sessionId") == sid:
            mine = missed
        else:
            others.append((s, missed))
    out = []
    if mine and told(f"own-{sid}", max(u[2] for u in mine)):
        out.append("this session started before these plugin updates, so it still runs the older versions: "
                   f"{versions(mine)}. Run /reload-plugins, or start a new session.")
    if others and told(f"others-{sid}", max(u[2] for _, missed in others for u in missed)):
        names = [session_label(s) for s, _ in others]
        more = f", and {len(names) - shown} more" if len(names) > shown else ""
        out.append(f"{len(names)} other open terminal session(s) started before plugin updates: "
                   f"{'; '.join(names[:shown])}{more}. `agentops stale` lists them all.")
    return "agentops: " + " ".join(out) if out else None


def cmd_stale(a):
    updates = plugin_updates()
    found = sorted(((s, m) for s in open_sessions() for m in [behind(s, updates)] if m),
                   key=lambda x: x[0]["startedAt"])
    if not found:
        print("no terminal session started before the last plugin update (desktop sessions reload by themselves)")
    for s, missed in found:
        started = dt.datetime.fromtimestamp(s["startedAt"] / 1000).strftime("%b %d %I:%M %p")
        print(f"{session_label(s)}  (started {started}): without {versions(missed)}")


def remind_once(sid, kind):
    """True the first time for this session and kind, False after that."""
    d = os.path.join(HOME, "in-lab")
    os.makedirs(d, exist_ok=True)
    mark = os.path.join(d, re.sub(r"[^\w.-]", "_", f"{sid or 'unknown'}-{kind}"))
    if os.path.exists(mark):
        return False
    open(mark, "w").write(iso())
    return True


def wrote_lab_section(path):
    """Whether an assistant message in the transcript already has the `In the lab:` section."""
    try:
        with open(path, errors="replace") as f:
            for line in f:
                if LAB_TITLE not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                content = (e.get("message") or {}).get("content") if e.get("type") == "assistant" else None
                parts = [content] if isinstance(content, str) else [c.get("text", "") for c in content or []
                                                                    if isinstance(c, dict)]
                if any(LAB_TITLE in t for t in parts if isinstance(t, str)):
                    return True
    except (OSError, TypeError):
        pass
    return False


def in_lab_check(event, data):
    """The hook's JSON answer, or None to stay silent."""
    sid = data.get("session_id")
    if event == "stop":
        msg = data.get("last_assistant_message") or ""
        if data.get("stop_hook_active") or LAB_TITLE in msg or not WRAP_UP.search(msg):
            return None
        if not remind_once(sid, "stop"):
            return None
        return {"decision": "block", "reason": "Your last message reads like a wrap-up: check for open in-lab steps. "
                + ADD_SECTION + " Then stop, without writing anything more."}
    if event == "archive":
        # only a session archiving itself: compare the id after its prefix (cse_..., session_...)
        target = str((data.get("tool_input") or {}).get("session_id") or "")
        own = os.environ.get("CLAUDE_CODE_REMOTE_SESSION_ID", "")
        if not own or target.split("_", 1)[-1] != own.split("_", 1)[-1]:
            return None
        if wrote_lab_section(data.get("transcript_path") or "") or not remind_once(sid, "archive"):
            return None
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": "Not archived yet: check for open in-lab steps first. "
                + ADD_SECTION + " Then archive again: the next call goes through."}}
    return None


def cmd_hook(a):
    """Claude Code hooks: never fail the session; problems go to ~/.agentops/hook.log."""
    log = os.path.join(HOME, "hook.log")
    os.makedirs(HOME, exist_ok=True)
    try:
        data = json.load(sys.stdin) if not sys.stdin.isatty() else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if a.event == "agent":  # needs no registry
        try:
            sid = data.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID")
            path = data.get("transcript_path") or (sid and find_transcript(sid))
            answer = costs.gate(HOME, sid, path, os.path.abspath(__file__), data.get("tool_name") or "Agent",
                                data.get("tool_input"), data.get("tool_use_id"), data.get("agent_id"),
                                Lock(None, "budget-lock")) if sid and path else None
            if answer:
                print(json.dumps(answer))
        except Exception as e:  # never stop an agent because the count broke
            with open(log, "a") as f:
                f.write(f"{iso()} agent budget error: {type(e).__name__}: {e}\n")
        return
    if a.event == "prompt":  # needs no registry
        try:
            notice = stale_notice(data.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID"))
            if notice:
                # systemMessage is the app's own line; an app that doesn't show it still gets it from the session
                print(json.dumps({"systemMessage": notice, "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": f"Tell the user this in one short line, then answer them: {notice}"}}))
        except Exception as e:
            with open(log, "a") as f:
                f.write(f"{iso()} prompt stale error: {type(e).__name__}: {e}\n")
        return
    try:
        answer = in_lab_check(a.event, data)
        if answer:
            print(json.dumps(answer))
    except Exception as e:
        with open(log, "a") as f:
            f.write(f"{iso()} {a.event} in-lab error: {type(e).__name__}: {e}\n")
    if a.event == "archive":
        return
    try:
        reg = registry_path(required=False)
        if not reg or not os.path.isdir(reg):
            if a.event == "start":
                # SessionStart's output reaches the session: say once that nothing is traced, and how to fix it
                print("agentops: no agent registry is set up on this machine, so this session is not traced. "
                      "To set it up (once per machine): python3 " + os.path.abspath(__file__) +
                      " init --remote https://github.com/<owner>/agent-registry . Mention this to the user if "
                      "they rely on traces or metrics.")
            return
        if a.event == "start":
            # the registry's policy may have changed on another machine: take it before this session is traced
            r = pull(reg)
            if r != "up to date":
                with open(log, "a") as f:
                    f.write(f"{iso()} start: {r}\n")
            return
        sid = data.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID")
        path = data.get("transcript_path") or (sid and find_transcript(sid))
        if not path or not os.path.exists(path):
            return
        cwd = data.get("cwd") or os.getcwd()
        if not traced(reg, github_repo(cwd)):
            return # not a repo the registry's policy traces (agentops.json): nothing is written
        with Lock(reg):
            build_trace(reg, path, sid, cwd)
        # Stop fires every turn. In a cloud session, push every turn: its container can be reclaimed at any time,
        # without a SessionEnd, and its checks flag changes left uncommitted. Elsewhere, push at the end, or when
        # the last push is over 15 minutes old
        stamp = os.path.join(HOME, "last-sync")
        stale = not os.path.exists(stamp) or time.time() - os.path.getmtime(stamp) > 15 * 60
        cloud = bool(os.environ.get("CLAUDE_CODE_REMOTE"))
        if a.event == "end" or stale or cloud:
            r = sync(reg, f"trace {sid}")
            open(stamp, "w").write(r)
            with open(log, "a") as f:
                f.write(f"{iso()} {a.event} {sid}: {r}\n")
    except Exception as e:
        with open(log, "a") as f:
            f.write(f"{iso()} {a.event} error: {type(e).__name__}: {e}\n")


# ---------------------------------------------------------------- policy

def cmd_policy(a):
    reg = registry_path()
    pol = policy(reg)
    if a.trace_repos is not None:
        pol["trace_repos"] = a.trace_repos
        write_json(os.path.join(reg, POLICY), pol)
    if a.trace_all:
        pol.pop("trace_repos", None)
        write_json(os.path.join(reg, POLICY), pol)
    print(json.dumps(pol, indent=2))


def cmd_prune(a):
    """Removes the traces of sessions the policy doesn't trace (and their digests). Git history keeps them."""
    reg = registry_path()
    gone = []
    for p in glob.glob(os.path.join(reg, "traces", "*", "*", "*.json")):
        t = read_json(p) or {}
        if t.get("kind") != "session":
            continue
        repo = (t.get("project") or {}).get("repo")
        repo = repo if repo and "/" in repo else None
        if traced(reg, repo):
            continue
        gone.append(f"{t.get('id')} ({repo or 'no repo'}, {t.get('updated', '')[:16]})")
        if not a.dry_run:
            d = t.get("digest")
            if d:
                try:
                    os.remove(os.path.join(reg, "objects", d[:2], d[2:]))
                except FileNotFoundError:
                    pass
            os.remove(p)
    print(("would remove" if a.dry_run else "removed") + f" {len(gone)} trace(s) outside trace_repos"
          + ("".join("\n  " + g for g in gone)))


# ---------------------------------------------------------------- doctor

def cmd_doctor(a):
    """Is this machine set up: registry, remote, plugins, hooks? One line per check."""
    bad = 0

    def line(ok, what, hint=""):
        nonlocal bad
        bad += ok is False
        mark = {True: "ok ", False: "NO ", None: "-- "}[ok]
        print(f"{mark} {what}" + (f"\n      {hint}" if hint and ok is not True else ""))

    line(sys.version_info >= (3, 9), f"python {sys.version.split()[0]}", "agentops needs Python 3.9 or later")
    line(shutil.which("git") is not None, "git on the PATH")
    cfg = config()
    configured = os.environ.get("AGENTOPS_REGISTRY") or cfg.get("registry")
    reg = registry_path(required=False)  # in a cloud session, agentops' own clone (see private_clone)
    line(bool(reg) and os.path.isdir(os.path.join(reg or "", ".git")), f"registry clone: {reg or 'none'}",
         "" if reg else f"run: python3 {os.path.abspath(__file__)} init --remote https://github.com/<owner>/agent-registry")
    if reg and configured and os.path.realpath(reg) != os.path.realpath(configured):
        line(None, f"cloud session: agentops works in its own clone; {configured} is left as it was")
    if reg and os.path.isdir(os.path.join(reg, ".git")):
        r = subprocess.run(["git", "-C", reg, "ls-remote", "--symref", "origin", "HEAD"], capture_output=True,
                           text=True, timeout=30)
        line(r.returncode == 0, "registry remote reachable",
             r.stderr.strip()[-200:] + " (in a cloud session, attach the registry repo to the session)" if r.returncode else "")
        m = re.search(r"^ref: refs/heads/(\S+)\s+HEAD", r.stdout, re.M)
        branch = git(reg, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()
        if m:
            line(branch == m.group(1), f"registry on {branch}, the remote's default branch" if branch == m.group(1)
                 else f"registry on {branch}, not the remote's default branch {m.group(1)}",
                 f"traces are pushed to {branch}, where nothing reads them: git -C {reg} checkout {m.group(1)}")
        if r.returncode == 0:  # with no reachable remote, "unpushed" says nothing new
            ahead = git(reg, "rev-list", "--count", "HEAD", "--not", "--remotes", check=False).stdout.strip()
            dirty = len(git(reg, "status", "--porcelain", check=False).stdout.splitlines())
            line(False if ahead not in ("", "0") else (None if dirty else True),
                 f"registry clone: {ahead or '?'} unpushed commits, {dirty} changes not yet committed",
                 "a push failed: see hook.log, then run agentops sync" if ahead not in ("", "0")
                 else "the next turn's hook, or agentops sync, commits and pushes them")
        # by the time each trace records, not the file's: a sync's rebase rewrites files
        stamps = [(read_json(p) or {}).get("updated", "") for p in glob.glob(os.path.join(reg, "traces", "*", "*", "*.json"))]
        line(None, "newest trace: " + (max(stamps) if stamps else "none yet"))
        rules = policy(reg).get("trace_repos")
        line(None, "traces: " + ("every session (no trace_repos in agentops.json)" if rules is None
                                 else "sessions in " + ", ".join(rules)))
    plugins = installed_plugins()
    line(any(k.startswith("agentops@") for k in plugins),
         "plugins installed: " + (", ".join(f"{k}@{v}" for k, v in sorted(plugins.items())) or "none"),
         "without the agentops plugin no hook traces a session: /plugin install agentops@<marketplace>")
    behind = []
    for key, have in sorted(plugins.items()):
        name, _, market = key.partition("@")
        listed = read_json(os.path.expanduser(f"~/.claude/plugins/marketplaces/{market}/.claude-plugin/marketplace.json"))
        want = {p.get("name"): p.get("version") for p in (listed or {}).get("plugins", [])}.get(name)
        if want and have and want != have:
            behind.append(f"{name} {have} (marketplace has {want})")
    if plugins:
        line(not behind, "plugins match their marketplace, as last fetched" if not behind
             else "plugins behind their marketplace: " + ", ".join(behind),
             "claude plugin update <name>@<marketplace>, then start a new session")
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    path = sid and find_transcript(sid)
    if path:
        counts = model_effort(path)
        line(None, "this session ran on: " + (", ".join(f"{m} at {e} effort ({n} replies)" for (m, e, _), n in
                                                     counts.most_common()) or "no replies yet"))
    log = os.path.join(HOME, "hook.log")
    if os.path.exists(log):
        tail = open(log).read().strip().splitlines()[-1:]
        line(not any(w in (tail[0] if tail else "") for w in ("error", "failed")),
             "hooks have run; last: " + (tail[0] if tail else "(empty)"))
    else:
        line(None, "hooks haven't pushed yet (hook.log absent)",
             "hooks load when a session starts: a plugin installed during a session works from the next one")
    sys.exit(1 if bad else 0)


# ---------------------------------------------------------------- init

README = """# agent-registry

Private data for [agentops](https://github.com/olinesn/claude-plugins/tree/main/plugins/agentops): written by the
`agentops` tool, not by hand.

| Folder | What |
|---|---|
| `objects/` | content-addressed blobs (sha256): definitions, trace digests, step outputs. Never edited |
| `refs/<kind>/<name>/<version>.json` | the registry: agents, skills, workflows, policies, each name@version pointing to an object. Immutable |
| `traces/<yyyy>/<mm>/` | one summary per session or workflow step; its redacted digest in `objects/` |
| `events/<yyyy>/<mm>/` | outcomes tools record: mutation scores, red-team verdicts, PRs |
| `runs/<yyyy>/<mm>/` | workflow runs: steps, items, their traces |
"""
CLAUDE_MD = """# agent-registry

- Everything here is written by the `agentops` tool. Don't edit, move or delete files by hand: objects and refs are
  immutable, and traces are regenerated from transcripts.
- Never commit a raw transcript. Traces keep a redacted digest; anything that looks like a secret in one is a bug in
  agentops' redaction, to be fixed there.
- Commits go straight to `main` (this is a data store, not code): `agentops sync`.
"""


def cmd_init(a):
    reg = os.path.abspath(os.path.expanduser(a.path or os.path.join(HOME, "registry")))
    if not os.path.isdir(os.path.join(reg, ".git")):
        if a.remote:
            r = subprocess.run(["git", "clone", "-q", a.remote, reg], capture_output=True, text=True)
            if r.returncode:
                sys.exit("clone failed: " + r.stderr.strip())
        else:
            os.makedirs(reg, exist_ok=True)
            subprocess.run(["git", "init", "-q", "-b", "main", reg], check=True)
    if not git(reg, "rev-parse", "-q", "--verify", "HEAD", check=False).stdout.strip():
        git(reg, "checkout", "-q", "-B", "main", check=False)
    for name, text in (("README.md", README), ("CLAUDE.md", CLAUDE_MD)):
        if not os.path.exists(os.path.join(reg, name)):
            open(os.path.join(reg, name), "w").write(text)
    os.makedirs(HOME, exist_ok=True)
    write_json(CONFIG, dict(config(), registry=reg, remote=a.remote))
    print(f"registry: {reg}\nconfig: {CONFIG}")
    print(sync(reg, "agentops: start the registry", push=bool(a.remote)))


# ---------------------------------------------------------------- events and metrics

def record_event(reg, etype, data):
    t = now()
    # microseconds: events recorded in the same second (a score before and after) keep their order
    eid = t.strftime("%Y%m%dT%H%M%S%f") + "-" + uuid.uuid4().hex[:8]
    ev = {"id": eid, "type": etype, "at": t.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
          "session": os.environ.get("CLAUDE_CODE_SESSION_ID"),
          "run": os.environ.get("AGENTOPS_RUN_ID"), "data": data}
    write_json(os.path.join(reg, "events", t.strftime("%Y/%m"), eid + ".json"), ev)
    return ev


# The data of the two event types that metrics and `agentops reviews` count, as the skills that record them document
# it: review.run in the architect's review skill, redteam.finding in the redteam attack skill (its values from the
# verifier's verified.json). `agentops event` refuses a record of either type that lacks a field or has one of the
# wrong type, so a bad record is caught when it is written instead of being counted as nothing. Other types stay
# free-form. A field's rule is a type, a tuple of the values it may take (where a reader compares them exactly), an
# object's own fields, or a one-item list for a list's items. A name ending in "?" may be left out or null.
REVIEW_VERDICTS = ("adopt", "decline", "needs-your-call")
FOLLOWUP_STATUSES = ("done", "not done", "not followed", "answered", "still open", "moot")
REDTEAM_VERDICTS = ("confirmed", "rejected", "duplicate", "needs-human")
LOOP_ALARM = {"kind": str, "level": int, "count": int, "sig": str, "err_sig?": str, "label?": str, "repo?": str,
              "also?": str}
LOOP_TYPES = ("loop.detected", "loop.escalated", "loop.cleared")
EVENT_FIELDS = {
    "review.run": {"architect": str, "mode": str, "focus?": str, "reviewer": {"model": str, "effort": str},
                   "second_opinion?": dict,
                   # an audit's arbiter grades each of the two reviewers it judged; retros compare the models
                   "grades?": [{"reviewer?": str, "model": str, "effort": str, "findings": int, "upheld": int,
                                "overturned": int, "unique_upheld": int}],
                   "findings": [{"id": str, "kind": str, "severity": str, "confidence": str, "claim": str,
                                 "verdict": REVIEW_VERDICTS}],
                   "followup?": [{"finding": str, "status": FOLLOWUP_STATUSES}]},
    "redteam.finding": {"id": str, "lens": str, "severity": str, "verdict": REDTEAM_VERDICTS, "area": str},
    # a review that was a test (a fresh-session check's), left out of `agentops reviews`, metrics and retros
    "review.exclude": {"review": str, "reason": str},
    # loopguard's records (its handle(), through record()): a loop's first note, its stop, and its end. kind is any
    # text: loopguard adds kinds of loop over time, and metrics count each one it writes. repo is null outside a
    # GitHub repo; err_sig is empty when the loop has no error to compare; also names another session's loop event.
    "loop.detected": LOOP_ALARM,
    "loop.escalated": LOOP_ALARM,
    "loop.cleared": {"kind": str, "sig": str, "label?": str, "repo?": str, "attempts": int},
}
EVENT_SHAPES = {
    "review.run": '{"architect": "<plugin version>", "mode": "quick|standard|deep|audit", "focus": "<text>" (optional), '
                  '"reviewer": {"model", "effort"} (in an audit, the arbiter), "second_opinion": {...} (deep only), '
                  '"grades": [{"reviewer": "A", "model", "effort", "findings": n, "upheld": n, "overturned": n, '
                  '"unique_upheld": n}] (audit only: one per reviewer the arbiter judged; an outside opinion\'s has its name as '
                  'model and "outside" as effort), "findings": [{"id": "R1.C1", '
                  '"kind": "correction|speedup|tradeoff|question|model|reusable", "severity": "critical|important|minor", '
                  '"confidence": "checked|inferred", "claim": "<one line>", "verdict": "adopt|decline|needs-your-call"}], '
                  '"followup": [{"finding": "<id>", "status": "done|not done|not followed|answered|still open|moot"}] '
                  '(none on a first review)}',
    "redteam.finding": '{"id": "<lens>-<n>", "lens": "inputs|environment|lifecycle|contract", "severity": "S1..S4", '
                       '"verdict": "confirmed|rejected|duplicate|needs-human", "area": "<the area attacked>"}',
    "review.exclude": '{"review": "<the review.run event id>", "reason": "<why it is not a real review>"}',
    "loop.detected": '{"kind": "command|tool|error|edit|...", "level": 1|2, "count": n, "sig": "<loop signature>", '
                     '"err_sig": "<error hash>" (optional), "label": "<short label>" (optional), '
                     '"repo": "<owner/name>" (optional), "also": "<another session\'s loop event id>" (optional)}',
    "loop.cleared": '{"kind": "command|tool|error|edit|...", "sig": "<loop signature>", "label": "<short label>" '
                    '(optional), "repo": "<owner/name>" (optional), "attempts": n}',
}
EVENT_SHAPES["loop.escalated"] = EVENT_SHAPES["loop.detected"]
JSON_KINDS = {str: "a string", dict: "an object", list: "a list", bool: "true/false", int: "a number",
              float: "a number", type(None): "null"}


def field_problems(value, rule, path=""):
    """(missing, wrong): the fields value lacks, and those whose type or value break rule (see EVENT_FIELDS)."""
    missing, wrong = [], []
    if isinstance(rule, dict) and isinstance(value, dict):
        for key, sub in rule.items():
            name = key.rstrip("?")
            at = f"{path}.{name}" if path else name
            if value.get(name) is None or value.get(name) == "":
                if not key.endswith("?"):
                    missing.append(at)
                continue
            m, w = field_problems(value[name], sub, at)
            missing += m
            wrong += w
    elif isinstance(rule, list) and isinstance(value, list):
        for i, item in enumerate(value):
            m, w = field_problems(item, rule[0], f"{path}[{i}]")
            missing += m
            wrong += w
    elif isinstance(rule, tuple):
        if value not in rule:
            wrong.append(f"{path} is {json.dumps(value)}, not one of {', '.join(rule)}")
    else:
        want = dict if isinstance(rule, dict) else list if isinstance(rule, list) else rule
        if not isinstance(value, want):
            wrong.append(f"{path} is {JSON_KINDS.get(type(value), type(value).__name__)}, should be {JSON_KINDS[want]}")
    return missing, wrong


def grade_problems(data):
    """An audit's grades whose counts can't add up: a finding is upheld, overturned or neither (unverifiable, or
    left out), and only an upheld one can be unique and upheld. A miscount would go straight into the retro's
    comparison of the reviewer models. Counts of the wrong type are field_problems' to name."""
    out = []
    grades = data.get("grades")
    for i, g in enumerate(grades if isinstance(grades, list) else []):
        n = {k: g.get(k) for k in GRADE_COUNTS} if isinstance(g, dict) else {}
        if not n or not all(isinstance(v, int) and not isinstance(v, bool) for v in n.values()):
            continue
        if min(n.values()) < 0:
            out.append(f"grades[{i}] has a count below 0")
        if n["upheld"] + n["overturned"] > n["findings"]:
            out.append(f"grades[{i}] has upheld ({n['upheld']}) + overturned ({n['overturned']}) over its findings "
                       f"({n['findings']})")
        if n["unique_upheld"] > n["upheld"]:
            out.append(f"grades[{i}] has unique_upheld ({n['unique_upheld']}) over upheld ({n['upheld']})")
    return out


def event_problems(etype, data):
    """Why an event of this type and data can't be recorded: a message for the recorder, or None when it can."""
    if etype not in EVENT_FIELDS:
        return None
    missing, wrong = field_problems(data, EVENT_FIELDS[etype])
    if etype == "review.run":
        wrong += grade_problems(data)
    if not missing and not wrong:
        return None
    return (f"agentops: {etype} not recorded."
            + (f" Missing: {', '.join(missing)}." if missing else "")
            + (f" Wrong: {'; '.join(wrong)}." if wrong else "")
            + f"\nA {etype} record holds {EVENT_SHAPES[etype]}.\nFix the data and record it again.")


def cmd_event(a):
    reg = registry_path()
    if a.data_file:
        with open(a.data_file) as f:
            data = json.load(f)
    else:
        data = json.loads(a.data) if a.data else {}
    if not isinstance(data, dict):
        sys.exit("event data must be a JSON object")
    for kv in a.set or []:
        k, _, v = kv.partition("=")
        try:
            data[k] = json.loads(v)
        except json.JSONDecodeError:
            data[k] = v
    problem = event_problems(a.type, data)
    if problem:
        sys.exit(problem)
    print(record_event(reg, a.type, data)["id"])


def load_all(reg, sub, since):
    out = []
    for p in glob.glob(os.path.join(reg, sub, "*", "*", "*.json")):
        x = read_json(p)
        if not x:
            continue
        when = x.get("started") or x.get("at") or x.get("updated") or ""
        if since and when and when < since:
            continue
        out.append(x)
    return out


def med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def fmt_tok(n):
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else str(int(n))


def metrics(reg, days=None):
    since = iso(now() - dt.timedelta(days=days)) if days else None
    traces = load_all(reg, "traces", since)
    events = load_all(reg, "events", since)
    runs = load_all(reg, "runs", since)
    m = {"since": since, "sessions": len([t for t in traces if t.get("kind") == "session"]),
         "steps": len([t for t in traces if t.get("kind") == "step"])}
    tok = Counter()
    for t in traces:
        tok.update(t.get("tokens") or {})
        for s in t.get("subagents") or []:
            tok.update(s.get("tokens") or {})
    m["tokens"] = dict(tok)
    m["hours"] = round(sum(t.get("wall_s") or 0 for t in traces) / 3600, 1)
    m["by_project"] = Counter((t.get("project") or {}).get("repo") or "?" for t in traces).most_common()
    m["models"] = sum((Counter(t.get("models") or {}) for t in traces), Counter()).most_common()
    tools, errs = Counter(), 0
    for t in traces:
        tools.update(t.get("tools") or {})
        errs += t.get("tool_errors") or 0
    m["tools"] = tools.most_common(12)
    m["tool_error_rate"] = round(errs / max(1, sum(tools.values())), 3)
    agents = defaultdict(list)
    for t in traces:
        for s in t.get("subagents") or []:
            agents[s["agent_type"]].append(s)
    m["agents"] = {k: {"runs": len(v), "median_wall_s": med([s.get("wall_s") for s in v]),
                       "median_output_tokens": med([(s.get("tokens") or {}).get("output") for s in v]),
                       "tool_error_rate": round(sum(s.get("tool_errors") or 0 for s in v) /
                                                max(1, sum(s.get("tool_calls") or 0 for s in v)), 3)}
                   for k, v in sorted(agents.items(), key=lambda kv: -len(kv[1]))}
    m["skills"] = sum((Counter(t.get("skills") or []) for t in traces), Counter()).most_common()
    # outcomes
    mut = defaultdict(list)
    for e in sorted((e for e in events if e["type"] == "mutation.run"), key=lambda e: (e["at"], e["id"])):
        mut[e["data"].get("target", "?")].append(e)
    m["mutation"] = {k: [{"at": e["at"][:10], "score": e["data"].get("score"),
                          "caught": e["data"].get("caught"), "scored": e["data"].get("scored")} for e in v]
                     for k, v in mut.items()}
    # a finding recorded before `agentops event` checked them may have no verdict: shown, but left out of the rate
    verdicts = Counter(e["data"].get("verdict") or "no verdict" for e in events if e["type"] == "redteam.finding")
    m["redteam"] = {"findings": sum(verdicts.values()), "verdicts": dict(verdicts),
                    "confirm_rate": round(verdicts.get("confirmed", 0) /
                                          max(1, sum(verdicts.values()) - verdicts.get("no verdict", 0)), 2)}
    prs = [e["data"] for e in events if e["type"] == "pr.opened"]
    m["prs"] = {"opened": len(prs), "by_source": Counter(p.get("source", "?") for p in prs).most_common()}
    m["runs"] = {"count": len(runs), "status": Counter(r.get("status") for r in runs).most_common(),
                 "median_wall_s": med([r.get("wall_s") for r in runs])}
    m["cost"] = costs.report(load_all(reg, "traces", None), events, since)
    m["reviews"] = review_summary(review_records(reg, days))
    m["loops"] = loop_summary(events)
    return m


def loop_summary(events):
    """loopguard's records over the period, counted as records: first notes (detected), stops (escalated) and ends
    (cleared), in all and by kind and repo (a loop outside a GitHub repo under "unknown", as the architect's retro
    files it). A loop that reaches its stop usually has a record of each kind; one that went straight to its stop,
    because another session never got past the same error, has no first note. The architect's retro counts loops
    themselves, one per session and signature, and which of them recur across sessions."""
    counts = {"detected": 0, "escalated": 0, "cleared": 0}
    by_kind, by_repo = defaultdict(lambda: dict.fromkeys(counts, 0)), defaultdict(lambda: dict.fromkeys(counts, 0))
    for e in events:
        if e.get("type") not in LOOP_TYPES:
            continue
        what = e["type"].split(".", 1)[1]
        d = e.get("data") if isinstance(e.get("data"), dict) else {}
        counts[what] += 1
        by_kind[str(d.get("kind") or "?")][what] += 1
        by_repo[str(d.get("repo") or "unknown")][what] += 1

    def order(table):
        return dict(sorted(table.items(), key=lambda kv: (-sum(kv[1].values()), kv[0])))
    return dict(counts, by_kind=order(by_kind), by_repo=order(by_repo))


# ---------------------------------------------------------------- architect reviews

FOLLOWED = ("done",)                      # an adopted finding that was carried out
NOT_FOLLOWED = ("not done", "not followed")
ANSWERED = ("answered",)


def excluded_reviews(events):
    """Ids of the review.run events that a review.exclude event names: test reviews, not real ones."""
    return {(e.get("data") or {}).get("review") for e in events if e.get("type") == "review.exclude"}


def review_number(event):
    """Which review a record is of, from the record itself: its findings' number, else one more than the latest
    review it follows up; None when it says neither."""
    d = event.get("data") or {}
    for key, field, step in (("findings", "id", 0), ("followup", "finding", 1)):
        nums = [int(m.group(1)) for m in (FINDING_ID.match(str(x.get(field, ""))) for x in d.get(key) or []) if m]
        if nums:
            return max(nums) + step
    return None


def in_review_order(events):
    """One session's review.run events, first review first. Saved order isn't review order: a record the architect's
    hook holds is written at the turn's end, after a later review's record that had no finding to hold."""
    evs = sorted(events, key=lambda e: (e.get("at", ""), e.get("id", "")))
    # Only when the records say 1, 2, … once each: a repeated or missing number is what the fresh-check is there to catch
    numbers = [review_number(e) for e in evs]
    if None not in numbers and sorted(numbers) == list(range(1, len(evs) + 1)):
        evs.sort(key=review_number)
    return evs


def review_records(reg, days=None):
    """The architect's reviews (review.run events), oldest first, each finding with the latest status a later review
    of the same session gave it (its "followup" list), or None when no later review looked. Finding ids carry the
    review's number in its session (R2.C1: the second review's first course correction), so a later review can follow
    up on any earlier one."""
    since = iso(now() - dt.timedelta(days=days)) if days else None
    every = load_all(reg, "events", None)
    tests = excluded_reviews(every)
    evs = sorted((e for e in every if e.get("type") == "review.run" and e.get("id") not in tests),
                 key=lambda e: (e.get("at", ""), e.get("id", "")))
    by_session = defaultdict(list)
    for e in evs:
        by_session[e.get("session") or e.get("id")].append(e)
    # the session's trace, where there is one: its project, and its redacted digest for a retro to read
    traces = {t.get("id"): t for t in load_all(reg, "traces", None) if t.get("id") in by_session}
    out = []
    for sid, rs in by_session.items():
        rs = in_review_order(rs)
        for i, r in enumerate(rs):
            d = r.get("data") or {}
            later = {}
            for nxt in rs[i + 1:]:  # the newest status wins: a "still open" can turn "answered" later
                for f in (nxt.get("data") or {}).get("followup") or []:
                    later[f.get("finding")] = f.get("status")
            findings = [dict(f, outcome=later.get(f.get("id"))) for f in d.get("findings") or []]
            if since and r.get("at", "") < since:
                continue
            t = traces.get(sid)
            out.append({"id": r["id"], "at": r.get("at"), "session": sid, "architect": d.get("architect"),
                        "mode": d.get("mode", "standard"), "focus": d.get("focus"), "findings": findings,
                        "second_opinion": d.get("second_opinion"), "grades": d.get("grades"),
                        "trace": {"digest": t.get("digest"), "project": (t.get("project") or {}).get("repo"),
                                  "started": t.get("started"), "ended": t.get("ended")} if t else None})
    return out


GRADE_COUNTS = ("findings", "upheld", "overturned", "unique_upheld")
OUTSIDE = "outside"  # an outside opinion's grade has this as its effort, and the reviewer's name as its model


def reviewer_grades(records):
    """How each reviewer model's findings held up in audits, where an arbiter checked them: per model and effort,
    the audits it was graded in, its findings, the share upheld and overturned (refuted for a wrong fact), and its
    unique upheld findings per audit (what a second reviewer adds that the first didn't find)."""
    out = {}
    for r in records:
        for g in r.get("grades") or []:
            if not isinstance(g, dict):
                continue
            who = (f"{g.get('model', '?')} (outside opinion)" if g.get("effort") == OUTSIDE
                   else f"{g.get('model', '?')} at {g.get('effort', '?')}")
            c = out.setdefault(who, dict.fromkeys(("audits",) + GRADE_COUNTS, 0))
            c["audits"] += 1
            for k in GRADE_COUNTS:
                c[k] += g.get(k) if isinstance(g.get(k), int) else 0
    for c in out.values():
        n = c["findings"]
        c.update(upheld_rate=round(c["upheld"] / n, 2) if n else None,
                 overturned_rate=round(c["overturned"] / n, 2) if n else None,
                 unique_upheld_per_audit=round(c["unique_upheld"] / c["audits"], 2))
    return out


def review_summary(records):
    fs = [f for r in records for f in r["findings"]]
    adopted = [f for f in fs if f.get("verdict") == "adopt" and f.get("outcome")]
    asked = [f for f in fs if f.get("verdict") == "needs-your-call" and f.get("outcome")]
    done = sum(f["outcome"] in FOLLOWED for f in adopted)
    missed = sum(f["outcome"] in NOT_FOLLOWED for f in adopted)
    return {"reviews": len(records), "findings": len(fs),
            "by_mode": Counter(r["mode"] for r in records).most_common(),
            "by_version": Counter(r["architect"] or "?" for r in records).most_common(),
            "verdicts": Counter(f.get("verdict") or "?" for f in fs).most_common(),
            "severity": Counter(f.get("severity") or "?" for f in fs).most_common(),
            "confidence": Counter(f.get("confidence") or "?" for f in fs).most_common(),
            "follow_through": round(done / (done + missed), 2) if done + missed else None,
            "adopted_followed_up": len(adopted),
            "adopted_unknown": sum(f.get("verdict") == "adopt" and not f.get("outcome") for f in fs),
            "questions_answered": round(sum(f["outcome"] in ANSWERED for f in asked) / len(asked), 2) if asked else None,
            "reviewer_grades": reviewer_grades(records),
            "not_followed": [dict(f, review=r["id"], session=r["session"]) for r in records for f in r["findings"]
                             if f.get("verdict") == "adopt" and f.get("outcome") in NOT_FOLLOWED]}


def cmd_cost(a):
    """What sessions and agents cost: the registry's over a period, or one session's from its transcript."""
    if a.session is None and not a.transcript:
        reg = registry_path()
        since = iso(now() - dt.timedelta(days=a.days))
        r = costs.report(load_all(reg, "traces", None), load_all(reg, "events", since), since)
        print(json.dumps(r, indent=2) if a.json else costs.report_text(r))
        return
    sid, path = session_transcript(a)
    c = costs.session_cost(path)
    if a.json:
        print(json.dumps(c, indent=2))
        return
    print(f"session {sid}: ${c['total']:.2f} at API list prices (its own ${c['session']:.2f}, its agents ${c['agents']:.2f})")
    print_agents(c)


def print_agents(c):
    for kind, description, usd in c["by_agent"]:
        print(f"  ${usd:.2f}  {kind}: {description}")
    if c["unpriced"]:
        print(f"  not counted, no price here: {', '.join(c['unpriced'])}")


def session_transcript(a):
    sid = a.session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    path = getattr(a, "transcript", None) or (sid and find_transcript(sid))
    if not path or not os.path.exists(path):
        sys.exit("no transcript: pass a session id, or run inside a session")
    return sid or os.path.basename(path)[:-len(".jsonl")], path


def cmd_budget(a):
    """A spending limit for one run in this session: start, status (exit 3 past the limit), raise, stop."""
    sid, path = session_transcript(a)
    b = costs.read_budget(HOME, sid)
    if a.action == "start":
        if b:
            sys.exit(f"a limit is already open: {costs.spent_text(b, costs.session_cost(path, b['started']))}. Stop it "
                     "first (budget stop), or raise it (budget raise --limit)")
        if not a.limit or a.limit <= 0:
            sys.exit("budget start needs --limit <dollars>, the amount the user agreed to")
        b = {"technique": a.technique, "limit_usd": a.limit, "started": time.time()}
        costs.write_budget(HOME, sid, b)
        print(f"limit set: ${a.limit:.2f} for this {a.technique} run, from now on, this session's own tokens included. "
              "Past it, no new agent starts in this session until the limit is raised or stopped. Agents at work count "
              "for what they are expected to cost: start one or two of a new kind first, and the rest once those finish.")
        return
    if not b:
        sys.exit("no spending limit is open in this session (budget start --limit <dollars> --for <technique>)")
    c = costs.session_cost(path, b["started"])
    said = costs.spent_text(b, c)
    if a.action == "raise":
        if not a.limit or a.limit <= b["limit_usd"]:
            sys.exit(f"budget raise needs --limit above the present ${b['limit_usd']:.2f}")
        with Lock(None, "budget-lock"):  # a start noted since the read above stays
            b = dict(costs.read_budget(HOME, sid) or b, limit_usd=a.limit, raised=b.get("raised", 0) + 1)
            costs.write_budget(HOME, sid, b)
        print("limit raised: " + costs.spent_text(b, c))
    elif a.action == "stop":
        with Lock(None, "budget-lock"):
            os.remove(costs.budget_path(HOME, sid))
        reg = registry_path(required=False)
        if reg and os.path.isdir(reg):
            record_event(reg, "cost.run", {
                "technique": b["technique"], "usd": round(c["total"], 2), "limit_usd": b["limit_usd"],
                "session_usd": round(c["session"], 2), "agents_usd": round(c["agents"], 2),
                "agents": len(c["by_agent"]), "raised": b.get("raised", 0),
                "minutes": round((time.time() - b["started"]) / 60)})
        print("limit closed: " + said)
        print_agents(c)
    else:
        print(said)
        at_work = costs.outlook(path, b.get("starts") or [], time.time())[0]
        if at_work:
            print(costs.at_work_text(at_work))
        print_agents(c)
        if c["total"] >= b["limit_usd"]:
            print("the limit is reached: ask the user whether to raise it or stop before spending more")
            sys.exit(3)


def cmd_reviews(a):
    """The architect's reviews: findings, the executor's verdicts, and what became of them (from later reviews)."""
    recs = review_records(registry_path(), a.days)
    summ = review_summary(recs)
    if a.json:
        print(json.dumps({"summary": summ, "reviews": recs}, indent=2))
        return
    if not recs:
        print("No architect reviews recorded" + (f" in the last {a.days} days" if a.days else "") + ". The architect "
              "plugin records each /architect:review here when agentops has a registry.")
        return
    pct = lambda x: "n/a" if x is None else f"{x:.0%}"  # noqa: E731
    L = ["# Architect reviews" + (f" (last {a.days} days)" if a.days else ""), "",
         f"**{summ['reviews']} reviews**, {summ['findings']} findings. Modes: "
         + ", ".join(f"{k} {v}" for k, v in summ["by_mode"]) + ". Versions: "
         + ", ".join(f"{k} {v}" for k, v in summ["by_version"]),
         "Verdicts: " + ", ".join(f"{k} {v}" for k, v in summ["verdicts"]),
         "Severity: " + ", ".join(f"{k} {v}" for k, v in summ["severity"]) + " · confidence: "
         + ", ".join(f"{k} {v}" for k, v in summ["confidence"]),
         f"Follow-through: {pct(summ['follow_through'])} of {summ['adopted_followed_up']} adopted findings a later "
         f"review checked ({summ['adopted_unknown']} not checked yet) · questions answered: {pct(summ['questions_answered'])}"]
    if summ["reviewer_grades"]:
        L.append("Reviewers graded in audits: " + "; ".join(
            f"{k}: {v['audits']} audit(s), {v['findings']} findings, {pct(v['upheld_rate'])} upheld, "
            f"{pct(v['overturned_rate'])} overturned, {v['unique_upheld_per_audit']} unique and upheld per audit"
            for k, v in sorted(summ["reviewer_grades"].items())))
    L.append("")
    for r in recs:
        L.append(f"## {r['at'][:16].replace('T', ' ')} · session {r['session']} · {r['mode']}"
                 + (f" · {r['focus']}" if r.get("focus") else ""))
        for g in r.get("grades") or []:
            if isinstance(g, dict):
                who = (f"{g.get('model', '?')}, the outside opinion" if g.get("effort") == OUTSIDE
                       else f"{g.get('model', '?')} at {g.get('effort', '?')}")
                L.append(f"- Reviewer {g.get('reviewer', '?')}, {who}: "
                         f"{g.get('upheld')} of {g.get('findings')} upheld, {g.get('overturned')} overturned, "
                         f"{g.get('unique_upheld')} unique and upheld")
        for f in r["findings"]:
            L.append(f"- {f.get('id', '?')} [{f.get('severity', '?')}, {f.get('confidence', '?')}] "
                     f"{f.get('verdict', '?')} → {f.get('outcome') or 'not checked yet'}: {f.get('claim', '')}")
        L.append("")
    print("\n".join(L))


def cmd_metrics(a):
    m = metrics(registry_path(), a.days)
    if a.json:
        print(json.dumps(m, indent=2))
        return
    t = m["tokens"]
    L = ["# agentops metrics" + (f" (last {a.days} days)" if a.days else ""), "",
         f"**{m['sessions']} sessions**, {m['steps']} workflow steps, {m['hours']} h of agent time; "
         f"tokens: {fmt_tok(t.get('output', 0))} out, {fmt_tok(t.get('input', 0) + t.get('cache_read', 0) + t.get('cache_write', 0))} in "
         f"({fmt_tok(t.get('cache_read', 0))} from cache)", "",
         "By project: " + ", ".join(f"{p} {n}" for p, n in m["by_project"]),
         "Models: " + ", ".join(f"{p} {n}" for p, n in m["models"]),
         "Tools: " + ", ".join(f"{p} {n}" for p, n in m["tools"]) + f" · error rate {m['tool_error_rate']:.1%}", ""]
    c = m["cost"]
    if c["total_usd"]:
        L += [f"Cost at API list prices: ${c['total_usd']:,.0f} (the sessions themselves ${c['sessions_usd']:,.0f}; agents: "
              + (", ".join(f"{k} ${v['usd']:,.0f}" for k, v in c["by_technique"].items()) or "none")
              + (f"; {c['left_out']} older sessions not counted" if c["left_out"] else "")
              + "). `agentops cost` for the details.", ""]
    if m["agents"]:
        L += ["## Agents", "", "| agent | runs | median time | median output tokens | tool error rate |", "|---|---|---|---|---|"]
        for k, v in m["agents"].items():
            L.append(f"| {k} | {v['runs']} | {v['median_wall_s'] or 0:.0f}s | {fmt_tok(v['median_output_tokens'] or 0)} | "
                     f"{v['tool_error_rate']:.1%} |")
        L.append("")
    if m["skills"]:
        L += ["Skills: " + ", ".join(f"{p} {n}" for p, n in m["skills"]), ""]
    if m["mutation"]:
        L += ["## Mutation scores (targeted: each run's own mutants, not comparable to a tool's exhaustive score)", ""]
        for k, v in m["mutation"].items():
            L.append(f"- `{k}`: " + " → ".join(f"{x['score']:.0%} ({x['at']})" for x in v if x["score"] is not None))
        L.append("")
    if m["redteam"]["findings"]:
        r = m["redteam"]
        L += ["## Red team", "", f"{r['findings']} findings: " + ", ".join(f"{k} {v}" for k, v in r["verdicts"].items())
              + f" · confirm rate {r['confirm_rate']:.0%}", ""]
    if m["prs"]["opened"]:
        L += [f"PRs opened: {m['prs']['opened']} (" + ", ".join(f"{k} {v}" for k, v in m["prs"]["by_source"]) + ")", ""]
    if m["runs"]["count"]:
        L += [f"Workflow runs: {m['runs']['count']} (" + ", ".join(f"{k} {v}" for k, v in m["runs"]["status"]) + ")"]
    lp = m["loops"]
    if lp["detected"] or lp["escalated"] or lp["cleared"]:
        L += ["", "## Loops (loopguard's records)", "",
              f"First notes {lp['detected']}, stops {lp['escalated']} (told to stop), cleared {lp['cleared']} "
              "(got past it). `/architect:retro` counts the loops themselves.", "",
              "| by kind | first notes | stops | cleared |", "|---|---|---|---|"]
        L += [f"| {k} | {v['detected']} | {v['escalated']} | {v['cleared']} |" for k, v in lp["by_kind"].items()]
        L += ["", "| by repo | first notes | stops | cleared |", "|---|---|---|---|"]
        L += [f"| {k} | {v['detected']} | {v['escalated']} | {v['cleared']} |" for k, v in lp["by_repo"].items()]
    rv = m["reviews"]
    if rv["reviews"]:
        L += ["", f"Architect reviews: {rv['reviews']}, {rv['findings']} findings ("
              + ", ".join(f"{k} {v}" for k, v in rv["verdicts"]) + "); follow-through "
              + ("n/a" if rv["follow_through"] is None else f"{rv['follow_through']:.0%}")
              + f" of {rv['adopted_followed_up']} checked. `agentops reviews` for the details."]
    print("\n".join(L))


# ---------------------------------------------------------------- fresh-session check
# The plugins' worst bugs showed up only in fresh cloud sessions: an architect report handed back as a separate
# message was recorded without being shown, and the next review was numbered 1 instead of 2; a session skipped an
# instruction; a cached container ran stale plugins. The fresh-check skill starts a fresh cloud session that does a
# small task and runs /architect:review twice. This checks, from the registry alone, what that session left there.

# The architect's model and effort in each mode: architect's skills/review/SKILL.md, step 2 (a test keeps them equal).
# A deep review starts two architects: the main one and a second opinion. An audit starts those two, then an arbiter,
# whose findings are the audit's record (step 4b).
REVIEW_MODES = {"quick": {("sonnet", "medium")}, "standard": {("opus", "high")},
                "deep": {("fable", "high"), ("opus", "high")},
                "audit": {("fable", "high"), ("opus", "high"), ("fable", "xhigh")}}
ARBITER = ("fable", "xhigh")
FINDING_ID = re.compile(r"^R(\d+)\.[A-Z]+\d+$")
ANY_FINDING = re.compile(r"\bR\d+\.[A-Z]+\d+\b")
STEP_LINE = re.compile(r"^\[(\d+)\] (.*)$")


def digest_steps(text):
    """A trace digest as [(n, kind, text)], kind USER, AGENT, CALL, RESULT or EVENT. A step runs until the line
    that starts the next number, so a "[3]" quoted at the start of a line inside a step stays part of it."""
    steps = []
    for line in (text or "").splitlines():
        m = STEP_LINE.match(line)
        if m and int(m.group(1)) == len(steps) + 1:
            steps.append([int(m.group(1)), re.split(r"[ :\[(]", m.group(2), maxsplit=1)[0], m.group(2)])
        elif steps:
            steps[-1][2] += "\n" + line
    return [tuple(s) for s in steps]


HARNESS_TURNS = ("USER: Base directory for this skill", "USER: Stop hook feedback",
                 "USER: [Your previous response had no visible output",
                 "USER: Skill /")  # a skill run again in one session: "Skill /x is already loaded above; …"


def starts_turn(kind, text):
    """A step that starts a new turn: the person's message (not a skill's text or a hook's note the harness adds to
    a turn), or a message from another session or a scheduled task (a cloud session queues these as notifications)."""
    if kind == "USER":
        return not text.startswith(HARNESS_TURNS)
    return kind == "EVENT" and (text.startswith("EVENT: Another Claude session sent a message")
                                or "queued-remote-notifications" in text)


def model_matches(want, got):
    """'sonnet' matches 'sonnet' and 'claude-sonnet-5-5'."""
    return bool(got) and want in str(got).lower()


def fresh_check(trace, text, events, reviews=2, mode="quick", released=None):
    """Checks on one fresh session's trace (its digest text) and its review.run events. Returns [(status, line)]:
    ok; FAIL; warn (a rule broken that the user doesn't see); ?? (no data where there should be: the result is
    incomplete); -- (no data, and none needed)."""
    out = []
    evs = in_review_order(events)
    want = REVIEW_MODES.get(mode, set())
    # an audit's record is its arbiter's, and the two reviewers it judged run on the mode's other settings
    audit = mode == "audit"
    record_want = {ARBITER} if audit else want
    reviewer_want = want - {ARBITER} if audit else want

    # 1. one record per review
    out.append(("ok" if len(evs) == reviews else "FAIL",
                f"{len(evs)} review.run record(s) for session {trace.get('id')}, {reviews} expected: "
                + (", ".join(e.get("id", "?") for e in evs) or "none")))

    # 2. each record numbered by its place in the session: finding ids carry the review's number (R2.C1), and a
    # review follows up only earlier ones. A review with no findings carries no number of its own.
    for k, e in enumerate(evs, 1):
        d = e.get("data") or {}
        own = [str(f.get("id", "")) for f in d.get("findings") or []]
        refs = [str(f.get("finding", "")) for f in d.get("followup") or []]
        nums = sorted({int(m.group(1)) for m in map(FINDING_ID.match, own) if m})
        ref_nums = sorted({int(m.group(1)) for m in map(FINDING_ID.match, refs) if m})
        head = f"review {k} ({e.get('id')})"
        follows = f"; follows up {', '.join(refs)}" if refs else ""
        if any(n >= k for n in ref_nums):
            out.append(("FAIL", f"{head} follows up {', '.join(refs)}: not all from an earlier review"))
        elif nums == [k]:
            out.append(("ok", f"{head} is numbered {k}: findings {', '.join(own)}{follows}"))
        elif nums:
            out.append(("FAIL", f"{head} is numbered {', '.join(map(str, nums))}, should be {k}: findings "
                                f"{', '.join(own)}{follows}"))
        elif k > 1 and ref_nums and max(ref_nums) == k - 1:
            out.append(("ok", f"{head} has no findings; its follow-ups on review {k - 1} show it counted it{follows}"))
        else:
            out.append(("??", f"{head} has no findings, so its record carries no number"))

    # 3. the reviewer's model and effort for the mode: as recorded, as asked for, and as actually run
    for k, e in enumerate(evs, 1):
        d = e.get("data") or {}
        rv = d.get("reviewer") or {}
        ok = d.get("mode") == mode and any(model_matches(m, rv.get("model")) and rv.get("effort") == f
                                            for m, f in record_want)
        out.append(("ok" if ok else "FAIL", f"review {k} recorded as {d.get('mode')} on {rv.get('model')} at "
                                            f"{rv.get('effort')} effort; {mode} wants "
                                            + " or ".join(f"{m} at {f}" for m, f in sorted(record_want))))
        if audit:
            # the arbiter's grade for each reviewer, one per reviewer setting, recorded for retros to compare
            grades = [g for g in d.get("grades") or [] if isinstance(g, dict)]
            got = sorted((w for g in grades for w in reviewer_want
                          if model_matches(w[0], g.get("model")) and g.get("effort") == w[1]))
            # where the machine also ran an outside opinion, its grade comes on top: at most one, effort "outside"
            outside = [g for g in grades if g.get("effort") == OUTSIDE]
            ok = got == sorted(reviewer_want) and len(grades) - len(outside) == len(reviewer_want) \
                and len(outside) <= 1 and all(
                isinstance(g.get(n), int) for g in grades for n in GRADE_COUNTS)
            out.append(("ok" if ok else "FAIL", f"review {k} grades its reviewers: " + ("; ".join(
                f"{g.get('reviewer', '?')} {g.get('model')} at {g.get('effort')}: {g.get('upheld')} of "
                f"{g.get('findings')} upheld, {g.get('overturned')} overturned, {g.get('unique_upheld')} unique"
                for g in grades) or "no grades") + ("" if ok else "; an audit wants one grade for each of "
                                                    + " and ".join(f"{m} at {f}" for m, f in sorted(reviewer_want)))))
    kind = lambda s: str(s.get("agent_type", "")).split(":")[-1]  # noqa: E731
    subs = [s for s in trace.get("subagents") or [] if kind(s) == "architect"]
    arbiters = [s for s in trace.get("subagents") or [] if kind(s) == "arbiter"] if audit else []
    for s, w in [(s, reviewer_want) for s in subs] + [(s, {ARBITER}) for s in arbiters]:
        asked = (s.get("model"), s.get("effort"))
        ok = any(model_matches(m, asked[0]) and asked[1] in (None, f) for m, f in w)
        ran = s.get("ran_on")
        who = f"{kind(s)} '{s.get('description')}'"
        if ran is None:
            out.append(("ok" if ok else "FAIL", f"{who} started on {asked[0]}" + (f" at {asked[1]}" if asked[1] else "")))
            continue
        ok = ok and bool(ran) and all(any(model_matches(m, r[0]) and r[1] == f for m, f in w) for r in ran)
        out.append(("ok" if ok else "FAIL", f"{who} asked for {asked[0]} at {asked[1]}, ran on "
                    + (", ".join(f"{r[0]} at {r[1]} ({r[2]} replies)" for r in ran) or "nothing")))
    if not subs:
        out.append(("??", "no architect subagent in the trace"))
    elif any(s.get("ran_on") is None for s in subs):
        out.append(("--", "what the architects ran on isn't in this trace (agentops records it from 0.1.18)"))
    if audit:
        # each audit: one reviewer on each reviewer setting, and one arbiter
        per = Counter(next((w for w in reviewer_want if model_matches(w[0], s.get("model"))
                            and s.get("effort") in (None, w[1])), None) for s in subs)
        ok = all(per[w] == len(evs) for w in reviewer_want) and len(subs) == len(reviewer_want) * len(evs) \
            and len(arbiters) == len(evs)
        out.append(("ok" if ok else "FAIL", f"{len(evs)} audit(s) started {len(subs)} reviewer(s) ("
                    + ", ".join(f"{per[w]} on {w[0]} at {w[1]}" for w in sorted(reviewer_want))
                    + f") and {len(arbiters)} arbiter(s); each audit wants one reviewer on each and one arbiter"))

    # 4. each report shown to the user, and each finding answered by its id, before the turn ended (a report handed
    # back as a message is shown by the app's "Report from subagent" card; the reply says so)
    steps = digest_steps(text)
    starts = ("CALL Agent", "CALL Skill")  # a review's start: one turn can ask for two
    # the call whose report the session answers: the architect's, or in an audit the arbiter's
    names = {str(s.get("description")) for s in (arbiters if audit else subs)}
    calls = [i for i, s in enumerate(steps) if s[1] == "CALL" and s[2].startswith("CALL Agent")
             and (not names or s[2].partition(": ")[2].split("\n")[0] in names)]

    def report(c):
        """What came back from the architect call at step c: its result, and a hand-back message after it."""
        stop = next((i for i in range(c + 1, len(steps)) if starts_turn(steps[i][1], steps[i][2])
                     or steps[i][2].startswith(starts)), len(steps))
        return "\n".join(s[2] for s in steps[c + 1:stop] if s[1].startswith(("RESULT", "EVENT")))

    for k, e in enumerate(evs, 1):
        ids = [str(f.get("id")) for f in (e.get("data") or {}).get("findings") or [] if f.get("id")]
        # a record the session wrote itself: the command's output holds its event id. One the architect's Stop hook
        # wrote at the turn's end (architect 0.1.21 on) has no such output: find its review by the architect call,
        # the k-th one when there is one per record, or else the one whose report holds the record's finding ids.
        rec = next((i for i, s in enumerate(steps) if s[1] == "RESULT" and e.get("id", "-") in s[2]), None)
        if rec is not None:
            call = next((i for i in range(rec - 1, -1, -1) if steps[i][1] == "CALL"
                         and steps[i][2].startswith("CALL Agent")), None)
        elif len(calls) == len(evs):
            call = calls[k - 1]
        else:
            hits = [c for c in calls if any(i in report(c) for i in ids)]
            call = hits[0] if len(hits) == 1 else None
        if call is None:
            out.append(("??", f"review {k}: " + ("its architect call isn't in the trace digest" if rec is not None
                        else f"its record isn't in the trace digest, and its architect call can't be told apart "
                             f"({len(calls)} architect call(s) for {len(evs)} record(s))")))
            continue
        # the reply to this review runs until the next turn, or the next review's start when one turn asks for two
        mark = call if rec is None else rec
        end = next((i for i in range(mark + 1, len(steps)) if starts_turn(steps[i][1], steps[i][2])
                    or steps[i][2].startswith(starts)), len(steps))
        said = [(i, s[2]) for i, s in enumerate(steps[call + 1:end], call + 1) if s[1] == "AGENT"]
        # and the turn's closing message, the text it ends with, answers every review of that turn: the app keeps
        # words written beside a command only as a short status update, so a full answer reaches the user there
        turn_end = next((i for i in range(call + 1, len(steps)) if starts_turn(steps[i][1], steps[i][2])),
                        len(steps))
        # the closing message is every AGENT step the turn ends with: a Stop hook's re-prompt or the app's ask for
        # visible output can add a one-line summary after it (18 December 4:34 PM), so read back past those
        i = turn_end - 1
        while i >= end and (steps[i][1] == "AGENT" or (steps[i][1] == "USER" and steps[i][2].startswith(HARNESS_TURNS))):
            if steps[i][1] == "AGENT":
                said.append((i, steps[i][2]))
            i -= 1
        said.sort()
        words = "\n".join(t for _, t in said)
        handback = "delivered to you as a message" in next(
            (s[2] for s in steps[call + 1:] if s[1].startswith("RESULT")), "")
        shown = ("Verdict" in words or "card" in words.lower() or "Report from subagent" in words) if handback \
            else "Verdict" in words
        responded = "executor response" in words.lower()
        by_id = responded or bool(ANY_FINDING.search(words))  # began answering findings by id
        answered = [i for i in ids if i in words]
        clipped = " …[+" in words  # the digest keeps 1500 characters of a reply: later ids can be cut off
        if ids:
            all_answered = len(answered) == len(ids) or (by_id and clipped)
        else:
            all_answered = responded or "no findings" in words.lower()
        how = "handed back; " + ("the reply points to its card" if shown else "the reply never points to it") \
            if handback else ("pasted in the reply" if shown else "in the Agent result, not shown")
        miss = ", ".join(i for i in ids if i not in answered)
        if not said:
            reply = "nothing said to the user before the turn ended"
        elif not ids:
            reply = "says it had no findings" if all_answered else "no Executor response"
        elif not miss:
            reply = f"answered {', '.join(answered)}"
        else:
            reply = (f"answered {', '.join(answered)}; " if answered else "") + (
                f"{miss} cut off in the digest after " + ("an Executor response" if responded else "answers by id")
                if all_answered else f"never answered {miss}")
        out.append(("ok" if said and shown and all_answered else "FAIL", f"review {k} shown: report {how}; {reply}"))

    # 5. the plugins the session ran: the newest released, not a cached container's older copies
    market, versions, where = released or (None, {}, None)
    have = trace.get("plugins") or {}
    if not versions:
        out.append(("??", "no marketplace to compare the session's plugins with (pass --plugins-repo)"))
    else:
        got = {n: have.get(f"{n}@{market}", have.get(f"{n}@synced")) for n in versions}
        stale = [f"{n} {got[n] or 'not installed'} (released {v})" for n, v in sorted(versions.items()) if got[n] != v]
        ran = sorted({str((e.get("data") or {}).get("architect")) for e in evs} - {versions.get("architect")})
        if ran:
            stale.append(f"reviews ran architect {', '.join(ran)} (released {versions.get('architect')})")
        out.append(("FAIL" if stale else "ok", ("plugins behind " + where + ": " + "; ".join(stale)) if stale else
                    f"plugins match {where}: " + ", ".join(f"{n} {v}" for n, v in sorted(versions.items()))))
    if trace.get("host") != "cloud":
        out.append(("warn", "not a cloud session: the cloud checkout and the environment's setup script went untested"))
    return out


def fresh_verdict(results):
    s = {r[0] for r in results}
    return "FAIL" if "FAIL" in s else "INCOMPLETE" if "??" in s else "PASS"


def released_versions(plugins_repo):
    """(marketplace name, {plugin: version}, where) from the plugins repo's default branch as the remote has it now."""
    try:
        subprocess.run(["git", "-C", plugins_repo, "fetch", "-q", "origin"], capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        pass
    for ref in ("origin/HEAD", "origin/main"):
        r = git(plugins_repo, "show", f"{ref}:.claude-plugin/marketplace.json", check=False)
        if r.returncode == 0:
            m = json.loads(r.stdout)
            return m.get("name"), {p["name"]: p.get("version") for p in m.get("plugins", [])}, ref
    return None, {}, None


def fetched_versions(trace):
    """The same, from this machine's copy of the session's marketplace, as last fetched: a fallback."""
    for market in sorted({k.partition("@")[2] for k in trace.get("plugins") or {}}):
        path = os.path.expanduser(f"~/.claude/plugins/marketplaces/{market}/.claude-plugin/marketplace.json")
        m = read_json(path)
        if m:
            return market, {p["name"]: p.get("version") for p in m.get("plugins", [])}, f"{path} (as last fetched)"
    return None, {}, None


def cmd_fresh_check(a):
    """Did a fresh session record its architect reviews, numbered, shown and on the right model, with the newest
    plugins? Exits 0 on PASS, 1 on FAIL, 2 when the registry doesn't hold enough to say."""
    reg = registry_path()
    if not a.no_pull:
        pull(reg)
    trace = text = None
    if a.session:
        for p in glob.glob(os.path.join(reg, "traces", "*", "*", safe(a.session) + ".json")):
            trace = read_json(p)
    else:
        since = iso(now() - dt.timedelta(days=a.days))
        best = None
        for t in load_all(reg, "traces", None):
            if (t.get("updated") or "") < since or not t.get("digest"):
                continue
            try:
                body = get_bytes(reg, t["digest"]).decode(errors="replace")
            except (OSError, ValueError):
                continue
            # in the first message only: a session that started or checked the fresh one quotes the marker later on.
            # The check's own prompt ends "Ref: <marker>"; a session briefed to rerun the check can quote the marker
            # in its first message too (18 December), so a first message with "Ref: <marker>" comes first
            first = digest_steps(body)[:1]
            if first and a.marker in first[0][2]:
                rank = (f"Ref: {a.marker}" in first[0][2], t.get("updated") or "")
                if best is None or rank > best:
                    best, trace, text = rank, t, body
    if not trace:
        sys.exit(f"no trace for {a.session or repr(a.marker)} in the registry yet: the session's hook pushes it at "
                 "the end of each turn, so wait for its turn to end, then run this again")
    if text is None and trace.get("digest"):
        try:
            text = get_bytes(reg, trace["digest"]).decode(errors="replace")
        except (OSError, ValueError):
            text = None
    events = [e for e in load_all(reg, "events", None)
              if e.get("type") == "review.run" and e.get("session") == trace.get("id")]
    released = released_versions(a.plugins_repo) if a.plugins_repo else fetched_versions(trace)
    results = fresh_check(trace, text, events, a.reviews, a.mode, released)
    verdict = fresh_verdict(results)
    if not a.session:
        # found by its marker, so a test session: its reviews are left out of `agentops reviews`, metrics and retros
        done = excluded_reviews(load_all(reg, "events", None))
        for e in events:
            if e.get("id") not in done:
                record_event(reg, "review.exclude", {"review": e["id"], "reason": f"fresh-session check ({a.marker})"})
    if a.json:
        print(json.dumps({"session": trace.get("id"), "verdict": verdict, "reviews": [
            {"id": e.get("id"), "at": e.get("at")} for e in sorted(events, key=lambda e: (e.get("at", ""), e.get("id", "")))],
            "checks": [{"status": s, "check": w} for s, w in results]}, indent=2))
    else:
        print(f"fresh-session check: session {trace.get('id')} ({trace.get('host')}, "
              f"trace updated {trace.get('updated')})")
        for s, w in results:
            print(f"{s:4} {w}")
        print(verdict + (f" ({sum(s == 'warn' for s, _ in results)} warning(s))"
                         if any(s == "warn" for s, _ in results) else ""))
    sys.exit({"PASS": 0, "FAIL": 1}.get(verdict, 2))


# ---------------------------------------------------------------- orchestration

TEMPLATE = re.compile(r"\{\{\s*([\w.\-]+)\s*\}\}")


def render(text, ctx):
    def sub(m):
        cur = ctx
        for part in m.group(1).split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                raise KeyError(f"no value for {{{{{m.group(1)}}}}}")
        return cur if isinstance(cur, str) else json.dumps(cur)
    return TEMPLATE.sub(sub, text)


def matches(item, where):
    for k, want in (where or {}).items():
        have = item.get(k) if isinstance(item, dict) else None
        if isinstance(want, list) and have not in want:
            return False
        if not isinstance(want, list) and have != want:
            return False
    return True


def agent_parts(reg, spec):
    r = resolve(reg, spec, "agent")
    meta, body = frontmatter(get_bytes(reg, r["object"]).decode())
    tools = [t.strip() for t in meta.get("tools", "").split(",") if t.strip()]
    return r, body.strip(), tools, meta.get("model")


def run_step_item(reg, run, step, item_key, prompt, agent_spec, cwd, timeout):
    """One headless claude call. Returns a record of what it did."""
    ref, body, tools, model = agent_parts(reg, agent_spec)
    cmd = shlex.split(os.environ.get("AGENTOPS_CLAUDE", "claude")) + [
        "-p", prompt, "--output-format", "json", "--append-system-prompt", body,
        "--permission-mode", "acceptEdits"]
    if tools:
        cmd += ["--allowedTools", " ".join(tools)]
    if model and model != "inherit":
        cmd += ["--model", model]
    env = dict(os.environ, AGENTOPS_RUN_ID=run["id"], AGENTOPS_STEP=step["id"], AGENTOPS_ITEM=item_key)
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        out, code = p.stdout, p.returncode
        err = p.stderr[-2000:]
    except subprocess.TimeoutExpired as e:
        out, code, err = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or ""), \
            -1, "timeout"
    rec = {"item": item_key, "agent": f"{ref['name']}@{ref['version']}", "agent_object": ref["object"],
           "exit": code, "wall_s": round(time.time() - t0, 1)}
    try:
        res = json.loads(out)
        rec.update(session=res.get("session_id"), is_error=res.get("is_error"), cost_usd=res.get("total_cost_usd"),
                   usage=res.get("usage"), output=put_bytes(reg, (res.get("result") or "").encode()))
        rec["result"] = res.get("result") or ""
    except (json.JSONDecodeError, TypeError):
        rec.update(is_error=True, output=put_bytes(reg, (out + "\n--- stderr\n" + err).encode()), result="")
    rec["status"] = "ok" if code == 0 and not rec.get("is_error") else "failed"
    if rec.get("session"):
        # the step's own trace, linked to this run (its transcript may be in any project folder)
        tp = find_transcript(rec["session"])
        if tp:
            with Lock(reg):
                os.environ.update(AGENTOPS_RUN_ID=run["id"], AGENTOPS_STEP=step["id"], AGENTOPS_ITEM=item_key)
                try:
                    build_trace(reg, tp, rec["session"], cwd)
                finally:
                    for k in ("AGENTOPS_RUN_ID", "AGENTOPS_STEP", "AGENTOPS_ITEM"):
                        os.environ.pop(k, None)
    return rec


def cmd_run(a):
    reg = registry_path()
    wref = resolve(reg, a.workflow, "workflow")
    wf = json.loads(get_bytes(reg, wref["object"]))
    inputs = dict(wf.get("defaults") or {})
    for kv in a.input or []:
        k, _, v = kv.partition("=")
        inputs[k] = v
    missing = [k for k in wf.get("inputs", {}) if k not in inputs]
    if missing:
        sys.exit("missing inputs: " + ", ".join(missing) + "\n" +
                 "\n".join(f"  {k}: {d}" for k, d in wf["inputs"].items()))
    t = now()
    run = {"id": t.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6], "workflow": f"{wref['name']}@{wref['version']}",
           "workflow_object": wref["object"], "inputs": inputs, "started": iso(t), "status": "running", "steps": {}}
    rpath = os.path.join(reg, "runs", t.strftime("%Y/%m"), run["id"] + ".json")
    ctx = {"inputs": inputs, "steps": {}, "run": {"id": run["id"]}}
    done = set()
    order = list(wf["steps"])
    print(f"run {run['id']}: {run['workflow']}")
    while order:
        ready = [s for s in order if set(s.get("needs", [])) <= done]
        if not ready:
            sys.exit("workflow steps wait on each other: " + ", ".join(s["id"] for s in order))
        step = ready[0]
        order.remove(step)
        # items: one per foreach value, or per entry of a JSON list (foreach_json), filtered by where
        if "foreach" in step:
            items = step["foreach"] if isinstance(step["foreach"], list) else json.loads(render(step["foreach"], ctx))
        elif "foreach_json" in step:
            path = render(step["foreach_json"], ctx)
            items = read_json(path, [])
        else:
            items = [None]
        items = [i for i in items if i is None or matches(i, step.get("where"))]
        limit = step.get("max_items")
        skipped = len(items) - limit if limit and len(items) > limit else 0
        items = items[:limit] if limit else items
        as_name = step.get("as", "item")
        recs = []
        later = "foreach_json" in step and not os.path.exists(render(step["foreach_json"], ctx))
        print(f"step {step['id']}: " + ("items decided when it runs (from {})".format(render(step["foreach_json"], ctx))
                                         if later and a.dry_run else f"{len(items)} item(s)")
              + (f", {skipped} over max_items left out" if skipped else ""))
        if a.dry_run:
            for i in items:
                c = dict(ctx, **{as_name: i})
                print(f"  [{step['agent']}] " + render(step["prompt"], c).replace("\n", " | ")[:300])
            ctx["steps"][step["id"]] = {"results": [], "result": ""}
            done.add(step["id"])
            continue

        def one(i, step=step, as_name=as_name):
            c = dict(ctx, **{as_name: i})
            key = i if isinstance(i, str) else (i.get("id") if isinstance(i, dict) and "id" in i else json.dumps(i)[:60]
                                                  if i is not None else "-")
            if step.get("setup"):
                s = subprocess.run(render(step["setup"], c), shell=True, capture_output=True, text=True)
                if s.returncode:
                    return {"item": key, "status": "failed", "error": "setup: " + s.stderr.strip()[-500:]}
            cwd = render(step["cwd"], c) if step.get("cwd") else os.getcwd()
            return run_step_item(reg, run, step, key, render(step["prompt"], c), step["agent"], cwd,
                                 step.get("timeout_s", 3600))

        with cf.ThreadPoolExecutor(max(1, min(step.get("max_parallel", 4), len(items) or 1))) as ex:
            for r in ex.map(one, items):
                recs.append(r)
                print(f"  {r['status']:6} {r['item']}  {r.get('wall_s', 0):.0f}s")
        run["steps"][step["id"]] = {"items": [{k: v for k, v in r.items() if k != "result"} for r in recs],
                                    "skipped_over_max": skipped}
        ctx["steps"][step["id"]] = {"results": [r.get("result", "") for r in recs],
                                    "result": "\n\n".join(r.get("result", "") for r in recs)}
        done.add(step["id"])
        write_json(rpath, run)
        if any(r["status"] != "ok" for r in recs) and not step.get("continue_on_error"):
            run["status"] = "failed"
            break
    else:
        run["status"] = "dry-run" if a.dry_run else "ok"
    run["ended"] = iso()
    run["wall_s"] = round((now() - t).total_seconds(), 1)
    if not a.dry_run:
        write_json(rpath, run)
        print(sync(reg, f"run {run['id']}", push=not a.no_push))
    print(f"run {run['id']}: {run['status']}")
    if run["status"] == "failed":
        sys.exit(1)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(prog="agentops", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init")
    p.add_argument("--remote")
    p.add_argument("--path")
    p.set_defaults(fn=cmd_init)
    p = sub.add_parser("put")
    p.add_argument("file")
    p.set_defaults(fn=cmd_put)
    p = sub.add_parser("get")
    p.add_argument("digest")
    p.set_defaults(fn=cmd_get)
    p = sub.add_parser("publish")
    p.add_argument("repo", help="a plugins repo: plugins/<name>/{agents,skills,workflows}")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--allow-unreleased", action="store_true",
                   help="publish even with uncommitted changes or from a branch other than the default")
    p.set_defaults(fn=cmd_publish)
    p = sub.add_parser("ls")
    p.add_argument("kind", nargs="?", choices=KINDS)
    p.add_argument("--all", action="store_true", help="every version, not just the newest")
    p.set_defaults(fn=cmd_ls)
    p = sub.add_parser("show")
    p.add_argument("spec", help="name or name@version")
    p.add_argument("--meta", action="store_true")
    p.set_defaults(fn=cmd_show)
    p = sub.add_parser("diff")
    p.add_argument("a")
    p.add_argument("b")
    p.set_defaults(fn=cmd_diff)
    p = sub.add_parser("trace")
    p.add_argument("--session")
    p.add_argument("--transcript")
    p.add_argument("--cwd")
    p.set_defaults(fn=cmd_trace)
    p = sub.add_parser("effort", help="which model and effort a session actually ran on")
    p.add_argument("session", nargs="?", help="session id (default: this session)")
    p.add_argument("--transcript", help="a transcript's path instead of a session id")
    p.set_defaults(fn=cmd_effort)
    p = sub.add_parser("hook")
    p.add_argument("event", choices=("start", "stop", "end", "archive", "prompt", "agent"))
    p.set_defaults(fn=cmd_hook)
    p = sub.add_parser("stale", help="terminal sessions on this machine that started before a plugin's last update")
    p.set_defaults(fn=cmd_stale)
    p = sub.add_parser("policy", help="show or set the registry's rules (agentops.json)")
    p.add_argument("--trace-repos", nargs="+", action="extend",
                   help='repos whose sessions are traced: "owner/*", "owner/name", "none"; can be repeated')
    p.add_argument("--trace-all", action="store_true", help="trace every session (removes trace_repos)")
    p.set_defaults(fn=cmd_policy)
    p = sub.add_parser("prune", help="remove the traces of sessions the policy doesn't trace")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_prune)
    p = sub.add_parser("doctor", help="check this machine's setup")
    p.set_defaults(fn=cmd_doctor)
    p = sub.add_parser("event")
    p.add_argument("type", help="e.g. mutation.run, redteam.finding, pr.opened")
    p.add_argument("--data", help="JSON object")
    p.add_argument("--data-file", help="a file holding the JSON object (for long data)")
    p.add_argument("--set", nargs="*", action="extend",
                   help="key=value (value parsed as JSON when it can be); can be repeated")
    p.set_defaults(fn=cmd_event)
    p = sub.add_parser("reviews", help="the architect's reviews: findings, verdicts and follow-through")
    p.add_argument("--days", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_reviews)
    p = sub.add_parser("cost", help="what sessions and agents cost at API list prices")
    p.add_argument("--days", type=int, default=7, help="what the registry's sessions spent in the last N days (default 7)")
    p.add_argument("--session", nargs="?", const="", help="one session instead, from its transcript (default: this one)")
    p.add_argument("--transcript", help="a transcript's path instead of a session id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_cost)
    p = sub.add_parser("budget", help="a spending limit for a run in this session (a red-team attack, fuzzing…)")
    p.add_argument("action", nargs="?", default="status", choices=("start", "status", "raise", "stop"))
    p.add_argument("--limit", type=float, help="dollars at API list prices, as the user agreed")
    p.add_argument("--for", dest="technique", default="run", help="what the run is: redteam, fuzz, mutation…")
    p.add_argument("--session", help="another session's id (default: this one)")
    p.set_defaults(fn=cmd_budget)
    p = sub.add_parser("sync")
    p.add_argument("-m", "--message")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(fn=cmd_sync)
    p = sub.add_parser("metrics")
    p.add_argument("--days", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_metrics)
    p = sub.add_parser("run")
    p.add_argument("workflow", help="name or name@version")
    p.add_argument("--input", "-i", nargs="*", action="extend", help="key=value; can be repeated")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("fresh-check", help="check what a fresh session's architect reviews left in the registry")
    who = p.add_mutually_exclusive_group(required=True)
    who.add_argument("--marker", help="a text unique to the session's first message: finds its trace")
    who.add_argument("--session", help="the session's own id (CLAUDE_CODE_SESSION_ID, not the app's session_...)")
    p.add_argument("--reviews", type=int, default=2, help="how many reviews it was asked to run (default 2)")
    p.add_argument("--mode", default="quick", choices=sorted(REVIEW_MODES))
    p.add_argument("--plugins-repo", help="a clone of the plugins repo: its default branch's marketplace is what "
                                          "the session should have run (default: this machine's copy, as last fetched)")
    p.add_argument("--days", type=int, default=3, help="with --marker, how far back to look (default 3)")
    p.add_argument("--no-pull", action="store_true", help="don't pull the registry first")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_fresh_check)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
