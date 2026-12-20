#!/usr/bin/env python3
"""Tests for loopguard.py. Run: python3 test_loopguard.py (standard library and git only).

The transcripts in testdata/ (written by testdata/make_transcripts.py, in Claude Code's own format) are the realistic
cases: a real loop, red-then-green TDD, a flaky test that passes on retry, polling and other expected non-zero
exits, an undone edit made again, and one error from several commands."""
import json, os, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import loopguard as L  # noqa: E402

DATA = os.path.join(HERE, "testdata")
SCRIPT = os.path.join(HERE, "loopguard.py")
HOME = "/home/user"


def alarms(name, warn=3, escalate=5):
    """[(level, kind, count)] the detector gives on a transcript, and the loops it saw cleared."""
    det, out, cleared = L.Detector(warn, escalate), [], []
    for ev in L.transcript_events(os.path.join(DATA, name)):
        s = L.step_of(ev, HOME)
        if s:
            r = det.feed(s)
            if r["alarm"]:
                out.append((r["alarm"]["level"], r["alarm"]["kind"], r["alarm"]["count"]))
            cleared += r["cleared"]
    return out, cleared


def bash(command, cwd="/home/user/proj", fail=None, stdout="", sid="s1", **resp):
    ev = {"session_id": sid, "cwd": cwd, "tool_name": "Bash", "tool_input": {"command": command}}
    if fail is not None:
        ev.update(hook_event_name="PostToolUseFailure", error=fail)
    else:
        ev.update(hook_event_name="PostToolUse", tool_response=dict({"stdout": stdout, "stderr": "",
                                                                    "interrupted": False}, **resp))
    return ev


PYTEST_FAIL = ("Exit code 1\n.F\nFAILED tests/test_calc.py::test_divide - ZeroDivisionError: division by zero\n"
               "1 failed, 1 passed in 0.02s")


class Parsing(unittest.TestCase):
    def key(self, cmd):
        return L.parse_command(cmd, "/home/user/proj", HOME)["key"]

    def test_set_up_trimming_and_flags_dont_make_another_command(self):
        same = ["cd /home/user/proj && python3 -m pytest tests/test_calc.py -x -q 2>&1 | tail -20",
                "python -m pytest tests/test_calc.py",
                "FOO=1 timeout 60 pytest tests/test_calc.py --tb=short | head -50",
                "uv run pytest /home/user/proj/tests/test_calc.py -q > /dev/null"]
        self.assertEqual({self.key(c) for c in same}, {"pytest tests/test_calc.py"})
        self.assertNotEqual(self.key("pytest tests/test_api.py"), self.key("pytest tests/test_calc.py"))

    def test_a_here_documents_body_is_left_out(self):
        self.assertEqual(self.key("cat > /tmp/t.py <<'EOF'\nimport sys\nsys.exit(1)\nEOF\npython3 /tmp/t.py"),
                         "cat && python /tmp/t.py")

    def test_which_exits_are_answers(self):
        def expected(cmd, code):
            return L.expected_exit(L.parse_command(cmd), code)
        self.assertTrue(expected("gh pr checks 41", 8))      # checks still running
        self.assertFalse(expected("gh pr checks 41", 1))     # a check failed
        self.assertTrue(expected("test -f dist/app.js && echo built", 1))
        self.assertTrue(expected("git diff --exit-code src/", 1))
        self.assertTrue(expected("ls build/", 2))
        self.assertFalse(expected("python3 -m pytest tests", 1))
        self.assertFalse(expected("test -f x && pytest", 1))  # pytest may be what failed

    def test_error_signature(self):
        self.assertEqual(L.error_signature(PYTEST_FAIL),
                         "FAILED tests/test_calc.py::test_divide - ZeroDivisionError: division by zero")
        tb = ("Exit code 1\nTraceback (most recent call last):\n  File \"/home/user/proj/app.py\", line 3\n"
              "ModuleNotFoundError: No module named 'yaml'")
        self.assertEqual(L.error_signature(tb), "ModuleNotFoundError: No module named 'yaml'")
        self.assertEqual(L.error_signature("Exit code 1\nAssertionError: assert 3 == 4"),
                         L.error_signature("Exit code 1\nAssertionError: assert 5 == 4"))  # numbers masked
        self.assertIsNone(L.error_signature("Exit code 2\n"))  # nothing but the exit code: no error to compare


