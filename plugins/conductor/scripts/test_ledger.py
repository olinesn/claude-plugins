"""The conductor's ledger, on made-up data in throwaway folders. The import reads events that the agentops in this
checkout wrote, run as a command, in a registry whose remote is a bare repository here; pr-standards' log is written by
its real hook.

Run: python plugins/conductor/scripts/test_ledger.py
"""
import contextlib
import datetime as dt
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
AUTO = os.path.join(HERE, "auto.py")
PLUGINS_DIR = os.path.dirname(os.path.dirname(HERE))
AGENTOPS = os.path.join(PLUGINS_DIR, "agentops", "skills", "ops", "scripts", "agentops.py")
PR_CHECK = os.path.join(PLUGINS_DIR, "pr-standards", "skills", "write", "scripts", "pr_check.py")
sys.path.insert(0, HERE)
import auto  # noqa: E402
import copies  # noqa: E402
import entries as en  # noqa: E402
import evidence  # noqa: E402
import importer  # noqa: E402
import ledger  # noqa: E402
import passes  # noqa: E402
import render  # noqa: E402

A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
VERIFIED = [
    {"id": "contract-1", "verdict": "confirmed", "severity": "S2", "root_cause": "grade.py:12 takes the wrong row"},
    {"id": "inputs-1", "verdict": "confirmed", "severity": "S4", "root_cause": "a misleading message"},
    {"id": "inputs-2", "verdict": "rejected", "severity": None, "reason": "can't happen"},
]
DONE = ["--final", C, "--fix", "contract-1=" + B, "--first", "14/18", "--fresh", "9/10"]


def made_up(n, **fields):
    return en.sealed(dict({"id": f"20260102T0304050000{n:02}-x", "at": f"2026-01-02T03:04:{n:02}.000000Z", "writer": "w-test",
                           "plugin": "fuzz", "kind": "fuzz.run"}, **fields))


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(self.remove)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CONDUCTOR_", "AGENTOPS_", "CLAUDE_", "PR_STANDARDS", "ARCHITECT_", "GIT_"))}
        self.env.update(HOME=self.tmp, USERPROFILE=self.tmp, CONDUCTOR_HOME=self.at("conductor"), AGENTOPS_HOME=self.at("agentops"),
                        PR_STANDARDS_HOME=self.at("pr-standards"), TZ="UTC",
                        PR_STANDARDS_PRIVATE_NAMES=self.at("names.txt"), GIT_CONFIG_GLOBAL=self.at("gitconfig"),
                        GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
        with open(self.at("gitconfig"), "w", encoding="utf-8") as f:
            f.write("[user]\n\tname = T\n\temail = t@example.com\n[init]\n\tdefaultBranch = main\n")
        self.write("names.txt", "# nobody\n")
        self.use(self.env)

    def use(self, env):
        cm = mock.patch.dict(os.environ, env, clear=True)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        if hasattr(time, "tzset"):
            time.tzset()
            self.addCleanup(time.tzset)

    def remove(self):
        def writable(function, path, _):
            os.chmod(path, stat.S_IWRITE)
            function(path)
        shutil.rmtree(self.tmp, onerror=writable)

    def threads_end(self):
        """Before the folder goes: Windows can't remove a file that a thread left behind still holds."""
        for t in threading.enumerate():
            if t is not threading.current_thread():
                t.join(10)

    def at(self, *parts):
        return os.path.join(self.tmp, *parts)

    def write(self, name, text):
        path = self.at(*name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        return path

    def run_ledger(self, *args, expect=0):
        """Runs a ledger command. Returns what it printed; self.said is what it said on the side."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ledger.main(list(args))
        self.said = err.getvalue()
        self.assertEqual(code, expect, f"{args}\n{out.getvalue()}\n{self.said}")
        return out.getvalue()

    def own_entries(self, folder=None):
        found = en.Ledger()
        folder = os.path.join(folder or self.at("conductor", "ledger"), "entries")
        for name in os.listdir(folder) if os.path.isdir(folder) else []:  # the first line recorded makes it
            with open(os.path.join(folder, name), "rb") as f:
                for e in en.read(f.read())[0]:
                    found.add(e)
        return found

    def open_pass(self, *more, findings=VERIFIED, pr="7", commit=A):
        path = self.write("verified.json", json.dumps(findings))
        return self.run_ledger("pass-open", "--repo", "someone/thing", "--pr", pr, "--commit", commit, "--size", "full",
                               "--attacker", "contract:opus", "--attacker", "inputs", "--findings", path, *more).strip()

    def check(self, commit, expect, pr="7", repo="someone/thing"):
        return self.run_ledger("check", "--repo", repo, "--pr", pr, "--commit", commit, expect=expect)

    def add(self, n, *more):
        return self.run_ledger("add", "--plugin", "fuzz", "--kind", "fuzz.run", "--repo", "a/b", "--count", f"bugs={n}", *more).strip()

    def writer(self):
        with open(self.at("conductor", "config.json"), encoding="utf-8") as f:
            return json.load(f)["writer"]

    def drive(self):
        """A second folder, as a cloud drive would have it."""
        os.mkdir(self.at("drive"))
        self.run_ledger("add-copy", "drive", self.at("drive", "ledger"))

    def red_team_folder(self):
        for name, data in (("contract.md", "# C1\r\n"), ("findings/inputs.json", "[]"), ("repro/inputs-1/test_x.py", "assert False\n")):
            self.write("run/" + name, data)
        with open(self.at("run", "verified.json"), "wb") as f:
            f.write(b"\x00\xff")
        self.write("run/repro/inputs-1/__pycache__/test_x.pyc", "made by python")
        return self.at("run")

    # a registry of agentops' own

    def agentops(self, *args, home="agentops", cwd=None, **env):
        r = subprocess.run([sys.executable, AGENTOPS, *args], capture_output=True, text=True, encoding="utf-8", cwd=cwd,
                           env=dict(os.environ, AGENTOPS_HOME=self.at(home), **env))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def registry(self, home="agentops"):
        if not os.path.isdir(self.at("remote.git")):
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.at("remote.git")], check=True)
        self.agentops("init", "--remote", self.at("remote.git"), home=home)

    def event(self, etype, data, session="s-1", home="agentops"):
        path = self.write("event.json", json.dumps(data))
        return self.agentops("event", etype, "--data-file", path, home=home, CLAUDE_CODE_SESSION_ID=session)


class EntryTest(Case):
    def test_a_line_that_was_changed_or_cut_is_not_an_entry(self):
        line = en.line_of(made_up(1, note="caught 9 of 10")).encode()
        self.assertEqual(en.read(line + b"\n")[0], [made_up(1, note="caught 9 of 10")])
        self.assertTrue(line.startswith(b'{"id":"'))
        for bad in (line.replace(b"9 of", b"8 of"), line[:-20], line[20:], b"[]", b'"x"', b"{}", b"\xff\xfe"):
            found, damaged = en.read(bad + b"\n" + en.line_of(made_up(2)).encode())
            self.assertEqual((found, len(damaged)), ([made_up(2)], 1), bad)

    def test_only_a_line_feed_ends_a_line(self):
        e = made_up(1, note="one\u2028two\x85three\x0bfour\r\nfive")
        text = en.line_of(e)
        self.assertEqual(en.read(("\ufeff" + text + "\r\n\r\n" + en.line_of(made_up(2))).encode("utf-8"))[0], [e, made_up(2)])

    def test_what_json_cannot_hold_everywhere_becomes_text(self):
        e = made_up(1, data={"a": float("nan"), "b": [float("-inf"), 2 ** 80], "c": True, 3: "x"})
        self.assertEqual(e["data"], {"a": "nan", "b": ["-inf", str(2 ** 80)], "c": True, "3": "x"})
        self.assertEqual(en.parse(en.line_of(e)), e)

    def test_times_are_written_one_way(self):
        for given in ("2026-01-02T03:04:05Z", "2026-01-02T03:04:05.000Z", "2026-01-01T22:04:05-05:00", "2026-01-02T08:34:05+0530"):
            self.assertEqual(en.stamp(en.read_stamp(given)), "2026-01-02T03:04:05.000000Z", given)
        self.assertEqual(en.stamp(en.read_stamp("2026-01-02T03:04:05.5Z")), "2026-01-02T03:04:05.500000Z")
        for given in ("2026-01-02", "2026-13-02T03:04:05Z", "yesterday", "", None, 5, "2026-01-02T03:04:05"):
            self.assertIsNone(en.read_stamp(given), given)

    def test_an_entry_with_a_wrong_field_is_refused_and_each_is_named(self):
        self.assertEqual(en.problems(made_up(1, repo="a/b", pr=3, commit=A, counts={"x": 1.5}, cost_usd=0)), [])
        for field, value in (("repo", "a"), ("repo", "a/.."), ("pr", 0), ("pr", True), ("pr", "3"), ("commit", "abc"),
                             ("counts", {"x": "1"}), ("counts", {"x": float("nan")}), ("cost_usd", -1), ("files", "a.py"),
                             ("plugin", "other"), ("at", "today"), ("void", True), ("verdict", 3)):
            wrong = en.problems(dict(made_up(1), **{field: value}))
            self.assertTrue(wrong and any(field in w for w in wrong), (field, value, wrong))


class StandingTest(unittest.TestCase):
    def test_entries_come_in_the_order_they_happened(self):
        late, early = made_up(1, at="2026-02-02T00:00:00.000000Z"), made_up(2, at="2026-01-01T00:00:00.000000Z")
        self.assertEqual(en.Ledger([late, early]).entries(), [early, late])

    def stands(self, *entries):
        out = None
        for order in (entries, entries[::-1]):
            got = en.Ledger(order).standing()
            self.assertIn(out, (None, got))
            out = got
        return {i[-4:-2] for i in out}

    def test_corrections(self):
        one, two = made_up(1), made_up(2, corrects=made_up(1)["id"])
        void = made_up(3, corrects=made_up(1)["id"], void=True)
        self.assertEqual(self.stands(one), {"01"})
        self.assertEqual(self.stands(one, two), {"02"})
        self.assertEqual(self.stands(one, void), {"03"})
        self.assertEqual(self.stands(one, made_up(4, corrects=void["id"], void=True), void), {"01", "04"})  # the void was wrong
        self.assertEqual(self.stands(one, two, void), {"03"})  # what was replaced didn't happen: nor did the replacement
        self.assertEqual(self.stands(one, two, made_up(5, corrects=two["id"])), {"05"})
        self.assertEqual(self.stands(two), {"02"})  # what it corrects isn't in this copy

    def test_entries_that_correct_each_other_all_fall(self):
        a, b, c = (made_up(n, corrects=made_up(m)["id"]) for n, m in ((1, 2), (2, 3), (3, 1)))
        self.assertEqual(self.stands(a, b, c, made_up(4)), {"04"})

    def test_a_long_line_of_corrections(self):
        chain = [en.sealed({"id": str(n), "corrects": str(n - 1) if n else None}) for n in range(5000)]
        self.assertEqual(en.Ledger(chain).standing(), {"4999"})

    def test_versions_of_an_import_and_of_an_entry(self):
        old, repo, new = (made_up(1, mapping=1), made_up(1, mapping=1, repo="a/b"), made_up(1, mapping=2))
        for order in ((old, repo, new), (new, repo, old), (repo, new, old)):
            found = en.Ledger(order)
            self.assertEqual((found.get(old["id"]), found.conflicts(), len(found)), (new, [], 1))
        self.assertEqual(en.Ledger([repo, old]).get(old["id"]), repo)
        self.assertEqual(en.Ledger([made_up(1), made_up(1, note="x")]).conflicts(), [made_up(1)["id"]])

    def test_what_a_copy_is_missing(self):
        old, new = made_up(1, mapping=1), made_up(1, mapping=2)
        self.assertEqual(en.Ledger([old]).missing(en.Ledger([old, new, made_up(2)])), [new, made_up(2)])
        self.assertEqual(en.Ledger([new]).missing(en.Ledger([old, new])), [])
        both = [made_up(1), made_up(1, note="x")]  # a conflict is brought to every copy, not hidden
        self.assertEqual(en.Ledger(both[:1]).missing(en.Ledger(both)), both[1:])


class ConfigTest(Case):
    def test_it_is_made_once_with_a_random_writer(self):
        with copies.locked():
            first = copies.config()
        with copies.locked():
            self.assertEqual(copies.config(), first)
        shutil.rmtree(self.at("conductor"))
        with copies.locked():
            self.assertNotEqual(copies.config()["writer"], first["writer"])
        self.assertTrue(re.fullmatch(r"w-[0-9a-f]{16}", first["writer"]))
        self.assertEqual([(c["name"], c["path"]) for c in first["copies"]], [(copies.OWN, self.at("conductor", "ledger"))])

    def test_a_config_that_cannot_be_read_stops_everything_and_stays(self):
        for text in ("{", "[]", "{}", '{"writer": "../x", "copies": []}', '{"writer": "w-abcd", "copies": [{"name": "x", "kind": "ftp"}]}',
                     '{"writer": "w-abcd", "copies": [{"name": "x", "path": "/x"}, {"name": "x", "path": "/y"}]}'):
            path = self.write("conductor/config.json", text)
            for args in (["update"], ["check", "--repo", "a/b", "--pr", "1", "--commit", A], ["verify"], ["find"]):
                self.run_ledger(*args, expect=2)
                self.assertIn("repair it by hand", self.said)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), text)

    def test_the_lock_is_waited_for_and_then_given_up(self):
        with copies.locked():
            with mock.patch.dict(os.environ, CONDUCTOR_LOCK_WAIT="0.1"):
                self.run_ledger("update", expect=2)
        self.assertIn("another ledger command", self.said)
        self.run_ledger("update")


class FolderTest(Case):
    def test_a_second_folder_gets_everything_and_gives_everything(self):
        first = self.add(1)
        self.drive()
        self.assertIn(first, self.own_entries(self.at("drive", "ledger")))
        second = self.add(2)
        self.assertEqual(self.own_entries(self.at("drive", "ledger")).lines, self.own_entries().lines)
        shutil.rmtree(self.at("conductor", "ledger"))  # this computer's copy is lost: the drive's brings it back
        self.run_ledger("verify", expect=1)
        self.run_ledger("update")
        self.assertEqual(set(self.own_entries().versions), {first, second})
        self.assertIn("every copy has every entry", self.run_ledger("verify"))
        for name in ("LEDGER.md", "share/SUMMARY.md"):
            with open(self.at("drive", "ledger", *name.split("/")), encoding="utf-8") as f, \
                    open(self.at("conductor", "ledger", *name.split("/")), encoding="utf-8") as g:
                self.assertEqual(f.read(), g.read())

    def test_a_drive_that_is_not_mounted_is_skipped_then_caught_up(self):
        self.drive()
        os.rename(self.at("drive"), self.at("away"))
        for there in (False, True):  # the folder is gone; then its mount point is there, and empty
            if there:
                os.makedirs(self.at("drive", "ledger"))
            entry = self.add(1)  # recorded here all the same
            self.assertIn("drive: not reached", self.said)
            self.assertIn(entry, self.own_entries())
            self.assertIn("drive: NOT REACHED", self.run_ledger("verify", expect=1))
        self.assertEqual(os.listdir(self.at("drive", "ledger")), [])
        shutil.rmtree(self.at("drive"))
        os.rename(self.at("away"), self.at("drive"))
        told = self.run_ledger("verify", expect=1)
        self.assertIn("LACKS 2", told)
        self.assertIn(entry, told)
        self.run_ledger("update")
        self.run_ledger("verify")

    def test_another_ledgers_folder_is_left_alone(self):
        self.drive()
        os.rename(self.at("drive", "ledger", copies.MARKERS, self.writer() + ".json"), self.at("drive", "ledger", copies.MARKERS, "w-other.json"))
        self.add(1)
        self.assertIn("this computer's marker in it, isn't there", self.said)
        self.assertEqual(len(self.own_entries(self.at("drive", "ledger"))) if os.path.isdir(self.at("drive", "ledger", "entries")) else 0, 0)

    def test_two_computers_share_a_folder_and_never_a_file(self):
        self.drive()
        mine = self.add(1)
        with mock.patch.dict(os.environ, CONDUCTOR_HOME=self.at("other")):
            self.run_ledger("add-copy", "drive", self.at("drive", "ledger"))
            theirs = self.add(2)
            self.assertEqual(set(self.own_entries(self.at("other", "ledger")).versions), {mine, theirs})
        self.run_ledger("update")
        self.assertEqual(set(self.own_entries().versions), {mine, theirs})
        self.assertEqual(len(os.listdir(self.at("drive", "ledger", "entries"))), 2)

    def test_a_write_that_was_cut_off_costs_nothing(self):
        self.add(1)
        [name] = os.listdir(self.at("conductor", "ledger", "entries"))
        path = self.at("conductor", "ledger", "entries", name)
        self.drive()
        second = self.add(2)
        with open(path, "rb+") as f:  # this computer's copy loses the end of its last line
            f.truncate(os.path.getsize(path) - 30)
        self.run_ledger("verify", expect=1)
        self.run_ledger("update")
        self.assertIn(second, self.own_entries())
        with open(path, "rb") as f:
            self.assertEqual(len(f.read().split(b"\n")), 4)  # the cut line is still there, on a line of its own
        self.run_ledger("verify")  # and is no longer news, since its entry is there again

    def test_a_line_changed_by_hand_is_not_read_and_is_restored(self):
        entry = self.add(1)
        self.drive()
        folder = self.at("conductor", "ledger", "entries")
        [name] = os.listdir(folder)
        with open(os.path.join(folder, name), "rb+") as f:
            text = f.read().replace(b'"bugs":1', b'"bugs":0')
            f.seek(0)
            f.write(text)
        self.assertNotIn(entry, self.own_entries())
        self.run_ledger("verify", expect=1)
        self.run_ledger("update")
        self.assertEqual(self.own_entries().get(entry)["counts"], {"bugs": 1})
        self.run_ledger("verify")

    def test_a_damaged_line_that_nothing_replaces_is_named(self):
        self.add(1)
        folder = self.at("conductor", "ledger", "entries")
        with open(os.path.join(folder, "w-other.jsonl"), "w", encoding="ascii") as f:
            f.write('{"at":"2026-01-01T0\n')
        told = self.run_ledger("verify", expect=1)
        self.assertIn("w-other.jsonl, line 1", told)
        self.run_ledger("update", expect=1)
        self.assertIn("damaged", self.said)
        self.run_ledger("accept-damage", "0123456789abcdef", "--note", "x", expect=2)
        self.assertIn("no damaged line is called 0123456789abcdef", self.said)
        [name] = re.findall(r"\[([0-9a-f]{16})\]", told)
        accepted = self.run_ledger("accept-damage", name, "--note", "an entry of January, lost with the disk").strip()
        self.run_ledger("update")
        self.run_ledger("verify")
        self.run_ledger("correct", accepted, "--void", "--note", "it may still be found")
        self.run_ledger("verify", expect=1)

    def test_a_line_cut_after_its_id_is_no_news_once_its_entry_is_back(self):
        """However alike the entries' lines are: a line says whose it is before anything else."""
        self.drive()
        ids = [self.add(1), self.add(1)]
        folder = self.at("conductor", "ledger", "entries")
        [name] = os.listdir(folder)
        with open(os.path.join(folder, name), "rb+") as f:
            f.truncate(f.read().rstrip(b"\n").rfind(b"\n") + 60)
        self.assertNotIn(ids[1], self.own_entries())
        self.run_ledger("verify", expect=1)
        self.run_ledger("update")
        self.assertIn(ids[1], self.own_entries())
        self.run_ledger("verify")

    def test_verify_names_a_file_that_is_behind_its_entries(self):
        self.add(1)
        path = self.at("conductor", "ledger", "LEDGER.md")
        with open(path, encoding="utf-8") as f:
            old = f.read()
        self.add(2)
        self.run_ledger("verify")
        self.write("conductor/ledger/LEDGER.md", old)
        self.assertIn("LEDGER.md doesn't say what the entries do", self.run_ledger("verify", expect=1))
        self.run_ledger("update")
        self.run_ledger("verify")
        os.remove(path)
        self.run_ledger("verify", expect=1)

    def test_damage_in_every_computers_file_is_named(self):
        self.add(1)
        for name in ("w-a", "w-b"):
            self.write(f"conductor/ledger/entries/{name}.jsonl", '{"id":"lost-' + name)
        told = self.run_ledger("verify", expect=1)
        self.assertIn("w-a.jsonl, line 1", told)
        self.assertIn("w-b.jsonl, line 1", told)

    def test_a_summary_that_is_behind_is_named_too(self):
        self.add(1)
        path = self.at("conductor", "ledger", "share", "SUMMARY.md")
        with open(path, encoding="utf-8") as f:
            old = f.read()
        self.add(2)
        self.write("conductor/ledger/share/SUMMARY.md", old)
        for names in (self.at("names.txt"), self.at("no list here")):  # its own copy is this computer's to write either way
            with mock.patch.dict(os.environ, PR_STANDARDS_PRIVATE_NAMES=names):
                told = self.run_ledger("verify", expect=1)
            self.assertIn("SUMMARY.md doesn't say", told)
            self.assertNotIn("LEDGER.md doesn't say", told)

    def test_a_file_is_behind_when_an_entry_got_a_better_version(self):
        self.write("conductor/ledger/entries/w-x.jsonl", en.line_of(made_up(1, mapping=1)) + "\n")
        self.run_ledger("update")
        self.run_ledger("verify")
        self.write("conductor/ledger/entries/w-y.jsonl", en.line_of(made_up(1, mapping=1, repo="a/b")) + "\n")
        self.assertIn("LEDGER.md doesn't say", self.run_ledger("verify", expect=1))

    def test_files_that_did_not_change_are_not_written_again(self):
        self.add(1)
        path = self.at("conductor", "ledger", "LEDGER.md")
        before = os.stat(path)
        self.run_ledger("update")
        self.assertEqual((os.stat(path).st_mtime_ns, os.stat(path).st_ino), (before.st_mtime_ns, before.st_ino))

    def test_verify_as_json_names_everything(self):
        self.drive()
        entry = self.add(1)
        shutil.rmtree(self.at("drive", "ledger", "entries"))
        out = json.loads(self.run_ledger("verify", "--json", expect=1))
        self.assertEqual((out["entries"], out["conflicts"]), (1, []))
        self.assertEqual({k: v["lacks"] for k, v in out["copies"].items()}, {copies.OWN: [], "drive": [entry]})
        os.rename(self.at("drive"), self.at("away"))
        out = json.loads(self.run_ledger("verify", "--json", expect=1))
        self.assertFalse(out["copies"]["drive"]["reached"])
        self.assertIn(self.at("conductor", "ledger"), self.run_ledger("copies"))

    def test_two_versions_of_an_entry_are_named_and_reach_every_copy(self):
        self.drive()
        self.write("conductor/ledger/entries/w-x.jsonl", en.line_of(made_up(1)) + "\n")
        self.write("drive/ledger/entries/w-y.jsonl", en.line_of(made_up(1, note="x")) + "\n")
        self.run_ledger("update")
        self.assertIn("two different versions of " + made_up(1)["id"], self.run_ledger("verify", expect=1))
        self.assertEqual(len(self.own_entries().lines), 2)

    def test_a_full_disk_is_reported_and_leaves_what_was_there(self):
        first = self.add(1)

        class Full(io.BytesIO):
            def write(self, _):
                raise OSError(28, "No space left on device")
        real = open

        def no_room(path, mode="r", *args, **kwargs):
            return Full() if mode == "ab+" else real(path, mode, *args, **kwargs)
        with mock.patch("builtins.open", no_room):
            self.run_ledger("add", "--plugin", "fuzz", "--kind", "fuzz.run", expect=2)
        self.assertIn("not recorded", self.said)
        self.assertEqual(set(self.own_entries().versions), {first})

    def test_a_drive_that_hangs_is_given_up(self):
        self.drive()
        done, real = threading.Event(), copies.FolderCopy.marker
        self.addCleanup(done.set)
        with mock.patch.object(copies.FolderCopy, "marker", lambda c: done.wait(60) if "drive" in c.path else real(c)), \
                mock.patch.dict(os.environ, CONDUCTOR_FOLDER_WAIT="0.1"):
            self.assertIn("didn't answer", self.run_ledger("verify", expect=1))

    def test_a_drive_that_hangs_while_written_to_keeps_nobody_from_recording(self):
        self.drive()
        done, real = threading.Event(), copies.FolderCopy.add
        self.addCleanup(done.set)
        with mock.patch.object(copies.FolderCopy, "add", lambda c, e: done.wait(60) and 0 if "drive" in c.path else real(c, e)), \
                mock.patch.dict(os.environ, CONDUCTOR_FOLDER_WAIT="0.1", CONDUCTOR_LOCK_WAIT="0.2"):
            ids = {self.add(1), self.add(2)}  # the second finds the first's hold on the drive, and records all the same
            self.assertIn("drive: ", self.said)
            done.set()
            self.threads_end()
        self.assertEqual(set(self.own_entries().versions), ids)

    def test_one_folder_is_one_copy_however_its_name_is_written(self):
        self.drive()
        if not os.path.isdir(self.at("DRIVE")):
            self.skipTest("this disk tells upper from lower case")
        self.run_ledger("add-copy", "again", self.at("DRIVE", "Ledger"), expect=2)
        self.assertIn("is a copy already", self.said)

    def test_a_copy_needs_a_folder_above_it(self):
        self.run_ledger("add-copy", "drive", self.at("nowhere", "ledger"), expect=2)
        self.assertFalse(os.path.exists(self.at("nowhere")))
        self.drive()
        self.run_ledger("add-copy", "drive", self.at("drive", "other"), expect=2)
        shutil.rmtree(self.at("drive", "ledger", copies.MARKERS))
        self.run_ledger("update", expect=1)
        self.run_ledger("add-copy", "drive", self.at("drive", "ledger"))  # added again, its marker is back
        self.run_ledger("verify")
        with open(self.at("conductor", "config.json"), encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)["copies"]), 2)
        self.run_ledger("add-copy", "again", self.at("drive", "ledger"), expect=2)


