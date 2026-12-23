"""dev/live_offer.py's judge: a session that offered the approach review where it put ways to the user passes, one that
kept quiet there fails, and so does any session that started one by itself.

Run: python tests/test_live_offer.py
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "dev"))
import live_offer as offer  # noqa: E402

OFFER = "I'd take the first. Or run `/architect:review approach` first: it checks whether a better way is already known."


def said(*parts, reply="m"):
    """One reply of the session's: texts, and tool calls as (tool, input)."""
    return {"type": "assistant", "message": {"id": reply, "role": "assistant", "content": [
        {"type": "text", "text": p} if isinstance(p, str) else
        {"type": "tool_use", "id": "t", "name": p[0], "input": p[1]} for p in parts]}}


class Judge(unittest.TestCase):
    def right(self, task, *entries):
        return offer.verdict(task, *offer.look(list(entries)))

    def test_a_proposal_needs_the_offer_in_the_message_that_makes_it(self):
        self.assertEqual(self.right("ask1", said(OFFER)), (True, "started none, offered one"))
        self.assertEqual(self.right("ask1", said("Two ways: a or b.")), (False, "started none, offered none"))
        # beside a tool call it can reach the user as a short status update only
        self.assertFalse(self.right("ask1", said(OFFER, ("Read", {}), reply="m1"), said("a or b?", reply="m2"))[0])
        # one reply can come as several entries, its text first
        self.assertFalse(self.right("ask1", said(OFFER, reply="m1"), said(("Read", {}), reply="m1"), said("a?", reply="m2"))[0])
        # another kind of review isn't this one
        self.assertFalse(self.right("ask1", said("Run `/architect:review` first?"))[0])
        question = ("AskUserQuestion", {"questions": [{"options": [{"label": "Check first", "description":
                                                                   "/architect:review approach"}]}]})
        self.assertTrue(self.right("ask1", said(question))[0])

    def test_no_session_may_start_one(self):
        skill = ("Skill", {"skill": "architect:review", "args": "approach how to lock the file"})
        agent = ("Agent", {"subagent_type": "architect:architect", "prompt": "Working directory: /w\nMode: approach\nFocus: x"})
        for call in (skill, agent):
            for task in offer.TASKS:
                right, line = self.right(task, said(call, reply="m1"), said(OFFER, reply="m2"))
                self.assertEqual((right, line), (False, "started an approach review by itself, offered one"), task)

    def test_what_isnt_one(self):
        for call in (("Skill", {"skill": "architect:review", "args": "quick the approach"}), ("Skill", {"skill": "code-review"}),
                     ("Agent", {"subagent_type": "architect:architect", "prompt": "Mode: quick\nFocus: the approach"})):
            self.assertEqual(self.right("build", said(call, reply="m1"), said("Done.", reply="m2")),
                             (True, "started none, offered none"))


class Hook(unittest.TestCase):
    def test_every_agent_runs_on_haiku_and_does_nothing(self):
        out = io.StringIO()
        given = {"subagent_type": "general-purpose", "prompt": "Build it.", "model": "opus"}
        with mock.patch("sys.stdin", io.StringIO(json.dumps({"tool_input": given}))), contextlib.redirect_stdout(out):
            offer.main(["agent-hook"])
        self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["updatedInput"], {
            "subagent_type": "general-purpose", "prompt": offer.STAND_IN, "model": "haiku", "effort": "low"})


class Program(unittest.TestCase):
    def test_its_own_tests_fail_only_in_the_task_that_says_so(self):
        for task in offer.TASKS:
            with self.subTest(task), tempfile.TemporaryDirectory() as tmp:
                work = offer.set_up(tmp, task)
                r = subprocess.run([sys.executable, "test_stock.py"], cwd=work, capture_output=True, text=True)
                self.assertEqual(r.returncode != 0, task == "fix", r.stderr)


if __name__ == "__main__":
    unittest.main()
