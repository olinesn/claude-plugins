"""Rules the conductor's ledger keeps for every input (plugins/conductor/scripts), not for a few examples.

Run: python -m pytest -q -p no:cacheprovider tests/test_conductor_properties.py
"""
import itertools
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
import auto  # noqa: E402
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
    line = en.line_of(e)
    assert "\n" not in line and line.isascii()
    assert en.parse(line) == e and en.parse(line.encode()) == e
    assert en.line_of(en.parse(line)) == line


@given(any_entries(), st.data())
def test_a_line_that_is_not_whole_and_unchanged_is_never_an_entry(e, data):
    """Cut anywhere, or one character replaced by another: it is refused, or it still says exactly the same."""
    line = en.line_of(e)
    at = data.draw(st.integers(0, len(line) - 1))
    for bad in (line[:at], line[at + 1:], line[:at] + data.draw(st.characters(min_codepoint=32, max_codepoint=126)) + line[at + 1:]):
        try:
            assert en.parse(bad) == e
        except en.Damaged:
            pass


@given(st.binary(max_size=60) | TEXT.map(lambda t: t.encode("utf-8", "surrogatepass")) | JSON.map(lambda v: json.dumps(v).encode()))
def test_no_bytes_break_the_reader(data):
    good = en.sealed({"id": "good", "kind": "x"})
    found, damaged = en.read(data + b"\n" + en.line_of(good).encode())
    assert found[-1:] == [good]
    assert len(found) + len(damaged) == len([ln for ln in data.split(b"\n") if ln.strip(b"\r \t")]) + 1 or data.startswith(b"\xef\xbb\xbf")


@given(st.datetimes(), st.sampled_from(["Z", "+00:00", "-05:00", "+0530"]))
def test_stamps_sort_as_their_times_do(t, zone):
    read = en.read_stamp(t.isoformat(timespec="microseconds") + zone)
    if read is None:  # only where the offset leads out of the years a date can hold
        assert t.year in (1, 9999)
        return
    assert en.read_stamp(en.stamp(read)) == read and len(en.stamp(read)) == 27


@given(st.datetimes(min_value=en.dt.datetime(2000, 1, 1), max_value=en.dt.datetime(2100, 1, 1)), st.integers(1, 9))
def test_a_fraction_of_any_length_is_read_as_written(t, digits):
    text = f"{t.microsecond:06}000"[:digits]
    read = en.read_stamp(t.strftime("%Y-%m-%dT%H:%M:%S.") + text + "Z")
    assert read.replace(tzinfo=None) == t.replace(microsecond=int((text + "000000")[:6]))


# ---------------------------------------------------------------- the union

def test_two_corrections_of_one_entry_are_named_in_the_same_order_everywhere():
    """Found by the property below: LEDGER.md named whichever was read first, so two computers would have rewritten a
    shared folder's file in turn."""
    held = [en.sealed({"id": i, "corrects": c, "at": "2026-01-02T03:04:05Z"}) for i, c in (("e1", None), ("e2", "e1"), ("e3", "e1"))]
    assert what_it_says(en.Ledger(held)) == what_it_says(en.Ledger(held[::-1]))


@given(ENTRIES, st.randoms(use_true_random=False), st.integers(0, 8))
def test_any_order_and_any_split_give_the_same_ledger(entries, random, cut):
    want = what_it_says(en.Ledger(entries))
    assert [str(e.get("at") or "") for e in want[0]] == sorted(str(e.get("at") or "") for e in want[0])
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
                for writer in ("w-1", f"w-{n}"):
                    copies.FolderCopy(item, writer).create()
                c = copies.FolderCopy(item, f"w-{n}")
                c.reach()
                c.add(entries)
                places.append((item, c))
            path = os.path.join(places[0][0]["path"], "entries", "w-0.jsonl")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "ab") as f:
                f.write(junk + (en.line_of(en.sealed({"id": "cut"}))[:-9].encode() if cut_off else b""))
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

def plainly_standing(held):
    """The rule for corrections, said as it reads, one question after another. None when entries correct each other in a
    circle."""
    by_id = {e["id"]: e for e in held}

    def against(i, seen=()):
        if i in seen:
            raise RecursionError
        return [c for c in held if c.get("corrects") == i and in_effect(c, (*seen, i))]

    def in_effect(c, seen):  # until it is voided; a void, until anything takes it back
        return not [x for x in against(c["id"], seen) if x.get("void") or c.get("void")]

    def stands(e):
        if against(e["id"]):
            return False
        while not e.get("void") and e.get("corrects") in by_id:  # it took the place of something that was voided
            e = by_id[e["corrects"]]
            if any(c.get("void") for c in against(e["id"])):
                return False
        return True
    try:
        return {e["id"] for e in held if stands(e)}
    except RecursionError:
        return None