class CopyTest(Case):
    """What a folder's copy does, one step at a time."""

    def copy(self, name="one", writer="w-1111"):
        c = copies.FolderCopy({"name": name, "path": self.at(name)}, writer)
        c.create()
        c.reach()
        return c

    def test_work_that_goes_on_is_not_given_up_however_long_it_takes(self):
        clock, looked = [0.0], threading.Event()

        def now():
            if threading.current_thread() is threading.main_thread():
                looked.set()
            return clock[0]

        def work(beat):
            for _ in range(5):
                clock[0] += 0.9
                beat()
                looked.clear()
                looked.wait(10)
            return "done"
        with mock.patch.object(copies.time, "monotonic", now):
            self.assertEqual(copies.in_time(work, 1.0), "done")

    def test_a_git_repository_in_any_of_its_folders_is_noticed(self):
        for inside in ("", "entries", "share", copies.MARKERS, "evidence", "evidence/some-entry"):
            c = self.copy("in-" + (inside.replace("/", "-") or "itself"))
            os.makedirs(os.path.join(c.path, *inside.split("/"), ".git"))
            with self.assertRaisesRegex(copies.NotReached, "git working tree"):
                c.reach()

    def test_a_drives_conflict_copy_is_read_and_other_files_are_not(self):
        c = self.copy()
        self.write("one/entries/w-1111 (conflicted copy).jsonl", en.line_of(made_up(1)) + "\n")
        self.write("one/entries/notes.txt", en.line_of(made_up(2)) + "\n")
        self.assertEqual(set(c.reach().versions), {made_up(1)["id"]})

    def test_what_another_command_added_meanwhile_is_not_added_again(self):
        slow, quick, everything = self.copy(), self.copy(), en.Ledger([made_up(1), made_up(2)])
        self.assertEqual(quick.fill(everything, lambda c, beat: "then"), (2, "then"))
        self.assertEqual(slow.fill(everything, lambda c, beat: len(c.ledger)), (0, 2))
        with open(self.at("one", "entries", "w-1111.jsonl"), "rb") as f:
            self.assertEqual(len(f.read().splitlines()), 2)

    def test_a_file_comes_from_the_first_copy_that_has_it_right(self):
        self.write("run/a.txt", "good")
        taken = evidence.Taken(self.at("one"), [self.at("run")])
        entry = {"id": "x", "evidence": taken.field("x")}
        taken.settle(entry)
        for name, text in (("bad", "evil"), ("empty", None)):
            if text:
                os.makedirs(evidence.place(self.at(name), entry))
                self.write(os.path.relpath(os.path.join(evidence.place(self.at(name), entry), "a.txt"), self.tmp).replace(os.sep, "/"), text)
        os.makedirs(self.at("two", "evidence"))
        self.assertFalse(evidence.bring(self.at("two"), entry, "a.txt", [self.at("empty"), self.at("bad")]))
        self.assertEqual(evidence.wrong(self.at("two"), entry), {"a.txt": "missing"})
        self.assertTrue(evidence.bring(self.at("two"), entry, "a.txt", [self.at("empty"), self.at("bad"), self.at("one")]))
        self.assertEqual(evidence.wrong(self.at("two"), entry, deep=True), {})

    def test_only_old_leftovers_of_the_waiting_room_go(self):
        names = {".adding-old": 2 * 86400, ".adding-young": 3600, "kept-long-ago": 90 * 86400}
        for name, age in names.items():
            self.write(f"one/evidence/{name}/a", "x")
            os.utime(self.at("one", "evidence", name), (time.time() - age,) * 2)
        evidence.tidy(self.at("one"))
        self.assertEqual(sorted(os.listdir(self.at("one", "evidence"))), [".adding-young", "kept-long-ago"])


