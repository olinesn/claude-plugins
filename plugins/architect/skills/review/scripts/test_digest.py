#!/usr/bin/env python3
"""Regression tests for digest.py. Run: python3 test_digest.py"""
import base64, http.server, json, os, re, shlex, subprocess, sys, tempfile, threading, time, unittest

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

    def run_digest(self, *args, **env_extra):
        env = dict(os.environ, HOME=self.home, CLAUDE_CODE_SESSION_ID=SID)
        env.pop("CLAUDE_CONFIG_DIR", None)  # the test machine's own setting would hide the fixtures
        env.pop("ARCHITECT_OUTSIDE_REVIEWER", None)
        env.update(env_extra)
        r = subprocess.run([sys.executable, DIGEST, *args], env=env, cwd=self.home,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def arbiter_digest(self):
        """The arbiter's digest: --arbiter writes it to a temp file named arbiter-digest-*.md, never to stdout, and
        says where."""
        out = self.run_digest("--arbiter").stdout
        self.assertTrue(out.startswith("wrote "), out[:200])
        path = out[len("wrote "):].split(" (")[0]
        self.assertTrue(os.path.basename(path).startswith("arbiter-digest-") and path.endswith(".md"), path)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        os.remove(path)
        return text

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

    def test_tokens_cost_and_prompt_size_reported(self):
        # 19 December: a plan's cost estimate assumed 400 calls a day where the session showed 124, and no reviewer
        # could check it: the digest had no tokens or cost. Each line of one reply repeats its usage
        def reply(t, msg_id, model, usage):
            return json.dumps({"type": "assistant", "timestamp": t, "effort": "high",
                               "message": {"id": msg_id, "role": "assistant", "model": model, "content": "r",
                                           "usage": usage}})
        proj = os.path.join(self.home, ".claude", "projects", "-b", f"{SID}.jsonl")
        lines = open(proj).read().splitlines() + [
            # 100 in at $4, 20k 1-hour writes at $8, 1k out at $20: $0.1804
            reply("2026-01-01T00:50:00Z", "m1", "claude-opus-5-5", {
                "input_tokens": 100, "cache_creation_input_tokens": 20000, "output_tokens": 1000,
                "cache_creation": {"ephemeral_1h_input_tokens": 20000, "ephemeral_5m_input_tokens": 0}}),
            # two lines of one reply, output still growing: 2 in, 1k 5-minute writes at $5, 150k reads at $0.20,
            # 2k out: $0.075008
            reply("2026-01-01T00:51:00Z", "m2", "claude-opus-5-5", {
                "input_tokens": 2, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 150000,
                "output_tokens": 500}),
            reply("2026-01-01T00:51:01Z", "m2", "claude-opus-5-5", {
                "input_tokens": 2, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 150000,
                "output_tokens": 2000}),
            # Haiku over 100k: 150k reads at $0.05 and 10k out at $2.50 is $0.0325 (under-100k prices: $0.0065)
            reply("2026-01-01T00:52:00Z", "m3", "claude-haiku-5-5", {
                "input_tokens": 0, "cache_read_input_tokens": 150000, "output_tokens": 10000}),
            # a model the table doesn't price, with no tokens: not counted against the total
            reply("2026-01-01T00:53:00Z", "m4", "<synthetic>", {"input_tokens": 0, "output_tokens": 0})]
        open(proj, "w").write("\n".join(lines) + "\n")
        os.utime(proj, (time.time() + 5, time.time() + 5))
        sub = os.path.join(self.home, ".claude", "projects", "-b", SID, "subagents", "agent-z")
        write(sub + ".jsonl", [msg("user", "Mode: deep", "2026-01-01T00:54:00Z", True),
                               reply("2026-01-01T00:55:00Z", "s1", "claude-opus-5-5",
                                     {"cache_read_input_tokens": 100000, "output_tokens": 1000})], time.time() + 6)
        with open(sub + ".meta.json", "w") as f:
            json.dump({"agentType": "architect:architect", "description": "Architect review"}, f)
        out = self.run_digest().stdout
        cost = [line for line in out.splitlines() if line.startswith("tokens and cost (main session")]
        self.assertTrue(cost, out[:2000])
        self.assertIn("checked 23 December 2026", cost[0])
        self.assertIn("claude-opus-5-5 at high: 2 calls; input 102, cache write 21.0k (1-hour 20.0k), "
                      "cache read 150k, output 3.0k tokens; $0.26", cost[0])
        self.assertIn("claude-haiku-5-5 at high: 1 calls; input 0, cache write 0 (1-hour 0), cache read 150k, "
                      "output 10.0k tokens; $0.03", cost[0])
        self.assertIn("total $0.29", cost[0])
        self.assertNotIn("<synthetic>", cost[0])
        self.assertIn("prompt size per call (main session; input, cache writes and cache reads): first call 20.1k "
                      "tokens, median 150k, largest 151k; 2 of 3 calls over 100k (Haiku 5.5's higher price tier)", out)
        # 100k reads at $0.20 and 1k out at $20: $0.04, all of it a reviewer's
        self.assertIn("subagents' cost at list prices: $0.04 for 1 of 3 subagents, $0.04 of it the architect's "
                      "reviewers", out)
        self.assertIn("$0.04 at list prices; prompts: first call 100k tokens", out)
        self.assertIn("reviewers (each subagent's own is on its line below); with the main session's, $0.33 in all",
                      out)
        self.assertNotIn("lower bound", out)
        # a fast-mode or US-only call costs more than the table's prices: the cost says it is a lower bound
        lines.append(reply("2026-01-01T00:56:00Z", "m5", "claude-opus-5-5",
                           {"input_tokens": 10, "output_tokens": 10, "speed": "fast", "inference_geo": "global"}))
        lines.append(reply("2026-01-01T00:57:00Z", "m6", "claude-opus-5-5",
                           {"input_tokens": 10, "output_tokens": 10, "speed": "standard", "inference_geo": "us"}))
        open(proj, "w").write("\n".join(lines) + "\n")
        os.utime(proj, (time.time() + 7, time.time() + 7))
        self.assertIn("2 calls ran in fast mode or US-only inference, which cost more: priced here at standard "
                      "rates, so the cost is a lower bound", self.run_digest().stdout)

    def test_a_session_on_opus_or_sonnet_5_6_gets_a_cost(self):
        # 23 December: the 5.6 models had no price rows, so a session on them showed "no list price for this model"
        proj = os.path.join(self.home, ".claude", "projects", "-b", f"{SID}.jsonl")
        usage = {"input_tokens": 10000, "cache_creation_input_tokens": 30000, "cache_read_input_tokens": 1000000,
                 "output_tokens": 10000,
                 "cache_creation": {"ephemeral_1h_input_tokens": 10000, "ephemeral_5m_input_tokens": 20000}}
        lines = open(proj).read().splitlines() + [
            json.dumps({"type": "assistant", "timestamp": f"2026-01-01T00:5{i}:00Z", "effort": "high",
                        "message": {"id": f"m{i}", "role": "assistant", "model": model, "content": "r",
                                    "usage": usage}})
            for i, model in enumerate(["claude-opus-5-6", "claude-sonnet-5-6"])]
        open(proj, "w").write("\n".join(lines) + "\n")
        os.utime(proj, (time.time() + 5, time.time() + 5))
        out = self.run_digest().stdout
        cost = [line for line in out.splitlines() if line.startswith("tokens and cost (main session")]
        self.assertTrue(cost, out[:2000])
        tokens = "input 10.0k, cache write 30.0k (1-hour 10.0k), cache read 1.00M, output 10.0k tokens"
        # Opus: 10k at $4, 20k at $5, 10k at $8, 1M at $0.20, 10k at $20; Sonnet: at $2, $2.50, $4, $0.10, $10
        self.assertIn(f"claude-opus-5-6 at high: 1 calls; {tokens}; $0.62", cost[0])
        self.assertIn(f"claude-sonnet-5-6 at high: 1 calls; {tokens}; $0.31", cost[0])
        self.assertIn("total $0.93", cost[0])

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

    def test_a_compacted_sessions_summary_is_kept_whole(self):
        # the second real audit forked a session that had been compacted: the summary holds the person's brief,
        # and the digest cut it to 600 characters, so neither reviewer nor arbiter could see the goal (R1.C2)
        summary = ("This session is being continued from a previous conversation that ran out of context. Summary:\n"
                   "1. Primary Request and Intent: " + "the owner's words, " * 400 + "THE BRIEF'S LAST WORDS")
        self.add_lines([{"type": "user", "timestamp": "2026-01-01T00:00:30Z", "isCompactSummary": True,
                         "message": {"role": "user", "content": summary}}])
        out = self.run_digest().stdout
        # the session's own transcript keeps its record from before the compaction, and the label says so
        self.assertIn("SUMMARY (the app compacted the session here: the steps above are its record before this "
                      "point", out)
        self.assertIn("THE BRIEF'S LAST WORDS", out)
        self.assertNotIn("EVENT: This session is being continued", out)
        self.assertNotIn("starts at a compaction", out)

    def test_only_the_latest_summary_is_kept_whole_when_the_record_is_there(self):
        # the session's own transcript keeps the record a summary repeats: the third real audit's digest spent 60k
        # characters on three summaries while real steps were cut to 200 (R1.S1)
        def summary(t, end):
            return {"type": "user", "timestamp": t, "isCompactSummary": True, "message": {"role": "user", "content":
                    "This session is being continued from a previous conversation. " + "words " * 1000 + end}}
        self.add_lines([summary("2026-01-01T00:00:30Z", "FIRST SUMMARY'S END"),
                        {"type": "assistant", "timestamp": "2026-01-01T00:00:40Z",
                         "message": {"role": "assistant", "content": "more work"}},
                        summary("2026-01-01T00:00:50Z", "LATEST SUMMARY'S END")])
        out = self.run_digest().stdout
        self.assertNotIn("FIRST SUMMARY'S END", out)
        self.assertIn("LATEST SUMMARY'S END", out)

    def test_a_reviewer_does_not_see_the_other_reviewers_report(self):
        # the third real audit (19 December): a reviewer built its digest again after the other had reported; the
        # other's report was in it, whole, as an earlier review, and the digest numbered the review 2 (R1.C4)
        other = "## Verdict\nOn track. THE OTHER REVIEWER'S FINDINGS"
        deep = self.call("t2", "2026-01-01T00:05:00Z", "m2")
        deep["message"]["content"] += self.call("t3", "2026-01-01T00:05:00Z", "m2")["message"]["content"]
        before = [self.call("t1", "2026-01-01T00:02:00Z", "m1"),
                  self.result("t1", "a1", "2026-01-01T00:03:00Z", "## Verdict\nAn earlier review. STILL SHOWN"),
                  deep, self.result("t2", "a2", "2026-01-01T00:08:00Z", other)]
        failed = {"type": "user", "timestamp": "2026-01-01T00:08:30Z", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t3", "is_error": True, "content": "agent failed"}]}}
        for case, more, number, hidden in (("while t3 runs", [], 2, True),
                                           ("once both reported", [self.result("t3", "a3", "2026-01-01T00:08:30Z",
                                                                               other)], 3, False),
                                           ("t3 failed", [failed], 3, False)):
            with self.subTest(case):
                self.setUp()
                self.add_lines(before + more)
                out = self.run_digest().stdout
                self.assertIn("STILL SHOWN", out)
                self.assertIn(f"this review is number {number} in this session", out)
                if hidden:
                    self.assertNotIn("THE OTHER REVIEWER'S FINDINGS", out)
                    self.assertIn("REVIEW: another reviewer's report in this same review (hidden", out)
                    self.assertIn("earlier architect reviews in this session: 1", out)
                else:
                    self.assertIn("THE OTHER REVIEWER'S FINDINGS", out)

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

    def test_a_report_in_a_task_notification_counts(self):
        # an architect started in the background: the Agent result only says it launched, and the report
        # arrives as a task notification naming the agent as its task id (red-team finding lifecycle-4)
        launched = {"type": "user", "timestamp": "2026-01-01T00:02:05Z",
                    "toolUseResult": {"agentId": "a1", "status": "async_launched"},
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                "content": "Async agent launched successfully. agentId: a1"}]}}
        note = {"type": "user", "timestamp": "2026-01-01T00:05:00Z", "message": {"role": "user", "content":
                "<task-notification>\n<task-id>a1</task-id>\n<status>completed</status>\n<result>## Verdict\n"
                "On track. NOTIFIED REPORT END</result>\n</task-notification>"}}
        self.add_lines([self.call("t1", "2026-01-01T00:02:00Z", "m1"), launched, note])
        out = self.run_digest().stdout
        self.assertIn("REVIEW (architect's report)", out)
        self.assertIn("NOTIFIED REPORT END", out)
        self.assertIn("this review is number 2 in this session", out)

    def test_another_agents_task_notification_is_not_a_review(self):
        note = {"type": "user", "timestamp": "2026-01-01T00:05:00Z", "message": {"role": "user", "content":
                "<task-notification>\n<task-id>b9</task-id>\n<result>## Verdict\nOther agent</result>\n"
                "</task-notification>"}}
        self.add_lines([note])
        self.assertIn("this review is number 1 in this session", self.run_digest().stdout)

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

    # --- audits: deep's two reviewers, then an arbiter that starts in a later reply (R6.C2)

    def audit(self, arbiter_report=None, first="m1"):
        """An audit's transcript entries: the two reviewers started in one reply (Fable, then Opus, as the skill
        starts them), their reports handed back, then the arbiter in a later reply, still running unless
        arbiter_report is given."""
        pair = self.call("t1", "2026-01-01T00:02:00Z", first)
        pair["message"]["content"][0]["input"].update(model="fable", effort="high", description="Audit: deep review")
        second = self.call("t2", "2026-01-01T00:02:00Z", first)["message"]["content"][0]
        second["input"].update(model="opus", effort="high", description="Audit: second opinion")
        pair["message"]["content"].append(second)
        lines = [pair, self.result("t1", self.AID1, "2026-01-01T00:06:00Z"),
                 self.result("t2", self.AID2, "2026-01-01T00:06:01Z"),
                 self.handback_msg(self.AID1, "## Verdict\nFIRST REPORT BODY\n**R1.C1** one", "2026-01-01T00:06:02Z"),
                 self.handback_msg(self.AID2, "## Verdict\nSECOND REPORT BODY\n**R1.C1** other", "2026-01-01T00:06:03Z"),
                 self.call("t3", "2026-01-01T00:07:00Z", "m-arbiter", agent="architect:arbiter")]
        if arbiter_report:
            lines += [self.result("t3", "a3", "2026-01-01T00:12:00Z", arbiter_report),
                      {"type": "assistant", "timestamp": "2026-01-01T00:13:00Z", "message": {"role": "assistant",
                       "content": arbiter_report + "\n**Executor response**\n- R1.C1: adopt"}}]
        return lines

    def test_an_audit_is_one_review_and_the_next_follows_up_its_arbiter(self):
        self.add_lines(self.audit("## Verdict\nARBITER REPORT\n**R1.C1** [important · checked] kept (A:C1, B:C1)"))
        out = self.run_digest().stdout
        self.assertIn("REVIEW (arbiter's report): ## Verdict", out)
        self.assertEqual(out.count("REVIEW (architect's report)"), 2)
        self.assertIn("earlier architect reviews in this session: 1", out)
        self.assertIn("this review is number 2 in this session", out)
        step = next(line for line in out.splitlines() if "REVIEW (arbiter's report)" in line).split("]")[0][1:]
        self.assertIn(f"review 1 was an audit: follow up its arbiter's findings (report at step {step}), not those "
                      "of the reviewers it judged", out)

    def test_the_arbiter_reads_its_own_review_number_and_the_reports_blind(self):
        self.add_lines(self.audit())
        out = self.arbiter_digest()
        self.assertIn("this review is number 1 in this session, an audit, and you are its arbiter", out)
        self.assertNotIn("earlier architect reviews", out)
        # the reports move to the end, once each, as Reviewer A and Reviewer B
        timeline, _, end = out.partition("# Reports to judge")
        self.assertNotIn("REPORT BODY", timeline)
        self.assertEqual((end.count("FIRST REPORT BODY"), end.count("SECOND REPORT BODY")), (1, 1))
        self.assertLess(end.index("## Reviewer A"), end.index("## Reviewer B"))
        # nothing says which model wrote which: not the calls' input, not the agent ids that tie a call to its report
        for secret in ("fable", "opus", "Audit: deep review", "Audit: second opinion", self.AID1, self.AID2):
            self.assertNotIn(secret, out)
        # the same order on every run
        self.assertEqual(self.arbiter_digest(), out)
        # and the session's key says which was which, in that order
        key = self.run_digest("--audit-key").stdout
        a = "fable" if end.index("FIRST REPORT BODY") < end.index("## Reviewer B") else "opus"
        self.assertIn(f"Reviewer A: model {a}, effort high", key)
        self.assertIn(f"Reviewer B: model {'opus' if a == 'fable' else 'fable'}, effort high", key)

    def test_the_blind_holds_when_the_reports_arrive_as_task_notifications(self):
        # the real audit run of 19 December: the reviewers ran in the background, each report came in a task
        # notification whose summary named its call ("Audit deep review" finished) and whose usage gave its run
        # time, and the session said "Second reviewer's report is in" between them (the arbiter's R1.C1)
        def launched(tid, aid, t):
            return {"type": "user", "timestamp": t, "toolUseResult": {"agentId": aid, "status": "async_launched"},
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                "content": f"Async agent launched successfully. agentId: {aid}"}]}}

        def notified(tid, aid, desc, body, ms, t):
            return {"type": "user", "timestamp": t, "message": {"role": "user", "content":
                    f"<task-notification>\n<task-id>{aid}</task-id>\n<tool-use-id>{tid}</tool-use-id>\n"
                    f"<status>completed</status>\n<summary>Agent \"{desc}\" finished</summary>\n<result>## Verdict\n"
                    f"{body}</result>\n<usage><duration_ms>{ms}</duration_ms></usage>\n</task-notification>"}}

        def said(text, t):
            return {"type": "assistant", "timestamp": t, "message": {"role": "assistant", "content": text}}
        pair = self.call("t1", "2026-01-01T00:02:00Z", "m1")
        pair["message"]["content"][0]["input"].update(model="fable", effort="high", description="Audit deep review")
        second = self.call("t2", "2026-01-01T00:02:00Z", "m1")["message"]["content"][0]
        second["input"].update(model="opus", effort="high", description="Audit second opinion")
        pair["message"]["content"].append(second)
        self.add_lines([
            pair, launched("t1", self.AID1, "2026-01-01T00:02:01Z"), launched("t2", self.AID2, "2026-01-01T00:02:02Z"),
            said("Both reviewers started; waiting.", "2026-01-01T00:02:03Z"),
            notified("t2", self.AID2, "Audit second opinion", "SECOND REPORT BODY", 201000, "2026-01-01T00:05:00Z"),
            said("Second reviewer's report is in; waiting for the first.", "2026-01-01T00:05:01Z"),
            notified("t1", self.AID1, "Audit deep review", "FIRST REPORT BODY", 349000, "2026-01-01T00:08:00Z"),
            self.call("t3", "2026-01-01T00:08:05Z", "m-arbiter", agent="architect:arbiter")])
        out = self.arbiter_digest()
        self.assertIn("this review is number 1 in this session, an audit, and you are its arbiter", out)
        timeline, _, end = out.partition("# Reports to judge")
        self.assertEqual((end.count("FIRST REPORT BODY"), end.count("SECOND REPORT BODY")), (1, 1))
        # each report is its result alone: no summary naming the call, no run time, no task or tool-use id
        for secret in ("Audit deep review", "Audit second opinion", "<summary>", "duration_ms", "349000", "201000",
                       "fable", "opus", self.AID1, self.AID2, "Second reviewer"):
            self.assertNotIn(secret, out)
        self.assertIn("what the session wrote while its reviewers worked is hidden", timeline)
        # and the digest doesn't point the arbiter at the raw transcript, which holds the calls
        self.assertNotIn("source:", out)
        self.assertNotIn(SID, out)
        # the session's own digest still names the source
        self.assertIn("source:", self.run_digest().stdout)

    def test_the_blind_holds_when_the_reviewers_ran_in_the_foreground(self):
        # the second real audit, 19 December: the skill now runs both reviewers in the foreground, and each result
        # ended with its agent id and a usage footer, run time and tool calls, which tell a slow reviewer from a
        # quick one (the arbiter's R1.C3)
        def finished(tid, aid, body, tokens, uses, ms, t):
            text = (f"## Verdict\n{body}\n**R1.C1** [minor · checked] x\nagentId: {aid} (use SendMessage with to: "
                    f"'{aid}', summary: '<5-10 word recap>' to continue this agent)\n<usage>subagent_tokens: {tokens}\n"
                    f"tool_uses: {uses}\nduration_ms: {ms}</usage>")
            return {"type": "user", "timestamp": t, "toolUseResult": {"agentId": aid, "status": "completed"},
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                                             "content": [{"type": "text", "text": text}]}]}}
        pair = self.call("t1", "2026-01-01T00:02:00Z", "m1")
        pair["message"]["content"][0]["input"].update(model="fable", effort="high", description="Audit reviewer")
        second = self.call("t2", "2026-01-01T00:02:00Z", "m1")["message"]["content"][0]
        second["input"].update(model="opus", effort="high", description="Audit reviewer")
        pair["message"]["content"].append(second)
        self.add_lines([
            pair, finished("t1", self.AID1, "FIRST REPORT BODY", 218962, 42, 496009, "2026-01-01T00:10:00Z"),
            finished("t2", self.AID2, "SECOND REPORT BODY", 96032, 32, 265505, "2026-01-01T00:10:01Z"),
            self.call("t3", "2026-01-01T00:10:05Z", "m-arbiter", agent="architect:arbiter")])
        out = self.arbiter_digest()
        _, _, end = out.partition("# Reports to judge")
        self.assertEqual((end.count("FIRST REPORT BODY"), end.count("SECOND REPORT BODY")), (1, 1))
        self.assertEqual(end.count("**R1.C1** [minor · checked] x"), 2)  # each report whole up to its footer
        for secret in ("<usage>", "subagent_tokens", "tool_uses", "duration_ms", "218962", "496009", "265505",
                       "agentId", "SendMessage", self.AID1, self.AID2, "fable", "opus"):
            self.assertNotIn(secret, out)

    def test_an_audits_outside_opinion_is_a_third_blind_report(self):
        # where this machine runs an outside opinion, the skill starts it in the same reply as the two reviewers,
        # with --mode audit; the arbiter judges and grades its report with theirs, blind
        lines = self.audit()
        outside = {"type": "tool_use", "id": "t9", "name": "Bash", "input": {
            "command": 'python3 /p/scripts/outside_opinion.py --mode audit --focus "general review"',
            "description": "Ask the outside reviewer", "timeout": 600000}}
        lines[0]["message"]["content"].append(outside)
        lines.insert(1, {"type": "user", "timestamp": "2026-01-01T00:05:00Z", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t9",
             "content": "## Verdict\nOUTSIDE REPORT BODY\n**R1.C1** [minor · inferred] a third view"}]}})
        self.add_lines(lines)
        out = self.arbiter_digest()
        self.assertIn("this review is number 1 in this session, an audit, and you are its arbiter", out)
        timeline, _, end = out.partition("# Reports to judge")
        self.assertEqual([end.count(b) for b in ("FIRST REPORT BODY", "SECOND REPORT BODY", "OUTSIDE REPORT BODY")],
                         [1, 1, 1])
        self.assertIn("## Reviewer C", end)
        self.assertEqual(timeline.count("one of this audit's reviewers (its model"), 3)
        for secret in ("outside_opinion", "Ask the outside reviewer", "fable", "opus"):
            self.assertNotIn(secret, out)
        # the session's key names it, to grade it with that name and "outside" as its effort
        key = self.run_digest("--audit-key", ARCHITECT_OUTSIDE_REVIEWER="ollama:gpt-oss:120b").stdout
        self.assertIn("the outside opinion, gpt-oss:120b", key)
        self.assertEqual(key.count("Reviewer "), 3)
        # a session's own digest shows it as the outside opinion's report, in the same review
        plain = self.run_digest().stdout
        self.assertIn("REVIEW (the outside opinion's report)", plain)
        self.assertIn("this review is number 2 in this session", plain)

    def test_an_outside_opinion_that_is_off_or_in_deep_mode_is_no_report(self):
        for command, answer in (("outside_opinion.py --mode audit", "off"),
                                ("outside_opinion.py --mode audit", "outside opinion: no answer within 570 s"),
                                ("outside_opinion.py --mode deep", "## Verdict\nDEEP OUTSIDE")):
            lines = self.audit()
            lines[0]["message"]["content"].append({"type": "tool_use", "id": "t9", "name": "Bash",
                                                   "input": {"command": "python3 " + command}})
            lines.insert(1, {"type": "user", "timestamp": "2026-01-01T00:05:00Z", "message": {"role": "user",
                             "content": [{"type": "tool_result", "tool_use_id": "t9", "content": answer}]}})
            self.add_lines(lines)
            end = self.arbiter_digest().partition("# Reports to judge")[2]
            self.assertNotIn("## Reviewer C", end, command + answer)
            self.assertEqual(self.run_digest().stdout.count("the outside opinion's report"), 0)

    def test_an_audit_after_another_review_takes_the_next_number(self):
        self.add_lines([self.call("t0", "2026-01-01T00:01:00Z", "m0"),
                        self.result("t0", "a0", "2026-01-01T00:01:30Z", "## Verdict\nQuick one.")] + self.audit())
        out = self.arbiter_digest()
        self.assertIn("earlier architect reviews in this session: 1", out)
        self.assertIn("this review is number 2 in this session, an audit, and you are its arbiter: number your own "
                      "findings R2.C1", out)
        self.assertIn("Quick one.", out.partition("# Reports to judge")[0])  # an earlier review stays in the timeline

    def test_the_reviewers_letters_are_not_fixed_by_the_order_they_started_in(self):
        sys.path.insert(0, HERE)
        import digest
        firsts = set()
        for g in range(12):
            reports = [{"group": f"msg_{g}", "kind": "architect", "aid": a, "step": i, "text": ""}
                       for i, a in enumerate((self.AID1, self.AID2), 1)]
            calls = {"t3": {"kind": "arbiter", "group": f"msg_{g}", "aid": "t3"}}
            firsts.add(digest.latest_audit(calls, reports)[1][0]["aid"])
        self.assertEqual(firsts, {self.AID1, self.AID2})



