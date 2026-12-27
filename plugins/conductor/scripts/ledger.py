#!/usr/bin/env python3
"""The conductor plugin's ledger: one record of what every plugin did, in several places.

  update         import what is new, bring every copy level, and write LEDGER.md and SUMMARY.md
  verify         say which copy lacks which entries. Exit 0 only when every copy was reached and has them all
  check          whether a completed pass covers a commit. Exit 0 only when one does, else say why (1), or what
                 kept it from telling (2)
  find           the entries for a repository, a pull request, a plugin, a file or a span of days
  pass-open      record a pass whose attack is back; prints its id
  pass-complete  record that a pass is done
  add            record anything else a plugin did
  correct        record that an entry is wrong: void, or what it should have said
  copies         where the copies are;  add-copy  one more folder

Nothing here changes or removes an entry. A command that records something writes it to this computer's own copy first,
and only then to the others. Days are this computer's own unless --utc is given; times in the files are UTC.
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys

import copies
import importer
import passes
import render
from copies import NotReached, Trouble, locked
from entries import COMMIT, REPO, Ledger, dumps, new, problems, read_stamp, sealed


def say(*text):
    print(*text, file=sys.stderr)


# ---------------------------------------------------------------- reading, and bringing the copies level

def here(cfg):
    """(what this computer knows, what couldn't be read): its own copy, and the registry's clone. Reads local files
    only, writes nothing, and waits for nothing."""
    everything, notes = Ledger(), []
    for c in copies.copies(cfg):
        if isinstance(c, copies.FolderCopy) and not c.own:
            continue
        try:
            everything.merge(c.reach())
        except NotReached as e:
            notes.append(f"{c.name} not read: {e}")
        if c.ledger is not None and c.lost():
            notes.append(f"{c.name}: {len(c.lost())} damaged, not read as entries: {c.lost()[0]}")
    return everything, notes


def pr_standards_log():
    return os.path.join(os.environ.get("PR_STANDARDS_HOME") or os.path.join(os.path.expanduser("~"), ".pr-standards"), "hook.log")


def level(offline=False):
    """Imports what is new, adds to each copy what it lacks, and writes the two files into each folder. Returns (what
    was done, what wasn't), one line each."""
    done, not_done = [], []
    with locked():
        cfg = copies.config()
    places = copies.copies(cfg)
    registries = [c for c in places if isinstance(c, copies.RegistryCopy)]
    folders = [c for c in places if isinstance(c, copies.FolderCopy)]
    others = [c for c in folders if not c.own]
    for c in [] if offline else registries:  # takes in what other computers recorded
        try:
            c.sync()
            c.away = None
        except NotReached as e:
            c.away = str(e)
    everything, reached = Ledger(), []

    def look(c):
        try:
            everything.merge(c.reach())
            reached.append(c)
        except NotReached as e:
            not_done.append(f"{c.name}: not reached, so skipped: {e}")

    def fill(c):
        def files(c):
            why = render.write(everything, c.path)
            if why:
                not_done.append(f"{c.name}: SUMMARY.md not written: {why}")
        try:
            c.added = c.fill(everything, files)[0] if isinstance(c, copies.FolderCopy) else c.add(c.lacks(everything))
            done.append(f"{c.name}: {c.added} added, {len(c.ledger)} entries")
            not_done.extend(f"{c.name}: damaged, not read as an entry: {d}" for d in c.lost())
        except (NotReached, Trouble) as e:
            not_done.append(f"{c.name}: {e}")

    for c in others:
        look(c)
    with locked():
        mine = [c for c in folders if c.own]
        for c in mine + registries:
            look(c)
        for e in importer.log_entries(pr_standards_log(), cfg["writer"]):
            if e["id"] not in everything:
                everything.add(e)
        for c in mine + registries:  # this computer's first
            if c in reached:
                fill(c)
    for c in others:
        if c in reached:
            fill(c)
    for c in registries:
        if offline:
            not_done.append(f"{c.name}: not sent to GitHub (--offline)")
        elif c in reached:
            if not c.away and c.added:  # otherwise all it has went up at the start, or GitHub just didn't answer
                try:
                    c.sync()
                except NotReached as e:
                    c.away = str(e)
            if c.away:
                not_done.append(f"{c.name}: not on GitHub yet: {c.away}")
    return done, not_done


def record(make, offline=False):
    """Writes one entry to this computer's own copy, then brings the others level. make gets everything this computer
    knows, and gives the entry, or the id of one that already says it."""
    with locked():
        cfg = copies.config()
        own = next((c for c in copies.copies(cfg) if isinstance(c, copies.FolderCopy) and c.own), None)
        if own is None:
            raise Trouble(f"{copies.config_path()} doesn't list this computer's own copy "
                          f"({os.path.join(copies.home(), 'ledger')}): nothing was recorded")
        everything, _ = here(cfg)
        entry = make(everything, cfg["writer"])
        if isinstance(entry, str):
            say("already on record")
        else:
            try:
                own.reach()
                own.add([entry])
            except (NotReached, OSError) as e:
                raise Trouble(f"not recorded: this computer's copy can't be written: {e}") from None
    print(entry if isinstance(entry, str) else entry["id"], flush=True)
    try:
        _, not_done = level(offline)
    except (Trouble, OSError) as e:
        not_done = [str(e)]
    for line in not_done:
        say(line)
    return 0


# ---------------------------------------------------------------- arguments

def full_commit(text, cwd):
    """The full id of a commit: as given, or looked up in the repository this runs in."""
    if COMMIT.match(text.lower()):
        return text.lower()
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--verify", "-q", "--end-of-options", text + "^{commit}"],
                           capture_output=True, text=True, timeout=20)
        found = r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        found = ""
    if not COMMIT.match(found):
        raise Trouble(f"{text} isn't a full commit id, and the repository here doesn't know it")
    return found


def repo_and_pr(a):
    repo, pr = a.repo, None
    if a.pr is not None:
        named, pr = importer.pull_request({"pr": a.pr})
        if pr is None:
            raise Trouble(f"{a.pr} isn't a pull request: give its number or its address")
        if named and repo and not passes.same_repo(named, repo):
            raise Trouble(f"--pr names {named}, and --repo {repo}")
        repo = repo or named
    if repo and not REPO.match(repo):
        raise Trouble(f"{repo} isn't owner/name")
    return repo, pr


def pull(a):
    """The one pull request a command is about, whose repository is this folder's unless it is given."""
    repo, pr = repo_and_pr(a)
    repo = repo or importer.repo_here(os.getcwd())
    if not repo:
        raise Trouble("no --repo given, and this folder has no GitHub remote")
    return repo, pr


def score(text):
    m = re.fullmatch(r"\s*(\d+)\s*(?:/|of)\s*(\d+)\s*", text)
    if not m:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a score such as 14/18")
    return {"caught": int(m.group(1)), "planted": int(m.group(2))}


def fix(text):
    finding, eq, commit = text.partition("=")
    if not eq or not finding.strip() or not commit.strip():
        raise argparse.ArgumentTypeError(f"{text!r} isn't <finding>=<commit>")
    return finding.strip(), commit.strip()


def count(text):
    name, _, n = text.partition("=")
    try:
        value = json.loads(n)
    except ValueError:
        value = None
    if not name.strip() or not importer.number(value):
        raise argparse.ArgumentTypeError(f"{text!r} isn't <name>=<number>")
    return name.strip(), value


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, RecursionError) as e:
        raise Trouble(f"{path} can't be read: {type(e).__name__}: {e}") from None


