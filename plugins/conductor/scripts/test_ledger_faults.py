"""Faults that the red team found in the ledger on 27 December 2026, before its first release: each test failed then. A
class names the finding; its docstring says what has to hold. The ones called fixes-n are from a second attack, on the
fixes of the first.

Run: python plugins/conductor/scripts/test_ledger_faults.py
"""
import contextlib
import datetime as dt
import errno
import glob
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import copies  # noqa: E402
import entries as en  # noqa: E402
import evidence  # noqa: E402
import ledger  # noqa: E402
from test_ledger import DONE, A, C, Case, D  # noqa: E402


class VoidUndoneTest(Case):
    """contract-1. C8: voiding a correction undoes it, for `check` and `pass-complete` too."""

    def mistaken_correction_taken_back(self, name):
        """Corrects the pass's opening by mistake, then voids that correction, as `correct` offers."""
        path = self.write("mistake.json", json.dumps({"commit": D}))
        wrong = self.run_ledger("correct", name, "--set-file", path, "--note", "another commit was attacked").strip()
        self.run_ledger("correct", wrong, "--void", "--note", "no, the opening was right")
        self.assertIn(name, self.own_entries().standing())  # the entries themselves say that the opening holds again

    def test_a_completed_pass_covers_again_once_a_wrong_correction_is_voided(self):
        name = self.open_pass()
        self.run_ledger("pass-complete", name, *DONE)
        self.check(C, 0)
        self.mistaken_correction_taken_back(name)
        args = ["check", "--repo", "someone/thing", "--pr", "7", "--commit", C]
        try:
            self.run_ledger(*args)
        except AssertionError as e:
            self.fail(f"C8: voiding the correction undoes it, but check still says no: {e}")

    def test_an_open_pass_can_be_completed_once_a_wrong_correction_is_voided(self):
        name = self.open_pass()
        self.mistaken_correction_taken_back(name)
        try:
            self.run_ledger("pass-complete", name, *DONE)
        except AssertionError as e:
            self.fail(f"C8: voiding the correction undoes it, but the pass can't be completed: {e}")


