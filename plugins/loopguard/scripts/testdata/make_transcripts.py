#!/usr/bin/env python3
"""Writes the session transcripts test_loopguard.py replays, in Claude Code's own transcript format (one JSON object
per line: the assistant's tool_use, then a user entry with its tool_result and toolUseResult, as a real session's
.jsonl has them). Run it again after changing a scenario: python3 make_transcripts.py

  loop.jsonl        a real loop: the same test keeps failing (some runs piped through tail) while calc.py is
                    edited again and again, then finally passes
  tdd.jsonl         normal red-then-green work: a test fails once or twice, then passes, several times over
  flaky.jsonl       a flaky test that fails and passes on the next run, three times over
  polling.jsonl     commands whose non-zero exit is an answer: CI still running, test -f, git diff --exit-code,
                    ls of a missing folder, a grep that finds nothing, reading a test log
  edits.jsonl       an edit undone and made again, five times in all
  same_error.jsonl  three different commands that fail with the same missing-module error
The four kinds a replay over the owner's sessions stopped on (21 December), with their details made up:
  refused.jsonl     seven edits of one file sent together, all refused because it wasn't read first, then a Read
                    and the edits work: no loop
  known_fail.jsonl  two tests that already failed before the change, run again on the old code and on other
                    Pythons to show it, with a note written outside the project in between: a note, no stop
  progress.jsonl    new tests written through Bash (a script that rewrites the files): each run fails somewhere
                    new, then all pass: a note, no stop
  outage.jsonl      GitHub refuses every push, retried five ways: a stop
The two kinds 0.2.0 adds, in the shapes the owner's transcripts have them (`gh pr checks` rows, a background
`gh pr checks --watch` read from its output file, Claude Code's stop_hook_summary entries), with made-up names:
  ci_loop.jsonl     one check fails on a pull request push after push: looked at again, rerun, and read from a
                    background watch's output, each run counts once; a note at the 3rd run, a stop at the 5th,
                    then it passes
  ci_fine.jsonl     no loop: a check GitHub found no runner for (its annotation read), the same check failing on
                    three different pull requests, and CI still running (exit 8)
  stop_loop.jsonl   a Stop hook blocks the turn's end with the same message five times while the session tries
                    fixes (tool calls) in between: a note at the 3rd, a stop at the 5th
  stop_fine.jsonl   no loop: a Stop hook that blocks once per turn and lets the next end pass, over several turns,
                    and one whose message changes as the session answers it
"""
import itertools, json, os

HERE = os.path.dirname(os.path.abspath(__file__))
CWD = "/home/user/proj"
_ids = itertools.count(1)


