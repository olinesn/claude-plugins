#!/usr/bin/env python3
"""Runs every plugin's hooks the way Claude Code does, in a throwaway HOME. Run: python3 tests/test_hooks.py

Each SessionStart command must exit 0, and each plugin with a SessionStart hook must print something, since that
output is the rule the session gets. Every other hook must exit 0 on an empty event and print nothing or JSON."""
import glob, json, os, re, subprocess, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGINS = sorted(glob.glob(os.path.join(ROOT, "plugins", "*", "hooks", "hooks.json")))


def run(command, plugin_root, home, stdin="{}"):
    env = dict(os.environ, CLAUDE_PLUGIN_ROOT=plugin_root, HOME=home, AGENTOPS_HOME=os.path.join(home, ".agentops"))
    for k in ("PR_STANDARDS_HOME", "AGENTOPS_REGISTRY", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID"):
        env.pop(k, None)
    return subprocess.run(["bash", "-c", command], env=env, input=stdin, capture_output=True, text=True,
                          cwd=home, timeout=60)


class Hooks(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def test_found_the_plugins_with_hooks(self):
        names = [os.path.basename(os.path.dirname(os.path.dirname(p))) for p in PLUGINS]
        self.assertIn("architect", names)
        self.assertIn("agentops", names)
        self.assertIn("pr-standards", names)

    def test_session_start_prints_each_plugins_rules(self):
        for path in PLUGINS:
            root = os.path.dirname(os.path.dirname(path))
            groups = json.load(open(path))["hooks"].get("SessionStart", [])
            out = ""
            for g in groups:
                for h in g["hooks"]:
                    r = run(h["command"], root, self.home)
                    self.assertEqual(r.returncode, 0, f"{path}: {h['command']}\n{r.stderr}")
                    out += r.stdout
            if groups:
                self.assertTrue(out.strip(), f"{path}: SessionStart printed nothing")

    def test_other_hooks_stay_quiet_on_an_empty_event(self):
        for path in PLUGINS:
            root = os.path.dirname(os.path.dirname(path))
            for event, groups in json.load(open(path))["hooks"].items():
                if event == "SessionStart":
                    continue
                for g in groups:
                    for h in g["hooks"]:
                        r = run(h["command"], root, self.home)
                        self.assertEqual(r.returncode, 0, f"{path} {event}: {r.stderr}")
                        if r.stdout.strip():
                            json.loads(r.stdout)  # anything a hook prints past SessionStart must be JSON

    def test_in_lab_rule_is_printed_by_agentops_only(self):
        outs = {}
        for path in PLUGINS:
            root = os.path.dirname(os.path.dirname(path))
            hooks = json.load(open(path))["hooks"].get("SessionStart", [])
            outs[os.path.basename(root)] = "".join(run(h["command"], root, self.home).stdout
                                                   for g in hooks for h in g["hooks"])
        printing = sorted(name for name, out in outs.items() if "`In the lab:`" in out)
        self.assertEqual(printing, ["agentops"])  # one copy per session, not one per plugin

    def test_in_lab_rule_keeps_its_parts(self):
        text = open(os.path.join(ROOT, "plugins", "agentops", "hooks", "in-lab.md")).read()
        for part in ("`In the lab:`", "SSH or Remote Desktop", '"Coordinator: work across agents"',
                     "mine: true", "send_message", "do not archive this session",
                     "the rig or place", "what to tell which session afterwards", "the date it was first asked",
                     "no `In the lab: none.`", "claude-code-remote", "has_more", "Couldn't check",
                     "not your other replies"):
            self.assertIn(part, text)

    def test_pr_standards_holds_a_bare_pull_request_once(self):
        path = os.path.join(ROOT, "plugins", "pr-standards", "hooks", "hooks.json")
        root = os.path.dirname(os.path.dirname(path))
        groups = json.load(open(path))["hooks"]["PreToolUse"]
        bash = [h["command"] for g in groups if g["matcher"] == "Bash" for h in g["hooks"]]
        self.assertEqual(len(bash), 1)
        for tool in ("mcp__github__create_pull_request", "mcp__github__update_pull_request",
                     "mcp__github__add_issue_comment"):  # where a title, description or comment is written
            self.assertTrue(any(re.fullmatch(g["matcher"], tool) for g in groups), tool)

        def event(command):
            return json.dumps({"session_id": "s", "cwd": self.home, "tool_name": "Bash",
                               "tool_input": {"command": command}})
        self.assertEqual(run(bash[0], root, self.home, event("ls -la")).stdout, "")
        first = run(bash[0], root, self.home, event("gh pr create --title T --body 'Fixes it.'"))
        self.assertEqual(first.returncode, 0, first.stderr)
        out = json.loads(first.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("Not checked", out["permissionDecisionReason"])
        again = run(bash[0], root, self.home, event("gh pr create --title T --body 'Fixes it.'"))
        self.assertEqual((again.returncode, again.stdout), (0, ""))  # held once, then through


if __name__ == "__main__":
    unittest.main()