def refuse(wrong):
    if wrong:
        raise Trouble("not recorded:\n" + "\n".join(f"- {w}" for w in wrong))


# ---------------------------------------------------------------- commands

def cmd_update(a):
    done, not_done = level(a.offline)
    for line in done:
        print(line)
    for line in not_done:
        say(line)
    return 1 if not_done else 0


def cmd_verify(a):
    with locked():
        cfg = copies.config()
    places = copies.copies(cfg)
    everything, reached, bad = Ledger(), [], False
    out = {}

    def look(c, reader):
        nonlocal bad
        try:
            everything.merge(reader())
            reached.append(c)
        except NotReached as e:
            bad = True
            out[c.name] = {"reached": False, "why": str(e)}

    for c in places:  # GitHub first, and without the lock: it can take a while
        if isinstance(c, copies.RegistryCopy):
            look(c, c.reach if a.offline else c.on_github)
    with locked():
        for c in places:
            if isinstance(c, copies.FolderCopy):
                look(c, c.reach)
    conflicts = everything.conflicts()
    for c in reached:
        lacks = sorted({e["id"] for e in c.lacks(everything)})
        out[c.name] = {"reached": True, "entries": len(c.ledger), "lacks": lacks, "damaged": c.lost()}
        bad = bad or bool(lacks or c.lost())
    if a.json:
        print(json.dumps({"copies": out, "entries": len(everything), "conflicts": conflicts}, indent=2))
        return 1 if bad or conflicts else 0
    for c in places:
        o = out[c.name]
        if not o["reached"]:
            print(f"{c.name}: NOT REACHED: {o['why']}")
            continue
        print(f"{c.name}: {o['entries']} of {len(everything)} entries" + (", all there" if not o["lacks"] else
              f"; LACKS {len(o['lacks'])}: " + ", ".join(o["lacks"][:20]) + (" and more (--json names all)" if len(o["lacks"]) > 20 else "")))
        for d in o["damaged"]:
            print(f"  damaged: {d}")
    for i in conflicts:
        print(f"two different versions of {i}")
    print("every copy has every entry" if not bad and not conflicts else "not level: `ledger.py update` adds what is missing")
    return 1 if bad or conflicts else 0


