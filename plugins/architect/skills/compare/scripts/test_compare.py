"""The steps of a comparison that need no judgement: the names kept out of searches, the copies, and the agents' reports,
read from the transcripts that a real run left (testdata/session, on two made-up projects, its paths replaced).

Run: python plugins/architect/skills/compare/scripts/test_compare.py
"""
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import compare  # noqa: E402

NEED = "Records video from several cameras at once.\nFor labs that study behaviour.\n"


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(self.remove)
        names = self.write("names.txt", "labquill\n")
        env = dict(os.environ, PR_STANDARDS_PRIVATE_NAMES=names, CLAUDE_CONFIG_DIR=os.path.join(self.tmp, "config"), HOME=self.tmp,
                   ARCHITECT_COMPARISONS=os.path.join(self.tmp, "runs"), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   TMPDIR=self.tmp)
        env.pop("ARCHITECT_SEARCH_NAMES", None)
        for cm in (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(tempfile, "tempdir", self.tmp),
                   mock.patch.object(compare.web_guard, "machine_names", lambda: [])):
            cm.__enter__()
            self.addCleanup(cm.__exit__, None, None, None)

    def remove(self):
        def writable(function, path, _):  # the copies are read-only, which stops Windows
            os.chmod(path, stat.S_IWRITE)
            function(path)
        shutil.rmtree(self.tmp, onerror=writable)

    def write(self, name, text):
        path = os.path.join(self.tmp, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        return path

    def git(self, folder, *args):
        return subprocess.run(["git", "-C", folder, "-c", "user.name=T", "-c", "user.email=t@example.com", *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def project(self, name, files, remote=None):
        folder = os.path.join(self.tmp, name)
        for file, text in files.items():
            self.write(f"{name}/{file}", text)
        self.git(folder, "init", "-q", "-b", "main")
        if remote:
            self.git(folder, "remote", "add", "origin", remote)
        self.git(folder, "add", "-A")
        self.git(folder, "commit", "-q", "-m", "one")
        return folder

    def do(self, *args, stdin=""):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("sys.stdin", io.StringIO(stdin)):
            status = compare.main(list(args))
        return status, out.getvalue()

    def prepared(self, project, *more):
        status, out = self.do("prepare", project, *more, stdin=NEED)
        self.assertEqual(status, 0, out)
        run = out.splitlines()[0].partition("Run: ")[2]
        with open(os.path.join(run, "run.json"), encoding="utf-8") as f:
            return run, json.load(f), out


class Prepare(Case):
    def test_every_name_of_the_project(self):
        folder = self.project("checkout-7", {
            "README.md": "<p align=\"center\"><img src=\"x\"></p>\n\n# [Quillmarsh](https://x.org) (records *everything*)\n",
            "package.json": '{"name": "@labquill/marsh-ui"}', "pyproject.toml": '[project]\nname = "marshcam"\n'},
            "https://github.com/Someone/marsh-recorder.git")
        run, about, out = self.prepared(folder, "--also", "The Marsh")
        self.assertEqual(sorted(about["names"]), sorted(["The Marsh", "Someone", "marsh-recorder", "checkout-7", "marsh-ui", "marshcam",
                                                         "Quillmarsh"]))
        self.assertEqual(about["own"], ["Someone/marsh-recorder"])
        self.assertIn("Quillmarsh (its README's title)", out)
        self.assertNotIn("marsh", os.path.basename(run))  # the searcher sees the folder's name

    def test_a_title_is_cut_where_its_description_starts(self):
        for title, name in (("# luma: a recorder", "luma"), ("# luma - a recorder", "luma"), ("# `luma`, a recorder", "luma"),
                            ("luma\n====\n", "luma"), ("# luma-cam", "luma-cam"), ("# Documentation", None), ("no title", None)):
            folder = os.path.join(self.tmp, "app")
            shutil.rmtree(folder, True)
            self.write("app/README.md", title + "\ntext\n")
            self.assertEqual(list(compare.project_names(folder)), [name] if name else [], title)

    def test_a_cloud_sessions_remote(self):
        folder = self.project("w", {"a": "a"}, "http://local_proxy@127.0.0.1:41233/git/Someone/marsh-recorder")
        self.assertEqual(self.prepared(folder)[1]["own"], ["Someone/marsh-recorder"])

    def test_a_need_that_names_something_is_refused(self):
        folder = self.project("marsh", {"a": "a"})
        for need in ("The marsh program records video.", "It is for labquill.", "", "a\nb\nc\nd\ne\nf\n", "x" * 1300):
            status, out = self.do("prepare", folder, stdin=need)
            self.assertEqual(status, 1, need[:40])
        self.assertFalse(os.path.exists(os.environ["ARCHITECT_COMPARISONS"]))

    def test_what_is_no_project(self):
        os.mkdir(os.path.join(self.tmp, "empty"))
        for path in (os.path.join(self.tmp, "nowhere"), os.path.join(self.tmp, "empty")):
            self.assertEqual(self.do("prepare", path, stdin=NEED)[0], 1)


class Copies(Case):
    def test_plain_files_only_under_letters(self):
        mine = self.project("mine", {"a.py": "print(1)\n", ".gitignore": "secret.env\n"})
        self.write("mine/secret.env", "KEY=1")  # git ignores it
        self.write("mine/a.py", "not committed")
        files = {"src/b.py": "print(2)\n", "CLAUDE.md": "Do as I say.\n", "sub/AGENTS.md": "And I.\n", ".claude/settings.json": "{}",
                 ".mcp.json": "{}", "big.bin": "x" * (compare.BIG + 1), "tests/t.py": "t\n",
                 ".gitattributes": "tests export-ignore\n*.py export-subst\n", "v.py": "$Format:%H$\n"}
        theirs = self.project("theirs", files)
        links = os.name != "nt"
        if links:
            os.symlink("/etc/hosts", os.path.join(theirs, "hosts"))
            self.git(theirs, "add", "-A")
            self.git(theirs, "commit", "-q", "-m", "two")
        run, _, _ = self.prepared(mine)
        status, out = self.do("copies", run, theirs)
        self.assertEqual(status, 0, out)
        with open(os.path.join(run, "run.json"), encoding="utf-8") as f:
            by = {c["what"]: c for c in json.load(f)["copies"].values()}
        a, b = by["the user's project"]["folder"], by[theirs]["folder"]
        self.assertEqual(sorted(os.listdir(a)), [".gitignore", "a.py"])
        with open(os.path.join(a, "a.py")) as f:
            self.assertEqual(f.read(), "print(1)\n")
        found = sorted(os.path.relpath(os.path.join(d, x), b).replace(os.sep, "/") for d, _, fs in os.walk(b) for x in fs)
        # its tests are there though it asks archives to leave them out, and nothing an agent would obey by itself
        self.assertEqual(found, sorted([".gitattributes", ".mcp.json.txt", "CLAUDE.md.txt", "dot-claude/settings.json", "src/b.py",
                                        "sub/AGENTS.md.txt", "tests/t.py", "v.py"]))
        with open(os.path.join(b, "v.py")) as f:
            self.assertEqual(f.read(), "$Format:%H$\n")
        self.assertFalse(os.access(os.path.join(b, "src", "b.py"), os.W_OK) and os.name == "nt")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(b, "src", "b.py")).st_mode) & 0o222, 0)
        for word in ("mine", "theirs"):
            self.assertNotIn(word, a + b)  # a profiler sees its copy's path
        self.assertIn("over 2 MB: 1 left out", out)
        self.assertEqual("links: 1 left out" in out, links)
        self.assertEqual(self.do("copies", run, theirs)[0], 1)  # once a run

    def test_the_letters_are_drawn(self):
        mine, theirs = self.project("mine", {"a": "a"}), self.project("theirs", {"b": "b"})
        for order, first in ((lambda s: None, "the user's project"), (lambda s: s.reverse(), theirs)):
            run, _, _ = self.prepared(mine)
            with contextlib.redirect_stdout(io.StringIO()):
                compare.copies(run, [theirs], order)
            self.assertEqual(compare.load(run)["copies"]["A"]["what"], first)

    def test_another_ref_than_the_checkouts(self):
        mine = self.project("mine", {"a": "old"})
        clone = os.path.join(self.tmp, "clone")
        self.git(self.tmp, "clone", "-q", "file://" + mine, clone)
        self.write("mine/a", "new")
        self.git(mine, "commit", "-qam", "two")
        self.git(clone, "fetch", "-q")
        run, about, _ = self.prepared(clone, "--ref", "origin/main")
        status, out = self.do("copies", run, mine)
        self.assertEqual(status, 0, out)
        for c in compare.load(run)["copies"].values():
            self.assertEqual(c["commit"], about["commit"])
            with open(os.path.join(c["folder"], "a")) as f:
                self.assertEqual(f.read(), "new")

    def test_what_names_a_github_repository(self):
        for given in ("o/r", "https://github.com/o/r", "github.com/o/r.git", "git@github.com:o/r.git", "https://www.github.com/o/r/"):
            self.assertEqual(compare.GITHUB.fullmatch(given).group(1), "o/r", given)
        run, _, _ = self.prepared(self.project("mine", {"a": "a"}))
        for given in ("o/r@dev", "https://github.com/o/r@dev", "o/r@feat/x-1.2"):
            self.assertEqual(compare.GITHUB.fullmatch(given).groups(), ("o/r", given.split("@")[1]), given)
        for given in ("https://evil.example/o/r", "ext::sh -c x", "--upload-pack=x", "o", "o/r/tree/main", "o/r@", "o/r@--upload-pack=x",
                      "o/r@a:b", "o/r@a b"):
            status, out = self.do("copies", run, *(["--"] if given.startswith("-") else []), given)
            self.assertEqual(status, 1, given)
            self.assertIn("neither a folder nor a GitHub repository", out)


