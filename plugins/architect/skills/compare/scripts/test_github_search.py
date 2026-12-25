"""The searcher's one command: what it sends, what it refuses to send, its limits, and what it prints of GitHub's real
answers (testdata/gh.json, recorded from the GitHub CLI's own repository).

Run: python plugins/architect/skills/compare/scripts/test_github_search.py
"""
import contextlib
import copy
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import github_search as search  # noqa: E402

with open(os.path.join(HERE, "testdata", "gh.json"), encoding="utf-8") as f:
    REAL = json.load(f)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run_folder = os.path.join(self.tmp, "run")
        os.mkdir(self.run_folder)
        self.about(own=["someone/quill-recorder"], names=["quill-recorder", "someone", "Featherlight"])
        names = os.path.join(self.tmp, "names.txt")
        with open(names, "w") as f:
            f.write("labquill\n")
        env = dict(os.environ, PR_STANDARDS_PRIVATE_NAMES=names, CLAUDE_CONFIG_DIR=self.tmp, HOME=self.tmp)
        env.pop("ARCHITECT_SEARCH_NAMES", None)
        for cm in (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(search, "gh", self.gh),
                   mock.patch.object(search.web_guard, "machine_names", lambda: [("this machine's user name", "pwilliams")]),
                   mock.patch.object(search.web_guard, "repository_names", lambda cwd: [])):
            cm.__enter__()
            self.addCleanup(cm.__exit__, None, None, None)
        self.sent, self.slept, self.clock = [], [], 1_798_000_000.0
        self.answers = copy.deepcopy(REAL)
        self.gh_errors = []

    def about(self, **about):
        with open(os.path.join(self.run_folder, "run.json"), "w") as f:
            json.dump(about, f)

    def gh(self, *args):
        if args == ("api", "rate_limit"):
            return json.dumps(self.answers["rate_limit"])
        self.sent.append(args)
        if self.gh_errors:
            raise search.Failed(self.gh_errors.pop(0))
        kind = args[1] if args[0] == "search" else "read" if args[1] == "graphql" else "owner" if args[1].startswith("users/") else "file"
        return json.dumps(self.answers[kind])

    def do(self, *args):
        """(exit status, what it printed)"""
        def sleep(seconds):
            self.slept.append(seconds)
            self.clock += seconds
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = search.main(["--run", self.run_folder, *args], sleep, lambda: self.clock)
        return status, out.getvalue()

    def log(self):
        with open(os.path.join(self.run_folder, "searches.jsonl"), encoding="utf-8") as f:
            return [json.loads(line) for line in f]


class Searching(Case):
    def test_real_repositories_are_listed_and_kept_for_later(self):
        status, out = self.do("repos", "command line tool", 'pull "status checks"')
        self.assertEqual(status, 0)
        self.assertIn("### repos: command line tool\n4 results\ncli/cli | 47773 stars | pushed 2026-12-24 | GitHub’s official", out)
        self.assertIn("cli/cli (listed before)", out)  # once in full is enough
        self.assertIn("(2 of 45 calls used)", out)
        self.assertEqual(self.sent[1][-3:], ("--", "pull", "status checks"))  # gh quotes a word with a space: a phrase
        self.assertIn("--visibility=public", self.sent[0])
        self.assertEqual([c["query"] for c in self.log()], ["command line tool", 'pull "status checks"'])
        self.assertIn("cli/cli", self.log()[0]["repos"])

    def test_where_it_looks(self):
        self.do("repos", "--readme", "a b")
        self.do("repos", "--topic", "pose tracking")
        self.do("code", "--language", "python", "import h264_nvenc")
        self.assertIn("--match=readme", self.sent[0])
        self.assertEqual(self.sent[1][-2:], ("topic:pose", "topic:tracking"))
        self.assertIn("--language=python", self.sent[2])
        self.do("repos", "somebody's tool")  # an apostrophe isn't an open quote
        self.assertEqual(self.sent[3][-2:], ("somebody's", "tool"))

    def test_real_code_results_by_repository_without_private_ones(self):
        self.answers["code"].append({"path": "a.py", "repository": {"nameWithOwner": "me/secret", "isPrivate": True}})
        status, out = self.do("code", "rate_limit")
        self.assertEqual(status, 0)
        self.assertRegex(out, r"(?m)^cli/cli: \S+\.go")
        self.assertNotIn("secret", out + json.dumps(self.log()))

    def test_the_project_itself_and_its_forks_are_left_out_without_a_name(self):
        for name in ("someone/quill-recorder", "Another/Quill-Recorder"):
            self.answers["repos"].append(dict(self.answers["repos"][0], fullName=name))
        out = self.do("repos", "command line")[1]
        self.assertIn("6 results; 2 left out: the project itself", out)
        self.assertNotIn("quill", (out + json.dumps(self.log())).lower())

    def test_link_lists_take_one_line(self):
        self.answers["repos"].append(dict(self.answers["repos"][0], fullName="a/awesome-shell"))
        self.assertIn("\nLink lists: a/awesome-shell\n", self.do("repos", "command line")[1])