class Steps(unittest.TestCase):
    def test_a_failing_test_piped_into_tail_is_a_failure(self):
        # the Bash tool reports the pipeline's last exit code (pipefail is off): this arrives as a success
        s = L.step_of(bash("python3 -m pytest tests/test_calc.py -q | tail -5", stdout=PYTEST_FAIL[12:]), HOME)
        self.assertEqual((s["k"], s["key"]), ("fail", "pytest tests/test_calc.py"))
        self.assertIn("ZeroDivisionError", s["err"])

    def test_a_crash_whose_traceback_line_was_trimmed_is_a_failure(self):
        # seen live on 20 December: Python 3.13's traceback is 4 lines, so `| tail -3` drops "Traceback (...)"
        out = ('  File "<string>", line 1, in <module>\n    import yaml\n'
               "ModuleNotFoundError: No module named 'yaml'\n")
        s = L.step_of(bash("python3 app.py 2>&1 | tail -3", stdout=out), HOME)
        self.assertEqual((s["k"], s["err"]), ("fail", "ModuleNotFoundError: No module named 'yaml'"))
        exc = "requests.exceptions.ConnectionError: HTTPSConnectionPool(host='h', port=443)"
        self.assertEqual(L.step_of(bash("python3 fetch.py | tail -1", stdout=exc), HOME)["k"], "fail")
        for fine in ("ValueError: bad row 3 (skipped)\n12 passed in 0.2s", "Saved ErrorReport.txt",
                     "    raise ValueError: nothing\nall good"):
            self.assertNotEqual((L.step_of(bash("python3 run.py | tail -5", stdout=fine), HOME) or {}).get("k"),
                                "fail", fine)

    def test_a_trimmed_run_that_says_nothing_is_neither_pass_nor_fail(self):
        self.assertIsNone(L.step_of(bash("pytest tests | head -3", stdout="....\n...."), HOME))
        self.assertEqual(L.step_of(bash("pytest tests | tail -1", stdout="12 passed in 1.0s"), HOME)["k"], "pass")

    def test_an_echoed_status(self):
        self.assertEqual(L.step_of(bash("make check; echo \"EXIT=$?\"", stdout="cc: error\nEXIT=2"), HOME)["k"],
                         "fail")
        self.assertEqual(L.step_of(bash("make check; echo \"EXIT=$?\"", stdout="done\nEXIT=0"), HOME)["k"], "pass")
        self.assertIsNone(L.step_of(bash("make check | tail -3; echo $?", stdout="done\n0"), HOME))  # tail's 0

    def test_reading_a_log_is_not_judged_by_what_it_shows(self):
        self.assertIsNone(L.step_of(bash("cat pytest.log | tail -5", stdout="1 failed, 3 passed"), HOME))

    def test_expected_exits_and_interruptions_are_left_out(self):
        self.assertIsNone(L.step_of(bash("gh pr checks 41", fail="Exit code 8\nbuild\tpending"), HOME))
        ev = bash("pytest", fail="Exit code 130")
        ev["is_interrupt"] = True
        self.assertIsNone(L.step_of(ev, HOME))

    def test_edits_and_other_tools(self):
        ev = {"hook_event_name": "PostToolUseFailure", "tool_name": "Edit", "cwd": "/home/user/proj",
              "tool_input": {"file_path": "/home/user/proj/src/a.py", "old_string": "x", "new_string": "y"}}
        self.assertEqual(L.step_of(ev, HOME)["key"], "file:src/a.py")
        ok = dict(ev, hook_event_name="PostToolUse")
        self.assertEqual(L.step_of(ok, HOME)["k"], "edit")
        self.assertIsNone(L.step_of(dict(ev, tool_name="Read"), HOME))
        mcp = {"hook_event_name": "PostToolUseFailure", "tool_name": "mcp__github__get_pull_request",
               "tool_input": {"pullNumber": 3}}
        self.assertEqual(L.step_of(mcp, HOME)["kind"], "tool")

    def test_replay_leaves_out_calls_a_hook_refused(self):
        path = os.path.join(tempfile.mkdtemp(), "t.jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "gh pr create"}}]}}) + "\n")
            f.write(json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                 "content": "PreToolUse:Bash hook error: the description lacks Checks run"}]}}) + "\n")
        self.assertEqual(list(L.transcript_events(path)), [])


