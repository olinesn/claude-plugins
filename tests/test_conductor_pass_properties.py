"""Rules that decide.py and a pass's coverage keep for every input (plugins/conductor/scripts), not for a few examples.

Run: python -m pytest -q -p no:cacheprovider tests/test_conductor_pass_properties.py
"""
import hashlib
import os
import re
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


# ---------------------------------------------------------------- the list's patterns

def plainly(pattern, path):
    """What a pattern matches, the slow way: one character at a time."""
    if not pattern:
        return not path
    if pattern[0] == "*":
        return any(plainly(pattern[1:], path[n:]) for n in range(len(path) + 1))
    return bool(path) and pattern[0] in ("?", path[0]) and plainly(pattern[1:], path[1:])


@given(st.text("ab/.*?[]\\+\n", max_size=7), st.text("ab/.[]\\+\n", max_size=7))
def test_a_pattern_matches_what_it_says(pattern, path):
    assert bool(decide.matcher(pattern).match(path)) == plainly(pattern + "*" if pattern.endswith("/") else pattern, path)


@given(st.lists(st.sampled_from(["src/a.py", "lib/*", "# note", "", "  ", "x/y z.py", "ü.py"]), max_size=6), st.sampled_from(["\n", "\r\n"]),
       st.booleans(), st.sampled_from(["", " ", "\t"]), st.sampled_from(["", "  # why", "\t# a # b"]))
def test_a_list_reads_the_same_however_an_editor_saved_it(lines, end, mark, before, after):
    data = ("\ufeff" if mark else "") + "".join(before + line + (after if line.strip() else "") + end for line in lines)
    assert decide.list_in(data.encode("utf-8"), "x").patterns == [line for line in lines if line.strip() and not line.startswith("#")]


NAMES = st.lists(st.sampled_from(["a", "b", " ", "#", "ü", "日", "*", "[", "/", ".", "\\", "\u2028", "\x0c"]), min_size=1, max_size=6).map("".join).filter(
    lambda name: name == name.strip() and name[0] not in "#./" and not re.search(r"\s#", name))


@given(st.lists(NAMES, max_size=5), st.sampled_from(["\n", "\r\n", "\r"]), st.booleans())
def test_a_list_holds_the_names_written_in_it(names, end, last):
    """A "#" inside a name is part of it: cut there, the file would be off the list without a word."""
    assert decide.list_in((end.join(names) + (end if last else "")).encode("utf-8"), "x").patterns == names


FOLDERS = st.lists(st.sampled_from(["src", "clock", ".github", "vendor", "third_party", "tests", "test", "docs", "doc", "e2e", "testdata", "latest", "attest", "my docs", "testing"]), max_size=3)
FILE = st.sampled_from(["copy.py", "tool.PY", "ü.sh", "a.bat", "rig.ino", "io.h", "contest.py", "latest.py", "test.py", "protest_x.py", "data.bin", "Makefile",
                        "test_x.py", "test-rig.ino", "x_test.py", "x.test.mjs", "conftest.py", "notes.md", "why.rst", "why.txt", "rig.json", "pins.csv", "__init__.py"])
PATHS = st.builds(lambda folders, name: "/".join([*folders, name]), FOLDERS, FILE)


def is_test_or_doc(path):
    *folders, name = path.split("/")
    stem, ext = os.path.splitext(name)
    return (bool({"test", "tests", "e2e", "testdata", "doc", "docs"} & set(folders)) or name.startswith(("test_", "test-")) or name == "conftest.py"
            or stem.endswith(("_test", "-test", ".test")) or ext in (".md", ".rst"))


@st.composite
def patterns_for(draw, path):
    """A pattern that has something to do with a path: the path itself, a folder it is in, or with some of it as "*" or "?"."""
    cut = sorted((draw(st.integers(0, len(path))), draw(st.integers(0, len(path)))))
    return draw(st.sampled_from([path, path[:path.rfind("/") + 1] or path, path[:path.find("/") + 1] or path, path[:cut[0]] + "*" + path[cut[1]:],
                                 path[:cut[0]] + "?" + path[cut[0] + 1:], "*" + path, path[:cut[1]], path + "x"]))


