"""What decides whether a change needs a pass (decide.py), and which commits a completed one covers (passes.py, `ledger.py
check`), on made-up repositories in throwaway folders: real git, and entries that the real commands wrote.

Run: python plugins/conductor/scripts/test_pass.py
"""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import decide  # noqa: E402
import entries as en  # noqa: E402
import passes  # noqa: E402
from test_ledger import Case  # noqa: E402

LIST = decide.LIST
PLUGINS = os.path.dirname(os.path.dirname(HERE))


def skill_text(plugin, skill):
    with open(os.path.join(PLUGINS, plugin, "skills", skill, "SKILL.md"), encoding="utf-8") as f:
        return f.read()


FAULT = {"id": "contract-1", "verdict": "confirmed", "severity": "S2", "root_cause": "copy.py:2 takes the wrong row"}


class Repo(Case):
    """A repository with a list, a main branch, and a pull request's branch `work` cut from it."""
    made = None  # made once, then copied: (its folder, its first commit)

    def setUp(self):
        super().setUp()
        self.repo = self.at("repo")
        if not Repo.made:
            self.git("init", "-q", self.repo, folder=self.tmp)
            self.git("remote", "add", "origin", "https://github.com/someone/thing.git")
            base = self.commit({LIST: "src/copy.py\nsrc/clock/*\n", "src/copy.py": "one\ntwo\nthree\n", "src/clock/tick.py": "t\n",
                                "src/show.py": "print()\n", "docs/how.md": "how\n", "tests/test_copy.py": "assert True\n"})
            self.git("checkout", "-q", "-b", "work")
            kept = tempfile.mkdtemp()
            unittest.addModuleCleanup(shutil.rmtree, kept, ignore_errors=True)
            Repo.made = (shutil.copytree(self.repo, os.path.join(kept, "repo")), base)
        else:
            shutil.copytree(Repo.made[0], self.repo)
        self.base = Repo.made[1]
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)

    def git(self, *args, folder=None, data=None):
        r = subprocess.run(["git", "-C", folder or self.repo, *args], capture_output=True, input=data)
        self.assertEqual(r.returncode, 0, f"git {args}: {r.stderr.decode('utf-8', 'replace')}")
        return r.stdout.decode("utf-8", "replace").strip()

    def commit(self, files, message="x"):
        """Writes these files (None removes one) and commits them. Returns the commit."""
        for name, text in files.items():
            path = os.path.join(self.repo, *name.split("/"))
            if text is None:
                os.remove(path)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(text if isinstance(text, bytes) else text.encode("utf-8"))
        self.git("add", "-A", "-f")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def on_main(self, files):
        self.git("checkout", "-q", "main")
        made = self.commit(files)
        self.git("checkout", "-q", "work")
        return made

    def decide(self, *args, base="main", expect=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = decide.main(["--base", base, "--json", *args])
        self.said = err.getvalue()
        if code == 2:
            self.assertEqual((expect, out.getvalue()), (2, ""), self.said)
            return None
        d = json.loads(out.getvalue())
        self.assertEqual(code, 1 if d["pass"] == "needed" else 0)
        self.assertIn(expect, (None, d["pass"]), d)
        return d


class DecideTest(Repo):
    def test_a_small_change_to_a_listed_file_needs_a_small_pass(self):
        self.commit({"src/copy.py": "one\n2\nthree\n", "src/show.py": "print(1)\n" * 200, "docs/how.md": "that\n"})
        d = self.decide(expect="needed")
        self.assertEqual((d["size"], d["lines"], d["by_list"], d["by_new_file"], d["held"]), ("small", 2, ["src/copy.py"], [], True))
        self.assertEqual((d["base"], d["list"]), (self.base, LIST))

    def test_what_no_rule_names_needs_none(self):
        self.commit({"src/show.py": "print(1)\n", "docs/new.py": "x\n", "tests/new_tool.py": "x\n", "a/test_b.py": "x\n", "data.json": "{}\n",
                     "a/__init__.py": "x\n", ".github/workflows/checks.yml": "x\n"})
        d = self.decide(expect="not needed")
        self.assertEqual((d["by_list"], d["by_new_file"], d["size"], d["held"]), ([], [], None, False))
        self.assertEqual(d["if_asked"], {"files": ["src/show.py"], "size": "small", "lines": 2})

    def test_small_ends_after_fifty_lines(self):
        for lines, size in ((50, "small"), (51, "full")):
            self.commit({"src/copy.py": "one\ntwo\nthree\n" + "new\n" * lines})
            d = self.decide(expect="needed")
            self.assertEqual((d["size"], d["lines"]), (size, lines))

    def test_a_new_program_file_anywhere_needs_a_full_pass(self):
        """fuzz-2: one in .github/, vendor/ or third_party/ was passed over."""
        for name in ("tool.py", "dev/run.PS1", "rig/deep/down/box.ino", ".claude/hooks/hold.sh", ".github/scripts/release.py", "vendor/clock.py",
                     "lib/third_party/clock.c", "docs2/a.cpp", "src/clock/tock.py"):
            self.git("reset", "-q", "--hard", self.base)
            self.commit({name: "x\n"})
            d = self.decide(expect="needed")
            self.assertEqual((d["size"], d["by_list"], d["by_new_file"]), ("full", [], [name]))

    def test_the_list_is_read_at_the_base(self):
        self.commit({LIST: "# nothing\n", "src/copy.py": "x\n"})
        self.assertEqual(self.decide(expect="needed")["by_list"], ["src/copy.py"])

    def test_the_list_of_the_base_as_it_is_now(self):
        """A branch cut before the base had a file on its list is held to that list too."""
        self.commit({"src/show.py": "print(1)\n"})
        self.decide(expect="not needed")
        self.on_main({LIST: "src/show.py\n"})
        self.assertEqual(self.decide(expect="needed")["by_list"], ["src/show.py"])

    def test_a_repository_with_no_list_names_no_pass(self):
        self.on_main({LIST: None})
        self.git("reset", "-q", "--hard", "main")
        self.commit({LIST: "src/copy.py\n", "src/copy.py": "x\n", "tool.py": "x\n"})
        d = self.decide(expect="no list")
        self.assertEqual((d["held"], d["size"], d["list"], d["by_list"], d["by_new_file"]), (False, None, None, [], ["tool.py"]))
        self.assertEqual((d["if_asked"]["files"], d["if_asked"]["size"]), (["src/copy.py", "tool.py"], "full"))
        self.assertIn("One runs only when somebody asks for it", "\n".join(decide.told(d)))

    def test_what_the_base_did_meanwhile_is_not_the_changes_doing(self):
        self.commit({"src/show.py": "print(1)\n"})
        self.on_main({"src/copy.py": "other\n", "new.py": "x\n"})
        self.decide(expect="not needed")
        self.git("merge", "-q", "main", "-m", "m")
        self.decide(expect="not needed")

    def test_a_file_named_in_full_always_counts_and_a_pattern_leaves_out_tests_and_docs(self):
        self.on_main({LIST: "docs/how.md\ntests/*\nsrc/\n", "src/docs/a.md": "a\n"})
        self.git("reset", "-q", "--hard", "main")
        self.commit({"docs/how.md": "x\n", "tests/test_copy.py": "x\n", "src/docs/a.md": "x\n", "src/show.py": "x\n"})
        self.assertEqual(self.decide(expect="needed")["by_list"], ["docs/how.md", "src/show.py"])

    def test_a_folder_on_the_list_holds_everything_in_it_but_tests_and_docs(self):
        """fuzz-1: settings, data and a package's __init__.py were left out too, with "no pass is needed"."""
        held = ["rig/pins.csv", "rig/timing.yaml", "src/__init__.py", "src/limits.json", "src/vendor/clock.py"]
        others = ["rig/test_pins.csv", "src/notes.md", "src/notes.rst", "src/tests/limits.json"]
        self.on_main({LIST: "src/\nrig/*\n", **{n: "one\n" for n in held + others}})
        self.git("reset", "-q", "--hard", "main")
        self.commit({n: "two\n" for n in held + others})
        self.assertEqual(self.decide(expect="needed")["by_list"], held)
        self.on_main({LIST: "rig/*.yaml\n"})  # settings that a pattern names on purpose
        self.assertEqual(self.decide(expect="needed")["by_list"], ["rig/timing.yaml"])

    def test_how_a_list_may_be_written(self):
        text = "\ufeff# moves recordings\r\n\r\n  ./src/copy.py   # the copy step\r\n/src/cl?ck/*\r\nsrc/[x].py\nsrc/gone.py\r\n"
        self.on_main({LIST: text, "src/[x].py": "x\n", "src/x.py": "x\n"})
        self.git("reset", "-q", "--hard", "main")
        self.commit({n: "changed\n" for n in ("src/copy.py", "src/clock/tick.py", "src/[x].py", "src/x.py")})
        d = self.decide(expect="needed")
        self.assertEqual(d["by_list"], ["src/[x].py", "src/clock/tick.py", "src/copy.py"])
        self.assertEqual(d["notes"], ["the list's src/gone.py matches no file at the base: is it spelled right?"])

    def test_a_listed_file_that_is_renamed_removed_or_not_text(self):
        self.git("mv", "src/copy.py", "src/moved.py")
        self.commit({"src/clock/tick.py": None})
        d = self.decide(expect="needed")
        self.assertEqual((d["by_list"], d["by_new_file"], d["size"]), (["src/clock/tick.py", "src/copy.py"], ["src/moved.py"], "full"))
        self.git("reset", "-q", "--hard", self.base)
        self.commit({"src/copy.py": b"\0\1"})
        d = self.decide(expect="needed")
        self.assertEqual((d["size"], d["lines"]), ("full", None))  # git can't count its lines: not taken for a small change

    def test_names_that_are_hard_to_read_and_any_folder(self):
        names = ["src/clock/ü b.py", "src/clock/a,b (1).py"] + ([] if os.name == "nt" else ["src/clock/two\nlines.py", 'src/clock/"q"\\.py'])
        self.commit({n: "x\n" for n in names})
        os.chdir(os.path.join(self.repo, "docs"))
        self.git("config", "diff.relative", "true")
        self.git("config", "diff.renames", "copies")
        self.assertEqual(self.decide(expect="needed")["by_new_file"], sorted(names))

    def test_a_list_given_as_a_file(self):
        self.commit({"src/show.py": "x\n", "src/copy.py": "x\n"})
        d = self.decide("--list-file", self.write("list.txt", "src/show.py\n"), expect="needed")
        self.assertEqual((d["by_list"], d["list"]), (["src/show.py"], "file"))
        self.decide("--list-file", self.at("nowhere.txt"), expect=2)

    def test_it_says_when_it_cannot_tell(self):
        self.commit({"src/copy.py": "x\n"})
        self.decide(base="origin/main", expect=2)
        self.assertIn("origin/main isn't a commit that this repository has", self.said)
        self.decide("--head", "nothing", expect=2)
        self.decide("--repo-dir", self.tmp, expect=2)
        self.decide("--description", self.at("nowhere.md"), expect=2)
        self.git("checkout", "-q", "--orphan", "other")
        self.commit({"src/copy.py": "y\n"})
        self.decide(expect=2)
        self.assertIn("no commit in common", self.said)

    def test_a_base_that_holds_the_change_already_is_no_answer(self):
        """Its own branch, say, once that was pushed: nothing would seem to have changed."""
        self.commit({"src/copy.py": "x\n"})
        for base in ("work", "HEAD"):
            self.decide(base=base, expect=2)
            self.assertIn("holds", self.said)

    def test_what_is_not_committed_is_named(self):
        self.commit({"src/show.py": "x\n"})
        self.assertEqual(self.decide(expect="not needed")["notes"], [])
        self.write("repo/src/copy.py", "x\n")
        self.assertEqual(self.decide(expect="not needed")["notes"], ["there are changes that aren't committed, and they aren't counted here"])
        self.assertEqual(self.decide("--head", "HEAD~1", base="work", expect=2), None)

    def test_a_list_that_cannot_be_read_is_not_an_empty_one(self):
        self.commit({"src/copy.py": "x\n"})
        self.on_main({LIST: b"src/\xff.py\n"})
        self.decide(expect=2)
        self.git("checkout", "-q", "main")
        blob = self.git("hash-object", "-w", "--stdin", data=b"elsewhere.txt")
        self.git("update-index", "--cacheinfo", f"120000,{blob},{LIST}")
        self.git("commit", "-q", "-m", "a link")
        self.git("checkout", "-q", "-f", "work")
        self.decide(expect=2)
        self.assertIn("isn't a file of its own", self.said)

    def test_since_an_earlier_pass_only_what_changed_after_it_counts(self):
        done = self.commit({"src/copy.py": "a\n" * 90, "tool.py": "x\n" * 200})
        self.assertEqual(self.decide(expect="needed")["size"], "full")
        self.decide("--since", done, expect="not needed")
        self.commit({"src/show.py": "print(2)\n"})
        self.on_main({"src/clock/tick.py": "u\n"})
        self.git("merge", "-q", "main", "-m", "m")
        self.decide("--since", done, expect="not needed")  # what the base did to a listed file that this one leaves alone
        self.commit({"tool.py": "x\n" * 201})
        d = self.decide("--since", done, expect="needed")
        self.assertEqual((d["size"], d["lines"], d["by_list"], d["since"]), ("small", 1, ["tool.py"], done))
        self.commit({"other.py": "x\n"})
        d = self.decide("--since", done, expect="needed")
        self.assertEqual((d["size"], d["by_new_file"]), ("full", ["other.py"]))

    def test_since_an_earlier_pass_what_was_taken_back_counts(self):
        """Attacked as it was then: what is left of it now, nobody looked at."""
        done = self.commit({"src/copy.py": "one\ntwo\nthree\nfour\n", "tool.py": "x\n", "src/show.py": "print(2)\n"})
        self.commit({"src/copy.py": "one\ntwo\nthree\n"})
        self.assertEqual(self.decide("--since", done, expect="needed")["by_list"], ["src/copy.py"])
        self.git("reset", "-q", "--hard", done)
        self.commit({"tool.py": None})
        self.assertEqual(self.decide("--since", done, expect="needed")["by_list"], ["tool.py"])

    def test_the_answer_in_words(self):
        self.commit({"src/copy.py": "x\n"})
        r = subprocess.run([sys.executable, os.path.join(HERE, "decide.py"), "--base", "main", "--repo-dir", self.repo],
                           capture_output=True, text=True, encoding="utf-8")
        self.assertEqual((r.returncode, r.stdout.splitlines()), (1, ["a small pass is needed: 4 changed lines", "listed files it touches: src/copy.py"]))


class ReasonsTest(Repo):
    """The reasons instead of a pass, which "Checks run" gives."""

    def reasons(self, text, expect=None):
        """The whole answer, from a description in a file."""
        return self.decide("--description", self.write("body.md", text), expect=expect)

    def taken(self, text, on_list=("src/copy.py",), new_files=()):
        """The accepted reasons' files, and how many lines weren't accepted."""
        taken, refused = decide.reasons(text, list(on_list), list(new_files))
        self.assertTrue(all(r["why"] for r in refused))
        return [r["files"] for r in taken], len(refused)

    def test_a_reason_in_the_whole_answer(self):
        self.commit({"src/copy.py": "x\n"})
        d = self.reasons("\ufeff## Checks run\r\n\r\n- No pass: comments only\r\n", "excused")
        self.assertEqual((d["reasons"], d["size"], d["held"]),
                         ([{"line": "No pass: comments only", "reason": "comments only", "files": ["src/copy.py"]}], None, True))
        d = self.reasons("## Checks run\n\n- No pass: it is small\n", "needed")
        self.assertEqual((d["reasons"], d["refused"][0]["line"], d["size"]), ([], "No pass: it is small", "small"))
        self.reasons("", "needed")

    def test_a_listed_files_reasons(self):
        for line in ("No pass: a revert of #12", "- No pass: reverts abc1234", "- [x] **No pass:** comments only", "No pass: a change to comments only.",
                     "* No pass (`src/copy.py`): fixes red-team finding contract-1 (#12)", "No pass: a fix of the fault the red team recorded as `copy-step-3`",
                     "1. No pass (src/copy.py, src/other.py): Comments only", "No pass: fixes a fault\n  that the red team recorded, inputs-2"):
            self.assertEqual(self.taken(f"## Change\n\nx\n\n## Checks run\n\n{line}\n\n## Version\n\n1\n"), ([["src/copy.py"]], 0), line)
        for line in ("No pass: it is a small change", "No pass:", "No pass: comments and a small fix", "No pass: not a revert", "No pass (src/show.py): comments only",
                     "No pass: fixes a fault that the red team found", "No pass: fixes contract-1", "No pass (src/copy.py): can't be silently wrong: it only prints",
                     "No pass (src/copy.py) comments only", "[ ] No pass: comments only", "- [ ] No pass: comments only", "~~No pass: comments only~~",
                     "There is no pass: comments only", "> No pass: comments only", "No pass: <a revert, comments only>", "No pass (copy.py): comments only"):
            self.assertEqual(self.taken(f"## Checks run\n\n{line}\n")[0], [], line)

    def test_a_new_files_reason_names_it_and_says_why(self):
        new = ("tool.py", "dev/b (1).py")
        both = "No pass (tool.py): can't be silently wrong: it prints a table that a person reads\n\nNo pass (`dev/b (1).py`): cannot be silently wrong because it stops at the first error\n"
        self.assertEqual(self.taken("**Checks run**\n\n" + both, (), new), ([["tool.py"], ["dev/b (1).py"]], 0))
        self.assertEqual(self.taken("# Checks run\n" + both.split("\n")[0], (), new), ([["tool.py"]], 0))
        for line in ("No pass: can't be silently wrong: it prints a table that a person reads", "No pass (tool.py, `dev/b (1).py`): can't be silently wrong",
                     "No pass (tool.py, dev/b (1).py): a revert of #12", "No pass (tool.py): can't be silently wrong: trivial"):
            self.assertEqual(self.taken(f"## Checks run\n\n{line}\n", (), new), ([], 1), line)

    def test_a_reason_for_one_file_leaves_the_others(self):
        self.commit({"tool.py": "x\n" * 300, "src/copy.py": "one\ntwo\n3\n"})
        d = self.reasons("## Checks run\n- No pass (tool.py): can't be silently wrong: a person reads all it prints\n", "needed")
        self.assertEqual((d["size"], d["lines"]), ("small", 2))
        self.reasons("## Checks run\n- No pass: comments only\n", "needed")
        self.reasons("## Checks run\n- No pass (tool.py): can't be silently wrong: a person reads all it prints\n- No pass: comments only\n", "excused")

    def test_only_what_a_reader_sees_under_checks_run_counts(self):
        line = "No pass: comments only"
        for text in (line, f"## Change\n{line}\n## Checks run\nnone\n", f"## Checks run\nx\n## Notes\n{line}\n", f"## Checks run\n<!-- {line} -->\n",
                     f"## Checks run\n<!--\n{line}\n-->\n", f"## Checks run\n```\n{line}\n```\n", f"## Checks run\n````\n```\n{line}\n````\n",
                     f"## Checks run\n~~~\n```\n{line}\n", f"```\n## Checks run\n```\n{line}\n", f"<!--\n## Checks run\n-->\n{line}\n", "", f"### Checks run\nx\n## B\n{line}"):
            self.assertEqual(self.taken(text), ([], 0), text)
        for text in (f"## Checks run\r\n\r\n{line}\r\n", f"### Checks run:\n#### Tests\n{line}\n", f"## Checks run\n```\nx\n```\n{line}\n",
                     f"## Checks run\n<!-- a note --> {line}\n", f"## Checks run ##\n<!--\nx\n-->\n{line}"):
            self.assertEqual(self.taken(text), ([["src/copy.py"]], 0), text)


class CoverageTest(Repo):
    """Which commits a completed pass covers. The first three tests are the plan's C1."""

    def open(self, *more, findings=(), base="main"):
        path = self.write("found.json", json.dumps(list(findings)))
        return self.run_ledger("pass-open", "--pr", "7", "--commit", "HEAD", "--base", base, "--size", "small", "--attacker", "all:opus",
                               "--findings", path, "--offline", *more).strip()

    def complete(self, name, *more, expect=0):
        return self.run_ledger("pass-complete", name, "--final", "HEAD", "--first", "7/10", "--fresh", "6/10", "--offline", *more, expect=expect)

    def covered(self, commit, yes, *more):
        said = self.run_ledger("check", "--pr", "7", "--commit", commit, *more, expect=0 if yes else 1)
        self.assertTrue(said.startswith("covered: " if yes else "not covered: "), said)
        return said

    def none(self):
        return ("--fix-attack", self.write("none.json", "[]"))

    def test_c1_a_fix_to_a_held_file_uncovers_the_attacked_commit(self):
        attacked = self.commit({"src/copy.py": "x\n"})
        name = self.open(findings=[FAULT])
        self.covered("HEAD", False)
        fix = self.commit({"src/copy.py": "y\n", "tests/test_copy.py": "assert 1\n"})
        final = self.commit({"tests/test_copy.py": "assert 2\n"})
        self.complete(name, "--fix", "contract-1=" + fix, *self.none())
        self.assertIn("not the same there: src/copy.py", self.covered(attacked, False))
        self.covered(final, True)
        self.covered(fix, True)  # the held files are the final ones there too

    def test_c1_with_no_fix_or_only_new_tests_the_attacked_commit_is_covered(self):
        attacked = self.commit({"src/copy.py": "x\n", "tool.py": "x\n"})
        name = self.open()
        self.complete(name)
        self.covered(attacked, True)
        attacked = self.commit({"src/copy.py": "z\n"})
        self.covered(attacked, False)
        name = self.open()
        final = self.commit({"tests/test_copy.py": "assert 1\n"})
        self.complete(name)
        self.assertIn("the files it answers for are the same at both", self.covered(attacked, True))
        self.covered(final, True)

    def test_c1_a_later_merge_that_leaves_the_held_files_alone(self):
        self.commit({"src/copy.py": "x\n", "tool.py": "x\n"})
        self.complete(self.open())
        self.on_main({"src/show.py": "print(9)\n", "src/clock/tick.py": "u\n", "another.py": "x\n"})
        self.git("merge", "-q", "main", "-m", "m")
        self.covered("HEAD", True)  # though main changed a listed file, and added a program file, of its own

    def test_a_merge_that_changes_a_held_file(self):
        self.commit({"src/copy.py": "one\ntwo\nthree\nfour\n"})
        self.complete(self.open())
        self.on_main({"src/copy.py": "zero\none\ntwo\nthree\n"})
        self.git("merge", "-q", "main", "-m", "m")
        self.assertIn("not the same there: src/copy.py", self.covered("HEAD", False))

    def test_a_later_change(self):
        self.commit({"src/copy.py": "x\n"})
        self.complete(self.open())
        self.commit({"src/show.py": "print(2)\n", "docs/how.md": "x\n", "tests/test_copy.py": "assert 3\n"})
        self.covered("HEAD", True)
        kept = self.git("rev-parse", "HEAD")
        for files in ({"src/copy.py": "w\n"}, {"src/clock/tick.py": "w\n"}, {"new.py": "w\n"}, {"src/copy.py": None}, {"src/copy.py": "one\ntwo\nthree\n"}):
            self.commit(files)
            self.assertIn("not the same there: " + list(files)[0], self.covered("HEAD", False))
            self.git("reset", "-q", "--hard", kept)
        self.git("update-index", "--chmod=+x", "src/copy.py")
        self.git("commit", "-q", "-m", "mode")
        self.covered("HEAD", False)

    def test_a_pass_nobody_had_to_make_answers_for_every_program_file(self):
        """In a repository with no list, or on a change that no rule holds."""
        for files in ({LIST: None}, {LIST: "src/copy.py\n"}):
            self.git("checkout", "-q", "main")
            self.git("reset", "-q", "--hard", self.base)
            self.commit(files)
            self.git("checkout", "-q", "-B", "work")
            self.commit({"src/show.py": "print(3)\n", "README.md": "x\n"})
            name = self.open()
            self.complete(name)
            self.assertEqual(self.own_entries().get(name)["held"]["scope"], "asked")
            self.commit({"README.md": "y\n"})
            self.covered("HEAD", True)
            self.commit({"src/clock/tick.py": "v\n"})
            self.covered("HEAD", False)

    def test_a_pass_that_holds_no_file_covers_its_final_commit_alone(self):
        """inputs-1: with nothing to compare, nothing differed, and every commit was covered."""
        attacked = self.commit({"Makefile": "all: x\n", "db/schema.sql": "x\n"})
        name = self.open(findings=[FAULT])
        self.assertIn("will cover its final commit and no other", self.said)
        self.assertEqual(self.own_entries().get(name)["held"]["files"], {})
        final = self.commit({"db/schema.sql": "y\n"})
        self.complete(name, "--fix", "contract-1=" + final, *self.none())
        self.covered(final, True)
        self.assertIn("it answers for no file", self.covered(attacked, False))
        self.commit({"db/schema.sql": "z\n" * 500})
        self.covered("HEAD", False)

    def test_once_the_base_has_no_list_a_pass_holds_more_and_not_less(self):
        self.commit({"src/copy.py": "x\n", "src/show.py": "print(3)\n"})
        self.complete(self.open())
        self.commit({"docs/how.md": "x\n"})
        self.covered("HEAD", True)
        self.on_main({LIST: None})
        self.assertIn("not the same there: src/show.py", self.covered("HEAD", False))

    def test_once_the_pull_request_is_merged(self):
        self.commit({"src/copy.py": "x\n"})
        self.complete(self.open())
        final = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "work", "-m", "m")
        self.git("checkout", "-q", "work")
        self.covered("HEAD", True)
        self.commit({"docs/how.md": "w\n"})
        self.covered("HEAD", True)
        self.commit({"src/clock/tick.py": "w\n"})  # pushed after the merge: main holds the pass's own files by now
        self.covered("HEAD", False)
        self.covered(final, True)

    def test_a_commit_from_before_the_attacked_one_once_the_pull_request_is_merged(self):
        other = self.commit({"src/clock/tick.py": "x\n"})
        same = self.commit({"src/clock/tick.py": "t\n", "src/copy.py": "x\n"})
        self.commit({"docs/how.md": "x\n"})
        self.complete(self.open())
        self.covered(same, True)
        self.git("branch", "-f", "main", "HEAD")
        self.covered(same, True)
        self.assertIn("not the same there: src/clock/tick.py, src/copy.py", self.covered(other, False))

    def test_a_pass_completed_against_another_branch_than_it_was_opened(self):
        self.git("checkout", "-q", "-b", "below")
        self.commit({"src/clock/tick.py": "below\n"})
        self.git("checkout", "-q", "-B", "work")
        self.commit({"src/copy.py": "x\n"})
        name = self.open(base="below")
        done = self.complete(name, "--base", "main").strip()
        held = self.own_entries().get(done)["held"]
        self.assertEqual((held["ref"], held["base"], sorted(held["files"])), ("refs/heads/main", self.base, ["src/clock/tick.py", "src/copy.py"]))
        self.covered("HEAD", True)

    def test_a_pass_that_was_asked_for_stays_one(self):
        """A listed file that changes while it runs doesn't take the others out of it."""
        self.commit({"src/show.py": "print(3)\n"})
        name = self.open()
        self.commit({"src/copy.py": "x\n"})
        done = self.complete(name).strip()
        held = self.own_entries().get(done)["held"]
        self.assertEqual((held["scope"], sorted(held["files"])), ("asked", ["src/copy.py", "src/show.py"]))
        self.commit({"src/show.py": "print(4)\n"})
        self.covered("HEAD", False)

    def test_a_pull_request_that_goes_into_another_branch_now(self):
        """One built on another's branch, which has been merged since: --base says so."""
        self.git("checkout", "-q", "-b", "below")
        self.commit({"src/clock/tick.py": "below\n"})
        self.git("checkout", "-q", "-B", "work")
        self.commit({"src/copy.py": "x\n"})
        self.complete(self.open(base="below"))
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--squash", "below")
        self.git("commit", "-q", "-m", "squashed")
        self.on_main({"src/clock/tock.py": "x\n"})
        self.git("merge", "-q", "main", "-m", "m")
        self.assertIn("src/clock/tock.py (against refs/heads/below)", self.covered("HEAD", False))
        self.covered("HEAD", True, "--base", "main")
        self.git("branch", "-D", "below")
        self.assertIn("can't be looked up here", self.covered("HEAD", False))

    def test_a_small_pass_on_what_changed_after_an_earlier_one(self):
        attacked = self.commit({"src/copy.py": "x\n", "tool.py": "x\n"})
        first = self.open()
        self.complete(first)
        self.commit({"src/copy.py": "x\ny\n"})
        self.run_ledger("pass-open", "--pr", "7", "--commit", "HEAD", "--base", "main", "--since", "HEAD", "--size", "small", "--attacker", "all",
                        "--findings", self.write("found.json", "[]"), "--offline", expect=2)
        self.assertIn("which no completed pass covers", self.said)
        second = self.open("--since", attacked)
        self.covered("HEAD", False)
        self.complete(second)
        self.covered("HEAD", True)
        self.covered(attacked, True)
        self.run_ledger("correct", first, "--void", "--note", "another repository's", "--offline")
        self.assertIn("it attacked only what changed since " + attacked[:12], self.covered("HEAD", False))

    def later_pass(self, first, base, unattacked):
        """A pass on what changed after `first` is refused, for a file that the pull request had changed by then and that the
        pass before doesn't answer for. A whole one isn't. fixes-1: one more line in that file, and it was taken."""
        for files, named in (({"src/copy.py": "x\ny\n"}, False), ({unattacked: "never attacked\n" * 200 + "but for this line\n"}, True)):
            self.commit(files)
            self.assertIn(unattacked, self.covered("HEAD", False, "--base", base))
            d = self.decide("--since", first, base=base)
            self.assertEqual(unattacked in d["by_list"] + d["by_new_file"], named)
            self.refused_then_whole(first, base, unattacked)

    def refused_then_whole(self, first, base, unattacked):
        given = ["pass-open", "--pr", "7", "--commit", "HEAD", "--base", base, "--size", "small", "--attacker", "all:opus", "--findings",
                 self.write("found.json", "[]"), "--offline"]
        self.run_ledger(*given, "--since", first, expect=2)
        self.assertIn(f"doesn't answer for {unattacked}", self.said)
        self.complete(self.run_ledger(*given).strip())
        self.covered("HEAD", True, "--base", base)

    def test_a_later_pass_and_a_file_that_the_base_listed_after_the_earlier_one(self):
        """lifecycle-1: check said covered, and nobody had attacked src/show.py."""
        first = self.commit({"src/copy.py": "x\n", "src/show.py": "never attacked\n" * 200})
        self.complete(self.open())
        self.on_main({LIST: "src/copy.py\nsrc/clock/*\nsrc/show.py\n"})
        self.later_pass(first, "main", "src/show.py")

    def test_a_later_pass_on_a_pull_request_that_goes_into_another_branch_now(self):
        self.git("checkout", "-q", "-b", "below")
        self.commit({"src/clock/tick.py": "never attacked\n" * 200})
        self.git("checkout", "-q", "-B", "work")
        first = self.commit({"src/copy.py": "x\n"})
        self.complete(self.open(base="below"))
        self.later_pass(first, "main", "src/clock/tick.py")

    def test_a_later_pass_when_the_list_grows_while_it_runs(self):
        first = self.commit({"src/copy.py": "x\n", "src/show.py": "print('never attacked')\n"})
        self.complete(self.open())
        self.commit({"src/copy.py": "x\ny\n"})
        name = self.open("--since", first)
        self.on_main({LIST: "src/copy.py\nsrc/show.py\n"})
        self.complete(name)
        self.assertIn("doesn't answer for src/show.py", self.covered("HEAD", False))

    def test_later_passes_and_what_they_attacked_themselves(self):
        """A file that is new on the list, and one that a fix made, count as attacked when all that the pull request did to
        them came after the earlier pass."""
        first = self.commit({"src/copy.py": "x\n", "tool.py": "x\n"})
        self.complete(self.open())
        self.on_main({LIST: "src/copy.py\nsrc/show.py\n"})
        second = self.commit({"src/show.py": "print(2)\n"})
        name = self.open("--since", first, findings=[FAULT])
        self.assertEqual(self.own_entries().get(name)["held"]["left"], {"since": first, "files": ["src/copy.py", "tool.py"]})
        third = self.commit({"made.py": "x\n"})
        self.complete(name, "--fix", "contract-1=" + third, *self.none())
        self.covered(third, True)
        self.covered(second, False)
        self.commit({"tool.py": "y\n"})
        self.complete(self.open("--since", third))  # it leaves made.py and src/show.py to the second, and src/copy.py to the first
        self.covered("HEAD", True)

    def test_a_later_pass_has_to_say_what_it_left_out(self):
        first = self.commit({"src/copy.py": "x\n"})
        self.complete(self.open())
        second = self.commit({"src/copy.py": "y\n"})
        self.run_ledger("pass-open", "--pr", "7", "--commit", "HEAD", "--since", first, "--size", "small", "--attacker", "all", "--findings",
                        self.write("found.json", "[]"), "--offline", expect=2)
        self.assertIn("--since needs --base", self.said)
        self.commit({"src/clock/tick.py": "v\n"})
        name = self.open("--since", first)
        self.complete(name)
        self.covered("HEAD", True)
        held = dict(self.own_entries().get(name)["held"])
        for left in (None, [], {"since": second, "files": []}, {"since": first}, {"since": first, "files": [1]}):
            self.run_ledger("correct", name, "--set-file", self.write("c.json", json.dumps({"held": dict(held, left=left)})), "--note", "n",
                            "--offline", expect=2)
        # once the commit it attacked from is corrected, the completed entry goes by the wrong one
        change = self.write("c.json", json.dumps({"since": second}))
        again = self.run_ledger("correct", name, "--set-file", change, "--note", "n", "--offline").strip()
        self.assertEqual(self.own_entries().get(again)["held"]["left"], {"since": second, "files": ["src/copy.py"]})
        self.assertIn("doesn't say what that leaves to an earlier pass", self.covered("HEAD", False))

    def test_a_later_pass_leaves_a_file_that_a_merge_kept_as_it_was(self):
        """main changed src/show.py and listed it; the merge kept this branch's own. It is the pull request's doing now, though
        it hasn't touched it since the earlier pass, nor before."""
        first = self.commit({"src/copy.py": "x\n"})
        self.complete(self.open())
        self.on_main({LIST: "src/copy.py\nsrc/show.py\n", "src/show.py": "print(7)\n"})
        self.git("merge", "-q", "-s", "ours", "main", "-m", "m")
        self.refused_then_whole(first, "main", "src/show.py")

    def test_what_cannot_be_looked_up_is_a_no(self):
        self.commit({"src/copy.py": "x\n"})
        self.complete(self.open())
        final = self.git("rev-parse", "HEAD")
        self.assertIn("can't be looked up here", self.covered("c" * 40, False))
        os.chdir(self.tmp)
        self.run_ledger("check", "--repo", "someone/thing", "--pr", "7", "--commit", final)
        said = self.run_ledger("check", "--repo", "someone/thing", "--pr", "7", "--commit", self.base, expect=1)
        self.assertIn("can't be looked up here", said)

    def test_the_attacked_commit_outside_the_checkout(self):
        """The entries themselves say what the held files were there."""
        for fix in (False, True):
            attacked = self.commit({"src/copy.py": f"x{fix}\n"})
            name = self.open(findings=[FAULT] if fix else [])
            final = self.commit({"src/copy.py": "y\n"} if fix else {"tests/test_copy.py": "assert 1\n"})
            self.complete(name, *(("--fix", "contract-1=" + final, *self.none()) if fix else ()))
            os.chdir(self.tmp)
            said = self.run_ledger("check", "--repo", "someone/thing", "--pr", "7", "--commit", attacked, expect=1 if fix else 0)
            self.assertIn("not the same there: src/copy.py" if fix else "the files it answers for are the same at both", said)
            os.chdir(self.repo)

    def test_a_file_that_a_fix_made_outside_the_checkout(self):
        attacked = self.commit({"src/copy.py": "x\n"})
        name = self.open()
        self.commit({"made.py": "x\n"})
        self.complete(name)
        os.chdir(self.tmp)
        said = self.run_ledger("check", "--repo", "someone/thing", "--pr", "7", "--commit", attacked, expect=1)
        self.assertIn("not the same there: made.py", said)

    def test_passes_that_rest_on_each_other_cover_nothing(self):
        """Corrections can make a ring of them."""
        def entry(i, kind, commit, after, **more):
            held = {"base": self.base, "ref": "main", "scope": "rules", "files": {"a.py": "100644 1"}, "left": {"since": after, "files": []}}
            return en.sealed(dict({"id": i, "at": "2026-01-02T03:04:05Z", "writer": "w-1", "plugin": "conductor", "kind": kind, "repo": "a/b", "pr": 1,
                                   "commit": commit, "held": held}, **more))
        score, rows = {"caught": 1, "planted": 1}, []
        for n, commit, since in ((1, "a" * 40, "b" * 40), (2, "b" * 40, "c" * 40), (3, "c" * 40, "a" * 40)):
            rows += [entry(f"p{n}", passes.OPENED, commit, since, size="small", attackers=[{"lens": "all"}], findings=[], since=since),
                     entry(f"q{n}", passes.COMPLETED, commit, since, attacked=commit, fixes=[], planted={"first": score, "fresh": score}, **{"pass": f"p{n}"})]
        self.assertFalse(passes.check(en.Ledger(rows), "a/b", 1, "a" * 40)[0])
        rows[4:] = [en.sealed({k: v for k, v in rows[4].items() if k not in ("since", "sum")}), rows[5]]  # the third attacked the whole change
        self.assertEqual(passes.check(en.Ledger(rows), "a/b", 1, "a" * 40)[0], True)

    def test_a_file_that_a_merge_during_the_pass_made_a_new_one(self):
        """main removed a program file that this pull request changed, so once main is merged it is the pull request's own."""
        self.on_main({"src/show.py": None})
        self.commit({"src/show.py": "print(5)\n", "src/copy.py": "x\n"})
        attacked = self.git("rev-parse", "HEAD")
        name = self.open()
        self.git("merge", "-q", "-s", "ours", "main", "-m", "m")
        self.complete(name)
        self.covered(attacked, True)

    def test_a_base_that_holds_the_commit_or_is_not_there(self):
        self.commit({"src/copy.py": "x\n"})
        found = self.write("found.json", "[]")
        for base, why in (("work", "holds"), ("HEAD", "holds"), ("origin/main", "isn't a commit that this repository has")):
            self.run_ledger("pass-open", "--pr", "7", "--commit", "HEAD", "--base", base, "--size", "small", "--attacker", "all", "--findings", found,
                            "--offline", expect=2)
            self.assertIn(why, self.said)
        self.assertFalse(os.path.exists(self.at("conductor", "ledger", "entries")) and len(self.own_entries()))

    def test_a_base_named_by_its_distance_is_kept_as_a_commit(self):
        """HEAD~1 is another commit after the next one is made."""
        self.commit({"src/copy.py": "x\n"})
        name = self.open(base="HEAD~1")
        self.assertEqual(self.own_entries().get(name)["held"]["ref"], self.base)
        self.complete(name)
        self.commit({"src/clock/tick.py": "v\n"})
        self.commit({"docs/how.md": "v\n"})
        self.covered("HEAD", False)

    def test_an_attack_on_the_fixes_is_part_of_a_pass_that_made_some(self):
        self.commit({"src/copy.py": "x\n"})
        name = self.open(findings=[FAULT])
        fix = self.commit({"src/copy.py": "y\n"})
        self.complete(name, "--fix", "contract-1=" + fix, expect=2)
        self.assertIn("doesn't say what an attack on its fixes found", self.said)
        second = [dict(FAULT, id="fixes-1"), dict(FAULT, id="fixes-2", severity="S4"), dict(FAULT, id="fixes-3", verdict="rejected")]
        attack = ("--fix-attack", self.write("fixes.json", json.dumps({"findings": second})))
        self.complete(name, "--fix", "contract-1=" + fix, *attack, expect=2)
        self.assertIn("fixes-1 (S2, confirmed) has no fix", self.said)
        again = self.commit({"src/copy.py": "z\n"})
        done = self.complete(name, "--fix", "contract-1=" + fix, "--fix", "fixes-1=" + again, *attack).strip()
        entry = self.own_entries().get(done)
        self.assertEqual((entry["counts"], entry["follow_up"]), ({"fix attacks": 1, "fix attack findings": 3, "fix attack confirmed": 2, "reviews": 0}, ["fixes-2"]))
        self.covered("HEAD", True)
        self.covered(fix, False)
        self.assertIn(f"1 confirmed, 1 fixed here ({fix[:7]}). One attack on the fixes: 2 confirmed, 1 fixed here ({again[:7]}). 1 listed for a follow-up.",
                      self.run_ledger("pass-lines", name))
        # a small one can't take a serious one's name, and hide it
        self.complete(name, "--fix-attack", self.write("bad.json", json.dumps([dict(FAULT, severity="S4")])), expect=2)
        self.assertIn("two findings are called contract-1", self.said)
        for bad in ('[{"id": "contract-1", "verdict": "rejected"}]', '[{"id": "x-1"}]', '{"found": 1}'):
            self.complete(name, "--fix", "contract-1=" + fix, "--fix-attack", self.write("bad.json", bad), expect=2)

    def test_faults_that_attackers_left_out(self):
        """Under the ids that the skill gives them, in a pass where both attacks left some out. Were they all called
        left-out-1, the ledger would refuse the pass."""
        skill = skill_text("conductor", "pass")
        shapes = [re.search(p, skill).group(1) for p in (r"\*\*The id\*\* of each is `([^`]+)`", r"with ids `([^`]+)`")]
        first = [shapes[0].replace("<lens>", lens).replace("<n>", n) for lens in ("contract", "inputs") for n in "12"]
        second = [shapes[1].replace("<n>", n) for n in "12"]
        self.commit({"src/copy.py": "x\n"})
        name = self.open(findings=[FAULT, dict(FAULT, id="inputs-1", severity="S4")] + [dict(FAULT, id=i, severity="S3") for i in first])
        fix = self.commit({"src/copy.py": "y\n"})
        attack = [dict(FAULT, id="fixes-1", verdict="rejected")] + [dict(FAULT, id=i, severity="S3") for i in second]
        done = self.complete(name, "--fix", "contract-1=" + fix, "--fix-attack", self.write("fixes.json", json.dumps(attack))).strip()
        self.assertEqual(sorted(self.own_entries().get(done)["follow_up"]), sorted(["inputs-1", *first, *second]))
        self.covered("HEAD", True)
        self.complete(name, "--fix", "contract-1=" + fix, "--fix-attack", self.write("bad.json", json.dumps([dict(FAULT, id=first[0], severity="S3")])), expect=2)
        self.assertIn(f"two findings are called {first[0]}", self.said)

    def test_a_fix_is_a_commit_made_after_the_attack(self):
        """contract-1: an uncommitted fix, with --fix contract-1=HEAD, completed the pass with the fault still in it."""
        earlier = self.commit({"src/copy.py": "w\n"})
        attacked = self.commit({"src/copy.py": "x\n"})
        name = self.open(findings=[FAULT])
        self.complete(name, "--fix", "contract-1=HEAD", *self.none(), expect=2)
        self.assertIn("the very commit that was attacked", self.said)
        self.git("checkout", "-q", "-b", "aside")
        aside = self.commit({"src/copy.py": "y\n"})
        self.git("checkout", "-q", "work")
        fix = self.commit({"src/copy.py": "z\n"})
        for wrong, why in ((attacked, "the very commit"), (earlier, "holds that one already"), (aside, "doesn't hold that one here"), ("c" * 40, "doesn't hold")):
            self.complete(name, "--fix", "contract-1=" + wrong, "--fix", "contract-1=" + fix, *self.none(), expect=2)
            self.assertIn(why, self.said)
        done = self.complete(name, "--fix", "contract-1=" + fix, *self.none()).strip()
        self.covered("HEAD", True)
        for wrong in (attacked, aside):
            change = self.write("c.json", json.dumps({"fixes": [{"finding": "contract-1", "commit": wrong}]}))
            self.run_ledger("correct", done, "--set-file", change, "--note", "n", "--offline", expect=2)
        os.chdir(self.tmp)
        self.run_ledger("correct", done, "--set-file", change, "--note", "n", "--offline", expect=2)
        self.assertIn("can't be told here", self.said)
        self.run_ledger("correct", done, "--set-file", self.write("c.json", '{"cost_usd": 9}'), "--note", "n", "--offline")  # needs no checkout

    def test_a_fault_that_planting_bugs_brought_to_light(self):
        """It joins the attack's findings by a correction of the opening, as the skill says, and is held to the same rules."""
        attacked = self.commit({"src/copy.py": "x\n"})
        name = self.open()
        change = self.write("found.json", json.dumps({"findings": [dict(FAULT, id="planted-1")]}))
        self.run_ledger("correct", name, "--set-file", change, "--note", "found by planting bugs", "--offline")
        self.complete(name, expect=2)
        self.assertIn("planted-1 (S2, confirmed) has no fix", self.said)
        fix = self.commit({"src/copy.py": "y\n"})
        self.complete(name, "--fix", "planted-1=" + fix, *self.none())
        self.covered("HEAD", True)
        self.covered(attacked, False)
        self.assertIn("1 confirmed, 1 fixed here", self.run_ledger("pass-lines", name))

    def test_a_corrected_final_commit_brings_its_own_files(self):
        self.commit({"src/copy.py": "x\n"})
        name = self.open()
        mistaken = self.git("rev-parse", "HEAD")
        done = self.complete(name).strip()
        right = self.commit({"src/copy.py": "y\n"})
        later = self.commit({"docs/how.md": "y\n"})
        self.run_ledger("correct", done, "--set-file", self.write("c.json", json.dumps({"commit": right})), "--note", "mistyped", "--offline")
        self.covered(right, True)
        self.covered(later, True)
        self.covered(mistaken, False)

    def test_held_files_that_make_no_sense_cover_nothing(self):
        self.commit({"src/copy.py": "x\n"})
        name = self.open()
        done = self.complete(name).strip()
        for held in ("all", {"files": {}}, {"base": self.base, "ref": "main", "scope": "all", "files": {}}, {"base": "x", "ref": "main", "scope": "rules", "files": {}},
                     {"base": self.base, "ref": "main", "scope": "rules", "files": {"a": None}}, {"base": self.base, "ref": "main", "scope": "rules", "files": ["a"]}):
            for entry in (name, done):
                self.run_ledger("correct", entry, "--set-file", self.write("c.json", json.dumps({"held": held})), "--note", "n", "--offline",
                                expect=2)


    def test_the_two_lines_for_checks_run(self):
        attacked = self.commit({"src/copy.py": "x\n"})[:7]
        name = self.open("--attacker", "contract", findings=[FAULT, dict(FAULT, id="inputs-1", severity="S3"), dict(FAULT, id="inputs-2", verdict="rejected")])
        self.run_ledger("pass-lines", name, expect=2)
        fix = self.commit({"src/copy.py": "y\n"})
        final = self.commit({"tests/test_copy.py": "assert 1\n"})[:7]
        self.complete(name, "--fix", "contract-1=" + fix, "--after", "10/10", *self.none())
        self.assertEqual(self.run_ledger("pass-lines", name).splitlines(), [
            f"Red team ({attacked}): 2 attackers, 2 confirmed, 1 fixed here ({fix[:7]}). One attack on the fixes: none confirmed. 1 listed for a follow-up. "
            "No architect review of the final version.",
            f"Planted bugs ({final}): 7 of 10 caught at first, 10 of 10 after new tests; fresh batch 6 of 10."])
        asks = self.open(findings=[{"id": "contract-2", "verdict": "needs-human", "severity": "S3"}])
        self.complete(asks)
        self.assertIn("1 attacker, none confirmed. 1 waits for the owner.", self.run_ledger("pass-lines", asks))
        clean = self.open(findings=[])
        self.complete(clean)
        self.assertEqual(self.run_ledger("pass-lines", clean).splitlines(), [
            f"Red team ({final}): 1 attacker, none confirmed. No architect review of the final version.", f"Planted bugs ({final}): 7 of 10 caught at first; fresh batch 6 of 10."])