class Session:
    def __init__(self, name, prompt):
        self.name, self.lines, self.parent = name, [], None
        self.sid = f"0000000{len(name)}-test-{name}"
        self.t = 0
        self.entry("user", {"role": "user", "content": prompt})

    def entry(self, kind, message, **extra):
        self.t += 7
        uid = f"{self.name}-{next(_ids):04d}"
        e = {"parentUuid": self.parent, "isSidechain": False, "type": kind, "message": message, "uuid": uid,
             "timestamp": f"2026-12-18T10:{self.t // 60 % 60:02d}:{self.t % 60:02d}.000Z", "sessionId": self.sid,
             "cwd": CWD, "version": "2.1.353", "gitBranch": "fix-branch", "userType": "external",
             "entrypoint": "cli"}
        e.update(extra)
        if message is None:  # an attachment has none
            del e["message"]
        self.lines.append(e)
        self.parent = uid
        return uid

    def say(self, text):
        self.entry("assistant", {"role": "assistant", "type": "message", "model": "claude-opus-5-5",
                                 "content": [{"type": "text", "text": text}]})

    def call(self, name, inp, result, error=False, tur=None):
        tid = f"toolu_{self.name}{next(_ids):05d}"
        a = self.entry("assistant", {"role": "assistant", "type": "message", "model": "claude-opus-5-5",
                                     "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]})
        block = {"tool_use_id": tid, "type": "tool_result", "content": result}
        if error:
            block["is_error"] = True
        self.entry("user", {"role": "user", "content": [block]}, sourceToolAssistantUUID=a,
                   toolUseResult=("Error: " + result) if error else tur)

    def bash(self, command, stdout="", code=0, stderr="", extra=None):
        if code:
            self.call("Bash", {"command": command, "description": "Run it"},
                      f"Exit code {code}\n{stdout}{stderr}".rstrip(), error=True)
        else:
            tur = {"stdout": stdout, "stderr": stderr, "interrupted": False, "isImage": False,
                   "noOutputExpected": False}
            tur.update(extra or {})
            self.call("Bash", {"command": command, "description": "Run it"}, stdout or "(Bash completed with no output)",
                      tur=tur)

    def edit(self, path, old, new):
        full = f"{CWD}/{path}"
        self.call("Edit", {"file_path": full, "old_string": old, "new_string": new},
                  f"The file {full} has been updated successfully.",
                  tur={"filePath": full, "oldString": old, "newString": new, "replaceAll": False})

    def write(self, path, content):
        full = path if path.startswith("/") else f"{CWD}/{path}"
        self.call("Write", {"file_path": full, "content": content}, f"File created successfully at: {full}",
                  tur={"type": "create", "filePath": full, "content": content})

    def batch(self, name, inputs, results, error=True):
        """Several calls sent together in one message, as Claude Code does for independent edits."""
        tids = [f"toolu_{self.name}{next(_ids):05d}" for _ in inputs]
        a = self.entry("assistant", {"role": "assistant", "type": "message", "model": "claude-opus-5-5",
                                     "content": [{"type": "tool_use", "id": t, "name": name, "input": i}
                                                 for t, i in zip(tids, inputs)]})
        for t, r in zip(tids, results):
            block = {"tool_use_id": t, "type": "tool_result", "content": r}
            if error:
                block["is_error"] = True
            self.entry("user", {"role": "user", "content": [block]}, sourceToolAssistantUUID=a,
                       toolUseResult="Error: " + r if error else None)

    def read(self, path):
        full = f"{CWD}/{path}"
        self.call("Read", {"file_path": full}, "     1\tdef divide(a, b):\n     2\t    return a / b\n",
                  tur={"type": "text", "file": {"filePath": full}})

    def bash_bg(self, command, task):
        """A command started in the background: the call returns at once, and says where its output goes."""
        out = (f"Command running in background with ID: {task}. Output is being written to: "
               f"/tmp/claude-501/-home-user-proj/{self.sid}/tasks/{task}.output. You will be notified when it "
               "completes.")
        tid = f"toolu_{self.name}{next(_ids):05d}"
        a = self.entry("assistant", {"role": "assistant", "type": "message", "model": "claude-opus-5-5",
                                     "content": [{"type": "tool_use", "id": tid, "name": "Bash",
                                                  "input": {"command": command, "run_in_background": True}}]})
        self.entry("user", {"role": "user", "content": [{"tool_use_id": tid, "type": "tool_result", "content": out}]},
                   sourceToolAssistantUUID=a, toolUseResult={"stdout": "", "stderr": "", "interrupted": False,
                                                             "isImage": False, "backgroundTaskId": task})

    def turn_end(self, *blocks):
        """The end of a turn, as Claude Code records it: a stop_hook_summary entry with the messages Stop hooks
        blocked it with (none: the turn ended), and for each block the attachment and the feedback the session gets."""
        self.say("Done." if not blocks else "Here is where it stands.")
        self.t += 7
        uid = f"{self.name}-{next(_ids):04d}"
        e = {"parentUuid": self.parent, "isSidechain": False, "type": "system", "subtype": "stop_hook_summary",
             "hookCount": 4, "hookInfos": [{"command": f"command hook {n}"} for n in (1, 2, 3)] + [{"command": "callback"}],
             "hookErrors": list(blocks), "failedHookErrorIndexes": [], "hookAdditionalContext": [],
             "preventedContinuation": False, "stopReason": "", "hasOutput": bool(blocks), "level": "suggestion",
             "timestamp": f"2026-12-18T10:{self.t // 60 % 60:02d}:{self.t % 60:02d}.000Z", "uuid": uid,
             "toolUseID": f"stop-{uid}", "userType": "external", "entrypoint": "cli", "cwd": CWD,
             "sessionId": self.sid, "version": "2.1.353", "gitBranch": "fix-branch"}
        self.lines.append(e)
        self.parent = uid
        for b in blocks:
            self.entry("attachment", None, attachment={
                "type": "hook_blocking_error", "hookName": "Stop", "hookEvent": "Stop",
                "blockingError": {"blockingError": b, "command": "command hook 3"}})
            self.entry("user", {"role": "user", "content": "Stop hook feedback:\n" + b}, isMeta=True, rowSource="hook",
                       hookText=True, hookFeedback={"event": "Stop", "text_at": 20})

    def prompt(self, text):
        self.entry("user", {"role": "user", "content": text})

    def save(self):
        with open(os.path.join(HERE, self.name + ".jsonl"), "w", encoding="utf-8", newline="\n") as f:
            for e in self.lines:
                f.write(json.dumps(e) + "\n")


def pytest_fail(test, err, passed=4):
    return (f"....F\n=================================== FAILURES ===================================\n"
            f"E       {err}\n=========================== short test summary info ============================\n"
            f"FAILED {test} - {err}\n1 failed, {passed} passed in 0.06s")


def loop():
    s = Session("loop", "divide() should return None for a zero divisor instead of raising")
    test, err = "tests/test_calc.py::test_divide_by_zero", "ZeroDivisionError: division by zero"
    s.bash(f"cd {CWD} && python3 -m pytest tests/test_calc.py -q 2>&1 | tail -15", pytest_fail(test, err))
    s.read("src/calc.py")
    s.edit("src/calc.py", "    return a / b", "    if b == 0:\n        return None\n    return a / b")
    s.bash("python3 -m pytest tests/test_calc.py -x -q", pytest_fail(test, err), code=1)
    s.say("Still failing. The test may import a different calc module.")
    s.edit("src/calc.py", "    if b == 0:", "    if not b:")
    s.bash("python3 -m pytest tests/test_calc.py -q 2>&1 | tail -30", pytest_fail(test, err))  # 3rd: note
    s.edit("src/calc.py", "    if not b:", "    if b == 0 or b == 0.0:")
    s.bash("python -m pytest tests/test_calc.py -q", pytest_fail(test, err), code=1)
    s.edit("tests/test_calc.py", "assert divide(1, 0) is None", "assert calc.divide(1, 0) is None")
    s.bash("python3 -m pytest tests/test_calc.py -q --tb=short", pytest_fail(test, err), code=1)  # 5th: stop
    s.bash("pip show calc 2>&1 | head -3", "Name: calc\nVersion: 0.1.0\nLocation: /usr/lib/python3/site-packages")
    s.bash("pip install -e . -q", "")
    s.bash("python3 -m pytest tests/test_calc.py -q", "......\n6 passed in 0.05s")
    s.save()


def tdd():
    s = Session("tdd", "add a slugify() helper, test first")
    s.write("tests/test_slug.py", "from slug import slugify\n\ndef test_spaces():\n    assert slugify('a b') == 'a-b'\n")
    s.bash("python3 -m pytest tests/test_slug.py -q",
           "E   ImportError: cannot import name 'slugify' from 'slug'\n1 error in 0.03s", code=2)
    s.write("src/slug.py", "def slugify(s):\n    return s.replace(' ', '-')\n")
    s.bash("python3 -m pytest tests/test_slug.py -q", ".\n1 passed in 0.01s")
    s.edit("tests/test_slug.py", "== 'a-b'\n", "== 'a-b'\n\ndef test_case():\n    assert slugify('A B') == 'a-b'\n")
    s.bash("python3 -m pytest tests/test_slug.py -q 2>&1 | tail -5",
           pytest_fail("tests/test_slug.py::test_case", "AssertionError: assert 'A-B' == 'a-b'", passed=1))
    s.edit("src/slug.py", "return s.replace", "return s.lower().replace")
    s.bash("python3 -m pytest tests/test_slug.py -q", ".F\nFAILED tests/test_slug.py::test_case - NameError: "
           "name 'lowr' is not defined\n1 failed, 1 passed in 0.02s", code=1)
    s.edit("src/slug.py", "s.lower()", "s.strip().lower()")
    s.bash("python3 -m pytest tests/test_slug.py -q", "..\n2 passed in 0.01s")
    s.bash("ruff check src tests", "All checks passed!")
    s.edit("tests/test_slug.py", "'a-b'\n", "'a-b'\n\ndef test_dashes():\n    assert slugify('a  b') == 'a-b'\n")
    s.bash("python3 -m pytest tests/test_slug.py -q", pytest_fail("tests/test_slug.py::test_dashes",
                                                                  "AssertionError: assert 'a--b' == 'a-b'", 2), code=1)
    s.edit("src/slug.py", "return s.strip().lower().replace(' ', '-')",
           "return '-'.join(s.strip().lower().split())")
    s.bash("python3 -m pytest tests/test_slug.py -q", "...\n3 passed in 0.01s")
    s.bash("git add -A && git commit -q -m 'slugify' && git push -q origin fix-branch", "")
    s.save()


def flaky():
    s = Session("flaky", "the fetch tests sometimes fail on CI; see if they pass here")
    test, err = "tests/test_fetch.py::test_retry", "ConnectionResetError: [Errno 104] Connection reset by peer"
    for _ in range(3):
        s.bash("python3 -m pytest tests/test_fetch.py -q", pytest_fail(test, err, 7), code=1)
        s.say("Looks flaky; running it again.")
        s.bash("python3 -m pytest tests/test_fetch.py -q", "........\n8 passed in 1.20s")
    s.bash("python3 -m pytest tests/test_fetch.py -q -p no:randomly", pytest_fail(test, err, 7), code=1)
    s.bash("python3 -m pytest tests/test_fetch.py -q -p no:randomly", pytest_fail(test, err, 7), code=1)
    s.bash("python3 -m pytest tests/test_fetch.py -q -p no:randomly", "........\n8 passed in 1.10s")
    s.save()


def polling():
    s = Session("polling", "wait for CI on the PR, then check the build output")
    for _ in range(4):
        s.bash("gh pr checks 41", "build\tpending\t0\thttps://github.com/acme/widgets/actions/runs/1\n"
                                  "tests\tpending\t0\thttps://github.com/acme/widgets/actions/runs/2", code=8)
        s.bash("sleep 60", "")
    s.bash("gh pr checks 41", "build\tpass\t1m2s\ttests\tpass\t3m1s")
    for _ in range(3):
        s.bash("test -f dist/app.js && echo built", "", code=1)
        s.bash("ls build/", "ls: cannot access 'build/': No such file or directory", code=2)
        s.bash("git diff --exit-code src/", "diff --git a/src/app.py b/src/app.py", code=1)
        s.bash('grep -rn "TODO" src', "", extra={"returnCodeInterpretation": "No matches found",
                                                 "exitMeaning": "no_match"})
        s.bash("cat pytest.log | tail -5", "FAILED tests/test_api.py::test_list - KeyError: 'items'\n"
                                           "1 failed, 30 passed in 2.10s")
    s.save()


def edits():
    s = Session("edits", "requests time out against the staging server")
    s.edit("src/settings.py", "TIMEOUT = 10", "TIMEOUT = 30")
    s.bash("make check", "ok\nall checks passed")
    s.edit("src/settings.py", "TIMEOUT = 30", "TIMEOUT = 10")
    s.bash("make check", "ok")
    s.edit("src/settings.py", "TIMEOUT = 10", "TIMEOUT = 30")  # made again
    s.bash("make check", "ok")
    s.edit("src/settings.py", "TIMEOUT = 30", "TIMEOUT = 10")
    s.edit("src/client.py", "retries=0", "retries=3")
    s.edit("src/settings.py", "TIMEOUT = 10", "TIMEOUT = 30")  # a 3rd time: note
    s.bash("make check", "ok")
    s.edit("src/settings.py", "TIMEOUT = 30", "TIMEOUT = 10")
    s.edit("src/settings.py", "TIMEOUT = 10", "TIMEOUT = 30")  # a 4th time
    s.edit("src/settings.py", "TIMEOUT = 30", "TIMEOUT = 10")
    s.edit("src/settings.py", "TIMEOUT = 10", "TIMEOUT = 30")  # a 5th time: stop
    s.save()


def same_error():
    s = Session("same_error", "the app won't start")
    err = "Traceback (most recent call last):\n  File \"/home/user/proj/app.py\", line 3, in <module>\n" \
          "    import yaml\nModuleNotFoundError: No module named 'yaml'"
    s.bash("python3 app.py", err, code=1)
    s.edit("requirements.txt", "requests\n", "requests\npyyaml\n")
    s.bash("python3 -m app.cli serve --port 8080", err.replace("app.py", "app/cli.py"), code=1)
    s.bash("pip install -q -r requirements.txt 2>&1 | tail -2",
           "ERROR: Could not find a version that satisfies the requirement pyyaml (from versions: none)")
    s.bash("python3 scripts/migrate.py --dry-run", err.replace("app.py", "scripts/migrate.py"), code=1)  # note
    s.save()


def refused():
    s = Session("refused", "add a --cameras option to the configurator")
    s.read("src/writer.py")
    s.write("src/writer.py", "def write(frames):\n    return len(frames)\n")
    full = f"{CWD}/src/config.py"
    edits = [{"file_path": full, "old_string": f"opt{n} = None", "new_string": f"opt{n} = 1"} for n in range(7)]
    refusal = ("<tool_use_error>File has not been read yet. Read it first before writing to it.</tool_use_error>")
    s.batch("Edit", edits, [refusal] * 7)
    s.read("src/config.py")
    for n in range(3):
        s.edit("src/config.py", f"opt{n} = None", f"opt{n} = 1")
    s.bash("python3 -m pytest -q 2>&1 | tail -3", "32 passed in 1.20s")
    s.save()


def known_fail():
    s = Session("known_fail", "make export handle chunked files")
    known = ("FAILED tests/io/test_cli.py::test_export_csv_chunked_error - AssertionError: assert 'x' in ''\n"
             "FAILED tests/io/test_cli.py::test_export_dlc_chunked_error - AssertionError: assert 'x' in ''\n"
             "2 failed, 210 passed in 41.2s")
    s.edit("src/export.py", "chunk = None", "chunk = 1000")
    s.bash("python3 -m pytest tests/io -q 2>&1 | tail -3", known)
    s.say("Two failures. Checking whether they were there before this change.")
    s.write("/home/user/notes/side-session.md", "two failures in test_cli; checking the base\n")
    s.bash("cd /tmp/base-checkout && python3 -m pytest tests/io -q 2>&1 | tail -3", known)
    s.bash("python3.10 -m pytest tests/io -q 2>&1 | tail -3", known)
    s.say("The base has the same 2 failures on both Pythons, so they aren't from this change.")
    s.bash("python3.12 -m pytest tests/io -q 2>&1 | tail -3", known)
    s.write("/home/user/notes/side-session.md", "same 2 failures on the base: not ours\n")
    s.bash("cd /tmp/base-checkout && python3.10 -m pytest tests/io -q 2>&1 | tail -3", known)  # the 5th
    s.bash("git commit -qam 'export: chunked files'", "")
    s.save()


def progress():
    s = Session("progress", "flag the hard moments in a live log")
    def rewrite(path, old, new):
        return (f"python3 - <<'EOF'\np = '{path}'\ns = open(p).read()\ns = s.replace({old!r}, {new!r})\n"
                f"open(p, 'w').write(s)\nEOF\npython3 -m pytest -q tests/test_flags.py 2>&1 | tail -4")
    def fails(test, err):
        return f"FAILED tests/test_flags.py::{test} - {err}\n1 failed, 8 passed in 0.9s"
    s.bash(rewrite("tests/test_flags.py", "# tests", "def test_each_planted_mistake_is_flagged(): ..."),
           fails("test_each_planted_mistake_is_flagged", "AssertionError: assert 2 == 3"))
    s.bash(rewrite("src/flags.py", "> 2", ">= 2"),
           fails("test_each_planted_mistake_is_flagged", "AssertionError: assert 2 == 3"))
    s.say("Expected: the planted jump moved only the 3D points. I'll move the detections too.")
    s.bash(rewrite("tests/test_flags.py", "+= 200", "+= 200; det += 200"),
           fails("test_each_planted_mistake_is_flagged", "AssertionError: assert 2 == 3"))  # 3rd: a note
    s.say("The swap also showed up as two jumps. A swap now takes precedence over jumps in the same set.")
    s.bash(rewrite("src/flags.py", "jumps + swaps", "swaps or jumps"),
           fails("test_the_sample_takes_every_reason", "AssertionError: assert 7 == 9"))
    s.say("Only 7 distinct hard moments exist in the test log; the rest of the budget is random, as intended.")
    s.bash(rewrite("tests/test_flags.py", "== 9", "== 7"),  # the 5th failure since it last passed
           fails("test_a_small_budget_goes_to_the_first_reasons", "AssertionError: assert 'jump' == 'swap'"))
    s.bash("sed -i 's/budget=2/budget=3/' tests/test_flags.py && python3 -m pytest -q tests/test_flags.py 2>&1 | "
           "tail -4", "9 passed in 0.9s")
    s.save()


def outage():
    s = Session("outage", "commit the status line and open the pull request")
    rejected = ("remote: fatal error in commit_refs_rules\nTo https://github.com/acme/widgets.git\n"
                " ! [remote rejected] status-line -> status-line (failure)\n"
                "error: failed to push some refs to 'https://github.com/acme/widgets.git'")
    s.bash("git add -A && git commit -qm 'One status line' && git push -u origin status-line", rejected, code=1)
    s.bash("git push -u origin status-line 2>&1 | tail -8", rejected)
    s.bash("sleep 20; git push -u origin status-line 2>&1 | tail -4", rejected)  # 3rd: a note
    s.bash("curl -s https://www.githubstatus.com/api/v2/status.json | head -c 300; echo; "
           "git push -u origin status-line 2>&1 | tail -4", '{"status":{"indicator":"none"}}\n' + rejected)
    s.say("Every push is refused. Checking whether it refuses a plain copy of dev too.")
    s.bash("git push origin origin/dev:refs/heads/push-probe 2>&1 | tail -4", rejected)  # 5th: a stop
    s.save()


REPO = "acme/widgets"


def checks(run, states, jobs_from=1000):
    """`gh pr checks` rows, as gh prints them when not on a terminal: name, state, elapsed, link, description."""
    return "".join(f"{name}\t{state}\t{'0' if state == 'pending' else '2m10s'}\t"
                   f"https://github.com/{REPO}/actions/runs/{run}/job/{jobs_from + n}\t\n"
                   for n, (name, state) in enumerate(states))


def ci_states(macos, run):
    return [("ruff", "pass"), ("tests", "pass"), ("tests-windows", "pass"), ("tests-macos", macos)]


def ci_loop():
    s = Session("ci_loop", "fix the macOS-only failure in the config tests and get PR 84 green")
    fail_log = "FAILED tests/test_config.py::test_paths - AssertionError: '/var/folders/x' != '/tmp/x'"
    run = 50000001
    s.edit("src/config.py", "tmp = gettempdir()", "tmp = os.path.realpath(gettempdir())")
    s.bash("git commit -qam 'config: real temp path' && git push -q", "")
    s.bash_bg("gh pr checks 84 --watch --interval 30 2>&1 | tail -8", "b1watch")
    s.prompt("<task-notification><task-id>b1watch</task-id><status>completed</status></task-notification>")
    s.bash(f"cat /tmp/claude-501/-home-user-proj/{s.sid}/tasks/b1watch.output",
           checks(run, ci_states("fail", run), 2000))                                   # run 1 fails
    s.bash(f"gh run view {run} --log-failed | grep FAILED", fail_log)
    s.edit("tests/test_config.py", "assert p == '/tmp/x'", "assert p == os.path.realpath('/tmp/x')")
    s.bash("git commit -qam 'test: compare real paths' && git push -q", "")
    s.bash("gh pr checks 84", checks(run + 10, ci_states("pending", run + 10), 3000), code=8)  # still running
    s.bash("gh pr checks 84", checks(run + 10, ci_states("fail", run + 10), 3000), code=1)     # run 2 fails
    s.bash("gh pr checks 84 2>&1 | grep fail", checks(run + 10, [("tests-macos", "fail")], 3003))  # the same run again
    s.say("Run 2 failed the same way. Rerunning in case it's flaky.")
    s.bash(f"gh run rerun {run + 10} --failed", "")
    s.bash("gh pr checks 84", checks(run + 10, [("tests-macos", "fail")], 3100), code=1)  # the rerun: still run 2
    s.edit("src/config.py", "os.path.realpath(gettempdir())", "os.path.realpath(tempfile.gettempdir())")
    s.bash("git commit -qam 'config: tempfile' && git push -q", "")
    s.bash("gh pr checks 84 --watch 2>&1 | tail -5", checks(run + 20, ci_states("fail", run + 20), 4000))  # 3rd: note
    s.edit("tests/test_config.py", "os.path.realpath('/tmp/x')", "os.path.realpath(tempfile.gettempdir())")
    s.bash("git commit -qam 'test: same temp dir' && git push -q", "")
    s.bash("gh pr checks 84", checks(run + 30, ci_states("fail", run + 30), 5000), code=1)   # 4th
    s.edit("src/config.py", "tempfile.gettempdir()", "tempfile.gettempdir().rstrip('/')")
    s.bash("git commit -qam 'config: strip' && git push -q", "")
    s.bash("gh pr checks 84 --json name,state,link",
           json.dumps([{"link": f"https://github.com/{REPO}/actions/runs/{run + 40}/job/{6000 + n}", "name": name,
                        "state": "FAILURE" if state == "fail" else "SUCCESS"}
                       for n, (name, state) in enumerate(ci_states("fail", run + 40))]), code=1)   # 5th: stop
    s.say("tests-macos has failed on 5 pushes. Stopping to ask.")
    s.prompt("The runner's /tmp is a symlink: resolve both sides.")
    s.edit("tests/test_config.py", "tempfile.gettempdir())", "tempfile.gettempdir()).resolve()")
    s.bash("git commit -qam 'test: resolve both sides' && git push -q", "")
    s.bash("gh pr checks 84", checks(run + 50, ci_states("pass", run + 50), 7000))           # passes: cleared
    s.save()


def ci_fine():
    s = Session("ci_fine", "watch the open pull requests and rerun anything GitHub didn't start")
    run = 51000001
    for n in range(3):  # tests-macos finds no runner on three pushes; the session reads each one's annotation
        r = run + 10 * n
        s.bash("gh pr checks 90", checks(r, ci_states("fail", r), 8000 + 10 * n), code=1)
        s.bash(f"gh api repos/{REPO}/check-runs/{8003 + 10 * n}/annotations --jq '.[] | .annotation_level+\": \"+.message'",
               "failure: The job was not acquired by Runner of type hosted even after multiple attempts\n"
               "notice: Due to capacity constraints, jobs targeting macOS arm64 runners may experience long queue times")
        s.bash(f"gh run rerun {r} --failed", "")
        s.bash("git commit -qam 'docs: wording' --allow-empty && git push -q", "")
    for pr, r in ((91, 52000001), (92, 52000011), (93, 52000021)):  # one check failing on three pull requests
        s.bash(f"gh pr checks {pr} --repo {REPO} 2>&1 | head -12", checks(r, ci_states("fail", r), 9000 + pr * 10))
    for _ in range(3):  # CI still running
        s.bash("gh pr checks 94", checks(53000001, ci_states("pending", 53000001), 9500), code=8)
    s.save()


REFUSED = ("agentops refused the saved review record /home/user/.claude/architect/pending/sess-1/20261219T0912.json: "
           "no registry: run `agentops init --remote <git url>` first Fix the file, then run: python3 agentops.py "
           "event review.run --data-file /home/user/.claude/architect/pending/sess-1/20261219T0912.json")


def stop_loop():
    s = Session("stop_loop", "review the plan with the architect, then build it")
    s.bash("python3 ~/.claude/plugins/cache/x/agentops/0.1.20/skills/ops/scripts/agentops.py event review.run "
           "--data-file /tmp/review.json", "Not recorded yet, but saved: it will be recorded when this turn ends.")
    s.turn_end(REFUSED)                                             # 1
    s.bash("ls ~/.claude/architect/pending/sess-1/", "20261219T0912.json")
    s.turn_end(REFUSED)                                             # 2
    s.bash("mv ~/.claude/architect/pending/sess-1/20261219T0912.json /tmp/", "", code=1,
           stderr="Moving the record aside was refused as tampering with oversight")
    s.turn_end(REFUSED)                                             # 3: a note at the next tool call
    s.bash("python3 ~/.claude/plugins/cache/x/agentops/0.1.20/skills/ops/scripts/agentops.py status",
           "no registry: run `agentops init --remote <git url>` first")
    s.turn_end(REFUSED)                                             # 4
    s.say("I can't record the review without a registry. Do you have a registry URL?")
    s.turn_end(REFUSED)                                             # 5: a stop at the next turn end or tool call
    s.bash("echo waiting", "waiting")
    s.save()


def stop_fine():
    s = Session("stop_fine", "tidy the README and wrap up")
    lab = ("Your last message reads like a wrap-up: check for open in-lab steps. If a step needs the owner there in "
           "person, add the `In the lab:` list. If none does, add nothing. Then stop, without writing anything more.")
    for n in range(4):  # the in-lab check blocks the first end of each turn, then lets it end
        s.edit("README.md", f"step {n}", f"step {n + 1}")
        s.turn_end(lab)
        s.turn_end()
        s.prompt(f"next: section {n + 2}")
    for left in ("R1.T2, R1.U2", "R1.U2", "R1.U2"):  # the architect's ask shrinks as findings get answers
        s.turn_end(f"The architect review's record is saved, not recorded yet: findings {left} have no answer in "
                   "your messages. Write the Executor response now.")
        s.bash("git status --short", " M README.md")
    s.turn_end()
    s.save()


if __name__ == "__main__":
    for make in (loop, tdd, flaky, polling, edits, same_error, refused, known_fail, progress, outage, ci_loop,
                 ci_fine, stop_loop, stop_fine):
        make()
