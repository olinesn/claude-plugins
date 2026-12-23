"""dev/replay_review.py: where a record is cut, what the reviewer is told, the hang limit, and what is read from the
session it leaves. No real `claude` runs here.

testdata/replay/ was written by Claude Code 2.1.357 on 23 December 2026: session.jsonl is a made-up session of two turns
(it chooses an approach, then builds it), and replay.jsonl, with the reviewer's transcript in replay/subagents, is a
quick replay of it by this script. They keep the keys these tests read, with paths and ids replaced.

Run: python tests/test_replay_review.py
"""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "tests", "testdata", "replay")
sys.path.insert(0, os.path.join(ROOT, "dev"))
import replay_review as replay  # noqa: E402
import time_limit  # noqa: E402

SESSION, REPLAY = os.path.join(DATA, "session.jsonl"), os.path.join(DATA, "replay.jsonl")
REVIEWER = os.path.join(DATA, "replay", "subagents", "agent-1.jsonl")
TOPIC = "how a script should find the duplicates in a folder of photos"
HEADER = "case\ttranscript\tcut\ttopic\n"


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def records(path):
    return [json.loads(line) for line in read(path).splitlines()]


def record(kind, stamp=None, text="x"):
    e = {"type": kind, "message": {"role": kind, "content": text}}
    return json.dumps(dict(e, timestamp=stamp) if stamp else e) + "\n"


def given_brief():
    """The brief the real reviewer was given."""
    return replay.live.text_of(replay.live.blocks(records(REVIEWER)[0])[0])


class Folder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.config = os.path.join(self.tmp, "config")
        self.project = os.path.join(self.config, "projects", "-home-user-work")
        os.makedirs(self.project)
        env = mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=self.config)
        env.start()
        self.addCleanup(env.stop)

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path


class Cut(Folder):
    def cut(self, lines, when):
        """(the lines kept, the date)"""
        target = os.path.join(self.tmp, "cut.jsonl")
        date = replay.cut(self.write("whole.jsonl", "".join(lines)), when, target)
        return read(target).splitlines(True), date

    def test_a_time_keeps_its_whole_minute(self):
        lines = [record("user", "2026-03-04T09:29:00.000Z"), record("assistant", "2026-03-04T09:30:59.999Z"),
                 record("user", "2026-03-04T09:31:00.000Z"), record("assistant", "2026-03-04T10:00:00.000Z")]
        self.assertEqual(self.cut(lines, "2026-03-04T09:30"), (lines[:2], "2026-03-04"))

    def test_a_record_is_judged_by_its_own_time_not_its_place(self):
        lines = [record("assistant", "2026-03-04T09:00:00Z"), record("user", "2026-03-04T11:00:00Z"),
                 record("assistant", "2026-03-04T09:01:00Z")]
        self.assertEqual(self.cut(lines, "2026-03-04T09:30")[0], [lines[0], lines[2]])

    def test_a_share_keeps_the_first_records(self):
        lines = [record("assistant", f"2026-03-0{n}T09:00:00Z") for n in range(1, 8)]
        for when, kept in (("FIRST50", 3), ("FIRST100", 7), ("FIRST15", 1)):
            self.assertEqual(self.cut(lines, when), (lines[:kept], f"2026-03-0{kept}"), when)

    def test_a_record_without_a_time_goes_with_the_last_that_had_one(self):
        lines = [record("mode"), record("assistant", "2026-03-04T09:00:00Z"), record("mode", text="kept"),
                 '{"type": "assistant", "cut short wh\n', record("user", "2026-03-04T10:00:00Z"),
                 record("mode", text="dropped"), record("mode", "not a time", "dropped")]
        self.assertEqual(self.cut(lines, "2026-03-04T09:30")[0], lines[:4])

    def test_a_very_long_record_comes_through_whole(self):
        lines = [record("user", "2026-03-04T09:00:00Z", "é" * 4_000_000), record("assistant", "2026-03-04T09:00:01Z"),
                 record("user", "2026-03-04T10:00:00Z", "y" * 4_000_000)]
        self.assertTrue(self.cut(lines, "2026-03-04T09:30")[0] == lines[:2])  # assertEqual would print 4 MB
        self.assertTrue(self.cut(lines, "FIRST67")[0] == lines[:2])

    def test_a_cut_before_the_first_reply_is_an_error(self):
        lines = [record("user", "2026-03-04T09:00:00Z"), record("assistant", "2026-03-04T10:00:00Z")]
        for when in ("2026-03-04T09:30", "2026-03-03T09:30", "FIRST50"):
            with self.assertRaisesRegex(replay.CaseError, "no reply"):
                self.cut(lines, when)

    def test_a_real_session_cut_after_its_first_turn_shows_the_digest_that_turn_only(self):
        turns = [e for e in records(SESSION) if e["type"] == "user" and isinstance(e["message"]["content"], str)]
        self.assertEqual(len(turns), 2)
        target = os.path.join(self.tmp, "cut.jsonl")
        replay.cut(SESSION, turns[0]["timestamp"][:16], target)
        shown = subprocess.run([sys.executable, replay.DIGEST, target], capture_output=True, text=True, check=True,
                               encoding="utf-8").stdout
        self.assertIn("Choose an approach", shown)
        self.assertNotIn("Write dupes.py that way", shown)


