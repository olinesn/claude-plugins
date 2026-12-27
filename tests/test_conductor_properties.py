"""Rules the conductor's ledger keeps for every input (plugins/conductor/scripts), not for a few examples.

Run: python -m pytest -q -p no:cacheprovider tests/test_conductor_properties.py
"""
import json
import os
import re
import shutil
import sys
import tempfile
import unicodedata
from unittest import mock

import pytest

pytest.importorskip("hypothesis")
from hypothesis import example, given  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "plugins", "conductor", "scripts"))
import copies  # noqa: E402
import entries as en  # noqa: E402
import evidence  # noqa: E402
import importer  # noqa: E402
import passes  # noqa: E402
import render  # noqa: E402

TEXT = st.text(max_size=12) | st.sampled_from(["", " ", "a|b", "x\u2028y", "\ud800", "it's \"so\"\\", "a\r\nb", "<!-- x"])
JSON = st.recursive(st.none() | st.booleans() | st.integers() | st.floats() | TEXT,
                    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(TEXT, inner, max_size=3), max_leaves=8)
IDS = st.sampled_from([f"e{n}" for n in range(6)])
STAMPS = st.datetimes(timezones=st.just(en.dt.timezone.utc)).map(en.stamp) | st.sampled_from(["2026-01-02T03:04:05Z", "soon", ""])
COMMITS = st.sampled_from(["a" * 40, "b" * 40, "c" * 40, "d" * 40])


@st.composite
def any_entries(draw):
    """Entries as they could turn up in a file: few ids, so that they correct and contradict each other."""
    e = {"id": draw(IDS), "at": draw(STAMPS), "plugin": draw(st.sampled_from(en.PLUGINS)), "kind": draw(TEXT)}
    e.update(draw(st.fixed_dictionaries({}, optional={
        "corrects": IDS, "void": st.just(True), "mapping": st.integers(1, 3), "repo": st.sampled_from(["a/b", "A/B", "c/d"]),
        "pr": st.integers(1, 3), "note": TEXT, "data": JSON})))
    return en.sealed(e)


ENTRIES = st.lists(any_entries(), max_size=8)


def what_it_says(ledger):
    """Everything a reader can get from a ledger."""
    return (ledger.entries(), ledger.standing(), ledger.conflicts(), {i: ledger.root(i) for i in ledger.versions},
            {i for i in ledger.versions if ledger.in_effect(i)}, render.ledger_files(ledger), render.summary_files(ledger))


# ---------------------------------------------------------------- one entry

@given(any_entries())
def test_what_is_written_reads_back_the_same(e):
    line = en.dumps(e)
    assert "\n" not in line and line.isascii()
    assert en.parse(line) == e and en.parse(line.encode()) == e
    assert en.dumps(en.parse(line)) == line


@given(any_entries(), st.data())
def test_a_line_that_is_not_whole_and_unchanged_is_never_an_entry(e, data):
    """Cut anywhere, or one character replaced by another: it is refused, or it still says exactly the same."""
    line = en.dumps(e)
    at = data.draw(st.integers(0, len(line) - 1))
    for bad in (line[:at], line[at + 1:], line[:at] + data.draw(st.characters(min_codepoint=32, max_codepoint=126)) + line[at + 1:]):
        try:
            assert en.parse(bad) == e
        except en.Damaged:
            pass


@given(st.binary(max_size=60) | TEXT.map(lambda t: t.encode("utf-8", "surrogatepass")) | JSON.map(lambda v: json.dumps(v).encode()))
def test_no_bytes_break_the_reader(data):
    good = en.sealed({"id": "good", "kind": "x"})
    found, damaged = en.read(data + b"\n" + en.dumps(good).encode())
    assert found[-1:] == [good]
    assert len(found) + len(damaged) == len([ln for ln in data.split(b"\n") if ln.strip(b"\r \t")]) + 1 or data.startswith(b"\xef\xbb\xbf")


@given(st.datetimes(), st.sampled_from(["Z", "+00:00", "-05:00", "+0530"]))
def test_stamps_sort_as_their_times_do(t, zone):
    read = en.read_stamp(t.isoformat(timespec="microseconds") + zone)
    if read is None:  # only where the offset leads out of the years a date can hold
        assert t.year in (1, 9999)
        return
    assert en.read_stamp(en.stamp(read)) == read and len(en.stamp(read)) == 27


# ---------------------------------------------------------------- the union