class Transcripts(unittest.TestCase):
    """The realistic sessions in testdata/."""

    def test_a_real_loop_gets_a_note_at_3_a_stop_at_5_and_then_clears(self):
        found, cleared = alarms("loop.jsonl")
        self.assertEqual(found, [(1, "command", 3), (2, "command", 5)])
        self.assertEqual([(c["kind"], c["attempts"]) for c in cleared], [("command", 5)])

    def test_red_then_green_gets_nothing(self):
        self.assertEqual(alarms("tdd.jsonl")[0], [])

    def test_a_flaky_test_that_passes_on_retry_gets_nothing(self):
        self.assertEqual(alarms("flaky.jsonl")[0], [])

    def test_polling_and_exits_that_are_answers_get_nothing(self):
        self.assertEqual(alarms("polling.jsonl")[0], [])
        self.assertEqual(alarms("polling.jsonl", warn=2, escalate=3)[0], [])

    def test_an_undone_edit_made_again(self):
        self.assertEqual(alarms("edits.jsonl")[0], [(1, "edit", 3), (2, "edit", 5)])

    def test_the_same_error_from_different_commands(self):
        self.assertEqual(alarms("same_error.jsonl")[0], [(1, "error", 3)])

    def test_the_same_error_far_apart_is_no_loop(self):
        # the same error from different commands, with 40 unrelated passing commands between each: no note; three
        # within the window: a note; and once every earlier one is out of the window, a new streak gets its own note
        err = "ModuleNotFoundError: No module named 'yaml'"

        def run(det, gaps):
            out = []
            for n, gap in enumerate(gaps):
                for j in range(gap):
                    det.feed({"k": "pass", "kind": "command", "key": f"pytest tests/t{j}.py"})
                r = det.feed({"k": "fail", "kind": "command", "key": f"python script{n}.py", "err": err})
                out.append(r["alarm"] and (r["alarm"]["kind"], r["alarm"]["level"], r["alarm"]["count"]))
            return out
        self.assertEqual(run(L.Detector(3, 5), [0, 40, 40]), [None, None, None])
        self.assertEqual(run(L.Detector(3, 5, window=None), [0, 40, 40]), [None, None, ("error", 1, 3)])
        self.assertEqual(run(L.Detector(3, 5), [0, 5, 5, 40, 5, 5]),
                         [None, None, ("error", 1, 3), None, None, ("error", 1, 3)])
        self.assertEqual(run(L.Detector(3, 5), [0, 5, 5, 5, 5]), [None, None, ("error", 1, 3), None, ("error", 2, 5)])

    def test_replay_compares_error_windows_and_lists_the_stops(self):
        res = L.replay([DATA], warns=(3,), escalate=5, home=HOME, windows_at=3)
        self.assertEqual(set(res["windows"]), {"15", "30", "60", "none"})
        self.assertEqual(res["windows"]["30"], {"notes": 3, "error notes": 1, "stops": 2})
        r = subprocess.run([sys.executable, SCRIPT, "replay", DATA, "--stops"], capture_output=True, text=True,
                           timeout=60, env=dict(os.environ, LOOPGUARD_WARN="", LOOPGUARD_ESCALATE=""))
        self.assertIn("- within 30 (current): 3 notes (1 same error), 2 stops (0 same error)", r.stdout)
        self.assertIn("- with no limit: 3 notes", r.stdout)
        stops = r.stdout.split("The stops at warn 3, escalate 5")[1].strip().splitlines()[1:]
        self.assertEqual(sorted(x.split(": ", 1)[1] for x in stops),
                         ["command, 5 times: pytest tests/test_calc.py", "edit, 5 times: settings.py"])

    def test_replay_counts_each_threshold(self):
        res = L.replay([DATA], escalate=5, home=HOME)
        self.assertEqual(res["transcripts"], 6)
        at3 = res["by_warn"][3]
        self.assertEqual(at3["notes"], {"command level 1": 1, "command level 2": 1, "edit level 1": 1,
                                        "edit level 2": 1, "error level 1": 1})
        self.assertEqual(at3["outcome"], {"later": 1, "never passed": 1})
        self.assertGreater(sum(res["by_warn"][2]["notes"].values()), sum(at3["notes"].values()))
        self.assertTrue(all("yaml" not in x["label"] for x in at3["list"]))


    def test_replay_says_how_far_it_has_read(self):
        seen = []
        L.replay([DATA], warns=(3,), home=HOME, progress=lambda n, total: seen.append((n, total)))
        self.assertEqual(seen, [(n, 6) for n in range(6)])

    def test_replay_counts_what_first_notes_would_say_about_other_sessions(self):
        # the same two sessions again a day later in the same project: the loop that got past it is mentioned;
        # the missing module, never got past, stops at once
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for name in ("loop", "same_error", "tdd"):
            with open(os.path.join(DATA, name + ".jsonl")) as f:
                text = f.read()
            shutil.copy(os.path.join(DATA, name + ".jsonl"), tmp)
            with open(os.path.join(tmp, name + "-again.jsonl"), "w") as f:
                f.write(text.replace("2026-12-18T", "2026-12-19T").replace("-test-", "-again-"))
        at3 = L.replay([tmp], warns=(3,), escalate=5, home=HOME)["by_warn"][3]
        self.assertEqual(at3["other_sessions"], {"mention": 1, "stop at once": 1})
        said = sorted((x["transcript"], x["kind"], x["other_session"]) for x in at3["list"] if x.get("other_session"))
        self.assertEqual(said, [("loop-again.jsonl", "command", "mention"),
                                ("same_error-again.jsonl", "error", "stop at once")])
        with open(os.path.join(tmp, "same_error-again.jsonl")) as f:
            text = f.read()
        with open(os.path.join(tmp, "same_error-again.jsonl"), "w") as f:  # 3 weeks later: outside the 14 days
            f.write(text.replace("2026-12-19T", "2027-01-08T"))
        at3 = L.replay([tmp], warns=(3,), escalate=5, home=HOME)["by_warn"][3]
        self.assertEqual(at3["other_sessions"], {"mention": 1, "stop at once": 0})


