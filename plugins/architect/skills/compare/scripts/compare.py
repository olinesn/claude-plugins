#!/usr/bin/env python3
"""The steps of /architect:compare that need no judgement.

    compare.py prepare PROJECT [--ref REF] [--also NAME]... < NEED
        makes the run's folder and prints its path. NEED is what the project is for, 5 lines at most, in general words.
        The names to keep out of searches come from the project itself (its remotes' owners and names, its package's
        name, its README's title, its folder) and from --also (what else people call it). A NEED that holds one of them,
        or one on the owner's lists, is refused
    compare.py copies RUN OTHER [OTHER]
        read-only copies of PROJECT at REF (default: the commit it is on) and of each OTHER (a GitHub OWNER/REPO or
        address, with @BRANCH for another branch than its main one, or a folder), each under a letter given at random.
        Of a GitHub repository it also names the branches changed last: newer work can sit there
    compare.py collect RUN
        saves the reports of this session's profiler and comparer agents in the run's folder, and says what they lack

The run's folder is ~/.claude/architect/comparisons/<date>-<n>/ ($ARCHITECT_COMPARISONS instead, if set). Its name says
nothing of the project, because the searcher sees it. The copies are in the machine's temporary folder. Nothing of a
copied project runs: git fetches one commit into a bare repository, and only its plain files are written out, no links,
none over 2 MB. CLAUDE.md, AGENTS.md, .mcp.json and .claude/ get other names in a copy, or a session that reads beside
them could take them as its own instructions.

Exit 0 when it worked, 1 when it didn't (the reason is printed), 2 on a usage error."""
import argparse, datetime, glob, io, json, os, random, re, subprocess, sys, tarfile, tempfile

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "review", "scripts"))
import web_guard  # noqa: E402

BIG = 2_000_000  # bytes: a larger file is data, not something a profile rests on
INSTRUCTIONS = {"claude.md", "claude.local.md", "agents.md", ".mcp.json"}
GITHUB = re.compile(r"(?:(?:https?://)?(?:www\.)?github\.com/|git@github\.com:)?([\w-]+/[\w.-]+?)(?:\.git)?/?(?:@(\w[\w./-]*))?")
MARKS = ("code", "docs", "inferred")


class Failed(Exception):
    """Its text is what to tell the session."""