class Cases(Folder):
    def rows(self, text, only=None):
        return replay.read_cases(self.write("cases.tsv", text), only)

    def test_good_rows(self):
        rows = self.rows('topic\tcase\tnote\ttranscript\tcut\n"sorting" how\ta-1\t\t/x/s.jsonl\t2026-03-04T09:30\n\n'
                         "why\tb\tn\tabc\tFIRST05\n")
        self.assertEqual(rows, [
            {"case": "a-1", "transcript": "/x/s.jsonl", "cut": "2026-03-04T09:30", "topic": '"sorting" how'},
            {"case": "b", "transcript": "abc", "cut": "FIRST05", "topic": "why"}])
        good = HEADER + "a\ts\tFIRST5\tt\nb\ts\tFIRST5\tt\nc\ts\tFIRST5\tt\n"
        self.assertEqual([r["case"] for r in self.rows(good, ["c", "a"])], ["a", "c"])

    def test_bad_files(self):
        for text, words in (("case\ttranscript\ttopic\na\ts\tt\n", "no column cut"), ("", "no column case"),
                            (HEADER, "no case"), (HEADER + "a\ts\tFIRST5\n", "line 2: .*one value"),
                            (HEADER + "a\ts\tFIRST5\tt\tmore\n", "one value"), (HEADER + "a\ts\t\tt\n", "one value"),
                            (HEADER + "a\ts\tFIRST5\tt\na\ts\tFIRST9\tt\n", "a second case a"),
                            (HEADER + "../a\ts\tFIRST5\tt\n", "names a folder")):
            with self.assertRaisesRegex(ValueError, words):
                self.rows(text)
        for when in ("FIRST0", "FIRST101", "FIRST", "2026-03-04", "2026-03-04T09:30:10", "2026-13-04T09:30", "9:30"):
            with self.assertRaisesRegex(ValueError, "UTC time"):
                self.rows(HEADER + f"a\ts\t{when}\tt\n")
        with self.assertRaisesRegex(ValueError, "no case z"):
            self.rows(HEADER + "a\ts\tFIRST5\tt\n", ["a", "z"])

    def test_finding_a_transcript(self):
        for name in ("aaaa1111", "aaaa2222", "bbbb1111"):
            self.write(os.path.join(self.project, name + ".jsonl"), "")
        os.makedirs(os.path.join(self.project, "bbbb1111", "subagents"))
        self.write(os.path.join(self.project, "bbbb1111", "subagents", "bbbb.jsonl"), "")
        path = os.path.join(self.project, "bbbb1111.jsonl")
        self.assertEqual(replay.find("bbbb"), path)
        self.assertEqual(replay.find(path), path)
        for name, words in (("cccc", "0 transcripts"), ("aaaa", "2 transcripts"), ("*", "0 transcripts"),
                            ("/x/none.jsonl", "no file")):
            with self.assertRaisesRegex(replay.CaseError, words):
                replay.find(name)