def test_two_corrections_of_one_entry_are_named_in_the_same_order_everywhere():
    """Found by the property below: LEDGER.md named whichever was read first, so two computers would have rewritten a
    shared folder's file in turn."""
    held = [en.sealed({"id": i, "corrects": c, "at": "2026-01-02T03:04:05Z"}) for i, c in (("e1", None), ("e2", "e1"), ("e3", "e1"))]
    assert what_it_says(en.Ledger(held)) == what_it_says(en.Ledger(held[::-1]))


@given(ENTRIES, st.randoms(use_true_random=False), st.integers(0, 8))
def test_any_order_and_any_split_give_the_same_ledger(entries, random, cut):
    want = what_it_says(en.Ledger(entries))
    shuffled = list(entries)
    random.shuffle(shuffled)
    assert what_it_says(en.Ledger(shuffled + entries[:3])) == want
    left, right = en.Ledger(shuffled[:cut]), en.Ledger(entries[cut:] + shuffled[cut:])
    assert what_it_says(en.Ledger().merge(left).merge(right).merge(left)) == want == what_it_says(en.Ledger().merge(right).merge(left))


@given(ENTRIES, ENTRIES)
def test_a_copy_that_gets_what_it_lacks_lacks_nothing_and_says_the_same(mine, theirs):
    everything = en.Ledger(mine + theirs)
    copy = en.Ledger(mine)
    before = dict(copy.lines)
    for e in copy.missing(everything):
        assert copy.add(e)
    assert not copy.missing(everything) and before.items() <= copy.lines.items() <= everything.lines.items()
    assert what_it_says(copy) == what_it_says(everything)


@given(st.lists(ENTRIES, min_size=2, max_size=3), st.binary(max_size=20), st.booleans())
def test_copies_in_folders_come_level_whatever_order_they_are_visited_in(held, junk, cut_off):
    """Files as the plugin writes them, one with junk in it and a write that was cut off."""
    tmp = tempfile.mkdtemp()
    try:
        with mock.patch.dict(os.environ, CONDUCTOR_HOME=os.path.join(tmp, "home")):
            places = []
            for n, entries in enumerate(held):
                item = {"name": str(n), "path": os.path.join(tmp, str(n))}
                item["marker"] = copies.FolderCopy(item, "w-1").create()
                c = copies.FolderCopy(item, f"w-{n}")
                c.reach()
                c.add(entries)
                places.append((item, c))
            path = os.path.join(places[0][0]["path"], "entries", "w-0.jsonl")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "ab") as f:
                f.write(junk + (en.dumps(en.sealed({"id": "cut"}))[:-9].encode() if cut_off else b""))
            want = en.Ledger(e for entries in held for e in entries)
            for _ in range(2):
                again = [copies.FolderCopy(item, "w-1") for item, _ in places]
                everything = en.Ledger()
                for c in again:
                    everything.merge(c.reach())
                added = sum(c.add(c.ledger.missing(everything)) for c in again)
            assert added == 0
            for c in again:
                assert what_it_says(c.reach()) == what_it_says(want)
    finally:
        shutil.rmtree(tmp)


# ---------------------------------------------------------------- corrections

@given(ENTRIES)
def test_corrections_leave_a_sound_set(entries):
    ledger = en.Ledger(entries)
    stands, by = ledger.standing(), ledger.corrected_by()
    assert stands <= set(ledger.versions)
    for i in ledger.versions:
        against = [c for c in by.get(i, []) if ledger.in_effect(c["id"])]
        assert not (against and i in stands)
        if not by.get(i) and not isinstance(ledger.get(i).get("corrects"), str):
            assert i in stands and ledger.in_effect(i)
    # a void on top of anything takes it away, and a void on that void brings everything back
    for i in sorted(ledger.versions):
        void = en.sealed({"id": "v1", "corrects": i, "void": True})
        with_void = en.Ledger(entries + [void])
        assert i not in with_void.standing()
        undone = en.Ledger(entries + [void, en.sealed({"id": "v2", "corrects": "v1", "void": True})])
        assert undone.standing() - {"v2"} == stands


# ---------------------------------------------------------------- the check

