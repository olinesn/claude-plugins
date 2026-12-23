#!/usr/bin/env python3
"""Tests for loopguard.py. Run: python3 test_loopguard.py (standard library and git only).

The transcripts in testdata/ (written by testdata/make_transcripts.py, in Claude Code's own format) are the realistic
cases: a real loop, red-then-green TDD, a flaky test that passes on retry, polling and other expected non-zero
exits, an undone edit made again, and one error from several commands."""
import json, os, re, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import loopguard as L  # noqa: E402

DATA = os.path.join(HERE, "testdata")
# the first six transcripts, which the replay tests count; the four kinds from 21 December are tested on their own
FIRST_SIX = [os.path.join(DATA, n + ".jsonl") for n in ("loop", "tdd", "flaky", "polling", "edits", "same_error")]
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


def fix(n, cwd="/home/user/proj", sid="s1"):
    """A fix attempt between test runs: the n-th edit of src/calc.py, each one different."""
    return {"session_id": sid, "cwd": cwd, "hook_event_name": "PostToolUse", "tool_name": "Edit",
            "tool_input": {"file_path": cwd + "/src/calc.py", "old_string": f"try {n}", "new_string": f"try {n + 1}"}}


PUSH_FAIL = ("Exit code 1\nremote: fatal error in commit_refs_rules\nTo https://github.com/acme/widgets.git\n"
             " ! [remote rejected] fix -> fix (failure)\nerror: failed to push some refs to "
             "'https://github.com/acme/widgets.git'")
PYTEST_FAIL = ("Exit code 1\n.F\nFAILED tests/test_calc.py::test_divide - ZeroDivisionError: division by zero\n"
               "1 failed, 1 passed in 0.02s")