class Names(Case):
    def test_a_listed_name_or_the_projects_own_is_never_sent(self):
        for query in ("LabQuill recorder", "quill recorder camera", "featherlight", "by someone", "pwilliams code"):
            for kind in ("repos", "code"):
                status, out = self.do(kind, query)
                self.assertEqual(status, 1, query)
                self.assertIn("Not sent: it names something private", out)
        self.assertEqual(self.sent, [])
        self.assertIn("0 calls of 45, 10 refused", self.do("log")[1])
        self.assertNotIn("quill", json.dumps(self.log()).lower())  # nor kept

    def test_a_name_beside_the_query_isnt_sent_either(self):
        """Found on 25 December 2026: only the query was read, so a language or a file's path took a name out, and a topic of
        two words was read as "topic:quill topic:recorder"."""
        self.do("repos", "command line")
        self.assertEqual(len(self.sent), 1)
        for args in (("code", "--language", "labquill", "ring buffer"), ("code", "--language", "Quill Recorder", "ring buffer"),
                     ("code", "--language", "pwilliams", "ring buffer"), ("repos", "--topic", "quill recorder"),
                     ("repos", "--topic", "camera feather-light"), ("repos", "--readme", "labquill"),
                     ("file", "cli/cli", "docs/labquill.md"), ("file", "cli/cli", "home/pwilliams/quill recorder.md")):
            status, out = self.do(*args)
            self.assertEqual((status, len(self.sent)), (1, 1), args)
            self.assertIn("Not sent: it names something private", out)
        self.assertNotIn("quill", json.dumps(self.log()).lower())
        for args in (("code", "--language", "C++", "ring buffer"), ("repos", "--topic", "camera recording"), ("file", "cli/cli", "docs/a b.md")):
            self.assertEqual(self.do(*args)[0], 0, args)
        self.assertEqual(len(self.sent), 4)

    def test_one_refused_query_doesnt_stop_the_next(self):
        status, out = self.do("repos", "labquill", "camera recorder")
        self.assertEqual((status, len(self.sent)), (1, 1))

    def test_lists_that_cant_be_read_stop_every_query(self):
        os.remove(os.environ["PR_STANDARDS_PRIVATE_NAMES"])
        status, out = self.do("repos", "camera recorder")
        self.assertEqual((status, self.sent), (1, []))
        self.assertIn("can't be checked", out)

    def test_a_folder_that_no_run_made(self):
        for content in (None, "{}", "[]", "not json"):
            path = os.path.join(self.run_folder, "run.json")
            if content is None:
                os.remove(path)
            else:
                with open(path, "w") as f:
                    f.write(content)
            with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()):
                self.do("repos", "camera")
            self.assertEqual(e.exception.code, 2, content)
        self.assertEqual(self.sent, [])


class Reading(Case):
    def test_a_real_repository_and_one_that_is_gone(self):
        self.do("repos", "command line")
        with open(os.path.join(self.run_folder, "searches.jsonl"), "a") as f:
            f.write(json.dumps({"kind": "code", "query": "x", "repos": ["cli/no-such-repository-here"], "results": 1}) + "\n")
        status, out = self.do("read", "--chars", "400", "cli/cli", "cli/no-such-repository-here")
        self.assertEqual(status, 0)
        self.assertRegex(out, r"=== cli/cli \| \d+ stars \| made 2019-10-03, pushed 2026-\d\d-\d\d \| Go \| licence MIT\nAbout: GitHub")
        self.assertIn("README, first 400 of", out)
        self.assertNotIn("<", out.split("README")[1])
        self.assertIn("=== cli/no-such-repository-here: it can't be read", out)

    def test_only_what_a_search_listed(self):
        for args in (("read", "cli/cli"), ("owner", "cli"), ("file", "cli/cli", "LICENSE")):
            status, out = self.do(*args)
            self.assertEqual((status, self.sent), (1, []), args)
            self.assertIn("listed", out)
        self.do("repos", "command line")
        for args in (("read", 'cli/cli"){id}x:repository(owner:"a'), ("file", "cli/cli", "../../../user"), ("file", "cli/cli", "/etc/passwd")):
            self.assertEqual(self.do(*args)[0], 1, args)
        self.assertEqual(len(self.sent), 1)

    def test_a_real_file_folder_and_owner(self):
        self.do("repos", "command line")
        self.assertIn("MIT License", self.do("file", "cli/cli", "LICENSE")[1])
        self.answers["file"] = REAL["folder"]
        self.assertIn(REAL["folder"][0]["name"], self.do("file", "cli/cli", "script")[1])
        out = self.do("owner", "cli")[1]
        self.assertIn(REAL["owner"][0]["full_name"], out)
        self.assertIn(REAL["owner"][0]["full_name"].lower(), search.Run(self.run_folder).seen)


class Limits(Case):
    def test_it_waits_only_when_githubs_limit_is_used_up(self):
        self.do("code", "a b")
        self.assertEqual(self.slept, [])
        self.answers["rate_limit"]["resources"]["code_search"] = {"remaining": 0, "reset": self.clock + 20}
        self.do("code", "a b")
        self.assertEqual(self.slept, [21])
        self.do("repos", "a b")  # another limit
        self.assertEqual(self.slept, [21])

    def test_a_refusal_for_the_rate_is_tried_once_more(self):
        self.gh_errors = ["HTTP 403: API rate limit exceeded"]
        self.assertEqual(self.do("code", "a b")[0], 0)
        self.assertEqual((self.slept, len(self.sent)), ([30], 2))
        self.gh_errors = ["HTTP 422: Validation Failed"]
        self.assertEqual(self.do("code", "a b")[0], 1)

    def test_a_run_has_45_calls(self):
        with open(os.path.join(self.run_folder, "searches.jsonl"), "w") as f:
            f.write((json.dumps({"kind": "code", "query": "x", "repos": [], "results": 0}) + "\n") * 44
                    + (json.dumps({"kind": "refused", "query": "-", "repos": [], "refused": ["a name"]}) + "\n") * 3)
        status, out = self.do("repos", "a b", "c d")
        self.assertEqual((status, len(self.sent)), (1, 1))  # what was refused doesn't count
        self.assertIn("45 calls are used up", out)

    def test_too_much_in_one_call(self):
        for args in (["repos", *"abcdefg"], ["read", *(f"a/{i}" for i in range(9))]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.do(*args)


if __name__ == "__main__":
    unittest.main()
