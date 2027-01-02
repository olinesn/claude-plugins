#!/usr/bin/env python3
"""The conductor plugin's ledger: one record of what every plugin did, in several places.

  update         import what is new, bring every copy level, and write LEDGER.md and SUMMARY.md
  verify         say which copy lacks which entries, or files that they keep. Exit 0 only when every copy was reached
                 and has them all
  check          whether a completed pass covers a commit. Exit 0 only when one does, else say why (1), or what
                 kept it from telling (2)
  find           the entries for a repository, a pull request, a plugin, a file or a span of days
  pass-open      record a pass whose attack is back; prints its id
  pass-complete  record that a pass is done;  pass-lines  its two lines for "Checks run"
  add            record anything else a plugin did
  correct        record that an entry is wrong: void, or what it should have said
  accept-damage  record that a damaged line, which nothing can restore, is lost
  copies         where the copies are, and when each was last level;  add-copy  one more folder
  auto           what the plugin's Stop hook runs in the background: an update that notes how it went

Nothing here changes or removes an entry, or a file that one keeps. A command that records something writes it to this
computer's own copy first, and only then to the others. Nothing is ever written to a git repository or sent to GitHub:
a folder inside a git working tree is refused. Days are this computer's own unless --utc is given; times in the files are UTC.
"""
import argparse
import contextlib
import datetime as dt
import json
import os
import re
import subprocess
import sys

import copies
import decide
import evidence
import importer
import passes
import render
from copies import NotReached, Trouble, locked
from entries import (ACCEPTED, COMMIT, REPO, Ledger, chosen, digest_of_line, imported, line_of, new, now, problems,
                     read_stamp, sealed, stamp)


def say(*text):
    print(*text, file=sys.stderr)


# ---------------------------------------------------------------- reading, and bringing the copies level

def own_copy(cfg):
    own = next((c for c in copies.copies(cfg) if c.own), None)
    if own is None:
        raise Trouble(f"{copies.config_path()} doesn't list this computer's own copy ({os.path.join(copies.home(), 'ledger')}): "
                      "nothing was read or recorded")
    return own


def here(cfg):
    """(what this computer knows, what couldn't be read): its own copy, and the registry's clone. Reads local files
    only, writes nothing, and waits for no network."""
    everything, notes, own = Ledger(), [], own_copy(cfg)
    try:
        everything.merge(own.reach())
        notes += [f"{own.name}: damaged, not read as an entry: {d}" for d in own.lost()]
    except NotReached as e:
        notes.append(f"{own.name} not read: {e}")
    try:
        reg = importer.registry_path()
        found, unread = importer.from_clone(reg, copies.seconds("CONDUCTOR_REBASE_WAIT", 10)) if reg else ([], [])
        everything.merge(carried(everything, found))
        notes += [f"the registry: {n} can't be read" for n in unread]
    except importer.NoRegistry as e:
        notes.append(f"the registry not read: {e}")
    return everything, notes


def carried(everything, found):
    """Imported entries, each with the run's files that an earlier version of it already keeps."""
    out = Ledger()
    for e in found:
        held = [v for v in everything.versions.get(e["id"], {}).values() if evidence.files_of(v)]
        if held and not evidence.files_of(e):
            e = sealed(dict(e, evidence=chosen(held)["evidence"]))
        out.add(e)
    return out


def pr_standards_log():
    return os.path.join(os.environ.get("PR_STANDARDS_HOME") or os.path.join(os.path.expanduser("~"), ".pr-standards"), "hook.log")


def take(own, given):
    """Copies a run's files into this computer's own store, to wait there for their entry. Without the lock, and given up
    when the folder they are in stops answering: nobody else has to wait for it."""
    try:
        return copies.in_time(lambda beat: evidence.Taken(own.path, given, beat), copies.seconds("CONDUCTOR_FOLDER_WAIT", 30))
    except OSError as e:
        raise evidence.Refused(f"{type(e).__name__}: {e.strerror or e}") from None


def write_with_files(own, entry, taken):
    """Gives the files their place and writes the entry, with the lock held. When the write fails, what is in the copy
    decides: a disk can take the line and then not confirm it, and then the files stay. Returns a word about that."""
    taken.settle(entry)  # the files first: an entry never says it keeps what isn't there
    try:
        own.add([entry])
    except OSError as e:
        there = own.wrote(entry)
        if there:
            return f"written, though the disk didn't confirm it: {e.strerror or e}"
        if there is False:
            taken.drop(undo=True)
        raise
    return None


def keep_run_files(own, everything, not_done):
    """Gives the imported entries whose runs left their files on this computer a version that keeps those files: from the
    run's folder, or from this copy, when only the line that named them was lost. Returns how many it gave. One run whose
    files can't be kept doesn't stop the others."""
    n = 0
    for e in everything.entries():
        if not imported(e) or evidence.files_of(e):
            continue
        folder, taken = importer.here_on_disk(e), None
        try:
            found = evidence.left_behind(own.path, e)
            taken = take(own, [folder]) if folder and not found else None
            if not found and not taken:
                continue
            with locked():
                own.ledger, own.damaged = own.read()
                now = own.ledger.get(e["id"]) or e
                if not evidence.files_of(now):  # else another command kept them meanwhile
                    now = sealed(dict(now, evidence=found or taken.field(e["id"])))
                    word = own.add([now]) and None if found else write_with_files(own, now, taken)
                    not_done.extend([f"{e['id']}: {word}"] if word else [])
                    n += 1
                everything.add(now)
        except (evidence.Refused, NotReached, Trouble, OSError) as why:
            not_done.append(f"{e['id']}: its run's files aren't kept: {why}")
        finally:
            if taken:
                taken.drop()
    return n


