#!/usr/bin/env python3
"""Regression tests for digest.py. Run: python3 test_digest.py"""
import json, os, shlex, subprocess, sys, tempfile, time, unittest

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

    def test_model_and_effort_reported(self):
        # every assistant reply records its model and effort; the header and each subagent line report them
        proj = os.path.join(self.home, ".claude", "projects", "-b", f"{SID}.jsonl")
        lines = open(proj).read().splitlines()
        for i, (model, effort) in enumerate([("claude-opus-5-5", "medium")] * 2 + [("claude-sonnet-5-5", "high")]):
            lines.append(json.dumps({"type": "assistant", "timestamp": f"2026-01-01T00:5{i}:00Z", "effort": effort,
                                     "message": {"role": "assistant", "model": model, "content": "reply"}}))
        open(proj, "w").write("\n".join(lines) + "\n")
        os.utime(proj, (time.time() + 5, time.time() + 5))
        out = self.run_digest().stdout
        header = [line for line in out.splitlines() if line.startswith("model and effort (main session)")]
        self.assertTrue(header)
        self.assertIn("claude-opus-5-5 at medium effort (2 replies", header[0])
        self.assertIn("claude-sonnet-5-5 at high effort (1 replies, from step", header[0])
        # the fixture's own replies carry no model: reported as unknown, not dropped
        self.assertIn("? at ? effort", header[0])

    def test_earlier_reviews_kept_whole_and_listed(self):
        # The next review checks what became of each finding, so the architect's report and the executor's
        # relay of it ("Executor response") must survive both the per-step clip and the fit to --max-chars
        proj = os.path.join(self.home, ".claude", "projects", "-b", f"{SID}.jsonl")
        lines = open(proj).read().splitlines()
        report = "## Verdict\nOn track.\n" + "x" * 6000 + "\nLAST FINDING OF THE REPORT"
        relay = report + "\n**Executor response**\n" + "y" * 3000 + "\n1. adopt: LAST RESPONSE LINE"
        call = {"type": "tool_use", "id": "t1", "name": "Agent",
                "input": {"subagent_type": "architect:architect", "prompt": "Focus: general review"}}
        result = {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": report}]}
        lines.insert(2, json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:02:00Z",
                                    "message": {"role": "assistant", "content": [call]}}))
        lines.insert(3, json.dumps({"type": "user", "timestamp": "2026-01-01T00:04:00Z",
                                    "message": {"role": "user", "content": [result]}}))
        lines.insert(4, msg("assistant", relay, "2026-01-01T00:05:00Z"))
        # padding after the review, so fit() has older steps to shorten
        for i in range(60):
            lines.append(msg("assistant", f"later step {i} " + "z" * 600, f"2026-01-01T01:{i:02d}:00Z"))
        open(proj, "w").write("\n".join(lines) + "\n")
        os.utime(proj, (time.time() + 5, time.time() + 5))
        out = self.run_digest("--max-chars", "20000").stdout
        self.assertIn("REVIEW (architect's report)", out)
        self.assertIn("LAST FINDING OF THE REPORT", out)
        self.assertIn("REVIEW (executor's relay and response)", out)
        self.assertIn("LAST RESPONSE LINE", out)
        self.assertIn("earlier architect reviews in this session: 1", out)
        self.assertIn("this review is number 2 in this session", out)

    def test_a_first_review_is_number_one(self):
        self.assertIn("this review is number 1 in this session", self.run_digest().stdout)

    def add_lines(self, entries):
        """Insert transcript entries after the first exchange, as the newest transcript."""
        proj = os.path.join(self.home, ".claude", "projects", "-b", f"{SID}.jsonl")
        lines = open(proj).read().splitlines()
        lines[2:2] = [json.dumps(x) for x in entries]
        open(proj, "w").write("\n".join(lines) + "\n")
        os.utime(proj, (time.time() + 5, time.time() + 5))

    @staticmethod
    def call(tid, t, msg_id, agent="architect:architect"):
        return {"type": "assistant", "timestamp": t, "message": {"id": msg_id, "role": "assistant", "content": [
            {"type": "tool_use", "id": tid, "name": "Agent",
             "input": {"subagent_type": agent, "prompt": "Focus: general review"}}]}}

    # what the Agent result says when the report came back as a hand-back message (the desktop app, 2026-12)
    DELIVERED = 'This agent\'s report was delivered to you as a message from "{aid}". Read it there; it is not repeated here.'

    def result(self, tid, aid, t, report=None):
        meta = {"agentId": aid, "agentType": "architect:architect"}
        if report:
            meta.update(handback="send", handbackReport={"text": report})
        return {"type": "user", "timestamp": t, "toolUseResult": meta, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid,
             "content": [{"type": "text", "text": self.DELIVERED.format(aid=aid)}]}]}}

    @staticmethod
    def handback_msg(aid, report, t):
        return {"type": "user", "timestamp": t, "isSynthetic": True, "message": {"role": "user", "content":
                f'<agent-message from="{aid}">\n[Subagent hand-back] The report follows:\n  {report}\n</agent-message>'}}

    def test_a_report_delivered_as_a_hand_back_counts(self):
        # The Agent result only says the report "was delivered to you as a message"; the report itself is on
        # the result's toolUseResult, and arrives again as a hand-back message that must not count twice
        report = "## Verdict\nNothing material. HANDBACK REPORT BODY"
        self.add_lines([self.call("t1", "2026-01-01T00:02:00Z", "m1"),
                        self.result("t1", "a1", "2026-01-01T00:03:00Z", report),
                        self.handback_msg("a1", report, "2026-01-01T00:03:01Z")])
        out = self.run_digest().stdout
        self.assertIn("REVIEW (architect's report): ## Verdict", out)
        self.assertIn("HANDBACK REPORT BODY", out)
        self.assertEqual(out.count("HANDBACK REPORT BODY"), 1)
        self.assertIn("this review is number 2 in this session", out)

    def test_a_hand_back_message_alone_counts(self):
        # without a stored copy on the result, the hand-back message that follows is the report
        self.add_lines([self.call("t1", "2026-01-01T00:02:00Z", "m1"),
                        self.result("t1", "a1", "2026-01-01T00:03:00Z"),
                        self.handback_msg("a1", "## Verdict\nOn track. " + "x" * 2000 + " END OF REPORT",
                                          "2026-01-01T00:03:01Z")])
        out = self.run_digest().stdout
        self.assertIn("REVIEW (architect's report)", out)
        self.assertIn("END OF REPORT", out)  # kept whole, not clipped like an event
        self.assertIn("this review is number 2 in this session", out)

    def test_a_deep_review_counts_once_and_retro_not_at_all(self):
        # quick review (one call), then a deep review (two calls in one reply), then a retro: two reviews
        r = "## Verdict\nOn track."
        deep = self.call("t2", "2026-01-01T00:05:00Z", "m2")
        deep["message"]["content"] += self.call("t3", "2026-01-01T00:05:00Z", "m2")["message"]["content"]
        self.add_lines([self.call("t1", "2026-01-01T00:02:00Z", "m1"),
                        self.result("t1", "a1", "2026-01-01T00:03:00Z", r),
                        deep,
                        self.result("t2", "a2", "2026-01-01T00:08:00Z", r),
                        self.result("t3", "a3", "2026-01-01T00:08:01Z", r),
                        self.call("t4", "2026-01-01T00:09:00Z", "m3", agent="architect:retro"),
                        self.result("t4", "a4", "2026-01-01T00:10:00Z", r)])
        out = self.run_digest().stdout
        self.assertIn("earlier architect reviews in this session: 2", out)
        self.assertIn("this review is number 3 in this session", out)

    # Agent ids as the app writes them: "a" and 16 hex digits
    AID1, AID2 = "a0f1e2d3c4b5a6978", "a1e2d3c4b5a69780f"

    def test_a_hand_back_before_the_result_counts(self):
        # the hand-back message can arrive while the Agent call is still open, before its result
        self.add_lines([self.call("t1", "2026-01-01T00:02:00Z", "m1"),
                        self.handback_msg(self.AID1, "## Verdict\nOn track. " + "x" * 2000 + " EARLY REPORT END",
                                          "2026-01-01T00:03:00Z"),
                        self.result("t1", self.AID1, "2026-01-01T00:03:01Z")])
        out = self.run_digest().stdout
        self.assertIn("REVIEW (architect's report): <agent-message", out)
        self.assertIn("EARLY REPORT END", out)
        self.assertIn("this review is number 2 in this session", out)

    def test_a_queued_hand_back_counts(self):
        # a hand-back that arrives while a turn runs is queued as an attachment; it is the report, not the person
        report = f'<agent-message from="{self.AID1}">\n[Subagent hand-back] The report follows:\n  ## Verdict\nQUEUED REPORT'
        self.add_lines([self.call("t1", "2026-01-01T00:02:00Z", "m1"),
                        self.result("t1", self.AID1, "2026-01-01T00:03:00Z"),
                        {"type": "attachment", "timestamp": "2026-01-01T00:03:01Z",
                         "attachment": {"type": "queued_command", "prompt": report}}])
        out = self.run_digest().stdout
        self.assertIn("REVIEW (architect's report): <agent-message", out)
        self.assertNotIn("USER (sent while a turn ran)", out)
        self.assertIn("this review is number 2 in this session", out)

    def test_a_deep_review_written_one_call_per_line_counts_once(self):
        # the app writes each block of a reply as its own line: same message id, a new uuid per line
        lines = []
        for i, tid in enumerate(["t1", "t2"]):
            c = self.call(tid, "2026-01-01T00:02:00Z", "msg_deep")
            c["uuid"] = f"00000000-0000-4000-8000-00000000000{i}"
            lines.append(c)
        lines += [self.result("t1", self.AID1, "2026-01-01T00:03:00Z"),
                  self.result("t2", self.AID2, "2026-01-01T00:03:01Z"),
                  self.handback_msg(self.AID1, "## Verdict\nFirst opinion.", "2026-01-01T00:03:02Z"),
                  self.handback_msg(self.AID2, "## Verdict\nSecond opinion.", "2026-01-01T00:03:03Z")]
        self.add_lines(lines)
        out = self.run_digest().stdout
        self.assertEqual(out.count("REVIEW (architect's report)"), 2)
        self.assertIn("earlier architect reviews in this session: 1", out)
        self.assertIn("this review is number 2 in this session", out)

    def test_a_hand_back_without_a_report_is_not_a_review(self):
        # an architect that stopped without a report (no Verdict), then a rerun that reported: one review
        self.add_lines([self.call("t1", "2026-01-01T00:02:00Z", "m1"),
                        self.result("t1", self.AID1, "2026-01-01T00:03:00Z"),
                        self.handback_msg(self.AID1, "Stopped early: the digest script was not found.",
                                          "2026-01-01T00:03:01Z"),
                        self.call("t2", "2026-01-01T00:04:00Z", "m2"),
                        self.result("t2", self.AID2, "2026-01-01T00:05:00Z"),
                        self.handback_msg(self.AID2, "## Verdict\nOn track.", "2026-01-01T00:05:01Z")])
        out = self.run_digest().stdout
        self.assertIn("earlier architect reviews in this session: 1", out)
        self.assertIn("this review is number 2 in this session", out)

    def test_another_agent_named_like_the_architect_is_not_a_review(self):
        # only the reviewer counts, not any agent type that merely starts with "architect"
        self.add_lines([self.call("t1", "2026-01-01T00:02:00Z", "m1", agent="architecture-notes"),
                        {"type": "user", "timestamp": "2026-01-01T00:03:00Z", "message": {"role": "user", "content": [
                            {"type": "tool_result", "tool_use_id": "t1", "content": "## Verdict\nNotes written."}]}}])
        out = self.run_digest().stdout
        self.assertNotIn("REVIEW (architect's report)", out)
        self.assertIn("this review is number 1 in this session", out)

    def test_relays_count_only_when_no_report_was_found(self):
        # an older background review: its report never came back as a step, so the executor's relay counts it;
        # a later message that only mentions a Verdict is not a relay
        relay = "## Verdict\nOn track.\n**Executor response**\n1. adopt"
        self.add_lines([{"type": "assistant", "timestamp": "2026-01-01T00:02:00Z",
                         "message": {"role": "assistant", "content": relay}},
                        {"type": "assistant", "timestamp": "2026-01-01T00:03:00Z",
                         "message": {"role": "assistant", "content": "The Verdict line above still holds."}}])
        out = self.run_digest().stdout
        self.assertEqual(out.count("REVIEW (executor's relay and response)"), 1)
        self.assertIn("earlier architect reviews in this session: 1", out)
        self.assertIn("this review is number 2 in this session", out)