class Hook(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.proj = os.path.join(self.tmp, "proj")
        os.makedirs(self.proj)
        git(self.proj, "init", "-q")
        git(self.proj, "remote", "add", "origin", "https://github.com/acme/widgets.git")
        self.records = os.path.join(self.tmp, "records.jsonl")
        stub = os.path.join(self.tmp, "agentops.py")
        with open(stub, "w") as f:  # stands in for agentops' `event` command: notes what it was asked to record
            f.write("import json, os, sys\n"
                    "data = json.load(open(sys.argv[sys.argv.index('--data-file') + 1]))\n"
                    f"open({self.records!r}, 'a').write(json.dumps({{'type': sys.argv[2], 'data': data, "
                    "'session': os.environ.get('CLAUDE_CODE_SESSION_ID')}) + '\\n')\n")
        env = {"LOOPGUARD_AGENTOPS": stub, "AGENTOPS_REGISTRY": os.path.join(self.tmp, "none")}
        for k in ("LOOPGUARD_WARN", "LOOPGUARD_ESCALATE", "LOOPGUARD_OFF", "CLAUDE_CODE_REMOTE"):
            env[k] = ""
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        home = mock.patch.object(L, "HOME", os.path.join(self.tmp, "lg"))
        home.start()
        self.addCleanup(home.stop)

    def fail(self, command="python3 -m pytest tests/test_calc.py -q", sid="s1"):
        return L.handle(bash(command, cwd=self.proj, fail=PYTEST_FAIL, sid=sid))

    def recorded(self):
        if not os.path.exists(self.records):
            return []
        with open(self.records) as f:
            return [json.loads(x) for x in f]

    def test_a_note_at_the_3rd_failure_and_a_stop_at_the_5th(self):
        outs = [self.fail() for _ in range(6)]
        self.assertEqual([o is not None for o in outs], [False, False, True, False, True, False])
        note = outs[2]["hookSpecificOutput"]
        self.assertEqual(note["hookEventName"], "PostToolUseFailure")
        for part in ("this looks like a loop", "`pytest tests/test_calc.py` has failed 3 times",
                     "ZeroDivisionError", "Fable 5.2 at High", "/architect:review deep", "ask the user"):
            self.assertIn(part, note["additionalContext"])
        self.assertNotIn("systemMessage", outs[2])
        stop = outs[4]
        self.assertIn("stop retrying", stop["hookSpecificOutput"]["additionalContext"])
        self.assertIn("PushNotification", stop["hookSpecificOutput"]["additionalContext"])
        self.assertIn("`pytest tests/test_calc.py` failed 5 times", stop["systemMessage"])
        self.assertLess(len(stop["systemMessage"]), 200)
        recs = self.recorded()
        self.assertEqual([r["type"] for r in recs], ["loop.detected", "loop.escalated"])
        self.assertEqual(recs[0]["data"]["repo"], "acme/widgets")
        self.assertEqual(recs[0]["data"]["label"], "pytest tests/test_calc.py")
        self.assertEqual(recs[0]["session"], "s1")
        self.assertEqual((recs[0]["data"]["level"], recs[0]["data"]["count"]), (1, 3))
        L.handle(bash("python3 -m pytest tests/test_calc.py", cwd=self.proj, stdout="3 passed"))
        cleared = self.recorded()[-1]
        self.assertEqual((cleared["type"], cleared["data"]["attempts"]), ("loop.cleared", 6))
        self.assertEqual(cleared["data"]["sig"], recs[0]["data"]["sig"])

    def test_a_pass_starts_the_count_again(self):
        for _ in range(2):
            self.assertIsNone(self.fail())
        L.handle(bash("python3 -m pytest tests/test_calc.py", cwd=self.proj, stdout="3 passed"))
        self.assertEqual([self.fail() is not None for _ in range(3)], [False, False, True])

    def test_sessions_are_counted_apart(self):
        self.fail(sid="a")
        self.fail(sid="a")
        self.assertIsNone(self.fail(sid="b"))
        self.assertIsNotNone(self.fail(sid="a"))

    def test_without_agentops_the_session_still_gets_the_note(self):
        os.environ["LOOPGUARD_AGENTOPS"] = os.path.join(self.tmp, "missing.py")
        self.assertIsNotNone([self.fail() for _ in range(3)][-1])
        self.assertEqual(self.recorded(), [])

    def test_a_token_in_the_command_is_not_recorded(self):
        cmd = ('curl -sf -H "Authorization: Bearer ghp_0123456789abcdefABCDEF0123456789abcd" '
               '"https://api.example.com/v1/items?key=s3cr3t" | jq .items')
        outs = [L.handle(bash(cmd, cwd=self.proj, fail="Exit code 22\ncurl: (22) The requested URL returned "
                              "error: 403")) for _ in range(3)]
        self.assertIsNotNone(outs[-1])
        data = json.dumps(self.recorded())
        for secret in ("ghp_", "example.com", "s3cr3t", "Bearer", "403"):
            self.assertNotIn(secret, data)
        self.assertEqual(self.recorded()[0]["data"]["label"], "curl")

    def test_thresholds_from_the_environment(self):
        os.environ.update(LOOPGUARD_WARN="2", LOOPGUARD_ESCALATE="2")
        self.assertEqual(L.thresholds(), (2, 3))
        self.assertEqual([self.fail() is not None for _ in range(3)], [False, True, True])
        os.environ.update(LOOPGUARD_WARN="x", LOOPGUARD_ESCALATE="1")
        self.assertEqual(L.thresholds(), (3, 5))

    def test_off(self):
        os.environ["LOOPGUARD_OFF"] = "1"
        self.assertEqual([self.fail() for _ in range(5)], [None] * 5)

    def test_odd_events_say_nothing(self):
        for ev in ({}, {"session_id": "s"}, {"session_id": "s", "tool_name": "Bash", "tool_input": "ls"},
                   {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": ""}},
                   {"session_id": "s", "tool_name": "Edit", "tool_input": {}},
                   {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "x"},
                    "hook_event_name": "PostToolUse", "tool_response": "a string"}):
            self.assertIsNone(L.handle(ev))

    def test_the_hook_command_never_fails(self):
        env = dict(os.environ, LOOPGUARD_HOME=os.path.join(self.tmp, "lg2"))
        for stdin in ("not json", "[]", "{}", json.dumps({"session_id": 5, "tool_name": None})):
            r = subprocess.run([sys.executable, SCRIPT, "hook"], input=stdin, capture_output=True, text=True,
                               env=env, timeout=30)
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)

    def test_calls_side_by_side_give_one_note_per_level(self):
        # tool calls that run in parallel fire their hooks at the same time: each appends its own line
        env = dict(os.environ, LOOPGUARD_HOME=os.path.join(self.tmp, "lg3"))
        ev = json.dumps(bash("python3 -m pytest tests/test_calc.py", cwd=self.proj, fail=PYTEST_FAIL, sid="par"))
        procs = [subprocess.Popen([sys.executable, SCRIPT, "hook"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, env=env) for _ in range(8)]
        outs = [p.communicate(ev, timeout=60)[0] for p in procs]
        notes = [json.loads(o)["hookSpecificOutput"]["additionalContext"] for o in outs if o.strip()]
        self.assertEqual(sorted(n.split(":")[1].strip()[:10] for n in notes), ["stop retry", "this looks"])
        with open(os.path.join(self.tmp, "lg3", "sessions", "par.jsonl")) as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 8)

    def test_an_undone_edit_made_again_gets_a_note(self):
        def edit(old, new):
            return L.handle({"session_id": "e", "cwd": self.proj, "hook_event_name": "PostToolUse",
                             "tool_name": "Edit", "tool_input": {"file_path": self.proj + "/src/settings.py",
                                                                "old_string": old, "new_string": new}})
        self.assertEqual([edit(*p) for p in [("T = 10", "T = 30"), ("T = 30", "T = 10")] * 2], [None] * 4)
        out = edit("T = 10", "T = 30")
        self.assertIn("an edit to src/settings.py that was undone has now been made 3 times",
                      out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.recorded()[0]["data"]["label"], "settings.py")


