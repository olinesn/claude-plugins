#!/usr/bin/env python3
"""dev/trial.py and dev/trial_rig.py: a series holds the test lock only while its tests run, those that wait together share it,
and an agent's time in line isn't its own. No real `claude` runs here, and no test takes this machine's own lock.

Waiting and time limits run on a simulated clock. The rest runs real processes against stand-ins for `rig.sh` and
`claude`, and asks who holds the lock, never how long something took. testdata/trial/ holds what the real rig.py wrote
on 28 December 2026 (RIG_BUSY while a 3 s job ran, and its log), with paths replaced; on a machine that has rig.py, one
test runs it, on a lock of its own.

Run: python tests/test_trial.py
"""
import contextlib
import glob
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

try:
    import fcntl
except ImportError:  # Windows, where every test that needs it is skipped
    fcntl = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "tests", "testdata", "trial")
sys.path.insert(0, os.path.join(ROOT, "dev"))
import trial  # noqa: E402
import trial_rig  # noqa: E402

REAL_RIG = os.path.expanduser("~/sleap-bench/rig.py")
# rig.sh, as far as a series sees it: one run at a time, RIG_BUSY and RIG_JOB while it lasts, the log's lines after it
RIG = '''#!{python}
import fcntl, os, subprocess, sys, time
root, args = os.environ["RIG_ROOT"], sys.argv[1:]
logs, owner, tag, command = args[2], args[3], args[4], args[6:]
busy = os.path.join(root, "RIG_BUSY")
open(busy, "a").close()
if os.environ.get("RIG_JOB") and "job=" + os.environ["RIG_JOB"] + " " in open(busy).read():
    sys.exit(subprocess.call(command))
lock = open(os.path.join(root, ".rig.lock"), "w")
fcntl.flock(lock, fcntl.LOCK_EX)
job = "%s-%d" % (tag.replace("-", "_"), os.getpid())
with open(busy, "w") as f:
    f.write("%s %s since %s rigpid=%d job=%s pid=1 pidstart=1\\n" % (owner, tag, time.strftime("%F %T"), os.getpid(), job))
code = subprocess.call(command, env=dict(os.environ, RIG_JOB=job))
open(busy, "w").close()
with open(os.path.join(logs, tag + ".rig.log"), "w") as f:
    now = time.strftime("%H:%M:%S")
    f.write("%s rig held by %s for %s (job %s, pid 1): x\\n%s job exit %d\\n%s RIG_CLEAN (x)\\n" % (now, owner, tag, job, now, code, now))
sys.exit(code)
'''
# claude -p, as far as a series sees it: asks the settings' Bash hooks, runs what they answer, and reports. Its prompt is
# the list of commands it runs
CLAUDE = '''#!{python}
import json, os, subprocess, sys
settings = json.load(open(sys.argv[sys.argv.index("--settings") + 1]))
cwd, said = os.getcwd(), []
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "s1"}}), flush=True)
for given in json.load(sys.stdin):
    call = {{"tool_name": "Bash", "tool_input": given, "cwd": cwd, "hook_event_name": "PreToolUse"}}
    for h in settings.get("hooks", {{}}).get("PreToolUse", []):
        r = subprocess.run(h["hooks"][0]["command"], shell=True, input=json.dumps(call), capture_output=True, text=True)
        if r.returncode:
            sys.exit("hook: " + r.stderr)
        if r.stdout.strip():
            answer = json.loads(r.stdout)["hookSpecificOutput"]
            given = answer.get("updatedInput", given)
            if answer.get("permissionDecision") == "deny":
                said.append(answer["permissionDecisionReason"])
                given = None
    if not given:
        continue
    at = os.path.join(cwd.partition("/work-")[0], "at-" + str(os.getpid()))
    r = subprocess.run(["bash", "-c", given["command"] + "\\ncode=$?; pwd > '" + at + "'; exit $code"], cwd=cwd,
                       capture_output=True, text=True, timeout=60, start_new_session=True)
    cwd = open(at).read().strip()
    said.append([r.returncode, r.stdout, r.stderr])
print(json.dumps({{"type": "result", "subtype": "success", "total_cost_usd": 0.25, "result": json.dumps(said)}}))
'''
# "a test": passes only while the lock is held by the job it carries
HELD = 'grep -q "job=$RIG_JOB " "$RIG_ROOT/RIG_BUSY" && test -n "$RIG_JOB"'
# the lock is given back within moments of a test's end
FREE = 'for i in $(seq 200); do test ! -s "$RIG_ROOT/RIG_BUSY" && break; sleep 0.05; done; test ! -s "$RIG_ROOT/RIG_BUSY"'


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def script(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o755)
    return path


def until(what, seconds=20):
    """Wait for something that will happen; a test fails here when it doesn't."""
    end = time.monotonic() + seconds
    while not what():
        if time.monotonic() > end:
            raise AssertionError("it never happened")
        time.sleep(0.02)


class Clock:
    """Simulated time. `at` holds what happens when: {seconds: [function, ...]}; `always` is called at every step."""

    def __init__(self, always=lambda: None):
        self.now, self.at, self.always = 0.0, {}, always

    def monotonic(self):
        return self.now

    def whole(self):
        """Whole seconds: what polls every 0.2 s is a little late, and that adds up."""
        return int(self.now + 0.1)

    def sleep(self, seconds):
        self.now += seconds
        for when in sorted(w for w in self.at if w <= self.now):
            for do in self.at.pop(when):
                do()
        self.always()


class Process:
    """A process on the simulated clock: it ends when somebody says so."""

    def __init__(self):
        self.code, self.pid = None, None

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        return self.code

    def terminate(self):
        self.code = -15


