#!/usr/bin/env python3
"""Tests for ready_check.py: a real throwaway git repo for file modes and .gitignore, and a stub `gh` on PATH
that answers from a fixture file. No network. Run: python3 test_ready_check.py (Python 3.9+, macOS or Linux)."""
import copy, json, os, shutil, stat, subprocess, sys, tempfile, textwrap, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, "ready_check.py")
sys.path.insert(0, HERE)
import ready_check  # noqa: E402

FAKE_GH = textwrap.dedent("""\
    #!{python}
    import json, os, sys
    path = sys.argv[-1]
    with open(os.environ["FAKE_GH_FIXTURES"]) as f:
        fixtures = json.load(f)
    path = path.split("?per_page")[0].split("&per_page")[0]
    if path not in fixtures:
        sys.stderr.write("gh: Not Found (HTTP 404) " + path + "\\n")
        sys.exit(1)
    print(json.dumps(fixtures[path]))
    """)

R, N = "o/r", 7


def run_git(cwd, *args, stdin=None):
    r = subprocess.run(["git", "-C", cwd] + list(args), input=stdin, capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """A repo whose head commit adds a normal file, a symlink named node_modules (which `node_modules/`
        doesn't ignore: that rule matches directories only) and a force-added file under ignored build/."""
        cls.tmp = tempfile.mkdtemp()
        cls.repo = os.path.join(cls.tmp, "repo")
        os.makedirs(cls.repo)
        g = lambda *a, **k: run_git(cls.repo, *a, **k)  # noqa: E731
        g("init", "-q")
        g("config", "user.email", "t@example.com")
        g("config", "user.name", "t")
        with open(os.path.join(cls.repo, ".gitignore"), "w") as f:
            f.write("node_modules/\nbuild/\n")
        g("add", ".gitignore")
        g("commit", "-q", "-m", "base")
        os.makedirs(os.path.join(cls.repo, "src"))
        os.makedirs(os.path.join(cls.repo, "build"))
        with open(os.path.join(cls.repo, "src", "a.py"), "w") as f:
            f.write("x = 1\n")
        with open(os.path.join(cls.repo, "build", "out.js"), "w") as f:
            f.write("built\n")
        g("add", "src/a.py")
        g("add", "-f", "build/out.js")
        # A symlink entry without making one on disk: the same tree on every system.
        blob = g("hash-object", "-w", "--stdin", stdin="../deps/node_modules")
        g("update-index", "--add", "--cacheinfo", "120000,%s,node_modules" % blob)
        g("commit", "-q", "-m", "fix")
        cls.head = g("rev-parse", "HEAD")
        bindir = os.path.join(cls.tmp, "bin")
        os.makedirs(bindir)
        fake = os.path.join(bindir, "gh")
        with open(fake, "w") as f:
            f.write(FAKE_GH.replace("{python}", sys.executable))
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
        cls.bindir = bindir

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def fixtures(self, **over):
        pr = {"number": N, "title": "Fix the parser", "draft": False, "mergeable": True,
              "mergeable_state": "clean", "body": "Stacked on nothing.\n\nThe break: ...\n\n"
              "🤖 Generated with [Claude Code](https://claude.com/claude-code)\n",
              "head": {"ref": "redteam/f1", "sha": self.head}, "base": {"ref": "main", "sha": "0" * 40}}
        pr.update(over.pop("pr", {}))
        fx = {
            "repos/o/r/pulls/7": pr,
            "repos/o/r/pulls/7/files": [{"filename": "src/a.py", "status": "added"}],
            "repos/o/r/commits/%s/check-runs" % self.head: {"check_runs": [
                {"name": "tests", "status": "completed", "conclusion": "success"},
                {"name": "lint", "status": "completed", "conclusion": "skipped"}]},
            "repos/o/r/commits/%s/status" % self.head: {"statuses": []},
            "repos/o/r/compare/main...%s" % self.head: {"behind_by": 0},
        }
        for k, v in over.items():
            fx[k.replace("FILES", "repos/o/r/pulls/7/files")
                 .replace("CHECKS", "repos/o/r/commits/%s/check-runs" % self.head)
                 .replace("STATUS", "repos/o/r/commits/%s/status" % self.head)
                 .replace("COMPARE", "repos/o/r/compare/main...%s" % self.head)] = v
        return fx

    def run_tool(self, fx, *extra, repo_dir=None):
        path = os.path.join(self.tmp, "fixtures.json")
        with open(path, "w") as f:
            json.dump(fx, f)
        env = dict(os.environ, PATH=self.bindir + os.pathsep + os.environ["PATH"],
                   FAKE_GH_FIXTURES=path, READY_CHECK_RETRY_DELAY="0")
        return subprocess.run([sys.executable, TOOL, R, str(N), "--repo-dir", repo_dir or self.repo] + list(extra),
                              capture_output=True, text=True, env=env)


class EndToEnd(Base):
    def test_clean_pr_is_ready(self):
        r = self.run_tool(self.fixtures())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("src/a.py", r.stdout)
        self.assertIn("verdict: ready", r.stdout)
        self.assertIn("| Stacked on nothing.", r.stdout)
        self.assertIn("| 🤖 Generated with", r.stdout)

    def test_symlink_and_ignored_file_are_flagged(self):
        files = [{"filename": "src/a.py", "status": "added"}, {"filename": "node_modules", "status": "added"},
                 {"filename": "build/out.js", "status": "added"}]
        r = self.run_tool(self.fixtures(FILES=files))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("node_modules: git stores it as a symlink (mode 120000)", r.stdout)
        self.assertIn("build/out.js: the repo's .gitignore rules ignore it", r.stdout)
        self.assertNotIn("src/a.py:", r.stdout)

    def test_removed_file_is_not_flagged(self):
        files = [{"filename": "build/old.js", "status": "removed"}]
        r = self.run_tool(self.fixtures(FILES=files))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_failing_running_and_status_checks_are_flagged(self):
        checks = {"check_runs": [{"name": "tests", "status": "completed", "conclusion": "failure"},
                                 {"name": "tests-macos", "status": "in_progress", "conclusion": None}]}
        status = {"statuses": [{"context": "ci/legacy", "state": "error"}]}
        r = self.run_tool(self.fixtures(CHECKS=checks, STATUS=status))
        self.assertEqual(r.returncode, 1)
        self.assertIn("check tests ended failure", r.stdout)
        self.assertIn("check tests-macos still in_progress", r.stdout)
        self.assertIn("check ci/legacy ended error", r.stdout)

    def test_no_checks_is_flagged(self):
        r = self.run_tool(self.fixtures(CHECKS={"check_runs": []}))
        self.assertEqual(r.returncode, 1)
        self.assertIn("no checks have run", r.stdout)

    def test_conflict_behind_and_draft(self):
        r = self.run_tool(self.fixtures(pr={"mergeable": False, "mergeable_state": "dirty"}))
        self.assertIn("in conflict with its base", r.stdout)
        self.assertNotIn("mergeable_state is dirty", r.stdout)
        # Behind a base nothing requires it to match: shown, not flagged (no CI round after every merge).
        r = self.run_tool(self.fixtures(COMPARE={"behind_by": 3}))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("behind base by: 3", r.stdout)
        # Behind where branch protection requires the branch to be up to date: flagged.
        r = self.run_tool(self.fixtures(pr={"mergeable_state": "behind"}, COMPARE={"behind_by": 3}))
        self.assertEqual(r.returncode, 1)
        self.assertIn("mergeable_state is behind", r.stdout)
        r = self.run_tool(self.fixtures(pr={"draft": True, "mergeable_state": "draft"}))
        self.assertIn("still a draft", r.stdout)
        self.assertNotIn("mergeable_state is draft", r.stdout)

    def test_unstable_state_is_flagged(self):
        r = self.run_tool(self.fixtures(pr={"mergeable_state": "unstable"}))
        self.assertEqual(r.returncode, 1)
        self.assertIn("mergeable_state is unstable", r.stdout)

    def test_double_footer_and_empty_body(self):
        body = "Fix.\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)\n\n---\n" \
               "_Generated by [Claude Code](https://claude.ai/code)_\n"
        r = self.run_tool(self.fixtures(pr={"body": body}))
        self.assertEqual(r.returncode, 1)
        self.assertIn('2 "Generated with/by" lines', r.stdout)
        # The owner's AI disclosure plus one footer is the normal shape, not a double footer.
        body = "🤖 *Auto-generated by Claude Code, not typed by olinesn.*\n\n## Why\n...\n\n---\n" \
               "_Generated by [Claude Code](https://claude.ai/code)_\n"
        r = self.run_tool(self.fixtures(pr={"body": body}))
        self.assertEqual(r.returncode, 0, r.stdout)
        r = self.run_tool(self.fixtures(pr={"body": None}))
        self.assertIn("the description is empty", r.stdout)

    def test_head_commit_not_local_is_flagged_not_crashed(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other, exist_ok=True)
        run_git(other, "init", "-q")
        r = self.run_tool(self.fixtures(), repo_dir=other)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("file modes (symlinks) weren't checked", r.stdout)

    def test_gh_error_exits_2(self):
        fx = self.fixtures()
        del fx["repos/o/r/pulls/7"]
        r = self.run_tool(fx)
        self.assertEqual(r.returncode, 2)
        self.assertIn("Not Found", r.stderr)

    def test_json(self):
        r = self.run_tool(self.fixtures(), "--json")
        out = json.loads(r.stdout)
        self.assertEqual(out["ready"], True)
        self.assertEqual(out["files"], ["src/a.py"])


class Assess(unittest.TestCase):
    """assess() alone, for the cases that don't need a repo."""
    BASE = {"pr": {"number": 1, "draft": False, "mergeable": True, "mergeable_state": "clean", "body": "x",
                   "head": {"ref": "b", "sha": "a" * 40}, "base": {"ref": "main"}},
            "files": [], "modes": {}, "ignored": [], "behind_by": 0, "statuses": [],
            "checks": [{"name": "t", "status": "completed", "conclusion": "success"}]}

    def flags(self, **over):
        d = copy.deepcopy(self.BASE)
        for k, v in over.items():
            if k == "pr":
                d["pr"].update(v)
            else:
                d[k] = v
        return ready_check.assess(d)[1]

    def test_submodule_flagged(self):
        f = self.flags(files=[{"filename": "vendor/x", "status": "added"}], modes={"vendor/x": "160000"})
        self.assertEqual(f, ["vendor/x: git stores it as a submodule (mode 160000)"])

    def test_pending_status_flagged(self):
        f = self.flags(statuses=[{"context": "deploy", "state": "pending"}])
        self.assertEqual(f, ["check deploy still in_progress"])

    def test_has_hooks_is_ready(self):
        self.assertEqual(self.flags(pr={"mergeable_state": "has_hooks"}), [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