def cmd_check(a):
    repo, pr = pull(a)
    commit = full_commit(a.commit, os.getcwd())
    cfg = copies.read_config()
    if cfg is None:
        with locked():
            cfg = copies.config()
    everything, notes = here(cfg)
    covered, why = passes.check(everything, repo, pr, commit)
    if covered:
        print("covered: " + why[0])
        return 0
    print(f"not covered: {repo} #{pr} at {commit[:12]}")
    for w in why + notes:
        print("- " + w)
    return 1


def day(text, end, utc):
    """The moment a day starts, or the moment after it ends."""
    try:
        d = dt.datetime.strptime(text, "%Y-%m-%d") + dt.timedelta(days=1 if end else 0)
        return d.replace(tzinfo=dt.timezone.utc) if utc else d.astimezone()
    except (ValueError, OverflowError, OSError):
        raise Trouble(f"{text} isn't a day such as 2026-01-31") from None


def about_file(entry, wanted):
    """Whether an entry is about a file: its whole path, its last parts, or a folder it is in (campy/)."""
    wanted = wanted.strip().replace("\\", "/")
    wanted = wanted[2:] if wanted.startswith("./") else wanted
    for f in [*render.as_list(entry.get("files")), *(x.get("file") for x in render.as_list(entry.get("findings"))
                                                     if isinstance(x, dict))]:
        if isinstance(f, str) and (f == wanted or f.endswith("/" + wanted) or wanted.endswith("/") and
                                   (f.startswith(wanted) or "/" + wanted in f)):
            return True
    return False


def cmd_find(a):
    repo, pr = repo_and_pr(a)
    since = day(a.since, False, a.utc) if a.since else None
    until = day(a.until, True, a.utc) if a.until else None
    with locked():
        cfg = copies.config()
    everything, notes = here(cfg)
    stands, by, n = everything.standing(), everything.corrected_by(), 0
    for e in everything.entries():
        if repo and not passes.same_repo(e.get("repo"), repo) or pr and e.get("pr") != pr:
            continue
        if a.plugin and e.get("plugin") not in a.plugin or a.kind and e.get("kind") not in a.kind:
            continue
        if a.file and not any(about_file(e, f) for f in a.file):
            continue
        if since or until:
            at = read_stamp(e.get("at"))
            if at is None or since and at < since or until and at >= until:
                continue
        n += 1
        if a.json:
            print(dumps(dict(e, standing=e["id"] in stands)))
            continue
        t = read_stamp(e.get("at"))
        shown = (t if a.utc else t.astimezone()).strftime("%Y-%m-%d %H:%M") if t else "unknown"
        said = render.standing_text(e, everything, by)
        print("  ".join(x for x in (shown, str(e.get("plugin")), str(e.get("kind")), str(e.get("repo") or ""),
                                    f"#{e['pr']}" if e.get("pr") else "", render.clip(e.get("area") or "", 80),
                                    render.clip(render.result(e), 300), f"[{said}]" if said else "", e["id"]) if x))
    say(f"{n} entries" + ("" if a.json else f"; times are {'UTC' if a.utc else 'this computer’s own'}"))
    for note in notes:
        say(note)
    return 0


