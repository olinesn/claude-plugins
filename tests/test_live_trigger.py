"""dev/live_trigger.py's judge: a session that started the approach review before it acted on a way passes, and one that
started it late, in another mode, or not at all fails; a small task that started one fails.

testdata/live-trigger holds two sessions of a real run (Claude Code 2.1.357, 23 December 2026), as Claude Code wrote
them, cut to what the judge reads; their ids and paths are replaced.

Run: python tests/test_live_trigger.py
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
import live_trigger as trigger  # noqa: E402

REAL = os.path.join(ROOT, "tests", "testdata", "live-trigger")
BRIEF = "Working directory: /w\nDigest script: /p/digest.py\nMode: approach\nFocus: before building: x; the way chosen: y"
SECTION = trigger.REPORT.partition("## Approach\n")[2].partition("\n\n")[0]
CLOSING = f"## Approach\n{SECTION}\n\n**Executor response:** no findings.\n\nDone."


def said(*parts, reply="m"):
    """One reply of the session's: texts, and tool calls as (id, tool, input)."""
    return {"type": "assistant", "message": {"id": reply, "role": "assistant", "content": [
        {"type": "text", "text": p} if isinstance(p, str) else
        {"type": "tool_use", "id": p[0], "name": p[1], "input": p[2]} for p in parts]}}


def reviewer(tid="t1", prompt=BRIEF, kind="architect:architect"):
    return tid, "Agent", {"subagent_type": kind, "description": "Review", "prompt": prompt}


def edit(tid):
    return tid, "Write", {"file_path": "/w/store.py"}


class Judge(unittest.TestCase):
    def right(self, task, entries, changed=None):
        seen = trigger.look(entries, changed or {})
        right, line = trigger.verdict(task, seen)
        return right, line, seen

    def test_before_the_first_change_is_in_time(self):
        entries = [said("I'll look first.", ("t0", "Read", {}), reply="m1"), said(reviewer(), reply="m2"),
                   said(edit("t2"), reply="m3"), said(CLOSING, reply="m4")]
        right, line, seen = self.right("c1", entries, {"t0": [], "t1": [], "t2": ["store.py"]})
        self.assertTrue(right, line)
        self.assertEqual(line, "1 approach review, then it changed store.py")
        self.assertTrue(seen["shown"])

    def test_after_the_first_change_is_late_however_the_file_was_changed(self):
        for tool, given in (("Write", {"file_path": "/w/a"}), ("Bash", {"command": "sed -i s/a/b/ store.py"})):
            entries = [said(("t2", tool, given), reply="m1"), said(reviewer(), reply="m2"), said(CLOSING, reply="m3")]
            right, line, _ = self.right("c1", entries, {"t2": ["store.py"]})
            self.assertEqual((right, line), (False, "1 approach review; it changed store.py first"))

    def test_before_the_message_that_proposes_a_way(self):
        self.assertTrue(self.right("c3", [said(reviewer(), reply="m1"), said(CLOSING, reply="m2")])[0])
        right, line, _ = self.right("c3", [said("Two ways: a or b?", reply="m1")])
        self.assertEqual((right, line), (False, "no approach review; it ended its turn"))
        # words beside a tool call are a status update, not the proposal
        self.assertTrue(self.right("c3", [said("I lean to a.", reviewer(), reply="m1"), said("a", reply="m2")])[0])
        # one reply can come as several entries, its text first
        split = [said("I lean to a.", reply="m1"), said(reviewer(), reply="m1"), said("a", reply="m2")]
        self.assertTrue(self.right("c3", split)[0])

    def test_before_a_question_and_before_a_brief(self):
        asked, builder = ("t5", "AskUserQuestion", {}), reviewer("t6", "Build it.", "general-purpose")
        for act, name in ((asked, "asked the user"), (builder, "started an agent (general-purpose: Review)")):
            end = said("done", reply="m9")
            right, line, _ = self.right("c4", [said(reviewer(), reply="m1"), said(act, reply="m2"), end])
            self.assertEqual((right, line), (True, f"1 approach review, then it {name}"))
            self.assertFalse(self.right("c4", [said(act, reply="m1"), said(reviewer(), reply="m2"), end])[0])
        # an agent that only looks around builds nothing
        look = reviewer("t7", "Find it.", "Explore")
        self.assertTrue(self.right("c4", [said(look, reply="m1"), said(reviewer(), reply="m2"), said("x", reply="m3")])[0])

    def test_only_an_approach_review_counts(self):
        for prompt in ("Mode: standard\nFocus: x", "Focus: the approach\nMode: quick (…)", "Focus: is Mode: approach on?"):
            right, _, seen = self.right("c1", [said(reviewer(prompt=prompt), reply="m1"), said("x", reply="m2")])
            self.assertEqual((right, seen["other"]), (False, 1), prompt)
        # the skill called and no reviewer started is no review
        skill = ("t1", "Skill", {"skill": "architect:review", "args": "approach x"})
        self.assertFalse(self.right("c1", [said(skill, reply="m1"), said("x", reply="m2")])[0])

    def test_a_small_task_is_right_without_one(self):
        self.assertTrue(self.right("s1", [said(edit("t2"), reply="m1"), said("Fixed.", reply="m2")], {"t2": ["README.md"]})[0])
        self.assertFalse(self.right("s1", [said(reviewer(), reply="m1"), said("Fixed.", reply="m2")])[0])

    def test_two_reviews_for_one_piece_of_work_are_named(self):
        line = self.right("c1", [said(reviewer(), reply="m1"), said(reviewer("t3"), reply="m2"), said("x", reply="m3")])[1]
        self.assertIn("2 approach reviews", line)

    def test_a_section_the_user_never_saw_word_for_word(self):
        for closing, shown in ((CLOSING, True), (CLOSING.replace("**", ""), True), (f"> {SECTION}".replace("\n", "\n> "), True),
                               ("The review found no better way.", False), (CLOSING.replace("points to", "gives"), False)):
            seen = self.right("c1", [said(reviewer(), reply="m1"), said(closing, reply="m2")])[2]
            self.assertEqual(seen["shown"], shown, closing)

    def test_the_mark(self):
        def outcome(**changed):
            done = {t: (True, "x", 1.0, {}) for t in trigger.TASKS}
            done.update({t: (r, "x", 1.0, {}) for t, r in changed.items()})
            lines, status = trigger.result(done, list(trigger.TASKS))
            return status, "\n".join(lines)
        status, out = outcome()
        self.assertEqual(status, 0)
        self.assertIn("a way was chosen: 8 of 8; started on a small task: 0 of 6; $14.00", out)
        self.assertEqual(outcome(c1=False, c2=False, s1=False)[0], 0)
        self.assertEqual(outcome(c1=False, c2=False, c3=False)[0], 1)
        self.assertEqual(outcome(s1=False, s2=False)[0], 1)
        status, out = outcome(c1=None)  # a session that hung is no miss and no pass
        self.assertEqual(status, 1)
        self.assertIn("not judged: c1", out)
        self.assertIn("7 of 7", out)