@given(st.lists(st.tuples(st.sampled_from([None, 0, 0, 1, 1, 2, 3, 4]), st.booleans()), min_size=2, max_size=8))
@example([(None, False), (0, False), (1, False)])  # replaced, and replaced again: the first doesn't come back
def test_what_stands_agrees_with_the_rule_said_plainly(chain):
    held = [en.sealed({"id": f"e{n}", "corrects": f"e{c}" if c is not None and c < n else None,
                       "void": True if void and c is not None and c < n else None}) for n, (c, void) in enumerate(chain)]
    assert en.Ledger(held).standing() == plainly_standing(held)


@given(st.lists(any_entries(), min_size=1, max_size=5, unique_by=lambda e: e["id"]), st.data())
def test_a_line_that_was_cut_is_named_until_its_entry_is_back(entries, data):
    entries = [en.sealed({k: v for k, v in e.items() if k != "mapping"}) for e in entries]
    gone = data.draw(st.sampled_from(entries))
    line = en.line_of(gone).encode()
    raw = line[:data.draw(st.integers(1, len(line) - 1))]
    rest = [e for e in entries if e is not gone]
    assert len(en.lost([(raw, "x")], en.Ledger(rest))) == 1
    if len(raw) > len('{"id":' + json.dumps(gone["id"])):
        assert en.lost([(raw, "x")], en.Ledger(entries)) == []
    accepted = en.sealed({"id": "a1", "kind": en.ACCEPTED, "lines": [en.digest_of_line(raw)]})
    assert en.lost([(raw, "x")], en.Ledger([*rest, accepted])) == []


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
    stands, ids = ledger.standing(), [e["id"] for e in ledger.lines.values()]
    for done in held:
        if done["kind"] != passes.COMPLETED or done["pr"] != pr or done["id"] not in stands:
            continue
        if commit != done["commit"]:  # none of these says which files it answers for (test_conductor_pass_properties.py has those)
            continue
        name = done["pass"]
        openings = [e for e in held if e["kind"] == passes.OPENED and name in ledger and e["id"] in stands and ledger.root(e["id"]) == ledger.root(name)]
        if not openings or not done.get("planted") or "fresh" not in done["planted"] or not all(s["planted"] for s in done["planted"].values()):
            continue
        if ids.count(done["id"]) > 1 or any(ids.count(i) > 1 for i in ledger.versions if ledger.root(i) == ledger.root(name)):
            continue  # two versions of one entry
        fixed = {f["finding"] for f in done.get("fixes", [])}
        ok = True
        for o in openings:
            findings = o.get("findings", [])
            ok = ok and o["pr"] == pr and o["repo"] == "a/b" and o["commit"] == done["attacked"] and len({f["id"] for f in findings}) == len(findings)
            ok = ok and fixed <= {f["id"] for f in findings if f["verdict"] == "confirmed"} and all(f["commit"] != o["commit"] for f in done.get("fixes", []))
            ok = ok and not any(f["verdict"] in ("needs-human", "confirmed") and f["severity"] is None for f in findings)
            ok = ok and not any(f["severity"] in ("S1", "S2") and (f["verdict"] == "needs-human" or f["verdict"] == "confirmed" and f["id"] not in fixed)
                                for f in findings)
        if ok:
            return True
    return False


GOOD = {"first": {"caught": 1, "planted": 2}, "fresh": {"caught": 2, "planted": 2}}


CHANGES = ("opened for another pull request", "completed for another", "opened elsewhere", "another commit attacked", "no fix", "a fix of something else",
           "no fresh batch", "nothing planted", "a serious one waits", "a small one waits", "one waits, of no severity", "only a small fault", "opening corrected",
           "opening corrected to another commit", "corrected again", "completion corrected", "opening voided", "completion voided", "correction voided",
           "void voided", "completion's correction voided", "two openings", "two completions", "two versions of the correction")


