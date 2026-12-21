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


if __name__ == "__main__":
    for make in (loop, tdd, flaky, polling, edits, same_error, refused, known_fail, progress, outage):
        make()