def cmd_pass_open(a):
    repo, pr = pull(a)
    given = read_json(a.findings)
    findings = given.get("findings") if isinstance(given, dict) else given
    if not isinstance(findings, list):
        raise Trouble(f"{a.findings} should hold a list of findings: an empty list, [], when the attack found nothing")
    attackers = []
    for text in a.attacker:
        lens, _, model = text.partition(":")
        attackers.append({"lens": lens.strip(), **({"model": model.strip()} if model.strip() else {})})
    fields = {"repo": repo, "pr": pr, "commit": full_commit(a.commit, os.getcwd()), "area": a.area, "size": a.size,
              "attackers": attackers, "findings": findings, "cost_usd": a.cost, "evidence": a.evidence,
              "session": os.environ.get("CLAUDE_CODE_SESSION_ID")}

    def make(everything, writer):
        entry = new(writer, "conductor", passes.OPENED, **fields)
        refuse(passes.opening_problems(entry))
        entry = sealed(dict(entry, counts=passes.opening_counts(dict(entry, findings=findings))))
        return same(everything, entry) or entry
    return record(make, a.offline)


def same(everything, entry):
    """The id of a standing entry that says just what this one does: a command that ran twice records once."""
    def said(e):
        return {k: v for k, v in e.items() if k not in ("id", "at", "sum", "writer", "session", "cost_usd")}
    return next((e["id"] for e in everything.entries() if e.get("kind") == entry["kind"]
                 and e["id"] in everything.standing() and said(e) == said(entry)), None)


def cmd_pass_complete(a):
    final = full_commit(a.final, os.getcwd())
    fixes = [{"finding": f, "commit": full_commit(c, os.getcwd())} for f, c in a.fix or []]
    planted = {k: v for k, v in (("first", a.first), ("after", a.after), ("fresh", a.fresh)) if v}

    def make(everything, writer):
        found = everything.get(a.id)
        if not found or found.get("kind") != passes.OPENED:
            raise Trouble(f"{a.id} isn't a pass this computer knows: `ledger.py update` brings in what others recorded")
        members, void = passes.family(everything, a.id)
        opening = next((e for e in reversed(members) if e["id"] in everything.standing()), None)
        if void or opening is None:
            raise Trouble(f"pass {a.id} was voided")
        wrong = passes.opening_problems(opening)
        refuse([f"its opening entry: {w}" for w in wrong])
        entry = new(writer, "conductor", passes.COMPLETED, **{
            "pass": everything.root(a.id), "repo": opening["repo"], "pr": opening["pr"], "area": opening.get("area"),
            "attacked": opening["commit"], "commit": final, "fixes": fixes, "planted": planted, "cost_usd": a.cost,
            "evidence": a.evidence, "session": os.environ.get("CLAUDE_CODE_SESSION_ID"),
            "follow_up": passes.follow_ups(opening, fixes)})
        refuse(passes.completion_problems(entry, opening))
        already = same(everything, entry)
        if already:
            return already
        other = [e["id"] for e in everything.entries() if e.get("kind") == passes.COMPLETED and e["id"] in everything.standing()
                 and isinstance(e.get("pass"), str) and everything.root(e["pass"]) == everything.root(a.id)]
        if other:
            raise Trouble(f"pass {a.id} was completed already, by {other[0]}, with other results: `correct` that entry")
        return entry
    return record(make, a.offline)