@given(st.data(), PATHS, st.lists(PATHS, max_size=2))
def test_a_wide_pattern_leaves_out_tests_and_docs_and_a_full_name_never(data, path, others):
    patterns = [data.draw(patterns_for(p)) for p in [path, *others]]
    hit = [p for p in patterns if plainly(p + "*" if p.endswith("/") else p, path)]
    assert decide.listed(patterns, path) == any(not set(p) & set("*?") and not p.endswith("/") or not is_test_or_doc(path) for p in hit)


@given(PATHS)
def test_a_program_file_is_one_by_its_extension_outside_tests_and_docs(path):
    code = os.path.splitext(path)[1].lower() in (".py", ".sh", ".bat", ".ino", ".h", ".mjs")
    assert decide.is_program(path) == (code and not is_test_or_doc(path) and not path.endswith("__init__.py"))


SIZES = st.integers(0, 3) | st.sampled_from([24, 25, 26, 49, 50, 51]) | st.none()


@given(st.lists(st.tuples(st.sampled_from(["a.py", "b.bin", "c.sh", "d.txt", "e/f.py"]), st.booleans(), SIZES, st.booleans()), max_size=5, unique_by=lambda r: r[0]))
@example([("a.py", True, 50, True), ("c.sh", True, 50, False)])
@example([("a.py", True, 25, True), ("b.bin", True, 26, True)])
def test_small_is_at_most_50_counted_lines_and_no_new_program_file(rows):
    """rows: path, whether it existed, its changed lines, whether the pass holds it."""
    files = [decide.Changed(path, existed, "100644 0", lines) for path, existed, lines, _ in rows]
    held = [r for r in rows if r[3]]
    size, lines = decide.size_of(files, [r[0] for r in held])
    unknown = any(r[2] is None for r in held)
    assert lines == (None if unknown else sum(r[2] for r in held))
    assert size == ("full" if unknown or lines > 50 or any(not r[1] and r[0].endswith((".py", ".sh")) for r in held) else "small")


# ---------------------------------------------------------------- the reasons instead of a pass

HELD, NEW = ["src/copy.py", "b (1).py"], ["tool.py"]
GOOD = ["No pass: comments only", "No pass: a revert of #1", "- No pass (src/copy.py, tool.py): fixes red-team finding a-1",
        "No pass (tool.py): can't be silently wrong: a person reads all of it"]
PIECES = st.sampled_from([*GOOD, "## Checks run", "**Checks run**", "## Change", "### Checks run", "```", "~~~", "````", "<!--", "-->", "", "text", "- item",
                          "No pass: small", "> quote", "\t", "<!-- x -->", "`<!--`"]) | st.text(max_size=8)


@given(st.lists(PIECES, max_size=12), st.sampled_from(["\n", "\r\n"]))
def test_a_description_never_breaks_it_and_a_reason_is_for_files_it_may_be_for(lines, end):
    taken, refused = decide.reasons(end.join(lines), HELD, NEW)
    for t in taken:
        assert t["files"] and t["reason"] and set(t["files"]) <= set(NEW if t["reason"] == decide.HARMLESS[0] else HELD)
    assert all(r["line"] and r["why"] for r in refused)
    if not any("checks run" in line.lower() for line in lines):
        assert not taken and not refused


@given(st.sampled_from(GOOD), st.sampled_from([("```", "```"), ("~~~~", "~~~~"), ("````\n```", "````"), ("<!--", "-->"), ("<!-- a", "b -->"), ("```sh", "```")]),
       st.lists(st.sampled_from(["text", "", "- item"]), max_size=3))
def test_a_reason_that_a_reader_does_not_see_is_none(line, wrap, around):
    hidden = [wrap[0], *around, line, *around, wrap[1]]
    head = ["## Checks run", *around, ""]
    assert decide.reasons("\n".join([*head, *hidden]), HELD, NEW)[0] == []
    seen = decide.reasons("\n".join([*head, *hidden, "", line, ""]), HELD, NEW)[0]
    assert len(seen) == 1


# A description made of blocks, each made so that what a reader of it sees is known: no Markdown is read here.
# A block is (its lines, the reasons a reader sees in it). A reason is (its text, the files it is for: [] when it isn't allowed).

