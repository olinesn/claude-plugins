#!/usr/bin/env python3
"""Whether a change needs a pass (an attack on it, with bugs planted in it) before its pull request is marked ready.

  decide.py --base origin/main [--head HEAD] [--since COMMIT] [--repo-dir .] [--description FILE] [--list-file FILE] [--json]
  decide.py --base origin/main --release v1.2.0 [--head HEAD] [--repo owner/name] [--json]

Two rules, on what the change does between where it left the base and its head:
  - it touches a file on the repository's list, .claude/pass-files.txt;
  - it adds a program file anywhere in the repository, outside its tests and docs: also in .github/ or vendor/, but a
    package's __init__.py isn't one.

The list: one pattern a line. "*" stands for any text, "/" included, and "?" for one character; a folder with "/" at its
end is everything in it; "#" starts a comment. It is read at the base, never from the change itself, so a pull request
can't take its own file off it. A pattern with "*", "?" or a folder leaves out tests and docs, and nothing else: settings
and data count. A file named in full always counts. A repository with no list gets no pass from this: there, a pass runs
only when somebody asks for one.

Tests and docs are what is in a folder called test, tests, e2e, testdata, doc or docs, files named like a test
(test_x.py, x_test.py, x.test.js, conftest.py), and .md and .rst files.

Size: small up to 50 changed lines in the listed files and no new program file, else full. In a file that isn't text, and in
a submodule that moves to another commit, how many lines change isn't known: full.

Two stages: a list can leave small changes for the release, with comment lines of exactly these forms. Each loosens one
rule, and without it that rule stays as it is above. While an "at once" line can't be read, none of
them counts, and a note names it.
  # at once: new program files in src/        a new program file outside src/ needs a pass only when a pattern names it
  # at once: more than 150 changed lines      up to so many in files that the list names wait for the release
  # size: small                               every pass is a small one
  # area: lab time                            what the patterns below it are about, up to the next such line
With a line on changed lines, a new settings or data file that a pattern names counts like a changed one, since the
release looks at every listed file; without it, a new file counts only when it is a program.
A change that waits has its "Checks run" say so, in the line that this prints. It is attacked before the next release:
--release names the last one's tag, and this then gives each area with a listed file that changed since then, whoever
changed it, and whether completed passes attacked all of that. They did when they lead, one from where another ended,
from what each file was at that release to what it is at the head; so what changed beside them was not attacked. --base is
what the release's own pull request goes into: the list is read there, and the head has to hold its listed files.

--since is for a change made after a pass: a commit that the pass covers. Only what changed in the held files after it
counts then, whoever changed it: a merge from the base counts when it touched one of them.

A reason instead of a pass is a line in the pull request description's "Checks run". Only its form is checked here:
whether it is true is the reviewer's to say.
  No pass: a revert of #12                                                (listed files)
  No pass: comments only                                                  (listed files)
  No pass: fixes red-team finding contract-1                              (listed files; the finding's id)
  No pass (tools/new.py): can't be silently wrong: it prints a table that a person reads     (new files, each named)
The first three can name files too, in brackets; without, they are for every listed file the change touches.

Exit 0 when nothing here asks for a pass now, 1 when one is needed, 2 when it can't tell. It reads git, the files it is
given and, for a release, this computer's ledger; it writes nothing, and asks no network for anything.
"""
import argparse
import contextlib
import functools
import json
import os
import posixpath
import re
import subprocess
import sys
from collections import namedtuple

import importer
from importer import git_env

LIST = ".claude/pass-files.txt"
SMALL = 50  # changed lines
PROGRAM = (".py", ".ino", ".js", ".mjs", ".cjs", ".ts", ".sh", ".ps1", ".bat", ".cmd", ".c", ".cc", ".cpp", ".h", ".hpp")
TEST_OR_DOC = re.compile(r"(^|/)(tests?|e2e|docs?|testdata)/|(^|/)(test[_-][^/]*|conftest\.py)$|[._-]test\.[a-z]+$|\.(md|rst)$")
OTHER = "other listed files"  # the area of a pattern that is under none
GONE = "gone"  # what a file is at a commit that doesn't have it
SUBMODULE = "160000"  # its mode