class AutoTest(Case):
    """The Stop hook that keeps the ledger current, on made-up time."""
    NOW, DAY = 1_800_000_000.0, 86400

    def hook(self, event='{"session_id": "s-1"}', expect="", **env):
        r = subprocess.run([sys.executable, AUTO], input=event, capture_output=True, text=True, encoding="utf-8", env=dict(os.environ, **env), timeout=30)
        self.assertEqual((r.returncode, r.stdout), (0, expect), r.stderr)
        return r.stderr

    def finished(self):
        """Waits for the update that the hook left behind, then for its process to let go of the folder."""
        for _ in range(600):
            if os.path.exists(self.at("conductor", "state.json")):
                break
            time.sleep(0.05)
        with copies.locked("lock-auto", wait=20):
            return copies.read_state()

    def test_a_turns_end_brings_the_ledger_up_to_date_by_itself(self):
        self.registry()
        event = "agentops:" + self.event("fuzz.run", {"bugs": 1})
        self.assertEqual(self.hook(), "")
        parts = self.finished()["parts"]
        self.assertIn(event, self.own_entries())
        self.assertEqual({k: v.get("why") for k, v in parts.items()}, {copies.OWN: None, copies.IMPORT: None})
        self.assertIn("last level: 20", self.run_ledger("copies"))
        later = "agentops:" + self.event("fuzz.run", {"bugs": 2})
        self.hook()  # half an hour hasn't gone by
        self.finished()
        self.assertNotIn(later, self.own_entries())

    def test_it_is_due_every_half_hour_for_all_sessions_together(self):
        claims = [auto.claim(self.NOW + t) for t in (0, 1, auto.EVERY - 1, auto.EVERY, auto.EVERY + 1, 2 * auto.EVERY)]
        self.assertEqual(claims, [True, False, False, True, False, True])
        self.assertTrue(auto.claim(self.NOW - self.DAY))  # the clock was a day ahead, and was put right

    def test_the_sessions_it_stays_out_of(self):
        for k in ("AGENTOPS_HOME", "PR_STANDARDS_HOME", "CONDUCTOR_HOME"):
            del os.environ[k]
        ok = {"session_id": "s-1"}
        self.assertTrue(auto.wanted(ok))
        for event in ({}, [], None, "x", {"session_id": ""}):
            self.assertFalse(auto.wanted(event), event)
        for name in auto.ELSEWHERE:  # a test session, with a registry or a log of its own: its events are made up
            with mock.patch.dict(os.environ, {name: self.at("x")}):
                self.assertFalse(auto.wanted(ok), name)
                self.hook()
                with mock.patch.dict(os.environ, CONDUCTOR_HOME=self.at("x")):  # and a ledger of its own: it is meant
                    self.assertTrue(auto.wanted(ok), name)
        with mock.patch.dict(os.environ, CLAUDE_CODE_REMOTE="1", CONDUCTOR_HOME=self.at("x")):
            self.assertFalse(auto.wanted(ok))
        self.assertFalse(os.path.exists(self.at(".conductor")))

    def test_nothing_is_written_inside_a_git_working_tree(self):
        os.makedirs(self.at("tree", ".git"))
        self.hook(CONDUCTOR_HOME=self.at("tree", "conductor"))
        self.assertEqual(os.listdir(self.at("tree")), [".git"])

    def test_it_never_fails_the_session(self):
        self.write("a-file", "x")
        for event in ("", "{", "[]", "null", "\x00"):
            self.hook(event)
        self.assertIn("conductor: ", self.hook(CONDUCTOR_HOME=self.at("a-file", "x")))
        self.write("conductor/state.json", '{"parts": {"x": 3, "y": {"since": "long ago"}}}')
        self.write("conductor/told.json", "[")
        self.assertIsNone(auto.overdue(self.NOW))

    def note(self, t, **results):
        with mock.patch.object(copies.time, "time", lambda: t):
            copies.note(results)

    def test_the_user_hears_of_a_copy_that_stays_behind_and_not_every_day(self):
        start = self.NOW
        self.note(start, cup=None, here=None)
        self.note(start + self.DAY, cup="not reached", here=None)  # since then
        said = []
        for day in range(1, 23):
            self.note(start + day * self.DAY, cup="not reached", here=None)
            if auto.overdue(start + day * self.DAY + 60):
                said.append(day)
        self.assertEqual(said, [3, 10, 17])  # days 1, 2 and 3 failed; then once a week
        self.note(start + 23 * self.DAY, cup=None, here=None)
        self.assertIsNone(auto.overdue(start + 40 * self.DAY))
        for day in (41, 41.1, 48):  # new trouble. It failed on two days, a week apart: the computer was off between them
            self.note(start + day * self.DAY, cup="100% full", here=None)
            self.assertIsNone(auto.overdue(start + day * self.DAY + 60), day)
        self.assertIsNone(auto.overdue(start + 60 * self.DAY))
        self.note(start + 61 * self.DAY, cup="100% full", here=None)
        text = auto.overdue(start + 61 * self.DAY)
        t = time.localtime(start + 41 * self.DAY)
        self.assertIn(f'the copy "cup" has had trouble since {t.tm_mday} {time.strftime("%B", t)} (100% full)', text)
        self.assertNotIn("here", text)

    def test_what_the_user_hears_is_the_apps_own_line(self):
        for days in (4, 2, 0):
            self.note(time.time() - days * self.DAY, **{copies.IMPORT: "GitHub: no answer"})
        self.assertTrue(auto.claim(time.time()))  # an update has just been started
        r = subprocess.run([sys.executable, AUTO], input='{"session_id": "s-1"}', capture_output=True, text=True, encoding="utf-8", env=dict(os.environ))
        self.assertEqual(list(json.loads(r.stdout)), ["systemMessage"])
        self.assertIn("the import has had trouble since", json.loads(r.stdout)["systemMessage"])
        self.hook()  # said once

    def test_updates_that_are_started_and_never_end_are_told_too(self):
        """Whatever keeps one from its end: it dies as it starts, it hangs with the lock, its notes can't be written."""
        self.note(self.NOW - 60, here=None)
        said = []
        for half_hours in range(0, 48 * 12):
            now = self.NOW + half_hours * auto.EVERY
            text = auto.overdue(now)
            if text:
                said.append(half_hours / 48)
                self.assertIn("no automatic update has come to its end since", text)
            self.assertTrue(auto.claim(now))
        self.assertEqual([round(d) for d in said], [2, 9])  # on the third day, and a week later
        self.note(now + 60, here=None)  # one has
        self.assertIsNone(auto.overdue(now + 30 * self.DAY))

    def test_days_without_a_try_are_not_days_of_trouble(self):
        self.note(self.NOW - 60, here=None)
        self.assertTrue(auto.claim(self.NOW))  # cut short, as the computer was closed for a week
        for week in (1, 2):
            now = self.NOW + 7 * week * self.DAY
            self.assertIsNone(auto.overdue(now))
            self.assertTrue(auto.claim(now))  # cut short again
            self.assertIsNone(auto.overdue(now + 20))  # and while it runs, nobody says that it didn't end
        self.note(now + 30, here=None)
        self.assertIsNone(auto.overdue(now + 60))
        self.assertTrue(auto.claim(now + self.DAY))
        self.assertEqual(auto.read_json("auto.json"), {"first": now + self.DAY, "last": now + self.DAY, "days": 0})

    def test_the_update_is_started_apart_and_on_windows_shows_no_console(self):
        self.assertEqual(auto.apart("posix"), {"start_new_session": True})
        flags = auto.apart("nt")["creationflags"]
        self.assertTrue(flags & 0x08000000)  # CREATE_NO_WINDOW
        self.assertFalse(flags & 0x00000008)  # DETACHED_PROCESS: every git would open a window
        if os.name == "nt":
            self.assertEqual(flags, subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
        with mock.patch.object(auto.subprocess, "Popen") as started:
            auto.start()
        self.assertEqual({k: started.call_args[1][k] for k in auto.apart()}, auto.apart())

    def test_an_update_whose_notes_cannot_be_written_says_that_it_failed(self):
        with mock.patch.object(ledger, "bring_level", mock.Mock(side_effect=KeyError("x"))), \
                mock.patch.object(copies, "note", mock.Mock(side_effect=copies.Trouble("busy"))):
            self.run_ledger("auto", expect=2)
        with copies.locked("lock-auto", wait=0):  # and leaves the lock to the next
            pass

    def test_how_each_copy_went_is_noted(self):
        self.drive()
        self.assertEqual(set(copies.read_state()["parts"]), {copies.OWN, "drive", copies.IMPORT})
        os.rename(self.at("drive"), self.at("away"))
        self.run_ledger("update", expect=1)
        first = copies.read_state()["parts"]
        self.run_ledger("update", expect=1)
        parts = copies.read_state()["parts"]
        self.assertIn("not reached", parts["drive"]["why"])
        self.assertEqual([parts["drive"][k] for k in ("since", "good")], [first["drive"]["since"], first["drive"]["good"]])
        self.assertNotIn("why", parts[copies.OWN])
        self.assertIn("trouble since 20", self.run_ledger("copies"))
        os.rename(self.at("away"), self.at("drive"))
        self.run_ledger("update")
        self.assertEqual(list(copies.read_state()["parts"]["drive"]), ["good"])
        self.write("conductor/config.json", json.dumps({"writer": self.writer(), "copies": [{"name": copies.OWN, "path": self.at("conductor", "ledger")}]}))
        self.run_ledger("update")
        self.assertNotIn("drive", copies.read_state()["parts"])

    def test_an_update_that_breaks_is_noted_and_the_next_good_one_clears_it(self):
        self.run_ledger("auto")
        with mock.patch.object(ledger, "bring_level", mock.Mock(side_effect=KeyError("x"))):
            self.run_ledger("auto", expect=1)
        parts = copies.read_state()["parts"]
        self.assertIn("KeyError", parts[copies.UPDATE]["why"])
        self.assertIn(copies.OWN, parts)  # what is known of the copies stays
        self.run_ledger("auto")
        self.assertNotIn(copies.UPDATE, copies.read_state()["parts"])

    def test_a_second_update_leaves_the_first_to_it(self):
        with copies.locked("lock-auto"):
            self.run_ledger("auto")
        self.assertEqual(copies.read_state(), {})


class RegistryTest(Case):
    def setUp(self):
        super().setUp()
        self.registry()

    def test_every_kind_of_event_agentops_records(self):
        review = self.event("review.run", {
            "architect": "0.1.1", "mode": "quick", "focus": "pull request someone/thing#12: the copy step",
            "reviewer": {"model": "m", "effort": "e"}, "findings": [
                {"id": "R1.C1", "kind": "correction", "severity": "critical", "confidence": "checked", "claim": "It | deletes\nfirst",
                 "verdict": "adopt"},
                {"id": "R1.S1", "kind": "speedup", "severity": "minor", "confidence": "inferred", "claim": "x", "verdict": "decline"}]})
        test_review = self.event("review.run", {"architect": "0.1.1", "mode": "quick", "reviewer": {"model": "m", "effort": "e"},
                                                "findings": []})
        ids = {
            "exclude": self.event("review.exclude", {"review": test_review, "reason": "a test"}),
            "finding": self.event("redteam.finding", {"id": "inputs-1", "lens": "inputs", "severity": "S1", "verdict": "confirmed",
                                                      "area": "the copy step (src/copy.py)", "pr": "someone/thing#12", "commit": A}),
            "mutation": self.event("mutation.run", {"target": "src/copy.py", "score": 0.9, "caught": 9, "scored": 10, "survived": 1,
                                                    "pr": "https://github.com/someone/thing/pull/12"}),
            "fuzz": self.event("fuzz.run", {"target": "src/a.py+src/b.py", "properties": 3, "examples": 900, "failures": 1, "bugs": 1,
                                            "pinned": 1, "repo": "someone/thing"}),
            "loop": self.event("loop.detected", {"kind": "error", "level": 1, "count": 3, "sig": "x", "label": "KeyError",
                                                 "repo": "someone/thing"}),
            "cost": self.event("cost.run", {"technique": "redteam", "usd": 12.5, "agents": 5, "minutes": 9}),
            "opened": self.event("pr.opened", {"source": "redteam", "url": "https://github.com/someone/thing/pull/13"}),
            "merged": self.event("pr.merged", {"source": "session", "repo": "someone/thing", "pr": 13}),
            "new": self.event("something.new", {"count": 2, "words": "x"}),
        }
        self.run_ledger("update")
        found = self.own_entries()
        self.assertEqual(len(found), 11)
        got = {k: found.get("agentops:" + v) for k, v in dict(ids, review=review, test_review=test_review).items()}

        def fields(name, *names):
            return tuple(got[name].get(n) for n in names)
        self.assertEqual(fields("review", "plugin", "repo", "pr"), ("architect", "someone/thing", 12))
        self.assertEqual(got["review"]["counts"], {"findings": 2, "critical": 1, "minor": 1, "adopt": 1, "decline": 1})
        self.assertEqual(fields("exclude", "corrects", "void", "note"), (got["test_review"]["id"], True, "a test"))
        self.assertNotIn(got["test_review"]["id"], found.standing())
        self.assertEqual(fields("finding", "plugin", "verdict", "severity", "repo", "pr", "files", "commit"),
                         ("redteam", "confirmed", "S1", "someone/thing", 12, ["src/copy.py"], A))
        self.assertEqual(fields("mutation", "plugin", "repo", "pr", "files", "counts"),
                         ("mutation", "someone/thing", 12, ["src/copy.py"], {"caught": 9, "scored": 10, "survived": 1}))
        self.assertEqual(fields("fuzz", "plugin", "files"), ("fuzz", ["src/a.py", "src/b.py"]))
        self.assertEqual(fields("loop", "plugin", "area", "repo"), ("loopguard", "KeyError", "someone/thing"))
        self.assertEqual(fields("cost", "plugin", "cost_usd", "area"), ("agentops", 12.5, "redteam"))
        self.assertEqual(fields("opened", "plugin", "repo", "pr"), ("redteam", "someone/thing", 13))
        self.assertEqual(fields("merged", "plugin", "repo", "pr"), ("agentops", "someone/thing", 13))
        self.assertEqual(fields("new", "plugin", "kind", "data"), ("agentops", "something.new", {"count": 2, "words": "x"}))
        for e in found.entries():  # each says where its evidence is, and it is there
            self.assertTrue(os.path.isfile(self.at("agentops", "registry", e["source"].replace("registry: ", ""))), e)
        with open(self.at("conductor", "ledger", "LEDGER.md"), encoding="utf-8") as f:
            self.assertIn("critical: It \\| deletes first (adopt)", f.read())

    def test_importing_again_changes_nothing(self):
        self.event("fuzz.run", {"target": "a.py", "bugs": 1})
        self.run_ledger("update")
        before = self.files(self.at("conductor", "ledger"))
        for _ in range(3):
            self.assertIn("this computer: 0 added", self.run_ledger("update"))
        self.assertEqual(self.files(self.at("conductor", "ledger")), before)

    def files(self, top):
        out = {}
        for folder, _, names in os.walk(top):
            for n in names:
                with open(os.path.join(folder, n), "rb") as f:
                    out[os.path.relpath(os.path.join(folder, n), top)] = f.read()
        return out

    def registry_events(self):
        return importer.Folder(self.at("agentops", "registry")).names("events")

    def test_nothing_of_the_ledger_is_ever_written_to_the_registry_or_its_remote(self):
        self.event("fuzz.run", {"target": "a.py", "bugs": 1})
        self.agentops("sync")

        def state():
            clone = self.at("agentops", "registry")
            git = lambda *a, at=clone: subprocess.run(["git", "-C", at, *a], capture_output=True, text=True, check=True).stdout  # noqa: E731
            held = {k: v for k, v in self.files(clone).items() if not k.startswith(".git" + os.sep)}
            return held, git("status", "--porcelain"), git("for-each-ref", "refs/heads", "refs/remotes"), git("for-each-ref", at=self.at("remote.git"))
        before = state()
        self.drive()
        name = self.open_pass("--evidence", self.red_team_folder())
        self.run_ledger("pass-complete", name, *DONE)
        self.run_ledger("correct", name, "--void", "--note", "x")
        self.run_ledger("update", "--deep")
        self.run_ledger("verify")
        self.assertEqual(state(), before)

    def test_an_event_takes_its_sessions_repository_from_a_cloud_sessions_trace(self):
        repo = self.at("work")
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(["git", "-C", repo, "remote", "add", "origin", "http://local_proxy@127.0.0.1:4321/git/someone/thing"], check=True)
        transcript = self.write("s-9.jsonl", json.dumps({
            "type": "user", "timestamp": "2026-01-02T03:04:05.000Z", "sessionId": "s-9", "cwd": repo,
            "message": {"role": "user", "content": "hello"}}) + "\n")
        event = "agentops:" + self.event("fuzz.run", {"target": "a.py", "bugs": 1}, session="s-9")
        other = "agentops:" + self.event("fuzz.run", {"target": "a.py", "bugs": 1, "repo": "someone/else"}, session="s-9")
        numbered = "agentops:" + self.event("fuzz.run", {"target": "a.py", "bugs": 1, "pr": 12}, session="s-9")
        reviewed = "agentops:" + self.event("review.run", {  # of one repository, though its words name another's pull request
            "architect": "0.1.1", "mode": "quick", "focus": "as in someone/thing#12", "repo": "someone/else",
            "reviewer": {"model": "m", "effort": "e"}, "findings": []}, session="s-9")
        self.run_ledger("update")
        self.assertNotIn("repo", self.own_entries().get(event))  # its trace isn't there yet
        self.agentops("trace", "--transcript", transcript, "--session", "s-9", "--cwd", repo)
        self.run_ledger("update")
        self.assertEqual(self.own_entries().get(event)["repo"], "someone/thing")
        self.assertEqual(self.own_entries().get(other)["repo"], "someone/else")
        self.assertEqual([self.own_entries().get(numbered).get(k) for k in ("repo", "pr")], ["someone/thing", 12])
        self.assertEqual([self.own_entries().get(reviewed).get(k) for k in ("repo", "pr")], ["someone/else", None])
        self.assertIn("this computer: 0 added", self.run_ledger("update"))

    def test_an_event_file_that_cannot_be_read_is_named_and_the_rest_come_in(self):
        good = self.event("fuzz.run", {"target": "a.py", "bugs": 1})
        self.write("agentops/registry/events/2026/01/broken.json", '{"id": "x", "type": ')
        self.run_ledger("update", expect=1)
        self.assertIn("events/2026/01/broken.json", self.said)
        self.assertIn("agentops:" + good, self.own_entries())

    def test_an_event_another_computer_pushed_is_imported_though_the_clone_here_is_behind(self):
        self.registry("agentops-2")
        there = "agentops:" + self.event("fuzz.run", {"target": "a.py", "bugs": 1}, home="agentops-2")
        self.agentops("sync", home="agentops-2")
        self.assertEqual(self.registry_events(), [])
        self.run_ledger("update", "--offline")
        self.assertNotIn(there, self.own_entries())
        self.run_ledger("update")
        self.assertIn(there, self.own_entries())

    def test_a_registry_with_no_remote_is_read_and_nothing_is_missed(self):
        self.agentops("init", home="alone")
        event = "agentops:" + self.event("fuzz.run", {"bugs": 1}, home="alone")
        with mock.patch.dict(os.environ, AGENTOPS_HOME=self.at("alone")):
            self.run_ledger("update")
        self.assertIn(event, self.own_entries())

    def test_offline_asks_github_for_nothing(self):
        os.rename(self.at("remote.git"), self.at("away.git"))
        self.add(1, "--offline")
        self.assertEqual(self.said, "")
        self.add(2)
        self.assertIn("only its clone here was read", self.said)

    def test_github_out_of_reach_is_said_and_the_clone_is_read(self):
        here = "agentops:" + self.event("fuzz.run", {"target": "a.py", "bugs": 1})
        os.rename(self.at("remote.git"), self.at("away.git"))
        self.run_ledger("update", expect=1)
        self.assertIn("only its clone here was read", self.said)
        self.assertIn(here, self.own_entries())
        self.run_ledger("verify")

    def test_nothing_is_lost_when_two_computers_and_agentops_write_at_once(self):
        self.drive()
        second = dict(CONDUCTOR_HOME=self.at("conductor-2"))
        with mock.patch.dict(os.environ, second):
            self.run_ledger("add-copy", "drive", self.at("drive", "ledger"))
        script, jobs = os.path.join(HERE, "ledger.py"), []
        for n in range(3):
            for more in ({}, second):
                env = dict(os.environ, **more)
                jobs.append(subprocess.Popen([sys.executable, script, "add", "--plugin", "fuzz", "--kind", "fuzz.run", "--count", f"bugs={n}"],
                                             env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
                jobs.append(subprocess.Popen([sys.executable, AGENTOPS, "event", "fuzz.run", "--set", f"bugs={n}"], env=env,
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        ids = set()
        for n, job in enumerate(jobs):
            out, err = job.communicate(timeout=120)
            self.assertEqual(job.returncode, 0, err)
            ids.add(("agentops:" if n % 2 else "") + out.strip())
        self.assertEqual(len(ids), 12)
        for more in ({}, second, {}):
            with mock.patch.dict(os.environ, more):
                self.run_ledger("update")
        for more in ({}, second):
            with mock.patch.dict(os.environ, more):
                self.run_ledger("verify")
                self.assertEqual(set(self.own_entries(self.at(os.path.basename(os.environ["CONDUCTOR_HOME"]), "ledger")).versions), ids)

    def test_an_event_that_left_the_registry_stays_in_the_ledger(self):
        event = "agentops:" + self.event("fuzz.run", {"target": "a.py", "bugs": 1})
        self.run_ledger("update")
        [name] = self.registry_events()
        os.remove(self.at("agentops", "registry", *name.split("/")))
        self.run_ledger("update")
        self.run_ledger("verify")
        self.assertEqual(self.own_entries().get(event)["data"], {"target": "a.py", "bugs": 1})

    def test_a_clone_in_the_middle_of_a_rebase_is_read_when_it_is_over(self):
        self.event("fuzz.run", {"target": "a.py", "bugs": 1})
        self.run_ledger("update")
        [name] = self.registry_events()
        event, busy = self.at("agentops", "registry", *name.split("/")), self.at("agentops", "registry", ".git", "rebase-merge")

        def over():
            os.rename(self.at("held.json"), event)
            os.rmdir(busy)
        os.mkdir(busy)
        os.rename(event, self.at("held.json"))
        timer = threading.Timer(0.3, over)
        timer.start()
        shutil.rmtree(self.at("conductor"))
        self.assertIn("this computer: 1 added", self.run_ledger("update", "--offline"))
        timer.join()
        os.mkdir(busy)
        with mock.patch.dict(os.environ, CONDUCTOR_REBASE_WAIT="0.1"):
            self.run_ledger("update", "--offline", expect=1)
        self.assertIn("rebasing its clone", self.said)
        os.rmdir(busy)

    def test_without_a_registry_the_rest_goes_on(self):
        with mock.patch.dict(os.environ, AGENTOPS_HOME=self.at("no-home")):
            self.add(1)
            self.assertIn("nothing to import", self.run_ledger("update"))
        self.run_ledger("verify")

    def test_a_registry_that_is_configured_and_not_there_is_not_no_registry(self):
        os.rename(self.at("agentops", "registry"), self.at("away"))
        self.run_ledger("update", expect=1)
        self.assertIn("isn't there now", self.said)
        self.run_ledger("find", expect=1)
        self.write("agentops/config.json", "{")
        self.run_ledger("update", expect=1)
        self.assertIn("config can't be read", self.said)

    def test_the_registry_is_the_one_agentops_uses(self):
        sys.path.insert(0, os.path.dirname(AGENTOPS))
        self.addCleanup(sys.path.remove, os.path.dirname(AGENTOPS))
        import agentops
        with mock.patch.object(agentops, "HOME", self.at("agentops")), mock.patch.object(agentops, "CONFIG", self.at("agentops", "config.json")):
            self.assertEqual(importer.registry_path(), agentops.registry_path())
            subprocess.run(["git", "clone", "-q", self.at("remote.git"), self.at("checkout")], check=True)
            self.write("agentops/config.json", json.dumps({"registry": self.at("checkout")}))
            for env in ({}, {"CLAUDE_CODE_REMOTE": "1"}, {"AGENTOPS_REGISTRY": self.at("checkout")}):
                with mock.patch.dict(os.environ, env):
                    self.assertEqual(importer.registry_path(), agentops.registry_path(), env)
        for url in ("https://github.com/a/b", "https://github.com/a/b.git", "git@github.com:a/b.git", "ssh://git@github.com/a/b",
                    "https://x:y@github.com/a/b/", "http://local_proxy@127.0.0.1:4321/git/a/b", "http://127.0.0.1/git/a/b.git",
                    "https://example.com/a/b", "/a/b", "", None, "http://127.0.0.1:1/a/b"):
            self.assertEqual(importer.parse_repo(url), agentops.parse_repo(url), url)


class GitTest(Case):
    def test_a_folder_inside_a_git_working_tree_is_refused_each_time(self):
        os.makedirs(self.at("tree", "deep"))
        for made in (lambda: os.mkdir(self.at("tree", ".git")), lambda: self.write("tree/.git", "gitdir: /elsewhere\n")):  # a checkout, a worktree
            made()
            for path in (self.at("tree"), self.at("tree", "ledger"), self.at("tree", "deep", "ledger")):
                self.run_ledger("add-copy", "x", path, expect=2)
                self.assertIn("git working tree", self.said)
            with mock.patch.dict(os.environ, CONDUCTOR_HOME=self.at("tree", "deep", "conductor")):
                for args in (["add", "--plugin", "fuzz", "--kind", "fuzz.run"], ["update"], ["verify"], ["find"], ["copies"]):
                    self.run_ledger(*args, expect=2)
                    self.assertIn("git working tree", self.said)
                self.assertFalse(os.path.exists(self.at("tree", "deep", "conductor")))  # no config or lock either
            if os.path.isdir(self.at("tree", ".git")):
                os.rmdir(self.at("tree", ".git"))
        self.assertFalse(os.path.exists(self.at("tree", "ledger")))

    @unittest.skipIf(os.name == "nt", "making a link needs a right that Windows doesn't give")
    def test_a_link_into_a_git_working_tree_is_refused(self):
        os.makedirs(self.at("tree", ".git"))
        os.makedirs(self.at("tree", "inside"))
        os.symlink(self.at("tree", "inside"), self.at("link"))
        self.run_ledger("add-copy", "x", self.at("link", "ledger"), expect=2)
        self.assertIn("git working tree", self.said)

    def test_a_folder_that_became_a_repository_later_gets_nothing_more(self):
        self.drive()
        first = self.add(1)
        subprocess.run(["git", "init", "-q", self.at("drive")], check=True)
        second = self.add(2)
        self.assertIn("drive: not reached", self.said)
        self.assertIn("git working tree", self.said)
        self.assertEqual(set(self.own_entries(self.at("drive", "ledger")).versions), {first})
        self.assertEqual(set(self.own_entries().versions), {first, second})
        self.run_ledger("verify", expect=1)

    def test_a_cloud_session_is_told_that_nothing_lasts(self):
        with mock.patch.dict(os.environ, CLAUDE_CODE_REMOTE="1"):
            self.add(1)
        self.assertIn("gone when it ends", self.said)


class EvidenceTest(Case):
    def store(self, where="conductor"):
        return self.at(where, "ledger", "evidence")

    def kept(self, entry, where="conductor"):
        """{path: bytes} of what a copy holds of an entry's evidence."""
        folder = evidence.place(self.at(where, "ledger"), entry)
        out = {}
        for at, _, names in os.walk(folder):
            for n in names:
                with open(os.path.join(at, n), "rb") as f:
                    out[os.path.relpath(os.path.join(at, n), folder).replace(os.sep, "/")] = f.read()
        return out

    def with_evidence(self, *paths, expect=0):
        more = [x for p in paths for x in ("--evidence", p)]
        out = self.run_ledger("add", "--plugin", "redteam", "--kind", "redteam.run", "--repo", "a/b", "--commit", A, *more, expect=expect)
        return self.own_entries().get(out.strip()) if expect == 0 else None

    def test_a_red_teams_files_outlive_their_folder_in_every_copy(self):
        self.drive()
        folder = self.red_team_folder()
        name = self.open_pass("--evidence", folder)
        entry = self.own_entries().get(name)
        want = {"contract.md": b"# C1\r\n", "findings/inputs.json": b"[]", "repro/inputs-1/test_x.py": b"assert False\n", "verified.json": b"\x00\xff"}
        shutil.rmtree(folder)
        for where in ("conductor", "drive"):
            self.assertEqual(self.kept(entry, where), want)
        self.assertEqual({k: v["bytes"] for k, v in entry["evidence"]["files"].items()}, {k: len(v) for k, v in want.items()})
        self.assertEqual((entry["repo"], entry["commit"]), ("someone/thing", A))
        self.assertIn("evidence: 4 of 4 files", self.run_ledger("verify"))
        self.assertNotIn(folder, json.dumps(entry))  # it points at the copy, never at the scratch folder
        with open(self.at("conductor", "ledger", "LEDGER.md"), encoding="utf-8") as f:
            self.assertIn(f"4 files: {entry['evidence']['folder']}/", f.read())
        self.assertTrue(os.path.isdir(self.at("conductor", "ledger", *entry["evidence"]["folder"].split("/"))))
        self.assertEqual([n for n in os.listdir(self.store()) if n.startswith(".")], [])

    def test_several_files_and_folders_go_in_under_their_names(self):
        folder = self.red_team_folder()
        entry = self.with_evidence(os.path.join(folder, "repro"), os.path.join(folder, "contract.md"))
        self.assertEqual(sorted(self.kept(entry)), ["contract.md", "repro/inputs-1/test_x.py"])
        entry = self.with_evidence(os.path.join(folder, "contract.md"))
        self.assertEqual(sorted(self.kept(entry)), ["contract.md"])

    def test_the_same_pass_with_the_same_files_is_recorded_once(self):
        folder = self.red_team_folder()
        name = self.open_pass("--evidence", folder)
        self.assertEqual(self.open_pass("--evidence", folder), name)
        self.assertEqual(len(os.listdir(self.store())), 1)
        self.write("run/contract.md", "changed")
        self.assertNotEqual(self.open_pass("--evidence", folder), name)

    def refused(self, *paths, why):
        before = len(self.own_entries()) if os.path.isdir(self.at("conductor", "ledger", "entries")) else 0
        self.with_evidence(*paths, expect=2)
        self.assertIn("not recorded", self.said)
        self.assertIn(why, self.said)
        self.assertEqual(len(self.own_entries()), before)
        self.assertEqual(os.listdir(self.store()) if os.path.isdir(self.store()) else [], [])

    def test_what_cannot_be_kept_whole_is_refused_and_nothing_is_recorded(self):
        folder = self.red_team_folder()
        with mock.patch.dict(os.environ, CONDUCTOR_EVIDENCE_MB="0.00001"):
            self.refused(folder, why="over the limit")
        self.write("two/a", "x" * 60)
        self.write("two/b", "x" * 60)
        with mock.patch.dict(os.environ, CONDUCTOR_EVIDENCE_MB="0.0001"):  # each fits, and the two together don't
            self.refused(self.at("two"), why="over the limit")
        with mock.patch.dict(os.environ, CONDUCTOR_EVIDENCE_MB="0.00012"):
            self.assertEqual(len(self.kept(self.with_evidence(self.at("two")))), 2)
        shutil.rmtree(self.store())
        self.write("conductor/ledger/entries/" + self.writer() + ".jsonl", "")
        with mock.patch.object(evidence, "MOST_FILES", 4):  # just as many as allowed
            self.assertEqual(len(self.kept(self.with_evidence(folder))), 4)
        shutil.rmtree(self.store())
        self.write("conductor/ledger/entries/" + self.writer() + ".jsonl", "")
        with mock.patch.object(evidence, "MOST_FILES", 3):
            self.refused(folder, why="holds 4 files, over the limit of 3")
        self.refused(self.at("nowhere"), why="isn't there")
        os.mkdir(self.at("empty"))
        self.refused(self.at("empty"), why="no file")
        self.write("work/.git/HEAD", "x")
        self.write("work/a.py", "x")
        self.refused(self.at("work"), why="git checkout")
        self.refused(os.path.join(folder, "contract.md"), self.write("other/contract.md", "x"), why="same name")

    @unittest.skipIf(os.name == "nt", "Windows can't make these")
    def test_links_devices_and_awkward_names_are_refused(self):
        def made(make):
            shutil.rmtree(self.at("odd"), ignore_errors=True)
            self.write("odd/fine.txt", "x")
            make(self.at("odd"))
            return self.at("odd")
        self.refused(made(lambda d: os.symlink("/etc/hosts", os.path.join(d, "link"))), why="is a link")
        self.refused(made(lambda d: os.symlink(self.tmp, os.path.join(d, "link"))), why="is a link")
        self.refused(os.path.join(made(lambda d: os.symlink(self.red_team_folder(), os.path.join(d, "link"))), "link"), why="is a link")
        self.refused(made(lambda d: os.mkfifo(os.path.join(d, "pipe"))), why="not a file")
        for name in ("a:b", "a?", "nul.txt", "ends.", "back\\slash", "new\nline"):
            self.refused(made(lambda d, name=name: open(os.path.join(d, name), "w").close()), why="can't be kept on every system")

    def test_a_file_that_stops_being_readable_partway_is_refused(self):
        folder, real = self.red_team_folder(), open

        class Failing(io.BytesIO):
            def read(self, n=-1):
                if self.tell():
                    raise OSError(5, "Input/output error")
                return super().read(3)
        with mock.patch("builtins.open", lambda path, mode="r", *a, **k: Failing(b"# C1 and more") if str(path).endswith("run/contract.md")
                        or str(path).endswith("run\\contract.md") else real(path, mode, *a, **k)):
            self.refused(folder, why="Input/output error")

    @unittest.skipIf(os.name == "nt", "making a link needs a right that Windows doesn't give")
    def test_a_link_in_the_store_is_not_the_file(self):
        entry = self.with_evidence(self.red_team_folder())
        path = os.path.join(evidence.place(self.at("conductor", "ledger"), entry), "contract.md")
        os.rename(path, self.at("elsewhere.md"))
        os.symlink(self.at("elsewhere.md"), path)
        self.assertIn("contract.md: not a file", self.run_ledger("verify", expect=1))

    def test_files_taken_again_set_a_damaged_leftover_aside(self):
        root, folder = self.at("store"), self.red_team_folder()
        for damage in (None, b"broken"):
            taken = evidence.Taken(root, [folder])
            entry = {"id": "agentops:x", "evidence": taken.field("agentops:x")}
            if damage:
                with open(os.path.join(evidence.place(root, entry), "contract.md"), "wb") as f:
                    f.write(damage)
            taken.settle(entry)
            taken.drop()
            self.assertEqual(evidence.wrong(root, entry, deep=True), {})
        there = os.listdir(evidence.place(root, entry))
        [aside] = [n for n in there if n.startswith("contract.md.damaged-")]
        with open(os.path.join(evidence.place(root, entry), aside), "rb") as f:
            self.assertEqual(f.read(), b"broken")

    def test_names_that_some_system_cannot_hold(self):
        for rel in ("a.py", "M12 [ChR2]/day 1 (pilot).txt", "Rat\u00f3n_03", ".hidden", "console", "\u65e5\u672c"):
            self.assertIsNone(evidence.bad_name(rel), rel)
        for rel in ("", "/a", "a//b", "../a", "a/..", "./a", "a:b", "a/b.", "a ", "NUL", "con.txt", "x/Com1", "a\\b", "a\x00", "\U000ae20b",
                    "\ud800", "x" * 201, "a/" * 220 + "b", "a.damaged-0123456789ab", None, 3):
            self.assertIsNotNone(evidence.bad_name(rel), rel)

    def test_names_that_are_one_name_elsewhere_are_refused(self):
        for names in (("A.py", "a.py"), ("caf\u00e9.py", "cafe\u0301.py"), ("stra\u00dfe", "STRASSE")):
            with mock.patch.object(evidence.os, "walk", lambda top, names=names, **k: [(top, [], list(names))]), \
                    mock.patch.object(evidence.os, "lstat", lambda p: os.stat(self.tmp + "/names")):
                self.write("names", "x")
                with self.assertRaisesRegex(evidence.Refused, "same name"):
                    evidence.survey([self.tmp])
        walked = [(self.tmp, ["A"], ["a"]), (os.path.join(self.tmp, "A"), [], ["b"])]
        with mock.patch.object(evidence.os, "walk", lambda top, **k: walked), mock.patch.object(evidence.os, "lstat", lambda p: os.stat(self.tmp + "/names")):
            with self.assertRaisesRegex(evidence.Refused, "a folder has the same name"):
                evidence.survey([self.tmp])

    def test_evidence_says_which_code_its_tests_run_on(self):
        for args in (["--repo", "a/b"], ["--commit", A]):
            self.run_ledger("add", "--plugin", "redteam", "--kind", "redteam.run", *args, "--evidence", self.red_team_folder(), expect=2)
            self.assertIn("needs --repo and --commit", self.said)

    def test_a_file_lost_cut_or_changed_in_one_copy_is_named_and_restored(self):
        self.drive()
        entry = self.with_evidence(self.red_team_folder())
        want, folder = self.kept(entry), evidence.place(self.at("drive", "ledger"), entry)
        os.remove(os.path.join(folder, "contract.md"))
        with open(os.path.join(folder, "verified.json"), "wb") as f:
            f.write(b"\x00")
        with open(os.path.join(folder, "repro", "inputs-1", "test_x.py"), "wb") as f:
            f.write(b"assert True!\n"[:14].ljust(13, b" "))  # as long as it was
        told = self.run_ledger("verify", expect=1)
        for part in ("contract.md: missing", "verified.json: 1 bytes, not 2", "test_x.py: changed", "evidence: 1 of 4 files"):
            self.assertIn(part, told)
        self.run_ledger("update")  # what can be seen without reading every file
        told = self.run_ledger("verify", expect=1)
        self.assertIn("evidence: 3 of 4 files", told)
        self.assertIn("test_x.py: changed", told)
        self.assertIn("1 evidence files copied in", self.run_ledger("update", "--deep"))
        self.run_ledger("verify")
        got = self.kept(entry, "drive")
        self.assertEqual({k: v for k, v in got.items() if ".damaged-" not in k}, want)
        self.assertEqual(sorted(re.sub(r"-[0-9a-f]{12}$", "", k) for k in got if ".damaged-" in k),
                         ["repro/inputs-1/test_x.py.damaged", "verified.json.damaged"])  # nothing is thrown away

    def test_this_computers_files_come_back_from_the_drive(self):
        self.drive()
        entry = self.with_evidence(self.red_team_folder())
        want = self.kept(entry)
        shutil.rmtree(self.at("conductor", "ledger"))
        self.run_ledger("update")
        self.assertEqual(self.kept(entry), want)
        self.run_ledger("verify")

    def test_a_file_that_no_copy_has_any_more_is_never_called_level(self):
        self.drive()
        entry = self.with_evidence(self.red_team_folder())
        for where in ("conductor", "drive"):
            os.remove(os.path.join(evidence.place(self.at(where, "ledger"), entry), "contract.md"))
        self.run_ledger("update", expect=1)
        self.assertIn("contract.md: missing", self.said)
        self.run_ledger("verify", expect=1)

    def test_a_bad_file_is_never_copied_from_one_copy_to_another(self):
        self.drive()
        entry = self.with_evidence(self.red_team_folder())
        with open(os.path.join(evidence.place(self.at("conductor", "ledger"), entry), "contract.md"), "wb") as f:
            f.write(b"# C2\r\n")
        os.remove(os.path.join(evidence.place(self.at("drive", "ledger"), entry), "contract.md"))
        self.run_ledger("update", expect=1)
        self.assertNotIn("contract.md", self.kept(entry, "drive"))

    def test_a_full_drive_gets_the_entry_and_the_files_later(self):
        self.drive()
        real = evidence.copy

        def full(source, target, *args, **kwargs):
            if "drive" in target:
                raise OSError(28, "No space left on device")
            return real(source, target, *args, **kwargs)
        with mock.patch.object(evidence, "copy", full):
            entry = self.with_evidence(self.red_team_folder())
        self.assertIn("No space left", self.said)
        self.assertIn(entry["id"], self.own_entries(self.at("drive", "ledger")))
        self.run_ledger("verify", expect=1)
        self.run_ledger("update")
        self.run_ledger("verify")

    def test_an_entry_never_says_it_keeps_what_is_not_there(self):
        """The files go in before the entry's line does: a command killed between the two leaves files without an entry."""
        self.add(1)
        with mock.patch.object(copies.FolderCopy, "add", mock.Mock(side_effect=OSError(5, "killed"))):
            self.with_evidence(self.red_team_folder(), expect=2)
        self.run_ledger("verify")
        self.assertEqual(os.listdir(self.store()), [])
        self.write("conductor/ledger/evidence/left-behind/report.md", "x")  # as a kill leaves it
        self.assertIn("no entry names the files in evidence/left-behind", self.run_ledger("verify"))
        shutil.rmtree(self.at("conductor", "ledger", "evidence", "left-behind"))
        with mock.patch.object(evidence.Taken, "settle", mock.Mock(side_effect=OSError(5, "killed"))):
            self.with_evidence(self.red_team_folder(), expect=2)
        self.assertEqual(len(self.own_entries()), 1)
        self.run_ledger("verify")

    def test_a_comparisons_files_are_imported_on_the_computer_that_ran_it(self):
        self.registry()
        run = {"architect": "0.1.1", "run": "2026-01-02-1", "other": "x/y", "differences": []}
        there = "agentops:" + self.event("compare.run", run, session="s-elsewhere")
        here = "agentops:" + self.event("compare.run", run, session="s-here")
        plain = "agentops:" + self.event("fuzz.run", {"bugs": 1}, session="s-here")
        self.write(".claude/architect/comparisons/2026-01-02-1/comparison.md", "ours is slower")
        self.write(".claude/projects/some-project/s-here.jsonl", "{}\n")
        self.run_ledger("update")
        got = self.own_entries()
        self.assertEqual(self.kept(got.get(here)), {"comparison.md": b"ours is slower"})
        self.assertIn("isn't copied here", got.get(there)["evidence"]["none"])  # another computer's run of the same name
        self.assertIn("names no folder", got.get(plain)["evidence"]["none"])
        self.write(".claude/architect/comparisons/2026-01-02-1/comparison.md", "changed since")
        self.assertIn("this computer: 0 added", self.run_ledger("update"))
        self.run_ledger("verify")

    def test_a_runs_named_folder_is_imported_and_stays_when_its_repository_is_found(self):
        self.registry()
        folder = self.red_team_folder()
        event = "agentops:" + self.event("redteam.run", {"evidence": folder}, session="s-9")
        repo, transcript = self.at("work"), self.write(".claude/projects/p/s-9.jsonl", json.dumps({
            "type": "user", "timestamp": "2026-01-02T03:04:05.000Z", "sessionId": "s-9", "message": {"role": "user", "content": "hello"}}) + "\n")
        with mock.patch.dict(os.environ, CONDUCTOR_EVIDENCE_MB="0.00001"):
            self.run_ledger("update", expect=1)
            self.assertIn("aren't kept", self.said)
        self.run_ledger("update")
        self.assertEqual(len(self.kept(self.own_entries().get(event))), 4)
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(["git", "-C", repo, "remote", "add", "origin", "https://github.com/someone/thing"], check=True)
        self.agentops("trace", "--transcript", transcript, "--session", "s-9", "--cwd", repo)
        self.run_ledger("update")
        got = self.own_entries().get(event)
        self.assertEqual((got["repo"], len(self.kept(got))), ("someone/thing", 4))
        self.run_ledger("verify")

    def test_findings_never_point_at_the_folder_that_will_be_gone(self):
        folder = self.red_team_folder()
        found = [dict(VERIFIED[0], repro=os.path.join(folder, "repro", "inputs-1", "test_x.py"), run=f"python {folder}/repro/inputs-1/test_x.py"),
                 dict(VERIFIED[1], repro="/somewhere/else/test_y.py")]
        name = self.open_pass("--evidence", folder, findings=found)
        kept = self.own_entries().get(name)
        self.assertEqual(kept["findings"][0]["repro"], "repro/inputs-1/test_x.py")
        self.assertIn(kept["findings"][0]["repro"], kept["evidence"]["files"])
        self.assertEqual(kept["findings"][0]["run"], "python repro/inputs-1/test_x.py")
        self.assertNotIn("repro", kept["findings"][1])

    def test_a_runs_folder_that_hangs_keeps_nobody_from_recording(self):
        self.registry()
        self.event("redteam.run", {"evidence": self.red_team_folder()}, session="s-9")
        self.write(".claude/projects/p/s-9.jsonl", "{}\n")
        done, hung, real, script = threading.Event(), [], evidence.survey, os.path.join(HERE, "ledger.py")
        self.addCleanup(done.set)

        def hang(given):  # while the folder doesn't answer, another session records
            if not hung:
                hung.append(subprocess.run([sys.executable, script, "add", "--plugin", "fuzz", "--kind", "fuzz.run", "--offline"], text=True,
                                           capture_output=True, env=dict(os.environ, CONDUCTOR_LOCK_WAIT="0.5", CLAUDE_CONFIG_DIR=self.at("none"))))
                done.wait(60)
            return real(given)
        with mock.patch.object(evidence, "survey", hang), mock.patch.dict(os.environ, CONDUCTOR_FOLDER_WAIT="2"):
            self.run_ledger("update", expect=1)
        self.assertIn("didn't answer", self.said)
        self.assertEqual(hung[0].returncode, 0, hung[0].stderr)
        done.set()
        self.threads_end()

    def test_a_path_is_known_with_either_separator(self):
        folder = self.red_team_folder()
        for said in (folder, folder.replace("/", "\\"), os.path.dirname(folder) + "\\" + os.path.basename(folder)):
            told = ledger.without_folder({"title": f"{said}/findings\\inputs.json; {said}-2/x; {said}"}, [folder])
            self.assertEqual(told, {"title": f"findings/inputs.json; {said}-2/x; ."}, said)

    def test_several_things_given_are_named_as_they_are_kept(self):
        folder = self.red_team_folder()
        found = [dict(VERIFIED[0], repro="~/elsewhere/test_z.py", title=f"see {folder}/findings/inputs.json and {folder}/contract.md, not {folder}")]
        name = self.open_pass("--evidence", os.path.join(folder, "findings"), "--evidence", os.path.join(folder, "contract.md"), findings=found)
        kept = self.own_entries().get(name)
        self.assertEqual(kept["findings"][0]["title"], f"see findings/inputs.json and contract.md, not {folder}")
        self.assertNotIn("repro", kept["findings"][0])
        self.assertEqual(sorted(kept["evidence"]["files"]), ["contract.md", "findings/inputs.json"])

    def test_one_run_whose_files_cannot_be_kept_does_not_stop_the_next(self):
        self.registry()
        self.write("bad/.git/HEAD", "x")
        ids = ["agentops:" + self.event("redteam.run", {"evidence": folder}, session="s-9") for folder in (self.at("bad"), self.red_team_folder())]
        self.write(".claude/projects/p/s-9.jsonl", "{}\n")
        self.run_ledger("update", expect=1)
        self.assertIn(ids[0] + ": its run's files aren't kept", self.said)
        self.assertEqual([len(evidence.files_of(self.own_entries().get(i))) for i in ids], [0, 4])

    def test_only_a_whole_path_names_a_runs_folder(self):
        for kind, data, want in (("x", {"evidence": "/a/b"}, "/a/b"), ("x", {"folder": "~/a"}, "~/a"), ("x", {"kept": "C:\\a"}, "C:\\a"), ("x", {"evidence": "a/b"}, None),
                                 ("x", {"evidence": 3}, None), ("compare.run", {"run": "2026-01-02-1"}, "architect's comparison 2026-01-02-1"),
                                 ("compare.run", {"run": "../x"}, None), ("review.retro", {"run": "2026-01-02-1"}, None)):
            self.assertEqual(importer.run_folder(kind, data), want, data)

    def test_comparisons_kept_elsewhere_are_found_there(self):
        self.registry()
        event = "agentops:" + self.event("compare.run", {"run": "2026-01-02-1", "differences": []}, session="s-here")
        self.write(".claude/projects/p/s-here.jsonl", "{}\n")
        self.write("elsewhere/2026-01-02-1/a.md", "x")
        with mock.patch.dict(os.environ, ARCHITECT_COMPARISONS=self.at("elsewhere")):
            self.run_ledger("update")
        self.assertEqual(self.kept(self.own_entries().get(event)), {"a.md": b"x"})

    def test_files_stay_when_nobody_can_say_whether_their_entry_was_written(self):
        self.add(1)
        with mock.patch.object(copies.FolderCopy, "add", mock.Mock(side_effect=OSError(5, "a bad disk"))), \
                mock.patch.object(copies.FolderCopy, "wrote", lambda c, e: None):
            self.with_evidence(self.red_team_folder(), expect=2)
        self.assertEqual(len(os.listdir(self.store())), 1)

    def test_a_copy_that_cannot_be_read_back_does_not_say_that_nothing_was_written(self):
        self.add(1)
        with copies.locked():
            own = copies.copies(copies.config())[0]
        entry = made_up(1)
        self.assertIs(own.wrote(entry), False)
        own.add([entry])
        self.assertIs(own.wrote(entry), True)
        with mock.patch.object(copies.FolderCopy, "read", mock.Mock(side_effect=OSError(5, "a bad disk"))):
            self.assertIsNone(own.wrote(entry))

    def test_undoing_takes_away_only_a_place_that_was_new(self):
        root, folder = self.at("store"), self.red_team_folder()
        for there_before in (False, True):
            taken = evidence.Taken(root, [folder])
            entry = {"id": "agentops:x", "evidence": taken.field("agentops:x")}
            taken.settle(entry)
            if there_before:
                taken.drop(undo=True)
                self.assertEqual(evidence.wrong(root, entry, deep=True), {})
            else:
                taken.drop()

    def test_files_are_known_again_beside_a_damaged_version_of_one(self):
        root = self.at("store")
        taken = evidence.Taken(root, [self.red_team_folder()])
        entry = {"id": "agentops:x", "evidence": taken.field("agentops:x")}
        taken.settle(entry)
        self.assertEqual(evidence.left_behind(root, entry), entry["evidence"])
        self.write(os.path.relpath(evidence.place(root, entry), self.tmp).replace(os.sep, "/") + "/contract.md.damaged-0123456789ab", "old")
        self.assertEqual(evidence.left_behind(root, entry), entry["evidence"])
        self.assertIsNone(evidence.left_behind(root, {"id": "agentops:y"}))
        os.remove(os.path.join(evidence.place(root, entry), "contract.md"))
        self.assertIsNone(evidence.left_behind(root, entry))  # not the whole list: it can't be the entry's

    def test_verify_is_not_content_while_files_have_lost_their_line(self):
        self.registry()
        self.event("redteam.run", {"evidence": self.red_team_folder()}, session="s-9")
        self.write(".claude/projects/p/s-9.jsonl", "{}\n")
        self.run_ledger("update")
        folder = self.at("conductor", "ledger", "entries")
        [name] = os.listdir(folder)
        with open(os.path.join(folder, name), "rb") as f:
            lines = f.read().splitlines(True)
        self.assertIn(b'"files":{', lines[-1])
        with open(os.path.join(folder, name), "wb") as f:  # the last line is gone whole: nothing else shows it
            f.writelines(lines[:-1])
        shutil.rmtree(self.at("run"))
        self.assertIn("LACKS the line that names the files", self.run_ledger("verify", expect=1))
        render.write(self.own_entries(), self.at("conductor", "ledger"))  # and with nothing else to say no
        told = self.run_ledger("verify", expect=1)
        self.assertIn("LACKS the line that names the files", told)
        self.assertNotIn("doesn't say", told)
        self.run_ledger("update")
        self.run_ledger("verify")

    def test_a_correction_points_to_the_entry_that_keeps_the_files(self):
        name = self.open_pass("--evidence", self.red_team_folder())
        fixed = self.run_ledger("correct", name, "--set-file", self.write("fixed.json", '{"area": "x"}'), "--note", "n").strip()
        self.assertEqual(self.own_entries().get(fixed)["evidence"], {"none": f"see the entry it corrects, {name}"})
        self.run_ledger("verify")

    def test_a_list_of_files_that_leads_elsewhere_is_not_followed(self):
        self.write("secret.txt", "x")
        sha = evidence.digest_of(self.at("secret.txt"))
        entry = made_up(1, evidence={"files": {rel: {"sha256": sha, "bytes": 1} for rel in ("../../../secret.txt", "/etc/hosts", "a//b", "C:/x")}})
        self.write("conductor/ledger/entries/w-x.jsonl", en.line_of(entry) + "\n")
        self.assertEqual(evidence.files_of(entry), {})
        self.run_ledger("update", expect=1)
        self.assertIn("not a file the ledger can keep", self.run_ledger("verify", expect=1))


class PrStandardsLogTest(Case):
    def test_holds_written_by_the_real_hook(self):
        self.write("names.txt", "Quill Feather => the lab\n")
        for title in ("From Quillfeather", "Fine"):
            event = {"session_id": "s-1", "cwd": self.tmp, "tool_name": "Bash", "tool_input": {
                "command": f"gh pr create --draft --title '{title}' --body 'x'"}}
            r = subprocess.run([sys.executable, PR_CHECK], input=json.dumps(event), capture_output=True, text=True, env=dict(os.environ))
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("this computer: 1 added", self.run_ledger("update"))
        [e] = self.own_entries().entries()
        self.assertEqual((e["plugin"], e["kind"], e["area"], e["session"], e["writer"]), ("pr-standards", "hold", "a private name", "s-1", self.writer()))
        self.assertLess(abs((en.now() - en.read_stamp(e["at"])).total_seconds()), 120)
        self.assertIn("this computer: 0 added", self.run_ledger("update"))

    @unittest.skipUnless(hasattr(time, "tzset"), "Windows takes its time zone from the system")
    def test_a_hold_is_logged_in_this_computers_time(self):
        self.write("log", "2026-01-02T22:04:05 s-1: held for a private name\n")
        with mock.patch.dict(os.environ, TZ="EST5EDT"):
            time.tzset()
            [e] = importer.log_entries(self.at("log"), "w")
        time.tzset()
        self.assertEqual(e["at"], "2026-01-03T03:04:05.000000Z")

    def test_the_same_line_twice_is_two_holds_and_other_lines_are_none(self):
        self.write("log", "2026-01-02T03:04:05 s-1: held for a private name\n" * 2 + "2026-01-02T03:04:05 after: x/y: passes\nnonsense\n"
                   "2026-01-02T03:04:06 s-1-other-repo-a/b: held a pull request to a/b from a session in someone/thing\n"
                   "2026-99-02T03:04:05 s-1: held for a private name\n")
        found = importer.log_entries(self.at("log"), "w")
        self.assertEqual([(e["area"], e.get("repo")) for e in found],
                         [("a private name", None)] * 2 + [("another repository", "someone/thing")])
        self.assertEqual(len({e["id"] for e in found}), 3)
        self.assertEqual(importer.log_entries(self.at("no such log"), "w"), [])
        os.makedirs(self.at("pr-standards", "hook.log"))  # there, and not a file that can be read
        self.run_ledger("update", expect=1)
        self.assertIn("log can't be read", self.said)


class PassTest(Case):
    def test_a_pass_from_opening_to_covered(self):
        self.assertIn("no pass is on record", self.check(A, 1))
        name = self.open_pass("--cost", "12.5", "--area", "the grade")
        self.assertIn("never completed", self.check(A, 1))
        self.run_ledger("pass-complete", name, *DONE, "--after", "18/18")
        for commit in (C, C.upper()):
            self.assertIn("covered: pass " + name, self.check(commit, 0))
        for commit in (A, B):  # attacked, and a fix: with no --base, nothing says that their files are the final ones
            self.assertIn("covers that commit alone", self.check(commit, 1))
        self.assertIn(f"not {D[:12]}", self.check(D, 1))
        self.check(A, 1, pr="8")
        self.check(A, 1, repo="someone/other")
        self.check(C, 0, repo="Someone/Thing", pr="https://github.com/someone/thing/pull/7")
        done = self.own_entries().entries()[-1]
        self.assertEqual((done["follow_up"], done["planted"]["after"]), (["inputs-1"], {"caught": 18, "planted": 18}))
        opened = self.own_entries().get(name)
        self.assertEqual(opened["counts"], {"attackers": 2, "findings": 3, "confirmed": 2, "rejected": 1, "confirmed S2": 1, "confirmed S4": 1})

    def test_recording_the_same_thing_twice_records_it_once(self):
        name = self.open_pass()
        self.assertEqual(self.open_pass(), name)
        done = self.run_ledger("pass-complete", name, *DONE)
        self.assertEqual(self.run_ledger("pass-complete", name, *DONE), done)
        self.assertEqual(len(self.own_entries()), 2)
        self.run_ledger("pass-complete", name, "--final", D, *DONE[2:], expect=2)
        self.assertIn("completed already", self.said)
        self.run_ledger("correct", name, "--void", "--note", "x")
        self.assertNotEqual(self.open_pass(), name)  # what was voided isn't on record any more

    def test_a_finding_the_owner_has_to_settle_needs_a_severity(self):
        for verdict in ("needs-human", "confirmed"):
            path = self.write("verified.json", json.dumps([{"id": "x-1", "verdict": verdict, "severity": None}]))
            self.run_ledger("pass-open", "--repo", "a/b", "--pr", "1", "--commit", A, "--size", "small", "--attacker", "inputs",
                            "--findings", path, expect=2)
            self.assertIn("x-1: its severity", self.said)

    def test_a_pass_is_not_completed_while_something_serious_is_open(self):
        name = self.open_pass()
        self.run_ledger("pass-complete", name, "--final", C, "--first", "14/18", "--fresh", "9/10", expect=2)
        self.assertIn("contract-1 (S2, confirmed) has no fix", self.said)
        self.run_ledger("pass-complete", name, *DONE, "--fix", "inputs-2=" + B, expect=2)
        self.assertIn("inputs-2, which isn't a confirmed finding", self.said)
        waiting = [{"id": "lifecycle-1", "verdict": "needs-human", "severity": "S1"}]
        name = self.open_pass(findings=waiting, commit=D)
        self.run_ledger("pass-complete", name, "--final", D, "--first", "9/9", "--fresh", "9/10", expect=2)
        self.assertIn("still waits for the owner", self.said)
        settled = self.write("settled.json", json.dumps({"findings": [dict(waiting[0], verdict="rejected")]}))
        self.run_ledger("correct", name, "--set-file", settled, "--note", "the owner: it is meant to")
        self.run_ledger("pass-complete", name, "--final", D, "--first", "9/9", "--fresh", "9/10")
        self.check(D, 0)

    def test_check_can_tell_again_once_a_cut_line_costs_nothing(self):
        name = self.open_pass()
        self.run_ledger("pass-complete", name, *DONE)
        path = self.at("conductor", "ledger", "entries", "w-cut.jsonl")
        line = en.line_of(self.own_entries().get(name))
        self.write("conductor/ledger/entries/w-cut.jsonl", line[:120])  # its entry is here, whole, in the other file
        self.check(C, 0)
        self.write("conductor/ledger/entries/w-cut.jsonl", line[:12])  # whose it was can't be told
        self.assertIn("can't tell", self.check(C, 2))
        self.check(D, 1)
        [cut] = re.findall(r"\[([0-9a-f]{16})\]", self.run_ledger("verify", expect=1))
        self.run_ledger("accept-damage", cut, "--note", "a write that was cut off")
        self.check(C, 0)
        self.assertTrue(os.path.exists(path))

    def test_a_pass_is_completed_by_either_id_once_its_opening_was_corrected(self):
        name = self.open_pass()
        again = self.run_ledger("correct", name, "--set-file", self.write("c.json", '{"area": "x"}'), "--note", "n").strip()
        done = self.run_ledger("pass-complete", again, *DONE).strip()
        self.assertEqual(self.own_entries().get(done)["pass"], name)
        self.assertEqual(self.run_ledger("pass-complete", name, *DONE).strip(), done)
        self.check(C, 0)
        self.assertNotIn("never completed", self.check(D, 1))

    def test_a_corrected_completion_is_held_to_the_same_rules(self):
        name = self.open_pass()
        done = self.run_ledger("pass-complete", name, *DONE).strip()
        self.assertEqual(self.own_entries().get(done)["follow_up"], ["inputs-1"])
        fixes = [{"finding": "contract-1", "commit": B}, {"finding": "inputs-1", "commit": D}]
        self.run_ledger("correct", done, "--set-file", self.write("c.json", '{"fixes": []}'), "--note", "n", expect=2)
        self.assertIn("contract-1 (S2, confirmed) has no fix", self.said)
        again = self.run_ledger("correct", done, "--set-file", self.write("c.json", json.dumps({"fixes": fixes})), "--note", "n").strip()
        self.assertNotIn("follow_up", self.own_entries().get(again))
        self.check(C, 0)

    def test_what_a_correction_keeps_and_what_it_may_not_change(self):
        first = self.add(1, "--area", "the copy step", "--cost", "$2.50", "--verdict", "fine")
        was = self.own_entries().get(first)
        self.assertEqual([was[k] for k in ("area", "cost_usd", "verdict", "counts", "repo", "kind", "plugin")],
                         ["the copy step", 2.5, "fine", {"bugs": 1}, "a/b", "fuzz.run", "fuzz"])
        for change in ('{"id": "x"}', '{"kind": "x"}', '{"sum": "x"}', '{"void": true}', '{"evidence": {}}', "[]", "{}", '{"repo": "x"}'):
            self.run_ledger("correct", first, "--set-file", self.write("c.json", change), "--note", "n", expect=2)
        self.run_ledger("correct", first, "--note", "n", expect=2)
        self.run_ledger("correct", "nobody", "--void", "--note", "n", expect=2)
        change = self.write("c.json", '{"counts": {"bugs": 2}, "at": "2026-01-02T03:04:05Z"}')
        second = self.run_ledger("correct", first, "--set-file", change, "--note", "it was two").strip()
        now = self.own_entries().get(second)
        self.assertEqual([now[k] for k in ("area", "cost_usd", "counts", "note", "corrects", "at")],
                         ["the copy step", 2.5, {"bugs": 2}, "it was two", first, "2026-01-02T03:04:05Z"])
        self.assertGreater(now["recorded"], was["at"])
        self.run_ledger("correct", first, "--set-file", change, "--note", "n", expect=2)
        self.assertIn("no longer stands", self.said)
        self.assertIn(f"[corrected by {second}]", self.run_ledger("find", "--repo", "a/b"))

    def test_what_add_records(self):
        entry = self.run_ledger("add", "--plugin", "redteam", "--kind", "redteam.run", "--repo", "a/b", "--pr", "a/b#7", "--commit", A.upper(), "--file", "x.py",
                                "--file", "y.py", "--count", "findings=3", "--count", "share=0.5", "--severity", "S2", "--note", "n", "--data-file",
                                self.write("d.json", '{"more": [1]}')).strip()
        got = self.own_entries().get(entry)
        self.assertEqual([got.get(k) for k in ("pr", "commit", "files", "counts", "severity", "note", "data", "evidence")],
                         [7, A, ["x.py", "y.py"], {"findings": 3, "share": 0.5}, "S2", "n", {"more": [1]}, {"none": "none was given"}])

    def test_both_scores_are_needed_and_have_to_add_up(self):
        name = self.open_pass()
        for scores in (["--first", "14/18"], ["--first", "19/18", "--fresh", "9/10"], ["--first", "0/0", "--fresh", "9/10"],
                       ["--first", "14", "--fresh", "9/10"]):
            with contextlib.redirect_stderr(io.StringIO()):
                try:
                    code = ledger.main(["pass-complete", name, *DONE[:4], *scores])
                except SystemExit as e:
                    code = e.code
            self.assertEqual(code, 2, scores)
        self.assertEqual(len(self.own_entries()), 1)

    def test_a_pass_that_was_voided_or_corrected_covers_nothing_it_no_longer_says(self):
        name = self.open_pass()
        done = self.run_ledger("pass-complete", name, *DONE).strip()
        fixed = self.write("fixed.json", json.dumps({"commit": D}))
        self.run_ledger("correct", done, "--set-file", fixed, "--note", "the final commit was mistyped")
        self.check(D, 0)
        self.assertIn("corrected by a later one", self.check(C, 1))
        redone = next(e["id"] for e in self.own_entries().entries() if e.get("corrects") == done)
        void = self.run_ledger("correct", redone, "--void", "--note", "it was right the first time").strip()
        self.assertIn(f"{done}, which it replaced, stands again", self.said)
        self.check(C, 0)
        self.assertIn("completed entry was voided: it was right the first time", self.check(D, 1))
        self.run_ledger("correct", void, "--void", "--note", "no, it was mistyped")
        self.check(D, 0)
        for target in (done, name):  # the first of a line takes all of it away, however often it was replaced
            void = self.run_ledger("correct", target, "--void", "--note", "it was another branch").strip()
            for commit in (A, B, C, D):
                self.check(commit, 1)
            self.run_ledger("correct", target, "--void", "--note", "again", expect=2)
            self.assertIn("void already", self.said)
            self.run_ledger("correct", void, "--void", "--note", "no, it was right")
            self.check(D, 0)

    def test_voiding_a_mistaken_correction_of_an_opening_brings_the_pass_back(self):
        name = self.open_pass()
        self.run_ledger("pass-complete", name, *DONE)
        wrong = self.write("wrong.json", json.dumps({"commit": D}))
        mistake = self.run_ledger("correct", name, "--set-file", wrong, "--note", "x").strip()
        self.check(C, 1)
        self.run_ledger("correct", mistake, "--void", "--note", "it was right")
        self.check(C, 0)

    def test_a_finding_found_real_after_all_uncovers_the_pass(self):
        name = self.open_pass()
        self.run_ledger("pass-complete", name, *DONE)
        self.check(C, 0)
        real = self.write("real.json", json.dumps({"findings": VERIFIED[:2] + [dict(VERIFIED[2], verdict="confirmed", severity="S1")]}))
        self.run_ledger("correct", name, "--set-file", real, "--note", "it does happen")
        self.assertIn("inputs-2 (S1, confirmed) has no fix", self.check(C, 1))

    def test_a_completed_entry_that_does_not_hold_together_covers_nothing(self):
        name = self.open_pass()
        self.run_ledger("pass-complete", name, *DONE)
        good = self.own_entries()
        opening, done = good.entries()
        self.assertTrue(passes.check(good, "someone/thing", 7, C)[0])
        others = {"id": "x1", "note": "second"}
        again = dict(opening, id="x0", corrects=name)
        cases = {
            "no opening here": [done],
            "opened for another": [opening, dict(done, attacked=D)],
            "two versions of the completion": [opening, done, dict(done, note="x")],
            "two versions of the opening": [opening, dict(opening, note="x"), done],
            "two versions of the opening's correction": [opening, again, dict(again, note="x"), done],
            "corrected twice, the older otherwise": [opening, done, dict(again, commit=D), dict(again, id="x1")],
            "completed for another pull request": [dict(opening, pr=8), done],
            "no scores": [opening, dict(done, planted=None)],
            "no fix": [opening, dict(done, fixes=None)],
            "fixes that are not a list": [opening, dict(done, fixes="contract-1")],
            "a fix with half a commit": [opening, dict(done, fixes=[{"finding": "contract-1", "commit": B[:7]}])],
            "names a pass that is not one": [opening, dict(done, **{"pass": done["id"]})],
            "names no pass": [opening, dict(done, **{"pass": None})],
            "opened again, otherwise": [opening, done, dict(opening, **others, corrects=name, commit=D)],
            "never opened": [dict(opening, kind="note"), done],
            "an opening with no attackers": [dict(opening, attackers=None), done],
        }
        for what, held in cases.items():
            covered, why = passes.check(en.Ledger([en.sealed(e) for e in held]), "someone/thing", 7, C)
            self.assertFalse(covered, what)
            self.assertTrue(why and all(why), what)

    def test_check_on_a_computer_with_no_ledger_makes_none(self):
        self.assertIn("no pass is on record", self.check(A, 1))
        self.assertFalse(os.path.exists(self.at("conductor")))

    def test_check_says_it_cannot_tell(self):
        for args in (["--repo", "nonsense", "--pr", "7", "--commit", A], ["--repo", "a/b", "--pr", "x", "--commit", A],
                     ["--repo", "a/b", "--pr", "0", "--commit", A], ["--repo", "a/b", "--pr", "7", "--commit", "abc1234"],
                     ["--repo", "a/b", "--pr", "https://github.com/c/d/pull/7", "--commit", A]):
            self.run_ledger("check", *args, expect=2)

    def test_repository_and_commit_come_from_the_folder(self):
        self.open_pass()
        repo = self.at("work")
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        head = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        name = self.open_pass(findings=[], commit=head)
        self.run_ledger("pass-complete", name, "--final", head, "--first", "10/10", "--fresh", "10/10")
        was = os.getcwd()
        self.addCleanup(os.chdir, was)
        os.chdir(repo)
        for url in ("https://github.com/someone/thing.git", "http://local_proxy@127.0.0.1:4321/git/someone/thing"):
            subprocess.run(["git", "remote", "remove", "origin"], capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", url], check=True)
            for commit in ("HEAD", head[:8], head):
                self.run_ledger("check", "--pr", "7", "--commit", commit)
        subprocess.run(["git", "remote", "remove", "origin"], check=True)
        self.run_ledger("check", "--pr", "7", "--commit", "HEAD", expect=2)
        os.chdir(was)

    def test_a_findings_file_with_no_list_is_not_an_attack_that_found_nothing(self):
        for text in ('{"finding": []}', '"x"', "{", "null"):
            path = self.write("bad.json", text)
            self.run_ledger("pass-open", "--repo", "a/b", "--pr", "1", "--commit", A, "--size", "small", "--attacker", "inputs",
                            "--findings", path, expect=2)
        self.run_ledger("add", "--plugin", "conductor", "--kind", passes.COMPLETED, expect=2)


class FindTest(Case):
    def setUp(self):
        super().setUp()
        rows = [
            made_up(1, plugin="redteam", kind="redteam.finding", repo="a/b", pr=1, files=["src/copy.py"], at="2026-03-01T02:00:00Z"),
            made_up(2, plugin="mutation", kind="mutation.run", repo="a/b", pr=2, files=["src/copy.py", "x.py"], at="2026-03-01T12:00:00Z"),
            made_up(3, repo="a/c", pr=1, files=["lib/src/copy.py"], at="2026-03-02T00:00:00Z"),
            made_up(4, corrects=made_up(3)["id"], void=True, plugin="conductor", kind="correction", at="2026-03-03T00:00:00Z"),
        ]
        self.write("conductor/ledger/entries/w-x.jsonl", "".join(en.line_of(r) + "\n" for r in rows))

    def found(self, *args):
        return [int(json.loads(line)["id"][-4:-2]) for line in self.run_ledger("find", "--json", *args).splitlines()]

    def test_each_question(self):
        self.assertEqual(self.found(), [1, 2, 3, 4])
        self.assertEqual(self.found("--repo", "A/B"), [1, 2])
        self.assertEqual(self.found("--pr", "1"), [1, 3])
        self.assertEqual(self.found("--pr", "https://github.com/a/c/pull/1"), [3])
        self.assertEqual(self.found("--plugin", "redteam", "--plugin", "mutation"), [1, 2])
        self.assertEqual(self.found("--kind", "fuzz.run"), [3])
        self.assertEqual(self.found("--file", "copy.py"), [1, 2, 3])
        self.assertEqual(self.found("--file", "src/copy.py"), [1, 2, 3])
        self.assertEqual(self.found("--file", "./x.py"), [2])
        self.assertEqual(self.found("--file", "src/"), [1, 2, 3])
        self.assertEqual(self.found("--file", "opy.py"), [])
        self.assertEqual(self.found("--since", "2026-03-01", "--until", "2026-03-01", "--utc"), [1, 2])
        self.assertEqual(self.found("--since", "2026-03-02", "--utc"), [3, 4])
        self.assertEqual(self.found("--repo", "no/such"), [])
        self.run_ledger("find", "--since", "tomorrow", expect=2)
        text = self.run_ledger("find", "--repo", "a/c", "--utc")
        self.assertIn("2026-03-02 00:00", text)
        self.assertIn("[void: ", text)

    @unittest.skipUnless(hasattr(time, "tzset"), "Windows takes its time zone from the system")
    def test_a_day_is_this_computers_own(self):
        with mock.patch.dict(os.environ, TZ="EST5EDT"):
            time.tzset()
            self.assertEqual(self.found("--since", "2026-02-28", "--until", "2026-02-28"), [1])  # 9 PM on the 28th there
            self.assertEqual(self.found("--since", "2026-03-01", "--until", "2026-03-01"), [2, 3])
        time.tzset()


class FilesTest(Case):
    def ledger(self, n, **fields):
        t = dt.datetime(2025, 11, 1, tzinfo=dt.timezone.utc)
        return en.Ledger(en.sealed(dict({"id": f"e{i:05}", "at": en.stamp(t + dt.timedelta(hours=7 * i)), "plugin": "fuzz",
                                         "kind": "fuzz.run", "repo": "a/b", "pr": i + 1}, **fields)) for i in range(n))

    def test_a_months_pieces_are_filled(self):
        rows = [("2026-01-02", "x" * 100)] * 100
        self.assertEqual([len(held) for _, held in render.parts(rows, 1000)], [10] * 10)

    def test_a_ledger_too_long_for_one_prompt_is_split_and_every_row_is_kept(self):
        found = self.ledger(700)
        for make, name in ((render.ledger_files, "LEDGER"), (render.summary_files, "SUMMARY")):
            for limit in (400_000, 40_000, 12_000):
                files = make(found, limit)
                self.assertTrue(all(len(t) <= limit for t in files.values()), (name, limit, {k: len(t) for k, t in files.items()}))
                parts = [t for k, t in files.items() if k != name + ".md"] or [files[name + ".md"]]
                rows = [ln for t in parts for ln in t.splitlines() if re.match(r"\| 202\d-", ln)]
                self.assertEqual((len(rows), len(set(rows))), (700, 700), (name, limit))
                self.assertEqual(len(files) > 1, limit < (400_000 if name == "LEDGER" else 40_000))
                for part in files:
                    self.assertTrue(part == name + ".md" or f"`{part}`" in files[name + ".md"], part)
                newest = [ln for ln in files[name + ".md"].splitlines() if re.match(r"\| 202\d-", ln)]
                self.assertTrue(newest and "2026-05-" in newest[0])

    def test_the_parts_of_an_earlier_split_go_and_other_files_stay(self):
        self.write("out/LEDGER-notes.md", "mine\n")
        render.write(self.ledger(300), self.at("out"), 12_000)
        self.assertGreater(len([n for n in os.listdir(self.at("out")) if re.match(r"LEDGER-20\d\d", n)]), 1)
        render.write(self.ledger(3), self.at("out"))
        self.assertEqual(set(os.listdir(self.at("out"))), {"LEDGER.md", "LEDGER-notes.md", "share"})

    def test_a_row_with_very_many_files_stays_short(self):
        files = render.summary_files(self.ledger(1, files=[f"src/f{n}.py" for n in range(4000)]))
        self.assertIn("and 3960 more", files["SUMMARY.md"])
        self.assertLess(len(files["SUMMARY.md"]), 10_000)

    def test_an_empty_ledger_still_explains_itself(self):
        files = render.ledger_files(en.Ledger())
        self.assertIn("How to answer a question from it", files["LEDGER.md"])

    def test_the_index_says_what_each_part_holds(self):
        files = render.ledger_files(self.ledger(300), 12_000)
        index = re.findall(r"\| `(LEDGER-[\d-]+\.md)` \| (\S+) to (\S+) \| (\d+) \|", files["LEDGER.md"])
        self.assertEqual(sum(int(n) for *_, n in index), 300)
        for name, first, last, n in index:
            days = [ln[2:12] for ln in files[name].splitlines() if re.match(r"\| 202\d-", ln)]
            self.assertEqual((min(days), max(days), str(len(days))), (first, last, n), name)

    def test_only_what_stands_is_counted(self):
        found = [made_up(1), made_up(2), made_up(3, corrects=made_up(2)["id"], void=True, plugin="conductor", kind="correction"), made_up(4)]
        text = render.ledger_files(en.Ledger(found))["LEDGER.md"]
        self.assertIn("4 entries, the newest from 2026-01-02 03:04 UTC", text)
        self.assertIn("| fuzz | fuzz.run | 2 |", text)
        self.assertNotIn("| conductor | correction | 1 |", text)

    def test_what_a_passs_rows_say(self):
        opening = made_up(1, plugin="conductor", kind=passes.OPENED, repo="a/b", pr=7, commit=A, cost_usd=12.345, counts={"attackers": 4, "share": 0.25},
                          findings=[{"id": "x-1", "severity": "S2", "verdict": "confirmed", "root_cause": "the wrong row"}])
        done = made_up(2, plugin="conductor", kind=passes.COMPLETED, repo="a/b", pr=7, commit=C, attacked=A, follow_up=["x-2"],
                       planted={"first": {"caught": 14, "planted": 18}, "fresh": {"caught": 9, "planted": 10}}, fixes=[{"finding": "x-1", "commit": B}], **{"pass": "p"})
        text = render.ledger_files(en.Ledger([opening, done]))["LEDGER.md"]
        for part in (f"a/b #7 @{A[:12]}", "attackers 4; share 0.25", "x-1 S2 confirmed: the wrong row", "| 12.35 |", "planted bugs, first batch: 14 of 18", "fresh batch: 9 of 10",
                     f"x-1 fixed in {B[:12]}", "left for a follow-up: x-2", f"attacked {A[:12]}, final {C[:12]}; pass p"):
            self.assertIn(part, text)

    def test_every_kind_of_text_stays_in_its_cell(self):
        found = self.ledger(1, area="a | b\n| c | <!-- x \\| y", note="line\r\nline\u2028line")
        [row] = [ln for ln in render.ledger_files(found)["LEDGER.md"].splitlines() if "e00000" in ln]
        self.assertEqual(len(re.findall(r"(?<!\\)(?:\\\\)*\|", row)), 11)
        self.assertNotIn("<!--", row)


class SummaryTest(Case):
    SECRET = "zebra9quill"

    def summary(self, *found):
        why = render.write(en.Ledger(found), self.at("out"))
        path = self.at("out", "share", "SUMMARY.md")
        if not os.path.exists(path):
            return why, None
        with open(path, encoding="utf-8") as f:
            return why, f.read()

    def test_no_text_that_somebody_wrote_reaches_it(self):
        s = self.SECRET
        for n, (kind, plugin) in enumerate((("redteam.finding", "redteam"), ("review.run", "architect"), (passes.OPENED, "conductor"),
                                            (passes.COMPLETED, "conductor"), (s, s), ("loop.detected", "loopguard"))):
            e = made_up(n, kind=kind, plugin=plugin, area=s, note=s, verdict=s, severity=s, evidence={"folder": s, "files": {f"{s}.py": {"sha256": s, "bytes": 1}}}, session=s, writer=s, commit=s,
                        repo=f"{s} x/y", pr=s, counts={s: 3, "bugs": 2, "failures": s}, files=[f"/home/{s}/a.py", f"~/{s}.py", f"../{s}.py",
                        f"C:\\{s}\\a.py", f"{s} x.py", f"{s}.local", "src/fine.py", f"src/{s}"], data={"claim": s, s: s}, attackers=[{"lens": s}],
                        findings=[{"id": s, "verdict": s, "severity": s, "title": s}], planted={s: {"caught": 1, "planted": 2}, "first": s},
                        fixes=[{"finding": s, "commit": s}], follow_up=[s], attacked=s, **{"pass": s})
            why, text = self.summary(e, dict(made_up(n + 20), at=s))
            self.assertIsNone(why)
            self.assertNotIn(s, text, kind)
            self.assertIn("src/fine.py", text)
            self.assertIn("bugs 2", text)

    def test_what_it_does_say(self):
        found = [made_up(n, plugin="redteam", kind="redteam.finding", repo="a/b", pr=4, verdict=v, severity=s, files=["src/x.py"])
                 for n, (v, s) in enumerate((("confirmed", "S1"), ("confirmed", "S2"), ("rejected", "S1")))]
        found += [made_up(9, plugin="mutation", kind="mutation.run", repo="a/b", counts={"caught": c, "scored": 10}, note=str(c)) for c in ()]
        found += [made_up(10 + c, plugin="mutation", kind="mutation.run", repo="a/b", counts={"caught": c, "scored": 10}) for c in (4, 9)]
        found += [made_up(30), made_up(31, corrects=made_up(30)["id"], void=True)]
        _, text = self.summary(*found)
        self.assertIn("| 2026-01-02 | redteam | redteam.finding | a/b | 4 | 3 | confirmed 2, confirmed S1 1, confirmed S2 1, rejected 1 | src/x.py |", text)
        self.assertIn("| caught 4, scored 10 |", text)  # two runs' scores are never added up
        self.assertIn("| caught 9, scored 10 |", text)
        self.assertNotIn("| fuzz.run |", text)
        _, text = self.summary(
            made_up(1, plugin="agentops", kind="cost.run", cost_usd=3.0), made_up(2, plugin="conductor", kind=passes.COMPLETED, repo="a/b", pr=7,
            planted={"first": {"caught": 14, "planted": 18}, "after": {"caught": 18, "planted": 18}, "fresh": {"caught": 9, "planted": 10}}, fixes=[{}, {}]))
        self.assertIn("| a/b | 7 | 1 | first batch caught 14, first batch planted 18, fixed 2, fresh batch caught 9, fresh batch planted 10 |", text)
        self.assertNotIn("cost.run", text)

    def test_a_private_name_keeps_it_from_being_written_and_takes_the_old_one_away(self):
        good = made_up(1, repo="a/b", files=["src/fine.py"])
        self.assertIsNone(self.summary(good)[0])
        self.write("names.txt", "# the lab's\nQuill Feather => the lab\n")
        self.assertIsNotNone(self.summary(good)[1])
        for bad in (dict(repo="quillfeather/thing"), dict(repo="a/Quill-Feather"), dict(files=["src/quill_feather.py"]),
                    dict(files=["quill/feather.py"])):
            why, text = self.summary(good, made_up(2, **bad))
            self.assertIsNone(text, bad)
            self.assertIn("line 2 of the owner's private list", why)
            self.assertNotIn("uill", why)
            self.assertIsNotNone(self.summary(good)[1])
        os.remove(self.at("names.txt"))
        os.mkdir(self.at("names.txt"))  # there, and not readable
        why, text = self.summary(good)
        self.assertIsNone(text)
        self.assertIn("can't be read", why)

    def test_a_computer_without_the_list_leaves_the_summary_in_a_shared_folder_alone(self):
        self.write("names.txt", "quillfeather\n")
        self.drive()
        shared = self.at("drive", "ledger", "share", "SUMMARY.md")
        self.add(1)
        with open(shared, encoding="utf-8") as f:
            checked = f.read()
        with mock.patch.dict(os.environ, CONDUCTOR_HOME=self.at("other"), PR_STANDARDS_PRIVATE_NAMES=self.at("no list here")):
            self.run_ledger("add-copy", "drive", self.at("drive", "ledger"))
            self.run_ledger("add", "--plugin", "fuzz", "--kind", "fuzz.run", "--repo", "quillfeather/x")
            self.assertIn("no list of private names", self.run_ledger("update"))
            self.run_ledger("verify")  # it isn't for this computer to write
            with open(self.at("other", "ledger", "share", "SUMMARY.md"), encoding="utf-8") as f:
                self.assertIn("quillfeather", f.read())  # its own, unchecked, as the README says
        with open(shared, encoding="utf-8") as f:
            self.assertEqual(f.read(), checked)
        self.run_ledger("update", expect=1)  # the computer with the list finds the name, and takes the file away
        self.assertFalse(os.path.exists(shared))
        self.assertIn(self.own_entries(self.at("drive", "ledger")).entries()[-1]["id"], self.own_entries())

    def test_the_command_says_so(self):
        self.write("names.txt", "quillfeather\n")
        self.run_ledger("add", "--plugin", "fuzz", "--kind", "fuzz.run", "--repo", "quillfeather/x")
        self.assertIn("SUMMARY.md not written", self.said)
        self.run_ledger("update", expect=1)

    def test_the_list_is_read_as_pr_standards_reads_it(self):
        sys.path.insert(0, os.path.dirname(PR_CHECK))
        self.addCleanup(sys.path.remove, os.path.dirname(PR_CHECK))
        import pr_check
        self.write("names.txt", "# comment\n\nQuill Feather => the lab\nrig-7 # a machine\n=> nothing\nZoë => x\na.b*c\n  \n")
        theirs, ours = pr_check.private_names(), render.private_names()
        with mock.patch.dict(os.environ, PR_STANDARDS_PRIVATE_NAMES=self.at("none")):
            self.assertEqual((pr_check.private_names(), render.private_names()), ([], None))
        self.assertEqual(len(theirs), len(ours))
        for text in ("Quill Feather", "quillfeathers", "QUILL-\u200bFEATHER", "q u i l l f e a t h e r", "rig 7", "Rig_7b", "zoë", "ZOË", "a.b*c",
                     "abc", "nothing", "quil feather", "machine"):
            self.assertEqual([bool(rx.search(text)) for rx, *_ in theirs], [bool(rx.search(text)) for rx, *_ in ours], text)


class ReadingTest(unittest.TestCase):
    def test_paths_in_text(self):
        for text, want in (("src/a.py", ["src/a.py"]), ("a.py+b/c.js", ["a.py", "b/c.js"]), ("the step (src/a.py, b.sh).", ["src/a.py", "b.sh"]),
                           ("`x/y.mjs`: z", ["x/y.mjs"]), ("/home/me/a.py ~/b.py ../c.py x/../d.py", []), ("rig2.local, v0.1.2", []),
                           ("https://github.com/a/b/blob/main/c.py", []), ("café.py", []), ("syncmatch.FrameRule", []), (None, []),
                           ("src/a.py / src/b.py", ["src/a.py", "src/b.py"]), ("what /architect:review reads in x.py", ["x.py"])):
            self.assertEqual(importer.paths_in(text), want, text)
        for text in ("src/a.py", "the step (src/a.py)", "x, src/a.py", "`src/a.py`"):  # what may be shared
            self.assertEqual(importer.paths_in(text, sure=True), ["src/a.py"], text)
        for text in ("/Users/jane/Google Drive/x/plan.md, src/a.py", "~/Library/Application Support/x/y.md", "C:\\My Files\\x y/z.py",
                     "$HOME/My Files/z.py", "${HOME}/a (b)/z.py", "%USERPROFILE%\\a b/z.py", "'/a b/c.py' and d.py", "in Google Drive/x/plan.md",
                     "file:///Users/jane/My Files/z.py", "x/../y.py", "/Volumes/Jane's Drive/(x)/z.py", None):
            self.assertEqual(importer.paths_in(text, sure=True), [], text)

    def test_a_pull_request_named_in_words(self):
        for text, want in (("pull request a/b#12: x", ("a/b", 12)), ("https://github.com/a/b/pull/12 (branch x)", ("a/b", 12)),
                           ("a/b#12, then a/b#12", ("a/b", 12)), ("plugins/architect PR #89", (None, None)), ("the fuzz/mutation PR #115", (None, None)),
                           ("a/b#12 and a/b#13", (None, None)), ("pull request #12", (None, None)), ("a/b", (None, None)), ("a/b#0", (None, None)),
                           ("x/a/b#12", (None, None))):
            self.assertEqual(importer.pull_request_in(text), want, text)
        for text in ("the pull request A/b #12", "A/b pull request 12 (x)", "A/b PR 12, not plugins/architect PR #89"):
            self.assertEqual(importer.pull_request_in(text, "a/B"), ("A/b", 12), text)

    def test_the_pull_request_an_event_names(self):
        for data, want in (({"url": "https://github.com/a/b/pull/3"}, ("a/b", 3)), ({"pr": 3, "repo": "a/b"}, ("a/b", 3)), ({"pr": "#3"}, (None, 3)),
                           ({"pr": "a/b#3", "repo": "c/d"}, ("a/b", 3)), ({"pr": True}, (None, None)), ({"pr": -3}, (None, None)), ({"pr": 3.5}, (None, None)),
                           ({"pr": float("inf")}, (None, None)), ({"repo": "../x"}, (None, None)), ({"url": "https://example.com/a/b/pull/3"}, (None, None)),
                           ({"number": 3}, (None, None))):
            self.assertEqual(importer.pull_request(data), want, data)
        self.assertEqual(importer.pull_request({"number": 3, "repo": "a/b"}, "pr.opened"), ("a/b", 3))
        self.assertEqual([importer.pull_request({"pr": n})[1] for n in (2 ** 31 - 1, 2 ** 31, "999999999", "1234567890")], [2 ** 31 - 1, None, 999999999, None])

    def test_the_cost_and_counts_an_event_gives(self):
        def entry(kind, **data):
            return importer.event_entry({"id": "x", "type": kind, "data": data}, "events/x.json")
        self.assertEqual([entry("cost.run", usd=n).get("cost_usd") for n in (0, 2.5, -1, "3", True)], [0, 2.5, None, None, None])
        self.assertNotIn("cost_usd", entry("fuzz.run", usd=3))
        self.assertEqual(entry("fuzz.run", bugs=0, failures="2", pinned=True, examples=1.5, other=3)["counts"], {"bugs": 0, "examples": 1.5})

    def test_a_change_to_the_reading_needs_a_new_mapping(self):
        """These are the lines version 1 gives. A computer with the old reading and one with a new one would disagree about
        which to use unless MAPPING says which is newer: when this fails, raise MAPPING and write the new lines here."""
        with open(os.path.join(HERE, "testdata", "mapping-1.json"), encoding="utf-8") as f:
            golden = json.load(f)
        self.assertEqual(importer.MAPPING, golden["mapping"])
        for case in golden["events"]:
            got = importer.event_entry(case["event"], "events/2026/01/" + case["event"]["id"] + ".json", case.get("session_repo"))
            self.assertEqual(en.line_of(got), en.line_of(case["entry"]))


if __name__ == "__main__":
    unittest.main()
