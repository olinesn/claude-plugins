"""dev/live-hook.sh says whether the command under test ran, with no live model call.

The fixtures under tests/fixtures/live_hook/ are real stream-json events from headless sessions that
dev/live-hook.sh started on 18 December 2026, cut down to the Bash calls, their results, the hook answers and the
result event (home folder renamed):

- refused_heredoc_commit: a multi-line `git commit -m "$(cat <<'EOF' ...)"` under `--allowedTools "Bash(<cmd>)"`.
  Every hook allowed it, then Claude Code's own permission check refused it. The old script printed `ran:` and
  exited 0.
- refused_redirect_outside: a here-document written to a file outside the session's folder: refused the same way.
- hook_deny: the architect's answer check denied the command.
- ran_with_guard: the multi-line commit ran, allowed by dev/live_hook_guard.py.

Run: python tests/test_live_hook.py (needs bash; LIVE_HOOK_SCRIPT names another copy of the script to test).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "fixtures", "live_hook")
sys.path.insert(0, os.path.join(ROOT, "dev"))

import live_hook_events  # noqa: E402
import live_hook_guard  # noqa: E402

SCRIPT = os.environ.get("LIVE_HOOK_SCRIPT") or os.path.join(ROOT, "dev", "live-hook.sh")


def fixture(name):
    return os.path.join(FIXTURES, name + ".jsonl")


def command_in(name):
    """The command of the fixture's first Bash call: the command the session was asked to run."""
    with open(fixture(name)) as f:
        for line in f:
            d = json.loads(line)
            if d["type"] == "assistant":
                return d["message"]["content"][0]["input"]["command"]
    raise AssertionError(f"no Bash call in {name}")


def verdict(name, command=None):
    with open(fixture(name)) as f:
        lines, status = live_hook_events.report(*live_hook_events.read(f), command or command_in(name))
    return lines, status


class EventsTest(unittest.TestCase):
    def test_a_command_claude_code_refused_is_not_run_and_fails(self):
        for name in ("refused_heredoc_commit", "refused_redirect_outside"):
            with self.subTest(name):
                lines, status = verdict(name)
                self.assertEqual(lines[-1], "verdict: refused by Claude Code's own permission check, not run")
                self.assertEqual(status, 1)
                self.assertFalse(any(line.startswith("ran:") for line in lines))

    def test_the_refusal_reason_is_printed(self):
        lines, _ = verdict("refused_heredoc_commit")
        self.assertIn("The following part requires approval", lines[1])

    def test_a_hook_deny_is_not_run_but_succeeds(self):
        lines, status = verdict("hook_deny")
        self.assertEqual(lines[-1], "verdict: denied by a hook, not run")
        self.assertIn("Not recorded yet", lines[1])
        self.assertEqual(status, 0)

    def test_a_command_that_ran(self):
        lines, status = verdict("ran_with_guard")
        self.assertEqual(lines[-1], "verdict: ran")
        self.assertEqual(status, 0)
        self.assertTrue(any("(live-hook.sh guard)" in line for line in lines))

    def test_a_different_command_is_not_the_one_under_test(self):
        lines, status = verdict("ran_with_guard", command="git status")
        self.assertIn("(not the command under test)", lines[0])
        self.assertEqual(lines[-1], "verdict: not run: the session never made a Bash call with this command")
        self.assertEqual(status, 1)

    def test_the_guard_denying_a_call(self):
        events = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "rm -rf x"}}]}},
            {"type": "system", "subtype": "hook_response", "hook_name": "PreToolUse:Bash", "exit_code": 0,
             "outcome": "success", "output": json.dumps({"hookSpecificOutput": {
                 "permissionDecision": "deny", "permissionDecisionReason": "live-hook.sh guard: only ..."}})},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                 "content": "PreToolUse:Bash hook error: live-hook.sh guard: only ..."}]}},
            {"type": "result", "result": "done", "permission_denials": [{"tool_use_id": "t1"}]},
        ]
        lines, status = live_hook_events.report(*live_hook_events.read(json.dumps(e) for e in events), "rm -rf x")
        self.assertIn("denied by live-hook.sh's guard", lines[-1])
        self.assertEqual(status, 1)

    def test_a_command_that_ran_and_failed_still_ran(self):
        events = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "false"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "Exit code 1"}]}},
            {"type": "result", "result": "done", "permission_denials": []},
        ]
        lines, status = live_hook_events.report(*live_hook_events.read(json.dumps(e) for e in events), "false")
        self.assertEqual(lines[1], "call 1: ran: Exit code 1")
        self.assertEqual(status, 0)