def level(offline=False, deep=False):
    """Imports what is new, adds to each copy what it lacks, and writes the two files into each folder. Returns (what
    was done, what wasn't), one line each, and notes how each copy went."""
    done, not_done, names = bring_level(offline, deep)
    results = dict.fromkeys([*names, copies.IMPORT])
    for line in not_done:
        name = next((n for n in sorted(names, key=len, reverse=True) if line.startswith(n + ": ")), None)
        said = line[len(name) + 2:] if name else line
        results[name or copies.IMPORT] = results[name or copies.IMPORT] or said
    try:
        copies.note(results)
    except (Trouble, OSError) as e:
        not_done.append(f"how this went can't be noted: {e}")
    return done, not_done


def bring_level(offline, deep):
    """level()'s work. Returns its two lists, and the copies' names."""
    done, not_done = [], []
    with locked():
        cfg = copies.config()
    places = copies.copies(cfg)
    everything, reached, imports, reg = Ledger(), [], [], None
    try:
        reg = importer.registry_path()
        if not reg:
            done.append("no agentops registry on this computer: nothing to import from one")
        elif not offline:
            found, unread = importer.from_github(reg, copies.seconds("CONDUCTOR_FETCH_WAIT", 60))
            imports += found
            not_done += [f"the registry on GitHub: {n} can't be read" for n in unread]
    except importer.NoRegistry as e:
        not_done.append(f"the registry: {'only its clone here was read: ' if reg else 'not read: '}{e}")

    def look(c):
        try:
            everything.merge(c.reach())
            reached.append(c)
        except NotReached as e:
            not_done.append(f"{c.name}: not reached, so skipped: {e}")

    def files(c, beat):  # from what the folder holds now, which can be more than this command read at its start
        why = render.write(c.ledger, c.path, shared=not c.own)
        beat()
        return why

    def fill(c, again=False):
        try:
            added, why = c.fill(everything, files)
            if again:
                return
            done.append(f"{c.name}: {added} added, {len(c.ledger)} entries")
            (done if why == render.UNLISTED else not_done).extend([f"{c.name}: SUMMARY.md not written: {why}"] if why else [])
        except (NotReached, Trouble) as e:
            not_done.append(f"{c.name}: {e}")

    others = [c for c in places if not c.own]
    for c in others:
        look(c)
    with locked():
        for c in places:
            if c.own:
                look(c)
        if reg:
            try:
                found, unread = importer.from_clone(reg, copies.seconds("CONDUCTOR_REBASE_WAIT", 10))
                imports += found
                not_done += [f"the registry: {n} can't be read" for n in unread]
            except importer.NoRegistry as e:
                not_done.append(f"the registry's clone: {e}")
        everything.merge(carried(everything, imports))
        try:
            for e in importer.log_entries(pr_standards_log(), cfg["writer"]):
                if e["id"] not in everything:
                    everything.add(e)
        except OSError as e:
            not_done.append(f"pr-standards' log can't be read: {e.strerror or e}")
        for c in reached:
            if c.own:
                fill(c)
    for c in reached:
        if c.own and keep_run_files(c, everything, not_done):
            with locked():
                fill(c, again=True)
    for c in others:
        if c in reached:
            fill(c)
    for c in reached:  # the files that entries keep, each way
        not_done.extend(f"{c.name}: damaged, not read as an entry: {d}" for d in c.lost())  # now that all it lacked is back
        try:
            came, still = c.bring_evidence(everything, [o for o in reached if o is not c], deep)
            done.extend([f"{c.name}: {came} evidence files copied in"] if came else [])
            not_done.extend(f"{c.name}: evidence not there: {line}" for line in still)
        except (NotReached, Trouble) as e:
            not_done.append(f"{c.name}: evidence: {e}")
    return done, not_done, [c.name for c in places]


def record(make, offline=False, files=None):
    """Writes one entry, and the files it keeps, to this computer's own copy, then brings the others level. make gets
    everything this computer knows, and gives the entry, or the id of one that already says it."""
    with locked():
        own = own_copy(copies.config())
        try:
            own.reach()
        except NotReached as e:
            raise Trouble(f"not recorded: this computer's copy can't be used: {e}") from None
    try:
        taken = take(own, files) if files else None
    except (evidence.Refused, NotReached) as e:
        raise Trouble(f"not recorded: the evidence can't be kept: {e}") from None
    word = None
    try:
        with locked():
            cfg = copies.config()
            everything, _ = here(cfg)
            entry = make(everything, cfg["writer"], taken)
            if isinstance(entry, str):
                say("already on record")
            else:
                own.reach()
                if taken:
                    word = write_with_files(own, entry, taken)
                else:
                    try:
                        own.add([entry])
                    except OSError as e:
                        if not own.wrote(entry):
                            raise
                        word = f"written, though the disk didn't confirm it: {e.strerror or e}"
    except (NotReached, OSError) as e:
        raise Trouble(f"not recorded: this computer's copy can't be written: {e}") from None
    finally:
        if taken:
            taken.drop()
    print(entry if isinstance(entry, str) else entry["id"], flush=True)
    if word:
        say(word)
    if os.environ.get("CLAUDE_CODE_REMOTE"):
        say("this is a cloud session: what is recorded here is gone when it ends, and nothing else keeps it")
    try:
        _, not_done = level(offline)
    except (Trouble, OSError) as e:
        not_done = [str(e)]
    for line in not_done:
        say(line)
    return 0