Changed = namedtuple("Changed", "path existed state lines")  # state: its mode and blob at the head, or GONE; lines: None when git can't count them
Change = namedtuple("Change", "top base tip head files")     # base: where the change left the base; tip: the base itself
# areas: each pattern's; folders: where a new program file counts, None for anywhere; most: how many changed lines can wait
# for the release, None when none can; waits: whether the list means some to, also when that line can't be read; size: "small"
# when every pass is; notes: what in it can't be used
List = namedtuple("List", "patterns areas folders most waits size notes")
NO_LIST = List([], [], None, None, False, None, [])


class CantTell(Exception):
    """Something kept this from an answer. Never read as "no pass is needed"."""


# ---------------------------------------------------------------- git

def git(top, *args):
    env = dict(git_env(), GIT_NO_REPLACE_OBJECTS="1", GIT_LITERAL_PATHSPECS="1", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
    # on a Mac, git would compose the accents in the names it is given, and then not find a file whose name has them apart
    try:
        r = subprocess.run(["git", "-C", top, "-c", "core.precomposeunicode=false", *args], capture_output=True, timeout=120, env=env)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        raise CantTell(f"git {args[0]}: {type(e).__name__}: {e}") from None
    if r.returncode:
        said = r.stderr.decode("utf-8", "replace").strip()
        raise CantTell(f"git {args[0]} failed: {said.splitlines()[-1] if said else f'exit {r.returncode}'}")
    return r.stdout


def top_of(folder):
    """The repository's top folder: from any other one, some git commands answer for that folder alone."""
    try:
        top = os.fsdecode(git(folder, "rev-parse", "--show-toplevel")).rstrip("\r\n")
    except CantTell:
        git(folder, "rev-parse", "--git-dir")  # a bare repository has no top folder; anything else fails here too
        top = ""
    return top or folder


def commit_of(top, name):
    try:
        return git(top, "rev-parse", "--verify", "-q", "--end-of-options", name + "^{commit}").decode("ascii").strip()
    except CantTell:
        raise CantTell(f"{name} isn't a commit that this repository has: `git fetch` first?") from None


def full_name(top, name):
    """A branch's or a tag's full name, such as refs/remotes/origin/main; None for any other way to name a commit."""
    try:
        said = git(top, "rev-parse", "--symbolic-full-name", "--verify", "-q", "--end-of-options", name).decode("utf-8", "surrogateescape").strip()
    except CantTell:
        return None
    return said if said.startswith("refs/") and name != "HEAD" else None


def parted(top, tip, head):
    """The commit where head's own work left tip."""
    try:
        return git(top, "merge-base", tip, head).decode("ascii").split()[0]
    except (CantTell, IndexError):
        raise CantTell(f"{tip[:12]} and {head[:12]} have no commit in common: is this a shallow clone?") from None


def holds(top, newer, older):
    """Whether one commit has another in its past. No when the repository doesn't have it."""
    try:
        return parted(top, older, newer) == older
    except CantTell:
        return False


def cut_off(top, newer, older):
    """Whether holds()'s "no" may only mean that this clone is shallow: on the way back from newer, other than through older,
    there is a commit whose parents aren't here."""
    ends = git(top, "rev-list", "--max-parents=0", newer, "^" + older).decode("ascii").split()
    return any(b"\nparent " in git(top, "cat-file", "commit", c).split(b"\n\n", 1)[0] for c in ends)


def fields(data):
    return [os.fsdecode(f) for f in data.split(b"\0")[:-1]]


def changed_files(top, base, head):
    """Every file that differs between two commits. A renamed file is its old path gone and its new path added. A submodule is
    one too, whatever this computer's settings say of it; how many lines its other commit changes, git doesn't count."""
    said = fields(git(top, "diff-tree", "-r", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "--raw",
                      "--no-abbrev", "--numstat", base, head))
    n = 0  # first two fields for each file, then one line of counts for each
    while n < len(said) and said[n].startswith(":"):
        n += 2
    out, lines = [], {}
    for row in said[n:]:
        added, deleted, path = row.split("\t", 2)
        lines[path] = None if "-" in (added, deleted) else int(added) + int(deleted)
    for what, path in zip(said[:n:2], said[1:n:2]):
        was, mode, _, blob, status = what.split(" ")
        count = None if SUBMODULE in (was.lstrip(":"), mode) else lines.get(path)
        out.append(Changed(path, status != "A", GONE if status == "D" else f"{mode} {blob}", count))
    return out


def change(folder, base, head):
    """What head changed since it left base. Both are names of commits, such as origin/main and HEAD."""
    top = top_of(folder)
    tip, head = commit_of(top, base), commit_of(top, head)
    start = parted(top, tip, head)
    if start == head:  # such as the change's own branch, given as the base by mistake
        raise CantTell(f"{base} holds {head[:12]} already, so there is nothing of the change's own to look at: is that the base?")
    return Change(top, start, tip, head, changed_files(top, start, head))


def states(top, commit, paths):
    """path -> what each of these files is at a commit."""
    out = dict.fromkeys(paths, GONE)
    paths = sorted(out)
    for n in range(0, len(paths), 200):
        for row in fields(git(top, "ls-tree", "-r", "-z", "--full-tree", commit, "--", *paths[n:n + 200])):
            what, path = row.split("\t", 1)
            mode, _, blob = what.split(" ")
            if path in out:
                out[path] = f"{mode} {blob}"
    return out


# ---------------------------------------------------------------- the list

SETTING = re.compile(r"# ?(at once|size|area) ?: ?(.*)\Z", re.I)
# an "at once" line written in any other way: as a comment, and where its "#" is missing or behind something else
MEANT = re.compile(r"#\W*at[\W_]*once\b|#.*\b(?:new program files?|changed lines?)\b", re.I)
BARE = re.compile(r"(?:.*#)?\W*at[\s_-]*once(?![\w./-])|.*\b(?:new program files? in|more than \d+ changed lines?)\b", re.I)
FOLDER = re.compile(r"new program files in (\S.*)/\Z", re.I)
LINES = re.compile(r"more than (\d{1,9}) changed lines\Z", re.I)


def folder_in(text):
    """A folder as git writes its files' paths, "src/"; "" is the whole repository. None when it isn't one inside it."""
    path = posixpath.normpath(re.sub(r"\A\.?/(?!/)", "", text + "/") or ".")
    return None if path.startswith(("/", "../")) or path == ".." else "" if path == "." else path + "/"


def list_in(data, name):
    """The list, from its bytes."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CantTell(f"{name} isn't UTF-8 text, so what it lists can't be read") from None
    patterns, areas, folders, most, size, notes, area, unread = [], [], [], [], None, [], OTHER, False
    for line in re.split(r"\r\n|\r|\n", text):
        comment = " ".join(line.split())
        said = SETTING.match(comment)
        if said or MEANT.match(comment):
            what, value = (said.group(1).lower(), said.group(2)) if said else ("at once", "")
            folder, lines = FOLDER.match(value), LINES.match(value)
            folder = folder_in(folder.group(1)) if folder else None
            if what == "area":  # with no name, what follows is in none
                area = next((a for a in areas if a.casefold() == value.casefold()), value) or OTHER
            elif what == "size" and value.lower() == "small":
                size = "small"
            elif what == "at once" and folder is not None:
                folders.append(folder)
            elif what == "at once" and lines:
                most.append(int(lines.group(1)))
            elif what == "size":
                notes.append(f"the list's line \"{comment}\" can't be read, so it counts for nothing")
            else:  # the others may loosen more than they would beside this one
                unread = True
                notes.append(f"the list's line \"{comment}\" can't be read, so no \"at once\" line counts until it can")
            continue
        line, note = re.sub(r"(^|\s)#.*", "", line).strip(), re.search(r"\s(#.*)", comment)
        if BARE.match(line) or note and MEANT.match(note.group(1)):  # it stays a pattern: a file may be called at_once.py
            unread = True
            notes.append(f"the list's line \"{comment}\" looks like an \"at once\" line that isn't a comment of its own: no such line counts until it is")
        if line:
            patterns.append(re.sub(r"\A\.?/", "", line))
            areas.append(area)
    return List(patterns, areas, None if unread else folders or None, None if unread else min(most, default=None), unread or bool(most), size, notes)


def usable(listing, top, commit):
    """The list as it can be used at a commit. Misspelled, a folder for new program files would let all of them through."""
    gone = [f for f in listing.folders or [] if f and not git(top, "ls-tree", "-z", "--full-tree", commit, "--", f)]
    if not gone:
        return listing
    return listing._replace(folders=None, notes=[*listing.notes, *(f"the list's folder {f} holds no file at the base: is it spelled "
                                                                         "right? Until then a new program file anywhere counts" for f in gone)])


def list_at(top, commit):
    """The repository's own list as it is at a commit, or None when it has none."""
    row = fields(git(top, "ls-tree", "-z", "--full-tree", commit, "--", LIST))
    if not row:
        return None
    mode, kind, blob = row[0].split("\t", 1)[0].split(" ")
    if kind != "blob" or mode == "120000":
        raise CantTell(f"{LIST} at {commit[:12]} isn't a file of its own")
    return usable(list_in(git(top, "cat-file", "blob", blob), LIST), top, commit)


def wide(pattern):
    return "*" in pattern or "?" in pattern or pattern.endswith("/")


@functools.lru_cache(maxsize=None)
def matcher(pattern):
    text = pattern + "*" if pattern.endswith("/") else pattern
    return re.compile("".join({"*": ".*", "?": "."}.get(c, re.escape(c)) for c in text) + r"\Z", re.S)


def is_program(path):
    return path.lower().endswith(PROGRAM) and not TEST_OR_DOC.search(path) and path.split("/")[-1] != "__init__.py"


def listed(patterns, path):
    return any(matcher(p).match(path) and not (wide(p) and TEST_OR_DOC.search(path)) for p in patterns)


def idle(top, commit, patterns):
    """A note for each pattern that matches no file at a commit."""
    there = fields(git(top, "ls-tree", "-r", "-z", "--name-only", "--full-tree", commit))
    return [f"the list's {p} matches no file at the base: is it spelled right?" for p in patterns
            if not any(listed([p], path) for path in there)] or ([] if patterns else ["the list names no file"])


def area_of(listing, path):
    """The area of a listed file: that of the line that names it in full, else of the first pattern that matches it."""
    return listing.areas[min((wide(p), n) for n, p in enumerate(listing.patterns) if listed([p], path))[1]]


# ---------------------------------------------------------------- what is held

def is_new(f, listing):
    """Whether this is a new program file where the list, or the lack of one, has those attacked at once."""
    return not f.existed and is_program(f.path) and (listing.folders is None or f.path.startswith(tuple(listing.folders)))


def is_changed(f, listing):
    """Whether this counts when a pattern names it: a new file that is no program only where changes wait for the release, which
    looks at every listed file."""
    return f.existed or (listing.waits or is_program(f.path)) and not is_new(f, listing)


def by_list(change, listing):
    return sorted(f.path for f in change.files if is_changed(f, listing) and listed(listing.patterns, f.path))


def by_new_file(change, listing):
    return sorted(f.path for f in change.files if is_new(f, listing))


def by_asking(change, listing):
    """What a pass that somebody asked for holds, where the two rules hold nothing: every program file the change adds,
    changes or removes, and what the list names, if there is one by now."""
    return sorted(f.path for f in change.files if is_program(f.path) or is_changed(f, listing) and listed(listing.patterns, f.path))


def size_of(files, paths, listing=NO_LIST):
    """(the size of a pass on these files, the lines they change: None when git can't count them)."""
    rows = [f for f in files if f.path in set(paths)]
    lines = None if any(f.lines is None for f in rows) else sum(f.lines for f in rows)
    new = any(not f.existed and is_program(f.path) for f in rows)
    return listing.size or ("small" if not new and lines is not None and lines <= SMALL else "full"), lines


def held(folder, base, head, scope=None):
    """The files a pass on this change answers for, and what each is at its head, as a pass's entry keeps them. scope is
    "rules" (the list and the new-file rule) or "asked" (every program file); without it, whichever applies."""
    c = change(folder, base, head)
    listing = list_at(c.top, c.tip)
    ruled = [] if listing is None else by_list(c, listing) + by_new_file(c, listing)
    scope = scope or ("rules" if ruled else "asked")
    # where the list is gone from the base, a pass by the rules holds more, not less
    paths = ruled if scope == "rules" and listing is not None else by_asking(c, listing or NO_LIST)
    now = {f.path: f.state for f in c.files}
    return {"base": c.base, "scope": scope, "files": {p: now[p] for p in sorted(paths)}}


def by_area(top, start, head, listing):
    """area -> every listed file in it that isn't what it was at start, in the list's order."""
    files = [f for f in changed_files(top, start, head) if listed(listing.patterns, f.path)]
    return {a: [f for f in files if area_of(listing, f.path) == a] for a in dict.fromkeys(listing.areas)
            if any(area_of(listing, f.path) == a for f in files)}


def held_since(folder, base, head, start, area):
    """The files that a pass on one area's changes since start, the last release, answers for, in held()'s form."""
    top = top_of(folder)
    start, head, listing = commit_of(top, start), commit_of(top, head), list_at(top, commit_of(top, base)) or NO_LIST
    found = by_area(top, start, head, listing)
    name = next((a for a in found if a.casefold() == " ".join(area.split()).casefold()), None)
    if not name:
        raise CantTell(f"no listed file in an area called \"{area}\" changed since {start[:12]}: " + (", ".join(found) or "none did"))
    return {"base": start, "scope": "area", "area": name, "files": {f.path: f.state for f in found[name]}}


def is_merge(top, commit):
    return len(git(top, "rev-list", "--parents", "-1", commit).split()) > 2


def steps_of(top, fixes):
    """path -> what these commits, a pass's fixes, made of it: {what it was before one: what it was after}."""
    out = {}
    for fix in fixes:
        if is_merge(top, fix):
            raise CantTell(f"{fix[:12]} is a merge, so which of its changes are the fix can't be told: give the fix's own commit")
        before = commit_of(top, fix + "^1")
        files = {f.path: f.state for f in changed_files(top, before, fix)}
        for path, was in states(top, before, files).items():
            out.setdefault(path, {}).setdefault(was, set()).add(files[path])
    return out


def held_after(folder, base, head, held, attacked, fixes):
    """The files that a pass on one area (held, its opening's) answers for once it ends at head: those that are there what was
    attacked, or what all of its fixes, these commits, made of that, one after the other. It goes by what is in a file, not by the
    history: a merge, another commit or an edit in a merge leaves something else in it, and that was attacked by nobody; and where
    a fix was lost on the way, its fault is back. The area may have another name by then."""
    top = top_of(folder)
    head, attacked, listing = commit_of(top, head), commit_of(top, attacked), list_at(top, commit_of(top, base)) or NO_LIST
    steps = steps_of(top, {commit_of(top, c) for c in fixes})
    mine = {p for p in steps if listed(listing.patterns, p) and area_of(listing, p).casefold() == held["area"].casefold()}
    then, was, now = (states(top, c, {*held["files"]} | mine) for c in (attacked, held["base"], head))
    out = {}
    for path in sorted(then):
        if path not in held["files"] and then[path] != was[path]:
            continue  # it was listed since: the attack left its change out
        step, made, todo = steps.get(path, {}), {then[path]}, [then[path]]
        while todo:
            more = step.get(todo.pop(), set()) - made
            made |= more
            todo += more
        if step.keys() <= made and made - step.keys() == {now[path]}:  # every fix leads on from the attack, and all of them to this
            out[path] = now[path]
    return dict(held, files=out)


# ---------------------------------------------------------------- the reasons instead of a pass

ITEM = re.compile(r"\s{0,3}(?:\s*(?:[-*+]|\d+[.)])\s+(?:\[[xX]\]\s+)?)?(?=\S)")
HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*\Z")
BOLD = re.compile(r"\s*\*\*([^*]+)\*\*:?\s*\Z")  # a line that is only **Name** is read as a heading too
FENCE = re.compile(r"\s*(?:[-*+]\s+|\d+[.)]\s+)?(`{3,}|~{3,})(.*)\Z")
NO_PASS = re.compile(r"no pass\s*(?:\((?P<files>.*?)\)\s*)?:\s*(?P<why>.*)\Z", re.I)
ID = r"[a-z][a-z0-9_]*(?:-[a-z0-9_]+)*-\d+"
KINDS = (
    ("a revert", re.compile(r"(?:(?:a|this is a|this) )?revert(?:s|ing)?\b", re.I)),
    ("comments only", re.compile(r"(?:(?:a )?changes? (?:to|in) )?(?:comments only|only comments)\b", re.I)),
    ("a red team's fault fixed", re.compile(r"(?:(?:a|this) )?fix(?:es)?\b.*\bred[- ]?team\b.*?(?<![\w-])`?" + ID + r"\b(?!-)", re.I)),
)
HARMLESS = ("can't be silently wrong", re.compile(r"(?:it )?(?:can['\u2019]t|cannot|can not) be silently wrong\b[\s:,.;(\u2013\u2014-]*(?:because\b\s*)?(?P<more>.*)", re.I))
FORMS = ("a listed file's reason is a revert, comments only, or a fix of a red team's finding with its id; a new file's is "
         "\"can't be silently wrong\" and why")


def shown_lines(text):
    """A description's lines as a reader sees them: without what is in comments and code blocks."""
    fence, comment = None, False
    for line in re.split(r"\r\n|\r|\n", text or ""):
        if not comment:
            f = FENCE.match(line)
            if fence:
                if f and f.group(1)[0] == fence[0] and len(f.group(1)) >= len(fence) and not f.group(2).strip():
                    fence = None
                continue
            if f and not (f.group(1)[0] == "`" and "`" in f.group(2)):
                fence = f.group(1)
                continue
        out = ""
        while line:
            if comment:
                _, end, line = line.partition("-->")
                comment = not end
            else:
                before, start, line = line.partition("<!--")
                out += before
                comment = bool(start)
        yield out


def checks_run(text):
    """The lines under the description's "Checks run", up to the next heading of its level or a higher one."""
    out, level = [], None
    for line in shown_lines(text):
        h, b = HEADING.match(line), BOLD.match(line)
        if h or b:
            rank = len(h.group(1)) if h else 7
            if level is not None and rank <= level:
                level = None
            name = re.sub(r"[*_`:]", "", h.group(2) if h else b.group(1)).strip().casefold()
            if level is None and name == "checks run":
                level = rank
                continue
        if level is not None:
            out.append(line)
    return out


def items(lines):
    """Each list item or paragraph as one line, since a long one can be wrapped."""
    out = []
    for line in lines:
        new = re.match(r"\s*(?:[-*+]|\d+[.)])\s", line) or HEADING.match(line) or not line.strip()
        if new or not out or not out[-1].strip() or HEADING.match(out[-1]):
            out.append(line)
        else:
            out[-1] = out[-1].rstrip() + " " + line.strip()
    return [line for line in out if line.strip()]


def named_in(text):
    ticked = re.findall(r"`([^`]+)`", text)
    return [n.strip() for n in ticked or text.split(",") if n.strip()]


def reasons(text, on_list, new_files):
    """(the lines that give an allowed reason, each with the files it is for; the "No pass" lines that don't, and why)."""
    taken, refused = [], []
    for item in items(checks_run(text)):
        start = ITEM.match(item)
        said = item[start.end():].replace("**", "").strip() if start else ""
        m = NO_PASS.match(said)
        if not m:
            continue
        why = m.group("why").strip()
        named = None if m.group("files") is None else named_in(m.group("files"))
        kind = next((k for k, form in KINDS if form.match(why)), None)
        harmless = HARMLESS[1].match(why)
        if harmless and len(re.findall(r"\w+", harmless.group("more"))) < 3:
            refused.append({"line": said, "why": "it doesn't say why it can't be silently wrong"})
        elif harmless and named is None:
            refused.append({"line": said, "why": "it has to name each new file it is for: No pass (path/to/file.py): ..."})
        elif not harmless and not kind:
            refused.append({"line": said, "why": FORMS})
        else:
            may = new_files if harmless else on_list
            files = [f for f in may if named is None or f in named]
            if files:
                taken.append({"line": said, "reason": HARMLESS[0] if harmless else kind, "files": files})
            else:
                refused.append({"line": said, "why": f"it names no {'new program' if harmless else 'listed'} file of this change"})
    return taken, refused


# ---------------------------------------------------------------- the answer

def decide(folder, base, head, list_file=None, description=None, since=None):
    c = change(folder, base, head)
    if list_file:
        try:
            with open(list_file, "rb") as f:
                listing = usable(list_in(f.read(), list_file), c.top, c.tip)
        except OSError as e:
            raise CantTell(f"{list_file} can't be read: {e.strerror or e}") from None
    else:
        listing = list_at(c.top, c.tip)
    patterns, listing = None if listing is None else listing.patterns, listing or NO_LIST
    on_list, new_files, asked, files = by_list(c, listing), by_new_file(c, listing), by_asking(c, listing), c.files
    notes = list(listing.notes)
    with contextlib.suppress(CantTell):  # a bare repository has no files of its own to look at
        if c.head == commit_of(c.top, "HEAD") and git(c.top, "status", "--porcelain", "--no-renames"):
            notes.append("there are changes that aren't committed, and they aren't counted here")
    if since:
        was = change(c.top, base, since)
        files = changed_files(c.top, was.head, c.head)
        pool = {*on_list, *new_files, *by_list(was, listing), *by_new_file(was, listing)}
        old = {f.path for f in files if is_changed(f, listing)}
        on_list = sorted(f.path for f in files if f.path in pool and f.path in old)
        new_files = sorted(f.path for f in files if f.path in pool and f.path not in old)
        pool = {*asked, *by_asking(was, listing)}
        asked = sorted(f.path for f in files if f.path in pool)
    if patterns is not None:
        notes += idle(c.top, c.base, patterns)
    if listing.most is not None:
        notes.append("if this pull request makes a release, run this again with --release <the last one's tag>: small changes waited for it")
    ruled = on_list + new_files
    taken, refused = reasons(description, on_list, new_files) if description is not None else ([], [])
    excused = {f for t in taken for f in t["files"]}
    left = [f for f in ruled if f not in excused]
    asked = ruled if patterns is not None and ruled else asked
    if patterns is None:
        answer = "no list"
    elif not ruled:
        answer = "not needed"
    else:
        answer = "needed" if left else "excused"
    size, lines = size_of(files, left, listing) if answer == "needed" else (None, None)
    # the release looks at what the list names and at nothing else, so only that can be left for it
    can_wait = listing.most is not None and not {*left} & {*new_files} and all(listed(patterns, f) for f in left)
    if answer == "needed" and can_wait and lines is not None and lines <= listing.most:
        answer, size = "at the release", None
    asked_size, asked_lines = size_of(files, asked, listing) if asked else (None, None)
    return {
        "pass": answer, "size": size, "lines": lines, "held": answer not in ("no list", "not needed"),
        "areas": [a for a in dict.fromkeys(listing.areas) if any(area_of(listing, f) == a for f in left)] if answer == "at the release" else [],
        "by_list": on_list, "by_new_file": new_files,
        "base": c.base, "head": c.head, "since": was.head if since else None, "list": None if patterns is None else "file" if list_file else LIST,
        "reasons": taken, "refused": refused, "notes": notes,
        "if_asked": {"files": asked, "size": asked_size, "lines": asked_lines},
    }


def told(d):
    """The answer in words, one line each."""
    def names(paths):
        return ", ".join(paths[:8]) + (f" and {len(paths) - 8} more" if len(paths) > 8 else "")
    n = "an unknown number of" if d["lines"] is None else d["lines"]
    out = [{
        "needed": f"a {d['size']} pass is needed" + (f": {n} changed lines" if d["size"] == "small" else ""),
        "excused": "no pass is needed: \"Checks run\" gives an allowed reason. Whether it is true is the reviewer's to say",
        "at the release": f"no pass now: {n} changed lines in listed files can wait for the release. \"Checks run\" has to say so, in this line:\n"
                          "Attack left for the release: " + "; ".join(d["areas"]),
        "not needed": "no pass is needed: the change touches no listed file and adds no program file that counts",
        "no list": f"this repository has no list ({LIST}) at the base, so this names no pass. One runs only when somebody asks for it",
    }[d["pass"]]]
    out += [f"listed files it touches: {names(d['by_list'])}"] if d["by_list"] else []
    out += [f"new program files: {names(d['by_new_file'])}"] if d["by_new_file"] else []
    if d["pass"] in ("no list", "not needed", "at the release") and d["if_asked"]["files"]:
        out.append(f"if one is asked for: {d['if_asked']['size']}, on {names(d['if_asked']['files'])}")
    out += [f"reason accepted for {names(r['files'])}: {r['line']}" for r in d["reasons"]]
    out += [f"reason not accepted: {r['line']}\n  {r['why']}" for r in d["refused"]]
    return out + [f"note: {n}" for n in d["notes"]]


def release(folder, base, head, last, repo=None):
    """For each area with a listed file that changed since the last release: whether completed passes attacked all of it."""
    import ledger  # not at the top: it imports this module
    top = top_of(folder)
    start, tip, head_id = commit_of(top, last), commit_of(top, base), commit_of(top, head)
    listing = list_at(top, tip)
    if listing is None:
        raise CantTell(f"this repository has no list ({LIST}) at {base}, so it has no areas")
    if holds(top, start, head_id):
        raise CantTell(f"{last} holds {head_id[:12]} already, so there is nothing since then to look at: is that the last release?")
    unsure = f"this clone is shallow, so whether {last} came before {head}, and not after it, can't be told" if cut_off(top, start, head_id) else None
    lacks = [f.path for f in changed_files(top, parted(top, tip, head_id), tip) if listed(listing.patterns, f.path)]
    if lacks:
        raise CantTell(f"{base} has changed {', '.join(lacks[:8])} since {head} left it: merge it in first, or the release holds what nobody looked at")
    repo = repo or importer.repo_here(top)
    if not repo:
        raise CantTell("this folder has no GitHub remote, so whose passes to look for can't be told: give --repo owner/name")
    found = by_area(top, start, head_id, listing)
    files = [f for area in found.values() for f in area]
    missing, notes = ledger.not_attacked(repo, top, states(top, start, [f.path for f in files]), {f.path: f.state for f in files})
    if unsure and not missing:
        raise CantTell(f"{unsure}: no attack seems left, but that means nothing if it came after. `git fetch --unshallow` first")
    areas = [{"area": a, "files": [f.path for f in changed], "lines": size_of(changed, [f.path for f in changed])[1],
              "not_attacked": [f.path for f in changed if f.path in missing]} for a, changed in found.items()]
    return {"pass": "needed" if missing else "covered" if files else "not needed", "areas": areas, "release": last, "base": start, "head": head_id,
            "notes": [*listing.notes, *idle(top, tip, listing.patterns), *([unsure] if unsure else []), *notes]}


def told_release(d):
    out = [{"needed": f"before this release, {sum(bool(a['not_attacked']) for a in d['areas'])} of the {len(d['areas'])} areas that changed since {d['release']} "
                      "need an attack, one small pass each",
            "covered": f"no attack is left for this release: completed passes attacked all that changed in listed files since {d['release']}",
            "not needed": f"no attack is left for this release: no listed file changed since {d['release']}"}[d["pass"]]]
    for a in d["areas"]:
        lines = "an unknown number of" if a["lines"] is None else a["lines"]
        out.append(f"{'needed' if a['not_attacked'] else 'covered'}: {a['area']}, {lines} changed lines: {', '.join(a['files'])}")
        out += [f"  the rest is covered; not attacked, or not all of it: {', '.join(a['not_attacked'])}"] if 0 < len(a["not_attacked"]) < len(a["files"]) else []
    return out + [f"note: {n}" for n in d["notes"]]


def given(text):
    """An option's value that must not be empty, as $(git describe --tags) is where there is no tag: taken for an option that
    wasn't given, it would change what is asked."""
    if not text.strip():
        raise argparse.ArgumentTypeError("it is empty, so what it should name can't be told")
    return text


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):  # a Windows console's code page can't hold every character
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo-dir", default=".", help="a folder in the repository (default: this one)")
    p.add_argument("--base", type=given, required=True, help="what the pull request goes into, such as origin/main: fetch it first")
    p.add_argument("--head", type=given, default="HEAD", help="the change's last commit (default: HEAD)")
    p.add_argument("--since", type=given, metavar="COMMIT", help="a commit that an earlier pass covers: only what changed after it counts")
    p.add_argument("--description", type=given, metavar="FILE", help="the pull request's description, for the reasons in \"Checks run\"; - reads it from stdin")
    p.add_argument("--list-file", type=given, metavar="FILE", help="for a replay of a past change: this list, instead of the one at the base")
    p.add_argument("--release", type=given, metavar="TAG", help="the last release: which areas changed since then, and which of them no completed pass covers")
    p.add_argument("--repo", type=given, help="with --release: owner/name, whose passes count; this folder's unless given")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    if a.release and (a.since or a.description or a.list_file) or a.repo and not a.release:
        p.error("--release goes with --base, --head and --repo only, and --repo with --release only")
    try:
        if a.release:
            d = release(a.repo_dir, a.base, a.head, a.release, a.repo)
            print(json.dumps(d, indent=1) if a.json else "\n".join(told_release(d)))
            return 1 if d["pass"] == "needed" else 0
        text = None
        if a.description:
            try:
                if a.description == "-":
                    text = sys.stdin.buffer.read().decode("utf-8-sig", "replace")
                else:
                    with open(a.description, encoding="utf-8-sig", errors="replace") as f:
                        text = f.read()
            except OSError as e:
                raise CantTell(f"{a.description} can't be read: {e.strerror or e}") from None
        d = decide(a.repo_dir, a.base, a.head, a.list_file, text, a.since)
    except CantTell as e:
        print(f"decide: can't tell: {e}", file=sys.stderr)
        return 2
    print(json.dumps(d, indent=1) if a.json else "\n".join(told(d)))
    return 1 if d["pass"] == "needed" else 0


if __name__ == "__main__":
    import decide as this  # by its name, as ledger.py has it: else there would be two of each class here
    sys.exit(this.main())
