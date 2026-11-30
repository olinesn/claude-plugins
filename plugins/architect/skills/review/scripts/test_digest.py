#!/usr/bin/env python3
"""Regression tests for digest.py. Run: python3 test_digest.py"""
import json, os, subprocess, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
DIGEST = os.path.join(HERE, "digest.py")
SID = "11111111-2222-3333-4444-555555555555"


def msg(kind, text, t, sidechain=False):
    return json.dumps({"type": kind, "isSidechain": sidechain, "timestamp": t,
                       "message": {"role": kind, "content": text}})


def write(path, lines, mtime):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.utime(path, (mtime, mtime))


class DigestTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        proj = os.path.join(self.home, ".claude", "projects")
        now = time.time()
        old = [msg("user", "first request", "2026-01-01T00:00:00Z"),
               msg("assistant", "working", "2026-01-01T00:01:00Z")]
        new = old + [msg("user", "LATER REQUEST", "2026-01-01T00:30:00Z"),
                     msg("assistant", "done", "2026-01-01T00:31:00Z")]
        # "-a" sorts before "-b", so a naive glob()[0] picks the stale copy
        write(f"{proj}/-a/{SID}.jsonl", old, now - 3600)
        write(f"{proj}/-b/{SID}.jsonl", new, now)
        write(f"{proj}/-a/{SID}/subagents/agent-x.jsonl",
              [msg("user", "SUBAGENT X BRIEF", "2026-01-01T00:02:00Z", True),
               msg("assistant", "x report", "2026-01-01T05:00:00Z", True)], now - 3500)
        write(f"{proj}/-b/{SID}/subagents/agent-y.jsonl",
              [msg("user", "SUBAGENT Y BRIEF", "2026-01-01T00:32:00Z", True)], now)

    def run_digest(self, *args):
        env = dict(os.environ, HOME=self.home, CLAUDE_CODE_SESSION_ID=SID)
        r = subprocess.run([sys.executable, DIGEST, *args], env=env, cwd=self.home,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def test_picks_newest_transcript_and_warns(self):
        r = self.run_digest()
        self.assertIn("LATER REQUEST", r.stdout)
        self.assertIn("2 transcripts", r.stderr)

    def test_subagents_from_every_project_folder(self):
        out = self.run_digest("--include-subagents").stdout
        self.assertIn("SUBAGENT X BRIEF", out)
        self.assertIn("SUBAGENT Y BRIEF", out)

    def test_wall_time_ignores_subagent_timestamps(self):
        # main transcript spans 31 min; subagent x ends hours later and must not count
        out = self.run_digest("--include-subagents").stdout
        self.assertIn("wall time: 31.0 min", out)

    def test_messages_sent_while_a_turn_ran_are_the_users(self):
        # Typed mid-turn, a message is kept as a queued_command attachment, not a user message; a task notification
        # can arrive the same way, or as a user message, and is an event, not the person
        proj = os.path.join(self.home, ".claude", "projects", "-b", f"{SID}.jsonl")
        lines = open(proj).read().splitlines()
        lines.insert(1, json.dumps({"type": "attachment", "timestamp": "2026-01-01T00:00:30Z", "attachment": {
            "type": "queued_command", "prompt": "ALSO ADD A RED TEAM", "origin": {"kind": "human"}}}))
        lines.insert(2, json.dumps({"type": "attachment", "timestamp": "2026-01-01T00:00:40Z", "attachment": {
            "type": "queued_command", "prompt": "<task-notification>done</task-notification>",
            "origin": {"kind": "task-notification"}}}))
        lines.append(msg("user", "<task-notification>agent x finished</task-notification>", "2026-01-01T00:40:00Z"))
        open(proj, "w").write("\n".join(lines) + "\n")
        os.utime(proj, (time.time() + 5, time.time() + 5))
        out = self.run_digest().stdout
        self.assertIn("USER (sent while a turn ran): ALSO ADD A RED TEAM", out)
        self.assertIn("EVENT: <task-notification>done", out)
        self.assertIn("EVENT: <task-notification>agent x finished", out)
        self.assertNotIn("USER: <task-notification>", out)
        self.assertIn("time waiting on background work", out)

    def test_subagents_listed_one_line_each_by_default(self):
        out = self.run_digest().stdout
        self.assertNotIn("SUBAGENT X BRIEF", out)
        self.assertIn("subagents (2; --include-subagents appends their transcripts)", out)

    def test_user_wait_excluded_from_agent_gaps(self):
        out = self.run_digest().stdout
        gaps = [l for l in out.splitlines() if l.startswith("largest agent-side gaps")]
        self.assertTrue(gaps)
        self.assertNotIn("1740s", gaps[0])  # the 29-min wait before LATER REQUEST
        self.assertIn("time waiting on the user", out)



class HooksTest(unittest.TestCase):
    """The rules the plugin gives every session at start."""
    ROOT = os.path.normpath(os.path.join(HERE, "..", "..", ".."))

    def test_each_session_start_file_exists(self):
        hooks = json.load(open(os.path.join(self.ROOT, "hooks", "hooks.json")))
        cmds = [h["command"] for g in hooks["hooks"]["SessionStart"] for h in g["hooks"]]
        self.assertTrue(any("in-lab.md" in c for c in cmds))
        for c in cmds:
            path = c.split('"')[1].replace("${CLAUDE_PLUGIN_ROOT}", self.ROOT)
            self.assertTrue(os.path.isfile(path), path)

    def test_in_lab_rule(self):
        text = open(os.path.join(self.ROOT, "hooks", "in-lab.md")).read()
        for part in ("`In the lab:`", "SSH or Remote Desktop", '"Coordinator: work across agents"',
                     "mine: true", "send_message", "do not archive this session",
                     "the rig or place", "what to tell which session afterwards", "the date it was first asked"):
            self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