def new_entry(writer, taken, plugin, kind, **fields):
    """A new entry with the evidence taken for it, or a word that there was none."""
    entry = new(writer, plugin, kind, **fields)
    return sealed(dict(entry, evidence=taken.field(entry["id"]) if taken else {"none": "none was given"}))


# ---------------------------------------------------------------- arguments

def full_commit(text, cwd):
    """The full id of a commit: as given, or looked up in the repository this runs in."""
    if COMMIT.match(text.lower()):
        return text.lower()
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--verify", "-q", "--end-of-options", text + "^{commit}"],
                           capture_output=True, text=True, timeout=20, env=importer.git_env())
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


def review(text):
    what, _, n = text.partition("=")
    if what not in passes.REVIEWS or not re.fullmatch(r"\d{1,4}", n):
        raise argparse.ArgumentTypeError(f"{text!r} isn't fixes=<how many findings it had>, or final=<how many>")
    return what, int(n)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, RecursionError) as e:
        raise Trouble(f"{path} can't be read: {type(e).__name__}: {e}") from None


def held_files(base, commit, scope=None, since=None, release=None):
    """What a pass answers for at a commit, looked up in this folder's checkout. The base is kept by its full name, which
    stays the same branch; a name such as HEAD~3 would be another commit later, so then the commit itself is kept. since:
    the commit that the pass attacked from; the files that it leaves to an earlier pass are kept too (see passes.py).
    release: for a pass on one area before a release, (the last release, the area)."""
    try:
        top = decide.top_of(os.getcwd())
        held = decide.held_since(top, base, commit, *release) if release else decide.held(top, base, commit, scope)
        if since:
            was = decide.commit_of(top, since)
            began, then = (decide.states(top, c, held["files"]) for c in (decide.parted(top, decide.commit_of(top, base), was), was))
            held["left"] = {"since": since, "files": [p for p, what in held["files"].items() if then[p] == what or then[p] != began[p]]}
        return dict(held, ref=decide.full_name(top, base) or decide.commit_of(top, base))
    except decide.CantTell as e:
        raise Trouble(f"not recorded: which files the pass answers for can't be told here: {e}") from None


def held_at_end(opening, commit, fixes, base=None):
    """What the pass that this entry opened answers for at its final commit. fixes: as its completed entry has them; base: what
    the pull request goes into by now."""
    was = opening["held"]
    base = base or was["ref"]
    if was["scope"] != "area":
        return held_files(base, commit, was["scope"], opening.get("since"))
    try:
        top = decide.top_of(os.getcwd())
        held = decide.held_after(top, base, commit, was, opening["commit"], [f["commit"] for f in fixes])
        return dict(held, ref=decide.full_name(top, base) or decide.commit_of(top, base))
    except decide.CantTell as e:
        raise Trouble(f"not recorded: which files the pass answers for can't be told here: {e}") from None


def fix_problems(done):
    """What keeps a completed pass's fixes from being ones, by this folder's checkout: its final commit has to hold each,
    and the attacked one mustn't. One that says nothing of its files can come from anywhere, so it isn't looked up."""
    if not done.get("held"):
        return []
    try:
        top, out = decide.top_of(os.getcwd()), []
    except decide.CantTell as e:
        return [f"whether its fixes are ones can't be told here: {e}"]
    for f in done.get("fixes", []):
        said = f"it says that {f['finding']} was fixed by {f['commit'][:12]}, and "
        if not decide.holds(top, done["commit"], f["commit"]):
            out.append(said + f"the final commit {done['commit'][:12]} doesn't hold that one here")
        elif decide.holds(top, done["attacked"], f["commit"]):
            out.append(said + f"the attacked commit {done['attacked'][:12]} holds that one already")
    return out


def seen_here(base, folder=None):
    """passes.check's way to look files up: in this folder's checkout, or another's. base is what the pull request goes into now, when
    that isn't what it was at the pass."""
    def seen(done, commit, others):
        held, from_ = done["held"], base or done["held"]["ref"]
        try:
            top = decide.top_of(folder or os.getcwd())
            commit = decide.commit_of(top, commit)
            if not others:
                return decide.states(top, commit, held["files"]), ""
            left = decide.parted(top, decide.commit_of(top, from_), commit)
            if left == commit or decide.holds(top, left, done["attacked"]):
                from_ = held["base"]  # that branch has the attacked change by now: tell what it changed from where it began
            now = decide.held(top, from_, commit, held["scope"])["files"]
            return {**decide.states(top, commit, held["files"]), **now}, f"against {from_}"
        except decide.CantTell as e:
            return None, f"what its files are there can't be looked up here: {e}"
    return seen


def own_entries():
    """(what this computer's own copy holds, its damaged lines): a pass, and what corrects one, is never in the registry."""
    cfg = copies.read_config()
    own = own_copy(cfg) if cfg else None
    try:
        return (own.reach(), own.lost()) if own else (Ledger(), [])
    except NotReached as e:
        raise Trouble(f"can't tell: this computer's copy can't be read: {e}") from None


