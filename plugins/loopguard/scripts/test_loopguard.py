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
        self.assertEqual(alarms("edits.jsonl")[0], [(1, "edit", 2), (2, "edit", 3)])

    def test_the_same_error_from_different_commands(self):
        self.assertEqual(alarms("same_error.jsonl")[0], [(1, "error", 3)])

    def test_replay_counts_each_threshold(self):
        res = L.replay([DATA], escalate=5, home=HOME)
        self.assertEqual(res["transcripts"], 6)
        at3 = res["by_warn"][3]
        self.assertEqual(at3["notes"], {"command level 1": 1, "command level 2": 1, "edit level 1": 1,
                                        "edit level 2": 1, "error level 1": 1})
        self.assertEqual(at3["outcome"], {"later": 1, "never passed": 1})
        self.assertGreater(sum(res["by_warn"][2]["notes"].values()), sum(at3["notes"].values()))
        self.assertTrue(all("yaml" not in x["label"] for x in at3["list"]))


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
        self.assertEqual([edit("T = 10", "T = 30"), edit("T = 30", "T = 10")], [None, None])
        out = edit("T = 10", "T = 30")
        self.assertIn("an edit to src/settings.py that was undone has now been made 2 times",
                      out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.recorded()[0]["data"]["label"], "settings.py")


def git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True)


class CrossSession(unittest.TestCase):
    """The same loop in another session of the same repo: found in the registry, even when that session pushed
    after this one started (agentops pulls only at session start)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        remote = os.path.join(self.tmp, "registry.git")
        subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
        self.mine, other = os.path.join(self.tmp, "mine"), os.path.join(self.tmp, "other")
        subprocess.run(["git", "clone", "-q", remote, other], check=True, capture_output=True)
        with open(os.path.join(other, "README"), "w") as f:
            f.write("registry\n")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "start")
        git(other, "push", "-q", "origin", "HEAD")
        subprocess.run(["git", "clone", "-q", remote, self.mine], check=True, capture_output=True)  # this session
        self.sig = L.signature({"kind": "command", "key": "pytest tests/test_calc.py"})
        import datetime as dt
        when = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
        old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=20)
        for t, session, repo, name in ((when, "other-session", "acme/widgets", "a"), (when, "s1", "acme/widgets", "b"),
                                       (when, "other-session", "acme/gadgets", "c"),
                                       (old, "old-session", "acme/widgets", "d")):
            eid = t.strftime("%Y%m%dT%H%M%S%f") + "-" + name * 8
            path = os.path.join(other, "events", t.strftime("%Y"), t.strftime("%m"), eid + ".json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump({"id": eid, "type": "loop.detected", "at": t.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                           "session": session, "data": {"kind": "command", "level": 1, "count": 3, "sig": self.sig,
                                                        "label": "pytest tests/test_calc.py", "repo": repo}}, f)
            if name == "a":
                self.expected_id = eid
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "events")
        git(other, "push", "-q", "origin", "HEAD")

    def test_finds_another_sessions_loop_pushed_after_this_one_started(self):
        head = git(self.mine, "rev-parse", "HEAD").stdout
        ev = L.earlier_loop(self.mine, self.sig, "acme/widgets", "s1")
        self.assertEqual(ev["id"], self.expected_id)  # not this session's, not another repo's, not 20 days old
        self.assertEqual(git(self.mine, "rev-parse", "HEAD").stdout, head)  # the clone itself is left as it was
        self.assertFalse(os.path.exists(os.path.join(self.mine, ".git", "FETCH_HEAD")))
        self.assertFalse(os.path.exists(os.path.join(self.mine, "events")))
        self.assertIsNone(L.earlier_loop(self.mine, "0" * 16, "acme/widgets", "s1"))

    def test_the_hook_goes_straight_to_the_user(self):
        tmp = tempfile.mkdtemp(dir=self.tmp)
        proj = os.path.join(tmp, "proj")
        os.makedirs(proj)
        git(proj, "init", "-q")
        git(proj, "remote", "add", "origin", "http://local_proxy@127.0.0.1:43123/git/acme/widgets")
        env = {"AGENTOPS_REGISTRY": self.mine, "LOOPGUARD_AGENTOPS": os.path.join(tmp, "none.py"),
               "LOOPGUARD_WARN": "", "LOOPGUARD_ESCALATE": "", "LOOPGUARD_OFF": ""}
        with mock.patch.dict(os.environ, env), mock.patch.object(L, "HOME", os.path.join(tmp, "lg")):
            outs = [L.handle(bash("python3 -m pytest tests/test_calc.py -q", cwd=proj, fail=PYTEST_FAIL))
                    for _ in range(6)]
        self.assertEqual([o is not None for o in outs], [False, False, True, False, False, False])
        self.assertIn("Another session in this repo hit the same loop on",
                      outs[2]["hookSpecificOutput"]["additionalContext"])
        self.assertIn("stop retrying", outs[2]["hookSpecificOutput"]["additionalContext"])
        self.assertIn("another session hit the same loop", outs[2]["systemMessage"])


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