def git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True)


class CrossSession(unittest.TestCase):
    """The same loop in another session of the same repo: found in the registry, even when that session pushed
    after this one started (agentops pulls only at session start). Always mentioned in the first note; a stop at
    once only when the other session hit the same error and never got past it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        remote = os.path.join(self.tmp, "registry.git")
        subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
        self.mine, self.other = os.path.join(self.tmp, "mine"), os.path.join(self.tmp, "other")
        subprocess.run(["git", "clone", "-q", remote, self.other], check=True, capture_output=True)
        with open(os.path.join(self.other, "README"), "w") as f:
            f.write("registry\n")
        git(self.other, "add", "-A")
        git(self.other, "commit", "-q", "-m", "start")
        git(self.other, "push", "-q", "origin", "HEAD")
        subprocess.run(["git", "clone", "-q", remote, self.mine], check=True, capture_output=True)  # this session
        self.sig = L.signature({"kind": "command", "key": "pytest tests/test_calc.py"})
        self.err = L.short_hash(L.error_signature(PYTEST_FAIL), 16)
        import datetime as dt
        self.now = dt.datetime.now(dt.timezone.utc)
        self.expected_id = self.push(
            ("loop.detected", 2, "other-session", "acme/widgets", "a"),
            ("loop.detected", 2, "s1", "acme/widgets", "b"),           # this session's own
            ("loop.detected", 2, "other-session", "acme/gadgets", "c"),  # another repo
            ("loop.detected", 24 * 20, "old-session", "acme/widgets", "d"))[0]  # too old

    def push(self, *events, err=None):
        """Records events in the registry from another clone, as a session on another machine would; -> their ids."""
        import datetime as dt
        ids = []
        for etype, hours_ago, session, repo, name in events:
            t = self.now - dt.timedelta(hours=hours_ago)
            eid = t.strftime("%Y%m%dT%H%M%S%f") + "-" + name * 8
            path = os.path.join(self.other, "events", t.strftime("%Y"), t.strftime("%m"), eid + ".json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump({"id": eid, "type": etype, "at": t.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "session": session,
                           "data": {"kind": "command", "level": 1, "count": 3, "sig": self.sig,
                                    "err_sig": self.err if err is None else err,
                                    "label": "pytest tests/test_calc.py", "repo": repo}}, f)
            ids.append(eid)
        git(self.other, "add", "-A")
        git(self.other, "commit", "-q", "-m", "events")
        git(self.other, "push", "-q", "origin", "HEAD")
        return ids

    def hook(self, runs=6, fail=PYTEST_FAIL):
        tmp = tempfile.mkdtemp(dir=self.tmp)
        proj = os.path.join(tmp, "proj")
        os.makedirs(proj)
        git(proj, "init", "-q")
        git(proj, "remote", "add", "origin", "http://local_proxy@127.0.0.1:43123/git/acme/widgets")
        env = {"AGENTOPS_REGISTRY": self.mine, "LOOPGUARD_AGENTOPS": os.path.join(tmp, "none.py"),
               "LOOPGUARD_WARN": "", "LOOPGUARD_ESCALATE": "", "LOOPGUARD_OFF": ""}
        with mock.patch.dict(os.environ, env), mock.patch.object(L, "HOME", os.path.join(tmp, "lg")):
            return [L.handle(bash("python3 -m pytest tests/test_calc.py -q", cwd=proj, fail=fail))
                    for _ in range(runs)]

    def test_finds_another_sessions_loop_pushed_after_this_one_started(self):
        head = git(self.mine, "rev-parse", "HEAD").stdout
        found = L.earlier_loops(self.mine, self.sig, "acme/widgets", "s1")
        self.assertEqual([(f["event"], f["cleared"], f["err_sig"]) for f in found], [(self.expected_id, False, self.err)])
        self.assertEqual(git(self.mine, "rev-parse", "HEAD").stdout, head)  # the clone itself is left as it was
        self.assertFalse(os.path.exists(os.path.join(self.mine, ".git", "FETCH_HEAD")))
        self.assertFalse(os.path.exists(os.path.join(self.mine, "events")))
        self.assertEqual(L.earlier_loops(self.mine, "0" * 16, "acme/widgets", "s1"), [])

    def test_the_same_error_never_got_past_goes_straight_to_the_user(self):
        outs = self.hook()
        self.assertEqual([o is not None for o in outs], [False, False, True, False, False, False])
        text = outs[2]["hookSpecificOutput"]["additionalContext"]
        self.assertIn("stop retrying", text)
        self.assertIn("Another session in this repo hit the same loop on", text)
        self.assertIn("with the same error, and never got past it", text)
        self.assertIn("another session hit it on", outs[2]["systemMessage"])

    def test_one_that_got_past_it_is_only_mentioned(self):
        self.push(("loop.cleared", 1, "other-session", "acme/widgets", "e"))
        outs = self.hook()
        self.assertEqual([o is not None for o in outs], [False, False, True, False, True, False])
        text = outs[2]["hookSpecificOutput"]["additionalContext"]
        self.assertIn("this looks like a loop", text)
        self.assertIn("hit the same loop on", text)
        self.assertIn("and got past it", text)
        self.assertNotIn("systemMessage", outs[2])

    def test_a_different_error_is_only_mentioned(self):
        outs = self.hook(fail="Exit code 1\nFAILED tests/test_calc.py::test_add - AssertionError: assert 3 == 4")
        self.assertEqual([o is not None for o in outs], [False, False, True, False, True, False])
        text = outs[2]["hookSpecificOutput"]["additionalContext"]
        self.assertIn("this looks like a loop", text)
        self.assertIn("with a different error, and hasn't got past it yet", text)

    def test_a_loop_cleared_before_it_came_back_counts_as_not_got_past(self):
        # cleared, then the same loop again in that session, never cleared: stuck
        self.push(("loop.cleared", 3, "other-session", "acme/widgets", "f"))
        self.assertTrue(L.other_session(L.earlier_loops(self.mine, self.sig, "acme/widgets", "s1"), self.err)["stuck"])

    def test_a_stuck_session_is_told_about_before_a_newer_one_that_got_past(self):
        found = [{"at": "2026-12-19T10", "event": "new", "session": "x", "err_sig": "e1", "cleared": True},
                 {"at": "2026-12-18T10", "event": "old", "session": "y", "err_sig": "e1", "cleared": False}]
        self.assertEqual(L.other_session(found, "e1")["event"], "old")
        self.assertEqual(L.other_session(found, "e2")["event"], "new")
        self.assertFalse(L.other_session(found, "")["stuck"])  # no error to compare: never a stop at once
        self.assertIsNone(L.other_session([], "e1"))


class Setup(unittest.TestCase):
    """What loopguard reads from the machine: the agent registry, the way agentops finds it, and the model guide."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_the_registry_on_a_computer_comes_from_agentops_config(self):
        ahome, reg = os.path.join(self.tmp, "agentops"), os.path.join(self.tmp, "registry")
        os.makedirs(ahome)
        os.makedirs(os.path.join(reg, ".git"))
        env = {"AGENTOPS_REGISTRY": "", "AGENTOPS_HOME": ahome, "CLAUDE_CODE_REMOTE": ""}
        with mock.patch.dict(os.environ, env):
            self.assertIsNone(L.registry_path())  # no config: no registry
            with open(os.path.join(ahome, "config.json"), "w") as f:
                json.dump({"registry": reg}, f)
            self.assertEqual(L.registry_path(), reg)
            with open(os.path.join(ahome, "config.json"), "w") as f:
                json.dump({"registry": os.path.join(self.tmp, "gone")}, f)
            self.assertIsNone(L.registry_path())  # a folder that isn't there
            with open(os.path.join(ahome, "config.json"), "w") as f:
                f.write("[1, 2")
            self.assertIsNone(L.registry_path())  # a broken config

    def test_the_registry_in_a_cloud_session(self):
        ahome = os.path.join(self.tmp, "agentops")
        env = {"AGENTOPS_REGISTRY": "", "AGENTOPS_HOME": ahome, "CLAUDE_CODE_REMOTE": "true"}
        checkout = os.path.join(self.tmp, "checkout")
        os.makedirs(os.path.join(checkout, ".git"))
        os.makedirs(os.path.join(ahome, "registry", ".git"))
        with mock.patch.dict(os.environ, env):
            self.assertIsNone(L.registry_path())  # a cloud session with no registry set up is not counted
            with open(os.path.join(ahome, "config.json"), "w") as f:
                json.dump({"registry": checkout}, f)
            self.assertEqual(L.registry_path(), os.path.join(ahome, "registry"))  # agentops' own clone
            shutil.rmtree(os.path.join(ahome, "registry"))
            self.assertEqual(L.registry_path(), checkout)  # before agentops has made its clone
            with mock.patch.dict(os.environ, {"AGENTOPS_REGISTRY": checkout}):
                self.assertEqual(L.registry_path(), checkout)  # AGENTOPS_REGISTRY comes first

    def test_the_newest_installed_agentops_records(self):
        for version in ("0.1.9", "0.1.22"):
            d = os.path.join(self.tmp, ".claude", "plugins", "cache", "olinesn-tools", "agentops", version, "skills",
                             "ops", "scripts")
            os.makedirs(d)
            open(os.path.join(d, "agentops.py"), "w").close()
        real = L.glob.glob
        with mock.patch.dict(os.environ, {"HOME": self.tmp, "USERPROFILE": self.tmp, "LOOPGUARD_AGENTOPS": ""}):
            for order in (False, True):
                with mock.patch.object(L.glob, "glob", lambda pat, order=order: sorted(real(pat), reverse=order)):
                    self.assertIn(os.sep + "0.1.22" + os.sep, L.agentops_script())

    def test_the_model_advice_follows_the_newest_installed_guide(self):
        self.assertEqual(L.model_advice(self.tmp), L.MODEL_ADVICE)  # no architect installed: the copy
        for version, advice in (("0.1.9", "Old advice"), ("0.1.30", "Step up: Opus 6 at Max")):
            d = os.path.join(self.tmp, "olinesn-tools", "architect", version, "skills", "review")
            os.makedirs(d)
            with open(os.path.join(d, "model-guide.md"), "w") as f:
                f.write("| Work | Model | Why |\n|---|---|---|\n"
                        f"| Debugging after two or three failed tries | {advice} | Going around in circles |\n")
        real = L.glob.glob
        for order in (False, True):  # whatever order the folders are listed in
            with mock.patch.object(L.glob, "glob", lambda pat, order=order: sorted(real(pat), reverse=order)):
                self.assertEqual(L.model_advice(self.tmp), "Opus 6 at Max")
        guide = os.path.join(self.tmp, "olinesn-tools", "architect", "0.1.30", "skills", "review", "model-guide.md")
        with open(guide, "w") as f:
            f.write("a guide with no such row\n")
        self.assertEqual(L.model_advice(self.tmp), L.MODEL_ADVICE)
        here = os.path.join(HERE, "..", "..", "architect", "skills", "review", "model-guide.md")
        if os.path.exists(here):  # the copy matches this repo's guide
            with open(here) as f:
                self.assertIn(f"| Step up: {L.MODEL_ADVICE} |", f.read())