class GuardTest(unittest.TestCase):
    command = "git commit -q -m \"$(cat <<'EOF'\nfirst\n\nsecond\nEOF\n)\""

    def run_guard(self, call):
        p = subprocess.run([sys.executable, os.path.join(ROOT, "dev", "live_hook_guard.py")],
                           input=json.dumps(call), capture_output=True, text=True,
                           env=dict(os.environ, LIVE_HOOK_COMMAND=self.command), check=True)
        return json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"]

    def test_the_exact_command_is_allowed(self):
        self.assertEqual(self.run_guard({"tool_name": "Bash", "tool_input": {"command": self.command}}), "allow")

    def test_anything_else_is_denied(self):
        for call in ({"tool_name": "Bash", "tool_input": {"command": self.command + " && rm -rf ~"}},
                     {"tool_name": "Bash", "tool_input": {"command": "ls"}},
                     {"tool_name": "Write", "tool_input": {"file_path": "x", "content": self.command}},
                     {"tool_name": "Bash", "tool_input": {}}):
            with self.subTest(call):
                self.assertEqual(self.run_guard(call), "deny")

    def test_no_command_given_denies_everything(self):
        self.assertEqual(live_hook_guard.decide({"tool_name": "Bash", "tool_input": {"command": ""}}, None)[0],
                         "deny")


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class ScriptTest(unittest.TestCase):
    """dev/live-hook.sh end to end, with a stand-in `claude` that prints a fixture's events."""

    def run_script(self, name, command):
        with tempfile.TemporaryDirectory() as tmp:
            fake = os.path.join(tmp, "claude")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\n"
                        f'printf "%s\\n" "$@" > "{tmp}/argv"\n'
                        f'printf "%s" "$LIVE_HOOK_COMMAND" > "{tmp}/command"\n'
                        f'cat "{fixture(name)}"\n')
            os.chmod(fake, 0o755)
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], TMPDIR=tmp)
            p = subprocess.run(["bash", SCRIPT, "architect", command], cwd=tmp, env=env,
                               capture_output=True, text=True)
            with open(os.path.join(tmp, "argv")) as f:
                argv = f.read()
            with open(os.path.join(tmp, "command")) as f:
                passed = f.read()
        return p, argv, passed

    def test_a_refused_command_exits_1_and_says_so(self):
        command = command_in("refused_heredoc_commit")
        p, _, _ = self.run_script("refused_heredoc_commit", command)
        self.assertIn("verdict: refused by Claude Code's own permission check, not run", p.stdout)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)

    def test_a_command_that_ran_exits_0(self):
        p, _, _ = self.run_script("ran_with_guard", command_in("ran_with_guard"))
        self.assertIn("verdict: ran", p.stdout)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_a_hook_deny_exits_0(self):
        p, _, _ = self.run_script("hook_deny", command_in("hook_deny"))
        self.assertIn("verdict: denied by a hook, not run", p.stdout)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_the_session_gets_only_bash_and_the_guard(self):
        command = command_in("ran_with_guard")
        _, argv, passed = self.run_script("ran_with_guard", command)
        args = argv.split("\n")
        self.assertEqual(passed, command)
        self.assertEqual(args[args.index("--tools") + 1], "Bash")
        self.assertNotIn("--allowedTools", args)
        self.assertNotIn("bypassPermissions", argv)
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertIs(settings["enabledPlugins"]["architect@olinesn-tools"], False)
        (entry,) = settings["hooks"]["PreToolUse"]
        self.assertEqual(entry["matcher"], "*")
        self.assertIn("dev/live_hook_guard.py", entry["hooks"][0]["command"])


if __name__ == "__main__":
    unittest.main()