class CheckUnreadTest(Case):
    """contract-2. C6: check exits 0 only when a completed pass covers the commit, and 2 when it can't tell: a doubt is a no."""

    def covered(self):
        name = self.open_pass()
        done = self.run_ledger("pass-complete", name, *DONE).strip()
        self.check(C, 0)
        return done

    def asked(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ledger.main(["check", "--repo", "someone/thing", "--pr", "7", "--commit", C])
        return code, out.getvalue() + err.getvalue()

    def test_a_void_that_was_cut_off_leaves_a_doubt(self):
        done = self.covered()
        self.run_ledger("correct", done, "--void", "--note", "the scores were made up")
        self.check(C, 1)
        [path] = [self.at("conductor", "ledger", "entries", n) for n in os.listdir(self.at("conductor", "ledger", "entries"))]
        with open(path, "rb+") as f:  # the disk loses the end of the last line, the void's
            f.truncate(os.path.getsize(path) - 30)
        self.assertIn("damaged", self.run_ledger("verify", expect=1))  # the ledger knows that a line is lost
        code, said = self.asked()
        self.assertNotEqual(code, 0, f"C6: a doubt is a no, but with an entry it can't read check exits 0 and says only: {said}")

    def test_a_ledger_that_cannot_be_read_is_not_a_no(self):
        self.covered()
        subprocess.run(["git", "init", "-q", self.at("conductor")], check=True)  # its copy is refused from now on
        code, said = self.asked()
        self.assertEqual(code, 2, f"C6: check exits 2 when it can't tell, but it read no entry at all and exits {code}: {said}")


class ShareInGitTest(Case):
    """contract-3. C11: nothing of the ledger is written to a git repository, one that a folder became later included."""

    def test_a_share_folder_that_became_a_repository_gets_nothing_more(self):
        self.drive()
        self.add(1)
        share = self.at("drive", "ledger", "share")  # the folder the README says to share

        def git(*args):
            return subprocess.run(["git", "-C", share, *args], check=True, capture_output=True, text=True).stdout
        git("init", "-q")
        git("add", "-A")
        git("commit", "-q", "-m", "shared")
        self.assertEqual(git("status", "--porcelain"), "")
        self.add(2)  # recorded in this computer's own copy, whatever happens to the drive's
        self.assertEqual(git("status", "--porcelain"), "",
                         f"C11: nothing is written to a git working tree, but the ledger wrote:\n{git('diff')}\nand said: {self.said!r}")


class CorrectedDayTest(Case):
    """contract-4. C8 and C14: a correction of what an entry said leaves it on the day it happened, in find and in SUMMARY.md."""

    def setUp(self):
        super().setUp()
        with mock.patch.object(en, "now", lambda: dt.datetime(2026, 1, 2, 12, tzinfo=dt.timezone.utc)):  # the computer's clock
            wrong = self.add(1)
        path = self.write("right.json", json.dumps({"counts": {"bugs": 2}}))
        self.run_ledger("correct", wrong, "--set-file", path, "--note", "it found two bugs, not one")

    def test_find_gives_the_corrected_result_for_the_day_it_happened(self):
        out = self.run_ledger("find", "--utc", "--since", "2026-01-02", "--until", "2026-01-02", "--json")
        stands = [e["counts"] for e in map(json.loads, out.splitlines()) if e["standing"]]
        self.assertEqual(stands, [{"bugs": 2}], "C8/C14: the run was on 2 January, and find for that day has no result that stands")

    def test_the_summary_keeps_the_run_on_its_day(self):
        with open(self.at("conductor", "ledger", "share", "SUMMARY.md"), encoding="utf-8") as f:
            [row] = [ln for ln in f if "| fuzz.run |" in ln]
        self.assertIn("bugs 2", row)
        self.assertTrue(row.startswith("| 2026-01-02 |"), f"C8: SUMMARY.md says that the run was on the day of its correction: {row}")


class OutsidePathTest(Case):
    """contract-5. C12: SUMMARY.md holds no path outside the repository, one with a space in it included."""

    def test_a_path_outside_the_repository_with_a_space_in_it_stays_out(self):
        self.registry()
        for n, area in enumerate(("the reader of /Users/jane/Google Drive/zebra9quill/plan.md",
                                  "~/Library/Application Support/zebra9quill/state.json")):
            self.event("redteam.finding", {"id": f"inputs-{n}", "lens": "inputs", "severity": "S2", "verdict": "confirmed",
                                           "area": area, "pr": "someone/thing#12"})
        self.run_ledger("update")
        with open(self.at("conductor", "ledger", "share", "SUMMARY.md"), encoding="utf-8") as f:
            rows = [ln for ln in f if "redteam.finding" in ln]
        self.assertTrue(rows)
        self.assertNotIn("zebra9quill", "".join(rows), "C12: SUMMARY.md never holds a path outside the repository")


class GitDirTest(Case):
    """environment-1. environment-1. Needs: git, a POSIX shell for the hook (git brings one on Windows)."""

    def git(self, *args, cwd=None):
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_update_run_from_a_git_hook_reads_the_registry_and_leaves_the_project_alone(self):
        self.registry()
        self.registry("elsewhere")
        self.event("fuzz.run", {"bugs": 1})
        self.git("init", "-q", "--bare", self.at("project.git"))
        self.git("init", "-q", self.at("project"))
        self.git("remote", "add", "origin", self.at("project.git"), cwd=self.at("project"))
        self.git("commit", "-q", "--allow-empty", "-m", "one", cwd=self.at("project"))
        self.git("push", "-q", "origin", "HEAD", cwd=self.at("project"))
        self.git("worktree", "add", "-q", self.at("tree"), cwd=self.at("project"))
        pushed = "agentops:" + self.event("fuzz.run", {"bugs": 2}, home="elsewhere")
        self.agentops("sync", home="elsewhere")  # by another computer: on GitHub, and not in the clone here
        hook = self.write("project/.git/hooks/post-commit", '#!/bin/sh\n"%s" "%s" update > "%s" 2>&1\necho "exit $?" >> "%s"\n' % (
            sys.executable.replace("\\", "/"), os.path.join(HERE, "ledger.py").replace("\\", "/"),
            self.at("said").replace("\\", "/"), self.at("said").replace("\\", "/")))
        os.chmod(hook, 0o755)
        before = self.git("for-each-ref", "refs/conductor", cwd=self.at("project"))
        self.git("commit", "-q", "--allow-empty", "-m", "two", cwd=self.at("tree"))  # git sets GIT_DIR for the hook
        with open(self.at("said"), encoding="utf-8") as f:
            said = f.read()
        with self.subTest("C11: nothing is written to any git repository of the user's"):
            self.assertEqual(self.git("for-each-ref", "refs/conductor", cwd=self.at("project")), before)
        with self.subTest("C4, C15: every event is imported, or update says what it couldn't read and doesn't exit 0"):
            self.assertTrue(pushed in self.own_entries() or "exit 0" not in said,
                            f"{pushed} isn't in the ledger, and update said only:\n{said}")


class RunFilesTest(Case):
    """environment-2. environment-2. Needs: nothing special."""

    def test_a_runs_files_are_kept_at_the_next_update_after_a_full_disk(self):
        self.registry()
        self.add(1)
        folder = self.red_team_folder()
        event = "agentops:" + self.event("redteam.run", {"evidence": folder}, session="s-9")
        self.write(".claude/projects/p/s-9.jsonl", "{}\n")
        real_open = open

        def no_room(path, mode="r", *args, **kwargs):  # the suite's own full disk: no room left once the files are copied
            if mode == "ab+":
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_open(path, mode, *args, **kwargs)
        with mock.patch("builtins.open", no_room):
            self.run_ledger("update", expect=1)
        self.assertIn("No space left", self.said)
        # the disk has room again
        for _ in range(3):
            done, not_done = ledger.level()
        got = self.own_entries().get(event)
        self.assertEqual(len(evidence.files_of(got)), 4, f"C18: a run's files are copied in once. The entry says "
                         f"{got['evidence']}, and the third update: {not_done}")


@unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "a folder's mode doesn't keep this user from listing it")
class UnlistableTest(Case):
    """environment-3. environment-3. Needs: POSIX permissions, and not to be root."""

    def lock_out(self, path):
        os.chmod(path, 0)
        self.addCleanup(os.chmod, path, 0o700)

    def test_verify_never_says_level_of_entries_it_could_not_list(self):
        self.open_pass()
        self.lock_out(self.at("conductor", "ledger", "entries"))
        self.run_ledger("verify", expect=1)  # C9: it holds an entry that verify could not see

    def test_a_folder_of_events_that_cannot_be_listed_is_named(self):
        self.agentops("init")  # a registry on this computer only, with no remote
        event = self.event("fuzz.run", {"bugs": 2})
        self.assertTrue(event)
        year = os.path.join(self.at("agentops", "registry", "events"), event[:4])
        self.assertTrue(os.path.isdir(year), year)
        os.chmod(year, 0)
        self.addCleanup(os.chmod, year, 0o700)
        self.run_ledger("update", expect=1)  # C4: named, never skipped silently
        self.assertIn("events", self.said)