def not_attacked(repo, top, then, now):
    """passes.not_attacked() from what this computer knows, for decide.py's --release. CantTell when it can't say."""
    def was(base, files):
        try:
            return decide.states(top, decide.commit_of(top, base), files)
        except decide.CantTell:
            return None
    try:
        known, lost = own_entries()
    except Trouble as e:
        raise decide.CantTell(str(e)) from None
    gaps, said = passes.not_attacked(known, repo, then, now, was, lambda newer, older: decide.holds(top, newer, older), seen_here(None, top))
    if lost and now and not gaps:
        raise decide.CantTell("passes cover it, but there are damaged lines, and one could be a correction of them: " + "; ".join(lost))
    return gaps, said + (["there are damaged lines, and one could be a correction of a pass that is counted here, so what is covered by it "
                          "isn't certain: " + "; ".join(lost)] if lost and now else [])


def refuse(wrong):
    if wrong:
        raise Trouble("not recorded:\n" + "\n".join(f"- {w}" for w in wrong))


# ---------------------------------------------------------------- commands

def cmd_update(a):
    done, not_done = level(a.offline, getattr(a, "deep", False))
    for line in done:
        print(line)
    for line in not_done:
        say(line)
    return 1 if not_done else 0


def cmd_auto(_):
    """What the Stop hook starts. Nobody reads what it prints: how it went is in state.json, and when nothing gets there
    for three days, the hook says that."""
    alone = locked("lock-auto", wait=0)
    try:
        alone.__enter__()
    except Trouble:  # another one is at work
        return 0
    try:
        level()
        return 0
    except Exception as e:  # anything at all: otherwise nobody would hear of it
        copies.note({copies.UPDATE: f"{type(e).__name__}: {e}"}, every=False)
        return 1
    finally:
        alone.__exit__(None, None, None)


def cmd_verify(a):
    with locked():
        cfg = copies.config()
    places, everything, out = copies.copies(cfg), Ledger(), {}
    for c in places:
        with locked() if c.own else contextlib.nullcontext():
            try:
                everything.merge(c.reach())
            except NotReached as e:
                out[c.name] = {"reached": False, "why": str(e)}
    conflicts = everything.conflicts()
    try:
        names_known = render.private_names() is not None
    except render.NoList:
        names_known = False
    for c in places:
        if c.name in out:
            continue
        try:
            files = [f"{e['id']}: {rel}: {why}" for e, bad in c.evidence_wrong(everything, deep=True) for rel, why in bad.items()]
            behind = c.in_time(lambda beat, c=c: c.behind(names_known))
            out[c.name] = {"reached": True, "behind": behind, "entries": len(c.ledger), "lacks": sorted({e["id"] for e in c.ledger.missing(everything)}),
                           "damaged": c.lost(), "evidence": files}
            out[c.name]["unnamed"], out[c.name]["strays"] = c.strays(everything)
        except NotReached as e:
            out[c.name] = {"reached": False, "why": str(e)}
    level_now = not conflicts and all(o["reached"] and not o["lacks"] and not o["damaged"] and not o["evidence"]
                                      and not o["behind"] and not o["unnamed"] for o in out.values())
    if a.json:
        print(json.dumps({"copies": out, "entries": len(everything), "conflicts": conflicts}, indent=2))
        return 0 if level_now else 1
    kept = sum(len(evidence.files_of(e)) for e in everything.entries())
    for c in places:
        o = out[c.name]
        if not o["reached"]:
            print(f"{c.name}: NOT REACHED: {o['why']}")
            continue
        print(f"{c.name}: {o['entries']} of {len(everything)} entries" + (", all there" if not o["lacks"] else
              f"; LACKS {len(o['lacks'])}: " + ", ".join(o["lacks"][:20]) + (" and more (--json names all)" if len(o["lacks"]) > 20 else "")))
        print(f"  evidence: {kept - len(o['evidence'])} of {kept} files as their entries say")
        for line in o["evidence"][:20]:
            print(f"  LACKS {line}")
        if len(o["evidence"]) > 20:
            print(f"  and {len(o['evidence']) - 20} more (--json names all)")
        for d in o["damaged"]:
            print(f"  damaged: {d}")
        for i, name in o["unnamed"].items():
            print(f"  LACKS the line that names the files of {i}, which are in {evidence.STORE}/{name}")
        for name in o["strays"]:
            print(f"  note: no entry names the files in {evidence.STORE}/{name}: a command stopped before it wrote one")
        for name in o["behind"]:
            print(f"  {name} doesn't say what the entries do")
    for i in conflicts:
        print(f"two different versions of {i}")
    print("every copy has every entry, and its evidence" if level_now else
          "not level: `ledger.py update --deep` adds what another copy has, and writes the files again")
    return 0 if level_now else 1


def cmd_check(a):
    repo, pr = pull(a)
    commit = full_commit(a.commit, os.getcwd())
    known, lost = own_entries()
    covered, why = passes.check(known, repo, pr, commit, seen_here(a.base))
    if covered and not lost:
        print("covered: " + why[0])
        return 0
    if covered:
        print(f"can't tell: {why[0]}, but there are damaged lines, and one could be a correction of it. `ledger.py update` "
              "restores what another copy has; `accept-damage` says that a line is lost for good")
    else:
        print(f"not covered: {repo} #{pr} at {commit[:12]}")
    for w in ([] if covered else why) + [f"damaged, not read as an entry: {d}" for d in lost]:
        print("- " + w)
    return 2 if covered else 1