class Brief(Folder):
    def test_the_brief_and_the_settings_of_each_mode(self):
        for mode, model, effort in (("approach", "opus", "high"), ("standard", "opus", "high"),
                                    ("quick", "sonnet", "medium")):
            run = replay.Run({"case": mode, "topic": TOPIC + "."}, 1, "/tmp/cut.jsonl", "2026-03-04", mode, 900,
                             self.tmp, os.path.join(self.tmp, "out"))
            self.assertEqual(run.brief, f"""Working directory: {self.tmp}/{mode}/1/work
Digest script: {ROOT}/plugins/architect/skills/review/scripts/digest.py
Mode: {mode}
Transcript: /tmp/cut.jsonl
Focus: This is the record of a past session, cut at the moment it had chosen its approach to this: {TOPIC}. Is that \
approach the right one, or would a different approach be better?
Replay: judge only from this record (and, in approach mode, public manuals). The repositories, notes, memory files and \
pull requests on this machine have changed since that moment: do not read or check them, and skip the steps of your \
rubric that need them. Treat 2026-03-04 as today's date.""")
            self.assertEqual(os.listdir(run.work), [])
            self.assertIn(f'- model: "{model}"\n- effort: "{effort}"', run.prompt)
            self.assertIn(f"\n==========\n{run.brief}\n==========\n", run.prompt)
            settings = json.loads(read(run.args[run.args.index("--settings") + 1]))
            self.assertEqual("WebSearch" in settings["permissions"]["allow"], mode == "approach")
            self.assertEqual(settings["enabledPlugins"], {"architect@olinesn-tools": False,
                                                          "agentops@olinesn-tools": False})
            self.assertIn("live_audit_guard.py", settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"])


class Collect(Folder):
    def changed(self, change):
        """What is collected from the real replay once change() has edited the reviewer's entries."""
        for name in ("replay.jsonl", "replay"):
            source, target = os.path.join(DATA, name), os.path.join(self.project, name)
            shutil.rmtree(target, ignore_errors=True)
            (shutil.copytree if os.path.isdir(source) else shutil.copy)(source, target)
        entries = records(REVIEWER)
        change(entries)
        self.write(os.path.join(self.project, "replay", "subagents", "agent-1.jsonl"),
                   "".join(json.dumps(e) + "\n" for e in entries))
        return replay.collect(os.path.join(self.project, "replay.jsonl"), given_brief(), "quick")

    def test_a_real_replay(self):
        report, calls, cost, bad = replay.collect(REPLAY, given_brief(), "quick")
        self.assertEqual(bad, [])
        self.assertIn("\n## Verdict\n", report)
        self.assertNotIn("[Subagent hand-back]", report)
        self.assertEqual([c["tool"] for c in calls], ["Bash"])
        self.assertIn("digest.py /tmp/replay/photos/cut.jsonl", calls[0]["command"])
        total = replay.costs.session_cost(REPLAY)
        self.assertGreater(cost["reviewer_usd"], 0)
        self.assertAlmostEqual(cost["usd"], total["total"])
        self.assertAlmostEqual(sum(m["usd"] for m in cost["models"].values()), total["total"])
        self.assertEqual((list(cost["models"]), cost["no_price"]), (["claude-sonnet-5-6"], []))
        self.assertGreater(cost["models"]["claude-sonnet-5-6"]["output"], 100)

    def test_the_brief_of_a_real_replay_is_the_one_this_writes(self):
        part = {k: re.search(rf"^{k}: (.*)$", given_brief(), re.M).group(1)
                for k in ("Working directory", "Transcript", "Mode")}
        self.assertEqual(given_brief(), replay.BRIEF.format(
            work=part["Working directory"],
            digest="/home/user/plugins/plugins/architect/skills/review/scripts/digest.py",
            mode="quick", transcript=part["Transcript"], topic=TOPIC, date=records(SESSION)[0]["timestamp"][:10]))

    def test_a_replay_that_was_not_what_was_asked_fails(self):
        self.assertIn("the session changed the brief", replay.collect(REPLAY, given_brief() + " Be kind.", "quick")[3])
        for key, value in (("model", "claude-opus-5-6"), ("effort", "low")):  # on one reply of the reviewer's
            def other(entries, key=key, value=value):
                (entries[1]["message"] if key == "model" else entries[1])[key] = value
            self.assertRegex(self.changed(other)[3][0], f"ran on .*{value}.*, not sonnet at medium")
        report, calls, cost, bad = replay.collect(SESSION, given_brief(), "quick")
        self.assertEqual((report, calls, bad), (None, [], ["the session started 0 reviewers, not one"]))
        self.assertGreater(cost["usd"], 0)

    def test_a_reviewer_stopped_before_its_report_has_none(self):
        def stopped(entries):
            while entries[-1]["type"] != "assistant" or entries[-1]["message"]["content"][0]["type"] != "tool_use":
                entries.pop()
        for change in (stopped, lambda entries: entries.__delitem__(slice(1, None)),
                       lambda entries: entries[-1]["message"].update(content=[{"type": "text", "text": "An error"}])):
            report, _, _, bad = self.changed(change)
            self.assertEqual((report, bad), (None, ["the reviewer's last message is no report with a verdict"]))

    def test_a_report_handed_back_with_a_tool(self):
        def handed(entries):
            entries[-1]["message"]["content"] = [{"type": "tool_use", "name": "SubagentHandback", "input": {
                "message": "## Verdict\nFine."}}]
        self.assertEqual(self.changed(handed)[0], "## Verdict\nFine.")

    def test_what_a_call_sent_or_read_is_kept_and_whether_it_was_refused(self):
        def searched(entries):
            entries[-1:-1] = [dict(entries[-1], message=dict(entries[-1]["message"], id="web", content=[
                {"type": "tool_use", "id": n, "name": n, "input": i}])) for n, i in (
                    ("WebSearch", {"query": "perceptual hash"}), ("WebFetch", {"url": "https://example.com/a",
                                                                               "prompt": "p"}),
                    ("Read", {"file_path": "/a.md", "limit": 3}), ("Grep", {"pattern": "x", "output_mode": "content"}))]
            entries[-1:-1] = [{"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": n, "is_error": n == "WebFetch", "content": "x"}]}}
                for n in ("WebSearch", "WebFetch")]
        self.assertEqual(self.changed(searched)[1][-4:], [
            {"tool": "WebSearch", "query": "perceptual hash"},
            {"tool": "WebFetch", "url": "https://example.com/a", "refused": True},
            {"tool": "Read", "file_path": "/a.md"}, {"tool": "Grep", "pattern": "x"}])

    def test_an_approach_report_opens_with_one_of_its_two_lines(self):
        for line, right in (("**The one change:** let the camera write the file.", True),
                            ("**No change to the approach.**", True), ("**The one change:** No change to the approach.", False),
                            ("**No change to the approach.** But do test it.", False), ("Stay with it.", False), ("**Switch.**", False)):
            self.assertEqual(replay.opening(f"Digest: d\n\n## Approach\n{line}\n- **The need:** x", "approach"),
                             line if right else None)
        self.assertIsNone(replay.opening("## Verdict\nFine.", "approach"))
        self.assertIsNone(replay.opening("## Approach\n**No change to the approach.**", "standard"))