STAGED = """# what needs an attack
# at once: new program files in src/
# at once: more than 10 changed lines
src/show.py
# area: the clock
src/clock/*
# Area:  the  Copy
src/copy.py   # moves recordings
# area: the clock
tools/*
"""


class Staged(Repo):
    """A repository whose list leaves small changes for the release."""

    def setUp(self):
        super().setUp()
        self.list(STAGED)

    def list(self, text):
        self.git("checkout", "-q", "main")
        self.start = self.commit({LIST: text})
        self.git("checkout", "-q", "-B", "work")


class StagesTest(Staged):
    def test_a_small_change_waits_and_a_large_one_does_not(self):
        for lines, answer in ((10, "at the release"), (11, "needed")):
            self.commit({"src/copy.py": "one\ntwo\nthree\n" + "new\n" * lines, "docs/how.md": "x\n" * 99})
            d = self.decide(expect=answer)
            self.assertEqual((d["lines"], d["size"], d["held"]), (lines, "small" if answer == "needed" else None, True))

    def test_what_the_pull_request_has_to_say(self):
        self.commit({"src/copy.py": "x\n", "src/clock/tick.py": "y\n", "src/show.py": "z\n"})
        d = self.decide(expect="at the release")
        self.assertEqual(d["areas"], ["other listed files", "the clock", "the Copy"])
        self.assertIn("\nAttack left for the release: other listed files; the clock; the Copy\n", "\n".join(decide.told(d)) + "\n")

    def test_a_new_program_file(self):
        """In the folder it is attacked at once, on the list or not; outside, only a listed one counts, by its lines."""
        for name, lines, answer in (("src/new.py", 1, "needed"), ("src/clock/new.py", 1, "needed"), ("dev/new.py", 999, "not needed"),
                                    ("src2/new.py", 999, "not needed"), ("tools/new.py", 10, "at the release"), ("tools/new.py", 11, "needed")):
            with self.subTest(name=name, lines=lines):
                self.git("reset", "-q", "--hard", self.start)
                self.commit({name: "x\n" * lines})
                self.decide(expect=answer)

    def test_lines_that_git_cannot_count_do_not_wait(self):
        self.commit({"src/clock/tick.py": b"\x00\x01"})
        self.decide(expect="needed")

    def test_every_pass_is_small_when_the_list_says_so(self):
        self.list("# size: small\nsrc/copy.py\n")
        self.commit({"src/copy.py": "x\n" * 400, "tool.py": "x\n"})
        d = self.decide(expect="needed")
        self.assertEqual((d["size"], d["by_new_file"], d["if_asked"]["size"]), ("small", ["tool.py"], "small"))

    def test_each_setting_loosens_its_own_rule_only(self):
        changes = ({"src/copy.py": "x\n"}, {"dev/new.py": "x\n"})
        for text, answers in (("src/copy.py\n# area: a\n", ("needed", "needed")), ("# at once: more than 10 changed lines\nsrc/copy.py\n", ("at the release", "needed")),
                              ("# at once: new program files in src/\nsrc/copy.py\n", ("needed", "not needed"))):
            self.list(text)
            for files, answer in zip(changes, answers):
                with self.subTest(text=text, files=files):
                    self.git("reset", "-q", "--hard", self.start)
                    self.commit(files)
                    self.decide(expect=answer)

    def test_a_line_that_cannot_be_read_means_more_attacks_not_fewer(self):
        for line in ("# at once: new files in src/", "# at once: new program files in src", "# at once: more than ten changed lines",
                     "# at once: more than 150 lines", "# at once:", "# size: tiny", "# at once: new program files in scr/"):
            with self.subTest(line=line):
                self.list(line + "\nsrc/copy.py\n")
                self.commit({"src/copy.py": "x\n", "dev/new.py": "x\n"})
                d = self.decide(expect="needed")
                self.assertEqual((d["by_list"], d["by_new_file"], d["size"]), (["src/copy.py"], ["dev/new.py"], "full"))
                self.assertEqual(len([n for n in d["notes"] if "can't be read" in n or "spelled right" in n]), 1, d["notes"])

    def test_a_line_that_cannot_be_read_beside_good_ones(self):
        """inputs-1: the good ones were kept, so what the bad one named got no attack. contract-2: most ways to mistype one
        made it a plain comment, without a note."""
        good = "# at once: new program files in src/\n# at once: more than 10 changed lines\n"
        for line in ("# at once: new program file in tools/", "# at once: new program files in tools", "# at once: new program files in tools/ # ours",
                     "# at once new program files in tools/", "# at-once: new program files in tools/", "#at_once: new program files in tools/",
                     "# At once, new program files in tools/", "# atonce: new program files in tools/", "# new program files in tools/",
                     "src/clock/*  # at once: new program files in tools/", "src/clock/*# at once: new program files in tools/",
                     "at once: new program files in tools/", "// at once: new program files in tools/",
                     "at once new files in tools/", "At once - tools/", "at-once more than 5 lines", "# at once: new program files in ../tools/", "# at once: more than 5 lines", "# at once; more than 5 changed lines"):
            with self.subTest(line=line):
                self.list(good + line + "\nsrc/copy.py\n")
                self.commit({"src/copy.py": "x\n", "tools/new.py": "x\n"})
                d = self.decide(expect="needed")
                self.assertEqual((d["by_list"], d["by_new_file"]), (["src/copy.py"], ["tools/new.py"]))
                self.assertEqual(sum("line counts until it" in n for n in d["notes"]), 1, d["notes"])

    def test_a_file_with_such_a_name_stays_on_the_list(self):
        """The last review: once a line needed no "#" to be taken for a mistyped "at once" line, these were dropped."""
        for name in ("at_once.py", "atonce.py", "at-once/a.py", "at once.py", "src/at_once.py"):
            with self.subTest(name=name):
                self.list(f"# at once: more than 10 changed lines\n{name}\n")
                self.git("checkout", "-q", "main")
                self.commit({name: "x\n"})
                self.git("checkout", "-q", "-B", "work")
                self.commit({name: "y\n"})
                d = self.decide(expect="at the release")
                self.assertEqual((d["by_list"], [n for n in d["notes"] if "once" in n]), ([name], []))

    def test_a_setting_however_it_is_spaced_and_its_folder_however_it_is_written(self):
        """inputs-3: with a slash too many, git found the folder and no path ever started with it."""
        for folder in ("src/", "./src/", "/src/", "src//", "src/./", "src/clock/../"):
            with self.subTest(folder=folder):
                self.list(f"#at  once :  new  program files in {folder}\nsrc/copy.py\n")
                self.commit({"src/new.py": "x\n", "dev/new.py": "x\n"})
                d = self.decide(expect="needed")
                self.assertEqual((d["by_new_file"], [n for n in d["notes"] if "once" in n or "folder" in n]), (["src/new.py"], []))
        self.list("# at once: new program files in ./\nsrc/copy.py\n")
        self.commit({"dev/new.py": "x\n"})
        self.decide(expect="needed")

    def test_a_new_file_that_changes_after_its_pass_does_not_wait(self):
        """The release looks at the list alone, so nobody would attack that change."""
        was = self.commit({"src/new.py": "x\n", "src/copy.py": "x\n"})
        self.commit({"src/new.py": "y\n", "src/copy.py": "y\n"})
        self.assertEqual(self.decide("--since", was, expect="needed")["by_list"], ["src/copy.py", "src/new.py"])
        self.git("reset", "-q", "--hard", was)
        self.commit({"src/copy.py": "y\n"})
        self.assertEqual(self.decide("--since", was, expect="at the release")["areas"], ["the Copy"])

    def test_a_reason_takes_its_file_out_of_the_count(self):
        self.commit({"src/copy.py": "# x\n" * 50, "src/clock/tick.py": "x\n"})
        self.decide(expect="needed")
        body = self.write("body.md", "## Checks run\n- No pass (src/copy.py): comments only\n")
        d = self.decide("--description", body, expect="at the release")
        self.assertEqual((d["areas"], d["lines"]), (["the clock"], 2))


    def test_a_new_file_with_a_reason_does_not_hold_up_the_small_change_beside_it(self):
        self.commit({"src/new.py": "x\n" * 99, "src/clock/tick.py": "x\n"})
        self.decide(expect="needed")
        body = self.write("body.md", "## Checks run\n- No pass (src/new.py): can't be silently wrong: it prints a table that a person reads\n")
        d = self.decide("--description", body, expect="at the release")
        self.assertEqual((d["areas"], d["lines"]), (["the clock"], 2))


    def test_a_new_settings_file_counts_where_changes_wait(self):
        """inputs-4: the pull request was told that it touches no listed file, and the release asked for an attack on that one."""
        wait, mistyped, new = "# at once: more than 10 changed lines\n", "# at once: more than ten lines\n", "src/clock/late.json"
        for lines, n, answer in ((wait, 10, "at the release"), (wait, 11, "needed"), (mistyped, 1, "needed"), ("", 99, "not needed"),
                                 ("# at once: new program files in src/\n# size: small\n", 99, "not needed")):
            with self.subTest(lines=lines, n=n):
                self.list(lines + "# area: the clock\nsrc/clock/*\n")
                self.commit({new: "x\n" * n, "src/clock/tests/a.json": "x\n", "src/clock/notes.md": "x\n", "src/other.json": "x\n"})
                d = self.decide(expect=answer)
                self.assertEqual((d["by_list"], d["by_new_file"], d["areas"]),
                                 ([] if answer == "not needed" else [new], [], ["the clock"] if answer == "at the release" else []))
                self.assertEqual(d["lines"], None if answer == "not needed" else n)

    def test_a_new_settings_file_made_after_an_earlier_pass(self):
        was = self.commit({"src/copy.py": "x\n"})
        self.commit({"src/clock/late.json": "x\n"})
        d = self.decide("--since", was, expect="at the release")
        self.assertEqual((d["by_list"], d["areas"]), (["src/clock/late.json"], ["the clock"]))

    def submodule(self, old, new, where="src/clock/lib"):
        """main has a submodule in a listed folder, at one commit, and `work` moves it to another. It isn't checked out."""
        self.git("checkout", "-q", "main")
        for commit in (old, new):
            self.git("update-index", "--add", "--cacheinfo", f"160000,{commit},{where}")
            self.git("commit", "-q", "-m", "x")
            self.git("checkout", "-q", "-B", "work")

    def test_how_much_a_submodules_update_changes_is_not_known(self):
        """environment-left-out-1: git counts its move as one line added and one removed."""
        self.submodule("1" * 40, "2" * 40)
        d = self.decide(expect="needed")
        self.assertEqual((d["by_list"], d["lines"], d["size"]), (["src/clock/lib"], None, "full"))

    def test_a_submodule_that_git_is_told_to_ignore(self):
        """environment-1: git's commands for scripts follow that setting too."""
        self.submodule("1" * 40, "2" * 40)
        self.git("config", "submodule.lib.path", "src/clock/lib")
        self.git("config", "submodule.lib.ignore", "all")
        self.assertEqual(self.decide()["by_list"], ["src/clock/lib"])
        self.git("config", "--remove-section", "submodule.lib")
        with open(os.path.join(self.repo, ".gitmodules"), "w", encoding="utf-8") as f:
            f.write('[submodule "lib"]\n\tpath = src/clock/lib\n\turl = ../lib\n\tignore = all\n')
        self.assertEqual(self.decide()["by_list"], ["src/clock/lib"])