def day(text, end, utc):
    """The moment a day starts, or the moment after it ends."""
    try:
        d = dt.datetime.strptime(text, "%Y-%m-%d") + dt.timedelta(days=1 if end else 0)
        return d.replace(tzinfo=dt.timezone.utc) if utc else d.astimezone()
    except (ValueError, OverflowError, OSError):
        raise Trouble(f"{text} isn't a day such as 2026-01-31") from None


def about_file(entry, wanted):
    """Whether an entry is about a file: its whole path, its last parts, or a folder it is in (campy/)."""
    def forward(path):  # a path recorded on Windows has \\ between its parts
        return path.replace("\\", "/")
    wanted = forward(wanted.strip())
    wanted = wanted[2:] if wanted.startswith("./") else wanted
    for f in [*render.as_list(entry.get("files")), *(x.get("file") for x in render.as_list(entry.get("findings"))
                                                     if isinstance(x, dict))]:
        if isinstance(f, str):
            f = forward(f)
            if f == wanted or f.endswith("/" + wanted) or wanted.endswith("/") and (f.startswith(wanted) or "/" + wanted in f):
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
            print(line_of(dict(e, standing=e["id"] in stands)))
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
    return 1 if notes else 0


def without_folder(value, given):
    """A finding's fields, where a path into the evidence given is written as the place it has in the ledger, and any
    other test's path is left out: an entry doesn't point at a folder that will be gone."""
    given = [os.path.abspath(os.path.expanduser(p)) for p in given]
    one = len(given) == 1 and os.path.isdir(given[0])

    def forward(path):  # Windows takes both separators, and Git Bash there writes a path with both
        return path.replace("\\", "/")
    names = {forward(r): "" if one else os.path.basename(p) for p in given for r in (os.path.realpath(p), p)}
    # the folder's own path: not a part of a longer name, before it or after
    root = re.compile(r"(?<![\w.~/\\-])(%s)(?:[/\\]([^\s'\"`,;)\]]*)|(?![\w.-]))" % "|".join(
        re.escape(r).replace("/", r"[/\\]") for r in sorted(names, key=len, reverse=True))) if names else None

    def place(m):
        return "/".join(x for x in (names[forward(m.group(1))], forward(m.group(2) or "")) if x) or "."

    def told(v):
        if isinstance(v, dict):
            v = {k: told(x) for k, x in v.items()}
            return {k: x for k, x in v.items() if not (k == "repro" and isinstance(x, str) and os.path.isabs(os.path.expanduser(x)))}
        if isinstance(v, list):
            return [told(x) for x in v]
        return root.sub(place, v) if root and isinstance(v, str) else v
    return told(value)


def cmd_pass_open(a):
    repo, pr = pull(a)
    given = read_json(a.findings)
    findings = given.get("findings") if isinstance(given, dict) else given
    if not isinstance(findings, list):
        raise Trouble(f"{a.findings} should hold a list of findings: an empty list, [], when the attack found nothing")
    findings = without_folder(findings, a.evidence or [])
    commit = full_commit(a.commit, os.getcwd())
    since = full_commit(a.since, os.getcwd()) if a.since else None
    if since and not a.base:
        raise Trouble("--since needs --base: without it, nothing says which files the pass answers for and didn't attack")
    if a.release and (since or not a.base or not a.area):
        raise Trouble("--release needs --base and --area, one that `decide.py --release` names, and doesn't go with --since: to attack "
                      "only what came after an earlier pass on the area, give that pass's final commit as --release")
    held = held_files(a.base, commit, since=since, release=(a.release, a.area) if a.release else None) if a.base else None
    if a.release:
        held["release"] = a.release
    if not held:
        say("no --base given, so this pass will cover its final commit and no other")
    elif not held["files"]:
        say("the change has no file on the list and no program file, so this pass will cover its final commit and no other")
    attackers = []
    for text in a.attacker:
        lens, _, model = text.partition(":")
        attackers.append({"lens": lens.strip(), **({"model": model.strip()} if model.strip() else {})})
    fields = {"repo": repo, "pr": pr, "commit": commit, "area": a.area, "size": a.size, "held": held, "since": since, "release": a.release,
              "attackers": attackers, "findings": findings, "cost_usd": a.cost,
              "session": os.environ.get("CLAUDE_CODE_SESSION_ID")}

    def make(everything, writer, taken):
        entry = new_entry(writer, taken, "conductor", passes.OPENED, **fields)
        refuse(passes.opening_problems(entry))
        if since:
            covered, why = passes.check(everything, repo, pr, since, seen_here(a.base), holding=held["left"]["files"])
            refuse([] if covered else [f"--since names {since[:12]}, which no completed pass covers for each file that this one leaves out: "
                                       "attack the whole change, without --since", *why])
        entry = sealed(dict(entry, counts=passes.opening_counts(dict(entry, findings=findings))))
        return same(everything, entry) or entry
    return record(make, a.offline, a.evidence)


