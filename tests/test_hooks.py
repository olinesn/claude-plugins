#!/usr/bin/env python3
"""Runs every plugin's hooks the way Claude Code does, in a throwaway HOME. Run: python3 tests/test_hooks.py

Each SessionStart command must exit 0, and each plugin with a SessionStart hook must print something, since that
output is the rule the session gets. Every other hook must exit 0 on an empty event and print nothing or JSON."""
import glob, json, os, subprocess, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGINS = sorted(glob.glob(os.path.join(ROOT, "plugins", "*", "hooks", "hooks.json")))


def run(command, plugin_root, home, stdin="{}"):
    env = dict(os.environ, CLAUDE_PLUGIN_ROOT=plugin_root, HOME=home, AGENTOPS_HOME=os.path.join(home, ".agentops"))
    for k in ("AGENTOPS_REGISTRY", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID"):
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

    def test_in_lab_rule_reaches_sessions_from_either_plugin(self):
        texts = {}
        for name in ("architect", "agentops"):
            root = os.path.join(ROOT, "plugins", name)
            hooks = json.load(open(os.path.join(root, "hooks", "hooks.json")))["hooks"]["SessionStart"]
            out = "".join(run(h["command"], root, self.home).stdout for g in hooks for h in g["hooks"])
            self.assertIn("`In the lab:`", out, name)
            texts[name] = open(os.path.join(root, "hooks", "in-lab.md")).read()
        self.assertEqual(texts["architect"], texts["agentops"], "the two copies of in-lab.md must match")


if __name__ == "__main__":
    unittest.main()
