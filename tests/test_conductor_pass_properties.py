"""Rules that decide.py and a pass's coverage keep for every input (plugins/conductor/scripts), not for a few examples.

Run: python -m pytest -q -p no:cacheprovider tests/test_conductor_pass_properties.py
"""
import os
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
    assert decide.patterns_in(data.encode("utf-8"), "x") == [line for line in lines if line.strip() and not line.startswith("#")]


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
                assert covered == (k == final or same), (k, attacked, final, why)
    finally:
        os.chdir(was)
        shutil.rmtree(folder, ignore_errors=True)