@unittest.skipIf(os.name == "nt", "the lock's series run on macOS and Linux")
class Waiting(unittest.TestCase):
    """Agents and their tests on the simulated clock. trial.Place gets the series in line and trial_rig.Hold is what has the
    lock; the rest of rig.py is `step`: other sessions have the lock until self.free, and again for self.others after a hold."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock, self.agent, self.ended = Clock(self.step), Process(), []
        self.free, self.others, self.rigs, self.hold, self.tests = 0, 0, [], None, {}
        with mock.patch.object(trial.tempfile, "mkdtemp", lambda prefix: os.path.join(tmp.name, prefix)):
            os.makedirs(os.path.join(tmp.name, "work-"))
            self.series = trial.Series(os.path.join(tmp.name, "out"), clock=self.clock, max_wait=1200)
        self.series.queue = self.queue
        self.line = trial.Line(self.series, "a")
        for patch in (mock.patch.object(trial, "end", lambda p: (self.ended.append(self.clock.now), setattr(p, "code", -15))),
                      mock.patch.object(trial_rig, "alive", lambda pid: True), mock.patch.object(trial_rig, "group_alive", lambda pid: False)):
            patch.start()
            self.addCleanup(patch.stop)

    def queue(self, tag, path):
        self.rigs.append({"tag": tag, "path": path, "process": Process(), "asked": self.clock.whole(), "had": None})
        return self.rigs[-1]["process"]

    def step(self):
        """What the rig and the tests that have it do meanwhile."""
        now = self.clock.now
        for path, test in self.tests.items():
            heard = test["began"] is None and trial_rig.said(path + ".answer")
            if heard and "job" in heard:
                test.update(began=self.clock.whole(), hold=heard["hold"])
                trial_rig.put(path + ".pid", "7")
            if test["began"] is not None and now >= test["began"] + test["takes"] and not os.path.exists(path + ".done"):
                trial_rig.put(path + ".done", "")
        for rig in self.rigs:
            if not self.hold and rig["process"].code is None and now >= self.free:
                rig["had"] = [self.clock.whole(), None]
                self.hold = rig, trial_rig.once(rig["path"] + ".took", {"since": now}) and trial_rig.Hold(rig["path"], "j", 600, now)
        if self.hold and (not self.hold[1] or self.hold[1].look(now)):
            self.hold[0]["had"][1] = self.clock.whole()
            self.hold[0]["process"].code, self.hold, self.free = 0, None, now + self.others

    def had(self):
        """When the series had the lock: [[from, to], ...]."""
        return [rig["had"] for rig in self.rigs if rig["had"]]

    def when(self, seconds, *do):
        self.clock.at.setdefault(seconds, []).extend(do)

    def asks(self, name, asked, takes, line=None):
        """A test an agent asks for, and how long it runs."""
        path = os.path.join((line or self.line).box, name)
        self.tests[path] = {"began": None, "takes": takes, "hold": None}
        self.when(asked, lambda: trial_rig.put(path + ".json", '{"command": "x"}'), lambda: trial_rig.put(path + ".asked", ""))
        return path

    def began(self):
        return [t["began"] for t in self.tests.values()]

    def ends(self, seconds):
        self.when(seconds, lambda: setattr(self.agent, "code", 0))

    def follow(self, limit=900):
        why, own, waited = self.series.follow(self.agent, self.line, limit)
        return why, round(own), round(waited)

    def test_waiting_in_line_is_not_the_agents_own_time(self):
        self.free = 700  # longer in line than its limit
        self.asks("001", 100, 60)
        self.ends(900)
        self.assertEqual(self.follow(limit=400), ("", 300, 600))

    def test_an_agent_that_works_too_long_is_stopped_however_long_it_waited(self):
        self.free = 700
        self.asks("001", 100, 60)
        self.assertEqual(self.follow(limit=400), ("hung: stopped after 400 s of its own time", 400, 600))
        self.assertEqual([round(t) for t in self.ended], [1000])

    def test_the_time_a_test_has_the_lock_is_the_agents_own(self):
        self.free = 11
        self.asks("001", 1, 1000)
        self.assertEqual(self.follow(limit=60), ("hung: stopped after 60 s of its own time", 60, 10))

    def test_a_test_that_never_ends_keeps_the_lock_only_until_its_agents_limit(self):
        self.asks("001", 1, 1e9)
        self.asks("002", 10 + trial_rig.JOIN_S, 10)  # the agent waits in line behind its own test
        self.assertEqual(self.follow(limit=400)[0], "hung: stopped after 400 s of its own time")
        self.assertAlmostEqual(self.ended[0], 400, delta=2)
        self.line.close()
        self.step()
        self.assertIsNone(self.hold)

    def test_two_tests_in_line_at_once_are_one_wait(self):
        self.free = 300
        self.asks("001", 100, 10)
        self.asks("002", 200, 10)
        self.ends(400)
        self.assertEqual(self.follow(), ("", 200, 200))

    def test_two_waits_add_up(self):
        self.free, self.others = 200, 290
        self.asks("001", 100, 10)
        self.asks("002", 300, 10)
        self.ends(600)
        self.assertEqual(self.follow(), ("", 300, 300))

    def test_a_wait_past_the_longest_ends_and_the_agent_hears_why(self):
        self.free = 1e9
        path = self.asks("001", 100, 10)
        self.ends(1500)
        self.assertEqual(self.follow(), ("", 300, 1200))
        self.assertEqual(trial_rig.said(path + ".answer"), {"no": "the test lock wasn't free within 20 min 00 s"})
        self.assertEqual([r["process"].code for r in self.rigs], [-15])  # no longer in line

    def test_a_rig_run_that_ends_without_the_lock_ends_the_wait(self):
        self.free = 1e9
        path = self.asks("001", 100, 10)
        self.when(150, lambda: setattr(self.rigs[0]["process"], "code", 1))
        self.when(200, lambda: setattr(self, "free", 0))
        self.asks("002", 250, 10)  # a later one gets in line again
        self.ends(300)
        self.assertEqual(self.follow(), ("", 250, 50))
        self.assertIn("rig.sh ended without the lock (exit 1)", trial_rig.said(path + ".answer")["no"])
        self.assertEqual((self.began(), len(self.rigs)), ([None, 250], 2))

    def test_a_stopped_series_stops_its_agents(self):
        self.when(50, self.series.stopped.set)
        self.assertEqual(self.follow(), ("the series was stopped", 50, 0))

    def test_tests_that_wait_together_share_one_hold(self):
        self.free = 500
        b = trial.Line(self.series, "b")
        self.asks("001", 100, 60)
        self.asks("001", 200, 90, b)
        self.asks("002", 300, 30, b)
        self.ends(700)
        self.follow()
        self.assertEqual((self.began(), self.had(), [r["asked"] for r in self.rigs]), ([500] * 3, [[500, 590]], [100]))

    def test_a_later_test_joins_only_at_a_holds_start(self):
        self.free, self.others = 100, 200
        self.asks("001", 50, 200)
        self.asks("002", 100 + trial_rig.JOIN_S - 1, 10)
        self.asks("003", 100 + trial_rig.JOIN_S + 1, 10)
        self.ends(600)
        self.follow()
        self.assertEqual((self.began(), self.had()), ([100, 219, 500], [[100, 300], [500, 510]]))
        self.assertEqual([r["asked"] for r in self.rigs], [50, 221])  # it is in line at once, not when the first hold ends

    def test_a_hold_is_never_longer_than_its_start_and_its_longest_test(self):
        self.others = 50
        for n in range(1, 15):
            self.asks(f"{n:03d}", n * 20, 45)  # one is always running
        self.ends(600)
        self.follow()
        self.assertNotIn(None, self.began())
        self.assertLessEqual(max(b - a for a, b in self.had()), trial_rig.JOIN_S + 45 + 1)

    def test_a_hold_ends_with_its_last_test_and_the_next_test_gets_in_line_again(self):
        self.asks("001", 100, 10)
        self.asks("002", 115, 10)
        self.ends(200)
        self.follow()
        self.assertEqual(self.had(), [[100, 110], [115, 125]])

    def test_nobody_stays_in_line_when_no_test_waits(self):
        self.free = 400
        gone = trial.Line(self.series, "b")
        self.asks("001", 100, 10, gone)
        self.asks("001", 150, 10)
        self.when(200, gone.close)
        self.when(300, self.line.close)
        self.ends(500)
        self.follow()
        self.assertEqual((self.began(), self.had(), [r["process"].code for r in self.rigs]), ([None, None], [], [-15]))

    def test_the_series_says_that_it_leaves_before_it_does(self):
        self.free, said = 400, []  # else a lock that comes just then tells a test to start, and is taken away
        self.asks("001", 100, 10)
        self.when(150, lambda: setattr(self.rigs[0]["process"], "terminate",
                                       lambda: said.append(os.path.exists(self.rigs[0]["path"] + ".took"))))
        self.when(200, self.line.close)
        self.ends(210)
        self.follow()
        self.assertEqual(said, [True])

    def test_one_agents_end_leaves_the_others_in_line(self):
        self.free = 400
        gone = trial.Line(self.series, "b")
        self.asks("001", 100, 10, gone)
        self.asks("001", 150, 10)
        self.when(200, gone.close)
        self.ends(500)
        self.follow()
        self.assertEqual((self.began(), self.had()), ([None, 400], [[400, 410]]))
        self.assertEqual([os.path.exists(p + ".left") for p in self.tests], [True, False])

    def test_a_lock_that_comes_as_the_series_leaves_the_line_tells_nobody(self):
        self.free = 400
        path = self.asks("001", 100, 10)
        self.when(200, lambda: trial_rig.once(self.rigs[0]["path"] + ".took", {}))  # just before terminate()
        self.when(200, lambda: setattr(self, "free", 200))
        self.ends(400)
        self.follow()
        self.assertEqual(self.had()[0], [200, 200])  # given back at once
        self.assertEqual((len(self.rigs), self.tests[path]["hold"]), (2, "tests-002"))  # the next hold took the test

    def test_the_first_answer_counts(self):
        path = os.path.join(self.line.box, "001.answer")
        gate, won = threading.Barrier(8), []

        def answer(n):
            gate.wait()
            if trial_rig.once(path, {"n": n}):
                won.append(n)
        threads = [threading.Thread(target=answer, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([trial_rig.said(path)["n"]], won)
        self.assertEqual(os.listdir(self.line.box), ["001.answer"])


class Money(unittest.TestCase):
    def test_no_agent_starts_whose_budget_would_pass_the_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            series, started = trial.Series(tmp, stop_at=2.5), []
            series.run = lambda a: started.append(a["name"]) or {"name": a["name"], "usd": 0.9}
            series.aside = 1.0  # one is at work
            done = [series.agent({"name": n, "budget": 1.0}) for n in ("a", "b")]
        self.assertEqual(started, ["a"])
        self.assertIn("not started: $0.90 spent, $1.00 set aside", done[1]["why"])
        self.assertEqual((round(series.spent, 2), series.aside), (0.9, 1.0))

    def test_an_error_in_one_agent_is_that_agents_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            series = trial.Series(tmp)
            series.run = mock.Mock(side_effect=OSError("disk"))
            self.assertEqual(series.agent({"name": "a", "budget": 1.0}), {"name": "a", "ran": False, "why": "OSError: disk"})
            self.assertEqual(series.aside, 0)


class Sums(unittest.TestCase):
    def test_what_the_real_rig_writes(self):
        busy, log = read(os.path.join(DATA, "RIG_BUSY")), read(os.path.join(DATA, "fix-001.rig.log"))
        since = trial_rig.held_since(busy)
        start = re.search(r"since (\S+) (\S+) ", busy)
        self.assertEqual(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since)), " ".join(start.groups()))
        held, verdict = trial.read_log(log, since)
        self.assertTrue(verdict.startswith("RIG_CLEAN") or verdict == "RIG_CONTAMINATED", verdict)
        self.assertTrue(3 <= held <= 10, held)  # a 3 s job, and rig.py's look at the machine before it

    def test_a_run_past_midnight(self):
        since = time.mktime((2026, 12, 28, 23, 59, 30, 0, 0, -1))
        self.assertEqual(trial.read_log("00:01:00 job exit 0\n00:01:00 RIG_CLEAN (x)\n", since), (90.0, "RIG_CLEAN"))

    def test_a_run_that_was_stopped(self):
        self.assertEqual(trial.read_log("10:00:00 rig held by x for y (job z, pid 1): w\n10:00:05 RIG_ABORTED by SIGTERM\n", 1e9),
                         (None, "RIG_ABORTED"))

    def test_how_long_the_series_would_have_held_the_lock(self):
        self.assertEqual(trial.together([100, 50, 60], 1), 210)
        self.assertEqual(trial.together([100, 50, 60], 2), 110)

    def test_the_sums(self):
        holds = [{"tag": "tests-001", "held": 7.0}, {"tag": "tests-002", "held": 3.0}, {"tag": "tests-003", "held": None}]
        a = {"seconds": 100, "score_seconds": 20, "waited": 300, "score_waited": 30, "usd": 0.5, "ran": True, "passed": True,
             "locked": [{"hold": "tests-001"}, {"hold": "tests-001"}, {"hold": None}]}
        b = {"name": "b", "ran": False, "why": "not started"}
        s = trial.summary([a, b], 460, 1, holds)
        self.assertEqual((s["held"], s["tests"], s["holds"], s["waited"], s["held_throughout"], s["ran"], s["scored"]),
                         (10.0, 2, holds, 330, 120, 1, 1))


class Reading(unittest.TestCase):
    def series(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.json")
            with open(path, "w") as f:
                json.dump(data, f)
            return trial.read_series(path)

    def test_an_agents_own_values_come_before_the_defaults(self):
        a, b = self.series({"defaults": {"prompt": "x", "limit": 60}, "agents": [{"name": "a"}, {"name": "b", "limit": 5}]})
        self.assertEqual((a["limit"], b["limit"], a["model"]), (60, 5, "sonnet"))

    def test_what_a_series_may_not_ask_for(self):
        for own, said in (({"name": "../x"}, "names a folder"), ({"name": "rig"}, "names a folder"), ({"name": "a", "prompt": ""}, "no prompt"),
                          ({"name": "a", "promt": "y"}, "unknown: promt"), ({"name": "a", "folder": "none"}, "no folder"),
                          ({"name": "a", "args": ["--setting-sources", "user"]}, "rig hook"),
                          ({"name": "a", "settings": {"permissions": {"allow": ["Bash(pytest:*)"]}}}, 'allow "Bash"')):
            with self.subTest(own), self.assertRaisesRegex(trial.SeriesError, re.escape(said)):
                self.series({"agents": [dict({"prompt": "x"}, **own)]})
        with self.assertRaisesRegex(trial.SeriesError, "two agents"):
            self.series({"agents": [{"name": "a", "prompt": "x"}] * 2})


@unittest.skipIf(os.name == "nt", "the lock's series run on macOS and Linux")
class Hook(unittest.TestCase):
    """What an agent's Bash calls become. The judge is a stand-in for the owner's rig hook, which answers as it does."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.box = os.path.join(tmp.name, "a")
        os.makedirs(self.box)
        trial_rig.put(os.path.join(tmp.name, "runner"), str(os.getpid()))
        self.judge = script(os.path.join(tmp.name, "judge.py"), '''import json, re, sys
call = json.load(sys.stdin)
command = call["tool_input"]["command"]
if call["tool_name"] == "Bash" and "crash" in command:
    sys.exit(1)
if "skip" in command:
    sys.exit(0)  # the real one lets a marked command run while the lock is free
where = "The rig lock on box9: " if "ssh" in command else "This Mac's rig lock: "
if re.search(r"check_\\w+|ssh", command):
    print(json.dumps({"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": where + "no"}}))
''')
        for patch in (mock.patch.object(trial_rig, "JUDGE", self.judge), mock.patch.object(trial_rig.sys, "platform", "darwin")):
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, command, answer={"job": "j-1", "hold": "tests-001"}, **more):  # noqa: B006
        """The hook's answer. The lock comes (or a no does) the third time it looks for it."""
        looks = []

        def sleep(_seconds):
            looks.append(1)
            asked = sorted(f for f in os.listdir(self.box) if f.endswith(".asked"))
            if len(looks) == 3 and answer:
                trial_rig.once(os.path.join(self.box, asked[-1][:-len(".asked")] + ".answer"), answer)
        r = trial_rig.hook(self.box, {"tool_name": "Bash", "cwd": self.box, "tool_input": dict({"command": command}, **more)}, sleep)
        self.looks = len(looks)
        return r and r["hookSpecificOutput"]

    def test_a_test_starts_when_the_lock_is_there_and_is_otherwise_as_it_was(self):
        given = {"description": "d", "timeout": 30000, "run_in_background": True}
        r = self.ask("./check_x 'a b'  # why", **given)
        self.assertEqual(self.looks, 3)
        self.assertEqual({k: v for k, v in r["updatedInput"].items() if k != "command"}, given)
        self.assertIn("\n./check_x 'a b'  # why\n", r["updatedInput"]["command"])
        self.assertIn("export RIG_JOB='j-1'", r["updatedInput"]["command"])
        self.assertNotIn("permissionDecision", r)  # the agent's own permissions still judge it

    def test_any_other_command_goes_on_at_once(self):
        self.assertIsNone(self.ask("git status"))
        self.assertEqual((self.looks, os.listdir(self.box)), (0, []))

    def test_a_marker_excuses_nothing(self):
        self.assertIn("RIG_JOB", self.ask("./check_x  # rig: skip light")["updatedInput"]["command"])
        self.assertIn("RIG_JOB", self.ask("./check_x  # rig:ask-owner they said so")["updatedInput"]["command"])

    def test_a_lock_that_never_comes(self):
        r = self.ask("./check_x", answer={"no": "why"})
        self.assertEqual((r["permissionDecision"], r["permissionDecisionReason"]), ("deny", "This command didn't run: why"))

    def test_a_series_that_is_gone_gives_no_lock(self):
        gone = subprocess.Popen(["true"])
        gone.wait()
        trial_rig.put(os.path.join(os.path.dirname(self.box), "runner"), str(gone.pid))
        self.assertIn("the series has ended", self.ask("./check_x", answer=None)["permissionDecisionReason"])

    def test_a_hook_that_breaks_lets_nothing_run(self):
        r = subprocess.run([sys.executable, trial_rig.__file__, "hook", self.box], input="no json", capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)  # for Claude Code: refused. With any other error the command would run

    def test_another_machines_lock_is_not_this_ones_to_take(self):
        r = self.ask("ssh box9 pytest")
        self.assertEqual((r["permissionDecision"], r["permissionDecisionReason"]), ("deny", "The rig lock on box9: no"))

    def test_tests_that_the_judge_cannot_see(self):
        for command in ("dev/ci-local.sh python3", "cd x && bash dev/trial-merge.sh 1 2", "python3 /p/mutate.py run --out o",
                        '"/v/bin/python" "/p/mutate.py" baseline --root .', "A=1 python3 fuzz.py explore --minutes 1",
                        "S=/p; M=$S/mutate.py\npython3 $M run --out o", 'MUT="python3 /p/mutate.py"; ${MUT} run', 'F=/p/fuzz.py; python "$F" check',
                        "~/sleap-bench/rig.sh run --log-dir l me t -- make", "for i in 1 2; do python3 fuzz.py check; done"):
            with self.subTest(command):
                self.assertEqual(trial_rig.judge({"tool_name": "Bash", "tool_input": {"command": command}})[0], "lock")
        for command in ("cat dev/ci-local.sh", "python3 /p/mutate.py report --out o", "grep -n run mutate.py", "git log -- fuzz.py", "M=mutate.py; cat $M; ls $N run",
                        "~/sleap-bench/rig.sh status", "ls; head -3 dev/trial-merge.sh"):
            with self.subTest(command):
                self.assertIsNone(trial_rig.judge({"tool_name": "Bash", "tool_input": {"command": command}})[0])

    def test_without_a_judge_or_when_it_breaks_the_commands_name_decides(self):
        for judge, tail in ((self.judge, "; crash"), ("/nonexistent", "")):
            with mock.patch.object(trial_rig, "JUDGE", judge):
                for command, what in (("python3 -m pytest -q x", "lock"), ("pytest", "lock"), ("cd a && python3 test_a.py", "lock"),
                                      ("npm test", "lock"), ("node --test-x tests/test-a.mjs", "lock"), ("python -m unittest", "lock"),
                                      ("cat test_a.py", None), ("grep pytest x", None), ("python3 a.py", None)):
                    with self.subTest(command + tail):
                        self.assertEqual(trial_rig.judge({"tool_name": "Bash", "tool_input": {"command": command + tail}})[0], what)

    @unittest.skipUnless(sys.platform == "darwin" and os.path.isfile(os.path.expanduser("~/.claude/hooks/rig-lock-check.py")),
                         "the owner's rig hook isn't on this machine")
    def test_the_owners_own_hook(self):
        with mock.patch.object(trial_rig, "JUDGE", os.path.expanduser("~/.claude/hooks/rig-lock-check.py")):
            for command, what in (("python3 -m pytest -q", "lock"), ("pytest -q  # rig: skip light", "lock"),
                                  ("git status", None), ("grep -rn pytest .", None)):
                with self.subTest(command):
                    call = {"tool_name": "Bash", "cwd": self.box, "session_id": "s", "tool_input": {"command": command}}
                    self.assertEqual(trial_rig.judge(call)[0], what)