def nearly_a_pass(changes):
    """A pass that covers its commits, with these things about it changed. Entries drawn at random are hardly ever close to
    a yes, and most of what `check` decides is decided there."""
    def entry(i, kind, **fields):
        return dict({"id": i, "at": "2026-01-02T03:04:05Z", "writer": "w-1", "plugin": "conductor", "kind": kind, "repo": "a/b", "pr": 1}, **fields)

    def void(i, of):
        return entry(i, "correction", corrects=of, void=True)
    findings = [{"id": "f1", "verdict": "confirmed", "severity": "S2"}, {"id": "f2", "verdict": "rejected", "severity": None}]
    opening = entry("p0", passes.OPENED, commit="a" * 40, size="small", attackers=[{"lens": "inputs"}], findings=findings)
    done = entry("p5", passes.COMPLETED, commit="c" * 40, attacked="a" * 40, planted=GOOD, fixes=[{"finding": "f1", "commit": "b" * 40}], **{"pass": "p0"})
    held, zero = [opening, done], {"caught": 0, "planted": 0}
    waits = {"id": "f3", "verdict": "needs-human"}
    make = {
        "opened for another pull request": lambda: opening.update(pr=2),
        "completed for another": lambda: done.update(pr=2),
        "opened elsewhere": lambda: opening.update(repo="c/d"),
        "another commit attacked": lambda: opening.update(commit="d" * 40),
        "no fix": lambda: done.update(fixes=None),
        "a fix of something else": lambda: done.update(fixes=[{"finding": "f2", "commit": "b" * 40}]),
        "no fresh batch": lambda: done.update(planted={"first": GOOD["first"]}),
        "nothing planted": lambda: done.update(planted={"first": zero, "fresh": zero}),
        "a serious one waits": lambda: findings.append(dict(waits, severity="S1")),
        "a small one waits": lambda: findings.append(dict(waits, severity="S4")),
        "one waits, of no severity": lambda: findings.append(dict(waits, severity=None)),
        "only a small fault": lambda: findings[0].update(severity="S3"),
        "opening corrected": lambda: held.append(dict(opening, id="p1", corrects="p0")),
        "opening corrected to another commit": lambda: held.append(dict(opening, id="p2", corrects="p0", commit="d" * 40)),
        "corrected again": lambda: held.append(dict(opening, id="p3", corrects="p1")),
        "completion corrected": lambda: held.append(dict(done, id="p6", corrects="p5", commit="d" * 40)),
        "opening voided": lambda: held.append(void("v0", "p0")),
        "completion voided": lambda: held.append(void("v5", "p5")),
        "correction voided": lambda: held.append(void("v1", "p2")),
        "void voided": lambda: held.append(void("v2", "v0")),
        "completion's correction voided": lambda: held.append(void("v6", "p6")),
        "two openings": lambda: held.append(dict(opening, note="x")),
        "two completions": lambda: held.append(dict(done, note="x")),
        "two versions of the correction": lambda: held.extend([dict(opening, id="p4", corrects="p0"), dict(opening, id="p4", corrects="p0", note="x")]),
    }
    assert set(make) == set(CHANGES)
    for name in changes:
        make[name]()
    return [en.sealed(e) for e in held]


def test_check_agrees_with_the_rule_near_every_yes():
    """Every one, two and three of the changes together, for each commit and pull request."""
    said = {True: 0, False: 0}
    for n in range(4):
        for changes in itertools.combinations(CHANGES, n):
            held = nearly_a_pass(changes)
            ledger = en.Ledger(held)
            for pr in (1, 2) if n < 3 else (1,):
                for commit in ("a" * 40, "b" * 40, "c" * 40, "d" * 40):
                    covered, why = passes.check(ledger, "A/b", pr, commit)
                    assert covered == plainly_covered(held, pr, commit), (changes, pr, commit[0], why)
                    assert why and all(isinstance(w, str) and w for w in why)
                    said[covered] += 1
    assert min(said.values()) > 100  # neither answer is rare: 125 yes and 10,379 no when this was written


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
    assert en.parse(en.line_of(e)) == e == importer.event_entry(json.loads(json.dumps(event)), "events/2026/01/20260102T030405000000-cd.json", repo)
    assert [w for w in en.problems(e) if not w.startswith("at ") and "names the entry itself" not in w] == []
    if event.get("data"):
        assert e["data"] == en.plain(event["data"])  # nothing of the record is dropped
    render.ledger_files(en.Ledger([e]))


@given(st.sampled_from([None, "a/b", "A/b", "c/d"]), st.sampled_from([None, "https://github.com/c/d/pull/7", "c/d#7", "#7", 7]),
       st.sampled_from([None, "e/f#9", "https://github.com/e/f/pull/9", "e/f PR 9", "a/b PR 9", "general review"]), st.sampled_from([None, "a/b", "e/f"]))