def same(everything, entry):
    """The id of a standing entry that says just what this one does, and keeps the same files: a command that ran twice
    records once."""
    def said(e):
        return dict({k: v for k, v in e.items() if k not in ("id", "at", "sum", "writer", "session", "cost_usd", "evidence")},
                    files=evidence.files_of(e))
    return next((e["id"] for e in everything.entries() if e.get("kind") == entry["kind"]
                 and e["id"] in everything.standing() and said(e) == said(entry)), None)


def cmd_pass_complete(a):
    final = full_commit(a.final, os.getcwd())
    fixes = [{"finding": f, "commit": full_commit(c, os.getcwd())} for f, c in a.fix or []]
    planted = {k: v for k, v in (("first", a.first), ("after", a.after), ("fresh", a.fresh)) if v}
    reviews = dict.fromkeys(passes.REVIEWS)
    for what, n in a.review or []:
        refuse([] if reviews[what] is None else [f"--review {what} is given twice, with {reviews[what]} and with {n}: give it once, with the "
                                                 "findings of all such reviews together"])
        reviews[what] = n
    second = []
    for path in a.fix_attack or []:
        given = read_json(path)
        given = given.get("findings") if isinstance(given, dict) else given
        if not isinstance(given, list):
            raise Trouble(f"{path} should hold a list of findings: an empty list, [], when the attack found nothing")
        second += without_folder(given, a.evidence or [])
    second = second if a.fix_attack else None

    def make(everything, writer, taken):
        found = everything.get(a.id)
        if not found or found.get("kind") != passes.OPENED:
            raise Trouble(f"{a.id} isn't a pass this computer knows: `ledger.py update` brings in what others recorded")
        openings = passes.standing_openings(everything, a.id)
        if not openings:
            raise Trouble(f"pass {a.id} {passes.fallen(everything, a.id)}")
        opening = openings[-1]
        wrong = passes.opening_problems(opening)
        refuse([f"its opening entry: {w}" for w in wrong])
        was = opening.get("held")
        entry = new_entry(writer, taken, "conductor", passes.COMPLETED, **{
            "pass": everything.root(a.id), "repo": opening["repo"], "pr": opening["pr"], "area": opening.get("area"),
            "attacked": opening["commit"], "commit": final, "fixes": fixes, "planted": planted, "cost_usd": a.cost,
            "session": os.environ.get("CLAUDE_CODE_SESSION_ID"),
            "held": held_at_end(opening, final, fixes, a.base) if was else None, "reviews": reviews,
            "fix_attack": None if second is None else {"findings": second, "attacks": len(a.fix_attack)}})
        refuse([w for o in openings for w in passes.opening_problems(o) or passes.completion_problems(entry, o)] or fix_problems(entry))
        entry = sealed(dict(entry, follow_up=passes.follow_ups(opening, fixes, second), counts=passes.completion_counts(entry)))
        already = same(everything, entry)
        if already:
            return already
        other = [e["id"] for e in everything.entries() if e.get("kind") == passes.COMPLETED and e["id"] in everything.standing()
                 and isinstance(e.get("pass"), str) and everything.root(e["pass"]) == everything.root(a.id)]
        if other:
            raise Trouble(f"pass {a.id} was completed already, by {other[0]}, with other results: `correct` that entry")
        return entry
    return record(make, a.offline, a.evidence)


def cmd_pass_lines(a):
    try:
        known = own_copy(copies.read_config() or {"copies": []}).reach()
    except NotReached as e:
        raise Trouble(f"this computer's copy can't be read: {e}") from None
    done = [e for e in known.entries() if e.get("kind") == passes.COMPLETED and a.id in known and isinstance(e.get("pass"), str)
            and known.root(e["pass"]) == known.root(a.id) and not passes.why_not(known, e)]
    if not done:
        raise Trouble(f"{a.id} isn't a completed pass that this computer knows")
    for line in passes.lines(passes.standing_openings(known, a.id)[-1], done[-1]):
        print(line)
    return 0


def cmd_add(a):
    if a.kind in (passes.OPENED, passes.COMPLETED, ACCEPTED, "correction"):
        raise Trouble(f"{a.kind} is recorded with a command of its own, which checks it")
    repo, pr = repo_and_pr(a)
    fields = {"repo": repo, "pr": pr, "commit": full_commit(a.commit, os.getcwd()) if a.commit else None, "area": a.area,
              "files": a.file, "counts": dict(a.count or []), "verdict": a.verdict, "severity": a.severity,
              "cost_usd": a.cost, "note": a.note,
              "data": read_json(a.data_file) if a.data_file else None,
              "session": os.environ.get("CLAUDE_CODE_SESSION_ID")}

    if a.evidence and not (repo and a.commit):
        raise Trouble("evidence needs --repo and --commit: the code it was made on, so that its tests can be run again")

    def make(_, writer, taken):
        entry = new_entry(writer, taken, a.plugin, a.kind, **fields)
        refuse(problems(entry))
        return entry
    return record(make, a.offline, a.evidence)