@st.composite
def passes_on_record(draw):
    """Openings and completions of a few passes, right and wrong, with corrections among them."""
    out = []
    for n in range(draw(st.integers(0, 6))):
        kind = draw(st.sampled_from([passes.OPENED, passes.COMPLETED, passes.COMPLETED, "correction"]))
        e = {"id": f"p{n}", "at": "2026-01-02T03:04:05Z", "writer": "w-1", "plugin": "conductor", "kind": kind, "repo": "a/b",
             "pr": draw(st.sampled_from([1, 1, 1, 2])), "commit": draw(COMMITS)}
        earlier = st.sampled_from([f"p{m}" for m in range(6)])
        if kind == passes.OPENED:
            e.update(size="small", attackers=[{"lens": "inputs"}], findings=draw(st.lists(st.builds(
                lambda i, v, s: {"id": i, "verdict": v, "severity": s}, st.sampled_from(["f1", "f2"]), st.sampled_from(passes.VERDICTS),
                st.sampled_from(passes.SEVERITIES)), max_size=2)))
        elif kind == passes.COMPLETED:
            e.update({"pass": draw(earlier), "attacked": draw(COMMITS), "planted": draw(st.sampled_from(
                [{"first": {"caught": 1, "planted": 2}, "fresh": {"caught": 2, "planted": 2}}] * 3 + [None, {"first": {"caught": 3, "planted": 2}}])),
                "fixes": draw(st.lists(st.builds(lambda f, c: {"finding": f, "commit": c}, st.sampled_from(["f1", "f2"]), COMMITS), max_size=2))})
        if kind == "correction" or draw(st.integers(0, 4)) == 0:
            e.update(corrects=draw(earlier), void=True if kind == "correction" else None)
        out.append(en.sealed(e))
    return out


def plainly_covered(held, pr, commit):
    """The rule as the README says it, the slow way."""
    ledger = en.Ledger(held)
    void = {e["corrects"] for e in held if e.get("void") and e.get("corrects") and e["id"] in ledger.standing()}
    line = lambda i: {j for j in ledger.versions if ledger.root(j) == ledger.root(i) and not ledger.get(j).get("void")}  # noqa: E731
    for done in held:
        if done["kind"] != passes.COMPLETED or done["pr"] != pr or done["id"] not in ledger.standing() or line(done["id"]) & void:
            continue
        if commit not in [done["attacked"], done["commit"], *(f["commit"] for f in done.get("fixes", []))]:
            continue
        name = done["pass"]
        openings = [e for e in held if e["kind"] == passes.OPENED and name in ledger and e["id"] in line(name) and e["id"] in ledger.standing()]
        if not openings or line(name) & void or not done.get("planted") or "fresh" not in done["planted"]:
            continue
        fixed = {f["finding"] for f in done.get("fixes", [])}
        ok = True
        for o in openings:
            findings = o.get("findings", [])
            ok = ok and o["pr"] == pr and o["commit"] == done["attacked"] and len({f["id"] for f in findings}) == len(findings)
            ok = ok and fixed <= {f["id"] for f in findings if f["verdict"] == "confirmed"}
            ok = ok and not any(f["severity"] in ("S1", "S2") and (f["verdict"] == "needs-human" or f["verdict"] == "confirmed" and f["id"] not in fixed)
                                for f in findings)
        if ok:
            return True
    return False


@given(passes_on_record(), st.sampled_from([1, 2]), COMMITS)
def test_check_agrees_with_the_rule_said_plainly(held, pr, commit):
    covered, why = passes.check(en.Ledger(held), "A/b", pr, commit)
    assert covered == plainly_covered(held, pr, commit), why
    assert why and all(isinstance(w, str) and w for w in why)


@given(passes_on_record(), st.dictionaries(st.sampled_from(["fixes", "planted", "pass", "attacked", "commit", "findings", "attackers", "pr", "repo", "size"]),
                                           JSON, max_size=3), st.integers(0, 5), COMMITS)
def test_check_answers_whatever_an_entry_holds(held, damage, which, commit):
    """An entry from another version of this plugin, or written by hand, gives a no with a reason, never a crash; and it
    never makes a yes of what was a no."""
    before = passes.check(en.Ledger(held), "a/b", 1, commit)[0]
    if held:
        held[which % len(held)] = en.sealed(dict(held[which % len(held)], **damage))
    covered, why = passes.check(en.Ledger(held), "a/b", 1, commit)
    assert why and (not covered or before or plainly_covered(held, 1, commit))


# ---------------------------------------------------------------- the import

EVENT_DATA = st.dictionaries(st.sampled_from(["id", "url", "pr", "number", "repo", "target", "area", "focus", "findings", "verdict", "severity", "usd",
                                              "count", "bugs", "caught", "corrects", "review", "reason", "source", "differences", "technique"]),
                             JSON | st.sampled_from(["https://github.com/a/b/pull/7", "a/b", "a/b#7", "x.py", "redteam", "confirmed", 7]), max_size=6)