ON_LIST, ADDED = ["src/copy.py", "b (1).py", "src/a, b.py", "tests/test_x.py"], ["tool.py", "dev/new one.sh"]
WHY_LISTED = ["a revert of #12", "Reverts abc1234", "comments only", "changes to comments only.", "fixes red-team finding contract-1",
              "a fix of the fault the red team recorded as `copy-step-3`"]
WHY_ADDED = ["can't be silently wrong: a person reads all of it", "can\u2019t be silently wrong: it only prints", "cannot be silently wrong because it stops at once"]
WHY_NOT = ["it is a small change", "not a revert", "fixes a fault that the red team found", "fixes contract-1", "can't be silently wrong",
           "can't be silently wrong: trivial", "this has no comments only", ""]


@st.composite
def a_reason(draw):
    why = draw(st.sampled_from(WHY_LISTED) | st.sampled_from(WHY_ADDED) | st.sampled_from(WHY_NOT))
    fitting = st.lists(st.sampled_from(ADDED if why in WHY_ADDED else ON_LIST), min_size=1, max_size=2, unique=True)
    names = draw(fitting | st.none() | st.lists(st.sampled_from([*ON_LIST, *ADDED, "src/other.py", "copy.py"]), max_size=3, unique=True))
    ticks = draw(st.booleans()) or any("," in n for n in names or [])
    between = draw(st.sampled_from([", ", ","]))
    where = "" if names is None else " (" + between.join(f"`{n}`" if ticks else n for n in names) + ")"
    if why in WHY_LISTED:
        files = [f for f in ON_LIST if names is None or f in names]
    else:
        files = [f for f in ADDED if why in WHY_ADDED and f in (names or [])]
    return f"{draw(st.sampled_from(['No pass', 'no pass']))}{where}: {why}".rstrip(), files


@st.composite
def seen(draw):
    """A reason as people write one: a paragraph or an item, bold, ticked off, wrapped, or with a comment in it."""
    text, files = draw(a_reason())
    line = text
    if not text.endswith(":") and draw(st.booleans()):  # "**No pass**:" alone on a line is a heading, to a reader too
        line = re.sub(r"^(no pass)", r"**\1**", line, flags=re.I)
    gaps = [m.start() for m in re.finditer(" ", line) if m.start() > line.find(":")]  # after the colon: a name with a space stays on one line
    if gaps and gaps[0] == len("**No pass**:"):
        gaps = gaps[1:]  # the same
    if gaps and draw(st.booleans()):
        at = draw(st.sampled_from(gaps))
        # not every comment a reason can have in it is drawn here: a follow-up
        line = line[:at] + draw(st.sampled_from(["\n", "\n  ", " <!-- why -->", " <!-- a --><!-- b\n-->"])) + line[at + 1:]
    line = draw(st.sampled_from(["", "- ", "* ", "+ ", "1. ", "2) ", "- [x] ", "- [X] ", "<!-- c -->", "  ", "- Reasons:\n  - ", "- Reasons:\n    - "])) + line
    return line.split("\n"), [(text, files)]


# Not drawn here: a follow-up on how code blocks are read
IN_CODE = st.lists(st.sampled_from(["text", "", "<!--", "-->", "## Checks run", "## Change", "No pass: comments only", "- No pass: a revert of #1", "~~", "``"]), max_size=4)


@st.composite
def unseen(draw):
    """Lines that hold no reason for a reader, whatever stands in them."""
    text = draw(a_reason())[0]
    kind = draw(st.sampled_from(["code", "comment", "other"]))
    if kind == "code":
        mark, more = draw(st.sampled_from("`~")), draw(st.integers(3, 5))
        fakes = st.lists(st.sampled_from([mark * (more - 1), "~```"[mark == "~"] * 3 + "x", mark * more + "sh", mark * more + " x"]), max_size=2)
        body = [*draw(IN_CODE), *draw(fakes), text, *draw(IN_CODE)]
        return [draw(st.sampled_from(["", "  "])) + mark * more + draw(st.sampled_from(["", "sh", " md"])), *body,
                draw(st.sampled_from(["", "   "])) + mark * (more + draw(st.integers(0, 1))) + draw(st.sampled_from(["", " "]))], []
    if kind == "comment":
        body = [line for line in draw(IN_CODE) if line != "-->"]
        return [draw(st.sampled_from(["<!--", "<!-- x", "text <!--"])), *draw(st.sampled_from([[], ["```"]])), *[line for line in body if line], text, "x -->"], []
    return [draw(st.sampled_from(["text", "- item", "> ", "- [ ] ", "| ", "~~", "Not so: ", "There is "])) + text], []