def cmd_add(a):
    if a.kind in (passes.OPENED, passes.COMPLETED):
        raise Trouble(f"{a.kind} is recorded with pass-open and pass-complete, which check it")
    repo, pr = repo_and_pr(a)
    fields = {"repo": repo, "pr": pr, "commit": full_commit(a.commit, os.getcwd()) if a.commit else None, "area": a.area,
              "files": a.file, "counts": dict(a.count or []), "verdict": a.verdict, "severity": a.severity,
              "cost_usd": a.cost, "evidence": a.evidence, "note": a.note,
              "data": read_json(a.data_file) if a.data_file else None,
              "session": os.environ.get("CLAUDE_CODE_SESSION_ID")}

    def make(_, writer):
        entry = new(writer, a.plugin, a.kind, **fields)
        refuse(problems(entry))
        return entry
    return record(make, a.offline)


def cmd_correct(a):
    change = read_json(a.set_file) if a.set_file else None
    if bool(change) == a.void:
        raise Trouble("say either --void, or what it should have said with --set-file")
    fixed = ("id", "at", "writer", "sum", "v", "mapping", "corrects", "void", "kind")
    if change is not None and (not isinstance(change, dict) or any(k in change for k in fixed)):
        raise Trouble("--set-file should hold a JSON object of the fields to change, none of " + ", ".join(fixed))

    def make(everything, writer):
        wrong = everything.get(a.id)
        if not wrong:
            raise Trouble(f"{a.id} isn't an entry this computer knows")
        if wrong.get("void") and not a.void:
            raise Trouble(f"{a.id} only says that another entry is wrong: void it to take that back")
        if a.id not in everything.standing():
            raise Trouble(f"{a.id} no longer stands: correct the entry that took its place")
        if a.void:
            entry = new(writer, "conductor", "correction", corrects=a.id, void=True, note=a.note, repo=wrong.get("repo"),
                        pr=wrong.get("pr"))
        else:
            kept = {k: v for k, v in wrong.items() if k not in fixed and k != "plugin"}
            entry = new(writer, wrong["plugin"], wrong["kind"], **dict(kept, **dict(change, corrects=a.id, note=a.note)))
        if wrong.get("kind") == passes.OPENED and not a.void:
            refuse(passes.opening_problems(entry))
            entry = sealed(dict(entry, counts=passes.opening_counts(dict(entry, findings=entry.get("findings", [])))))
        elif wrong.get("kind") == passes.COMPLETED and not a.void:
            name = entry.get("pass")
            openings = [e for e in passes.family(everything, name)[0] if e["id"] in everything.standing()] if name in everything else []
            refuse(["its pass isn't on record"] if not openings else
                   [w for o in openings for w in passes.completion_problems(entry, o)])
            entry = sealed(dict(entry, follow_up=passes.follow_ups(openings[-1], entry.get("fixes", []))))
        else:
            refuse(problems(entry))
        return entry
    return record(make, a.offline)


def cmd_copies(a):
    with locked():
        cfg = copies.config()
    print(f"writer {cfg['writer']} ({copies.config_path()})")
    for c in cfg["copies"]:
        print(f"{c['name']}: " + (c["path"] if c["kind"] == "folder" else f"agentops' registry, {copies.registry_path() or 'none here'}"))
    return 0


def cmd_add_copy(a):
    path = os.path.abspath(os.path.expanduser(a.path))
    with locked():
        cfg = copies.config()
        if any(c["name"] == a.name for c in cfg["copies"]):
            raise Trouble(f"there is a copy called {a.name} already")
        if any(c["kind"] == "folder" and os.path.realpath(os.path.expanduser(c["path"])) == os.path.realpath(path) for c in cfg["copies"]):
            raise Trouble(f"{path} is a copy already")
        item = {"name": a.name, "kind": "folder", "path": path}
        try:
            item["marker"] = copies.FolderCopy(item, cfg["writer"]).create()
        except OSError as e:
            raise Trouble(f"{path} can't be made ({e.strerror or e}): the folder above it has to be there already") from None
        cfg["copies"].append(item)
        copies.write_whole(copies.config_path(), json.dumps(cfg, indent=2) + "\n")
    print(f"{a.name}: {path}")
    return cmd_update(a)


def dollars(text):
    try:
        value = float(text.lstrip("$"))
    except ValueError:
        value = -1
    if not importer.number(value) or value < 0:
        raise argparse.ArgumentTypeError(f"{text!r} isn't an amount in dollars")
    return value


def parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    def command(name, run, text, network=True):
        c = sub.add_parser(name, help=text, description=text)
        c.set_defaults(run=run)
        if network:
            c.add_argument("--offline", action="store_true", help="leave GitHub alone; the next update catches up")
        return c

    def pr_options(c, needed):
        c.add_argument("--repo", help="owner/name" + ("; this folder's unless given" if needed else ""))
        c.add_argument("--pr", required=needed, help="the pull request's number or address")

    def cost(c):
        c.add_argument("--cost", type=dollars, help="dollars at API list prices")
        c.add_argument("--evidence", help="where the full evidence is")

    command("update", cmd_update, "import what is new and bring every copy level")
    command("verify", cmd_verify, "say which copy lacks which entries").add_argument("--json", action="store_true")
    c = command("check", cmd_check, "whether a completed pass covers a commit", network=False)
    pr_options(c, True)
    c.add_argument("--commit", required=True)
    c = command("find", cmd_find, "look entries up", network=False)
    pr_options(c, False)
    c.add_argument("--plugin", action="append", choices=importer.PLUGINS)
    c.add_argument("--kind", action="append", help="such as redteam.finding")
    c.add_argument("--file", action="append", help="a path, its last part, or a folder ending in /")
    c.add_argument("--since", help="the first day, 2026-01-31")
    c.add_argument("--until", help="the last day")
    c.add_argument("--utc", action="store_true", help="days and times in UTC")
    c.add_argument("--json", action="store_true", help="the whole entries, one a line")
    c = command("pass-open", cmd_pass_open, "record a pass whose attack is back")
    pr_options(c, True)
    c.add_argument("--commit", required=True, help="the commit that was attacked")
    c.add_argument("--size", required=True, choices=passes.SIZES)
    c.add_argument("--attacker", action="append", required=True, metavar="LENS[:MODEL]")
    c.add_argument("--findings", required=True, help="redteam's verified.json, or a list like it: id, severity, verdict")
    c.add_argument("--area", help="what was attacked, in words")
    cost(c)
    c = command("pass-complete", cmd_pass_complete, "record that a pass is done")
    c.add_argument("id", help="the pass's id, from pass-open")
    c.add_argument("--final", required=True, help="the commit the pass ends at")
    c.add_argument("--fix", action="append", type=fix, metavar="FINDING=COMMIT")
    c.add_argument("--first", type=score, required=True, metavar="CAUGHT/PLANTED", help="the first batch's score")
    c.add_argument("--after", type=score, metavar="CAUGHT/PLANTED", help="the same batch, after new tests")
    c.add_argument("--fresh", type=score, required=True, metavar="CAUGHT/PLANTED", help="the fresh batch's first score")
    cost(c)
    c = command("add", cmd_add, "record something else a plugin did")
    pr_options(c, False)
    c.add_argument("--plugin", required=True, choices=importer.PLUGINS)
    c.add_argument("--kind", required=True)
    c.add_argument("--commit")
    c.add_argument("--area")
    c.add_argument("--file", action="append")
    c.add_argument("--count", action="append", type=count, metavar="NAME=NUMBER")
    c.add_argument("--verdict")
    c.add_argument("--severity")
    c.add_argument("--note")
    c.add_argument("--data-file", help="more about it, as JSON")
    cost(c)
    c = command("correct", cmd_correct, "record that an entry is wrong")
    c.add_argument("id")
    c.add_argument("--note", required=True, help="what was wrong with it")
    c.add_argument("--void", action="store_true", help="it didn't happen, or doesn't count")
    c.add_argument("--set-file", help="JSON: the fields that should have been different")
    command("copies", cmd_copies, "where the copies are", network=False)
    c = command("add-copy", cmd_add_copy, "keep a copy in one more folder, such as a cloud drive's")
    c.add_argument("name")
    c.add_argument("path")
    return p


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):  # a Windows console's code page can't hold every character
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    a = parser().parse_args(argv)
    try:
        return a.run(a)
    except (Trouble, ValueError) as e:
        say(f"ledger: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