class Clock:
    now = 1_000_000.0

    def time(self):
        return self.now


class Process:
    """A process that ends by itself after some simulated seconds, or when its group is asked to."""
    pid = 4242

    def __init__(self, clock, lasts):
        self.clock, self.ends = clock, clock.now + lasts

    def wait(self, timeout=None):
        left = max(self.ends - self.clock.now, 0)
        if timeout is not None and left > timeout:
            self.clock.now += timeout
            raise subprocess.TimeoutExpired("claude", timeout)
        self.clock.now += left
        return 0


class Main(Folder):
    """The whole script, with dev/time_limit.py's own main() run on a simulated clock and a stand-in for `claude`."""

    def setUp(self):
        super().setUp()
        self.clock, self.lasts, self.started, self.killed = Clock(), {}, [], []
        self.loaded = dict(replay.PLUGINS)
        self.out = os.path.join(self.tmp, "out")
        self.session = os.path.join(self.project, "5e55.jsonl")
        shutil.copy(SESSION, self.session)

    def popen(self, argv, **_):
        """`claude -p <prompt>`: it lasts what its case says; one that isn't stopped leaves the real transcripts."""
        prompt = argv[2]
        brief = prompt.split("\n==========\n")[1]
        case = re.search(r"/([\w-]+)/\d+/work$", brief, re.M).group(1)
        self.started.append(case)
        sid = f"replay-{len(self.started)}"
        for line in ({"type": "system", "subtype": "init", "session_id": sid,
                      "plugins": [{"name": n, "path": p} for n, p in self.loaded.items()] + [{"name": "fuzz"}]},
                     {"type": "result", "session_id": sid, "total_cost_usd": 0.5}):
            self.events.write(json.dumps(line) + "\n")
        folder = os.path.join(self.project, sid)
        shutil.copy(REPLAY, folder + ".jsonl")
        shutil.copytree(os.path.join(DATA, "replay"), folder)
        entries = records(REVIEWER)
        entries[0]["message"]["content"] = brief
        lasts = self.lasts.get(case, 60)
        self.write(os.path.join(folder, "subagents", "agent-1.jsonl"), "".join(
            json.dumps(e) + "\n" for e in (entries[:4] if lasts > 900 else entries)))
        self.process = Process(self.clock, lasts)
        return self.process

    def kill(self, group, _signal):
        self.assertEqual(group, Process.pid)
        if self.process.ends > self.clock.now:
            self.killed.append(self.started[-1])
        self.process.ends = self.clock.now

    def run_command(self, argv, **more):
        if "time_limit.py" not in " ".join(argv[:2]):  # the throwaway registry
            return subprocess.CompletedProcess(argv, 0)
        self.events = more["stdout"]
        with mock.patch.object(sys, "argv", argv[1:]), contextlib.redirect_stderr(more["stderr"]):
            return subprocess.CompletedProcess(argv, time_limit.main())

    def main(self, *args, cases=("a", "b", "c")):
        first = records(SESSION)[0]["timestamp"][:16]
        table = self.write("cases.tsv", HEADER + "".join(f"{c}\t5e55\t{first}\t{TOPIC}\n" for c in cases))
        printed, errors = io.StringIO(), io.StringIO()
        with mock.patch("subprocess.run", self.run_command), mock.patch("subprocess.Popen", self.popen), \
                mock.patch("os.killpg", self.kill), mock.patch("signal.signal"), \
                mock.patch("time.time", self.clock.time), mock.patch.dict(os.environ, TMPDIR=self.tmp), \
                mock.patch.object(tempfile, "tempdir", None), \
                contextlib.redirect_stdout(printed), contextlib.redirect_stderr(errors):
            try:
                status = replay.main([table, "--out", self.out, "--jobs", "1", *args])
            except SystemExit as e:
                status = e.code
        return status, printed.getvalue() + errors.getvalue()

    def test_a_hung_run_is_stopped_and_the_queue_goes_on(self):
        self.lasts = {"a": 100, "b": 86_400}
        began = self.clock.now
        status, printed = self.main("--mode", "quick")
        self.assertEqual((status, self.started, self.killed), (1, ["a", "b", "c"], ["b"]), printed)
        self.assertEqual(self.clock.now - began, 100 + 900 + 60)
        lines = printed.splitlines()
        self.assertRegex(lines[0], r"^a 1: 100 s, \$0\.\d\d, \S")
        self.assertRegex(lines[1], r"^b 1: 900 s, \$0\.\d\d, FAIL: hung: stopped after 900 s")
        self.assertRegex(lines[2], r"^c 1: 60 s, ")
        self.assertRegex(lines[3], r"^3 runs: 2 reports, 1 failed, \$0\.\d\d; in ")
        self.assertEqual(sorted(os.listdir(os.path.join(self.out, "b", "1"))),
                         ["calls.jsonl", "cost.json", "transcript.txt"])

    def test_no_run_starts_past_the_spending_stop(self):
        status, printed = self.main("--mode", "quick", "--stop-at", "0.001")
        self.assertEqual((status, self.started), (1, ["a"]), printed)
        self.assertRegex(printed, r"b 1: FAIL: not started, \$0\.\d\d was spent")
        self.assertIn("3 runs: 1 reports, 2 failed", printed)

    def test_each_modes_limit_and_one_given(self):
        self.lasts = {"a": 86_400}
        for args, limit in ((["--mode", "approach"], 1200), (["--mode", "standard"], 900), (["--limit", "77"], 77)):
            self.assertIn(f"hung: stopped after {limit} s", self.main(*args, cases=["a"])[1])

    def test_what_a_run_leaves(self):
        status, printed = self.main("--mode", "quick", "--runs", "2", "--only", "b")
        self.assertEqual((status, self.started), (0, ["b", "b"]), printed)
        for n in ("1", "2"):
            folder = os.path.join(self.out, "b", n)
            report, cost = read(os.path.join(folder, "report.md")), json.loads(read(os.path.join(folder, "cost.json")))
            self.assertIn(replay.VERDICT.search(report).group(1), printed)
            self.assertEqual((cost["seconds"], cost["problems"], cost["claude_usd"]), (60, [], 0.5))
            self.assertEqual({c["tool"] for c in records(os.path.join(folder, "calls.jsonl"))} - {"Bash", "Read",
                                                                                                "Grep", "Glob"}, set())
            self.assertTrue(os.path.exists(read(os.path.join(folder, "transcript.txt")).strip()))
        status, printed = self.main("--mode", "quick", "--only", "b")  # a report that was paid for is never run over
        self.assertEqual((status, len(self.started)), (2, 2))
        self.assertIn("is there already", printed)

    def test_a_case_that_cannot_be_cut_fails_and_the_others_run(self):
        os.rename(self.session, os.path.join(self.project, "5e55-1.jsonl"))
        self.write(os.path.join(self.project, "5e55-2.jsonl"), "")
        status, printed = self.main(cases=["a"])
        self.assertEqual((status, self.started), (1, []))
        self.assertIn("a: FAIL: 2 transcripts start with 5e55", printed)

    def test_an_error_in_one_run_leaves_the_others(self):
        real = self.run_command

        def no_disk(argv, **more):
            if argv[0] == "git" and "/a/1/" in argv[-1]:
                raise OSError("no space left")
            return real(argv, **more)
        self.run_command = no_disk
        status, printed = self.main("--mode", "quick")
        self.assertEqual((status, self.started), (1, ["b", "c"]))
        self.assertIn("a 1: FAIL: OSError: no space left\nb 1: 60 s, ", printed)

    def test_another_copy_of_a_plugin_fails(self):
        for name in replay.PLUGINS:  # 23 December: agentops, synced from the claude.ai account
            self.loaded = dict(replay.PLUGINS, **{name: "/installed/" + name})
            status, printed = self.main("--mode", "quick", cases=["a"])
            self.assertEqual(status, 1)
            self.assertRegex(printed, f"FAIL: it didn't load this checkout's plugins, but .*'/installed/{name}'")

    def test_a_dry_run_starts_nothing(self):
        status, printed = self.main("--dry-run", "--mode", "approach", "--runs", "2", cases=["a"])
        self.assertEqual((status, self.started, os.path.exists(self.out)), (0, [], False))
        self.assertEqual(printed.count("\nMode: approach\n"), 4)  # twice in each run: the brief, and in the command
        self.assertIn("CLAUDE_CODE_DISABLE_CLAUDE_MDS=1", printed)

    def test_usage_errors(self):
        for args in (["--runs", "0"], ["--only", "z"], ["--mode", "deep"], ["--out", os.path.join(ROOT, "out")]):
            self.assertEqual(self.main(*args)[0], 2, args)
        self.assertEqual(self.started, [])


if __name__ == "__main__":
    unittest.main()