def cmd_correct(a):
    change = read_json(a.set_file) if a.set_file else None
    if bool(change) == a.void:
        raise Trouble("say either --void, or what it should have said with --set-file")
    fixed = ("id", "writer", "recorded", "sum", "v", "mapping", "corrects", "void", "kind", "evidence", "source")
    if change is not None and (not isinstance(change, dict) or any(k in change for k in fixed)):
        raise Trouble("--set-file should hold a JSON object of the fields to change, none of " + ", ".join(fixed))

    change = without_folder(change, [])

    def make(everything, writer, _):
        wrong = everything.get(a.id)
        if not wrong:
            raise Trouble(f"{a.id} isn't an entry this computer knows")
        if wrong.get("void") and not a.void:
            raise Trouble(f"{a.id} only says that another entry is wrong: void it to take that back")
        against = [c for c in everything.corrected_by().get(a.id, []) if everything.in_effect(c["id"])]
        if a.void and any(c.get("void") for c in against):
            raise Trouble(f"{a.id} is void already")
        if not a.void and a.id not in everything.standing():
            raise Trouble(f"{a.id} no longer stands: correct the entry that took its place")
        if a.void:
            entry = new(writer, "conductor", "correction", corrects=a.id, void=True, note=a.note, repo=wrong.get("repo"),
                        pr=wrong.get("pr"))
            if isinstance(wrong.get("corrects"), str) and not wrong.get("void"):
                say(f"{wrong['corrects']}, which it replaced, stands again. If the thing itself didn't happen, void that one too")
        else:
            said = {k: v for k, v in dict(wrong, **change).items() if k not in (*fixed, "plugin")}
            # it keeps the day of what it describes; "recorded" is when it was put right
            said.update(at=said.get("at") or stamp(now()), recorded=stamp(now()), corrects=a.id, note=a.note,
                        evidence={"none": f"see the entry it corrects, {a.id}"})
            area = passes.for_release(wrong)
            refuse(["it isn't a pass on an area before a release: void it, and record that one with pass-open --release"]
                   if said.get("release") and wrong.get("kind") == passes.OPENED and not area else [])
            openings = passes.standing_openings(everything, said["pass"]) if isinstance(said.get("pass"), str) and said["pass"] in everything else []
            moved = any(said.get(k) != wrong.get(k) for k in ("commit", "since", *(("area", "release", "attacked", "fixes") if area else ())))
            moved = moved or bool(openings) and passes.area_since(openings[-1]) != passes.area_since(wrong)  # the opening was corrected since
            if passes.held_files(wrong) is not None and "held" not in change and moved:
                held = wrong["held"]  # they were looked up by what was wrong
                at, since = full_commit(str(said.get("commit")), os.getcwd()), said.get("since")
                if wrong.get("kind") == passes.COMPLETED:
                    refuse([] if openings else ["its pass isn't on record"])
                    fixes = said.get("fixes") or []
                    refuse([] if isinstance(fixes, list) and all(isinstance(f, dict) and isinstance(f.get("commit"), str) for f in fixes)
                           else ["fixes should be a list, each with its finding and the full id of the commit that fixed it"])
                    said["held"] = held_at_end(openings[-1], at, fixes, held["ref"])
                else:
                    last, name = (said.get(k) if said.get(k) != wrong.get(k) else held.get(was) for k, was in (("release", "base"), ("area", "area")))
                    refuse([] if not area or all(isinstance(x, str) and x.strip() for x in (last, name)) else
                           ["a pass on an area before a release names both: the area, and the last release"])
                    said["held"] = held_files(held["ref"], at, held["scope"], full_commit(str(since), os.getcwd()) if since else None,
                                              (last, name) if area else None)
                    said["held"].update({"release": said["release"]} if area else {})
            entry = new(writer, change.get("plugin", wrong["plugin"]), wrong["kind"], **said)
        if wrong.get("kind") == passes.OPENED and not a.void:
            refuse(passes.opening_problems(entry))
            entry = sealed(dict(entry, counts=passes.opening_counts(dict(entry, findings=entry.get("findings", [])))))
        elif wrong.get("kind") == passes.COMPLETED and not a.void:
            refuse(["its pass isn't on record"] if not openings else
                   [w for o in openings for w in passes.completion_problems(entry, o)]
                   or (fix_problems(entry) if {"fixes", "commit", "attacked"} & set(change) else []))
            entry = sealed(dict(entry, follow_up=passes.follow_ups(openings[-1], entry.get("fixes", []), passes.second_attack(entry)),
                                counts=passes.completion_counts(entry)))
        else:
            refuse(problems(entry))
        return entry
    return record(make, a.offline)


def cmd_accept_damage(a):
    with locked():
        cfg = copies.config()
    found = set()
    for c in copies.copies(cfg):
        with contextlib.suppress(NotReached):
            c.reach()
            found |= {digest_of_line(raw) for raw, _ in c.damaged}
    unknown = [d for d in a.line if d not in found]
    if unknown:
        raise Trouble(f"no damaged line is called {', '.join(unknown)}: `ledger.py verify` gives each one's name in brackets")

    def make(everything, writer, _):
        entry = new(writer, "conductor", ACCEPTED, lines=sorted(set(a.line)), note=a.note)
        refuse(problems(entry))
        return entry
    return record(make, a.offline)