def heading(rank, name, form):
    return ["**" + name + "**", "**" + name + ":**"][form % 2] if rank == 7 else "#" * rank + " " + [name, name + " #", f"**{name}**", name + ":"][form]


HEADINGS = st.tuples(st.sampled_from([1, 2, 2, 3, 7]), st.sampled_from(["Checks run", "checks run", "Checks run", "Change", "Not checked", "Checks run by hand"]), st.integers(0, 3))
SECTIONS = st.lists(st.tuples(HEADINGS, st.booleans(), st.lists(seen() | unseen(), max_size=3)), min_size=1, max_size=5)


@settings(max_examples=max(300, settings.default.max_examples))
@given(st.lists(seen() | unseen(), max_size=1), SECTIONS, st.sampled_from(["\n", "\r\n"]))
@example([], [((2, "Checks run", 0), True, [(["No pass: comments only"], [("No pass: comments only", ON_LIST)])]),
              ((2, "Change", 0), False, [(["No pass: comments only"], [("No pass: comments only", ON_LIST)])])], "\n")
@example([], [((2, "Checks run", 0), True, []), ((3, "Change", 0), True, [(["No pass: comments only"], [("No pass: comments only", ON_LIST)])])], "\n")
def test_a_reason_counts_when_and_only_when_a_reader_sees_it_in_checks_run(before, sections, end):
    lines, want, above = [], [], []
    for block, _ in before:
        lines += [*block, ""]
    for (rank, name, form), close, blocks in sections:
        above = [h for h in above if h[0] < rank] + [(rank, name.lower())]  # the headings that this text stands under
        # below anything but a "#" heading, a blank line comes first: a follow-up
        lines += [heading(rank, name, form), *([] if close and rank < 7 else [""])]
        for block, reasons in blocks:
            lines += [*block, ""]
            want += reasons if any(h[1] == "checks run" for h in above) else []
    taken, refused = decide.reasons(end.join(lines), ON_LIST, ADDED)
    assert [(" ".join(t["line"].split()), t["files"]) for t in taken] == [r for r in want if r[1]]
    assert [" ".join(r["line"].split()) for r in refused] == [text for text, files in want if not files]


# ---------------------------------------------------------------- what git says of two commits

ODD = ["a", "a/b.py", "a b.py", ":c.py", "[d].py", "-e.py", "ü.py", "f000.py", "x/y/z.sh", "#.py"]
if os.name != "nt":  # names that Windows doesn't have, or can't pass on to git
    ODD += ["*.py", "tab\t1\t2.py", "new\nline.py", 'quo"te.py', "back\\slash.py", ":100644.py", os.fsdecode(b"\xff.py")]
MANY = {f"f{n:03}.py": ("100644", b"same\n") for n in range(1, 206)}  # more than states() asks git about at once
ONE = st.tuples(st.sampled_from(["100644", "100755"]), st.sets(st.integers(0, 60), max_size=4) | st.just(set(range(55)))).map(
    lambda t: (t[0], b"".join(b"line %d\n" % n for n in sorted(t[1])))) | st.sampled_from([("100644", b"\0\1"), ("100644", b"\0\2\n"), ("120000", b"a b.py")])
ODD_TREES = st.dictionaries(st.sampled_from(ODD), ONE, max_size=5).map(lambda t: {f: v for f, v in t.items() if f != "a/b.py" or "a" not in t})


def state(tree, path):
    if path not in tree:
        return decide.GONE
    mode, data = tree[path]
    return f"{mode} {hashlib.sha1(b'blob %d' % len(data) + bytes(1) + data).hexdigest()}"