EVENTS = st.fixed_dictionaries({}, optional={
    "id": st.just("20260102T030405000000-ab") | JSON, "at": STAMPS | JSON, "session": st.just("s") | JSON, "run": JSON, "data": EVENT_DATA | JSON,
    "type": st.sampled_from(["review.run", "review.exclude", "redteam.finding", "mutation.run", "fuzz.run", "cost.run", "pr.opened", "loop.detected",
                             "compare.run", "review.retro", "new.kind"]) | JSON})


@given(EVENTS, st.none() | st.just("c/d"))
@example({"type": "cost.run", "data": {"usd": float("nan"), "pr": float("inf")}}, None)
def test_any_event_becomes_one_sound_entry(event, repo):
    e = importer.event_entry(event, "events/2026/01/20260102T030405000000-cd.json", repo)
    assert en.parse(en.dumps(e)) == e == importer.event_entry(json.loads(json.dumps(event)), "events/2026/01/20260102T030405000000-cd.json", repo)
    assert [w for w in en.problems(e) if not w.startswith("at ") and "names the entry itself" not in w] == []
    if event.get("data"):
        assert e["data"] == en.plain(event["data"])  # nothing of the record is dropped
    render.ledger_files(en.Ledger([e]))


@given(st.dictionaries(st.integers(0, 9), EVENTS.map(lambda e: json.dumps(e).encode()) | st.binary(max_size=20), max_size=5))
def test_every_event_file_is_imported_or_named(files):
    class Tree:
        names = staticmethod(lambda top: sorted(f"{top}/2026/01/{n}.json" for n in files) if top == "events" else [])
        read = staticmethod(lambda names: [(n, files[int(n[-6])]) for n in names])
    found, unread = importer.registry_entries(Tree)
    assert len(found) + len(unread) == len(files)
    assert importer.registry_entries(Tree) == (found, unread)


# ---------------------------------------------------------------- the files that entries keep

# characters that Unicode has had since 3.2: a Mac's disk refuses the ones it doesn't know, and which those are depends on
# its version
PART = st.text(st.characters(blacklist_categories=("Cs", "Cc", "Cn"), blacklist_characters='<>:"|?*\\/').filter(
    lambda c: unicodedata.ucd_3_2_0.category(c) != "Cn"), min_size=1, max_size=8).filter(
    lambda s: evidence.bad_name(s) is None and s not in evidence.SKIPPED and s != ".git")
PARTS = PART | st.sampled_from(["M12 [ChR2]", "day 1 (pilot)", "Rat\u00f3n_03", "a", "b.py", ".hidden", "x.", "test_x.py"]).filter(
    lambda s: evidence.bad_name(s) is None)


@st.composite
def trees(draw):
    """{path: bytes} of a run's folder that any system can hold: no two names that differ only in case or accents, and no
    name that is both a file and a folder."""
    out, taken = {}, {}
    for parts, data in draw(st.lists(st.tuples(st.lists(PARTS, min_size=1, max_size=3), st.binary(max_size=40)), min_size=1, max_size=5)):
        names = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
        kinds = ["folder"] * (len(parts) - 1) + ["file"]
        if all(taken.get(evidence.same_name(n), (n, k)) == (n, k) and (k == "folder" or evidence.same_name(n) not in taken) for n, k in zip(names, kinds)):
            taken.update({evidence.same_name(n): (n, k) for n, k in zip(names, kinds)})
            out["/".join(parts)] = data
    return out


def write_tree(top, tree):
    for rel, data in tree.items():
        path = os.path.join(top, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)


