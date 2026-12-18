#!/usr/bin/env python3
"""Tests for dev/ci-local.sh's last checks (ruff, claude plugin validate). Run: python3 tests/test_ci_local.py

On 18 December, under rig.sh (whose PATH has no ruff), ci-local.sh printed `skip  ruff (not installed)` and ended
ALL PASSED, so a run that never ran ruff looked complete. Each test runs the script in a throwaway repository whose
workflow has no test steps, with a PATH and a HOME it controls, and stand-ins for uvx, ruff and claude."""
import os, shutil, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "dev", "ci-local.sh")
WORKFLOW = """name: Checks
jobs:
  ruff:
    steps:
      - run: python -m pip install ruff==0.17.6
      - run: ruff check --output-format github .
"""
SYSTEM = "/usr/bin:/bin"  # git, sed, awk, mktemp; no ruff, uvx or claude


@unittest.skipIf(os.name == "nt", "a bash script")
@unittest.skipIf(any(shutil.which(t, path=SYSTEM) for t in ("ruff", "uvx", "claude")),
                 "ruff, uvx or claude is in /usr/bin or /bin here")
class CiLocal(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.repo = os.path.join(self.dir, "repo")
        os.makedirs(os.path.join(self.repo, ".github", "workflows"))
        os.makedirs(os.path.join(self.repo, "dev"))
        with open(os.path.join(self.repo, ".github", "workflows", "checks.yml"), "w") as f:
            f.write(WORKFLOW)
        shutil.copy(SCRIPT, os.path.join(self.repo, "dev", "ci-local.sh"))
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.home = os.path.join(self.dir, "home")
        self.bin = os.path.join(self.dir, "bin")
        os.makedirs(self.home)
        os.makedirs(self.bin)
        self.log = os.path.join(self.dir, "calls.log")

    def fake(self, name, exit_code=0, where=None):
        path = os.path.join(where or self.bin, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(f"#!/bin/sh\necho {name} \"$*\" >> '{self.log}'\nexit {exit_code}\n")
        os.chmod(path, 0o755)

    def run_it(self):
        r = subprocess.run(["bash", os.path.join(self.repo, "dev", "ci-local.sh"), sys.executable],
                           cwd=self.repo, capture_output=True, text=True, timeout=300,
                           env={"PATH": self.bin + os.pathsep + SYSTEM, "HOME": self.home,
                                "TMPDIR": self.dir})
        lines = r.stdout.strip().splitlines()
        calls = []
        if os.path.exists(self.log):
            with open(self.log) as f:
                calls = f.read().splitlines()
        return r.returncode, lines, calls

    def test_without_ruff_it_runs_the_workflows_ruff_through_uvx(self):
        self.fake("uvx")
        self.fake("claude")
        code, lines, calls = self.run_it()
        self.assertIn("uvx ruff@0.17.6 check -q .", calls)
        self.assertTrue(any(line.startswith("ok    ruff check . (uvx ruff@0.17.6)") for line in lines), lines)
        self.assertEqual((code, lines[-1]), (0, "ALL PASSED"), lines)

    def test_uvx_and_claude_in_local_bin_are_found_off_path(self):
        # rig.sh's PATH leaves out ~/.local/bin, where uv and claude install
        local = os.path.join(self.home, ".local", "bin")
        self.fake("uvx", where=local)
        self.fake("claude", where=local)
        code, lines, calls = self.run_it()
        self.assertEqual(calls, ["uvx ruff@0.17.6 check -q .", "claude plugin validate ."])
        self.assertEqual((code, lines[-1]), (0, "ALL PASSED"), lines)

    def test_a_ruff_on_path_comes_first(self):
        self.fake("ruff")
        self.fake("uvx")
        self.fake("claude")
        code, lines, calls = self.run_it()
        self.assertEqual(calls, ["ruff check -q .", "claude plugin validate ."])
        self.assertEqual(code, 0, lines)

    def test_with_no_ruff_and_no_uvx_the_run_is_not_complete(self):
        self.fake("claude")
        code, lines, _ = self.run_it()
        self.assertIn("GAP   ruff check . not run: neither ruff nor uvx is installed", lines)
        self.assertEqual((code, lines[-1]), (1, "INCOMPLETE: NOT RUN: ruff check ."), lines)

    def test_every_gap_is_named_on_the_last_line(self):
        code, lines, _ = self.run_it()
        self.assertEqual((code, lines[-1]), (1, "INCOMPLETE: NOT RUN: ruff check ., claude plugin validate ."),
                         lines)

    def test_a_failure_and_a_gap_are_both_on_the_last_line(self):
        self.fake("uvx", exit_code=1)
        code, lines, _ = self.run_it()
        self.assertIn("FAIL  ruff check . (uvx ruff@0.17.6)", lines)
        self.assertEqual((code, lines[-1]), (1, "FAILURES above; also NOT RUN: claude plugin validate ."), lines)


if __name__ == "__main__":
    unittest.main()