def lines_between(old, new):
    """Changed lines, for files in which no line is there twice and all are in one order. None for one with a zero byte."""
    if b"\0" in old + new:
        return None if old != new else 0
    return len(set(old.splitlines(True)) ^ set(new.splitlines(True)))


def imported(folder, trees):
    """A repository with a commit for each tree, each on a branch of its own: b1, b2."""
    out = []
    for n, tree in enumerate(trees, 1):
        out.append(b"commit refs/heads/b%d\ncommitter T <t@example.com> 1700000000 +0000\ndata 1\nx\ndeleteall\n" % n)
        for path, (mode, data) in tree.items():
            name = "".join(f"\\{b:03o}" for b in os.fsencode(path))
            out.append(f'M {mode} inline "{name}"\ndata {len(data)}\n'.encode() + data + b"\n")
    subprocess.run(["git", "init", "-q", folder], check=True)
    # Windows' git refuses to make a commit that holds ":c.py", though it reads one that was made elsewhere. Nothing is checked out here.
    subprocess.run(["git", "-C", folder, "-c", "core.protectNTFS=false", "fast-import", "--quiet"], input=b"".join(out), check=True)


@settings(max_examples=min(25, settings.default.max_examples))  # each example starts git four times
@given(ODD_TREES, ODD_TREES, st.booleans())
@example({"a": ("100644", b"1\n")}, {"a/b.py": ("100644", b"1\n")}, True)
@example({"a b.py": ("100644", b"1\n2\n3\n"), ":c.py": ("100644", b"1\n")}, {"a b.py": ("100755", b"2\n4\n"), ":c.py": ("100755", b"1\n")}, True)
@example({"a b.py": ("100644", b"\0")}, {"a b.py": ("100644", b"1\n"), "ü.py": ("100644", b"\0")}, True)
def test_what_git_says_of_two_commits_is_read_as_it_is(old, new, many):
    more = MANY if many else {}
    old, new = {**more, **old}, {**more, **new}
    folder = tempfile.mkdtemp()
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        with mock.patch.dict(os.environ, dict(env, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull), clear=True):
            imported(folder, [old, new])
            files = decide.changed_files(folder, "b1", "b2")
            asked = sorted({*old, *new, "not/there.py"})
            assert decide.states(folder, "b2", asked) == {f: state(new, f) for f in asked}
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    assert sorted(f[:3] for f in files) == sorted((f, f in old, state(new, f)) for f in {*old, *new} if state(old, f) != state(new, f))
    nothing = (None, b"")
    for f in files:
        assert f.lines == lines_between(old.get(f.path, nothing)[1], new.get(f.path, nothing)[1]), f


# ---------------------------------------------------------------- a pull request in a real repository, against a simple model of it

LISTED, FILES = ("src/copy.py", "src/clock/tick.py"), ("src/copy.py", "src/clock/tick.py", "src/clock/test_x.py", "src/show.py", "tool.py", "docs/a.py")
TREES = st.fixed_dictionaries({f: st.sampled_from([None, "1\n", "2\n", "1\n2\n"]) for f in FILES})


def held_in(tree, start):
    """The files a pass holds, by the two rules, the plain way."""
    out = {}
    for f in FILES:
        if tree[f] == start[f] or f in ("src/clock/test_x.py", "docs/a.py"):
            continue
        if start[f] is not None and f in LISTED or start[f] is None:
            out[f] = tree[f]
    return out


def history(folder, trees):
    """Makes the commits in one go. trees: (branch, its parents by their place, tree). Returns their ids."""
    out = []
    for n, (branch, parents, tree) in enumerate(trees, 1):
        out.append(f"commit refs/heads/{branch}\nmark :{n}\ncommitter T <t@example.com> {1700000000 + n} +0000\ndata 1\nx")
        out += [f"{'merge' if k else 'from'} :{p + 1}" for k, p in enumerate(parents)]
        out.append("deleteall")
        out += [f"M 100644 inline {f}\ndata {len(text)}\n{text}" for f, text in {**tree, decide.LIST: "src/copy.py\nsrc/clock/*\n"}.items() if text is not None]
    subprocess.run(["git", "init", "-q", folder], check=True)
    subprocess.run(["git", "-C", folder, "fast-import", "--quiet", "--export-marks=marks"], input="\n".join(out + [""]).encode(), check=True)
    with open(os.path.join(folder, "marks"), encoding="ascii") as f:
        ids = dict(line.split() for line in f)
    return [ids[f":{n}"] for n in range(1, len(trees) + 1)]