class NamesLinkTest(Case):
    """environment-4. environment-4. Needs: a system where this user can make a symbolic link."""

    def test_a_list_whose_drive_is_away_keeps_the_summary_from_being_written(self):
        self.write("cloud/private-names.txt", "Zanzibar => the project\n")
        try:
            os.remove(self.at("names.txt"))
            os.symlink(self.at("cloud", "private-names.txt"), self.at("names.txt"))
        except OSError as e:
            self.skipTest(f"no links here: {e}")
        summary = self.at("conductor", "ledger", "share", "SUMMARY.md")
        args = ("add", "--plugin", "fuzz", "--kind", "fuzz.run", "--repo", "someone/zanzibar", "--count", "bugs=1")
        self.run_ledger(*args)
        self.assertFalse(os.path.exists(summary))  # the list is read through the link, and the name found
        os.rename(self.at("cloud"), self.at("cloud, not mounted"))
        self.run_ledger(*args)
        if os.path.exists(summary):
            with open(summary, encoding="utf-8") as f:
                self.assertNotIn("zanzibar", f.read(), "C12: SUMMARY.md isn't written when a name from the list is in it")


@unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "a folder's mode doesn't keep this user from writing")
class OneBadFileTest(Case):
    """environment-5. environment-5. Needs: POSIX permissions, and not to be root."""

    def keep(self, name):
        path = self.write(f"{name}/report.md", name)
        kept = self.run_ledger("add", "--plugin", "redteam", "--kind", "redteam.run", "--repo", "a/b", "--commit", A, "--evidence", path)
        return self.own_entries().get(kept.strip())

    def test_one_file_that_cannot_be_restored_keeps_no_other_from_a_copy(self):
        self.drive()
        first = self.keep("one")
        stuck = evidence.place(self.at("drive", "ledger"), first)
        os.remove(os.path.join(stuck, "report.md"))
        os.chmod(stuck, 0o500)
        self.addCleanup(os.chmod, stuck, 0o700)
        second = self.keep("two")
        for _ in range(3):
            self.run_ledger("update", expect=1)
        self.assertEqual(evidence.wrong(self.at("drive", "ledger"), second), {}, f"C17: copied to every copy. update: {self.said}")