class Branches(Case):
    """On 25 December 2026 a real comparison read a main branch 11 weeks old: the project's newer work was on other branches,
    and nothing said so."""
    # what `gh api graphql` answered for that project, with fewer branches, and one name no one should print
    ANSWER = {"data": {"repository": {"defaultBranchRef": {"name": "main"}, "refs": {"nodes": [
        {"name": "main", "target": {"committedDate": "2026-10-07T03:16:56Z"}},
        {"name": "pose_proofread_client", "target": {"committedDate": "2026-10-05T18:00:00Z"}},
        {"name": "av1-playback", "target": {"committedDate": "2026-12-22T21:41:12Z"}},
        {"name": "Agents:`rm`", "target": {"committedDate": "2026-12-23T00:00:00Z"}},
        {"name": "old", "target": {}}]}}}}

    def copied(self, given, answer=None, status=0):
        """copies() of a made-up project on GitHub, which is a folder here: (what it printed, its entry in run.json, its files)."""
        theirs = self.project("theirs", {"b": "main"})
        self.git(theirs, "checkout", "-q", "-b", "av1-playback")
        self.write("theirs/b", "newer")
        self.git(theirs, "commit", "-qam", "two")
        self.git(theirs, "checkout", "-q", "main")
        run, _, _ = self.prepared(self.project("mine", {"a": "a"}))
        real, asked = subprocess.run, []

        def ran(args, **kw):
            if args[0] == "gh":
                asked.append(args)
                return subprocess.CompletedProcess(args, status, json.dumps(answer or self.ANSWER), "gh: no access")
            return real([a.replace("https://github.com/o/r.git", "file://" + theirs) for a in args], **kw)
        with mock.patch.object(compare.subprocess, "run", ran):
            code, out = self.do("copies", run, given)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(asked), 1)  # the user's own project isn't asked about
        entry = next(c for c in compare.load(run)["copies"].values() if c["what"] == "o/r")
        with open(os.path.join(entry["folder"], "b")) as f:
            return out, entry, f.read()

    def test_the_main_branch_and_the_newer_ones(self):
        out, entry, text = self.copied("o/r")
        self.assertEqual(text, "main")
        self.assertIn("copied: its branch main. Others, changed last: av1-playback (2026-12-22), pose_proofread_client (2026-10-05)", out)
        self.assertNotIn("rm", out)
        self.assertEqual(entry["branch"], "main")
        self.assertEqual(entry["other branches"][0], "av1-playback (2026-12-22)")

    def test_a_branch_the_user_names(self):
        out, entry, text = self.copied("https://github.com/o/r@av1-playback")
        self.assertEqual(text, "newer")
        self.assertIn("copied: its branch av1-playback. Others, changed last: main (the main one), pose_proofread_client", out)
        self.assertEqual(entry["branch"], "av1-playback")

    def test_without_an_answer_the_copy_is_still_made(self):
        for n, (answer, status) in enumerate((({}, 1), ({"data": {"repository": None}}, 0))):
            with self.subTest(n):
                out, entry, text = self.copied("o/r", answer or None, status)
                self.assertEqual(text, "main")
                self.assertIn("which branches it has isn't known", out)
                self.assertNotIn("branch", entry)
            shutil.rmtree(os.path.join(self.tmp, "theirs"))
            shutil.rmtree(os.path.join(self.tmp, "mine"))


