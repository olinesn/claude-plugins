#!/usr/bin/env python3
"""Tests for the dev/ scripts that say whether a check ran. Run: python3 tests/test_dev_scripts.py

On 18 December two of them said a check had run when it hadn't:
- ci-local.sh, under rig.sh (whose PATH has no ruff), printed `skip  ruff (not installed)` and ended ALL PASSED.
- live-hook.sh printed `ran:` and exited 0 for commands that Claude Code's own permission check refused after the
  hooks had answered (a multi-line `git commit`, a here-document written to a file), so they never ran.
Each test runs the script with a PATH and a HOME it controls, and stand-ins for uvx, ruff and claude."""
import json, os, shutil, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "dev", "ci-local.sh")
LIVE_HOOK = os.path.join(ROOT, "dev", "live-hook.sh")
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


COMMAND = "git commit -q -F - <<'EOF'\nnote\nEOF"


def events(result=None, is_error=False, command=COMMAND, hook="(nothing)"):
    """A headless session's stream-json, as `claude -p --output-format stream-json` writes it: the session asks to
    run the command, a PreToolUse hook answers, and (unless result is None) the tool's result comes back."""
    out = [{"type": "assistant", "message": {"content": [
               {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": command}}]}},
           {"type": "system", "subtype": "hook_response", "hook_name": "PreToolUse:Bash", "outcome": "success",
            "output": hook}]
    if result is not None:
        out.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": is_error,
             "content": [{"type": "text", "text": result}]}]}})
    out.append({"type": "result", "result": "done"})
    return "".join(json.dumps(e) + "\n" for e in out)


@unittest.skipIf(os.name == "nt", "a bash script")
class LiveHook(unittest.TestCase):
    """live-hook.sh with a stand-in claude that prints a canned session's events."""

    def run_it(self, stream):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "events.json"), "w") as f:
            f.write(stream)
        os.makedirs(os.path.join(d, "bin"))
        with open(os.path.join(d, "bin", "claude"), "w") as f:
            f.write(f"#!/bin/sh\ncat '{d}/events.json'\n")
        os.chmod(os.path.join(d, "bin", "claude"), 0o755)
        path = os.pathsep.join([os.path.join(d, "bin"), os.path.dirname(sys.executable), SYSTEM])
        r = subprocess.run(["bash", LIVE_HOOK, "architect", COMMAND], cwd=d, capture_output=True, text=True,
                           timeout=60, env={"PATH": path, "HOME": d, "TMPDIR": d})
        outcome = [line for line in r.stdout.splitlines() if line.startswith("outcome:")]
        return r.returncode, outcome, r.stdout

    def test_a_command_that_ran_says_so(self):
        self.assertEqual(self.run_it(events("[main 1a2b3c4] note"))[:2], (0, ["outcome: the command ran"]))

    def test_a_command_that_ran_and_failed_still_ran(self):
        code, outcome, _ = self.run_it(events("Exit code 1\nnothing to commit", is_error=True))
        self.assertEqual((code, outcome), (0, ["outcome: the command ran"]))

    def test_a_command_a_hook_held_did_not_run(self):
        code, outcome, out = self.run_it(events("PreToolUse:Bash hook error: Not recorded yet: …", is_error=True,
                                                hook='{"hookSpecificOutput": {"permissionDecision": "deny"}}'))
        self.assertEqual((code, outcome), (3, ["outcome: a hook held it; the command didn't run"]))
        self.assertIn('"permissionDecision": "deny"', out)

    def test_a_command_claude_code_refused_is_not_reported_as_run(self):
        # 18 December: the hooks answered nothing, then Claude Code's own check refused the multi-line command
        for refusal in ("This command requires approval",
                        "Contains brace with quote character (expansion obfuscation)",
                        "This Bash command contains multiple operations. The following part requires approval: git"):
            with self.subTest(refusal):
                code, outcome, out = self.run_it(events(refusal, is_error=True))
                self.assertEqual(code, 4, out)
                self.assertEqual(outcome, ["outcome: NOT RUN: Claude Code's own permission check refused it after "
                                           "the hooks answered: " + refusal])

    def test_a_session_that_never_asked_did_not_run_it(self):
        code, outcome, _ = self.run_it(events("ok", command="ls"))
        self.assertEqual((code, outcome), (1, ["outcome: NOT RUN: the session never asked to run it"]))


if __name__ == "__main__":
    unittest.main()