class OutsideOpinionTest(unittest.TestCase):
    """The outside opinion is off unless the machine names a command; when on, the command gets rubric and digest."""
    setUp = DigestTest.setUp

    def run_outside(self, env_extra=None):
        env = dict(os.environ, HOME=self.home, CLAUDE_CODE_SESSION_ID=SID)
        env.pop("ARCHITECT_OUTSIDE_REVIEWER", None)  # the test machine's own setting must not leak in
        env.update(env_extra or {})
        return subprocess.run([sys.executable, os.path.join(HERE, "outside_opinion.py"), "--focus", "the plan"],
                              env=env, cwd=self.home, capture_output=True, text=True)

    def fake_reviewer(self, answer="R1.O1 an outside finding"):
        seen = os.path.join(self.home, "prompt-seen.txt")
        code = f"import sys; open({seen!r}, 'w').write(sys.stdin.read()); print({answer!r})"
        return shlex.join([sys.executable, "-c", code]), seen

    def test_off_unless_turned_on(self):
        r = self.run_outside()
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "off"))

    def test_the_command_gets_the_rubric_and_the_digest(self):
        cmd, seen = self.fake_reviewer()
        r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": cmd})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("R1.O1 an outside finding", r.stdout)
        prompt = open(seen).read()
        self.assertIn("You are the **architect**", prompt)  # the rubric, without its frontmatter
        self.assertNotIn("tools: Read", prompt)
        self.assertIn("Focus: the plan", prompt)
        self.assertIn("LATER REQUEST", prompt)  # the session's digest
        self.assertIn("this review is number 1", prompt)

    def test_the_setting_file_turns_it_on(self):
        cmd, _ = self.fake_reviewer("from the file")
        with open(os.path.join(self.home, ".claude", "architect-outside-reviewer"), "w") as f:
            f.write("# an outside reviewer: sends the session record to its provider\n" + cmd + "\n")
        env = dict(os.environ, HOME=self.home, CLAUDE_CODE_SESSION_ID=SID)
        env.pop("ARCHITECT_OUTSIDE_REVIEWER", None)
        r = subprocess.run([sys.executable, os.path.join(HERE, "outside_opinion.py")], env=env, cwd=self.home,
                           capture_output=True, text=True)
        self.assertIn("from the file", r.stdout)

    def test_a_failing_command_says_why(self):
        r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": "no-such-reviewer-command --read-stdin"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("command not found: no-such-reviewer-command", r.stdout)


if __name__ == "__main__":
    unittest.main()