def cmd_copies(a):
    with locked():
        cfg = copies.config()
    print(f"writer {cfg['writer']} ({copies.config_path()})")
    parts = copies.read_state().get("parts", {})

    def day_of(t):
        return dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if importer.number(t) else "never"
    for c in cfg["copies"]:
        part = parts.get(c["name"]) if isinstance(parts.get(c["name"]), dict) else {}
        print(f"{c['name']}: {c['path']}\n  last level: {day_of(part.get('good'))}"
              + (f"; trouble since {day_of(part.get('since'))}: {part.get('why')}" if part.get("why") else ""))
    try:
        reg = importer.registry_path() or "none on this computer"
    except importer.NoRegistry as e:
        reg = str(e)
    print(f"read for the import, never written to: agentops' registry, {reg}")
    return 0


def cmd_add_copy(a):
    path = os.path.abspath(os.path.expanduser(a.path))
    with locked():
        cfg = copies.config()
        known = next((c for c in cfg["copies"] if c["name"] == a.name), None)
        if known and os.path.realpath(os.path.expanduser(known["path"])) != os.path.realpath(path):
            raise Trouble(f"there is a copy called {a.name} already")
        for c in cfg["copies"]:
            there = os.path.expanduser(c["path"])
            if c is known:  # added again: its marker was lost
                continue
            if os.path.realpath(there) == os.path.realpath(path) or os.path.exists(there) and os.path.exists(path) and os.path.samefile(there, path):
                raise Trouble(f"{path} is a copy already")
        item = {"name": a.name, "path": path}
        try:
            copies.FolderCopy(item, cfg["writer"]).create()
        except NotReached as e:
            raise Trouble(str(e)) from None
        except OSError as e:
            raise Trouble(f"{path} can't be made ({e.strerror or e}): the folder above it has to be there already") from None
        cfg["copies"] += [] if known else [item]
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
            c.add_argument("--offline", action="store_true", help="don't ask GitHub for events that other computers recorded")
        return c

    def pr_options(c, needed):
        c.add_argument("--repo", help="owner/name" + ("; this folder's unless given" if needed else ""))
        c.add_argument("--pr", required=needed, help="the pull request's number or address")

    def cost(c):
        c.add_argument("--cost", type=dollars, help="dollars at API list prices")
        c.add_argument("--evidence", action="append", metavar="PATH", help="the run's files, copied in: one folder, or several "
                       "files and folders (repeat it)")

    command("update", cmd_update, "import what is new and bring every copy level").add_argument(
        "--deep", action="store_true", help="read every kept file in full, and replace one that changed from another copy")
    command("verify", cmd_verify, "say which copy lacks which entries or files", network=False).add_argument("--json", action="store_true")
    c = command("check", cmd_check, "whether a completed pass covers a commit", network=False)
    pr_options(c, True)
    c.add_argument("--commit", type=decide.given, required=True)
    c.add_argument("--base", type=decide.given, help="what the pull request goes into now, such as origin/main, when that has changed since the pass")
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
    c.add_argument("--commit", type=decide.given, required=True, help="the commit that was attacked")
    c.add_argument("--size", required=True, choices=passes.SIZES)
    c.add_argument("--attacker", action="append", required=True, metavar="LENS[:MODEL]")
    c.add_argument("--findings", required=True, help="redteam's verified.json, or a list like it: id, severity, verdict")
    c.add_argument("--area", help="what was attacked, in words")
    c.add_argument("--base", type=decide.given, help="what the pull request goes into, such as origin/main: with it, the entry keeps which files the "
                   "pass answers for, and later commits at which they are the same are covered. Run it in the checkout")
    c.add_argument("--since", type=decide.given, metavar="COMMIT", help="for a change made after a pass: a commit that pass covers. This one attacked only "
                   "what came after it")
    c.add_argument("--release", type=decide.given, metavar="TAG", help="for a pass on one area before a release, which --area names: the last release. It "
                   "attacked what changed in the area's listed files since then")
    cost(c)
    c = command("pass-complete", cmd_pass_complete, "record that a pass is done")
    c.add_argument("id", help="the pass's id, from pass-open")
    c.add_argument("--final", type=decide.given, required=True, help="the commit the pass ends at")
    c.add_argument("--fix", action="append", type=fix, metavar="FINDING=COMMIT")
    c.add_argument("--first", type=score, required=True, metavar="CAUGHT/PLANTED", help="the first batch's score")
    c.add_argument("--after", type=score, metavar="CAUGHT/PLANTED", help="the same batch, after new tests")
    c.add_argument("--fresh", type=score, required=True, metavar="CAUGHT/PLANTED", help="the fresh batch's first score")
    c.add_argument("--fix-attack", action="append", metavar="FILE", help="what an attack on the pass's own fixes found: a list like "
                   "pass-open's --findings (repeat it when there were two)")
    c.add_argument("--review", action="append", type=review, metavar="fixes|final=FINDINGS", help="an architect's quick review that ran, of the "
                   "fixes or of the final version, and how many findings it had")
    c.add_argument("--base", type=decide.given, help="what the pull request goes into, when that has changed since pass-open")
    cost(c)
    command("pass-lines", cmd_pass_lines, "a completed pass's two lines for the pull request's \"Checks run\"", network=False).add_argument(
        "id", help="the pass's id, from pass-open")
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
    c = command("accept-damage", cmd_accept_damage, "record that a damaged line is lost for good, so that it is no longer reported")
    c.add_argument("line", nargs="+", help="its name, which verify gives in brackets")
    c.add_argument("--note", required=True, help="what is known about it")
    command("auto", cmd_auto, "what the plugin's hook runs in the background: update, and note how it went", network=False)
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