def git(*args, cwd=None, data=None, binary=False):
    r = subprocess.run(["git", *(["-C", cwd] if cwd else []), *args], input=data, capture_output=True, timeout=600,
                       env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    if r.returncode:
        raise Failed("git: " + " ".join(r.stderr.decode("utf-8", "replace").split())[:300])
    return r.stdout if binary else r.stdout.decode("utf-8", "replace").strip()


def plain(name):
    return re.sub(r"[\W_]+", "", web_guard.fold(name))


def project_names(folder, also=()):
    """What a search must not call the project: {name: where it comes from}. Generic names (docs, app) are left out:
    they name nothing, and searches need them."""
    names = {}

    def add(name, source):
        name = " ".join((name or "").split())
        if len(plain(name)) > 2 and plain(name) not in web_guard.GENERIC | web_guard.COMMON_REPOS:
            names.setdefault(name, source)
    for n in also:
        add(n, "given")
    for n in web_guard.repository_names(folder):
        add(n, "its repository")
    add(os.path.basename(os.path.realpath(folder)), "its folder")
    for file, rx in (("package.json", r'"name"\s*:\s*"(?:@[\w.-]+/)?([^"]+)"'), ("pyproject.toml", r'(?m)^name\s*=\s*["\']([^"\']+)'),
                     ("Cargo.toml", r'(?m)^name\s*=\s*"([^"]+)'), ("setup.cfg", r"(?m)^name\s*=\s*(\S+)"),
                     ("setup.py", r"""\bname\s*=\s*["']([^"']+)"""), ("go.mod", r"(?m)^module\s+(?:\S*/)?([\w.-]+)")):
        try:
            with open(os.path.join(folder, file), encoding="utf-8", errors="replace") as f:
                m = re.search(rx, f.read(200_000))
        except OSError:
            continue
        add(m and m.group(1), file)
    for path in sorted(glob.glob(os.path.join(folder, "[Rr][Ee][Aa][Dd][Mm][Ee]*"))):
        with open(path, encoding="utf-8", errors="replace") as f:
            text = re.sub(r"<[^>]*>", "", f.read(20_000))
        m = re.search(r"(?m)^#[ \t]+(.+)$|^(\S.*)\n=+[ \t]*$", text)
        if m:  # "Name: what it is", "Name (what it is)", "Name - what it is": the name only
            add(re.split(r"\s*[(:|,\u2013\u2014]|\s+-\s", re.sub(r"[*`_]|!?\[([^\]]*)\]\([^)]*\)", r"\1", m.group(1) or m.group(2)))[0],
                "its README's title")
        break
    return names


def own_repositories(folder):
    """OWNER/REPO of each GitHub remote, a cloud session's proxy to GitHub included."""
    try:
        remotes = git("remote", "-v", cwd=folder).splitlines()
    except Failed:
        return []
    found = [re.search(r"(?:github\.com[/:]|127\.0\.0\.1:\d+/git/)([\w-]+/[\w.-]+?)(?:\.git)?/?$", ln.split()[1])
             for ln in remotes if len(ln.split()) > 1]
    return sorted({m.group(1) for m in found if m})


def new_folder():
    root = os.environ.get("ARCHITECT_COMPARISONS") or os.path.join(web_guard.own_folder(), "comparisons")
    os.makedirs(root, exist_ok=True)
    for n in range(1, 1000):
        path = os.path.join(root, f"{datetime.date.today()}-{n}")
        try:
            os.mkdir(path)
            return path
        except FileExistsError:
            pass
    raise Failed(f"{root} is full")


def prepare(project, ref, also, need):
    folder = os.path.realpath(os.path.expanduser(project))
    if not os.path.isdir(folder):
        raise Failed(f"{project} is no folder")
    top = git("rev-parse", "--show-toplevel", cwd=folder)
    commit = git("rev-parse", "--verify", (ref or "HEAD") + "^{commit}", cwd=top)
    need = "\n".join(ln.strip() for ln in need.strip().splitlines() if ln.strip())
    if not need or len(need.splitlines()) > 5 or len(need) > 1200:
        raise Failed("give the need on standard input: 5 lines at most, 1,200 characters at most")
    names = project_names(top, also)
    try:
        kinds = web_guard.private_kinds([need], top, list(names))
    except web_guard.Unknown as e:
        raise Failed(f"whether the need holds a private name can't be checked: {e}") from None
    if kinds:
        raise Failed(f"the need holds {', '.join(kinds)}: say it in general words")
    path = new_folder()
    with open(os.path.join(path, "run.json"), "w", encoding="utf-8") as f:
        json.dump({"project": top, "ref": ref or "HEAD", "commit": commit, "own": own_repositories(top), "names": list(names),
                   "need": need}, f, indent=1, ensure_ascii=False)
    print(f"Run: {path}\nProject: {top} at {ref or 'HEAD'} ({commit[:9]}, {git('log', '-1', '--format=%cs', commit, cwd=top)})")
    print("Kept out of searches, beside your lists: " + (", ".join(f"{n} ({s})" for n, s in names.items()) or "no name found")
          + "\nIf people call the project something else too, run this again with --also.")


def write_copy(source, ref, folder):
    """The plain files of one commit of source in folder: (commit, its date, files, what was left out or renamed)."""
    with tempfile.TemporaryDirectory(prefix="compare-git-") as bare:
        git("init", "-q", "--bare", bare)
        git("fetch", "-q", "--depth", "1", "--no-tags", "--no-recurse-submodules", source, ref, cwd=bare)
        # a project's own attributes can leave files out of an archive (export-ignore), its tests for one
        os.makedirs(os.path.join(bare, "info"), exist_ok=True)
        with open(os.path.join(bare, "info", "attributes"), "w") as f:
            f.write("* -export-ignore -export-subst\n")
        commit, date = git("log", "-1", "--format=%H %cs", "FETCH_HEAD", cwd=bare).split()
        archive = tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", commit, cwd=bare, binary=True)))
        files, notes = 0, {"links": 0, "over 2 MB": 0, "renamed": []}
        root = os.path.realpath(folder)
        for m in archive:
            if m.issym() or m.islnk():
                notes["links"] += 1
            elif m.isfile() and m.size > BIG:
                notes["over 2 MB"] += 1
            elif m.isfile():
                parts = ["dot-claude" if p.lower() == ".claude" else p for p in m.name.split("/")]
                if parts[-1].lower() in INSTRUCTIONS:
                    parts[-1] += ".txt"
                path = os.path.join(root, *parts)
                if ".." in parts or not os.path.realpath(path).startswith(root + os.sep):
                    raise Failed(f"a file of the project has the path {m.name!r}")
                if "/".join(parts) != m.name:
                    notes["renamed"].append(m.name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as f:
                    f.write(archive.extractfile(m).read())
                os.chmod(path, 0o444)
                files += 1
    if not files:
        raise Failed("it has no files")
    return commit, date, files, notes


def branches(repo):
    """What GitHub says of a repository's branches: (its main one, [(date of the last commit, name)], newest first, without it)."""
    owner, name = repo.split("/")
    query = ("query($o:String!,$n:String!){repository(owner:$o,name:$n){defaultBranchRef{name} refs(refPrefix:\"refs/heads/\","
             "first:100){nodes{name target{... on Commit{committedDate}}}}}}")
    r = subprocess.run(["gh", "api", "graphql", "-f", f"query={query}", "-f", f"o={owner}", "-f", f"n={name}"], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    if r.returncode:
        raise Failed("gh: " + " ".join(r.stderr.split())[:200])
    about = json.loads(r.stdout)["data"]["repository"]
    main = about["defaultBranchRef"]["name"]
    # a stranger chose these names, and the session reads them
    found = [((n["target"] or {}).get("committedDate", "")[:10], n["name"]) for n in about["refs"]["nodes"]
             if n["name"] != main and re.fullmatch(r"\w[\w./-]{0,59}", n["name"])]
    return main, sorted(found, reverse=True)


def load(run):
    try:
        with open(os.path.join(run, "run.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        raise Failed(f"{run} isn't a folder that `compare.py prepare` made") from None


def save(run, about):
    with open(os.path.join(run, "run.json"), "w", encoding="utf-8") as f:
        json.dump(about, f, indent=1, ensure_ascii=False)


def copies(run, others, shuffle=random.shuffle):
    about = load(run)
    if about.get("copies"):
        raise Failed("this run has its copies already: " + ", ".join(c["folder"] for c in about["copies"].values()))
    sources = [("the user's project", "file://" + about["project"], full_ref(about["project"], about["ref"]), None)]
    for other in others:
        folder = os.path.realpath(os.path.expanduser(other))
        if os.path.isdir(folder):
            sources.append((other, "file://" + git("rev-parse", "--show-toplevel", cwd=folder), "HEAD", None))
        else:
            m = GITHUB.fullmatch(other)
            if not m:
                raise Failed(f"{other} is neither a folder nor a GitHub repository (OWNER/REPO)")
            sources.append((m.group(1), f"https://github.com/{m.group(1)}.git",
                            f"refs/heads/{m.group(2)}" if m.group(2) else "HEAD", m.group(2) or ""))
    shuffle(sources)
    root, about["copies"] = os.path.realpath(tempfile.mkdtemp(prefix="compare-")), {}
    for letter, (what, source, ref, branch) in zip("ABC", sources):
        folder = os.path.join(root, letter, "repo")
        os.makedirs(folder)
        try:
            commit, date, files, notes = write_copy(source, ref, folder)
        except Failed as e:
            raise Failed(f"{what}: {e}") from None
        about["copies"][letter] = {"what": what, "folder": folder, "commit": commit, "date": date}
        print(f"{letter}: {what}, {commit[:9]} of {date}, {files} files in {folder}")
        for note, n in notes.items():
            if n:
                print(f"   {note}: " + (", ".join(n[:8]) if isinstance(n, list) else f"{n} left out"))
        if branch is not None:  # on GitHub
            about["copies"][letter].update(branch_facts(what, branch))
    save(run, about)
    print("The letters were given at random. Don't tell an agent which project is the user's.")


def branch_facts(repo, branch):
    """Prints which branch was copied and which others changed last, and gives them for run.json."""
    try:
        main, others = branches(repo)
    except (Failed, OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        print(f"   which branches it has isn't known: {e}")
        return {"branch": branch} if branch else {}
    others = [(date, name) for date, name in others if name != branch][:5]
    if branch and branch != main:
        others.insert(0, ("the main one", main))
    print(f"   copied: its branch {branch or main}. " + ("Others, changed last: " + ", ".join(f"{name} ({date})" for date, name in others)
                                                       if others else "It has no other"))
    return {"branch": branch or main, "other branches": [f"{name} ({date})" for date, name in others]}


def full_ref(folder, ref):
    """A ref by its whole name: a fetch doesn't find origin/main by its short one, nor a bare commit."""
    if ref == "HEAD":
        return ref
    name = git("rev-parse", "--symbolic-full-name", ref, cwd=folder)
    if not name:
        raise Failed(f"{ref} is no branch or tag of the project")
    return name


# ---------------------------------------------------------------- the agents' reports

def blocks(entry):
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


def last_words(entries):
    """An agent's report: its last message, or what it handed back with a tool. None while it is at work."""
    said = [e for e in entries if e.get("type") == "assistant"]
    if not said:
        return None
    last = [b for e in said if e["message"].get("id") == said[-1]["message"].get("id") for b in blocks(e)]
    for b in last:
        if b.get("type") == "tool_use":
            return b["input"].get("message") if b["name"] == "SubagentHandback" else None
    return "\n".join(b["text"] for b in last if b.get("type") == "text") or None


def agents(transcript):
    """[(kind, brief, report)] of the session's profilers and comparers, oldest first."""
    out = []
    for path in sorted(glob.glob(os.path.join(transcript[:-len(".jsonl")], "subagents", "agent-*.jsonl")), key=os.path.getmtime):
        try:
            with open(path[:-len(".jsonl")] + ".meta.json", encoding="utf-8") as f:
                kind = str(json.load(f).get("agentType", "")).split(":")[-1]
        except (OSError, ValueError):
            continue
        if kind not in ("profiler", "comparer"):
            continue
        entries = []
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    continue
        first = next((e for e in entries if e.get("type") == "user"), {})
        out.append((kind, "\n".join(str(b.get("text", "")) for b in blocks(first)), last_words(entries)))
    return out


def marked(report, mark):
    """How many statements have this mark: [code], and [code: file.py, main] or [docs, code] too."""
    return len(re.findall(rf"\[(?:\w+,? )*{mark}\b[^\]]*\]", report))


def lacks(kind, report, headings):
    """What a report should have and hasn't."""
    out = []
    if kind == "profiler":
        out += [f"heading {n}" for n in range(1, headings + 1) if not re.search(rf"(?m)^#+[ \t]*{n}\b", report)]
        out += [w for w in ("Decisions a newcomer might not expect", "Problems this project had to fight") if w.lower() not in
                report.lower()]
        out += [] if marked(report, "code") else ["any statement marked [code]"]
    else:
        out += [w for w in ("The differences that matter most", "Same in both", "Gaps in both", "What I could not judge")
                if w.lower() not in report.lower()]
    return out


def collect(run, transcript):
    about = load(run)
    if not transcript:
        session = os.environ.get("CLAUDE_CODE_SESSION_ID") or "-"
        config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
        found = glob.glob(os.path.join(config, "projects", "*", session + ".jsonl"))
        if not found:
            raise Failed("this session's transcript wasn't found: give it with --transcript")
        transcript = max(found, key=os.path.getmtime)
    try:
        with open(os.path.join(run, "headings.md"), encoding="utf-8") as f:
            headings = len(re.findall(r"(?m)^\d+\.", f.read()))
    except OSError:
        headings = 0
    saved, bad = {}, []
    for kind, brief, report in agents(transcript):
        m = re.search(r"(?m)^Projects?:[ \t]*([ABC](?:[ \t]*(?:,|and)[ \t]*[ABC])*)[ \t]*$", brief)
        if run not in brief or not m:
            continue
        name = ("profile-" if kind == "profiler" else "comparison-") + "".join(re.findall("[ABC]", m.group(1))) + ".md"
        saved[name] = (kind, report)  # one that was started again counts
    for name, (kind, report) in sorted(saved.items()):
        if not report:
            bad.append(f"{name}: the agent has no report yet, or stopped without one")
            continue
        with open(os.path.join(run, name), "w", encoding="utf-8") as f:
            f.write(report.strip() + "\n")
        print(f"{os.path.join(run, name)}: {len(report.split()):,} words" + (", statements marked " + ", ".join(
            f"[{m}] {marked(report, m)}" for m in MARKS) if kind == "profiler" else ""))
        bad += [f"{name} lacks {what}" for what in lacks(kind, report, headings)]
    if not saved:
        bad.append("no profiler or comparer of this session was started for this run")
    bad += [f"profile-{c}.md isn't there yet" for c in about.get("copies", {}) if not os.path.exists(os.path.join(run, f"profile-{c}.md"))
            and f"profile-{c}.md" not in saved]
    if bad:
        raise Failed("\n".join(bad))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="what", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("project")
    p.add_argument("--ref")
    p.add_argument("--also", action="append", default=[])
    p = sub.add_parser("copies")
    p.add_argument("run")
    p.add_argument("other", nargs="+")
    p = sub.add_parser("collect")
    p.add_argument("run")
    p.add_argument("--transcript")
    a = ap.parse_args(argv)
    try:
        if a.what == "prepare":
            prepare(a.project, a.ref, a.also, sys.stdin.read())
        elif a.what == "copies":
            if len(a.other) > 2:
                ap.error("one or two other projects")
            copies(os.path.realpath(a.run), a.other)
        else:
            collect(os.path.realpath(a.run), a.transcript)
    except (Failed, OSError, subprocess.TimeoutExpired, tarfile.TarError) as e:
        print(e if isinstance(e, Failed) else f"{type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