@unittest.skipIf(os.name == "nt", "the lock's series run on macOS and Linux")
class WholeSeries(unittest.TestCase):
    """dev/trial.py from its command line, with stand-ins for rig.sh and claude."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)
        for d in ("bin", "root", "given"):
            os.makedirs(os.path.join(self.dir, d))
        script(os.path.join(self.dir, "given", "x.txt"), "x")
        self.rig = script(os.path.join(self.dir, "rig.sh"), RIG.replace("{python}", sys.executable))
        script(os.path.join(self.dir, "bin", "claude"), CLAUDE.format(python=sys.executable))
        self.out = os.path.join(self.dir, "out")
        self.env = dict(os.environ, PATH=os.path.join(self.dir, "bin") + os.pathsep + os.environ["PATH"], TRIAL_RIG=self.rig,
                        RIG_ROOT=os.path.join(self.dir, "root"), TRIAL_JUDGE="/nonexistent", TMPDIR=self.dir)
        self.env.pop("RIG_JOB", None)

    def start(self, agents, *args, **env):
        path = os.path.join(self.dir, "series.json")
        with open(path, "w") as f:
            json.dump({"defaults": {"folder": "given"}, "agents": agents}, f)
        r = subprocess.run([sys.executable, os.path.join(ROOT, "dev", "trial.py"), path, "--out", self.out, *args],
                           capture_output=True, text=True, env=dict(self.env, **env), timeout=120)
        self.said = r.stdout + r.stderr
        return r.returncode

    def result(self, name):
        return json.loads(read(os.path.join(self.out, name, "result.json")))

    def answers(self, name):
        return json.loads(read(os.path.join(self.out, name, "answer.md")))

    def commands(self, *commands):
        return json.dumps([c if isinstance(c, dict) else {"command": c} for c in commands])

    def test_the_lock_is_held_for_each_test_and_free_between_them(self):
        test = f"pytest() {{ {HELD}; }}; pytest"
        code = self.start([{"name": "a", "prompt": self.commands(FREE, test, FREE, "cat x.txt", test, FREE),
                            "score": f"echo $TRIAL_OUT; {HELD} && echo scored", "score_lock": True}])
        self.assertEqual(code, 0, self.said)
        self.assertEqual([a[0] for a in self.answers("a")], [0] * 6, self.answers("a"))
        r = self.result("a")
        self.assertEqual((r["passed"], r["usd"], [x["tag"] for x in r["locked"]]), (True, 0.25, ["a-001", "a-002", "a.score-001"]))
        s = json.loads(read(os.path.join(self.out, "series.json")))
        self.assertEqual([x["hold"] for x in r["locked"]], [h["tag"] for h in s["holds"]])
        self.assertTrue(all(h["held"] is not None and h["verdict"] == "RIG_CLEAN" for h in s["holds"]), s)
        self.assertEqual(read(os.path.join(self.out, "a", "score.txt")).split(), [os.path.join(self.out, "a"), "scored"])
        self.assertIn("it held the lock 3 times, for ", self.said)
        self.assertIn("From start to finish it would have held it for about", self.said)

    def test_agents_that_wait_together_run_their_tests_side_by_side_in_one_hold(self):
        names = ("a", "b", "c")
        # each test passes only when all three are at work, with the lock held for them from its start to its end
        meet = " && ".join(f"until test -e {self.dir}/at-{n}; do sleep 0.02; done" for n in names)
        agents = [{"name": n, "prompt": self.commands(f"pytest() {{ {HELD} && touch {self.dir}/at-{n} && {meet} && {HELD}; }}; pytest")}
                  for n in names]
        with open(os.path.join(self.dir, "root", ".rig.lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # another session's run
            series = threading.Thread(target=self.start, args=(agents,))
            series.start()
            until(lambda: len(glob.glob(os.path.join(self.dir, "work-*", "line", "*", "001.asked"))) == 3)
            self.assertEqual(glob.glob(os.path.join(self.dir, "at-*")), [])
        series.join()
        self.assertEqual([self.answers(n)[0][0] for n in names], [0] * 3, self.said)
        s = json.loads(read(os.path.join(self.out, "series.json")))
        self.assertEqual(([h["tag"] for h in s["holds"]], s["tests"]), (["tests-001"], 3))

    def test_a_command_ends_as_it_would_have_without_the_lock(self):
        code = self.start([{"name": "a", "prompt": self.commands(
            "mkdir sub && cd sub && pytest() { echo out; echo err >&2; return 3; } && pytest", "pwd")}])
        self.assertEqual(code, 0, self.said)
        first, then, *_ = self.answers("a")
        self.assertEqual(first, [3, "out\n", "err\n"])
        self.assertTrue(then[1].endswith("/work/sub\n"), then)

    def test_a_test_that_never_gets_the_lock_is_refused_and_the_run_fails(self):
        script(self.rig, "#!/bin/sh\nexit 7\n")
        self.assertEqual(self.start([{"name": "a", "prompt": self.commands("pytest"), "score": "true"}]), 1)
        self.assertIn("a test didn't run: rig.sh ended without the lock (exit 7)", self.said)
        self.assertEqual(self.answers("a"), ["This command didn't run: rig.sh ended without the lock (exit 7)"])
        self.assertTrue(self.result("a")["passed"])  # scored all the same, though it doesn't count as a run

    def test_a_score_that_hangs_is_no_score(self):
        self.assertEqual(self.start([{"name": "a", "prompt": "[]", "score": "sleep 60", "score_limit": 1}]), 1)
        self.assertIn("not scored: scoring took more than 1 s", self.said)

    def test_a_light_score_takes_no_lock(self):
        self.assertEqual(self.start([{"name": "a", "prompt": "[]", "score": f"{FREE} && grep -q y x.txt"}]), 0, self.said)
        self.assertEqual((self.result("a")["passed"], self.result("a")["locked"]), (False, []))

    def test_hold_rig_holds_the_lock_for_the_whole_series(self):
        seen = 'grep -o "trials series since" "$RIG_ROOT/RIG_BUSY"'
        code = self.start([{"name": "a", "prompt": self.commands(seen, f"pytest() {{ {HELD}; }}; pytest", seen), "score": HELD,
                            "score_lock": True}], "--hold-rig", "--owner", "trials")
        self.assertEqual(code, 0, self.said)
        self.assertEqual([a[0] for a in self.answers("a")], [0] * 3, self.answers("a"))
        self.assertEqual((self.result("a")["passed"], self.result("a")["locked"]), (True, []))
        self.assertEqual(os.listdir(os.path.join(self.out, "rig")), ["series.rig.log"])

    def test_a_series_wrapped_in_rig_sh_run_is_refused(self):
        self.assertEqual(self.start([{"name": "a", "prompt": "[]"}], RIG_JOB="x-1"), 2)
        self.assertIn("would hold the lock from start to finish", self.said)

    def test_a_machine_without_the_lock(self):
        self.assertEqual(self.start([{"name": "a", "prompt": self.commands("pytest() { test -z \"$RIG_JOB\"; }; pytest")}],
                                    TRIAL_RIG="/nonexistent"), 0, self.said)
        self.assertEqual(self.answers("a")[0][0], 0)
        self.assertIn("no test lock", self.said)

    def test_results_are_never_run_over(self):
        self.assertEqual(self.start([{"name": "a", "prompt": "[]"}]), 0, self.said)
        self.assertEqual(self.start([{"name": "a", "prompt": "[]"}]), 2)
        self.assertIn("has results of a already", self.said)

    def test_another_part_of_a_series_keeps_the_first_parts_logs(self):
        agents = [{"name": n, "prompt": self.commands("pytest() { true; }; pytest")} for n in ("a", "b")]
        for n in ("a", "b"):
            self.assertEqual(self.start(agents, "--only", n), 0, self.said)
        self.assertEqual([self.result(n)["locked"][0]["hold"] for n in ("a", "b")], ["tests-001", "tests-002"])
        self.assertEqual(sorted(f for f in os.listdir(os.path.join(self.out, "rig")) if f.endswith(".rig.log")),
                         ["tests-001.rig.log", "tests-002.rig.log"])

    def test_an_agent_that_fails_is_a_failure(self):
        script(os.path.join(self.dir, "bin", "claude"), "#!/bin/sh\necho no >&2; exit 1\n")
        self.assertEqual(self.start([{"name": "a", "prompt": "[]"}]), 1)
        self.assertIn("claude exited 1: no result", self.said)


@unittest.skipIf(os.name == "nt", "the lock's series run on macOS and Linux")
class Holding(unittest.TestCase):
    """`hold` and the command it holds the lock for: when the lock is given back."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.ticket, self.path = tmp.name, os.path.join(tmp.name, "tests-001"), os.path.join(tmp.name, "a", "001")
        os.makedirs(os.path.dirname(self.path))
        self.ask()

    def ask(self):
        """Back to the start: a test waits, and nobody has the lock."""
        for f in glob.glob(self.ticket + ".*") + glob.glob(self.path + ".*"):
            os.remove(f)
        trial_rig.put(self.path + ".asked", "")

    def hold(self, seconds=60):
        p = subprocess.Popen([sys.executable, trial_rig.__file__, "hold", self.ticket, str(seconds)],
                             env=dict(os.environ, RIG_ROOT=self.dir, RIG_JOB="j-1"))
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        until(lambda: os.path.exists(self.path + ".answer"))
        return p

    def shell(self, command):
        """The command as an agent's shell runs it."""
        p = subprocess.Popen(["bash", "-c", trial_rig.wrapped(command, self.path, "j-1")], start_new_session=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(p.communicate)
        return p

    def test_the_lock_counts_from_when_rig_py_took_it(self):
        for job, since in (("j-1", 1782000000), ("j-2", None)):  # the line of another job says nothing about this one
            with self.subTest(job), open(os.path.join(self.dir, "RIG_BUSY"), "w") as f:
                f.write(time.strftime("me a-001 since %Y-%m-%d %H:%M:%S rigpid=7 ", time.localtime(1782000000)) + f"job={job} pid=8 pidstart=9\n")
                f.flush()
                self.ask()
                began = time.time()
                trial_rig.put(self.path + ".done", "")
                with mock.patch.dict(os.environ, RIG_ROOT=self.dir, RIG_JOB="j-1"):
                    trial_rig.hold(self.ticket, 60, Clock())
                self.assertEqual(trial_rig.said(self.path + ".answer"), {"job": "j-1", "hold": "tests-001"})
                said = trial_rig.said(self.ticket + ".took")["since"]
                self.assertTrue(said == since if since else said >= began, said)

    def test_a_test_left_in_the_background_keeps_the_lock_until_it_ends(self):
        gate = os.path.join(self.dir, "gate")
        hold = self.hold()
        shell = self.shell(f"(while [ ! -e {gate} ]; do sleep 0.05; done) > /dev/null 2>&1 & echo started")
        self.assertEqual(shell.wait(20), 0)
        with self.assertRaises(subprocess.TimeoutExpired):
            hold.wait(0.5)
        open(gate, "w").close()
        self.assertEqual(hold.wait(20), 0)

    def test_a_server_left_in_the_background_keeps_the_lock_only_so_long(self):
        hold = self.hold(seconds=0.3)
        shell = self.shell("sleep 100 > /dev/null 2>&1 & echo $!")
        self.assertEqual(hold.wait(20), 0)
        os.kill(int(shell.communicate()[0]), signal.SIGKILL)

    def test_a_series_that_has_left_the_line_gets_no_lock(self):
        trial_rig.once(self.ticket + ".took", {})
        with mock.patch.dict(os.environ, RIG_ROOT=self.dir):
            trial_rig.hold(self.ticket, 60, None)  # it looks at no clock: it is over at once
        self.assertIsNone(trial_rig.said(self.path + ".answer"))

    def test_what_an_ended_agent_left_in_the_background_keeps_the_lock_a_short_time(self):
        clock, seconds = Clock(), 600
        trial_rig.put(self.path + ".pid", "7")
        trial_rig.put(self.path + ".done", "")
        for left in (None, 100, 0):  # when the agent ends
            with self.subTest(left), mock.patch.object(trial_rig, "group_alive", lambda pid: True):
                turn = trial_rig.Turn(self.path, 0)
                if left is not None:
                    clock.at[left] = [lambda: trial_rig.put(self.path + ".left", "")]
                clock.now = 0
                while not turn.over(clock.now, seconds):
                    clock.sleep(1)
                self.assertEqual(clock.now, {None: seconds, 100: 100, 0: trial_rig.AFTER_S}[left])
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.path + ".left")

    def test_a_hold_lasts_until_the_last_of_its_tests_has_ended(self):
        other = os.path.join(self.dir, "b", "001")
        os.makedirs(os.path.dirname(other))
        trial_rig.put(other + ".asked", "")
        hold, shell = self.hold(), self.shell("sleep 100")
        until(lambda: trial_rig.said(other + ".answer"))
        trial_rig.put(other + ".done", "")
        with self.assertRaises(subprocess.TimeoutExpired):
            hold.wait(0.5)
        os.killpg(shell.pid, signal.SIGKILL)
        shell.wait(20)
        self.assertEqual(hold.wait(20), 0)

    def test_a_killed_or_replaced_shell_gives_the_lock_back(self):
        for command, kill in (("sleep 100", True), ("exec sleep 0.2", False), ("exit 3", False)):
            with self.subTest(command):
                self.ask()
                hold, shell = self.hold(), self.shell(command)
                until(lambda: os.path.exists(self.path + ".pid"))
                if kill:
                    os.killpg(shell.pid, signal.SIGKILL)
                shell.wait(20)
                self.assertEqual(hold.wait(20), 0)

    def test_a_command_that_never_starts_gives_the_lock_back_and_cannot_start_later(self):
        clock = Clock()
        with mock.patch.dict(os.environ, RIG_ROOT=self.dir):
            trial_rig.hold(self.ticket, 600, clock)
        self.assertEqual(round(clock.now), trial_rig.START_S)
        shell = self.shell("echo ran")
        self.assertEqual((shell.communicate()[0], shell.returncode), ("", 75))

    def test_a_test_whose_agent_has_ended_is_ended(self):
        hold = self.hold()
        shell = self.shell("sleep 100; echo more")
        until(lambda: os.path.exists(self.path + ".pid") and read(self.path + ".pid").strip())
        trial.stop_test(self.path)
        self.assertEqual(shell.wait(20), -signal.SIGTERM)
        self.assertEqual(hold.wait(20), 0)

    def test_only_the_jobs_own_shell_is_ended(self):
        other = subprocess.Popen(["sleep", "100"], start_new_session=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        trial_rig.put(self.path + ".pid", str(other.pid))  # an agent can write there
        trial.stop_test(self.path)
        with self.assertRaises(subprocess.TimeoutExpired):
            other.wait(0.3)

    @unittest.skipUnless(sys.platform == "darwin" and os.path.isfile(REAL_RIG), "rig.py isn't on this machine")
    def test_the_real_rig_on_a_lock_of_its_own(self):
        rig = script(os.path.join(self.dir, "rig.sh"), f'#!/bin/bash\nexec /usr/bin/python3 "{REAL_RIG}" "$@"\n')
        env = dict(os.environ, RIG_ROOT=self.dir, RIG_CPU="99", RIG_IO="9999", SHELL="/bin/bash")
        env.pop("RIG_JOB", None)
        with mock.patch.object(trial, "RIG", rig), mock.patch.dict(os.environ, env, clear=True):
            series = trial.Series(os.path.join(self.dir, "out"))
            r, s = {"why": ""}, {"why": ""}
            os.makedirs(os.path.join(self.dir, "b"))
            both = [threading.Thread(target=series.score, args=(
                {"name": n, "score": f"{HELD} && sleep 1", "score_limit": 30, "score_lock": True, "env": {}}, self.dir,
                os.path.join(self.dir, n), x)) for n, x in (("a", r), ("b", s))]
            for t in both:
                t.start()
            for t in both:
                t.join()
            holds = series.place.close()
            # in line behind somebody else's run, and out of it again
            with open(os.path.join(self.dir, ".rig.lock"), "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                line = trial.Line(series, "c")
                trial_rig.put(trial_rig.new_job(line.box, {"command": "x"}) + ".asked", "")
                line.look(0)
                left = series.place.holds[-1]["rig"]
                until(lambda: "waiting..." in read(os.path.join(series.logs, "tests-002.out")))
                line.close()
                series.place.look()
                self.assertEqual(left.wait(20), -signal.SIGTERM)
        self.assertTrue(r["passed"] and s["passed"], (r, s))  # the lock was held, by the job each command carried
        self.assertEqual([h["tag"] for h in holds], ["tests-001"])
        self.assertTrue(holds[0]["held"] >= 3 and r["score_waited"] >= 2, (r, holds))  # rig.py first looks at the machine for 2 s
        self.assertRegex(holds[0]["verdict"], "^RIG_C")


class Usage(unittest.TestCase):
    def test_help_and_a_missing_file(self):
        for args, code in ((["--help"], 0), (["/nonexistent.json", "--out", "x"], 2)):
            with self.subTest(args), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                    mock.patch.dict(os.environ):
                os.environ.pop("RIG_JOB", None)
                with self.assertRaises(SystemExit) as stopped:
                    trial.main(args)
                self.assertEqual(stopped.exception.code, code)


if __name__ == "__main__":
    unittest.main()