class OutsideOpinionTest(unittest.TestCase):
    """The outside opinion is off unless the machine names a command; when on, the command gets rubric and digest."""
    setUp = DigestTest.setUp

    def run_outside(self, env_extra=None, *args):
        env = dict(os.environ, HOME=self.home, CLAUDE_CODE_SESSION_ID=SID)
        env.pop("ARCHITECT_OUTSIDE_REVIEWER", None)  # the test machine's own setting must not leak in
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.pop("OLLAMA_HOST", None)
        env.update(env_extra or {})
        return subprocess.run([sys.executable, os.path.join(HERE, "outside_opinion.py"), "--focus", "the plan", *args],
                              env=env, cwd=self.home, capture_output=True, text=True)

    def stand_in_server(self, answer, delay=0, cut=False):
        """A local model server's stand-in: it answers Ollama's /api/chat and the OpenAI chat API's
        /v1/chat/completions, and keeps what it was sent. cut: it stopped at the context's end, as a model whose
        reasoning filled the context does."""
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, body))
                time.sleep(delay)
                if self.path == "/api/chat":
                    reply = {"model": body["model"], "message": {"role": "assistant", "content": answer}, "done": True,
                             "done_reason": "length" if cut else "stop"}
                else:
                    reply = {"choices": [{"message": {"role": "assistant", "content": answer},
                                          "finish_reason": "length" if cut else "stop"}]}
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass  # the client gave up first

            def log_message(self, *a):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}", seen

    def test_a_local_ollama_model_gets_a_context_that_fits_the_prompt(self):
        url, seen = self.stand_in_server("<think>weighing it up</think>\n## Verdict\nR1.O1 a local finding")
        r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": f"ollama:gpt-oss:120b {url}"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), "## Verdict\nR1.O1 a local finding")  # its reasoning left out
        path, body = seen[0]
        self.assertEqual((path, body["model"], body["stream"]), ("/api/chat", "gpt-oss:120b", False))
        # a prompt that still doesn't fit fails loudly, instead of Ollama cutting its middle without a word
        self.assertEqual((body.get("truncate"), body.get("shift")), (False, False))
        prompt = body["messages"][0]["content"]
        self.assertIn("You are the **architect**", prompt)
        self.assertIn("LATER REQUEST", prompt)
        # Ollama's default context is far shorter than a digest, and it cuts a longer prompt without a word
        ctx = body["options"]["num_ctx"]
        self.assertGreaterEqual(ctx, len(prompt) // 3 + 32768)  # with room to think before it answers
        self.assertEqual(ctx % 8192, 0)

    def test_a_model_that_runs_out_of_room_says_so(self):
        # a thinking model can fill the context with its reasoning and stop before it writes a word of the report
        for setting in ("ollama:qwen3.6:35b {url}", "server:{url}/v1"):
            url, _ = self.stand_in_server("<think>on and on</think>", cut=True)
            r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": setting.format(url=url)})
            self.assertEqual(r.returncode, 1, setting)
            self.assertRegex(r.stdout, r"^outside opinion: the model ran out of room before it answered", setting)
        # one cut off partway through its report keeps what it wrote, marked
        url, _ = self.stand_in_server("## Verdict\nR1.O1 half a find", cut=True)
        r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": f"ollama:m {url}"})
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertTrue(r.stdout.startswith("## Verdict\nR1.O1 half a find\n\n(the outside opinion's answer was cut off"))

    def test_ollama_on_another_machine_by_its_host(self):
        url, seen = self.stand_in_server("R1.O1 from the other machine")
        r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": "ollama:qwen3:32b",
                              "OLLAMA_HOST": url.replace("http://", "")})
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "R1.O1 from the other machine"), r.stderr)
        self.assertEqual(seen[0][1]["model"], "qwen3:32b")

    def test_a_server_speaking_the_openai_chat_api(self):
        # llama.cpp's llama-server, LM Studio or mlx_lm.server: the context is set where the server starts
        url, seen = self.stand_in_server("R1.O1 from llama-server")
        r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": f"server:{url}/v1 local-model"})
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "R1.O1 from llama-server"), r.stderr)
        path, body = seen[0]
        self.assertEqual((path, body["model"]), ("/v1/chat/completions", "local-model"))
        self.assertIn("LATER REQUEST", body["messages"][0]["content"])

    def test_a_server_that_is_down_or_slow_says_so(self):
        url, _ = self.stand_in_server("too late", delay=3)
        r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": f"ollama:m {url}"}, "--timeout", "1")
        self.assertEqual((r.returncode, r.stdout.strip()), (1, "outside opinion: no answer within 1 s"))
        r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": "server:http://127.0.0.1:9/v1"})
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"^outside opinion: can't reach the server at http://127.0.0.1:9/v1 .*is it running")

    def test_an_audit_asks_for_the_architects_ids_and_sections(self):
        cmd, seen = self.fake_reviewer("## Verdict\nR1.C1 an outside finding")
        r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": cmd}, "--mode", "audit")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        prompt = open(seen).read()
        self.assertIn("Mode: audit", prompt)
        self.assertIn("(R<n>.C1, R<n>.S1 and so on)", prompt)
        self.assertIn("## The model guide", prompt)
        self.assertNotIn('Leave out "Model and effort"', prompt)  # deep mode's instruction

    def test_its_name_is_the_model_or_the_command(self):
        for setting, name in (("ollama:gpt-oss:120b", "gpt-oss:120b"), ("server:http://127.0.0.1:8080/v1 qwen3", "qwen3"),
                              ("server:http://127.0.0.1:8080/v1", "local server"),
                              ("/usr/local/bin/othercli --stdin", "othercli")):
            r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": setting}, "--name")
            self.assertEqual(r.stdout.strip(), name, setting)
        self.assertEqual(self.run_outside({}, "--name").stdout.strip(), "off")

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
        env.pop("CLAUDE_CONFIG_DIR", None)
        r = subprocess.run([sys.executable, os.path.join(HERE, "outside_opinion.py")], env=env, cwd=self.home,
                           capture_output=True, text=True)
        self.assertIn("from the file", r.stdout)

    def test_a_failing_command_says_why(self):
        r = self.run_outside({"ARCHITECT_OUTSIDE_REVIEWER": "no-such-reviewer-command --read-stdin"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("command not found: no-such-reviewer-command", r.stdout)


class ForkedSessionTest(unittest.TestCase):
    """A session forked (claude --resume <id> --fork-session) after a compaction gets a transcript that starts at
    that compaction: the second real audit (19 December, run by dev/live-audit.sh) reviewed only the summary and what
    came after, 72 of the session's 657 steps (R1.C2, R1.Q1). The record from before stays in the transcript of the
    session it came from, which the fork's derived-from line names; the digest puts it first."""
    ORIGIN = "aaaaaaaa-0000-4000-8000-000000000001"
    FORK = "bbbbbbbb-0000-4000-8000-000000000002"
    FORK2 = "cccccccc-0000-4000-8000-000000000003"

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.proj = os.path.join(self.home, ".claude", "projects", "-work")

    @staticmethod
    def say(kind, text, minute, uid, **extra):
        return dict({"type": kind, "uuid": uid, "timestamp": f"2026-01-01T00:{minute:02d}:00Z",
                     "message": {"role": kind, "content": text}}, **extra)

    @staticmethod
    def boundary(uid, minute, parent):
        return {"type": "system", "subtype": "compact_boundary", "uuid": uid, "parentUuid": None,
                "logicalParentUuid": parent, "timestamp": f"2026-01-01T00:{minute:02d}:00Z",
                "compactMetadata": {"trigger": "auto"}}

    def summary(self, minute, uid, words):
        return self.say("user", "This session is being continued from a previous conversation that ran out of "
                        f"context. {words}", minute, uid, isCompactSummary=True)

    @staticmethod
    def derived(own, *ids):
        return {"type": "derived-from", "v": 1, "sessionId": own, "sessions": [
            {"type": "unknown", "id": None, "via": "launch"},
            *({"type": "claude_code_session", "id": i, "via": via} for i in ids for via in ("compact", "fork"))]}

    def write(self, sid, entries):
        write(os.path.join(self.proj, f"{sid}.jsonl"), [json.dumps(e) for e in entries], time.time())

    def origin(self, through_boundary=True):
        """The session forked from: its record, a compaction (which keeps its last message), then more work, some of
        it after the fork was made."""
        call = {"type": "tool_use", "id": "t-early", "name": "Agent", "input": {"subagent_type": "general-purpose",
                                                                               "description": "early agent"}}
        late = {"type": "tool_use", "id": "t-late", "name": "Agent", "input": {"subagent_type": "general-purpose",
                                                                              "description": "late agent"}}
        before = [self.derived(self.ORIGIN), self.say("user", "THE OWNER'S BRIEF", 0, "u1"),
                  self.say("assistant", [call], 1, "a1"), self.say("assistant", "EARLY WORK", 2, "a2"),
                  self.say("assistant", "KEPT ACROSS THE COMPACTION", 9, "k1")]
        after = [self.boundary("cb-1", 10, "k1"), self.summary(10, "s1", "SUMMARY OF THE START"),
                 self.say("assistant", "AFTER THE COMPACTION", 11, "p1"),
                 self.say("assistant", [late], 40, "o8"), self.say("assistant", "ORIGIN WENT ON AFTER THE FORK", 41, "o9")]
        self.write(self.ORIGIN, before + (after if through_boundary else []))
        for name, tid, minute in (("early", "t-early", 1), ("late", "t-late", 40)):
            sub = os.path.join(self.proj, self.ORIGIN, "subagents", f"agent-{name}")
            write(sub + ".jsonl", [json.dumps(self.say("user", f"{name} brief", minute, f"x-{name}",
                                                       isSidechain=True))], time.time())
            with open(sub + ".meta.json", "w") as f:
                json.dump({"agentType": "general-purpose", "description": f"{name} agent", "toolUseId": tid}, f)

    def fork(self, more=()):
        """The fork: made after the compaction, it starts at it, with a copy of the message the compaction kept."""
        self.write(self.FORK, [{"type": "mode", "mode": "normal"}, self.derived(self.FORK, self.ORIGIN),
                               self.boundary("cb-1", 10, "k1"), self.summary(10, "s1", "SUMMARY OF THE START"),
                               self.say("assistant", "KEPT ACROSS THE COMPACTION", 9, "k1"),
                               self.say("assistant", "AFTER THE COMPACTION", 11, "p1"),
                               self.say("user", "THE FORK'S OWN REQUEST", 30, "f1"),
                               self.say("assistant", "FORK WORKS", 31, "f2", effort="high"), *more])

    def digest(self, sid, *args):
        env = dict(os.environ, HOME=self.home, CLAUDE_CODE_SESSION_ID=sid)
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.pop("ARCHITECT_OUTSIDE_REVIEWER", None)
        r = subprocess.run([sys.executable, DIGEST, *args], env=env, cwd=self.home, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def steps(self, out):
        """Each step's text by its number, without the gap before it."""
        return {int(n): re.sub(r"^\(\+\d+s\) ", "", s) for n, s in (
            line[1:].split("] ", 1) for line in out.splitlines() if re.match(r"\[\d+\] ", line))}

    def test_a_forks_digest_starts_with_the_record_from_before_its_compaction(self):
        self.origin()
        self.fork()
        out = self.digest(self.FORK)
        steps = self.steps(out)
        self.assertEqual(steps[1], "USER: THE OWNER'S BRIEF")
        summary = next(n for n, s in steps.items() if s.startswith("SUMMARY"))
        self.assertIn("SUMMARY (the app compacted the session here: the steps above are its record before this "
                      "point", steps[summary])
        # the third real audit (R1.C1): what the session did after the compaction, up to the fork, is copied into
        # the fork; the fork's own record starts at its first line the session doesn't have
        fork = next(n for n, s in steps.items() if s == "USER: THE FORK'S OWN REQUEST")
        self.assertIn(f"this transcript is a fork, made after a compaction: steps 1 to {summary - 1} are the "
                      "session's record before the compaction, from the session's own transcript "
                      f"({os.path.join(self.proj, self.ORIGIN + '.jsonl')}); steps {summary} to {fork - 1} are its "
                      f"record after the compaction, which the fork copied; the fork's own record starts at step "
                      f"{fork}", out)
        # the fork's replies, on another effort than the session's, are not the session's
        self.assertRegex(out, r"at high effort \(1 replies, from step \d+, in the fork's own record\)")
        # the message the compaction kept is in both transcripts: it shows once, before the summary, as it does in
        # the session's own digest
        kept = [n for n, s in steps.items() if "KEPT ACROSS THE COMPACTION" in s]
        self.assertEqual(len(kept), 1)
        self.assertLess(kept[0], summary)
        self.assertIn("THE FORK'S OWN REQUEST", out)
        self.assertEqual(out.count("AFTER THE COMPACTION"), 1)
        # what the origin did after the compaction is not the fork's
        self.assertNotIn("ORIGIN WENT ON AFTER THE FORK", out)
        self.assertIn("wall time: 31.0 min", out)
        # the origin's subagents started in the record before the compaction are listed, not those started later
        self.assertIn("early agent", out)
        self.assertNotIn("late agent", out)

    def test_the_session_itself_is_digested_as_before(self):
        # the session's own transcript holds its whole record: nothing is put first, and the fork changes nothing
        self.origin()
        self.fork()
        out = self.digest(self.ORIGIN)
        self.assertEqual(self.steps(out)[1], "USER: THE OWNER'S BRIEF")
        self.assertNotIn("starts at a compaction", out)
        self.assertIn("ORIGIN WENT ON AFTER THE FORK", out)
        self.assertNotIn("THE FORK'S OWN REQUEST", out)

    def test_a_fork_whose_record_is_missing_says_so(self):
        for case in ("origin gone", "origin cut before the compaction", "no origin named"):
            with self.subTest(case):
                self.setUp()
                if case == "origin cut before the compaction":
                    self.origin(through_boundary=False)
                self.fork()
                if case == "no origin named":
                    path = os.path.join(self.proj, f"{self.FORK}.jsonl")
                    with open(path) as f:
                        lines = [line for line in f.read().splitlines() if "derived-from" not in line]
                    write(path, lines, time.time())
                out = self.digest(self.FORK)
                steps = self.steps(out)
                self.assertTrue(steps[1].startswith("SUMMARY (the app compacted the session: its record before this "
                                                    "point is only this summary"), steps[1])
                self.assertIn("the record from before it was not found", out)
                self.assertIn("it names no session it came from" if case == "no origin named" else
                              f"it came from session {self.ORIGIN}, whose transcript is not here", out)
                self.assertNotIn("THE OWNER'S BRIEF", out)
                self.assertIn("THE FORK'S OWN REQUEST", out)

    def test_a_fork_line_with_an_odd_uuid_is_kept(self):
        # a uuid that isn't a string (an older or damaged line) once raised TypeError when the origin was found (R1.T6)
        self.origin()
        self.fork(more=[{"type": "user", "uuid": ["x"], "timestamp": "2026-01-01T00:32:00Z",
                         "message": {"role": "user", "content": "ODD UUID"}},
                        {"type": "user", "uuid": {"k": 1}, "timestamp": "2026-01-01T00:33:00Z",
                         "message": {"role": "user", "content": "ODDER UUID"}}])
        out = self.digest(self.FORK)
        self.assertIn("THE OWNER'S BRIEF", out)
        self.assertIn("ODD UUID", out)
        self.assertIn("ODDER UUID", out)

    def test_the_arbiter_gets_the_whole_record_without_transcript_paths(self):
        self.origin()
        # an audit in the fork's own record: --arbiter writes nothing with fewer than two reviewers' reports
        calls = [{"type": "tool_use", "id": tid, "name": "Agent", "input": {
            "subagent_type": "architect:architect", "model": model, "effort": "high", "description": "Audit reviewer",
            "prompt": "Mode: deep"}} for tid, model in (("t-a1", "fable"), ("t-a2", "opus"))]
        self.fork(more=[self.say("assistant", calls, 32, "f3")] + [
            self.say("user", [{"type": "tool_result", "tool_use_id": tid, "content": f"## Verdict\nREPORT {n}"}],
                     33, f"f{n + 3}", toolUseResult={"agentId": f"a00000000000000a{n}", "status": "completed"})
            for n, tid in ((1, "t-a1"), (2, "t-a2"))])
        out = self.digest(self.FORK, "--arbiter")
        path = out[len("wrote "):].split(" (")[0]
        with open(path, encoding="utf-8") as f:
            text = f.read()
        os.remove(path)
        self.assertIn("THE OWNER'S BRIEF", text)
        self.assertIn("steps 1 to", text)
        self.assertNotIn(self.proj, text)

    def test_a_fork_of_a_fork_reaches_back_to_the_start(self):
        self.origin()
        self.fork(more=[self.say("assistant", "KEPT AGAIN", 32, "f3"), self.boundary("cb-2", 33, "f3"),
                        self.summary(33, "s2", "SUMMARY OF THE FORK")])
        self.write(self.FORK2, [self.derived(self.FORK2, self.FORK), self.boundary("cb-2", 33, "f3"),
                                self.summary(33, "s2", "SUMMARY OF THE FORK"),
                                self.say("assistant", "KEPT AGAIN", 32, "f3"),
                                self.say("user", "THE SECOND FORK'S REQUEST", 50, "g1")])
        out = self.digest(self.FORK2)
        steps = self.steps(out)
        self.assertEqual(steps[1], "USER: THE OWNER'S BRIEF")
        for words in ("THE FORK'S OWN REQUEST", "THE SECOND FORK'S REQUEST"):
            self.assertIn(words, out)
        self.assertEqual(out.count("KEPT AGAIN"), 1)
        summaries = [s for s in steps.values() if s.startswith("SUMMARY")]
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all("the steps above are its record" in s for s in summaries), summaries)
        self.assertIn(f"({os.path.join(self.proj, self.ORIGIN + '.jsonl')}, "
                      f"{os.path.join(self.proj, self.FORK + '.jsonl')})", out)


class DamagedTranscriptTest(unittest.TestCase):
    """A line the digest can't use is skipped: one odd line never stops the review. Found by fuzzing the reader."""
    setUp = DigestTest.setUp
    run_digest = DigestTest.run_digest
    add_lines = DigestTest.add_lines
    call, result, DELIVERED = staticmethod(DigestTest.call), DigestTest.result, DigestTest.DELIVERED

    def append_raw(self, raw):
        proj = os.path.join(self.home, ".claude", "projects", "-b", f"{SID}.jsonl")
        with open(proj, "ab") as f:
            f.write(raw + b"\n")
        os.utime(proj, (time.time() + 5, time.time() + 5))

    def test_lines_of_another_shape_are_skipped(self):
        # valid JSON, but not the shapes the app writes: not an object, null or wrong-typed fields, odd ids
        odd = [None, [1], "a line", 7,
               {"type": "user", "message": None},
               {"type": "assistant", "message": "text"},
               {"type": "user", "message": {"content": {"type": "text"}}},
               {"type": "user", "message": {"content": 5}},
               {"type": "user", "message": {"content": ["text", 5]}},
               {"type": "assistant", "effort": {"level": 1}, "message": {"model": ["m"], "content": [
                   {"type": "text", "text": 5}]}},
               {"type": "assistant", "message": {"id": ["m9"], "content": [
                   {"type": "tool_use", "id": ["t9"], "name": None, "input": None},
                   {"type": "tool_use", "id": "t8", "name": "Write", "input": {"file_path": "/tmp/x", "content": 5}}]}},
               {"type": "user", "toolUseResult": {"agentId": ["a9"]}, "message": {"content": [
                   {"type": "tool_result", "tool_use_id": ["t9"], "content": [{"type": "text", "text": 7}]}]}},
               {"type": "attachment", "attachment": ["queued_command"]},
               {"type": "attachment", "attachment": {"type": "queued_command", "prompt": "go", "origin": "human"}}]
        report = "## Verdict\nOn track. STILL COUNTED"
        self.add_lines(odd + [self.call("t1", "2026-01-01T00:02:00Z", "m1"),
                              self.result("t1", "a0f1e2d3c4b5a6978", "2026-01-01T00:03:00Z", report)])
        out = self.run_digest().stdout
        self.assertIn("STILL COUNTED", out)
        self.assertIn("this review is number 2 in this session", out)

    def test_a_line_cut_mid_character_is_skipped(self):
        # the app was still writing the line: it ends inside a multi-byte character
        line = json.dumps({"type": "user", "message": {"role": "user", "content": "日本語"}}, ensure_ascii=False)
        self.append_raw(line.encode("utf-8")[:-4])
        out = self.run_digest().stdout
        self.assertIn("LATER REQUEST", out)

    def test_a_string_clipped_mid_emoji_is_written(self):
        # a lone surrogate (half an emoji, as the app writes a string clipped at a UTF-16 boundary) can't be UTF-8
        self.append_raw(json.dumps({"type": "user", "timestamp": "2026-01-01T00:32:00Z",
                                    "message": {"role": "user", "content": "clipped \ud83d"}}).encode("ascii"))
        self.assertIn("clipped ?", self.run_digest().stdout)
        path = os.path.join(self.home, "digest.md")
        self.run_digest("--out", path)
        with open(path, encoding="utf-8") as f:
            self.assertIn("clipped ?", f.read())

    def test_a_time_without_a_zone_is_read_as_utc(self):
        self.add_lines([{"type": "assistant", "timestamp": "2026-01-01T00:01:30",
                         "message": {"role": "assistant", "content": "no zone"}}])
        out = self.run_digest().stdout
        self.assertIn("AGENT: no zone", out)
        self.assertIn("wall time: 31.0 min", out)


class EarlierRunFindingsTest(unittest.TestCase):
    """Found by a red-team, fuzz and mutation test run on the commit before #45, and still present after it."""
    setUp = DigestTest.setUp
    run_digest = DigestTest.run_digest
    add_lines = DigestTest.add_lines

    @staticmethod
    def entry(kind, t, blocks, msg_id=None, **extra):
        message = {"role": kind, "content": blocks}
        if msg_id:
            message.update(id=msg_id, model="model-x")
        return dict({"type": kind, "timestamp": t, "message": message}, **extra)

    def test_a_reply_written_one_block_per_line_counts_once(self):
        # the app writes each content block of a reply as its own line, all with the reply's message id
        self.add_lines([self.entry("assistant", "2026-01-01T00:02:00Z", [{"type": "thinking", "thinking": ""}],
                                   "msg_one", effort="high"),
                        self.entry("assistant", "2026-01-01T00:02:01Z", [{"type": "text", "text": "on it"}],
                                   "msg_one", effort="high"),
                        self.entry("assistant", "2026-01-01T00:02:02Z", [{"type": "tool_use", "id": "t1",
                                   "name": "Bash", "input": {"command": "ls"}}], "msg_one", effort="high")])
        out = self.run_digest().stdout
        self.assertIn("model-x at high effort (1 replies", out)

    def test_the_gap_before_a_thinking_line_is_kept(self):
        # thinking leaves no step, but the time it took is the model's: the next step carries it
        self.add_lines([self.entry("assistant", "2026-01-01T00:02:40Z", [{"type": "thinking", "thinking": ""}],
                                   "msg_two"),
                        self.entry("assistant", "2026-01-01T00:02:41Z", [{"type": "text", "text": "THOUGHT IT OVER"}],
                                   "msg_two")])
        # the step before is "working" at 00:01:00, so the gap is 101 s, not the 1 s after the thinking line
        self.assertIn("(+101s) AGENT: THOUGHT IT OVER", self.run_digest().stdout)

    def test_a_status_update_is_shown_and_reasoning_is_not(self):
        # 17 December: a session answered a review's findings in a status update (a thinking block the person sees,
        # tagged "narration" in its signature); the next review's digest left it out, and that review said the
        # findings had never been answered
        def thinking(kind, text):
            sig = b"\x08\x04\x12\x9f\t\n\x11\x08$\x18\x028\x01B" + bytes([len(kind)]) + kind.encode() + bytes(40)
            return {"type": "thinking", "thinking": text, "signature": base64.b64encode(sig).decode()}
        self.add_lines([self.entry("assistant", "2026-01-01T00:02:00Z", [thinking("narration", "R1.C1 is adopted")],
                                   "msg_three"),
                        self.entry("assistant", "2026-01-01T00:02:01Z", [thinking("thinking", "PRIVATE R1.C1")],
                                   "msg_three"),
                        self.entry("assistant", "2026-01-01T00:02:02Z", [{"type": "tool_use", "id": "t1",
                                   "name": "Bash", "input": {"command": "ls"}}], "msg_three")])
        out = self.run_digest().stdout
        self.assertIn("AGENT (status update): R1.C1 is adopted", out)
        self.assertNotIn("PRIVATE", out)

    def test_messages_the_app_writes_itself_are_not_the_users(self):
        summary = "This session is being continued from a previous conversation that ran out of context. SUMMARY"
        self.add_lines([self.entry("user", "2026-01-01T00:02:00Z", summary, isCompactSummary=True),
                        self.entry("user", "2026-01-01T00:03:00Z", [{"type": "text",
                                   "text": "[Request interrupted by user for tool use]"}]),
                        # a skill's text and a hook's note (the third real audit, R1.U1): marked isMeta, or not
                        self.entry("user", "2026-01-01T00:04:00Z", "Base directory for this skill: /x\n" + "s" * 900,
                                   isMeta=True),
                        self.entry("user", "2026-01-01T00:05:00Z", "Stop hook feedback: answer the findings"),
                        self.entry("user", "2026-01-01T00:06:00Z", "AN APP PROMPT", isMeta=True)])
        out = self.run_digest().stdout
        self.assertIn("EVENT: Base directory for this skill: /x", out)
        self.assertNotIn("s" * 700, out)
        self.assertIn("EVENT: Stop hook feedback: answer the findings", out)
        self.assertIn("EVENT: AN APP PROMPT", out)
        self.assertNotIn("USER: This session is being continued", out)
        self.assertNotIn("USER: [Request interrupted", out)
        # the summary is its own kind of step since the second real audit (R1.C2), still not the user's words
        self.assertIn("SUMMARY (the app compacted the session", out)
        self.assertIn("EVENT: [Request interrupted by user for tool use]", out)

    def test_a_subagents_brief_is_not_the_user(self):
        out = self.run_digest("--include-subagents").stdout
        self.assertNotIn("USER: SUBAGENT X BRIEF", out)
        self.assertIn("BRIEF (to the subagent): SUBAGENT X BRIEF", out)

    def test_a_long_request_is_kept_whole(self):
        # the architect takes the person's request word for word
        self.add_lines([self.entry("user", "2026-01-01T00:02:00Z", "Please do this. " + "x" * 6000 + " REQUEST END")])
        self.assertIn("REQUEST END", self.run_digest().stdout)

    def test_a_locale_that_is_not_utf8(self):
        # a Windows (cp1252) or plain C locale: the transcript is UTF-8 whatever the locale says
        self.add_lines([self.entry("user", "2026-01-01T00:02:00Z", "Ratón 日本語 ✓")])
        env = dict(os.environ, HOME=self.home, CLAUDE_CODE_SESSION_ID=SID, LC_ALL="C", LANG="C",
                   PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")
        env.pop("PYTHONIOENCODING", None)
        env.pop("CLAUDE_CONFIG_DIR", None)
        path = os.path.join(self.home, "digest.md")
        r = subprocess.run([sys.executable, DIGEST, "--out", path], env=env, cwd=self.home, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(path, encoding="utf-8") as f:
            self.assertIn("Ratón 日本語 ✓", f.read())
        r = subprocess.run([sys.executable, DIGEST], env=env, cwd=self.home, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_config_dir_setting_is_followed(self):
        # CLAUDE_CONFIG_DIR moves ~/.claude, transcripts included
        moved = os.path.join(self.home, "elsewhere")
        os.rename(os.path.join(self.home, ".claude"), moved)
        env = dict(os.environ, HOME=self.home, CLAUDE_CODE_SESSION_ID=SID, CLAUDE_CONFIG_DIR=moved)
        r = subprocess.run([sys.executable, DIGEST], env=env, cwd=self.home, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("LATER REQUEST", r.stdout)

    def test_the_note_says_when_the_digest_is_still_too_long(self):
        # requests are never shortened, so a digest can stay over --max-chars: the note must not say it fits
        self.add_lines([self.entry("user", f"2026-01-01T00:02:{i:02d}Z", f"request {i} " + "x" * 3000)
                        for i in range(10)])
        out = self.run_digest("--max-chars", "5000").stdout
        self.assertNotIn("shortened to fit", out)
        self.assertRegex(out, r"still \d+ chars, over the 5000 asked for")


PLUGINS = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(HERE))))
LOOPS = os.path.join(PLUGINS, "architect", "skills", "retro", "scripts", "loops.py")
LOOPGUARD_DIR = os.path.join(PLUGINS, "loopguard", "scripts")
AGENTOPS = os.path.join(PLUGINS, "agentops", "skills", "ops", "scripts", "agentops.py")
SESSION_START = os.path.join(PLUGINS, "architect", "hooks", "session-start.md")


def import_path(name, path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RetroLoopsTest(unittest.TestCase):
    """The retro's reader of loopguard's loop.* events (skills/retro/scripts/loops.py)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.reg = os.path.join(self.tmp, "registry")
        os.makedirs(self.reg)
        self.loops = import_path("retro_loops", LOOPS)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, True)

    def event(self, etype, at, session, **data):
        eid = at.replace("-", "").replace(":", "").replace(".", "").rstrip("Z") + "-" + etype[5:9] + session
        d = os.path.join(self.reg, "events", at[:4], at[5:7])
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, eid + ".json"), "w") as f:
            json.dump({"id": eid, "type": etype, "at": at, "session": session, "run": None, "data": data}, f)
        return eid

    def report(self, days=7, reviews=None):
        now = __import__("datetime").datetime(2026, 12, 21, 12, 0, tzinfo=__import__("datetime").timezone.utc)
        return self.loops.report(self.reg, days, reviews, now=now)  # simulated time: the period ends at a set noon

    def test_real_loopguard_records_read_back(self):
        """loopguard's real hook (handle, record) and agentops' real `event` command write the registry; the
        retro's reader and agentops' real `reviews` read it."""
        sys.path.insert(0, LOOPGUARD_DIR)
        try:
            import loopguard as L
        finally:
            sys.path.remove(LOOPGUARD_DIR)
        from unittest import mock
        proj = os.path.join(self.tmp, "proj")
        os.makedirs(proj)
        subprocess.run(["git", "init", "-q", proj], check=True)
        subprocess.run(["git", "-C", proj, "remote", "add", "origin", "https://github.com/acme/widgets.git"],
                       check=True)
        env = {"AGENTOPS_REGISTRY": self.reg, "AGENTOPS_HOME": os.path.join(self.tmp, "ao"),
               "LOOPGUARD_AGENTOPS": AGENTOPS, "LOOPGUARD_WARN": "", "LOOPGUARD_ESCALATE": "", "LOOPGUARD_OFF": "",
               "CLAUDE_CODE_REMOTE": ""}
        fail = ("Exit code 1\n.F\nFAILED tests/test_calc.py::test_divide - ZeroDivisionError: division by zero\n"
                "1 failed, 1 passed in 0.02s")
        push_fail = "Exit code 1\nfatal: unable to access remote: Could not resolve host"

        def bash(sid, command, error=None, stdout=""):
            ev = {"session_id": sid, "cwd": proj, "tool_name": "Bash", "tool_input": {"command": command}}
            if error:
                ev.update(hook_event_name="PostToolUseFailure", error=error)
            else:
                ev.update(hook_event_name="PostToolUse",
                          tool_response={"stdout": stdout, "stderr": "", "interrupted": False})
            return L.handle(ev)

        def edit(sid, n):  # a fix that doesn't work between test runs
            L.handle({"session_id": sid, "cwd": proj, "hook_event_name": "PostToolUse", "tool_name": "Edit",
                      "tool_input": {"file_path": proj + "/src/calc.py", "old_string": f"try {n}",
                                     "new_string": f"try {n + 1}"}})

        test = "python3 -m pytest tests/test_calc.py -q"
        with mock.patch.dict(os.environ, env), mock.patch.object(L, "HOME", os.path.join(self.tmp, "lg")):
            for n in range(3):  # s1: noted at the 3rd failure, then the test passes
                if n:
                    edit("s1", n)
                bash("s1", test, fail)
            bash("s1", test, stdout="3 passed")
            for n in range(5):  # s2: the same loop, noted at the 3rd and stopped at the 5th
                if n:
                    edit("s2", n)
                bash("s2", test, fail)
            for _ in range(3):  # s3: another loop, never past it
                bash("s3", "git push origin fix", push_fail)
        # a review in s2, recorded the way the review skill does, and read back by agentops' real `reviews`
        rec = os.path.join(self.tmp, "review.json")
        with open(rec, "w") as f:
            json.dump({"architect": "0.1.31", "mode": "standard", "reviewer": {"model": "opus", "effort": "high"},
                       "findings": [{"id": "R1.C1", "kind": "correction", "severity": "important",
                                     "confidence": "checked", "claim": "the fix guesses at the divisor",
                                     "verdict": "adopt"}]}, f)
        aenv = dict(os.environ, AGENTOPS_REGISTRY=self.reg, AGENTOPS_HOME=os.path.join(self.tmp, "ao"),
                    CLAUDE_CODE_SESSION_ID="s2", CLAUDE_CODE_REMOTE="")
        r = subprocess.run([sys.executable, AGENTOPS, "event", "review.run", "--data-file", rec], env=aenv,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run([sys.executable, AGENTOPS, "reviews", "--days", "7", "--json"], env=aenv,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        reviews = os.path.join(self.tmp, "reviews.json")
        with open(reviews, "w") as f:
            f.write(r.stdout)

        r = subprocess.run([sys.executable, LOOPS, "--days", "7", "--reviews", reviews, "--registry", self.reg],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        raw = self.loops.load_events(self.reg, "")
        self.assertEqual(sorted({e["type"] for e in raw}), ["loop.cleared", "loop.detected", "loop.escalated"])
        s = out["summary"]
        self.assertEqual((s["loops"], s["sessions"], s["escalated"], s["cleared"], s["open"]), (3, 3, 1, 1, 1))
        self.assertEqual(s["by_repo"], {"acme/widgets": 3})
        self.assertEqual(sum(s["by_kind"].values()), 3)
        by = {lp["session"]: lp for lp in out["loops"]}
        self.assertTrue(by["s1"]["cleared"])
        self.assertEqual(by["s1"]["label"], "pytest tests/test_calc.py")
        self.assertTrue(by["s2"]["escalated"])
        self.assertEqual((by["s2"]["notes"], by["s2"]["level"], by["s2"]["count"]), (2, 2, 5))
        self.assertEqual(by["s2"]["also"], [by["s1"]["events"][0]])  # loopguard named s1's loop in s2's note
        self.assertFalse(by["s3"]["cleared"] or by["s3"]["escalated"])
        self.assertEqual([x["id"] for x in by["s2"]["reviews"][0]["findings"]], ["R1.C1"])
        self.assertTrue(by["s2"]["reviewed_after"])
        self.assertEqual((by["s1"]["reviews"], s["reviewed_after"]), ([], 1))
        self.assertEqual([(x["sessions"], x["repos"], x["escalated"], x["cleared"]) for x in out["recurring"]],
                         [(["s1", "s2"], ["acme/widgets"], 1, 1)])

    def test_any_kind_is_counted(self):
        # loopguard v2 adds kinds; an unknown one is counted under its own name, and missing fields don't break it
        self.event("loop.detected", "2026-12-20T10:00:00.000000Z", "a", kind="ci-wait", level=1, count=3,
                   sig="s-ci", label="gh pr checks", repo="acme/widgets")
        self.event("loop.detected", "2026-12-20T11:00:00.000000Z", "b", kind="tool")
        self.event("review.run", "2026-12-20T11:30:00.000000Z", "b", mode="quick")
        out = self.report()
        self.assertEqual(out["summary"]["by_kind"], {"ci-wait": 1, "tool": 1})
        self.assertEqual(out["summary"]["by_repo"], {"acme/widgets": 1, "unknown": 1})
        self.assertEqual(out["summary"]["open"], 2)

    def test_a_clear_counts_only_after_the_last_note(self):
        self.event("loop.detected", "2026-12-20T10:00:00.000000Z", "a", kind="command", sig="x", level=1, count=3)
        self.event("loop.cleared", "2026-12-20T10:05:00.000000Z", "a", kind="command", sig="x", attempts=4)
        self.event("loop.detected", "2026-12-20T10:10:00.000000Z", "a", kind="command", sig="x", level=1, count=3)
        self.event("loop.cleared", "2026-12-20T10:00:00.000000Z", "b", kind="command", sig="x", attempts=1)
        out = self.report()
        (lp,) = out["loops"]
        self.assertEqual((lp["notes"], lp["cleared"]), (2, False))  # noted again after the clear: not cleared
        self.assertEqual(out["recurring"], [])  # b only cleared, it never looped in the period

    def test_the_period_and_no_registry(self):
        self.event("loop.detected", "2026-12-10T10:00:00.000000Z", "old", kind="edit", sig="e")
        self.event("loop.escalated", "2026-12-20T10:00:00.000000Z", "new", kind="edit", sig="e", level=2)
        self.assertEqual([lp["session"] for lp in self.report(days=7)["loops"]], ["new"])
        self.assertEqual(len(self.report(days=30)["loops"]), 2)
        self.assertEqual(self.report(days=30)["summary"]["recurring"], 1)
        empty = self.loops.report(None, 7)
        self.assertEqual((empty["registry"], empty["summary"]["loops"]), (None, 0))
        env = dict(os.environ, AGENTOPS_REGISTRY=os.path.join(self.tmp, "missing"))
        r = subprocess.run([sys.executable, LOOPS], env=env, capture_output=True, text=True)
        self.assertEqual((r.returncode, json.loads(r.stdout)["registry"]), (0, None))

    def real_record(self, records):
        """Writes each (type, session, data) with loopguard's real record(), through agentops' real `event`, which
        stamps the time: records written one after another are in that order."""
        sys.path.insert(0, LOOPGUARD_DIR)
        try:
            import loopguard as L
        finally:
            sys.path.remove(LOOPGUARD_DIR)
        from unittest import mock
        env = {"AGENTOPS_REGISTRY": self.reg, "AGENTOPS_HOME": os.path.join(self.tmp, "ao"),
               "LOOPGUARD_AGENTOPS": AGENTOPS, "CLAUDE_CODE_REMOTE": ""}
        with mock.patch.dict(os.environ, env), mock.patch.object(L, "HOME", os.path.join(self.tmp, "lg")):
            for etype, sid, data in records:
                self.assertTrue(L.record(etype, data, sid), (etype, sid, data))

    def test_counts_from_real_loopguard_records(self):
        """Every count in the summary and in `recurring`, from records loopguard's real record() wrote. Found by
        mutation testing: each assertion below catches a planted bug the other tests let through."""
        def note(sig, kind, label, repo, count=3, **more):
            return dict(kind=kind, sig=sig, label=label, repo=repo, level=1, count=count, err_sig="", **more)

        def stop(sig, kind, label, repo):
            return dict(kind=kind, sig=sig, label=label, repo=repo, level=2, count=5, err_sig="")

        def clear(sig, attempts):
            return dict(kind="command", sig=sig, label="", repo="acme/widgets", attempts=attempts)

        test, push, ci = "sig-test", "sig-push", "sig-ci"
        self.real_record([
            ("loop.detected", "a", note(test, "command", "pytest tests", "acme/widgets", count=4, also="old-1")),
            ("loop.detected", "b", note(test, "command", "pytest tests -x", "acme/widgets")),
            ("loop.detected", "c", note(test, "command", "pytest tests -q", None)),
            # a's second note: a lower count, no repo, the same `also` again; it ends after c's loop started
            ("loop.detected", "a", note(test, "command", "pytest tests", None, also="old-1")),
            ("loop.detected", "a", note(push, "command", "git push", "acme/widgets")),  # another loop, same kind
            ("loop.escalated", "a", stop(push, "command", "git push", "acme/widgets")),
            ("loop.cleared", "a", clear(push, 6)),  # stopped, then passed: escalated and cleared
            ("loop.cleared", "a", clear(test, 2)),
            ("loop.cleared", "a", clear(test, 5)),
            ("loop.detected", "b", note(ci, "ci", "tests-macos on #84", "acme/widgets")),
            ("loop.escalated", "c", stop(ci, "ci", "tests-macos on #84", "acme/widgets")),  # stopped, never passed
        ])
        out = self.loops.report(self.reg, 0)  # days=0: every record, whatever the clock says
        found = out["loops"]
        self.assertEqual([(lp["session"], lp["sig"]) for lp in found],
                         [("a", test), ("b", test), ("c", test), ("a", push), ("b", ci), ("c", ci)])  # oldest first
        by = {(lp["session"], lp["sig"]): lp for lp in found}
        a_test, a_push = by[("a", test)], by[("a", push)]
        self.assertEqual((a_test["notes"], a_test["level"], a_test["count"]), (2, 1, 4))  # the highest count
        self.assertEqual(a_test["repo"], "acme/widgets")  # a later note with no repo doesn't lose it
        self.assertEqual(a_test["also"], ["old-1"])  # named once, however many notes name it
        self.assertEqual((a_test["cleared"], a_test["attempts"]), (True, 5))  # the last clear's attempts
        self.assertEqual((a_push["escalated"], a_push["cleared"], a_push["level"]), (True, True, 2))
        s = out["summary"]
        self.assertEqual((s["loops"], s["sessions"], s["notes"], s["escalated"], s["cleared"], s["open"]),
                         (6, 3, 8, 2, 2, 3))  # c's stopped ci loop is escalated, not open; a's push loop is neither
        self.assertEqual(list(s["by_kind"].items()), [("command", 4), ("ci", 2)])  # most first
        self.assertEqual(list(s["by_repo"].items()), [("acme/widgets", 5), ("unknown", 1)])
        self.assertEqual(s["recurring"], 2)
        rt, rc = out["recurring"]  # most sessions first
        self.assertEqual((rt["sig"], rt["sessions"], rt["repos"], rt["label"]),
                         (test, ["a", "b", "c"], ["acme/widgets"], "pytest tests -q"))  # newest-starting label
        self.assertEqual((rt["first_at"], rt["last_at"]), (a_test["first_at"], a_test["last_at"]))  # a ended last
        self.assertEqual((rt["escalated"], rt["cleared"]), (0, 1))
        self.assertEqual((rc["sig"], rc["sessions"], rc["escalated"], rc["cleared"]), (ci, ["b", "c"], 1, 0))

    def test_a_clear_at_the_last_notes_time_and_reviews_during_the_loop(self):
        self.event("loop.detected", "2026-12-20T10:00:00.000000Z", "a", kind="command", sig="x", level=1, count=3)
        self.event("loop.escalated", "2026-12-20T10:20:00.000000Z", "a", kind="command", sig="x")  # no level
        self.event("loop.cleared", "2026-12-20T10:20:00.000000Z", "a", kind="command", sig="x", attempts=3)
        self.event("loop.detected", "2026-12-20T11:00:00.000000Z", "b", kind="command", sig="y", level=1, count=3)
        self.event("loop.detected", "2026-12-20T11:00:00.000000Z", "c", kind="command", sig="z", level=1, count=3)
        reviews = os.path.join(self.tmp, "reviews.json")
        with open(reviews, "w") as f:
            json.dump({"reviews": [
                {"id": "r1", "session": "a", "at": "2026-12-20T10:10:00.000000Z", "mode": "quick", "findings": []},
                {"id": "r2", "session": "b", "at": "2026-12-20T09:00:00.000000Z", "mode": "quick", "findings": []},
            ]}, f)
        out = self.report(reviews=reviews)
        by = {lp["session"]: lp for lp in out["loops"]}
        self.assertEqual((by["a"]["cleared"], by["a"]["level"]), (True, 2))  # a clear at the same time counts
        self.assertTrue(by["a"]["reviewed_after"])  # reviewed between its first and last note
        self.assertEqual((len(by["b"]["reviews"]), by["b"]["reviewed_after"]), (1, False))  # reviewed before it
        self.assertEqual((by["c"]["reviews"], by["c"]["reviewed_after"]), ([], False))
        self.assertEqual(out["summary"]["reviewed_after"], 1)


class SessionStartTextTest(unittest.TestCase):
    def test_names_loopguards_note_as_a_point_to_offer_a_review(self):
        with open(SESSION_START, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("/architect:review", text)
        self.assertIn("going around the same problem two or three times, or when a loopguard note says you are in "
                      "a loop", text)
        self.assertLess(len(text), 600)  # it is in every session's context
        # the words the session sees from loopguard: its note starts "loopguard:" and says it is a loop
        sys.path.insert(0, LOOPGUARD_DIR)
        try:
            import loopguard as L
        finally:
            sys.path.remove(LOOPGUARD_DIR)
        note = L.note({"kind": "command", "level": 1, "count": 3, "key": "pytest tests/test_calc.py", "err": None,
                       "label": None, "commands": ["pytest tests/test_calc.py"], "loop": "command|x", "tried": {}})
        self.assertTrue(note.startswith("loopguard: this looks like a loop"), note[:80])


if __name__ == "__main__":
    unittest.main()