class ReleaseTest(Staged):
    """What a release still has to have attacked, from entries that the real commands wrote."""
    COPY, CLOCK = {"src/copy.py": "one\n2\nthree\n"}, {"src/clock/tick.py": "u\n"}

    def setUp(self):
        super().setUp()
        self.git("tag", "v1")

    def merged(self, files, attacked=False, pr="7"):
        """A pull request's branch with these files, perhaps with a pass, merged into main as GitHub's squash does."""
        self.git("checkout", "-q", "-B", "work", "main")
        self.commit(files)
        if attacked:
            self.a_pass("--pr", pr, "--base", "main")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--squash", "work")
        self.git("commit", "-q", "-m", "squashed")

    def a_pass(self, *more, final=None, expect=0):
        name = self.opened(*more, expect=expect)
        fixes = [self.commit(final)] if final else []
        if not expect:
            self.completed(name, fixes=fixes)
        return name

    def opened(self, *more, expect=0):
        return self.run_ledger("pass-open", "--commit", "HEAD", "--size", "small", "--attacker", "all:opus", "--findings", self.write("found.json", "[]"),
                               "--offline", *more, expect=expect).strip()

    def completed(self, name, *more, fixes=(), expect=0):
        """fixes: the commits that mended a fault, each given to the one it mended."""
        if fixes:
            found = [dict(FAULT, id=f"all-{n}") for n in range(len(fixes))]
            name = self.run_ledger("correct", name, "--set-file", self.write("c.json", json.dumps({"findings": found})), "--note", "n", "--offline").strip()
            more = (*more, "--fix-attack", self.write("none.json", "[]"), *(x for n, c in enumerate(fixes) for x in ("--fix", f"all-{n}={c}")))
        return self.run_ledger("pass-complete", name, "--final", "HEAD", "--first", "7/10", "--fresh", "6/10", "--offline", *more, expect=expect).strip()

    def area_opened(self, area, last="v1"):
        """A pass opened on an area, on the pull request that makes the release."""
        self.git("checkout", "-q", "-B", "version", "main")
        self.commit({"VERSION": "2\n"})
        return self.opened("--pr", "9", "--base", "main", "--release", last, "--area", area)

    def main_moves_on(self, files):
        """Another pull request is merged, and then main into the one that makes the release, as --release asks for."""
        self.merged(files)
        self.git("checkout", "-q", "version")
        self.git("merge", "-q", "main", "-m", "m")

    def release(self, *more, expect, base="main", head="main"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = decide.main(["--base", base, "--head", head, "--release", "v1", *more])
        self.assertEqual(code, expect, out.getvalue() + err.getvalue())
        return out.getvalue() + err.getvalue()

    def test_each_area_that_changed(self):
        self.merged({"docs/how.md": "x\n"})
        self.assertIn("no listed file changed since v1", self.release(expect=0))
        self.merged(self.COPY)
        self.merged({**self.CLOCK, "tools/new.py": "x\n", "dev/new.py": "x\n"})
        said = self.release(expect=1)
        self.assertIn("2 of the 2 areas", said)
        self.assertIn("needed: the clock, 3 changed lines: src/clock/tick.py, tools/new.py\n", said)
        self.assertIn("needed: the Copy, 2 changed lines: src/copy.py\n", said)

    def test_the_last_release_may_be_from_before_the_list(self):
        """campy 2.14.0 is: the list is read where the release goes into, never at the last one's tag."""
        self.git("checkout", "-q", "main")
        self.commit({LIST: None})
        self.git("tag", "-f", "v1")
        self.merged(self.COPY)
        self.assertIn("has no list", self.release(expect=2))
        self.list(STAGED)
        self.assertIn("1 of the 1 areas that changed since v1 need an attack, one small pass each\nneeded: the Copy, 2 changed lines: src/copy.py\n",
                      self.release(expect=1))
        self.merged(self.CLOCK, attacked=True)
        self.assertIn("covered: the clock", self.release(expect=1))

    def test_a_pass_on_a_pull_request_covers_what_it_attacked(self):
        self.merged(self.COPY, attacked=True)
        self.merged(self.CLOCK)
        said = self.release(expect=1)
        self.assertIn("covered: the Copy", said)
        self.assertIn("needed: the clock", said)
        self.assertIn("covered: the Copy", self.release("--repo", "Someone/Thing", expect=1))
        self.merged({"tools/new.py": "x\n"}, attacked=True)
        self.assertIn("the rest is covered; not attacked, or not all of it: src/clock/tick.py\n", self.release(expect=1))
        self.assertNotIn("covered: the Copy", self.release("--repo", "someone/else", expect=1))

    def test_a_small_change_before_or_after_the_pass_is_a_gap(self):
        """The pass attacked its own pull request's change, not what was there already."""
        for first in (True, False):
            with self.subTest(first=first):
                self.git("checkout", "-q", "main")
                self.git("reset", "-q", "--hard", "v1")
                self.merged({"src/copy.py": f"{first}\none\ntwo\nthree\n"}, attacked=first)
                self.merged({"src/copy.py": f"{first}\none\ntwo\n3\n"}, attacked=not first)
                self.assertIn("needed: the Copy", self.release(expect=1))

    def test_passes_that_follow_each_other_lead_all_the_way(self):
        for n, text in enumerate(("a\n", "b\n", "c\n"), 1):
            self.merged({"src/copy.py": text}, attacked=True, pr=str(n))
        self.release(expect=0)
        self.run_ledger("correct", next(e["id"] for e in self.own_entries().entries() if e.get("pr") == 2), "--void", "--note", "x", "--offline")
        self.release(expect=1)

    def test_a_pass_on_a_later_change_counts_with_the_one_it_rests_on(self):
        self.commit(self.COPY)
        first = self.a_pass("--pr", "7", "--base", "main")
        at = self.git("rev-parse", "HEAD")
        self.commit({"src/copy.py": "one\n2\n3\n"})
        self.a_pass("--pr", "7", "--base", "main", "--since", at)
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--squash", "work")
        self.git("commit", "-q", "-m", "squashed")
        self.release(expect=0)
        self.run_ledger("correct", first, "--void", "--note", "x", "--offline")
        self.assertIn("isn't counted: it attacked only what changed since " + at[:12], self.release(expect=1))

    def test_two_corrections_of_one_opening_that_disagree(self):
        """Made on two computers, both stand: what only one of them says was attacked counts for nothing."""
        def commit(n):
            return f"{n:040x}"

        def entry(n, kind, base, **more):
            held = {"base": commit(base), "ref": "refs/heads/main", "scope": "rules", "files": {"a.py": "x 2"}}
            return en.sealed({"id": n, "at": "2026-01-02T03:04:05Z", "writer": "w-1", "plugin": "conductor", "kind": kind, "repo": "a/b", "pr": 1, "commit": commit(9),
                              "held": held, **more})
        opening = {"size": "small", "attackers": [{"lens": "all"}]}
        planted = {"first": {"caught": 1, "planted": 1}, "fresh": {"caught": 1, "planted": 1}}
        was = {commit(1): {"a.py": "x 1"}, commit(2): {"a.py": "x 7"}}
        for other, gaps in ((1, set()), (2, {"a.py"})):
            rows = [entry("p", passes.OPENED, 1, **opening), entry("q", passes.OPENED, 1, corrects="p", note="n", **opening),
                    entry("r", passes.OPENED, other, corrects="p", note="n", **opening), entry("z", passes.COMPLETED, 1, attacked=commit(9), planted=planted, **{"pass": "p"})]
            self.assertEqual(passes.not_attacked(en.Ledger(rows), "a/b", {"a.py": "x 1"}, {"a.py": "x 2"}, lambda base, files: was[base], lambda *_: False)[0], gaps)

    def test_a_pass_that_was_never_completed_covers_nothing(self):
        self.git("checkout", "-q", "-B", "work", "main")
        self.commit(self.COPY)
        self.run_ledger("pass-open", "--pr", "7", "--commit", "HEAD", "--base", "main", "--size", "small", "--attacker", "all:opus", "--findings",
                        self.write("found.json", "[]"), "--offline")
        self.git("branch", "-f", "main", "HEAD")
        self.release(expect=1)

    def test_a_pass_that_is_not_complete_is_named(self):
        """contract-3: what it found is on record, and a session that isn't told would attack the same again."""
        self.git("checkout", "-q", "-B", "work", "main")
        at = self.commit(self.COPY)
        name = self.opened("--pr", "7", "--base", "main")
        self.git("branch", "-f", "main", "HEAD")
        self.assertIn(f"note: the pass {name} on #7 isn't counted: it was opened at {at[:12]} and never completed\n", self.release(expect=1))
        done = self.run_ledger("pass-complete", name, "--final", "HEAD", "--base", "v1", "--first", "7/10", "--fresh", "6/10", "--offline").strip()
        self.assertNotIn(name, self.release(expect=0))
        self.run_ledger("correct", done, "--void", "--note", "the scores were another one's", "--offline")
        self.assertIn(f"the pass {name} on #7 isn't counted: its completed entry was voided: the scores were another one's\n", self.release(expect=1))
        self.run_ledger("correct", name, "--void", "--note", "x", "--offline")
        self.assertNotIn(name, self.release(expect=1))

    def test_a_pass_whose_base_is_not_here_is_named(self):
        """In a shallow clone, such as a cloud session's."""
        self.merged({"docs/how.md": "x\n"})
        self.merged(self.COPY, attacked=True)
        self.release(expect=0)
        other = self.at("other")
        self.git("clone", "-q", "--depth", "1", "--branch", "v1", "file://" + self.repo, other, folder=self.tmp)
        self.git("fetch", "-q", "--depth", "1", "origin", "main:main", folder=other)
        said = self.release("--repo-dir", other, "--repo", "someone/thing", expect=1)
        self.assertIn("on #7 isn't counted: what its files were where its change began can't be looked up here", said)

    def test_a_small_change_before_two_passes_that_follow_each_other_is_a_gap(self):
        """The second begins where the first ended, and the first didn't begin at the release."""
        self.merged({"src/copy.py": "a\n"})
        for n, text in enumerate(("b\n", "c\n"), 7):
            self.merged({"src/copy.py": text}, attacked=True, pr=str(n))
        self.release(expect=1)

    def test_two_changes_merged_side_by_side_are_a_gap(self):
        """Each had its pass; what they became together had none."""
        self.git("checkout", "-q", "-b", "other", "main")
        self.commit({"src/copy.py": "one\ntwo\nthree\nlast\n"})
        self.a_pass("--pr", "8", "--base", "main")
        self.merged({"src/copy.py": "first\none\ntwo\nthree\n"}, attacked=True)
        self.git("merge", "-q", "other", "-m", "m")
        self.release(expect=1)

    def test_a_pass_on_an_area_before_the_release(self):
        self.merged(self.COPY)
        self.merged(self.CLOCK)
        self.git("checkout", "-q", "-B", "work", "main")
        self.commit({"VERSION": "2\n"})
        self.a_pass("--pr", "9", "--base", "main", "--release", "v1", expect=2)
        self.a_pass("--pr", "9", "--base", "main", "--release", "v1", "--area", "the cloak", expect=2)
        self.assertIn('in an area called "the cloak" changed since', self.said)
        name = self.a_pass("--pr", "9", "--base", "main", "--release", "v1", "--area", "The copy", final={"src/copy.py": "one\n2\n3\n"})
        said = self.release(expect=1, head="HEAD")
        self.assertIn("covered: the Copy", said)
        self.assertIn("needed: the clock", said)
        held = self.own_entries().get(name)["held"]
        self.assertEqual((held["scope"], held["area"], held["base"], list(held["files"])), ("area", "the Copy", self.start, ["src/copy.py"]))
        self.assertIn(", the Copy, changed since v1): 1 attacker, 1 confirmed, 1 fixed here (", self.run_ledger("pass-lines", name))
        # it says nothing of the pull request's own change
        self.assertIn("is about one area before a release", self.run_ledger("check", "--pr", "9", "--commit", "HEAD", expect=1))
        self.a_pass("--pr", "9", "--base", "main", "--release", "v1", "--area", "the clock")
        self.release(expect=0, head="HEAD")
        # one more small change, attacked from where the last pass ended
        at = self.git("rev-parse", "HEAD")
        self.commit({"src/copy.py": "one\n2\n3\n4\n"})
        self.release(expect=1, head="HEAD")
        self.a_pass("--pr", "9", "--base", "main", "--release", at, "--area", "the Copy")
        self.release(expect=0, head="HEAD")

    def test_what_a_merge_brought_in_after_the_attack_is_a_gap(self):
        """lifecycle-1: completing the pass took the files as they were by then, so that change was called attacked."""
        self.merged({"src/copy.py": "one\ntwo\nthree\nfour\n", **self.CLOCK})
        name = self.area_opened("the Copy")
        attacked = self.git("rev-parse", "HEAD")
        self.main_moves_on({"src/copy.py": "zero\none\ntwo\nthree\nfour\n"})
        self.completed(name)
        said = self.release(expect=1, head="HEAD")
        self.assertIn("needed: the Copy", said)
        # one more pass, on what came since the attack, covers the rest
        self.a_pass("--pr", "9", "--base", "main", "--release", attacked, "--area", "the Copy")
        said = self.release(expect=1, head="HEAD")
        self.assertIn("covered: the Copy", said)
        self.assertIn("needed: the clock", said)

    def test_a_file_that_a_merge_brought_in_after_the_attack_is_a_gap(self):
        self.merged(self.CLOCK)
        name = self.area_opened("the clock")
        self.main_moves_on({"tools/new.py": "x\n"})
        self.completed(name)
        self.assertIn("the rest is covered; not attacked, or not all of it: tools/new.py\n", self.release(expect=1, head="HEAD"))

    def test_a_merge_that_leaves_the_area_alone_and_fixes_that_do_not(self):
        self.merged({**self.CLOCK, "tools/a.py": "x\n"})
        name = self.area_opened("the clock")
        self.main_moves_on({"docs/how.md": "x\n", "src/show.py": "y\n"})
        self.completed(name, fixes=[self.commit({"src/clock/tick.py": "fixed\n"}),
                                    self.commit({"tools/b.py": "a fix's own new file\n", "src/copy.py": "a fix in another area\n"})])
        said = self.release(expect=1, head="HEAD")
        self.assertIn("covered: the clock, 4 changed lines: src/clock/tick.py, tools/a.py, tools/b.py\n", said)
        self.assertIn("needed: the Copy", said)

    def test_what_was_attacked_and_then_mended_is_not_covered_once_the_fix_is_taken_back(self):
        self.merged(self.COPY)
        name = self.area_opened("the Copy")
        self.completed(name, fixes=[self.commit({"src/copy.py": "one\n2\n3\n"})])
        self.release(expect=0, head="HEAD")
        self.commit(self.COPY)
        self.release(expect=1, head="HEAD")

    def test_a_fix_that_takes_the_whole_change_back(self):
        """inputs-5: the area had no changed file by then, and its pass couldn't be completed."""
        self.merged(self.COPY)
        name = self.area_opened("the Copy")
        self.completed(name, fixes=[self.commit({"src/copy.py": "one\ntwo\nthree\n"})])
        self.assertIn("no listed file changed since v1", self.release(expect=0, head="HEAD"))

    def test_an_area_that_gets_another_name_while_its_pass_runs(self):
        """lifecycle-5: completing it was refused, since the list had no area of that name by then."""
        self.merged(self.COPY)
        name = self.area_opened("the Copy")
        self.main_moves_on({LIST: STAGED.replace("# Area:  the  Copy", "# area: copies")})
        self.completed(name)
        self.assertIn("covered: copies, 2 changed lines: src/copy.py\n", self.release(expect=0, head="HEAD"))

    def test_a_pass_on_a_branch_built_on_another_answers_for_its_own_change(self):
        """lifecycle-2: once the first pull request was squashed into main, the second one's pass covered the first one's change."""
        for first_attacked in (False, True):
            with self.subTest(first_attacked=first_attacked):
                self.git("checkout", "-q", "main")
                self.git("reset", "-q", "--hard", "v1")
                self.git("checkout", "-q", "-B", "first", "main")
                self.commit({"src/copy.py": f"{first_attacked}\none\ntwo\nthree\n"})
                if first_attacked:
                    self.a_pass("--pr", "7", "--base", "main")
                self.git("checkout", "-q", "-B", "second")
                self.commit({"src/copy.py": f"{first_attacked}\none\ntwo\nthree\nfour\n"})
                name = self.opened("--pr", "8", "--base", "first")
                self.git("checkout", "-q", "main")
                self.git("merge", "-q", "--squash", "first")
                self.git("commit", "-q", "-m", "squashed")
                self.git("checkout", "-q", "second")
                self.completed(name, "--base", "main")
                self.git("checkout", "-q", "main")
                self.git("checkout", "-q", "second", "--", "src/copy.py")
                self.git("commit", "-q", "-m", "squashed")
                self.release(expect=0 if first_attacked else 1)

    def stacked(self, first, second, fixed=None, first_attacked=True, listed=None):
        """Two pull requests, the second cut from the first's branch, each with a pass. Once the first is squashed into main,
        the second takes main in, goes into main, and its pass is completed there; then it is squashed too."""
        self.git("checkout", "-q", "main")
        self.git("reset", "-q", "--hard", "v1")
        self.git("checkout", "-q", "-B", "first", "main")
        self.commit({**first, "docs/how.md": f"{fixed}\n"})  # made in the same second, two of these stories would have the same commits
        if first_attacked:
            self.a_pass("--pr", "7", "--base", "main")
        self.git("checkout", "-q", "-B", "second")
        self.commit(second)
        name = self.opened("--pr", "8", "--base", "first")
        fixes = [self.commit(fixed)] if fixed else []
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--squash", "first")
        self.commit({LIST: listed} if listed else {})
        self.git("checkout", "-q", "second")
        self.git("merge", "-q", "main", "-m", "m")
        self.completed(name, "--base", "main", fixes=fixes)
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--squash", "second")
        self.git("commit", "-q", "-m", "squashed")

    def test_a_fix_on_a_branch_built_on_another(self):
        """fixes-lifecycle-2: a squash merge leaves the first branch's commits out of main, and the fix then counted for nothing."""
        first, second = {"src/copy.py": "one\n2\nthree\n"}, {"src/copy.py": "one\n2\nthree\nfour\n"}
        fixed = {"src/copy.py": "one\n2\nthree\nfour, mended\n", "tools/a.py": "the fix's own\n"}
        self.stacked(first, second)
        self.release(expect=0)
        self.stacked(first, second, fixed)
        self.release(expect=0)
        self.stacked({"src/copy.py": "one\n2, by nobody\nthree\n"}, {"src/copy.py": "one\n2, by nobody\nthree\nfour\n"},
                     {"src/copy.py": "one\n2, by nobody\nthree\nfour, mended\n", "tools/b.py": "the fix's own\n"}, first_attacked=False)
        said = self.release(expect=1)
        self.assertIn("needed: the Copy", said)
        self.assertIn("covered: the clock", said)

    def test_what_the_attack_on_such_a_branch_left_out_stays_a_gap(self):
        """The list grew in main meanwhile: the branch that the second one was cut from didn't name that file yet."""
        self.stacked(self.COPY, {"src/copy.py": "one\n2\nthree\nfour\n", "lib/a.py": "x\n"}, {"lib/b.py": "the fix's own\n"}, listed=STAGED + "lib/*\n")
        self.assertIn("the rest is covered; not attacked, or not all of it: lib/a.py\n", self.release(expect=1))

    def test_a_later_pass_still_counts_once_the_pull_request_is_merged(self):
        """lifecycle-4: main had brought a file in between the two passes. With a merge commit main then holds the earlier
        pass's commits, and that file was taken for the pull request's own, which the earlier pass doesn't answer for."""
        for how in ("--no-ff", "--ff-only", "--squash"):
            with self.subTest(how=how):
                self.git("checkout", "-q", "main")
                self.git("reset", "-q", "--hard", "v1")
                self.git("checkout", "-q", "-B", "ours", "main")
                self.commit({"src/copy.py": f"{how}\n"})
                first = self.a_pass("--pr", "7", "--base", "main")
                self.merged({"src/clock/tick.py": f"{how}\n"}, attacked=True, pr="8")
                self.git("checkout", "-q", "ours")
                self.git("merge", "-q", "main", "-m", "m")
                at = self.git("rev-parse", "HEAD")
                self.commit({"src/copy.py": f"{how}\nand more\n"})
                self.a_pass("--pr", "7", "--base", "main", "--since", at)
                self.release(expect=0, head="ours")
                self.git("checkout", "-q", "main")
                self.git("merge", "-q", how, "ours", *(["-m", "m"] if how == "--no-ff" else []))
                if how == "--squash":
                    self.git("commit", "-q", "-m", "squashed")
                self.release(expect=0)
                self.run_ledger("correct", first, "--void", "--note", "x", "--offline")
                self.assertIn("needed: the Copy", self.release(expect=1))

    def test_what_came_in_after_the_attack_in_another_way_than_a_merge_of_the_base(self):
        """The architect's review of lifecycle-1's fix: that looked only at what the pass's own base brought."""
        def another_branch():
            self.git("checkout", "-q", "-b", "other", "v1")
            self.commit({"src/copy.py": "zero\none\ntwo\nthree\n"})
            self.git("checkout", "-q", "version")
            self.git("merge", "-q", "other", "-m", "m")

        def a_commit_that_is_no_fix():
            self.commit({"src/copy.py": "one\n2\nthree\nmore\n"})

        def main_where_the_pass_named_a_commit():
            self.main_moves_on({"src/copy.py": "zero\none\n2\nthree\n"})
        for how in (another_branch, a_commit_that_is_no_fix, main_where_the_pass_named_a_commit):
            with self.subTest(how=how.__name__):
                self.git("checkout", "-q", "main")
                self.git("reset", "-q", "--hard", "v1")
                self.merged({"src/copy.py": "one\n2\nthree\n", "src/clock/tick.py": how.__name__ + "\n"})
                self.git("checkout", "-q", "-B", "version", "main")
                self.commit({"VERSION": "2\n"})
                base = self.git("rev-parse", "main")  # as somebody might who has no branch of that name here
                name = self.opened("--pr", "9", "--base", base, "--release", "v1", "--area", "the Copy")
                how()
                self.completed(name)
                self.assertIn("needed: the Copy", self.release(expect=1, head="HEAD"))

    def test_a_merge_is_never_a_fix(self):
        """fixes-contract-1 and the last reviews: whichever of its changes it stood for, there was a history in which somebody's
        unattacked change was one of them. This is the last of those: a helper pulls the pull request's branch into its own."""
        self.merged({**self.COPY, "tools/a.py": "x\n"})
        name = self.area_opened("the Copy")
        self.git("checkout", "-q", "-b", "helper")
        self.commit({"tools/a.py": "mended\n"})
        self.git("checkout", "-q", "version")
        self.commit({"src/copy.py": "an edit that nobody attacked\n"})
        self.git("checkout", "-q", "helper")
        self.git("merge", "-q", "--no-ff", "version", "-m", "m")
        self.git("checkout", "-q", "version")
        self.git("merge", "-q", "--ff-only", "helper")
        self.completed(name, fixes=[self.git("rev-parse", "HEAD")], expect=2)
        self.assertIn("is a merge, so which of its changes are the fix can't be told", self.said)
        self.release(expect=1, head="HEAD")

    def test_a_fix_made_on_a_branch_of_its_own(self):
        """By a helper, and merged: cut from a newer main, its branch brings main's change too."""
        for cut, gaps in (("version", []), ("main", ["tools/b.py"])):
            with self.subTest(cut=cut):
                self.git("checkout", "-q", "main")
                self.git("reset", "-q", "--hard", "v1")
                self.merged({"tools/a.py": f"{cut}\n"})
                name = self.area_opened("the clock")
                self.merged({"tools/b.py": "main's own\n"})
                self.git("checkout", "-q", "-B", "helper", cut)
                fix = self.commit({"tools/a.py": f"mended {cut}\n"})
                self.git("checkout", "-q", "version")
                self.git("merge", "-q", "--no-ff", "helper", "-m", "m")
                self.completed(name, fixes=[fix])
                if cut == "version":  # main is ahead by then; this is about the release's branch as it is
                    self.git("branch", "-f", "main", "main~1")
                [clock] = json.loads(self.release("--json", expect=1 if gaps else 0, head="HEAD"))["areas"]
                self.assertEqual(clock["not_attacked"], gaps)

    def test_a_merge_that_drops_one_of_two_fixes(self):
        """Each made on its own branch: with one side taken whole, the other one's fault is back."""
        self.merged(self.COPY)
        name = self.area_opened("the Copy")
        self.git("checkout", "-q", "-b", "helper")
        theirs = self.commit({"src/copy.py": "mended in one way\n"})
        self.git("checkout", "-q", "version")
        ours = self.commit({"src/copy.py": "mended in another\n"})
        self.git("merge", "-q", "-s", "ours", "helper", "-m", "m")
        self.completed(name, fixes=[ours, theirs])
        self.release(expect=1, head="HEAD")

    def test_a_merge_that_takes_the_other_sides_older_version(self):
        """The last review: the file is as it is in main, which never changed it, so no commit since the attack did, and it was
        still covered."""
        self.merged({"src/copy.py": "main's small change\n"})
        self.git("checkout", "-q", "-B", "version", "main")
        self.commit({"src/copy.py": "and more on top\n"})
        name = self.opened("--pr", "9", "--base", "main", "--release", "v1", "--area", "the Copy")
        self.merged({"docs/how.md": "x\n"})
        self.git("checkout", "-q", "version")
        self.git("merge", "-q", "--no-commit", "--no-ff", "main")
        self.git("checkout", "-q", "main", "--", "src/copy.py")
        self.commit({})
        self.completed(name)
        self.assertIn("needed: the Copy", self.release(expect=1, head="HEAD"))

    def test_an_edit_in_the_merge_of_a_fix(self):
        """The third review: the merge brought nothing but a fix, and what somebody added in the merge itself was covered with it."""
        self.merged(self.COPY)
        name = self.area_opened("the Copy")
        self.git("checkout", "-q", "-b", "helper")
        fix = self.commit({"src/copy.py": "mended\n"})
        self.git("checkout", "-q", "version")
        self.git("merge", "-q", "--no-commit", "--no-ff", "helper")
        self.commit({"src/copy.py": "mended, and more\n"})
        self.completed(name, fixes=[fix])
        self.release(expect=1, head="HEAD")

    def test_main_merges_the_release_and_keeps_its_own_version(self):
        """The third review: a merge the other way round."""
        self.merged({"src/copy.py": "main's small change\n"})
        self.git("checkout", "-q", "-B", "version", "main")
        self.commit({"src/copy.py": "and more on top\n"})
        name = self.opened("--pr", "9", "--base", "main", "--release", "v1", "--area", "the Copy")
        self.merged({"docs/how.md": "x\n"})
        self.git("merge", "-q", "--no-commit", "--no-ff", "version")
        self.git("checkout", "-q", "main", "--", "src/copy.py")
        self.commit({})
        self.completed(name)
        self.release(expect=1)

    def test_fixes_that_follow_each_other_and_one_that_is_taken_back(self):
        self.merged(self.COPY)
        name = self.area_opened("the Copy")
        fixes = [self.commit({"src/copy.py": text}) for text in ("once\n", "twice\n")]
        done = self.completed(name, fixes=fixes)
        self.release(expect=0, head="HEAD")
        self.git("revert", "--no-edit", "HEAD")
        self.release(expect=1, head="HEAD")
        final = self.git("rev-parse", "HEAD")  # a pass that ends here answers for a file with a fault in it
        self.run_ledger("correct", done, "--set-file", self.write("c.json", json.dumps({"commit": final})), "--note", "n", "--offline")
        self.release(expect=1, head="HEAD")

    def test_what_was_changed_and_put_back_since_the_attack_is_what_was_attacked(self):
        """fixes-lifecycle-3."""
        self.merged(self.COPY)
        name = self.area_opened("the Copy")
        self.commit({"src/copy.py": "no\n"})
        self.git("revert", "--no-edit", "HEAD")
        self.completed(name)
        self.release(expect=0, head="HEAD")

    def test_a_file_listed_while_the_pass_ran_and_then_touched_by_its_fix(self):
        """fixes-left-out-1: what had changed in it before the attack was in nobody's sight."""
        self.merged({**self.CLOCK, "lib/a.py": "a change that nobody attacked\n"})
        name = self.area_opened("the clock")
        self.main_moves_on({LIST: STAGED + "lib/*\n"})
        self.completed(name, fixes=[self.commit({"lib/a.py": "and a fix on top\n", "lib/b.py": "the fix's own\n"})])
        self.assertIn("the rest is covered; not attacked, or not all of it: lib/a.py\n", self.release(expect=1, head="HEAD"))

    def test_an_area_pass_with_a_corrected_end(self):
        self.merged(self.COPY)
        name = self.area_opened("the Copy")
        wrong = self.git("rev-parse", "HEAD")
        fix = self.commit({"src/copy.py": "one\n2\n3\n"})
        found = self.write("c.json", json.dumps({"findings": [dict(FAULT, severity="S3")]}))
        self.run_ledger("correct", name, "--set-file", found, "--note", "n", "--offline")
        done = self.completed(name, "--fix-attack", self.write("none.json", "[]"))
        self.release(expect=1, head="HEAD")  # it doesn't say that this commit is a fix
        fixes = self.write("c.json", json.dumps({"fixes": [{"finding": "contract-1", "commit": fix}]}))
        self.run_ledger("correct", done, "--set-file", fixes, "--note", "n", "--offline")
        self.release(expect=0, head="HEAD")
        self.release(expect=1, head=wrong)

    def correct(self, name, change, expect=0):
        return self.run_ledger("correct", name, "--set-file", self.write("c.json", json.dumps(change)), "--note", "n", "--offline", expect=expect).strip()

    def test_an_area_pass_with_another_area_or_release(self):
        """lifecycle-3: the words changed and the files stayed, so an area that nobody attacked was covered."""
        self.merged({**self.COPY, **self.CLOCK})
        name = self.area_opened("the Copy")
        self.correct(name, {"area": "the cloak"}, expect=2)
        self.assertIn('in an area called "the cloak" changed since', self.said)
        for change in ({"release": None}, {"area": " "}):
            self.correct(name, change, expect=2)
            self.assertIn("names both: the area, and the last release", self.said)
        right = self.correct(name, {"area": "The  clock"})
        self.assertEqual(list(self.own_entries().get(right)["held"]["files"]), ["src/clock/tick.py"])
        self.completed(name)
        said = self.release(expect=1, head="HEAD")
        self.assertIn("needed: the Copy", said)
        self.assertIn("covered: the clock", said)

    def test_an_area_pass_since_another_release(self):
        self.merged(self.COPY)
        self.git("tag", "v2", "main")
        self.merged({"src/copy.py": "one\n2\n3\n"})
        name = self.area_opened("the Copy")
        self.correct(name, {"release": "v2"})
        self.completed(name)
        self.assertIn(", the Copy, changed since v2): ", self.run_ledger("pass-lines", name))
        self.release("--release", "v2", expect=0, head="HEAD")
        self.release(expect=1, head="HEAD")  # since v1 there is the first change too

    def test_an_area_pass_whose_opening_is_corrected_once_it_is_complete(self):
        self.merged({**self.COPY, **self.CLOCK})
        name = self.area_opened("the Copy")
        done = self.completed(name)
        self.assertIn("covered: the Copy", self.release(expect=1, head="HEAD"))
        self.correct(name, {"area": "the clock"})
        said = self.release(expect=1, head="HEAD")
        self.assertIn("2 of the 2 areas", said)
        self.assertIn("isn't counted: it answers for the Copy, changed since", said)
        self.correct(done, {"cost_usd": 1}, expect=2)
        self.assertIn("it says that it is about the Copy, and it answers for the files of the clock", self.said)
        self.correct(done, {"area": "the clock"})
        said = self.release(expect=1, head="HEAD")
        self.assertIn("covered: the clock", said)
        self.assertIn("needed: the Copy", said)

    def test_an_area_pass_whose_release_0_1_4_corrected(self):
        """The architect's review: 0.1.4 changed the name and left the files as they were since the first release, so what came
        before the one that it names now was covered, though nothing had looked at it."""
        self.merged(self.COPY)
        self.git("tag", "v2", "main")
        self.merged({"src/copy.py": "one\n2\n3\n"})
        for kept in (True, False):  # the first opening written by this version, with the release that its files are for, or by 0.1.4
            with self.subTest(kept=kept):
                shutil.rmtree(self.at("conductor"), ignore_errors=True)
                name = self.area_opened("the Copy")
                done = self.completed(name)
                path, rows = self.at("conductor", "ledger", "entries", self.writer() + ".jsonl"), self.own_entries().entries()
                if not kept:
                    for e in rows:
                        del e["held"]["release"]
                    with open(path, "w", encoding="ascii", newline="\n") as f:
                        f.writelines(en.line_of(en.sealed({k: v for k, v in e.items() if k != "sum"})) + "\n" for e in rows)
                self.release(expect=0, head="HEAD")
                opening = next(e for e in rows if e["id"] == name)
                wrong = {**{k: v for k, v in opening.items() if k != "sum"}, "id": "29990101T000000000000-aaaaaaaaaaaa", "corrects": name, "release": "v2", "note": "n"}
                self.write("conductor/ledger/entries/w-old.jsonl", en.line_of(en.sealed(wrong)) + "\n")
                self.assertIn("isn't counted: it names the release v2, and its files were looked up for v1", self.release(expect=1, head="HEAD"))
                # as the note says; and then the completed entry, which was for the first one too
                self.run_ledger("correct", wrong["id"], "--void", "--note", "n", "--offline")
                self.correct(name, {"release": "v2"})
                self.assertIn("isn't counted: it answers for the Copy, changed since", self.release(expect=1, head="HEAD"))
                self.correct(done, {"release": "v2"})
                self.release(expect=1, head="HEAD")
                self.release("--release", "v2", expect=0, head="HEAD")

    def test_an_area_pass_with_a_corrected_attacked_commit(self):
        """fixes-lifecycle-1: recorded only after another change had come in, with the commit as it was by then."""
        self.merged(self.CLOCK)
        self.git("checkout", "-q", "-B", "version", "main")
        attacked = self.commit({"VERSION": "2\n"})
        self.main_moves_on({"src/clock/tock.py": "x\n" * 9})
        name = self.opened("--pr", "9", "--base", "main", "--release", "v1", "--area", "the clock")
        done = self.completed(name)
        self.release(expect=0, head="HEAD")
        self.correct(name, {"commit": attacked})
        self.assertIn("was attacked, and the pass was opened at " + attacked[:12], self.release(expect=1, head="HEAD"))
        self.correct(done, {"attacked": attacked})
        self.assertIn("the rest is covered; not attacked, or not all of it: src/clock/tock.py\n", self.release(expect=1, head="HEAD"))

    def test_an_ordinary_pass_does_not_become_one_on_an_area_by_a_correction(self):
        self.git("checkout", "-q", "-B", "work", "main")
        self.commit(self.COPY)
        name = self.opened("--pr", "7", "--base", "main", "--area", "the copy step")
        self.correct(name, {"release": "v1"}, expect=2)
        self.assertIn("record that one with pass-open --release", self.said)
        self.correct(name, {"area": "the Copy"})  # there, the area is only words
        self.completed(name)
        self.run_ledger("check", "--pr", "7", "--commit", "HEAD")

    def test_what_the_base_has_by_now_and_the_head_lacks(self):
        self.merged(self.COPY)
        self.git("checkout", "-q", "-B", "work", "main")
        self.commit({"VERSION": "2\n"})
        self.merged({"docs/how.md": "x\n"})
        self.git("checkout", "-q", "-B", "release", "main~1")
        self.release(expect=1, head="release")
        self.merged(self.CLOCK)
        self.assertIn("main has changed src/clock/tick.py since release left it", self.release(expect=2, head="release"))

    def test_when_it_cannot_tell(self):
        self.assertIn("is that the last release?", self.release(expect=2))
        self.merged(self.COPY, attacked=True)
        self.release(expect=0)
        self.write("conductor/ledger/entries/w-cut.jsonl", '{"id": "20')
        self.assertIn("one could be a correction", self.release(expect=2))
        os.remove(self.at("conductor", "ledger", "entries", "w-cut.jsonl"))
        self.list("# at once: more than 10 changed lines\nsrc/copy.py\n")
        self.git("checkout", "-q", "main")
        self.commit({LIST: None})
        self.assertIn("has no list", self.release(expect=2))
        self.commit({LIST: "src/copy.py\nsrc/clokc/*\n"})
        self.assertIn("note: the list's src/clokc/* matches no file", self.release(expect=0))

    def test_a_damaged_line_while_another_area_needs_an_attack(self):
        """environment-3: with a gap anywhere, nothing was said of the damage, and an area whose pass it voids was called covered."""
        self.merged(self.COPY, attacked=True)
        self.merged(self.CLOCK)
        self.assertNotIn("damaged", self.release(expect=1))
        self.write("conductor/ledger/entries/w-cut.jsonl", '{"id": "20')
        said = self.release(expect=1)
        self.assertIn("note: there are damaged lines, and one could be a correction of a pass that is counted here", said)
        self.assertIn("w-cut.jsonl", said)

    def test_it_makes_nothing_where_there_is_no_ledger(self):
        """environment-4: on a computer where nothing was recorded yet, and where the ledger's folder was moved away."""
        def there():
            return sorted(os.path.relpath(os.path.join(at, n), self.tmp) for at, folders, files in os.walk(self.at("conductor")) for n in folders + files)
        self.merged(self.COPY)
        self.run_ledger("copies")  # makes the config
        before = there()
        self.release(expect=1)
        self.run_ledger("check", "--pr", "7", "--commit", "HEAD", expect=1)
        self.assertEqual(there(), before)
        self.merged(self.CLOCK, attacked=True)
        os.rename(self.at("conductor", "ledger"), self.at("moved"))
        before = there()
        self.assertIn("needed: the clock", self.release(expect=1))
        self.assertEqual(there(), before)

    def test_a_release_that_may_hold_the_head_in_a_shallow_clone(self):
        """environment-5: without the commits between them, git's "no" meant only that it couldn't tell."""
        self.merged({"docs/how.md": "w\n"})
        self.merged(self.COPY)
        other = self.at("other")
        self.git("clone", "-q", "--depth", "1", "--no-tags", "--branch", "main", "file://" + self.repo, other, folder=self.tmp)
        self.commit({"docs/how.md": "x\n"})
        self.commit({"docs/how.md": "y\n"})
        self.git("tag", "v2")
        self.commit(self.CLOCK)
        self.git("tag", "v3")

        def ask(tag, expect, *fetch):
            self.git("fetch", "-q", *fetch, "origin", f"refs/tags/{tag}:refs/tags/{tag}", folder=other)
            return self.release("--repo-dir", other, "--repo", "someone/thing", "--release", tag, base="origin/main", head="HEAD", expect=expect)
        self.assertIn("this clone is shallow, so whether v2 came before HEAD, and not after it, can't be told", ask("v2", 2, "--depth", "1"))
        self.assertIn("note: this clone is shallow, so whether v3 came before HEAD", ask("v3", 1, "--depth", "1"))
        self.git("fetch", "-q", "--unshallow", "origin", folder=other)
        self.assertIn("v2 holds", ask("v2", 2))

    def test_a_shallow_clone_that_holds_enough_gets_its_answer(self):
        self.merged({"docs/how.md": "w\n"})
        self.git("tag", "-f", "v1")
        self.merged(self.COPY, attacked=True)
        other = self.at("other")
        self.git("clone", "-q", "--depth", "2", "--branch", "main", "file://" + self.repo, other, folder=self.tmp)
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository", folder=other), "true")
        self.assertNotIn("shallow", self.release("--repo-dir", other, "--repo", "someone/thing", base="origin/main", head="HEAD", expect=0))

    @unittest.skipUnless(sys.platform == "darwin", "only git on a Mac composes the names it is given")
    def test_a_name_with_its_accent_apart(self):
        """environment-2: committed on Linux. git on a Mac looked for it with the accent composed, so it was nowhere, and a pass
        seemed to have attacked it from its first line."""
        name = "src/clock/re\u0301glage.py"
        self.git("config", "core.precomposeunicode", "false")  # as on Linux
        self.git("checkout", "-q", "main")
        self.commit({name: "one\ntwo\n"})
        self.git("tag", "-f", "v1")
        self.merged({name: "one\n2\n"})
        self.merged({name: "1\n2\n"}, attacked=True)
        self.release(expect=1)
        self.git("config", "core.precomposeunicode", "true")  # as git sets it in a clone on a Mac
        self.assertIn("needed: the clock", self.release(expect=1))

    def test_a_large_new_settings_file_is_attacked_with_its_pull_request(self):
        """inputs-4: its pass didn't answer for that file, so the release asked for one more attack."""
        self.merged({**self.CLOCK, "src/clock/table.json": "x\n" * 99}, attacked=True)
        self.release(expect=0)

    def test_an_option_that_came_out_empty(self):
        """inputs-2: $(git describe --tags) is empty in a clone without tags. Taken for no --release at all, the answer was "no
        pass is needed", and pass-open recorded an ordinary pass."""
        self.merged(self.COPY)
        self.release(expect=1)
        for args in (("--release", ""), ("--release", "  "), ("--since", ""), ("--head", ""), ("--release", "v1", "--repo", "")):
            with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()) as said:
                decide.main(["--base", "main", "--head", "main", *args])
            self.assertEqual(stop.exception.code, 2)
            self.assertIn("it is empty", said.getvalue())
        for args in (("--release", ""), ("--since", ""), ("--base", "")):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.a_pass("--pr", "9", "--base", "main", "--area", "the Copy", *args)

    def test_a_file_taken_away_or_moved(self):
        self.merged({"src/copy.py": None, "src/clock/tock.py": "one\ntwo\nthree\n"})
        said = self.release(expect=1)
        self.assertIn("the clock, 3 changed lines: src/clock/tock.py\n", said)
        self.assertIn("the Copy, 3 changed lines: src/copy.py\n", said)

    def test_as_a_script(self):
        """Run by its path, it is a module of its own beside the one that ledger.py imports."""
        self.merged(self.COPY)
        for args, code in ((["v1"], 1), (["nowhere"], 2)):
            r = subprocess.run([sys.executable, os.path.join(HERE, "decide.py"), "--base", "main", "--head", "main", "--release", *args],
                               capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(r.returncode, code, r.stderr)
            self.assertNotIn("Traceback", r.stderr)


class RecordTest(Repo):
    """What the record, read from the ledger's own files, says of the attacks on the fixes and of the reviews."""

    def finished(self, *more, expect=0):
        self.commit({"src/copy.py": "x\n"})
        name = self.run_ledger("pass-open", "--pr", "7", "--commit", "HEAD", "--base", "main", "--size", "small", "--attacker", "all:opus",
                               "--findings", self.write("found.json", json.dumps([FAULT])), "--offline").strip()
        fix = self.commit({"src/copy.py": "y\n"})
        self.run_ledger("pass-complete", name, "--final", "HEAD", "--first", "7/10", "--fresh", "6/10", "--offline", "--fix", "contract-1=" + fix,
                        *more, expect=expect)
        return name, next((e for e in self.own_entries().entries() if e["kind"] == passes.COMPLETED), None)

    def attack(self, *ids):
        return ("--fix-attack", self.write(f"fixes{len(ids)}.json", json.dumps([dict(FAULT, id=i, severity="S3") for i in ids])))

    def ledger_md(self):
        with open(self.at("conductor", "ledger", "LEDGER.md"), encoding="utf-8") as f:
            return next(line for line in f if "| pass.completed |" in line and line.startswith("| 2"))

    def test_two_attacks_on_the_fixes_and_both_reviews(self):
        name, done = self.finished(*self.attack("fixes-1", "fixes-2"), *self.attack("fixes-second-1"), "--review", "fixes=3", "--review", "final=0")
        self.assertEqual((done["fix_attack"]["attacks"], [f["id"] for f in done["fix_attack"]["findings"]]), (2, ["fixes-1", "fixes-2", "fixes-second-1"]))
        self.assertEqual(done["reviews"], {"fixes": 3, "final": 0})
        self.assertEqual(done["counts"], {"fix attacks": 2, "fix attack findings": 3, "fix attack confirmed": 3, "reviews": 2})
        said = self.run_ledger("pass-lines", name)
        self.assertIn(". 2 attacks on the fixes: 3 confirmed. 3 listed for a follow-up. Quick architect review of the fixes (3 findings) and of the "
                      "final version (no findings).\n", said)
        self.assertIn("fix attacks 2; reviews 2;", self.ledger_md())

    def test_one_attack_and_no_review(self):
        name, done = self.finished(*self.attack())
        self.assertEqual((done["fix_attack"]["attacks"], done["reviews"]), (1, {"fixes": None, "final": None}))
        self.assertIn(" One attack on the fixes: none confirmed. No architect review of the final version.\n", self.run_ledger("pass-lines", name))

    def test_a_review_of_one_kind_given_twice(self):
        """contract-4: the second one's count took the first one's place without a word."""
        for n in ("0", "3"):
            _, done = self.finished(*self.attack(), "--review", "final=3", "--review", "fixes=1", "--review", "final=" + n, expect=2)
            self.assertEqual((done, self.said.count(f"--review final is given twice, with 3 and with {n}")), (None, 1))

    def test_an_entry_from_before_says_nothing_of_either(self):
        """One that 0.1.3 wrote: it stays valid, and the lines claim no more than it does."""
        name, done = self.finished(*self.attack("fixes-1"))
        self.run_ledger("correct", done["id"], "--void", "--note", "x", "--offline")
        old = {k: v for k, v in done.items() if k not in ("sum", "reviews", "counts")}
        old.update(id="20261230T000000000000-aaaaaaaaaaaa", fix_attack={"findings": done["fix_attack"]["findings"]},
                   counts={"fix attack findings": 1, "fix attack confirmed": 1})
        self.write("conductor/ledger/entries/w-old.jsonl", en.line_of(en.sealed(old)))
        self.run_ledger("check", "--pr", "7", "--commit", "HEAD")
        said = self.run_ledger("pass-lines", name)
        self.assertIn(" One attack on the fixes: 1 confirmed. 1 listed for a follow-up.\n", said)
        self.assertNotIn("review", said)

    def test_what_is_refused(self):
        for wrong in ("final", "final=x", "last=1", "fixes=-1"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.finished(*self.attack(), "--review", wrong)
        _, done = self.finished(*self.attack())
        for change in ({"reviews": {"final": 1}}, {"reviews": {"fixes": 1, "final": "no"}}, {"fix_attack": {"findings": [], "attacks": 0}}):
            self.run_ledger("correct", done["id"], "--set-file", self.write("c.json", json.dumps(change)), "--note", "n", "--offline", expect=2)
        self.finished(*self.attack("fixes-1"), *self.attack("fixes-1"), expect=2)
        self.assertIn("two findings are called fixes-1", self.said)


class SkillTest(Case):
    """The skill that a session follows names commands, options and files that exist."""
    PASS = os.path.join(os.path.dirname(HERE), "skills", "pass")

    def test_every_command_in_the_skill_can_be_given(self):
        with open(os.path.join(self.PASS, "SKILL.md"), encoding="utf-8") as f:
            text = f.read().replace("\\\n", " ")
        given = re.findall(r"python3 <(decide|ledger)\.py>([^\n`]*)", text)
        self.assertGreater(len(given), 6)
        for script, rest in given:
            command = rest.split()[0] if script == "ledger" else ""
            said = subprocess.run([sys.executable, os.path.join(HERE, script + ".py"), *([command] if command else []), "-h"],
                                  capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(said.returncode, 0, rest)
            for option in re.findall(r"(?<!\S)(--[a-z-]+)", rest):
                self.assertRegex(said.stdout, re.escape(option) + r"\b", f"{script}.py {command}")

    def test_both_skills_say_the_same_about_what_was_left_out(self):
        """The rule stands in redteam's skill too, with the paths of its own folders."""
        def rule(text):
            start = text.index("**First read what each attacker left out.**")
            return text[start:text.index("- **The id** of each is", start)]
        here = skill_text("conductor", "pass")
        self.assertEqual(rule(here).replace("<out>/run/", "<out>/"), rule(skill_text("redteam", "attack")))
        left = re.findall(r"`(<out>[^`]*left-out[^`]*)`", here)
        self.assertEqual(len(left), 4)  # a file and the scripts' folder, for each of the two attacks
        self.assertEqual([p for p in left if not p.startswith("<out>/run/")], [])  # what the ledger keeps as evidence

    def tools(self, script, **env):
        return subprocess.run([sys.executable, script], capture_output=True, text=True, encoding="utf-8", env=dict(self.env, **env))

    def test_the_tools_are_found_beside_this_plugin(self):
        r = self.tools(os.path.join(self.PASS, "scripts", "find_tools.py"))
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        found = dict(line.split(": ", 1) for line in r.stdout.splitlines())
        self.assertEqual(sorted(found), ["/architect:review", "agentops.py", "claims.py", "fuzz.py", "mutants.md", "mutate.py"])
        self.assertTrue(all(os.path.isfile(p) for p in found.values()))

    def test_the_newest_of_several_versions_is_found(self):
        """As Claude Code installs them: a folder for each version."""
        def plugin(where, name, version, *tools):
            self.write(f"{where}/.claude-plugin/plugin.json", json.dumps({"name": name, "version": version}))
            for tool in tools:
                self.write(f"{where}/{tool}", "x\n")
        cache = ".claude/plugins/cache/market"
        script = shutil.copy(os.path.join(self.PASS, "scripts", "find_tools.py"), os.path.dirname(self.write(f"{cache}/conductor/0.1.2/skills/pass/scripts/x", "")))
        for version in ("0.1.9", "0.1.10"):
            plugin(f"{cache}/redteam/{version}", "redteam", version, "skills/attack/scripts/claims.py")
        plugin(".claude/plugins/synced/account/mutation~g2", "mutation", "0.1.3", "skills/run/scripts/mutate.py", "skills/run/mutants.md")
        plugin(".claude/plugins/synced/account/mutation", "mutation", "0.1.2", "skills/run/scripts/mutate.py", "skills/run/mutants.md")
        r = self.tools(script)
        self.assertIn(os.path.join("redteam", "0.1.10", "skills"), r.stdout)
        self.assertIn(os.path.join("mutation~g2", "skills"), r.stdout)
        self.assertEqual((r.returncode, "fuzz.py: not here" in r.stderr), (0, True))
        plugin(f"{cache}/redteam/0.2.0", "redteam", "0.2.0")  # one that doesn't have the tool, and one nearer by
        plugin(f"{cache}/conductor/mutation", "mutation", "9.0.0")
        r = self.tools(script)
        self.assertIn(os.path.join("redteam", "0.1.10", "skills"), r.stdout)
        self.assertIn(os.path.join("mutation~g2", "skills"), r.stdout)
        shutil.rmtree(self.at(*cache.split("/"), "redteam"))
        self.assertEqual(self.tools(script).returncode, 1)


if __name__ == "__main__":
    unittest.main()