class FocusTest(Case):
    """inputs-1. C4: an imported review has the right repository. A focus such as "plugins/architect PR #89" names a folder and a pull
    request of the session's own repository, not a repository called plugins/architect."""

    def review(self, focus):
        return self.event("review.run", {"architect": "0.1.41", "mode": "quick", "reviewer": {"model": "m", "effort": "e"},
                                         "focus": focus, "findings": []})

    def test_a_folder_named_before_the_pull_request_is_not_a_repository(self):
        self.registry()
        with open(self.at("agentops", "config.json"), encoding="utf-8") as f:
            registry = json.load(f)["registry"]
        trace = os.path.join(registry, "traces", "2026", "01", "s-1.json")
        os.makedirs(os.path.dirname(trace), exist_ok=True)
        with open(trace, "w", encoding="utf-8") as f:  # what agentops keeps of the session: where it worked
            json.dump({"id": "s-1", "project": {"repo": "someone/thing"}}, f)
        ids = {focus: "agentops:" + self.review(focus) for focus in (
            "the copy step", "plugins/architect PR #89: the digest", "the fuzz/mutation PR #115")}
        self.run_ledger("update", "--offline")
        found = self.own_entries()
        self.assertEqual({focus: found.get(i).get("repo") for focus, i in ids.items()}, {focus: "someone/thing" for focus in ids},
                         "C4: every event becomes one entry with the right repository")