SAME = dict.fromkeys(FILES, "1\n")


@settings(max_examples=12, phases=set(Phase) - {Phase.shrink})  # each example starts git about 60 times: shrinking one takes minutes
@given(TREES, TREES, st.lists(TREES, min_size=2, max_size=3), st.integers(0, 3), st.integers(0, 3))
@example(dict(SAME, **{"src/copy.py": None}), dict(SAME, **{"src/copy.py": None, "tool.py": None}), [dict(SAME, **{"tool.py": "2\n"})] * 2, 0, 2)
@example(SAME, dict(SAME, **{"src/clock/tick.py": "2\n"}), [dict(SAME, **{"src/copy.py": "2\n"})] * 3, 0, 1)
@example(SAME, SAME, [dict(SAME, **{"src/copy.py": "2\n"}), SAME, SAME], 0, 1)  # it took back all that the pass attacked
def test_what_is_held_and_covered_agrees_with_a_simple_model(base, main, work, attacked, final):
    """main moves on by itself; the pull request has two or three commits and then a merge of main."""
    merged = {f: work[-1][f] if work[-1][f] != base[f] else main[f] for f in FILES}
    n = len(work)
    trees = [("main", [], base), ("main", [0], main)] + [("work", [k + 1 if k else 0], t) for k, t in enumerate(work)] + [("work", [n + 1, 1], merged)]
    mine = [(t, base) for t in work] + [(merged, main)]  # each commit's tree, and the tree where it left main
    attacked, final = sorted((attacked % (n + 1), final % (n + 1)))
    folder, was = tempfile.mkdtemp(), os.getcwd()
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        with mock.patch.dict(os.environ, dict(env, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull), clear=True):
            ids = history(folder, trees)[2:]
            os.chdir(folder)
            held = [held_in(*m) for m in mine]
            for k in (0, n):
                d = decide.decide(folder, "main", ids[k])
                assert set(d["by_list"]) | set(d["by_new_file"]) == set(held[k])
                assert (d["pass"] == "needed") == bool(held[k])
                assert all(mine[k][1][f] is None for f in d["by_new_file"]) and all(mine[k][1][f] is not None for f in d["by_list"])
            if not held[attacked]:
                return  # nothing that a rule asks a pass for
            entry = {"at": "2026-01-02T03:04:05Z", "writer": "w-1", "plugin": "conductor", "repo": "a/b", "pr": 1}
            keep = [dict(decide.held(folder, "main", ids[k], "rules"), ref="refs/heads/main") for k in (attacked, final)]
            known = en.Ledger([en.sealed(dict(entry, id="p0", kind=passes.OPENED, commit=ids[attacked], size="small", attackers=[{"lens": "all"}], held=keep[0])),
                               en.sealed(dict(entry, id="p1", kind=passes.COMPLETED, commit=ids[final], attacked=ids[attacked], held=keep[1],
                                              planted={"first": {"caught": 1, "planted": 1}, "fresh": {"caught": 1, "planted": 1}}, **{"pass": "p0"}))])
            for k, commit in enumerate(ids):
                covered, why = passes.check(known, "a/b", 1, commit, ledger.seen_here(None))
                same = all(mine[k][0][f] == text for f, text in held[final].items()) and all(held[final].get(f, "") == text for f, text in held[k].items())
                assert covered == (k == final or bool(held[final]) and same), (k, attacked, final, why)  # one that holds nothing: its final commit alone
    finally:
        os.chdir(was)
        shutil.rmtree(folder, ignore_errors=True)


# ---------------------------------------------------------------- a release: what completed passes attacked, all the way

