"""Rules of a two-stage list and of a release (plugins/conductor/scripts), kept for every input, through the real commands on real git:
what a hand-written list's settings decide, and that "covered" is never said of a file that passes didn't attack all the way.

Run: python -m pytest -q -p no:cacheprovider tests/test_conductor_release_properties.py
"""
import contextlib
import fnmatch
import io
import json
import os
import posixpath
import shutil
import subprocess
import sys
import tempfile
from unittest import mock

import pytest

pytest.importorskip("hypothesis")
from hypothesis import Phase, example, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "plugins", "conductor", "scripts"))
import decide  # noqa: E402
import entries as en  # noqa: E402
import ledger  # noqa: E402
import passes  # noqa: E402

NO_SHRINK = set(Phase) - {Phase.shrink}  # where an example starts git dozens of times, shrinking one takes minutes


def examples(ci):
    """So many under the ci profile, and as many times more under explore as that profile has more."""
    return max(ci, ci * settings.default.max_examples // 500)


def remembering(git, known):
    """git as it is, asked once for what can't change: an answer about commits that are named by their full ids."""
    def ask(top, *args):
        fixed = args[0] in ("diff-tree", "ls-tree", "merge-base", "cat-file") and any(len(a) == 40 for a in args)
        if not fixed:
            return git(top, *args)
        if (top, args) not in known:
            known[top, args] = git(top, *args)
        return known[top, args]
    return ask


class Repo:
    """A repository in a folder of its own, this process's folder while it is in use, with a ledger of its own beside it.
    A commit is made from a dict of files, without a checkout."""

    def __enter__(self):
        self.tmp, self.was = os.path.realpath(tempfile.mkdtemp()), os.getcwd()
        self.top = os.path.join(self.tmp, "repo")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "CONDUCTOR_", "AGENTOPS_", "CLAUDE_", "PR_STANDARDS", "ARCHITECT_"))}
        env.update({f"{name}_HOME": os.path.join(self.tmp, name) for name in ("CONDUCTOR", "AGENTOPS", "PR_STANDARDS")},
                   HOME=self.tmp, USERPROFILE=self.tmp, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   PR_STANDARDS_PRIVATE_NAMES=os.path.join(self.tmp, "none.txt"))
        self.env = mock.patch.dict(os.environ, env, clear=True)
        self.git = mock.patch.object(decide, "git", remembering(decide.git, {}))
        self.env.__enter__()
        self.git.__enter__()
        self.n = 0
        subprocess.run(["git", "init", "-q", self.top], check=True)
        self.point("heads/main", None)
        with open(os.path.join(self.top, ".git", "config"), "a", encoding="utf-8") as f:
            f.write('[remote "origin"]\n\turl = https://github.com/someone/thing.git\n')
        with open(os.path.join(self.tmp, "none.json"), "w", encoding="utf-8") as f:
            f.write("[]")
        os.chdir(self.top)
        return self

    def __exit__(self, *_):
        os.chdir(self.was)
        self.git.__exit__(None, None, None)
        self.env.__exit__(None, None, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def commits(self, rows):
        """Makes commits in one go. rows: (files, parents: each an id, or the place of a row before). Returns their ids."""
        out = []
        for n, (files, parents) in enumerate(rows, 1):
            self.n += 1
            out.append(f"commit refs/made/x{self.n}\nmark :{n}\ncommitter T <t@example.com> {1700000000 + self.n} +0000\ndata 1\nx")
            out += [f"{'merge' if k else 'from'} {p if isinstance(p, str) else f':{p + 1}'}" for k, p in enumerate(parents)]
            out.append("deleteall")
            out += [f"M 100644 inline {f}\ndata {len(text.encode())}\n{text}" for f, text in files.items() if text is not None]
        marks = os.path.join(self.tmp, "marks")
        subprocess.run(["git", "-C", self.top, "fast-import", "--quiet", "--export-marks=" + marks], input="\n".join([*out, ""]).encode(), check=True)
        with open(marks, encoding="ascii") as f:
            ids = dict(line.split() for line in f)
        return [ids[f":{n}"] for n in range(1, len(rows) + 1)]

    def point(self, name, commit):
        """A branch or a tag at a commit; with none, HEAD at the branch."""
        path = os.path.join(self.top, ".git", *(["HEAD"] if commit is None else ["refs", *name.split("/")]))
        with open(path, "w", encoding="ascii", newline="\n") as f:
            f.write(f"ref: refs/{name}\n" if commit is None else commit + "\n")

    def run(self, main, *args):
        """(exit code, what it printed, what it said on the side)."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def ledger(self, *args):
        code, out, err = self.run(ledger.main, *args, "--offline")
        assert code == 0, (args, out, err)
        return out.strip()


# ---------------------------------------------------------------- what the settings of a list decide

# each line with what it says: a pattern's shell form; a setting's value; a line of these kinds that can't be read
LINES = {
    "src/copy.py": ("file", "src/copy.py"), "  ./src/copy.py   # moves recordings": ("file", "src/copy.py"), "src/clock/*": ("file", "src/clock/*"),
    "src/*.json": ("file", "src/*.json"), "lib/": ("file", "lib/*"), "tools/?.py": ("file", "tools/?.py"), "tests/test_a.py": ("file", "tests/test_a.py"),
    "docs/*": ("file", "docs/*"), "*.py": ("file", "*.py"), "src/new.py": ("file", "src/new.py"), "src/clock/new.py": ("file", "src/clock/new.py"), "scr/*": ("file", "scr/*"),
    "# at once: new program files in src/": ("folder", "src/"), "#at once:  new program files in ./lib/": ("folder", "lib/"), "# at once: new program files in lib/": ("folder", "lib/"),
    "# At Once: New program files in src/clock/ ": ("folder", "src/clock/"), "# at once: new program files in scr/": ("folder", None),
    "# at once: new program files in Src/": ("folder", None), "# at once: new program files in src/copy.py/": ("folder", None),
    "# at once: new program files in src/, lib/": ("folder", None), "# at once: new program files in src/*/": ("folder", None),
    "# at once: more than 3 changed lines": ("most", 3), "#\tat once : more than  10 changed lines": ("most", 10), "# at once: more than 10 changed lines": ("most", 10), "# at once: more than 0 changed lines": ("most", 0),
    "# AT ONCE: MORE THAN 60 CHANGED LINES": ("most", 60), "# at once: more than 60 changed lines": ("most", 60), "# size: small": ("size", "small"), "# Size:SMALL": ("size", "small"),
    "# area: the clock": ("area", "the clock"), "# AREA: The  Clock": ("area", "the clock"), "# area: moves files": ("area", "moves files"), "# area:": ("area", "other listed files"),
    "# at once: new program files in src": ("bad", None), "# at once: new program files outside src/": ("bad", None), "# at once: more than 1,000 changed lines": ("bad", None),
    "# at once: more than -3 changed lines": ("bad", None), "# at once: more than 60 changed lines in src/": ("bad", None), "# at once: at most 60 changed lines": ("bad", None),
    "# size: smal": ("bad size", None), "# at-once: more than 60 changed lines": ("bad", None), "# new program files in src/": ("bad", None),
    "lib/x.py  # at once: new program files in lib/": ("behind", "lib/x.py"), "at once: new program files in lib/": ("bad", None), "at_once.py": ("file", "at_once.py"), "# at once: nothing": ("bad", None), "# at once: more than 3.5 changed lines": ("bad", None),
    "# what is attacked at once: nothing": None, "# # size: small": None, "src/copy.py#x": ("file", "src/copy.py#x"), "": None, "   ": None,
}
KINDS = {k: [x for x, v in LINES.items() if (v or ["none"])[0].split()[0].replace("behind", "bad") == k]
         for k in ("file", "folder", "most", "size", "area", "bad", "none")}
LISTS = st.lists(st.sampled_from(["file", "file", "file", "area", "area", "folder", "most", "most", "size", "bad", "none"]).flatmap(lambda k: st.sampled_from(KINDS[k])), max_size=9)
OLD = ("src/copy.py", "src/clock/tick.py", "src/clock/face.json", "src/show.py", "lib/x.py", "tools/t.py", "tests/test_a.py", "docs/how.md")
NEW = ("src/new.py", "src/clock/new.py", "src/new.json", "lib/new.PS1", "lib/__init__.py", "tools/n.py", "new.py", "src2/new.py", "tests/new.py")
SIZES = st.sampled_from([0, 1, 1, 2, 3, 4, 9, 10, 11, 50, 51, 60, 61])  # either side of every limit
CHANGES = st.dictionaries(st.sampled_from(OLD + NEW), SIZES, max_size=4)
BACK = -1  # of a change after a pass: the file is again what it was at the base


def changed(tree, change, tag, base=None):
    """A tree with so many lines of each of these files changed: 0 takes a file away."""
    out = dict(tree)
    for f, n in change.items():
        out[f] = base.get(f) if n == BACK else None if n == 0 else (tree.get(f) or "") + "".join(f"{tag} {k}\n" for k in range(n))
    return out


def count(old, new):
    return len(set((old or "").splitlines()) ^ set((new or "").splitlines()))


def what_the_list_says(lines, trees):
    """The answer by the README's words. trees: where the change left the base, the commit after a pass (or None), the head."""
    said = [LINES[x] for x in lines if LINES[x]]
    rules, area = [], "other listed files"
    for kind, value in said:
        area = value if kind == "area" else area
        rules += [(value, area)] if kind in ("file", "behind") else []
    folders = [v for k, v in said if k == "folder"]
    folders = None if None in folders or not folders else folders  # a folder that isn't there counts for nothing: all files do, then
    most, small = min([v for k, v in said if k == "most"], default=None), any(k == "size" for k, _ in said)
    if any(k in ("bad", "behind") for k, _ in said):  # the others may loosen more than they would beside that one
        folders = most = None
    waits = any(k in ("most", "bad", "behind") for k, _ in said)  # then the release looks at a new settings file too
    base, since, head = trees

    def test_or_doc(f):
        return f.startswith(("tests/", "docs/"))

    def names(f):
        """(whether in full, which place) for each pattern that names the file, the one that says its area first."""
        def matches(p):
            return f == p or ("*" in p or "?" in p) and fnmatch.fnmatchcase(f, p) and not test_or_doc(f)
        hits = [(f != p, n) for n, (p, _) in enumerate(rules) if matches(p)]
        return sorted(hits)

    def at_once(f):
        return folders is None or any(f.startswith(d) for d in folders)

    def program(f):
        return f.lower().endswith((".py", ".ps1")) and not test_or_doc(f) and not f.endswith("__init__.py")

    def holds(new):
        """file -> whether it counts as a new program file, for what this change holds."""
        out = {}
        for f in OLD + NEW:
            if base.get(f) != new.get(f):
                if not base.get(f) and program(f) and at_once(f):
                    out[f] = True
                elif names(f) and (base.get(f) or program(f) or waits):
                    out[f] = False
        return out
    held, was = holds(head), base
    if since is not None:
        pool, was = {**holds(since), **held}, since
        held = {f: program(f) and not since.get(f) and at_once(f) for f in pool if since.get(f) != head.get(f)}
    n = sum(count(was.get(f), head.get(f)) for f in held)
    if not held:
        return "not needed", None, None, [], held
    if most is not None and n <= most and all(names(f) and not new for f, new in held.items()):
        found = {rules[names(f)[0][1]][1] for f in held}
        return "at the release", None, n, [a for a in dict.fromkeys(a for _, a in rules) if a in found], held
    new = any(program(f) and not was.get(f) for f in held)
    return "needed", "small" if small or n <= 50 and not new else "full", n, [], held


@settings(max_examples=examples(30), phases=NO_SHRINK)
@given(LISTS, CHANGES, st.none() | st.dictionaries(st.sampled_from(OLD + NEW), SIZES | st.just(BACK), max_size=4), LISTS, st.sampled_from(["\n", "\r\n"]))
@example(["# at once: new program files in src/", "# at once: new program files in scr/"], {"new.py": 1}, None, [], "\n")
@example(["# at once: more than 10 changed lines", "# at once: more than 3 changed lines", "src/copy.py"], {"src/copy.py": 4}, None, [], "\n")
@example(["# at once: more than 60 changed lines", "# area: the clock", "src/clock/*", "# area: moves files", "src/copy.py", "*.py"],
         {"src/copy.py": 2, "src/clock/tick.py": 2, "src/new.py": 1}, {"src/new.py": 1}, ["# size: small"], "\r\n")
@example(["# at once: more than 60 changed lines", "# at once: new program files in lib/", "# area: moves files", "*.py", "# area: the clock", "src/clock/new.py"],
         {"src/clock/new.py": 3, "src2/new.py": 3}, None, [], "\n")
@example(["# AREA: The  Clock", "src/copy.py", "# area: the clock", "src/clock/*", "# at once: more than 10 changed lines"],
         {"src/copy.py": 1, "src/clock/tick.py": 1}, None, [], "\n")
@example(["# at once: new program files in src/", "src/copy.py"], {"src2/new.py": 1}, None, [], "\n")
@example(["# at once: more than 10 changed lines", "src/copy.py"], {"src/copy.py": 10}, None, [], "\n")
@example(["# at once: more than 10 changed lines", "src/new.py"], {"src/new.py": 1}, None, [], "\n")
@example(["# at once: more than 3 changed lines", "src/copy.py"], {"src/copy.py": 4}, {"src/copy.py": BACK}, [], "\n")
@example(["# at once: more than 3 changed lines", "src/*.json"], {"src/new.json": 3}, {"src/new.json": 1}, [], "\n")
@example(["# at once: new program files in src", "src/*.json"], {"src/new.json": 3}, None, [], "\n")
@example(["# at once: new program files in src/", "src/*.json"], {"src/new.json": 3}, None, [], "\n")
def test_what_a_list_decides_is_what_it_says(lines, change, later, own, end):
    """The command's answer, by a plain reading of the list at the base's tip. The change brings a list of its own, which counts for nothing."""
    tree = {f: f"{f} 1\n{f} 2\n" for f in OLD}
    head = changed(tree, change, "a")
    since, head = (None, head) if later is None else (head, changed(head, later, "b", tree))
    lists = [{decide.LIST: end.join(text) + end} for text in (["src/*", "# size: small"], lines, own)]
    with Repo() as r:
        rows = [({**tree, **lists[0]}, []), ({**tree, **lists[1]}, [0]), ({**(since or head), **lists[2]}, [0])]
        ids = r.commits(rows + ([] if since is None else [({**head, **lists[2]}, [2])]))
        r.point("heads/main", ids[1])
        code, out, err = r.run(decide.main, "--base", "main", "--head", ids[-1], "--json", *([] if since is None else ["--since", ids[2]]))
    want, size, n, areas, held = what_the_list_says(lines, (tree, since, head))
    assert code == (want == "needed"), err
    d = json.loads(out)
    # an area has the name it was first given, however its later lines write it
    assert (d["pass"], d["size"], [a.casefold() for a in d["areas"]]) == (want, size, areas) and d["lines"] == (n if want == "needed" or areas else d["lines"])
    assert (d["by_list"], d["by_new_file"]) == (sorted(f for f in held if not held[f]), sorted(f for f in held if held[f]))
    kinds = [(LINES[x] or [None])[0] for x in lines]
    assert sum("can't be read" in x or "isn't a comment of its own" in x for x in d["notes"]) == sum(k in ("bad", "behind", "bad size") for k in kinds)
    assert any("holds no file" in x for x in d["notes"]) == (("folder", None) in [LINES[x] for x in lines] and not {"bad", "behind"} & {*kinds})
    if areas:
        assert "Attack left for the release: " + "; ".join(d["areas"]) in decide.told(d)[0].splitlines()


PARTS = st.lists(st.sampled_from(["src", "src", "src", "clock", "lib", "Src", "scr", "", ".", "..", "*", " ", "copy.py"]), min_size=1, max_size=4)


@contextlib.contextmanager
def with_folders():
    with Repo() as r:
        yield r.top, r.commits([({"src/copy.py": "1\n", "src/clock/tick.py": "1\n", "lib/x.py": "1\n"}, [])])[0]


def lets_through(top, commit, folder):
    """Whether the line is taken, without a word, and a new program file in the very folder that it names needs no pass."""
    listing = decide.list_in(f"# at once: new program files in {folder}\n".encode(), "x")
    try:
        listing = decide.usable(listing, top, commit)
    except decide.CantTell:
        return False
    assert (listing.folders is None) == bool(listing.notes)
    inside = posixpath.normpath(folder.lstrip("/")) + "/new.py"
    return not decide.is_new(decide.Changed(posixpath.normpath(inside), False, "100644 x", 1), listing)


def test_a_folder_is_used_as_named_or_not_at_all():
    """However its path is spelled: a mistake in it means more attacks, never fewer."""
    with with_folders() as at:
        @settings(phases=NO_SHRINK)
        @given(PARTS, st.sampled_from(["", "", "./", "/"]))
        @example(["src"], "./")
        @example([" ", "src"], "")
        @example(["src", ""], "")  # fuzz-1: git finds the folder by such a path, and no file's name starts with it
        @example(["src", "."], "")
        @example([".", ".", "src"], "")
        @example(["src", "", "clock"], "")
        @example([".", "."], "")
        def check(parts, before):
            folder = " ".join((before + "/".join(parts) + "/").split())  # in these lines, any run of spaces is one
            assert not lets_through(*at, folder), folder
        check()


# ---------------------------------------------------------------- a release, through the commands

HELD = {"src/copy.py": "the Copy", "src/clock/tick.py": "the clock", "src/clock/tock.py": "the clock"}  # listed files, and their areas
AREAS = ("the clock", "the Copy")
STAGED = "# at once: new program files in lib/\n# at once: more than 99 changed lines\n# area: the clock\nsrc/clock/*\n# area: the Copy\nsrc/copy.py\n"
OWN = "# area: mine\nsrc/clock/*\nsrc/show.py\n"  # the list on every branch beside main: it counts for nothing
EDIT = st.dictionaries(st.sampled_from([*HELD, "src/copy.py", "src/show.py"]), st.sampled_from([(0,), (1,), (2,), (0, 2), (0, 1, 2), (), (0,), (2,)]), min_size=1, max_size=2)
PULL = st.fixed_dictionaries({
    "edit": EDIT, "behind": st.booleans(),                    # cut from main as it is, or as it was one pull request ago
    "pass": st.sampled_from(["none", "done", "done", "done", "open", "void", "void opening", "another repository"]),
    "fix": st.none() | EDIT, "sync": st.sampled_from(["", "before", "between", "after"]),  # when it merges main
    "later": st.none() | st.tuples(EDIT, st.booleans()),      # more work after the pass, and whether a pass on that alone followed
    "lands": st.sampled_from(["squash", "merge"])})
AREA_PASS = st.fixed_dictionaries({"area": st.sampled_from(AREAS), "from": st.sampled_from(["v1", "v1", "last"]), "edit": st.none() | EDIT,
                                   "fix": st.none() | EDIT, "moved": st.none() | EDIT, "fate": st.sampled_from(["done", "done", "done", "void", "open"])})


class Story(Repo):
    """What happens to a repository between two releases, by the real commands, and what really was attacked of it, kept beside
    it: for each file, from which content to which an attack looked. Each change writes lines that were never there before."""

    def start(self):
        self.fresh, self.pr, self.steps = 0, 0, {f: [] for f in HELD}
        with open(os.path.join(self.tmp, "found.json"), "w", encoding="utf-8") as f:
            f.write('[{"id": "x-1", "severity": "S3", "verdict": "confirmed"}]')
        self.main = self.old = self.commit({f: ("one", "two", "three") for f in (*HELD, "src/show.py")}, [], STAGED)
        self.point("heads/main", self.main[0])

    def commit(self, files, parents, listing=OWN):
        text = {f: None if v is None else "".join(f"{x}\n" for x in v) for f, v in files.items()}
        return self.commits([({**text, decide.LIST: listing}, [p[0] for p in parents])])[0], files

    def edited(self, files, edit):
        out = dict(files)
        for f, places in edit.items():
            self.fresh += 1
            old = out[f] or ("-", "-", "-")
            out[f] = None if not places and out[f] else tuple(f"new {self.fresh}" if k in places or not places else x for k, x in enumerate(old))
        return out

    def merged(self, base, ours, theirs):
        """Both sides' changes; where both changed one line, ours."""
        out = {}
        for f in base:
            a, b, c = base[f], ours[f], theirs[f]
            out[f] = c if b == a else b if c == a or b is None or c is None or a is None else tuple(z if y == x else y for x, y, z in zip(a, b, c))
        return out

    def opened(self, commit, *more, repo="someone/Thing"):
        return self.ledger("pass-open", "--pr", str(self.pr), "--repo", repo, "--commit", commit[0], "--base", "main", "--size", "small", "--attacker", "all",
                           "--findings", os.path.join(self.tmp, "found.json"), *more)

    def completed(self, name, commit, fix=None):
        return self.ledger("pass-complete", name, "--final", commit[0], "--first", "1/1", "--fresh", "1/1",
                           *(["--fix", "x-1=" + fix[0], "--fix-attack", os.path.join(self.tmp, "none.json")] if fix else []))

    def void(self, name):
        self.ledger("correct", name, "--void", "--note", "x")

    def attacked(self, start, end, files=HELD, ends=HELD):
        """ends: the files for which that is good to end at, and not only to lead on from: the pass left them like that."""
        for f in files:
            if start[f] != end[f]:
                self.steps[f].append((start[f], end[f], f in ends))

    def pull(self, p):
        self.pr += 1
        cut = self.old if p["behind"] else self.main
        work = self.commit(self.edited(cut[1], p["edit"]), [cut])

        def sync(work, cut):
            return (self.commit(self.merged(cut[1], work[1], self.main[1]), [work, self.main]), self.main) if cut != self.main else (work, cut)
        if p["sync"] == "before":
            work, cut = sync(work, cut)
        if p["pass"] != "none":
            name = self.opened(work, repo="else/thing" if p["pass"] == "another repository" else "someone/Thing")
            looked, at = work[1], cut[1]
            if p["sync"] == "between":  # as an ordinary pass is measured from where its change leaves main, main's own is never taken for its work
                work, cut = sync(work, cut)
            fix = self.commit(self.edited(work[1], p["fix"]), [work]) if p["fix"] else None
            work = fix or work
            if p["pass"] != "open":
                done = self.completed(name, work, fix)
            first, since = (cut[1], work[1]), work
            if p["later"]:
                work = self.commit(self.edited(work[1], p["later"][0]), [work])
            second = p["later"] and p["later"][1] and p["pass"] in ("done", "void", "void opening")
            if second:
                self.completed(self.opened(work, "--since", since[0]), work)
            if p["pass"] in ("void", "void opening"):  # what rests on it falls with it
                self.void(done if p["pass"] == "void" else name)
            if p["pass"] == "done":
                self.attacked(at, looked, ends=[f for f in HELD if looked[f] == first[1][f] != first[0][f]])
                self.attacked(*first)
                if second:
                    self.attacked(cut[1], work[1])
        if p["sync"] == "after":
            work, cut = sync(work, cut)
        self.old, tree = self.main, self.merged(cut[1], work[1], self.main[1])
        self.main = self.commit(tree, [self.main, work] if p["lands"] == "merge" else [self.main], STAGED)
        self.point("heads/main", self.main[0])

    def release(self, tag, a_passes):
        """The release's own pull request, with passes on areas. Returns its head."""
        self.pr += 1
        work, cut, last = self.commit(self.main[1], [self.main]), self.main, {}
        for p in a_passes:
            work = self.commit(self.edited(work[1], p["edit"]), [work]) if p["edit"] else work
            start = last.get(p["area"], tag) if p["from"] == "last" else tag
            files = [f for f, a in HELD.items() if a == p["area"]]
            if all(start[1][f] == work[1][f] for f in files):
                continue
            name = self.opened(work, "--release", start[0], "--area", p["area"])
            looked = work[1]
            if p["moved"]:  # somebody merges a small change, and the release takes it in
                self.main = self.commit(self.edited(self.main[1], p["moved"]), [self.main], STAGED)
                self.point("heads/main", self.main[0])
                work, cut = self.commit(self.merged(cut[1], work[1], self.main[1]), [work, self.main]), self.main
            by_others = {f for f in files if work[1][f] != looked[f]}  # what it became by that, no attack of this pass looked at
            mended = {*(p["fix"] or {})}
            fix = self.commit(self.edited(work[1], p["fix"]), [work]) if mended else None
            work = fix or work
            if p["fate"] != "open":
                done = self.completed(name, work, fix)
                last[p["area"]] = work
                if p["fate"] == "void":
                    self.void(done)
                else:
                    self.attacked(start[1], looked, files, [f for f in files if f not in by_others and looked[f] == work[1][f]])
                    self.attacked(start[1], work[1], [f for f in files if f not in by_others and (f in mended or start[1][f] != looked[f])])
        return work

    def leads(self, f, start, end):
        reached = {start}
        for _ in self.steps[f]:
            reached |= {b for a, b, _ in self.steps[f] if a in reached}
        return start == end or any(a in reached and b == end and good for a, b, good in self.steps[f])


def told_of_a_release(before, pulls, a_passes, behind, cut_line):
    """Lives a story and asks about its release. Returns (what the answer should be, what it was): each the exit code, the answer,
    each area's files and those of them not attacked, and the exit code once a line of the ledger can't be read."""
    with Story() as s:
        s.start()
        for p in before:
            s.pull(p)
        tag = s.main
        s.point("tags/v1", tag[0])
        for p in pulls:
            s.pull(p)
        head, late = s.release(tag, a_passes), False
        if behind:
            new = s.edited(s.main[1], behind)
            late = any(new[f] != s.main[1][f] for f in HELD)
            s.main = s.commit(new, [s.main], STAGED)
            s.point("heads/main", s.main[0])

        def answer():
            differ = [f for f in HELD if tag[1][f] != head[1][f]]
            gaps = [f for f in differ if not s.leads(f, tag[1][f], head[1][f])]
            areas = {a: (sorted(f for f in differ if HELD[f] == a), sorted(f for f in gaps if HELD[f] == a)) for a in AREAS if any(HELD[f] == a for f in differ)}
            code = 2 if late else 1 if gaps else 0
            return code, None if late else ("needed" if gaps else "covered" if differ else "not needed", areas), 2 if cut_line and differ and not gaps else code
        want = answer()
        args = ["--base", "main", "--head", head[0], "--release", "v1", "--json"]
        code, out, err = s.run(decide.main, *args)
        d = json.loads(out) if code != 2 else None
        again = code
        if cut_line:  # it could be a correction: then "covered" is no answer
            s.ledger("add", "--plugin", "fuzz", "--kind", "fuzz.run", "--repo", "a/b", "--count", "bugs=0")  # there is a ledger, if there was none
            with open(os.path.join(s.tmp, "CONDUCTOR", "ledger", "entries", "w-cut.jsonl"), "w", encoding="ascii") as f:
                f.write('{"id": "20')
            again = s.run(decide.main, *args)[0]
        got = code, d and (d["pass"], {a["area"]: (sorted(a["files"]), sorted(a["not_attacked"])) for a in d["areas"]}), again
        return want, got, err


P = {"edit": {"src/copy.py": (0,)}, "behind": False, "pass": "done", "fix": None, "sync": "", "later": None, "lands": "squash"}
A = {"area": "the Copy", "from": "v1", "edit": None, "fix": None, "moved": None, "fate": "done"}


@settings(max_examples=examples(6), phases=NO_SHRINK)
@given(st.lists(PULL, max_size=1), st.lists(PULL, max_size=3), st.lists(AREA_PASS, max_size=3), st.none() | st.none() | EDIT, st.booleans())
@example([], [P, dict(P, edit={"src/copy.py": (2,)}, behind=True)], [], None, True)                         # side by side: each attacked, not together
@example([], [P, dict(P, edit={"src/copy.py": (2,)}, behind=True, sync="between", lands="merge")], [], None, True)  # the second took the first in
@example([], [dict(P, **{"pass": "none"}), dict(P, edit={"src/copy.py": (2,)}, behind=True, sync="between")], [], None, False)
@example([], [dict(P, later=({"src/copy.py": (1,)}, True))], [], None, False)
@example([], [dict(P, later=({"src/copy.py": (1,)}, True), **{"pass": "void"})], [], None, False)
@example([], [dict(P, later=({"src/show.py": (1,)}, True), **{"pass": "void"})], [], None, False)           # the later one can't vouch for itself
@example([P], [dict(P, edit={"src/copy.py": ()}, **{"pass": "none"})], [A, dict(A, edit={"src/copy.py": (1,)}, **{"from": "last"})], None, True)
@example([], [dict(P, **{"pass": "none"}), dict(P, edit={"src/clock/tick.py": (1,)}, **{"pass": "none"})], [A, dict(A, area="the clock", fix={"src/clock/tock.py": (1,)})], None, True)
@example([], [P], [], {"src/clock/tick.py": (1,)}, False)
def test_a_release_is_covered_when_attacks_lead_all_the_way(before, pulls, a_passes, behind, cut_line):
    want, got, err = told_of_a_release(before, pulls, a_passes, behind, cut_line)
    assert got == want, err


@pytest.mark.parametrize("place", [(2,), (0,)])
def test_what_main_brings_in_while_an_areas_pass_is_open_was_not_attacked(place):
    """fuzz-2. The pass attacked the area's change; then a small change that waited for the release was merged, and the release took it in."""
    waits = dict(P, **{"pass": "none"})
    want, got, err = told_of_a_release([], [waits], [dict(A, moved={"src/copy.py": place})], None, False)
    assert got == want, err


# ---------------------------------------------------------------- which passes count, in a series that rest on each other

AT = st.fixed_dictionaries({f: st.integers(0, 3) for f in ("a.py", "b.py")})
FATES = ["done", "done", "done", "done", "open", "void", "void opening", "two versions", "two openings", "another repository", "base not here", "corrected", "left unsaid"]
ROWS = st.lists(st.tuples(AT, AT, st.booleans(), st.sampled_from(FATES), st.booleans()), min_size=1, max_size=4)


@settings(max_examples=max(300, settings.default.max_examples))
@given(AT, AT, ROWS)
@example({"a.py": 0, "b.py": 0}, {"a.py": 2, "b.py": 0}, [({"a.py": 0, "b.py": 0}, {"a.py": 1, "b.py": 0}, False, "base not here", False),
                                                          ({"a.py": 0, "b.py": 0}, {"a.py": 2, "b.py": 0}, True, "done", False)])
def test_a_pass_that_rests_on_another_counts_as_long_as_that_one_does(then, now, rows):
    """Each row is a pass of one pull request: what the files were where it left main, at its end, whether it attacked only what came after
    the one before, what became of it, and whether it says nothing of b.py. Nothing but the entries: no git."""
    kept, began, series = [], {}, []
    score = {"caught": 1, "planted": 1}
    for n, (start, end, later, fate, narrow) in enumerate(rows):
        base, commit = f"{2 * n:040x}", f"{2 * n + 1:040x}"
        began[base] = None if fate == "base not here" else {f: f"x {v}" for f, v in start.items()}
        files = {f: f"x {v}" for f, v in end.items() if v != start[f] and not (narrow and f == "b.py")}
        before = series[-1] if later and series else None
        left = before and [f for f in files if before["end"][f] == end[f] or before["end"][f] != before["start"][f]]
        held = {"base": base, "ref": "refs/heads/main", "scope": "rules", "files": files, "left": before and {"since": before["commit"], "files": left}}
        held = {k: v for k, v in held.items() if v is not None}
        common = {"at": f"2026-01-02T03:04:{n:02}Z", "writer": "w-1", "plugin": "conductor", "pr": 1, "repo": "c/d" if fate == "another repository" else "A/b"}
        opening = dict(common, id=f"p{n}", kind=passes.OPENED, commit=commit, size="small", attackers=[{"lens": "all"}], held=held,
                       since=before and before["commit"])
        done = dict(common, id=f"q{n}", kind=passes.COMPLETED, commit=commit, attacked=commit, held=held, planted={"first": score, "fresh": score}, **{"pass": f"p{n}"})
        kept += [opening] + ([] if fate == "open" else [dict(done, held=dict(held, files=dict.fromkeys(files, "x 9"))) if fate == "corrected" else done])
        if fate == "left unsaid":  # only the opening says what was left to an earlier pass
            kept[-1] = dict(done, held={k: v for k, v in held.items() if k != "left"})
        void = {"kind": "correction", "void": True, "note": "x"}
        kept += {"void": [dict(common, id=f"r{n}", corrects=f"q{n}", **void)], "void opening": [dict(common, id=f"r{n}", corrects=f"p{n}", **void)],
                 "two versions": [dict(done, cost_usd=1)], "two openings": [dict(opening, cost_usd=1)], "corrected": [dict(done, id=f"r{n}", corrects=f"q{n}", note="x")]}.get(fate, [])
        good = (fate in ("done", "corrected", "base not here") or fate == "left unsaid" and not before) and (before is None or before["good"] and set(left) <= set(before["files"]))
        series.append({"start": start, "end": end, "commit": commit, "files": files, "good": good, "here": fate != "base not here"})
    gaps, said = passes.not_attacked(en.Ledger([en.sealed(e) for e in kept]), "a/B", {f: f"x {v}" for f, v in then.items()}, {f: f"x {v}" for f, v in now.items()},
                                     lambda base, files: began[base], lambda newer, older: False)
    for f in then:
        reached = {then[f]}
        for _ in series:
            reached |= {p["end"][f] for p in series if p["good"] and p["here"] and f in p["files"] and p["start"][f] in reached}
        assert (f in gaps) == (now[f] not in reached), said
    for p, (_, _, _, fate, _) in zip(series, rows):  # one that stands and isn't counted is named
        if p["files"] and fate in ("done", "base not here", "corrected", "void opening") and not (p["good"] and p["here"]):
            assert any("isn't counted" in line for line in said)