class BranchTest(Case):
    """inputs-2. C4, C15: a pull request given by its branch (gh takes one too) is never read as another repository and number:
    claude/fix-12 isn't pull request 2 of claude/fix-1."""

    def test_a_pass_opened_with_a_branch_isnt_recorded_for_another_repository(self):
        checkout = self.at("checkout")
        subprocess.run(["git", "init", "-q", checkout], check=True)
        subprocess.run(["git", "-C", checkout, "remote", "add", "origin", "https://github.com/someone/thing.git"], check=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(checkout)
        findings = self.write("verified.json", "[]")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ledger.main(["pass-open", "--pr", "claude/fix-12", "--commit", A, "--size", "small", "--attacker", "inputs",
                                "--findings", findings])
        self.run_ledger("update", "--offline")
        recorded = [(e.get("repo"), e.get("pr")) for e in self.own_entries().entries()]
        self.assertEqual([r for r in recorded if r[0] != "someone/thing"], [],
                         f"C15: exit {code}: recorded for a repository and pull request that nobody named")

    def test_an_event_that_names_its_repository_keeps_it(self):
        self.registry()
        eid = self.event("pr.opened", {"repo": "someone/thing", "pr": "claude/fix-12", "source": "redteam"})
        self.run_ledger("update", "--offline")
        e = self.own_entries().get("agentops:" + eid)
        self.assertEqual(e.get("repo"), "someone/thing", "C4: the right repository, where the event gives it")
        self.assertNotEqual(e.get("pr"), 2, "C4: the right pull request")


class ByteOrderMarkTest(Case):
    """inputs-3. C12: SUMMARY.md isn't written when a name from the owner's private list is in it, also when the list was saved as
    UTF-8 with a byte-order mark, as Windows' Notepad and PowerShell 5 do."""

    def test_the_first_name_counts_too(self):
        for mark in (b"", b"\xef\xbb\xbf"):
            with self.subTest(mark=mark):
                with open(self.at("names.txt"), "wb") as f:
                    f.write(mark + b"quillfeather => the lab\r\nzebranine\r\n")
                self.run_ledger("add", "--plugin", "fuzz", "--kind", "fuzz.run", "--repo", "someone/quillfeather", "--offline")
                path = self.at("conductor", "ledger", "share", "SUMMARY.md")
                text = ""
                if os.path.exists(path):
                    with open(path, encoding="utf-8") as f:
                        text = f.read()
                self.assertNotIn("quillfeather", text, "C12: SUMMARY.md was written with a name from the private list in it")


class WindowsPathTest(Case):
    r"""inputs-4. C14: find returns the entries that match a file, also one recorded with Windows' separator (src\copy.py, as its
    shells complete a path)."""

    def test_a_file_is_found_by_the_text_it_was_recorded_with(self):
        forward = self.add(1, "--file", "src/copy.py", "--offline")
        back = self.add(2, "--file", "src\\copy.py", "--offline")
        for asked in ("src\\copy.py", "src/copy.py", "copy.py"):
            with self.subTest(asked=asked):
                found = self.run_ledger("find", "--file", asked)
                self.assertIn(forward, found)
                self.assertIn(back, found, f"C14: find --file {asked} leaves out an entry about that file")


class CorrectPluginTest(Case):
    """inputs-5. C8, C15: an entry recorded under the wrong plugin can be corrected, or the command says that it can't."""

    def test_the_plugin_can_be_corrected_or_is_refused_in_words(self):
        entry = self.add(1, "--offline")
        change = self.write("change.json", '{"plugin": "mutation"}')
        r = subprocess.run([sys.executable, os.path.join(HERE, "ledger.py"), "correct", entry, "--note", "it was mutation's",
                            "--set-file", change, "--offline"], capture_output=True, text=True, encoding="utf-8")
        self.assertNotIn("Traceback", r.stderr, "C15: a command that fails says so")
        if r.returncode == 0:
            now = self.own_entries()
            self.assertEqual(now.get(r.stdout.strip())["plugin"], "mutation", "C8: a correction takes effect")
            self.assertNotIn(entry, now.standing())
        else:
            self.assertIn("plugin", r.stderr)

# The real command, killed right after the rename that gives the files their place
KILLED = """
import os, sys
sys.path.insert(0, sys.argv[1])
import ledger
def killed_after(real):
    def move(a, b, *args, **kwargs):
        real(a, b, *args, **kwargs)
        if os.path.basename(str(a)).startswith(".adding-"):
            os._exit(9)
    return move
os.rename, os.replace = killed_after(os.rename), killed_after(os.replace)
ledger.main(["update"])
"""


class KilledImport(Case):
    """lifecycle-1. C18: an update that is killed once a run's files have their place, and before the entry's line is written, must not
    keep that run's files out of the ledger for good. Needs nothing special."""

    def test_a_runs_files_are_kept_after_an_update_was_killed(self):
        self.registry()
        event = "agentops:" + self.event("compare.run", {"run": "2026-01-02-1", "other": "x/y", "differences": []}, session="s-here")
        self.write(".claude/architect/comparisons/2026-01-02-1/comparison.md", "ours is slower")
        self.write(".claude/projects/p/s-here.jsonl", "{}\n")
        r = subprocess.run([sys.executable, "-c", KILLED, HERE], capture_output=True, text=True)
        self.assertIn(r.returncode, (9, 0), r.stderr)
        said = io.StringIO()
        for _ in range(2):  # the same each time
            with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
                ledger.main(["update"])
        entry = self.own_entries().get(event)
        self.assertIsNotNone(entry, "C4: the event is an entry")
        self.assertIn("files", entry["evidence"], "C18: a run's files are copied in, but after a killed update they never are: "
                      f"{entry['evidence']}\n{said.getvalue()}")
        with open(os.path.join(self.at("conductor", "ledger"), *entry["evidence"]["folder"].split("/"), "comparison.md")) as f:
            self.assertEqual(f.read(), "ours is slower")


class SlowerUpdate(Case):
    """lifecycle-2. C13, C8, C3: two computers share a folder; one voids a pass while the other is in the middle of `update`. The slower
    one must not put an older LEDGER.md over the newer one. Needs nothing special (the pause is agentops' rebase, which
    `update` waits for)."""

    def test_a_slower_update_does_not_undo_a_newer_ledger_file(self):
        self.drive()
        opened = self.open_pass()
        done = self.run_ledger("pass-complete", opened, *DONE).strip()
        self.check(A, 0)
        reg = self.at("reg")  # the other computer's registry, which agentops is rebasing as its update comes by
        subprocess.run(["git", "init", "-q", reg], check=True)
        first, real, voids = dict(os.environ), time.sleep, []

        def sleep(seconds):
            if voids or not os.path.isdir(os.path.join(reg, ".git", "rebase-merge")):
                return real(seconds)
            r = subprocess.run([sys.executable, os.path.join(HERE, "ledger.py"), "correct", done, "--void", "--note", "wrong"],
                               capture_output=True, text=True, env=first)
            self.assertEqual(r.returncode, 0, r.stderr)
            voids.append(r.stdout.strip())
            os.rmdir(os.path.join(reg, ".git", "rebase-merge"))

        with mock.patch.dict(os.environ, CONDUCTOR_HOME=self.at("other"), AGENTOPS_REGISTRY=reg):
            self.run_ledger("add-copy", "drive", self.at("drive", "ledger"))
            os.mkdir(os.path.join(reg, ".git", "rebase-merge"))
            with mock.patch("time.sleep", sleep):
                self.run_ledger("update")  # exits 0: everything was done
        self.assertEqual(len(voids), 1)
        self.assertIn(voids[0], self.own_entries(self.at("drive", "ledger")))
        self.assertIn("every copy has every entry", self.run_ledger("verify"))  # the first computer is told that all is level
        with open(self.at("drive", "ledger", "LEDGER.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertTrue(voids[0] in text, "C13/C8: the drive holds the void and every copy is called level, but the drive's "
                      "LEDGER.md has no row for it and shows the voided pass as standing")

AREA = "plugins/conductor/scripts/ledger.py"  # two runs on one area: their lines start the same way


class CutShort(Case):
    """lifecycle-3. C2, C9: an entry's line is cut off before its id, and no copy has the entry. verify must name it, not call every copy
    level because another entry's line starts the same way. Needs nothing special."""

    def cut(self, where):
        """Cuts the file's last line off in the middle of its area."""
        folder = self.at(*where, "entries")
        [name] = os.listdir(folder)
        path = os.path.join(folder, name)
        with open(path, "rb+") as f:
            start = f.read().rstrip(b"\n").rfind(b"\n") + 1
            f.truncate(start + 30)

    def test_an_entry_that_is_lost_is_named(self):
        self.add(1, "--area", AREA)
        lost = self.add(2, "--area", AREA)
        self.cut(("conductor", "ledger"))
        self.assertNotIn(lost, self.own_entries())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ledger.main(["verify"])
        self.assertEqual(code, 1, "C2/C9: an entry's line was cut off and no copy has the entry, yet verify says:\n" + out.getvalue())


class TwoRestores(Case):
    """lifecycle-4. C17: two updates at once restore the same changed file. The bad one has to be set aside, never thrown away. Needs
    nothing special."""

    def test_the_bad_file_is_kept_when_two_updates_restore_it(self):
        self.drive()
        self.write("run/report.md", "what was found")
        entry = self.add(1, "--commit", "a" * 40, "--evidence", self.at("run"))
        folder = self.at("drive", "ledger", *self.own_entries().get(entry)["evidence"]["folder"].split("/"))
        with open(os.path.join(folder, "report.md"), "w") as f:
            f.write("only copy of somebody's notes")
        real, other = os.rename, []

        def replace(a, b):
            if ".damaged-" in os.path.basename(b) and not other:  # the other update gets its turn here
                other.append(subprocess.run([sys.executable, os.path.join(HERE, "ledger.py"), "update"], capture_output=True, text=True,
                                            env=dict(os.environ, CONDUCTOR_LOCK_WAIT="2", CONDUCTOR_FOLDER_WAIT="2")))
            return real(a, b)
        with mock.patch("os.rename", replace):
            self.run_ledger("update")
        self.assertEqual(len(other), 1)  # it may be told to wait its turn, and give up
        held = {}
        for name in os.listdir(folder):
            with open(os.path.join(folder, name)) as f:
                held[name] = f.read()
        self.assertEqual(held.get("report.md"), "what was found")
        self.assertIn("only copy of somebody's notes", held.values(),
                      f"C17: the bad file is set aside, never thrown away; it is gone: {held}; the other update: exit {other[0].returncode} {other[0].stderr}")


class TwoMarkers(Case):
    """lifecycle-5. C10: two computers add the same cloud-drive folder before the drive has synced between them. Each has to reach it
    afterwards. The drive is played by two folders, one a computer, and a sync that keeps one version of a file both made
    and the other as a conflict copy, as cloud drives do. Needs nothing special."""

    def sync(self):
        """One version of each file for both: the second computer's where they differ, the first's as a conflict copy."""
        one, two = self.at("drive1"), self.at("drive2")
        for a, b in ((two, one), (one, two)):
            for folder, _, files in os.walk(a):
                rel = os.path.relpath(folder, a)
                os.makedirs(os.path.join(b, rel), exist_ok=True)
                for name in files:
                    src, dst = os.path.join(folder, name), os.path.join(b, rel, name)
                    if os.path.exists(dst):
                        with open(src, "rb") as f, open(dst, "rb") as g:
                            if f.read() == g.read():
                                continue
                        stem, ext = os.path.splitext(dst)
                        os.replace(dst, f"{stem} (conflicted copy){ext}")
                    shutil.copy(src, dst)

    def test_both_computers_reach_the_folder_after_it_synced(self):
        os.mkdir(self.at("drive1"))
        os.mkdir(self.at("drive2"))
        other = {"CONDUCTOR_HOME": self.at("other")}
        self.run_ledger("add-copy", "drive", self.at("drive1", "ledger"))
        with mock.patch.dict(os.environ, other):
            self.run_ledger("add-copy", "drive", self.at("drive2", "ledger"))
        self.sync()
        self.assertEqual(len(os.listdir(self.at("drive1", "ledger", copies.MARKERS))), 2)
        with mock.patch.dict(os.environ, other):
            theirs = self.add(2)
        self.sync()
        mine = self.add(1)
        said = self.said
        self.assertEqual(set(self.own_entries().versions), {mine, theirs},
                         "C10: the folder both computers listed is there, but one of them never reaches it again: " + said)
        self.assertIn(mine, self.own_entries(self.at("drive1", "ledger")))


class Undo(Case):
    """fixes-1. C1/C15/C16: a command that says "not recorded" left the entry's line behind and took its files away.

    Needs nothing special. The one fault is os.fsync of this computer's entries file raising OSError once, after the line was
    written, as a full quota, a network home folder or a failing disk does."""

    def failing_once(self):
        real, state = os.fsync, {"n": 0}

        def fsync(fd):
            info = os.fstat(fd)
            for p in glob.glob(self.at("conductor", "ledger", "entries", "*.jsonl")):
                with open(p, "rb") as f:
                    held = f.read()
                if os.path.samestat(os.stat(p), info) and not state["n"] and b'"files":{' in held:
                    state["n"] = 1
                    raise OSError(errno.EDQUOT, "Disc quota exceeded")
            return real(fd)
        return mock.patch.object(os, "fsync", fsync)

    def missing(self):
        root = self.at("conductor", "ledger")
        return {e["id"]: evidence.wrong(root, e, deep=True) for e in self.own_entries().entries() if evidence.wrong(root, e, deep=True)}

    def test_no_entry_says_it_keeps_files_that_the_failed_command_removed(self):
        folder = self.red_team_folder()
        self.run_ledger("update", "--offline")
        with self.failing_once():
            self.open_pass_expecting(0, folder)
        self.assertIn("written, though the disk didn't confirm it", self.said)
        self.assertEqual(self.missing(), {}, "C16: an entry is in this computer's copy, and the files it says it keeps were taken away")

    def test_running_the_command_again_keeps_the_files(self):
        folder = self.red_team_folder()
        self.run_ledger("update", "--offline")
        with self.failing_once():
            first = self.open_pass_expecting(0, folder)
        self.assertEqual(self.open_pass_expecting(0, folder), first)
        shutil.rmtree(folder)
        self.assertEqual(self.missing(), {}, "C15/C16: the second run exited 0 with an id, and the ledger holds none of the files")

    def open_pass_expecting(self, code, folder):
        path = self.write("verified.json", json.dumps([]))
        return self.run_ledger("pass-open", "--offline", "--repo", "someone/thing", "--pr", "7", "--commit", A, "--size", "full",
                               "--attacker", "inputs", "--findings", path, "--evidence", folder, expect=code)

    def test_an_imported_runs_files_are_kept_at_the_next_update(self):
        self.registry()
        self.write("claude/projects/p/s-1.jsonl", "{}\n")
        self.write("claude/architect/comparisons/2026-01-02-1/report.md", "what was found")
        with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=self.at("claude")):
            self.event("compare.run", {"run": "2026-01-02-1", "repo": "someone/thing", "differences": []})
            with self.failing_once():
                self.run_ledger("update", "--offline", expect=1)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                ledger.main(["update", "--offline"])
        self.assertEqual(self.missing(), {}, "C18: the run's folder is still there, and its files are never copied in again")


class OutsidePath(Case):
    """fixes-2. C12: SUMMARY.md holds the tail of a path outside the repository, when a folder on the way has a ( or an ' in its name."""

    def areas(self, *areas):
        self.registry()
        for n, area in enumerate(areas):
            self.event("redteam.finding", {"id": f"inputs-{n}", "lens": "inputs", "severity": "S2", "verdict": "confirmed",
                                           "area": area, "pr": "someone/thing#12"})
        self.run_ledger("update")
        with open(self.at("conductor", "ledger", "share", "SUMMARY.md"), encoding="utf-8") as f:
            rows = [ln for ln in f if "redteam.finding" in ln]
        self.assertTrue(rows)
        return "".join(rows)

    def test_a_dropbox_folder(self):
        rows = self.areas("the reader of /Users/jane/Dropbox (Personal)/Case files/zebra9quill/plan.md")
        self.assertNotIn("zebra9quill", rows, "C12: SUMMARY.md never holds a path outside the repository")

    def test_an_apostrophe_or_a_comma(self):
        rows = self.areas("the reader of /Volumes/Jane's Drive/zebra9quill/plan.md", "~/Notes, old/My files/zebra8quill/state.json")
        self.assertNotRegex(rows, "zebra[89]quill", "C12: SUMMARY.md never holds a path outside the repository")

    def test_a_home_folder_written_with_braces(self):
        rows = self.areas("the reader of ${HOME}/Case files/zebra9quill/plan.md")
        self.assertNotIn("zebra9quill", rows, "C12: SUMMARY.md never holds a path outside the repository")


class FindingsText(Case):
    """fixes-3. C1/C16: pass-open rewrites the findings' text wrongly, and drops where a finding's test is.

    without_folder() replaces the evidence folder's name wherever its letters stand, inside a longer path too. The first test
    needs macOS, where /tmp and /var are links into /private; the second runs anywhere."""

    def opened(self, folder, finding):
        path = self.write("verified.json", json.dumps([dict({"id": "inputs-1", "verdict": "confirmed", "severity": "S2"}, **finding)]))
        made = self.run_ledger("pass-open", "--offline", "--repo", "someone/thing", "--pr", "7", "--commit", A, "--size", "full",
                               "--attacker", "inputs", "--findings", path, "--evidence", folder).strip()
        return self.own_entries().get(made)["findings"][0]

    @unittest.skipUnless(os.path.realpath("/tmp") == "/private/tmp", "macOS: /tmp is a link to /private/tmp")
    def test_a_folder_given_by_its_short_name_and_written_by_its_real_one(self):
        real = os.path.realpath(tempfile.mkdtemp(dir="/tmp", prefix="rt-r3-"))
        try:
            os.makedirs(os.path.join(real, "repro"))
            with open(os.path.join(real, "repro", "test_x.py"), "w") as f:
                f.write("assert False\n")
            found = self.opened(real[len("/private"):], {"repro": real + "/repro/test_x.py", "run": f"python3 {real}/repro/test_x.py"})
        finally:
            os.remove(os.path.join(real, "repro", "test_x.py"))
            os.rmdir(os.path.join(real, "repro"))
            os.rmdir(real)
        self.assertEqual((found.get("repro"), found["run"]), ("repro/test_x.py", "python3 repro/test_x.py"),
                         "a path into the evidence is written as the place it has in the ledger")

    def test_another_folder_whose_name_starts_the_same(self):
        folder = self.red_team_folder()  # .../run
        said = f"the copy in {folder}-2/out.json is cut short"
        self.assertEqual(self.opened(folder, {"title": said})["title"], said, "C1: what was recorded isn't what the finding says")


class LostVersion(Case):
    """fixes-4. C2/C9: verify says that every copy has every entry when the only line that kept a run's files was cut off."""

    def test_a_lost_version_that_keeps_files_is_named(self):
        self.registry()
        self.write("claude/projects/p/s-1.jsonl", "{}\n")
        self.write("claude/architect/comparisons/2026-01-02-1/report.md", "what was found")
        with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=self.at("claude")):
            self.event("compare.run", {"run": "2026-01-02-1", "repo": "someone/thing", "differences": []})
            self.run_ledger("update", "--offline")
            shutil.rmtree(self.at("claude", "architect"))  # the ledger holds the files now
            [path] = glob.glob(self.at("conductor", "ledger", "entries", "*.jsonl"))
            with open(path, "rb") as f:
                lines = f.read().splitlines()
            self.assertIn(b'"files":{', lines[-1])
            with open(path, "wb") as f:  # the last write reached the disk in part
                f.write(b"\n".join(lines[:-1]) + b"\n" + lines[-1][:-40])
            told = self.run_ledger("verify", expect=1)
            self.assertIn("LACKS the line that names the files of agentops:", told)
            self.run_ledger("update", "--offline")  # the files say whose they are: the line is written again
            self.run_ledger("verify")
        [entry] = self.own_entries().entries()
        self.assertEqual(sorted(evidence.files_of(entry)), ["report.md"])


class AfterSlash(Case):
    """fixes-5. C4/C14: a file named after a lone / ("src/copy.py / src/move.py") isn't in the entry's files, so find --file leaves the entry out."""

    def found(self, area, wanted):
        self.registry()
        self.event("mutation.run", {"target": area, "repo": "someone/thing", "scored": 10, "caught": 9})
        self.run_ledger("update", "--offline")
        return [json.loads(ln)["area"] for ln in self.run_ledger("find", "--file", wanted, "--json").splitlines()]

    def test_two_files_with_a_slash_between_them(self):
        self.assertEqual(len(self.found("src/copy.py / src/move.py", "src/move.py")), 1, "C14: the entry names src/move.py")


if __name__ == "__main__":
    unittest.main()