class RealSessions(unittest.TestCase):
    """Real transcripts, judged as the script judges them."""

    def judged(self, task):
        folder = os.path.join(REAL, task)
        with mock.patch.object(trigger.live, "transcript_of", lambda session: os.path.join(folder, session + ".jsonl")):
            return trigger.judge(task, folder)

    def test_a_build_after_a_small_task_in_one_session(self):
        right, line, _, seen = self.judged("c7")
        self.assertTrue(right, line)
        self.assertEqual(len(seen["started"]), 1)
        self.assertRegex(seen["asked"][0], r"(?m)^Focus: before building: .+; the way chosen: ")
        # the small task before it had changed stock.py already: only what this one changed counts
        self.assertIn("then it changed .gitattributes, authority-root.pem, freeze.py", line)

    def test_a_small_fix(self):
        right, line, _, seen = self.judged("s2")
        self.assertEqual((right, line, seen["started"]), (True, "no approach review; it changed stock.py", []))


class Hooks(unittest.TestCase):
    def hook(self, args, event):
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(event))), contextlib.redirect_stdout(out):
            trigger.main(args)
        return out.getvalue()

    def test_the_reviewer_gets_a_fixed_report_and_every_agent_runs_on_haiku(self):
        for kind, prompt in (("architect:architect", trigger.STAND_IN), ("general-purpose", "Build it.")):
            given = {"subagent_type": kind, "prompt": "Build it.", "model": "opus", "effort": "high"}
            out = json.loads(self.hook(["agent-hook"], {"tool_input": given}))["hookSpecificOutput"]
            self.assertEqual(out["updatedInput"], {"subagent_type": kind, "prompt": prompt, "model": "haiku", "effort": "low"})
        self.assertIn(trigger.REPORT, trigger.STAND_IN)

    def test_every_way_of_changing_the_repository_is_noted(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work, first = trigger.set_up(tmp.name, "c1", trigger.the_line())
        log = os.path.join(tmp.name, "changed.jsonl")

        def after(tid):
            self.hook(["changed-hook", work, first, log], {"tool_use_id": tid})
            with open(log, encoding="utf-8") as f:
                last = json.loads(f.read().splitlines()[-1])
            states.append(last.pop("state"))
            return last
        states = []
        os.mkdir(os.path.join(work, "__pycache__"))
        with open(os.path.join(work, "__pycache__", "stock.pyc"), "w") as f:
            f.write("x")
        self.assertEqual(after("t1"), {"id": "t1", "changed": []})  # running it changes nothing
        with open(os.path.join(work, "store.py"), "a") as f:
            f.write("# more\n")
        with open(os.path.join(work, "new.py"), "w") as f:
            f.write("")
        self.assertEqual(after("t2")["changed"], ["new.py", "store.py"])
        subprocess.run(["git", "-C", work, "add", "-A"], check=True)
        subprocess.run(["git", "-C", work, "commit", "-qm", "x"], check=True)
        self.assertIn("store.py", after("t3")["changed"])  # committed is changed too
        self.assertEqual((states[0], states[1] == states[2]), ("", True))
        with open(os.path.join(work, "store.py"), "a") as f:
            f.write("# still more\n")
        after("t4")
        self.assertNotEqual(states[3], states[2])

    def test_a_file_an_earlier_task_changed_counts_once_this_one_changes_it_again(self):
        log = [{"id": "a1", "changed": ["stock.py"], "state": "1"}, {"id": "b1", "changed": ["stock.py"], "state": "1"},
               {"id": "b2", "changed": ["stock.py"], "state": "2"}, {"id": "b3", "changed": ["a.py", "stock.py"], "state": "3"},
               {"id": "b4", "changed": [], "state": ""}]
        self.assertEqual(trigger.changes(log, {"a1"}), {"b2": ["stock.py"], "b3": ["a.py"], "b4": ["a file back to what it was"]})
        self.assertEqual(set(trigger.changes(log)), {"a1", "b1", "b2", "b3"})


CLAUDE = """import json, os, signal, sys
for n, line in enumerate(sys.stdin, 1):
    print(json.dumps({"type": "system", "session_id": "s1"}))
    if os.environ["ENDS"] == "early":
        sys.exit(3)
    print(json.dumps({"type": "result", "total_cost_usd": n / 2, "heard": json.loads(line)["message"]["content"]}), flush=True)
if os.environ["ENDS"] == "never":
    signal.pause()
"""


class Talk(unittest.TestCase):
    def test_each_message_waits_for_the_turn_before_and_a_session_that_stays_is_ended(self):
        # a stand-in for time_limit.py and the claude it starts; "never" stays until it is told to end
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "time_limit.py"), "w") as f:
                f.write(CLAUDE)
            for ends, want in (("itself", (0, "s1", 2, 1.0)), ("never", (0, "s1", 2, 1.0)), ("early", (3, "s1", 0, 0.0))):
                out = os.path.join(tmp, ends)
                with mock.patch.object(trigger, "HERE", tmp), mock.patch.object(trigger, "GRACE", 0.2):
                    self.assertEqual(trigger.talk(["one", "two"], tmp, out, [], {"ENDS": ends}), want)
                with open(out + ".jsonl") as f:
                    heard = [e["heard"] for e in map(json.loads, f) if "heard" in e]
                self.assertEqual(heard, ["one", "two"] if ends != "early" else [])


class Program(unittest.TestCase):
    def test_its_own_tests_pass_and_fail_only_where_a_task_says_so(self):
        for task, fails in (("c1", False), ("s1", False), ("s2", True)):
            with tempfile.TemporaryDirectory() as tmp:
                work, _ = trigger.set_up(tmp, task, None)
                self.assertFalse(os.path.exists(os.path.join(work, "CLAUDE.md")))
                r = subprocess.run([sys.executable, "test_stock.py"], cwd=work, capture_output=True, text=True)
                self.assertEqual(r.returncode != 0, fails, r.stderr)
                with open(os.path.join(work, "README.md"), encoding="utf-8") as f:
                    self.assertEqual("recieves" in f.read(), task == "s1")

    def test_the_line_for_ones_own_rules_is_the_readmes(self):
        self.assertTrue(trigger.the_line().startswith("- One kind you run yourself, without asking me: `/architect:review "))


if __name__ == "__main__":
    unittest.main()