WHERE = ("a.py", "b.py")
AT = st.fixed_dictionaries({f: st.integers(0, 3) for f in WHERE})
STEPS = st.lists(st.tuples(AT, AT, st.sampled_from(["done", "done", "done", "open", "void", "another repository"])), max_size=7)


@given(AT, AT, STEPS)
def test_a_file_is_covered_when_passes_lead_from_the_last_release_to_now(then, now, steps):
    """Each step is a pass: what the files were where its change began, what they were at its end, and what became of it."""
    score, entries, began = {"caught": 1, "planted": 1}, [], {}
    for n, (start, end, what) in enumerate(steps):
        base, commit = f"{2 * n:040x}", f"{2 * n + 1:040x}"
        common = {"at": "2026-01-02T03:04:05Z", "writer": "w-1", "plugin": "conductor", "pr": n + 1, "repo": "c/d" if what == "another repository" else "A/b"}
        held = {"base": base, "ref": "refs/heads/main", "scope": "rules", "files": {f: f"100644 {end[f]}" for f in WHERE if start[f] != end[f]}}
        began[base] = {f: f"100644 {start[f]}" for f in WHERE}
        entries.append(dict(common, id=f"p{n}", kind=passes.OPENED, commit=commit, size="small", attackers=[{"lens": "all"}], held=held))
        if what != "open":
            entries.append(dict(common, id=f"q{n}", kind=passes.COMPLETED, commit=commit, attacked=commit, held=held, planted={"first": score, "fresh": score},
                                **{"pass": f"p{n}"}))
        if what == "void":
            entries.append(dict(common, id=f"r{n}", kind="correction", corrects=f"q{n}", void=True, note="x"))
    gaps, _ = passes.not_attacked(en.Ledger([en.sealed(e) for e in entries]), "a/b", {f: f"100644 {then[f]}" for f in WHERE},
                                  {f: f"100644 {now[f]}" for f in WHERE}, lambda base, files: began[base], lambda newer, older: False)
    for f in WHERE:
        leads = {(a, a) for a in range(4)} | {(start[f], end[f]) for start, end, what in steps if what == "done"}
        for _ in range(4):
            leads |= {(a, d) for a, b in leads for c, d in leads if b == c}
        assert (f in gaps) == ((then[f], now[f]) not in leads)


SETTINGS = {"# at once: new program files in src/": ("folder", "src/"), "#  At Once:  new program files in  ./lib/": ("folder", "lib/"), "# at once: more than 7 changed lines": ("most", 7),
            "# AT ONCE: more than 30 changed lines": ("most", 30), "# size: small": ("size", "small"), "# area: Lab  time": ("area", "Lab time"), "#area: lab time": ("area", "Lab time"),
            "# area: x": ("area", "x"), "# at once: new files in src/": ("bad", 1), "# at once: more than 7 lines": ("bad", 1), "# size: full": ("size?", 1),
            "# at-once: new program files in src/": ("bad", 1), "# new program files in src/": ("bad", 1),
            "# what is attacked at once: all": None, "# the area: of it": None, "a.py": ("file", "a.py"), "b/*  # area: no": ("file", "b/*"), "": None}


@given(st.lists(st.sampled_from(sorted(SETTINGS)), max_size=8), st.sampled_from(["\n", "\r\n"]))
def test_the_settings_in_a_list(lines, end):
    found, said = decide.list_in(end.join(lines).encode(), "x"), [SETTINGS[x] for x in lines if SETTINGS[x]]
    by_kind = {kind: [v for k, v in said if k == kind] for kind in ("folder", "most", "size", "file", "bad", "size?")}
    at_once = (None, None) if by_kind["bad"] else (by_kind["folder"] or None, min(by_kind["most"], default=None))
    assert (found.patterns, (found.folders, found.most), found.size) == (by_kind["file"], at_once, "small" if by_kind["size"] else None)
    assert len(found.notes) == len(by_kind["bad"]) + len(by_kind["size?"])
    area, areas = decide.OTHER, []
    for kind, value in said:
        area = value if kind == "area" else area
        areas += [area.casefold()] if kind == "file" else []
    assert [a.casefold() for a in found.areas] == areas
    assert len(set(found.areas)) == len(set(areas))  # one area however its name was written