@given(trees(), st.data())
def test_a_runs_files_are_kept_whole_and_any_damage_is_named_and_mended(tree, data):
    tmp = tempfile.mkdtemp()
    try:
        write_tree(os.path.join(tmp, "run"), tree)
        one, two = os.path.join(tmp, "one"), os.path.join(tmp, "two")
        taken = evidence.Taken(one, [os.path.join(tmp, "run")])
        entry = en.sealed({"id": "agentops:x", "evidence": taken.field("agentops:x")})
        taken.settle(entry)
        assert en.parse(en.dumps(entry)) == entry and set(evidence.files_of(entry)) == set(tree)
        assert not evidence.wrong(one, entry, deep=True)
        assert evidence.wrong(two, entry) == {rel: "missing" for rel in tree}
        os.makedirs(os.path.join(two, evidence.STORE))
        assert all(evidence.bring(two, entry, rel, [one]) for rel in tree)
        hurt = set()
        for rel in data.draw(st.sets(st.sampled_from(sorted(tree)))):
            path = os.path.join(evidence.place(two, entry), *rel.split("/"))
            now = data.draw(st.none() | st.binary(max_size=40))
            os.remove(path)
            if now is not None:
                with open(path, "wb") as f:
                    f.write(now)
            if now != tree[rel]:
                hurt.add(rel)
        assert set(evidence.wrong(two, entry, deep=True)) == hurt
        for rel in hurt:
            assert not evidence.bring(two, entry, rel, [two])  # its own bad file is never taken for a good one
            assert evidence.bring(two, entry, rel, [two, one])
        assert not evidence.wrong(two, entry, deep=True)
        for rel, want in tree.items():
            with open(os.path.join(evidence.place(two, entry), *rel.split("/")), "rb") as f:
                assert f.read() == want
        assert [n for n in os.listdir(os.path.join(two, evidence.STORE)) if n.startswith(".")] == []
    finally:
        shutil.rmtree(tmp)


@given(st.dictionaries(TEXT | st.sampled_from(["../x", "/etc/x", "a/../../x", "C:/x", "a\\b", "ok/a.py", "x//y", "./x", "nul", "a/ "]),
                       JSON | st.just({"sha256": "0" * 64, "bytes": 1}), max_size=4))
def test_no_list_of_files_leads_out_of_the_store(files):
    entry = en.sealed({"id": "x", "evidence": {"files": files}})
    held = evidence.files_of(entry)
    if not held:
        return
    root = os.path.abspath(os.path.join(os.sep, "store"))
    for rel in held:
        path = os.path.normpath(os.path.join(evidence.place(root, entry), *rel.split("/")))
        assert path.startswith(evidence.place(root, entry) + os.sep)
    assert set(evidence.wrong(root, entry)) >= set(held)


# ---------------------------------------------------------------- the two files

@given(ENTRIES)
def test_every_entry_has_its_row_and_no_text_breaks_the_table(entries):
    ledger = en.Ledger(entries)
    files = render.ledger_files(ledger)
    body = files["LEDGER.md"].split(render.HEAD)[1]
    rows = body.split("\n")[:-1]
    assert len(rows) == len(ledger)
    assert all(len(re.findall(r"(?<!\\)(?:\\\\)*\|", r)) == 11 for r in rows)


SECRET = "zq9secret"
SPOILED = st.sampled_from([SECRET, f"/home/{SECRET}/a.py", f"~/{SECRET}.py", f"../{SECRET}.py", f"x/../{SECRET}.py", f"{SECRET} a/b", f"C:\\{SECRET}.py", f"{SECRET}.local"])
SPOILED_JSON = st.recursive(SPOILED | st.integers(0, 9), lambda inner: st.lists(inner, max_size=3) | st.dictionaries(
    SPOILED | st.sampled_from(["bugs", "caught", "planted", "first", "fresh", "verdict", "finding", "id"]), inner, max_size=3), max_leaves=6)


@given(st.lists(st.dictionaries(st.sampled_from(["at", "plugin", "kind", "repo", "pr", "commit", "area", "files", "counts", "verdict", "severity", "note", "data",
                                                 "evidence", "session", "writer", "findings", "fixes", "planted", "attackers", "pass", "follow_up", "source", "corrects"]),
                                SPOILED_JSON, max_size=8), max_size=3), st.sampled_from([*render.KINDS, None]))
def test_no_text_that_somebody_wrote_reaches_the_summary(found, kind):
    held = [en.sealed(dict(e, id=f"{SECRET}{n}", **({"kind": kind} if kind else {}))) for n, e in enumerate(found)]
    assert SECRET not in "".join(render.summary_files(en.Ledger(held)).values())


@given(st.lists(st.tuples(st.sampled_from(["2024-02-03", "2025-02-03", "2025-02-04", "2025-03-01", "2026-01-01"]), st.integers(1, 90)), max_size=60),
       st.integers(0, 60))
def test_parts_hold_every_row_once_in_order(rows, room):
    rows = sorted(((day, f"{n}".ljust(size, ".")) for n, (day, size) in enumerate(rows)), key=lambda r: r[0], reverse=True)
    files = render.parts(rows, room + 90)
    assert [r for _, held in files for r in held] == rows
    assert len({name for name, _ in files}) == len(files)
    assert all(sum(len(t) for _, t in held) <= room + 90 for _, held in files)