class FindAgentops(unittest.TestCase):
    """L finds agentops.py installed, or synced from the claude.ai account."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)
        env = {k: v for k, v in os.environ.items() if k not in ("LOOPGUARD_AGENTOPS", "CLAUDE_CONFIG_DIR")}
        patch = mock.patch.dict(os.environ, dict(env, HOME=self.home, USERPROFILE=self.home), clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def copy(self, version, *folder):
        top = os.path.join(self.home, ".claude", "plugins", *folder)
        os.makedirs(os.path.join(top, ".claude-plugin"))
        os.makedirs(os.path.join(top, "skills", "ops", "scripts"))
        with open(os.path.join(top, ".claude-plugin", "plugin.json"), "w") as f:
            json.dump({"name": "agentops", "version": version}, f)
        script = os.path.join(top, "skills", "ops", "scripts", "agentops.py")
        open(script, "w").close()
        return script

    def test_a_synced_copy_is_found_and_the_newest_wins(self):
        self.assertIsNone(L.agentops_script())
        self.copy("0.1.9", "synced", "b1", "agentops")
        newer = self.copy("0.1.30", "synced", "b1", "agentops~g2")
        self.assertEqual(L.agentops_script(), newer)

    def test_an_installed_copy_takes_its_place(self):
        self.copy("0.1.30", "synced", "b1", "agentops")
        installed = self.copy("0.1.2", "cache", "tools", "agentops", "0.1.2")
        self.assertEqual(L.agentops_script(), installed)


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

    # each test runner's failure output that FAIL_MARKS knows: every one must also count as a test failure
    RUNNERS = {
        "pytest": "FAILED tests/test_a.py::test_b - AssertionError\nERROR tests/test_c.py::test_d - ImportError\n"
                  "1 failed, 3 passed, 1 error in 0.2s",
        "pytest's bar": "=========== 1 failed, 3 passed in 0.21s ===========",
        "unittest": "FAIL: test_parse (tests.test_io.ParseTest)\n----\nFAILED (failures=2)",
        "jest": "FAIL src/parse.test.js\n  ● parse › reads a date\nTests:       1 failed, 4 passed, 5 total",
        "vitest": " Test Files  1 failed | 2 passed (3)\n      Tests  1 failed | 9 passed (10)",
        "go": "--- FAIL: TestParse (0.00s)\nFAIL\nFAIL\texample.com/parse\t0.004s",
        "cargo": "test parse::reads_a_date ... FAILED\n\ntest result: FAILED. 3 passed; 1 failed; 0 ignored",
        "mocha": "  3 passing (12ms)\n  1 failing\n\n  1) parse reads a date:",
    }

    def test_test_failures_are_marked(self):
        for runner, out in self.RUNNERS.items():
            s = L.step_of(bash("npm test 2>&1 | tail -8", stdout=out), HOME)
            self.assertEqual((s["k"], s["test"]), ("fail", True), runner)
            s = L.step_of(bash("npm test", fail="Exit code 1\n" + out), HOME)
            self.assertEqual((s["k"], s["test"]), ("fail", True), runner)
        for out in ("error: could not compile `parse`", "Traceback (most recent call last):\nValueError: x",
                    "fatal: not a git repository"):
            self.assertFalse(L.step_of(bash("make 2>&1 | tail -3", stdout=out), HOME)["test"], out)
        self.assertFalse(L.step_of(bash("make", fail="Exit code 2\nmake: *** [all] Error 1"), HOME)["test"])

    def test_every_test_runner_failure_mark_counts_as_a_test_failure(self):
        # FAIL_MARKS's test-runner lines (up to the Python crash line) and TEST_FAIL must not drift apart
        marks = L.FAIL_MARKS.pattern.split("|^Traceback")[0]
        samples = "\n".join(self.RUNNERS.values()).splitlines()
        for line in samples:
            if re.search(marks, line, re.M):
                self.assertTrue(L.TEST_FAIL.search(line), line)
        for alt in re.split(r"\|(?![^()]*\))", marks):
            self.assertTrue(any(re.search(alt, x) for x in samples), "no sample for FAIL_MARKS's " + alt)

    def test_which_commands_change_the_project(self):
        cwd = "/home/user/proj"
        for cmd in ("sed -i '' 's/a/b/' src/a.py", "perl -pi -e 's/a/b/' x.py", "echo x > src/a.py",
                    "cat >> notes.txt <<'EOF'\nmore\nEOF", "git stash", "git -C . checkout -- src/a.py",
                    "python3 - <<'EOF'\np = 'src/a.py'\nopen(p, 'w').write('x')\nEOF",
                    "python3 -c \"from pathlib import Path; Path('a').write_text('x')\"", "mv a.py b.py",
                    "printf x | tee src/out.py", "D=/home/user/proj/src; echo x > $D/a.py"):
            self.assertTrue(L.writes_project(cmd, cwd, HOME), cmd)
        for cmd in ("python3 -m pytest -q 2>&1 | tail -5", "pytest > /tmp/run.log 2>&1", "make > build.log",
                    "echo hi >/dev/null", "SP=/private/tmp/x; pytest > $SP/out.txt", "cp a.py /tmp/a.py",
                    "python3 -c 'print(1 > 0)'", "git commit -qam fix", "git status", "cut -c1-80 /tmp/log",
                    "echo x > ~/notes/side.md"):
            self.assertFalse(L.writes_project(cmd, cwd, HOME), cmd)
        self.assertTrue(L.step_of(bash("sed -i 's/a/b/' a.py && pytest", fail=PYTEST_FAIL), HOME)["writes"])

    def test_an_edit_refused_before_it_ran_is_no_step(self):
        ev = {"hook_event_name": "PostToolUseFailure", "tool_name": "Edit", "cwd": "/home/user/proj",
              "tool_input": {"file_path": "/home/user/proj/src/a.py", "old_string": "x", "new_string": "y"}}
        for refusal in ("File has not been read yet. Read it first before writing to it.",
                        "File has been modified since read, either by the user or by a linter. Read it again "
                        "before attempting to write it."):
            self.assertIsNone(L.step_of(dict(ev, error=f"<tool_use_error>{refusal}</tool_use_error>"), HOME))
        s = L.step_of(dict(ev, error="<tool_use_error>String to replace not found in file.</tool_use_error>"), HOME)
        self.assertEqual((s["k"], s["why"]), ("fail", "String to replace not found in file."))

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


class CI(unittest.TestCase):
    """Reading `gh pr checks`: which checks failed, in which run of which pull request."""

    def test_rows_as_gh_itself_prints_them(self):
        # written by gh itself (`gh pr checks 69 --repo olinesn/claude-plugins`, 21 December): tests-macos found no
        # runner, so it was cancelled at 15 minutes; the table says fail, --json says cancel
        with open(os.path.join(DATA, "gh_pr_checks_69.txt"), encoding="utf-8") as f:
            rows = L.check_rows(f.read())
        self.assertEqual([(r["name"], r["state"]) for r in rows],
                         [("tests-macos", "fail"), ("ruff", "pass"), ("tests", "pass"), ("tests-windows", "pass")])
        self.assertEqual({(r["repo"], r["run"]) for r in rows}, {("olinesn/claude-plugins", 50074897465)})
        self.assertEqual(rows[0]["job"], 154391125748)
        with open(os.path.join(DATA, "gh_pr_checks_69.json"), encoding="utf-8") as f:
            js = L.check_rows(f.read())
        self.assertEqual([(r["name"], r["state"], r["job"]) for r in js],
                         [("tests-macos", "cancel", 154391125748), ("ruff", "pass", 154391128702),
                          ("tests", "pass", 154391129929), ("tests-windows", "pass", 154391129776)])

    def test_which_pull_request_a_command_looks_at(self):
        def prs(cmd):
            return [(x["pr"], x["repo"]) for x in L.checked_prs(L.parse_command(cmd)["programs"])]
        self.assertEqual(prs("gh pr checks 84"), [("84", None)])
        self.assertEqual(prs("sleep 20; gh pr checks 82 --repo acme/widgets --watch --interval 60 2>&1 | tail -15"),
                         [("82", "acme/widgets")])
        self.assertEqual(prs("gh pr checks -R acme/widgets --interval 30 --watch"), [("current", "acme/widgets")])
        self.assertEqual(prs("gh pr checks https://github.com/acme/widgets/pull/7"), [("7", "acme/widgets")])
        self.assertEqual(prs("gh pr checks --json name,state -q '.[]' 12"), [("12", None)])
        self.assertEqual(prs("gh pr view 9 --json body"), [])
        self.assertEqual(prs('for n in 508 509; do gh pr checks $n --repo acme/widgets; done'), [(None, "acme/widgets")])

    def test_one_check_failing_on_several_pull_requests_in_one_command_is_no_loop(self):
        # seen on 29 November: `for n in 508 509 510; do gh pr checks $n ...` showed Python 3.9 failing on each
        det = L.Detector(3, 5)
        for runs in ((1, 2, 3), (4, 5, 6), (7, 8, 9)):
            text = "".join(f"py39\tfail\t1m\thttps://github.com/acme/widgets/actions/runs/{r}/job/{r}0\t\n" for r in runs)
            a = det.feed(L.step_of(bash("for n in 508 509 510; do gh pr checks $n; done", stdout=text), HOME))["alarm"]
            self.assertIsNone(a)

    def test_gh_pr_checks_is_judged_by_its_checks_not_its_exit_code(self):
        fail_rows = "tests\tfail\t1m\thttps://github.com/acme/widgets/actions/runs/5/job/50\t\n"
        for ev in (bash("gh pr checks 84", fail="Exit code 1\n" + fail_rows),
                   bash("gh pr checks 84 2>&1 | tail -3", stdout=fail_rows),       # piped into a trimmer: exit 0
                   bash("gh pr checks 84", fail="Exit code 8\n" + fail_rows)):     # one failed, others still running
            s = L.step_of(ev, HOME)
            self.assertEqual((s["k"], s["ci"]["pr"], [r["state"] for r in s["ci"]["checks"]]), ("ci", "84", ["fail"]))
        # still running, no rows to read: an answer, as before
        self.assertIsNone(L.step_of(bash("gh pr checks 84", fail="Exit code 8\n"), HOME))
        # rows read from a file: no pull request named, so the file names it, if a `gh pr checks` wrote it
        s = L.step_of(bash("cat /tmp/pr84.out | grep -v hint", stdout=fail_rows), HOME)
        self.assertEqual((s["k"], s["ci"].get("pr")), ("ci", None))
        self.assertIn("/tmp/pr84.out", s["ci"]["reads"])
        w = L.step_of(bash("gh pr checks 84 --watch > /tmp/pr84.out 2>&1; echo done", stdout="done"), HOME)
        self.assertEqual((w["k"], w["ci"]["writes_to"], w["ci"]["pr"]), ("pass", ["/tmp/pr84.out"], "84"))

    def test_the_jobs_github_found_no_runner_for(self):
        out = "failure: The job was not acquired by Runner of type hosted even after multiple attempts"
        s = L.step_of(bash("gh api repos/acme/widgets/check-runs/50/annotations --jq '.[].message'", stdout=out), HOME)
        self.assertEqual(s["ci"]["no_runner"], [50])
        # a memory file or a PR description that quotes the annotation names no job: nothing marked
        self.assertIsNone(L.step_of(bash("cat notes/macos-ci.md", stdout=out), HOME).get("ci"))

    def feed(self, det, *rows, cmd="gh pr checks 84", fail=True):
        text = "".join(f"{name}\t{state}\t1m\thttps://github.com/acme/widgets/actions/runs/{run}/job/{job}\t\n"
                       for name, state, run, job in rows)
        ev = bash(cmd, fail="Exit code 1\n" + text) if fail else bash(cmd, stdout=text)
        return det.feed(L.step_of(ev, HOME))

    def test_a_run_counts_once_however_often_it_is_looked_at_or_rerun(self):
        det = L.Detector(3, 5)
        for job in (10, 10, 10, 11, 12):  # the same run: looked at again, then rerun twice (new jobs)
            self.assertIsNone(self.feed(det, ("tests", "fail", 1, job))["alarm"])
        self.assertIsNone(self.feed(det, ("tests", "fail", 2, 20))["alarm"])
        a = self.feed(det, ("tests", "fail", 3, 30))["alarm"]
        self.assertEqual((a["kind"], a["level"], a["count"], a["label"]), ("ci", 1, 3, "tests on #84"))

    def test_a_run_github_found_no_runner_for_is_no_failure(self):
        det = L.Detector(3, 5)
        self.feed(det, ("tests-macos", "fail", 1, 10))
        self.feed(det, ("tests-macos", "fail", 2, 20))
        det.feed(L.step_of(bash("gh api repos/acme/widgets/check-runs/20/annotations",
                                stdout="The job was not acquired by Runner of type hosted"), HOME))
        self.assertIsNone(self.feed(det, ("tests-macos", "fail", 3, 30))["alarm"])  # 2 that count, not 3
        self.assertEqual(self.feed(det, ("tests-macos", "fail", 4, 40))["alarm"]["count"], 3)

    def test_checks_that_fail_together_get_one_note(self):
        det = L.Detector(3, 5)
        for run in (1, 2):
            self.feed(det, ("lint", "fail", run, run * 10), ("tests", "fail", run, run * 10 + 1))
        a = self.feed(det, ("lint", "fail", 3, 30), ("tests", "fail", 3, 31))["alarm"]
        self.assertEqual(a["commands"], ["acme/widgets#84 lint", "acme/widgets#84 tests"])
        self.assertIn("`lint`, `tests` have each failed on 3 runs of pull request #84", L.note(a))

    def test_a_pass_in_a_newer_run_ends_it_and_an_older_one_doesnt(self):
        det = L.Detector(3, 5)
        for run in (1, 2, 3):
            self.feed(det, ("tests", "fail", run, run * 10))
        self.assertEqual(self.feed(det, ("tests", "pass", 2, 99), fail=False)["cleared"], [])  # an old file read again
        cleared = self.feed(det, ("tests", "pass", 4, 40), fail=False)["cleared"]
        self.assertEqual([(c["kind"], c["attempts"], c["label"]) for c in cleared], [("ci", 3, "tests on #84")])

    def test_a_background_watch_read_from_its_file_counts_for_its_pull_request(self):
        det = L.Detector(3, 5)
        start = bash("gh pr checks 84 --watch 2>&1 | tail -8",
                     stdout="Command running in background with ID: bw1. Output is being written to: "
                            "/tmp/claude-501/p/s/tasks/bw1.output.")
        det.feed(L.step_of(start, HOME))
        for run in (1, 2, 3):
            r = self.feed(det, ("tests", "fail", run, run * 10), cmd="cat /tmp/claude-501/p/s/tasks/bw1.output",
                          fail=False)
        self.assertEqual((r["alarm"]["key"], r["alarm"]["count"]), ("acme/widgets#84 tests", 3))
        other = L.Detector(3, 5)  # the same reads with no watch started: which pull request is unknown, so no loop
        for run in (1, 2, 3):
            r = self.feed(other, ("tests", "fail", run, run * 10), cmd="cat /tmp/x.output", fail=False)
        self.assertIsNone(r["alarm"])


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

    # The four kinds the replay over the owner's sessions stopped on, on 21 December: only the outage was stuck
    def test_edits_refused_because_the_file_wasnt_read_are_no_loop(self):
        self.assertEqual(alarms("refused.jsonl")[0], [])

    def test_known_test_failures_run_again_to_compare_get_a_note_but_no_stop(self):
        self.assertEqual(alarms("known_fail.jsonl")[0], [(1, "command", 3)])

    def test_new_tests_failing_somewhere_new_each_run_get_a_note_but_no_stop(self):
        self.assertEqual(alarms("progress.jsonl")[0], [(1, "command", 3)])

    def test_a_push_refused_every_time_still_stops(self):
        self.assertEqual(alarms("outage.jsonl")[0], [(1, "error", 3), (2, "error", 5)])

    # The two kinds 0.2.0 adds
    def test_a_check_failing_push_after_push_gets_a_note_at_3_a_stop_at_5_and_then_clears(self):
        found, cleared = alarms("ci_loop.jsonl")
        self.assertEqual(found, [(1, "ci", 3), (2, "ci", 5)])
        self.assertEqual([(c["kind"], c["attempts"]) for c in cleared], [("ci", 5)])

    def test_no_runner_other_pull_requests_and_running_checks_are_no_loop(self):
        self.assertEqual(alarms("ci_fine.jsonl")[0], [])
        self.assertEqual(alarms("ci_fine.jsonl", warn=2, escalate=3)[0], [])

    def test_a_stop_hook_blocking_with_the_same_message_gets_a_note_at_3_a_stop_at_5(self):
        self.assertEqual(alarms("stop_loop.jsonl")[0], [(1, "stop", 3), (2, "stop", 5)])

    def test_a_stop_hook_that_lets_the_turn_end_or_changes_its_message_is_no_loop(self):
        self.assertEqual(alarms("stop_fine.jsonl")[0], [])

    def test_turn_ends_as_claude_code_itself_records_them(self):
        # written by Claude Code 2.1.346 in a live session (dev/live-loopguard.sh --kinds, 21 December): a stand-in
        # Stop hook blocked 5 turn ends; loopguard's own notes, at the 4th and 6th, are in hookAdditionalContext,
        # not hookErrors, so they are never counted as blocks. The 6th is not blocked: the loop ended there
        found, cleared = alarms("live_stop_text.jsonl")
        self.assertEqual(found, [(1, "stop", 3), (2, "stop", 5)])
        self.assertEqual([(c["kind"], c["attempts"]) for c in cleared], [("stop", 5)])
        with open(os.path.join(DATA, "live_stop_text.jsonl"), encoding="utf-8") as f:
            ends = list(L.stop_events(f))
        self.assertEqual([len(e["blocks"]) for e in ends], [1, 1, 1, 1, 1, 0, 0])
        self.assertTrue(json.loads(open(os.path.join(DATA, "live_stop_text.jsonl")).readlines()[3])
                        ["hookAdditionalContext"][0].startswith("loopguard: this looks like a loop"))

    def test_the_stop_comes_once_a_new_failure_repeats(self):
        # A, A, A, B (new: held), B (seen before: the stop)
        det, got = L.Detector(3, 5), []
        for err in "AAABBB":
            a = det.feed({"k": "fail", "kind": "command", "key": "make check", "err": err, "writes": True})["alarm"]
            got.append(a and a["level"])
        self.assertEqual(got, [None, None, 1, None, 2, None])

    def test_a_test_run_again_after_a_fix_counts_toward_the_stop(self):
        def run(det, fix):
            if fix:
                det.feed({"k": "edit", "kind": "edit", "key": "file:src/a.py", "file": "src/a.py",
                          "pairs": [[fix, fix + "x"]]})
            return det.feed({"k": "fail", "kind": "command", "key": "pytest", "err": "FAILED t.py::a", "test": True})
        det = L.Detector(3, 5)
        self.assertEqual([(run(det, str(n) if n else None)["alarm"] or {}).get("level") for n in range(5)],
                         [None, None, 1, None, 2])
        det = L.Detector(3, 5)  # the 5th with nothing changed since the 4th: held at the note
        self.assertEqual([(run(det, str(n) if n < 4 else None)["alarm"] or {}).get("level") for n in range(5)],
                         [None, None, 1, None, None])
        det = L.Detector(3, 5)  # a file outside the project doesn't count as a fix
        det.feed({"k": "fail", "kind": "command", "key": "pytest", "err": "FAILED t.py::a", "test": True})
        for _ in range(4):
            det.feed({"k": "edit", "kind": "edit", "key": "file:~/notes.md", "file": "~/notes.md", "pairs": []})
            a = det.feed({"k": "fail", "kind": "command", "key": "pytest", "err": "FAILED t.py::a", "test": True})
        self.assertIsNone(a["alarm"])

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

    def test_turn_ends_dont_count_toward_the_window(self):
        # the window is 30 tool calls; turn ends between them (each a step since 0.2.0) don't push errors apart.
        # The replay of 0.2.0's first version lost 2 notes to them
        err = "fatal: Needed a single revision"
        det, got = L.Detector(3, 5), []
        for n in range(3):
            for j in range(12):
                det.feed({"k": "pass", "kind": "command", "key": f"git status {j}"})
                det.feed({"k": "stop", "kind": "stop", "blocks": [], "src": f"end-{n}-{j}"})
            a = det.feed({"k": "fail", "kind": "command", "key": f"git rev-parse x{n}", "err": err})["alarm"]
            got.append(a and (a["kind"], a["count"]))
        self.assertEqual(got, [None, None, ("error", 3)])

    def test_replay_compares_error_windows_and_lists_the_stops(self):
        res = L.replay(FIRST_SIX, warns=(3,), escalate=5, home=HOME, windows_at=3)
        self.assertEqual(set(res["windows"]), {"15", "30", "60", "none"})
        self.assertEqual(res["windows"]["30"], {"notes": 3, "error notes": 1, "stops": 2})
        r = subprocess.run([sys.executable, SCRIPT, "replay", *FIRST_SIX, "--stops"], capture_output=True, text=True,
                           timeout=60, env=dict(os.environ, LOOPGUARD_WARN="", LOOPGUARD_ESCALATE=""))
        self.assertIn("- within 30 (current): 3 notes (1 same error), 2 stops (0 same error)", r.stdout)
        self.assertIn("- with no limit: 3 notes", r.stdout)
        stops = r.stdout.split("The stops at warn 3, escalate 5")[1].strip().splitlines()[1:]
        self.assertEqual(sorted(x.split(": ", 1)[1] for x in stops),
                         ["command, 5 times: pytest tests/test_calc.py", "edit, 5 times: settings.py"])

    def test_replay_counts_each_threshold(self):
        res = L.replay(FIRST_SIX, escalate=5, home=HOME)
        self.assertEqual(res["transcripts"], 6)
        at3 = res["by_warn"][3]
        self.assertEqual(at3["notes"], {"command level 1": 1, "command level 2": 1, "edit level 1": 1,
                                        "edit level 2": 1, "error level 1": 1})
        self.assertEqual(at3["outcome"], {"later": 1, "never passed": 1})
        self.assertGreater(sum(res["by_warn"][2]["notes"].values()), sum(at3["notes"].values()))
        self.assertTrue(all("yaml" not in x["label"] for x in at3["list"]))


    def test_replay_says_how_far_it_has_read(self):
        seen = []
        L.replay(FIRST_SIX, warns=(3,), home=HOME, progress=lambda n, total: seen.append((n, total)))
        self.assertEqual(seen, [(n, 6) for n in range(6)])

    def test_replay_compares_two_versions_and_shows_what_happened_around_each_change(self):
        # an "old" copy without 0.1.1's rules: every refused edit counts, and no stop is held at the note
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(SCRIPT, encoding="utf-8") as f:
            src = f.read()
        for a, b in (('REFUSED_EDIT = re.compile(r"', 'REFUSED_EDIT = re.compile(r"(?!)'),
                     ('return min(level, 1) if held and n >= self.warn else level', 'return level')):
            self.assertIn(a, src)
            src = src.replace(a, b)
        old = os.path.join(tmp, "old.py")
        with open(old, "w", encoding="utf-8") as f:
            f.write(src)
        names = ("refused", "known_fail", "progress", "outage", "loop", "tdd")
        paths = [os.path.join(DATA, n + ".jsonl") for n in names]
        self.assertEqual(L.compare(paths, SCRIPT, 3, 5, home=HOME)["changed"], [])  # the same rules: no change
        res = L.compare(paths, old, 3, 5, home=HOME, with_context=True)
        self.assertEqual(res["old"], {"notes": 5, "stops": 5})
        self.assertEqual(res["new"], {"notes": 4, "stops": 2})
        got = sorted((x["transcript"].rsplit(os.sep, 1)[1], x["only"], x["level"], x["kind"]) for x in res["changed"])
        self.assertEqual(got, [("known_fail.jsonl", "old", 2, "command"), ("progress.jsonl", "old", 2, "command"),
                               ("refused.jsonl", "old", 1, "tool"), ("refused.jsonl", "old", 2, "tool")])
        ctx = next(x["context"] for x in res["changed"] if x["transcript"].endswith("known_fail.jsonl"))
        self.assertTrue(ctx[0].startswith("  The session's first request: "))
        self.assertEqual(sum(line.lstrip().startswith(">>") for line in ctx), 1)
        self.assertTrue(any(line.lstrip().startswith("SAID: ") for line in ctx), ctx)
        r = subprocess.run([sys.executable, SCRIPT, "replay", *paths, "--compare", old, "--context"],
                           capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, LOOPGUARD_WARN="", LOOPGUARD_ESCALATE=""))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Only the old rules give 4 (3 stops); only the new give 0 (0 stops).", r.stdout)
        self.assertEqual(r.stdout.count("=== Only the old rules give a stop: "), 3)
        self.assertIn("(changes the project)", r.stdout)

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

    def failing(self, command="python3 -m pytest tests/test_calc.py -q", sid="s1"):
        # not `fail`: that name is unittest's own, which every failed assertion calls; a helper with that name made
        # this class's failed assertions pass without a word
        return L.handle(bash(command, cwd=self.proj, fail=PUSH_FAIL if "git push" in command else PYTEST_FAIL,
                             sid=sid))

    def recorded(self):
        if not os.path.exists(self.records):
            return []
        with open(self.records) as f:
            return [json.loads(x) for x in f]

    def test_a_note_at_the_3rd_failure_and_a_stop_at_the_5th(self):
        outs = []
        for n in range(6):  # a fix that doesn't work between each run
            if n:
                self.assertIsNone(L.handle(fix(n, self.proj)))
            outs.append(self.failing())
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
            self.assertIsNone(self.failing())
        L.handle(bash("python3 -m pytest tests/test_calc.py", cwd=self.proj, stdout="3 passed"))
        self.assertEqual([self.failing() is not None for _ in range(3)], [False, False, True])

    def test_sessions_are_counted_apart(self):
        self.failing(sid="a")
        self.failing(sid="a")
        self.assertIsNone(self.failing(sid="b"))
        self.assertIsNotNone(self.failing(sid="a"))

    def test_without_agentops_the_session_still_gets_the_note(self):
        os.environ["LOOPGUARD_AGENTOPS"] = os.path.join(self.tmp, "missing.py")
        self.assertIsNotNone([self.failing() for _ in range(3)][-1])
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
        push = "git push -u origin fix"
        self.assertEqual([self.failing(push) is not None for _ in range(3)], [False, True, True])
        os.environ.update(LOOPGUARD_WARN="x", LOOPGUARD_ESCALATE="1")
        self.assertEqual(L.thresholds(), (3, 5))

    def test_off(self):
        os.environ["LOOPGUARD_OFF"] = "1"
        self.assertEqual([self.failing() for _ in range(5)], [None] * 5)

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
        for sid, fail, want in (("par", PUSH_FAIL, ["stop retry", "this looks"]),
                                # the same test run 8 times with nothing changed between: no fix failed, no stop
                                ("tests", PYTEST_FAIL, ["this looks"])):
            ev = json.dumps(bash("git push -u origin fix" if fail is PUSH_FAIL else "python3 -m pytest tests",
                                 cwd=self.proj, fail=fail, sid=sid))
            procs = [subprocess.Popen([sys.executable, SCRIPT, "hook"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, text=True, env=env) for _ in range(8)]
            outs = [p.communicate(ev, timeout=60)[0] for p in procs]
            notes = [json.loads(o)["hookSpecificOutput"]["additionalContext"] for o in outs if o.strip()]
            self.assertEqual(sorted(n.split(":")[1].strip()[:10] for n in notes), want)
            with open(os.path.join(self.tmp, "lg3", "sessions", sid + ".jsonl")) as f:
                lines = f.read().splitlines()
            self.assertEqual(len(lines), 8)

    def test_a_ci_loop_is_recorded_with_its_check_and_pull_request(self):
        def checks(run, state):
            text = f"tests-macos\t{state}\t1m\thttps://github.com/acme/widgets/actions/runs/{run}/job/{run * 10}\t\n"
            ev = bash("gh pr checks 84", cwd=self.proj, sid="ci", **({"fail": "Exit code 1\n" + text}
                                                                     if state == "fail" else {"stdout": text}))
            return L.handle(ev)
        self.assertEqual([checks(run, "fail") for run in (1, 2)], [None, None])
        out = checks(3, "fail")
        self.assertIn("CI check `tests-macos` has failed on 3 runs of pull request #84",
                      out["hookSpecificOutput"]["additionalContext"])
        checks(4, "pass")
        got = [(r["type"], r["data"]["kind"], r["data"]["label"]) for r in self.recorded()]
        self.assertEqual(got, [("loop.detected", "ci", "tests-macos on #84"), ("loop.cleared", "ci", "tests-macos on #84")])
        self.assertEqual(self.recorded()[0]["data"]["sig"], self.recorded()[1]["data"]["sig"])
        self.assertEqual(set(self.recorded()[0]["data"]), {"kind", "level", "count", "sig", "err_sig", "label", "repo"})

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


class StopHook(unittest.TestCase):
    """A Stop hook blocking turn end after turn end, read from the session's transcript as it grows."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = {"LOOPGUARD_AGENTOPS": os.path.join(self.tmp, "none.py"), "AGENTOPS_REGISTRY": "",
               "LOOPGUARD_WARN": "", "LOOPGUARD_ESCALATE": "", "LOOPGUARD_OFF": ""}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        home = mock.patch.object(L, "HOME", os.path.join(self.tmp, "lg"))
        home.start()
        self.addCleanup(home.stop)
        with open(os.path.join(DATA, "stop_loop.jsonl"), encoding="utf-8") as f:
            self.lines = f.read().splitlines(keepends=True)
        self.transcript = os.path.join(self.tmp, "t.jsonl")
        open(self.transcript, "w").close()

    def grow(self, upto):
        """The transcript as it stood just after its upto-th turn end."""
        ends = [n for n, ln in enumerate(self.lines) if "stop_hook_summary" in ln]
        with open(self.transcript, "w", encoding="utf-8") as f:
            f.writelines(self.lines[:ends[upto - 1] + 1] if upto else [])

    def event(self, name="PostToolUse", sid="stop1"):
        ev = {"session_id": sid, "cwd": self.tmp, "transcript_path": self.transcript, "hook_event_name": name}
        if name != "Stop":
            ev.update(tool_name="Bash", tool_input={"command": "ls"}, tool_response={"stdout": "x"})
        else:
            ev["stop_hook_active"] = True
        return ev

    def test_a_note_at_the_tool_call_after_the_3rd_block_and_a_stop_after_the_5th(self):
        got = []
        for ends in range(6):
            self.grow(ends)
            out = L.handle(self.event())
            got.append(out and out["hookSpecificOutput"]["additionalContext"][:28])
        self.assertEqual(got, [None, None, None, "loopguard: this looks like a", None, "loopguard: stop retrying: a "])
        out = L.handle(self.event())  # read again: nothing new
        self.assertIsNone(out)

    def test_with_no_tool_call_between_the_note_comes_at_the_next_turn_end(self):
        for ends in (1, 2):
            self.grow(ends)
            self.assertIsNone(L.handle(self.event("Stop")))
        self.grow(3)
        out = L.handle(self.event("Stop"))
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "Stop")
        self.assertIn("a Stop hook has blocked the end of the turn 3 times", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("If this note is the only message at a turn's end", out["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("decision", out)  # it blocks nothing itself
        self.assertNotIn("systemMessage", out)
        self.grow(5)
        out = L.handle(self.event("Stop"))
        self.assertIn("stop retrying", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("a Stop hook blocked the turn's end 5 times", out["systemMessage"])

    def test_a_turn_that_ends_ends_the_loop(self):
        self.grow(2)
        L.handle(self.event())
        with open(self.transcript, "a", encoding="utf-8") as f:  # the next turn end isn't blocked: it ended
            f.write(json.dumps({"type": "system", "subtype": "stop_hook_summary", "hookErrors": [],
                                "uuid": "ended-1", "timestamp": "2026-12-18T11:00:00.000Z"}) + "\n")
        L.handle(self.event())
        with open(self.transcript, "a", encoding="utf-8") as f:  # all 5 blocks again: the first 2, already
            f.writelines(ln for ln in self.lines if "stop_hook_summary" in ln)  # counted, are read once only
        note = L.handle(self.event())["hookSpecificOutput"]["additionalContext"]
        self.assertIn("this looks like a loop: a Stop hook has blocked the end of the turn 3 times", note)

    def test_hooks_side_by_side_count_each_turn_end_once(self):
        self.grow(3)
        env = dict(os.environ, LOOPGUARD_HOME=os.path.join(self.tmp, "lg2"))
        ev = json.dumps(self.event(sid="par"))
        procs = [subprocess.Popen([sys.executable, SCRIPT, "hook"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, env=env) for _ in range(6)]
        outs = [p.communicate(ev, timeout=60)[0] for p in procs]
        notes = [json.loads(o)["hookSpecificOutput"]["additionalContext"] for o in outs if o.strip()]
        self.assertEqual(len(notes), 1, outs)
        self.assertIn("3 times in a row", notes[0])

    def test_a_partly_written_last_line_is_read_next_time(self):
        self.grow(3)
        with open(self.transcript, encoding="utf-8") as f:
            text = f.read()
        with open(self.transcript, "w", encoding="utf-8") as f:
            f.write(text[:-40])  # the 3rd turn end is still being written
        self.assertIsNone(L.handle(self.event()))
        with open(self.transcript, "w", encoding="utf-8") as f:
            f.write(text)
        self.assertIn("3 times", L.handle(self.event())["hookSpecificOutput"]["additionalContext"])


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
        outs = []
        with mock.patch.dict(os.environ, env), mock.patch.object(L, "HOME", os.path.join(tmp, "lg")):
            for n in range(runs):  # a fix that doesn't work between each run
                if n:
                    L.handle(fix(n, proj))
                outs.append(L.handle(bash("python3 -m pytest tests/test_calc.py -q", cwd=proj, fail=fail)))
        return outs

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

    def test_the_model_advice_follows_a_synced_architects_guide(self):
        cache = os.path.join(self.tmp, "plugins", "cache")
        for folder, version, advice in (("architect", "0.1.9", "Old advice"), ("architect~g2", "0.1.30", "New advice")):
            top = os.path.join(self.tmp, "plugins", "synced", "b1", folder)
            os.makedirs(os.path.join(top, ".claude-plugin"))
            os.makedirs(os.path.join(top, "skills", "review"))
            with open(os.path.join(top, ".claude-plugin", "plugin.json"), "w") as f:
                json.dump({"name": "architect", "version": version}, f)
            with open(os.path.join(top, "skills", "review", "model-guide.md"), "w") as f:
                f.write(f"| Debugging after two or three failed tries | {advice} | Going around in circles |\n")
        self.assertEqual(L.model_advice(cache), "New advice")

    def test_the_model_advice_copy_matches_this_repos_guide(self):
        here = os.path.join(HERE, "..", "..", "architect", "skills", "review", "model-guide.md")
        if not os.path.exists(here):
            self.skipTest("loopguard on its own: there is no guide beside it")
        with open(here, encoding="utf-8") as f:
            guide = f.read()
        # the guide's row moves to Opus 5.6 in architect's own pull request (#89): until that merges, and only while
        # the row is exactly the old one, there is nothing to compare the copy with
        if "| Step up: Fable 5.2 at High, or Opus 5.5 at Max |" in guide:
            self.skipTest("the guide's row is still the Opus 5.5 one (#89 changes it)")
        self.assertIn(f"| Step up: {L.MODEL_ADVICE} |", guide)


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