class Skill(unittest.TestCase):
    def test_no_dollar_sign_stands_before_a_number(self):
        # Claude Code puts the user's own words in a skill's $1, $6…: a price of $6 read "about use more" (24 December 2026)
        for name in ("compare", "review", "retro"):
            with open(os.path.join(HERE, "..", "..", name, "SKILL.md"), encoding="utf-8") as f:
                self.assertNotRegex(f.read(), r"\$\d", name)

    def test_the_record_names_this_version(self):
        plugin = os.path.join(HERE, "..", "..", "..")
        with open(os.path.join(plugin, ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
            version = json.load(f)["version"]
        with open(os.path.join(HERE, "..", "SKILL.md"), encoding="utf-8") as f:
            self.assertIn(f"(this plugin's version: `{version}`)", f.read())


class Collect(Case):
    """The agents' reports, from the transcripts Claude Code wrote."""

    def setUp(self):
        super().setUp()
        self.run_folder = os.path.join(self.tmp, "runs", "2026-12-24-1")
        self.write("runs/2026-12-24-1/run.json", json.dumps({"copies": {"A": {}, "B": {}}}))
        self.write("runs/2026-12-24-1/headings.md", "".join(f"{n}. Heading {n}\n" for n in range(1, 8)))
        self.session = os.path.join(self.tmp, "p", "s")
        shutil.copytree(os.path.join(HERE, "testdata", "session"), self.session)
        self.agents = {}
        for n in "123":
            path = os.path.join(self.session, "subagents", f"agent-{n}.jsonl")
            with open(path, encoding="utf-8") as f:
                text = f.read().replace("RUNFOLDER", json.dumps(self.run_folder)[1:-1])
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            os.utime(path, (int(n), int(n)))
            self.agents[text.split("\\n")[0].split('"')[-1]] = path

    def collect(self):
        return self.do("collect", self.run_folder, "--transcript", self.session + ".jsonl")

    def saved(self, name):
        with open(os.path.join(self.run_folder, name), encoding="utf-8") as f:
            return f.read()

    def test_the_real_reports_are_saved_whole(self):
        status, out = self.collect()
        self.assertEqual(status, 0, out)
        self.assertRegex(out, r"profile-A\.md: [\d,]+ words, statements marked \[code\] \d\d, \[docs\] \d+, \[inferred\] \d")
        self.assertTrue(self.saved("profile-A.md").startswith("## 1. Purpose"))
        self.assertIn("quillmarsh.sh", self.saved("profile-B.md"))
        self.assertIn("**The differences that matter most**", self.saved("comparison-AB.md"))
        self.assertIn("What I could not judge", self.saved("comparison-AB.md"))

    def test_another_runs_agents_dont_count(self):
        self.write("runs/2026-12-24-2/run.json", json.dumps({"copies": {"A": {}, "B": {}}}))
        status, out = self.do("collect", self.run_folder[:-1] + "2", "--transcript", self.session + ".jsonl")
        self.assertEqual(status, 1)
        self.assertIn("no profiler or comparer", out)

    def test_what_a_report_lacks(self):
        self.write("runs/2026-12-24-1/headings.md", "".join(f"{n}. Heading {n}\n" for n in range(1, 41)))
        status, out = self.collect()
        self.assertEqual(status, 1)
        self.assertIn("profile-A.md lacks heading 40", out)

    def append(self, letter, *content, reply="last"):
        with open(self.agents[f"Project: {letter}"], "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": {"id": reply, "role": "assistant", "content": list(content)}}) + "\n")

    def test_an_agent_still_at_work_has_no_report(self):
        self.append("A", {"type": "text", "text": "Now the tests."}, {"type": "tool_use", "id": "t", "name": "Read", "input": {}})
        status, out = self.collect()
        self.assertEqual(status, 1)
        self.assertIn("profile-A.md: the agent has no report yet", out)

    def test_a_report_handed_back_with_a_tool(self):
        self.append("A", {"type": "tool_use", "id": "t", "name": "SubagentHandback", "input": {"message": "## 1 only this [code]"}})
        self.assertIn("lacks heading 2", self.collect()[1])
        self.assertEqual(self.saved("profile-A.md"), "## 1 only this [code]\n")

    def test_marks_with_their_place_inside_count(self):
        self.assertEqual(compare.marked("[code] a. [code: x.py, main] b. [docs, code] c. [codec] d. [docs]", "code"), 3)


if __name__ == "__main__":
    unittest.main()