class Repo(unittest.TestCase):
    def test_parse_repo(self):
        for url in ("https://github.com/acme/widgets.git", "https://github.com/acme/widgets",
                    "git@github.com:acme/widgets.git", "ssh://git@github.com/acme/widgets.git",
                    "https://x-access-token@github.com/acme/widgets.git\n",
                    # a cloud session's remote: a local proxy to GitHub
                    "http://local_proxy@127.0.0.1:43123/git/acme/widgets",
                    "http://local_proxy@127.0.0.1:43123/git/acme/widgets.git"):
            self.assertEqual(L.parse_repo(url), "acme/widgets", url)
        for url in ("https://gitlab.com/acme/widgets.git", "", "/srv/git/widgets.git",
                    "http://10.0.0.5:8080/git/acme/widgets"):
            self.assertIsNone(L.parse_repo(url), url)


class Masking(unittest.TestCase):
    def test_mask(self):
        s = L.mask("curl /home/someone/x https://h.example/p?q=1 me@example.org token=abc "
                   "AKIAABCDEFGHIJKLMNOP1234567890")
        for gone in ("someone", "h.example", "me@", "abc", "AKIA"):
            self.assertNotIn(gone, s)

    def test_labels(self):
        def lab(kind, key):
            return L.label({"kind": kind, "key": key})
        def cmd(c):
            return L.command_label(L.parse_command(c)["programs"])
        self.assertEqual(cmd("cd x && python3 -m pytest tests/test_calc.py::test_divide -q | tail"),
                         "pytest tests/test_calc.py::test_divide")
        self.assertEqual(cmd("gh pr checks 41"), "gh pr checks")
        self.assertEqual(cmd("python3 -c 'import sys; print(\"tests/test_x.py::t\")' | tail -3"), "python")
        self.assertEqual(cmd("pip install -e . && npm test"), "npm test")
        self.assertEqual(lab("error", "ModuleNotFoundError: No module named 'secret_internal'"),
                         "ModuleNotFoundError")
        self.assertEqual(lab("tool", "file:src/private/thing.py"), "thing.py")


if __name__ == "__main__":
    unittest.main()