def test_the_repository_and_pull_request_an_event_names_win_over_what_is_guessed(repo, pr, focus, session_repo):
    data = {k: v for k, v in (("repo", repo), ("pr", pr), ("focus", focus)) if v is not None}
    e = importer.event_entry({"id": "x", "type": "review.run", "data": data}, "events/x.json", session_repo)
    where = (e.get("repo"), e.get("pr"))
    if isinstance(pr, str) and "c/d" in pr:
        assert where == ("c/d", 7)
    elif pr is not None:
        assert where == (repo or session_repo, 7)
    elif repo is not None:
        assert where in ((repo, None), ("a/b", 9)) and where[0].lower() == repo.lower()
    elif focus and "#9" in focus or focus and "/pull/9" in focus:
        assert where == ("e/f", 9)
    elif focus and " PR 9" in focus and focus.split()[0] == session_repo:
        assert where == (session_repo, 9)
    else:
        assert where == (session_repo, None)


@given(st.lists(st.tuples(st.sampled_from(["s1", "s2", "s3"]), st.sampled_from([{}, {"pr": 4}, {"repo": "c/d"}, {"url": "https://github.com/c/d/pull/4"}])),
                min_size=1, max_size=5), st.dictionaries(st.sampled_from(["s1", "s2"]), st.sampled_from(["a/b", "e/f", "a folder", None]), max_size=2))
def test_an_event_that_names_no_repository_gets_its_sessions(events, sessions):
    files = {f"events/2026/01/{n}.json": {"id": str(n), "type": "fuzz.run", "session": s, "data": d} for n, (s, d) in enumerate(events)}
    files.update({f"traces/2026/01/{s}.json": {"project": {"repo": r}} for s, r in sessions.items()})

    class Tree:
        names = staticmethod(lambda top: sorted(n for n in files if n.startswith(top + "/")))
        read = staticmethod(lambda names: [(n, json.dumps(files[n]).encode()) for n in names])
    found = {e["id"]: e for e in importer.registry_entries(Tree)[0]}
    for n, (s, d) in enumerate(events):
        want = "c/d" if "c/d" in json.dumps(d) else sessions.get(s) if "/" in (sessions.get(s) or "") else None
        assert (found[f"agentops:{n}"].get("repo"), found[f"agentops:{n}"].get("pr")) == (want, 4 if "4" in json.dumps(d) else None)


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
        assert en.parse(en.line_of(entry)) == entry and set(evidence.files_of(entry)) == set(tree)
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
        sizes = {rel: os.path.getsize(os.path.join(evidence.place(two, entry), *rel.split("/"))) for rel in hurt
                 if os.path.exists(os.path.join(evidence.place(two, entry), *rel.split("/")))}
        assert set(evidence.wrong(two, entry)) == {rel for rel in hurt if sizes.get(rel) != len(tree[rel])}  # without reading them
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


@given(st.lists(st.integers(0, 40), min_size=1, max_size=4), st.integers(0, 90))
@example([20, 20, 1], 40)
def test_the_limit_is_for_all_of_an_entrys_files_together(sizes, limit):
    tmp = tempfile.mkdtemp()
    try:
        write_tree(os.path.join(tmp, "run"), {str(n): b"x" * size for n, size in enumerate(sizes)})
        with mock.patch.object(evidence, "limit", lambda: limit):
            try:
                taken = evidence.Taken(os.path.join(tmp, "store"), [os.path.join(tmp, "run")])
            except evidence.Refused:
                assert sum(sizes) > limit
                assert os.listdir(os.path.join(tmp, "store", evidence.STORE)) == []
            else:
                assert sum(sizes) <= limit and [f["bytes"] for _, f in sorted(taken.files.items())] == sizes
    finally:
        shutil.rmtree(tmp)


@given(st.binary(max_size=12))
def test_files_taken_again_throw_nothing_away(leftover):
    """A command stopped after it gave the files their place; somebody changed one; the next command takes them again."""
    tmp = tempfile.mkdtemp()
    try:
        write_tree(os.path.join(tmp, "run"), {"a": b"what it was"})
        root = os.path.join(tmp, "store")
        for _ in range(2):
            taken = evidence.Taken(root, [os.path.join(tmp, "run")])
            entry = {"id": "agentops:x", "evidence": taken.field("agentops:x")}
            taken.settle(entry)
            taken.drop()
            assert not evidence.wrong(root, entry, deep=True)
            write_tree(evidence.place(root, entry), {"a": leftover} if _ == 0 else {})
        held = set()
        for name in os.listdir(evidence.place(root, entry)):
            with open(os.path.join(evidence.place(root, entry), name), "rb") as f:
                held.add(f.read())
        assert held == {b"what it was", leftover}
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
                                SPOILED_JSON, max_size=8), max_size=3), st.sampled_from([*render.KINDS, None]), st.lists(SPOILED, max_size=3),
       st.booleans())
def test_no_text_that_somebody_wrote_reaches_the_summary(found, kind, spoiled, import_it):
    """In any field, of any shape; and where each field has the shape it should, with one bad value among good ones."""
    shaped = {"files": [*spoiled, "src/a.py"], "counts": dict({s: 3 for s in spoiled}, bugs=1), "area": f"the step in {(spoiled or ['x'])[0]}",
              **({"mapping": 1} if import_it else {})}
    held = [en.sealed(dict(e, id=f"{SECRET}{n}", **({"kind": kind} if kind else {}))) for n, e in enumerate([*found, shaped])]
    assert SECRET not in "".join(render.summary_files(en.Ledger(held)).values())


@given(st.lists(st.tuples(st.sampled_from(["2024-02-03", "2025-02-03", "2025-02-04", "2025-03-01", "2026-01-01"]), st.integers(1, 90)), max_size=60),
       st.integers(0, 60))
def test_parts_hold_every_row_once_in_order(rows, room):
    rows = sorted(((day, f"{n}".ljust(size, ".")) for n, (day, size) in enumerate(rows)), key=lambda r: r[0], reverse=True)
    files = render.parts(rows, room + 90)
    assert [r for _, held in files for r in held] == rows
    assert len({name for name, _ in files}) == len(files)
    assert all(sum(len(t) for _, t in held) <= room + 90 for _, held in files)
    for (newer, a), (older, b) in zip(files, files[1:]):  # a month's older piece had no room for the next one's first row
        if newer.count("-") == 2 == older.count("-") and newer[:7] == older[:7]:
            assert sum(len(t) for _, t in b) + len(a[-1][1]) > room + 90


@given(st.sampled_from(["quillfeather", "Quill Feather", "rig-7"]), st.data())
def test_a_private_name_is_found_however_it_is_written(name, data):
    letters = [c for c in name if c not in " -"]
    written = "".join(data.draw(st.sampled_from([c.lower(), c.upper()])) + data.draw(st.sampled_from(["", "", "-", "_", ".", "/"])) for c in letters)
    files = {"SUMMARY.md": f"| 2026-01-02 | x{written}y |"}
    tmp = tempfile.mkdtemp()
    try:
        path = os.path.join(tmp, "names.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"# names\n{name} => the lab\n")
        with mock.patch.dict(os.environ, PR_STANDARDS_PRIVATE_NAMES=path):
            assert render.names_in(files, render.private_names()) == [2]
            assert render.names_in({"SUMMARY.md": "| 2026-01-02 | nobody |"}, render.private_names()) == []
    finally:
        shutil.rmtree(tmp)


# ---------------------------------------------------------------- what the user hears of updates that fail

@given(st.lists(st.tuples(st.sampled_from([1800, 6 * 3600, 86400, 86400, 5 * 86400]), st.sampled_from(["good", "bad", "never ends"]), st.integers(1, 4)),
                max_size=10))
@example([(86400, "never ends", 1), (5 * 86400, "good", 1)])
@example([(86400, "bad", 1), (5 * 86400, "bad", 1)])
@example([(86400, "never ends", 4), (1800, "good", 1), (86400, "bad", 4), (7 * 86400, "bad", 1)])
def test_the_user_hears_of_trouble_by_the_rule_said_plainly(history):
    """Each step, some times over: time goes by, a turn ends (which may warn, and starts an update), another turn ends while
    the update runs, and the update ends in one of three ways."""
    tmp, now, told = tempfile.mkdtemp(), 1_800_000_000.0, {}
    failed, unended, running = set(), set(), None  # the days it failed on, and those with a start that never ended, since it last didn't

    def heard(now):
        want = set()
        for name, days in (("cup", failed), ("(started)", unended)):
            if len(days) >= 3 and (name not in told or now - told[name] >= 7 * 86400):
                want.add(name)
                told[name] = now
            elif not days:
                told.pop(name, None)
        said = auto.overdue(now) or ""
        assert {n for n, words in (("cup", 'the copy "cup"'), ("(started)", "no automatic update")) if words in said} == want
    try:
        with mock.patch.dict(os.environ, CONDUCTOR_HOME=tmp):
            for gap, end, times in history:
                for _ in range(times):
                    now += gap
                    heard(now)
                    assert auto.claim(now)
                    unended |= {running} if running else set()  # only now is it known that the one before didn't end
                    running = auto.day_of(now)
                    heard(now + 1)
                    if end == "never ends":
                        continue
                    running = None
                    unended.clear()
                    if end == "good":
                        failed.clear()
                    else:
                        failed.add(auto.day_of(now + 2))
                    with mock.patch.object(copies.time, "time", lambda now=now: now + 2):
                        copies.note({"cup": None if end == "good" else "not reached"})
    finally:
        shutil.rmtree(tmp)
