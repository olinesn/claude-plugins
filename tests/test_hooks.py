#!/usr/bin/env python3
"""Runs every plugin's hooks the way Claude Code does, in a throwaway HOME. Run: python3 tests/test_hooks.py

Each SessionStart command must exit 0, and each plugin with a SessionStart hook must print something, since that
output is the rule the session gets. Every other hook must exit 0 on an empty event and print nothing or JSON."""
import glob, json, os, re, subprocess, sys, tempfile, time, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGINS = sorted(glob.glob(os.path.join(ROOT, "plugins", "*", "hooks", "hooks.json")))
# The shell Claude Code runs a hook's command in: sh or bash, and Git Bash on Windows (HOOK_TEST_BASH names its
# bash.exe there, since a bare "bash" can find WSL's in System32 first)
BASH = os.environ.get("HOOK_TEST_BASH", "bash")
LAUNCHER = 'sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh" '


def run(command, plugin_root, home, stdin="{}", path=None, **extra):
    env = dict(os.environ, CLAUDE_PLUGIN_ROOT=plugin_root, HOME=home, USERPROFILE=home,
               AGENTOPS_HOME=os.path.join(home, ".agentops"))
    for k in ("PR_STANDARDS_HOME", "AGENTOPS_REGISTRY", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_REMOTE",
              "CLAUDE_CODE_REMOTE_SESSION_ID", "PLUGINS_PYTHON", "OS"):
        env.pop(k, None)
    if os.name == "nt":
        env["OS"] = "Windows_NT"
    if path:
        env["PATH"] = path + os.pathsep + env["PATH"]
    env.update(extra)
    return subprocess.run([BASH, "-c", command], env=env, input=stdin, capture_output=True, text=True,
                          cwd=home, timeout=60)


def fake_bin(home, python3_runs, python_runs):
    """A folder to put first on PATH, with a python3 and a python that each note their call in calls.log, then either
    run this Python or fail as the Microsoft Store's shortcut does (exit 9009, which a shell sees as 49)."""
    d = os.path.join(home, "bin")
    os.makedirs(d, exist_ok=True)
    log = os.path.join(home, "calls.log")
    for name, runs in (("python3", python3_runs), ("python", python_runs)):
        body = f"exec '{sys.executable}' \"$@\"" if runs else \
            "echo 'Python was not found; run without arguments to install from the Microsoft Store' >&2; exit 49"
        with open(os.path.join(d, name), "w", newline="\n") as f:
            f.write(f"#!/bin/sh\necho {name} \"$*\" >> '{log}'\n{body}\n")
        os.chmod(os.path.join(d, name), 0o755)
    return d, log


def calls(log):
    return open(log).read().splitlines() if os.path.exists(log) else []


def python_hooks():
    """(plugin root, event, command) for each hook that runs a Python script."""
    out = []
    for path in PLUGINS:
        root = os.path.dirname(os.path.dirname(path))
        for event, groups in json.load(open(path))["hooks"].items():
            for g in groups:
                for h in g["hooks"]:
                    if ".py" in h["command"]:
                        out.append((root, event, h["command"]))
    return out


class Hooks(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def test_found_the_plugins_with_hooks(self):
        names = [os.path.basename(os.path.dirname(os.path.dirname(p))) for p in PLUGINS]
        self.assertIn("architect", names)
        self.assertIn("agentops", names)
        self.assertIn("pr-standards", names)
        self.assertIn("loopguard", names)
        self.assertIn("conductor", names)

    def test_session_start_prints_each_plugins_rules(self):
        for path in PLUGINS:
            root = os.path.dirname(os.path.dirname(path))
            groups = json.load(open(path))["hooks"].get("SessionStart", [])
            out = ""
            for g in groups:
                for h in g["hooks"]:
                    r = run(h["command"], root, self.home)
                    self.assertEqual(r.returncode, 0, f"{path}: {h['command']}\n{r.stderr}")
                    out += r.stdout
            if groups:
                self.assertTrue(out.strip(), f"{path}: SessionStart printed nothing")

    def test_other_hooks_stay_quiet_on_an_empty_event(self):
        for path in PLUGINS:
            root = os.path.dirname(os.path.dirname(path))
            for event, groups in json.load(open(path))["hooks"].items():
                if event == "SessionStart":
                    continue
                for g in groups:
                    for h in g["hooks"]:
                        r = run(h["command"], root, self.home)
                        self.assertEqual(r.returncode, 0, f"{path} {event}: {r.stderr}")
                        if r.stdout.strip():
                            json.loads(r.stdout)  # anything a hook prints past SessionStart must be JSON

    def test_in_lab_rule_is_printed_by_agentops_only(self):
        outs = {}
        for path in PLUGINS:
            root = os.path.dirname(os.path.dirname(path))
            hooks = json.load(open(path))["hooks"].get("SessionStart", [])
            outs[os.path.basename(root)] = "".join(run(h["command"], root, self.home).stdout
                                                   for g in hooks for h in g["hooks"])
        printing = sorted(name for name, out in outs.items() if "`In the lab:`" in out)
        self.assertEqual(printing, ["agentops"])  # one copy per session, not one per plugin

    def test_in_lab_rule_keeps_its_parts(self):
        text = open(os.path.join(ROOT, "plugins", "agentops", "hooks", "in-lab.md")).read()
        for part in ("`In the lab:`", "SSH or Remote Desktop", '"Coordinator: work across agents"',
                     "mine: true", "send_message", "do not archive this session",
                     "the rig or place", "what to tell which session afterwards", "the date it was first asked",
                     "no `In the lab: none.`", "claude-code-remote", "has_more", "Couldn't check",
                     "not your other replies"):
            self.assertIn(part, text)

    def test_pr_standards_holds_a_bare_pull_request_once(self):
        path = os.path.join(ROOT, "plugins", "pr-standards", "hooks", "hooks.json")
        root = os.path.dirname(os.path.dirname(path))
        groups = json.load(open(path))["hooks"]["PreToolUse"]
        bash = [h["command"] for g in groups if g["matcher"] == "Bash" for h in g["hooks"]
                if "/pr_check.py" in h["command"]]
        self.assertEqual(len(bash), 1)
        for tool in ("mcp__github__create_pull_request", "mcp__github__update_pull_request",
                     "mcp__github__add_issue_comment"):  # where a title, description or comment is written
            self.assertTrue(any(re.fullmatch(g["matcher"], tool) for g in groups), tool)

        def event(command):
            return json.dumps({"session_id": "s", "cwd": self.home, "tool_name": "Bash",
                               "tool_input": {"command": command}})
        self.assertEqual(run(bash[0], root, self.home, event("ls -la")).stdout, "")
        first = run(bash[0], root, self.home, event("gh pr create --title T --body 'Fixes it.'"))
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(first.stdout.strip(), self.pr_standards_log())
        out = json.loads(first.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("Not checked", out["permissionDecisionReason"])
        again = run(bash[0], root, self.home, event("gh pr create --title T --body 'Fixes it.'"))
        self.assertEqual((again.returncode, again.stdout), (0, ""))  # held once, then through

    def test_loopguard_notes_the_third_failure_of_the_same_command(self):
        root = os.path.join(ROOT, "plugins", "loopguard")
        groups = json.load(open(os.path.join(root, "hooks", "hooks.json")))["hooks"]
        for event in ("PostToolUse", "PostToolUseFailure"):  # passes reset the count, failures add to it
            self.assertTrue(re.fullmatch(groups[event][0]["matcher"], "Bash"), event)
        command = groups["PostToolUseFailure"][0]["hooks"][0]["command"]
        failure = json.dumps({"session_id": "s", "cwd": self.home, "hook_event_name": "PostToolUseFailure",
                              "tool_name": "Bash", "tool_input": {"command": "python3 -m pytest tests -q"},
                              "error": "Exit code 1\nFAILED tests/test_a.py::test_x - AssertionError: assert 1 == 2"})
        outs = [run(command, root, self.home, failure) for _ in range(3)]
        self.assertEqual([r.returncode for r in outs], [0, 0, 0], outs[-1].stderr)
        self.assertEqual([r.stdout for r in outs[:2]], ["", ""])
        out = json.loads(outs[2].stdout)["hookSpecificOutput"]  # never a decision: it blocks nothing
        self.assertEqual(out["hookEventName"], "PostToolUseFailure")
        self.assertIn("this looks like a loop", out["additionalContext"])


    def test_loopguard_notes_a_stop_hook_blocking_with_the_same_message_at_the_next_turn_end(self):
        root = os.path.join(ROOT, "plugins", "loopguard")
        groups = json.load(open(os.path.join(root, "hooks", "hooks.json")))["hooks"]
        command = groups["Stop"][0]["hooks"][0]["command"]
        with open(os.path.join(root, "scripts", "testdata", "stop_loop.jsonl"), encoding="utf-8") as f:
            lines = f.read().splitlines(keepends=True)
        ends = [n for n, ln in enumerate(lines) if "stop_hook_summary" in ln]
        transcript = os.path.join(self.home, "t.jsonl")
        outs = []
        for upto in (1, 2, 3):  # each turn end sees the blocks before it
            with open(transcript, "w", encoding="utf-8") as f:
                f.writelines(lines[:ends[upto - 1] + 1])
            stop = json.dumps({"session_id": "s", "cwd": self.home, "hook_event_name": "Stop",
                               "stop_hook_active": True, "transcript_path": transcript})
            outs.append(run(command, root, self.home, stop))
        self.assertEqual([r.returncode for r in outs], [0, 0, 0], outs[-1].stderr)
        self.assertEqual([r.stdout for r in outs[:2]], ["", ""])
        out = json.loads(outs[2].stdout)
        self.assertNotIn("decision", out)
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "Stop")
        self.assertIn("a Stop hook has blocked the end of the turn 3 times", out["hookSpecificOutput"]["additionalContext"])

    def reviewers_web_call(self, mode, query, names="", command=None):
        """Run architect's web guard as hooks.json does, on a real event of a search the reviewer made, whose brief
        says this mode, with this list of private names; or on this shell command in the search's place."""
        root = os.path.join(ROOT, "plugins", "architect")
        guards = [h["command"] for g in json.load(open(os.path.join(root, "hooks", "hooks.json")))["hooks"]["PreToolUse"]
                  if all(re.fullmatch(g["matcher"], tool) for tool in ("WebSearch", "WebFetch", "Bash")) for h in g["hooks"]]
        self.assertEqual(len(guards), 1)
        real = os.path.join(root, "skills", "review", "scripts", "testdata", "web-guard")
        project = tempfile.mkdtemp(dir=self.home)
        with open(os.path.join(real, "event.json"), encoding="utf-8") as f:
            event = json.load(f)
        session, agent = event["session_id"], f"agent-{event['agent_id']}.jsonl"
        event["transcript_path"] = os.path.join(project, session + ".jsonl")
        event["tool_input"]["query"] = query
        if command:
            event.update(tool_name="Bash", tool_input={"command": command})
        with open(os.path.join(real, session, "subagents", agent), encoding="utf-8") as f:
            transcript = f.read()
        self.assertIn("\\nMode: approach\\n", transcript)
        os.makedirs(os.path.join(project, session, "subagents"))
        with open(os.path.join(project, session, "subagents", agent), "w", encoding="utf-8") as f:
            f.write(transcript.replace("\\nMode: approach\\n", f"\\nMode: {mode}\\n"))
        listed = os.path.join(project, "names.txt")
        with open(listed, "w", encoding="utf-8") as f:
            f.write(names)
        r = run(guards[0], root, self.home, json.dumps(event), PR_STANDARDS_PRIVATE_NAMES=listed,
                CLAUDE_CONFIG_DIR=os.path.join(self.home, ".claude"))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else None

    def test_architects_reviewer_searches_the_web_only_in_an_approach_review(self):
        query = "pytest tmp_path fixture documentation"
        self.assertIsNone(self.reviewers_web_call("approach", query))
        out = self.reviewers_web_call("standard", query)
        self.assertEqual((out["hookEventName"], out["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn("approach reviews", out["permissionDecisionReason"])
        with open(os.path.join(self.home, ".claude", "architect", "web-guard.log"), encoding="utf-8") as f:
            self.assertEqual([ln.split(" ", 1)[1] for ln in f.read().splitlines()], ["mode a0000000000000001"])

    def test_architects_guard_reads_the_reviewers_shell_commands_too(self):
        def ruled(mode, command):
            out = self.reviewers_web_call(mode, None, "quill feather\n", command)
            return out and out["permissionDecision"]
        for mode in ("standard", "approach"):  # a review of any kind may check a fact, and none may send a listed name
            self.assertIsNone(ruled(mode, "curl -s https://docs.pytest.org | head"))
            self.assertEqual(ruled(mode, "gh search repos 'quill feather'"), "deny")
        self.assertIsNone(ruled("standard", "gh pr checks 12; grep -rn 'quill feather' ."))

    def test_architects_web_guard_catches_every_name_pr_standards_does(self):
        # each plugin is installed alone, so the guard has its own copy of pr-standards' matching: they mustn't drift
        names = "# names\nQuill Feather => the lab\nlabquill\nZoë-Marsh # a person\nR&D box\nC++ rig\njane.doe\n"
        texts = ["Quill Feather", "QUILLFEATHER's rig", "quill\u2014feather", "q_u*i`l~l feather", "lab\u200bquill",
                 "labquill.local", "zoë\u00a0marsh", "r&d_box", "c++-rig", "Jane.Doe", "quill feather file format",
                 "pytest tmp_path fixture documentation", "quill", "jane"]
        listed = os.path.join(self.home, "names.txt")
        with open(listed, "w", encoding="utf-8") as f:
            f.write(names)
        scripts = os.path.join(ROOT, "plugins", "pr-standards", "skills", "write", "scripts")
        code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import pr_check; "
                "texts = json.loads(sys.stdin.buffer.read()); "
                "print(json.dumps([any(rx.search(t) for rx, _, _ in pr_check.private_names()) for t in texts]))")
        r = subprocess.run([sys.executable, "-c", code, scripts], input=json.dumps(texts), text=True, capture_output=True,
                           env=dict(os.environ, PR_STANDARDS_PRIVATE_NAMES=listed, HOME=self.home, USERPROFILE=self.home))
        self.assertEqual(r.returncode, 0, r.stderr)
        theirs = json.loads(r.stdout)
        self.assertEqual(theirs, [True] * 11 + [False] * 3)
        ours = [self.reviewers_web_call("approach", t, names) for t in texts]
        self.assertEqual([out is not None for out in ours], theirs)
        for out in ours[:11]:
            self.assertIn("something private", out["permissionDecisionReason"])

    def pr_standards_log(self):
        """What pr-standards logged, for a failure's message: it logs its own faults rather than fail the session."""
        log = os.path.join(self.home, ".pr-standards", "hook.log")
        return "pr-standards' hook.log:\n" + (open(log, encoding="utf-8").read() if os.path.exists(log) else "(none)")

    def event(self, command):
        return json.dumps({"session_id": "s", "cwd": self.home, "tool_name": "Bash", "tool_input": {"command": command}})

    def pr_standards_bash_hook(self):
        root = os.path.join(ROOT, "plugins", "pr-standards")
        groups = json.load(open(os.path.join(root, "hooks", "hooks.json")))["hooks"]["PreToolUse"]
        return root, [h["command"] for g in groups if g["matcher"] == "Bash" for h in g["hooks"]
                      if "/pr_check.py" in h["command"]][0]

    def test_conductor_starts_an_update_at_a_turns_end_and_does_not_wait(self):
        root = os.path.join(ROOT, "plugins", "conductor")
        [[hook]] = [g["hooks"] for g in json.load(open(os.path.join(root, "hooks", "hooks.json")))["hooks"]["Stop"]]
        ledger = os.path.join(self.home, "ledger")
        event = json.dumps({"session_id": "s", "cwd": self.home, "hook_event_name": "Stop"})
        r = run(hook["command"], root, self.home, event)  # the registry is a throwaway, and the ledger isn't: a test session
        self.assertEqual((r.returncode, r.stdout, os.path.exists(os.path.join(self.home, ".conductor"))), (0, "", False), r.stderr)
        r = run(hook["command"], root, self.home, event, CONDUCTOR_HOME=ledger)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        for _ in range(600):
            if os.path.exists(os.path.join(ledger, "state.json")):
                break
            time.sleep(0.05)
        self.assertTrue(os.path.isfile(os.path.join(ledger, "ledger", "LEDGER.md")))

    def test_every_python_hook_goes_through_the_launcher(self):
        hooks = python_hooks()
        self.assertGreaterEqual(len(hooks), 9)
        for root, event, command in hooks:
            self.assertTrue(command.startswith(LAUNCHER + '"${CLAUDE_PLUGIN_ROOT}/'), f"{root} {event}: {command}")
        copies = {open(p, "rb").read() for p in glob.glob(os.path.join(ROOT, "plugins", "*", "hooks", "python.sh"))}
        self.assertEqual(len(copies), 1, "the plugins' copies of hooks/python.sh differ")
        for root in {r for r, _, _ in hooks}:
            self.assertTrue(os.path.isfile(os.path.join(root, "hooks", "python.sh")), root)

    def test_every_hook_lets_the_action_go_ahead_when_it_fails(self):
        # on Windows without Git Bash, a failed PreToolUse hook blocks the call unless onFailure says "continue"
        for path in PLUGINS:
            for event, groups in json.load(open(path))["hooks"].items():
                for g in groups:
                    for h in g["hooks"]:
                        self.assertEqual(h.get("onFailure"), "continue", f"{path} {event}: {h['command']}")

    def test_on_windows_python_stands_in_for_a_python3_that_runs_no_python(self):
        path, log = fake_bin(self.home, python3_runs=False, python_runs=True)
        for root, event, command in python_hooks():
            r = run(command, root, self.home, path=path, OS="Windows_NT")
            self.assertEqual(r.returncode, 0, f"{root} {event}: {r.stderr}")
            if event != "SessionStart" and r.stdout.strip():
                json.loads(r.stdout)
        self.assertTrue(calls(log))
        self.assertTrue(all(c.startswith(("python3 -c", "python ")) for c in calls(log)), calls(log))
        self.assertFalse([c for c in calls(log) if c.startswith("python -c")], "python had a trial start")
        root, bash = self.pr_standards_bash_hook()  # and the check really runs: a bare pull request is held
        first = run(bash, root, self.home, self.event("gh pr create --title T --body 'Fixes it.'"), path=path,
                    OS="Windows_NT")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(first.stdout.strip(), self.pr_standards_log())
        self.assertEqual(json.loads(first.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_on_windows_a_real_python3_comes_first(self):
        path, log = fake_bin(self.home, python3_runs=True, python_runs=True)
        root, bash = self.pr_standards_bash_hook()
        r = run(bash, root, self.home, self.event("ls"), path=path, OS="Windows_NT")
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual([c.split()[0] for c in calls(log)], ["python3", "python3"])  # the check, then the run

    @unittest.skipIf(os.name == "nt", "OS is always Windows_NT on Windows")
    def test_off_windows_python3_runs_as_before(self):
        path, log = fake_bin(self.home, python3_runs=True, python_runs=False)
        root, bash = self.pr_standards_bash_hook()
        r = run(bash, root, self.home, self.event("ls"), path=path)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual(len(calls(log)), 1)  # no extra start to check it
        self.assertTrue(calls(log)[0].startswith("python3 "), calls(log))

    def test_with_no_python_the_hook_fails_without_blocking_and_says_what_to_set(self):
        path, log = fake_bin(self.home, python3_runs=False, python_runs=False)
        root, bash = self.pr_standards_bash_hook()
        r = run(bash, root, self.home, self.event("gh pr create --title T --body x"), path=path, OS="Windows_NT")
        self.assertEqual(r.returncode, 1)  # not 2, which would block the call
        self.assertIn("PLUGINS_PYTHON", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_on_windows_python_reads_and_writes_utf_8(self):
        # Claude Code sends and reads UTF-8; Windows' own code page (cp1252) lost pr-standards' answer, whose
        # disclosure line has an emoji (found by the Windows CI job)
        script = os.path.join(self.home, "mode.py")
        with open(script, "w") as f:
            f.write("import sys; print(sys.flags.utf8_mode)\n")
        launcher = os.path.join(ROOT, "plugins", "pr-standards", "hooks", "python.sh")
        command = f"sh '{launcher}' '{script}'"
        path, _ = fake_bin(self.home, python3_runs=True, python_runs=True)
        for extra in ({}, {"PLUGINS_PYTHON": sys.executable}):
            r = run(command, self.home, self.home, path=path, OS="Windows_NT", **extra)
            self.assertEqual(r.stdout.strip(), "1", r.stderr)
            r = run(command, self.home, self.home, path=path, OS="Windows_NT", PYTHONUTF8="0", **extra)
            self.assertEqual(r.stdout.strip(), "0", r.stderr)  # one the owner set stays

    def test_the_launchers_are_checked_out_with_lf_line_ends(self):
        # with a CR at each line end, sh stops on a syntax error with exit 2, which blocks the action
        for p in glob.glob(os.path.join(ROOT, "plugins", "*", "hooks", "python.sh")):
            self.assertNotIn(b"\r", open(p, "rb").read(), p)

    def test_PLUGINS_PYTHON_is_used_as_is(self):
        path, log = fake_bin(self.home, python3_runs=False, python_runs=False)
        root, bash = self.pr_standards_bash_hook()
        for os_name in ("Windows_NT", ""):
            r = run(bash, root, self.home, self.event("ls"), path=path, OS=os_name, PLUGINS_PYTHON=sys.executable)
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual(calls(log), [])

    @unittest.skipIf(os.name == "nt", "the stand-in gh is a shell script, which Windows doesn't find on PATH, and "
                     "without a gh the hook would ask GitHub's REST API for real")
    def test_pr_standards_refuses_a_push_to_a_merged_pull_requests_branch(self):
        root = os.path.join(ROOT, "plugins", "pr-standards")
        groups = json.load(open(os.path.join(root, "hooks", "hooks.json")))["hooks"]["PreToolUse"]
        push = [h for g in groups if g["matcher"] == "Bash" for h in g["hooks"]
                if "/merged_push_check.py" in h["command"]]
        self.assertEqual(len(push), 1)
        self.assertEqual(push[0]["timeout"], 20)
        repo = os.path.join(self.home, "repo")
        for args in (["init", "-q", "-b", "claude/x", repo],
                     ["-C", repo, "remote", "add", "origin", "https://github.com/o/r.git"]):
            subprocess.run(["git", *args], check=True, capture_output=True)
        bin_dir, answer, gh_log = (os.path.join(self.home, n) for n in ("gh-bin", "answer.json", "gh.log"))
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "gh"), "w", newline="\n") as f:  # GitHub's answer, offline
            f.write(f"#!/bin/sh\necho \"$*\" >> '{gh_log}'\ncat '{answer}'\n")
        os.chmod(os.path.join(bin_dir, "gh"), 0o755)

        def push_with(state, command="git push"):
            node = {"number": 3, "state": state, "url": "https://github.com/o/r/pull/3",
                    "createdAt": "2026-12-16T09:00:00Z", "mergedAt": "2026-12-17T12:29:00Z",
                    "closedAt": "2026-12-17T12:29:00Z", "baseRefName": "main",
                    "headRepository": {"nameWithOwner": "o/r"}}
            with open(answer, "w") as f:
                json.dump({"data": {"repository": {"nameWithOwner": "o/r", "parent": None,
                                                   "pullRequests": {"nodes": [node]}}}}, f)
            event = json.dumps({"session_id": "s", "cwd": repo, "tool_name": "Bash",
                                "tool_input": {"command": command}})
            return run(push[0]["command"], root, self.home, event, path=bin_dir)

        r = push_with("MERGED")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("branch `claude/x` of o/r", out["permissionDecisionReason"])
        self.assertIn("head=claude/x", calls(gh_log)[0])
        self.assertEqual((push_with("OPEN").returncode, push_with("OPEN").stdout), (0, ""))
        asked = len(calls(gh_log))
        self.assertEqual(push_with("MERGED", "git status && ls").stdout, "")
        self.assertEqual(len(calls(gh_log)), asked)  # no push, no question to GitHub

    @unittest.skipIf(os.name == "nt", "the stand-in gh is a shell script, which Windows doesn't find on PATH, and "
                     "without a gh the hook would ask GitHub's REST API for real")
    def test_pr_standards_refuses_marking_ready_while_checks_run_names_an_older_commit(self):
        root = os.path.join(ROOT, "plugins", "pr-standards")
        groups = json.load(open(os.path.join(root, "hooks", "hooks.json")))["hooks"]["PreToolUse"]
        mine = [(g["matcher"], h) for g in groups for h in g["hooks"] if "/checks_run_check.py" in h["command"]]
        self.assertEqual([m for m, _ in mine], ["Bash", "mcp__.*__update_pull_request"])
        command = mine[0][1]["command"]
        repo = os.path.join(self.home, "repo")
        for args in (["init", "-q", "-b", "claude/x", repo],
                     ["-C", repo, "remote", "add", "origin", "http://local_proxy@127.0.0.1:43017/git/o/r"]):
            subprocess.run(["git", *args], check=True, capture_output=True)
        bin_dir, answer, gh_log = (os.path.join(self.home, n) for n in ("gh-bin", "answer.json", "gh.log"))
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "gh"), "w", newline="\n") as f:  # GitHub's REST answer, offline
            f.write(f"#!/bin/sh\necho \"$*\" >> '{gh_log}'\ncat '{answer}'\n")
        os.chmod(os.path.join(bin_dir, "gh"), 0o755)
        head = "9ff45587869137670429ec339b9e326bdcd1ef90"

        def ready_with(checks, command_line="gh pr ready 3"):
            with open(answer, "w") as f:
                json.dump({"number": 3, "state": "open", "draft": True, "html_url": "https://github.com/o/r/pull/3",
                           "body": "## Why\nx\n## Checks run\n- %s\n## Not checked\n- y\n" % checks,
                           "base": {"ref": "main", "repo": {"full_name": "o/r"}},
                           "head": {"ref": "claude/x", "sha": head, "repo": {"full_name": "o/r"}}}, f)
            event = json.dumps({"session_id": "s", "cwd": repo, "tool_name": "Bash",
                                "tool_input": {"command": command_line}})
            return run(command, root, self.home, event, path=bin_dir)

        for _ in range(2):  # every time
            r = ready_with("CI on `1e31d09`: passed")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(r.stdout.strip(), self.pr_standards_log())
            out = json.loads(r.stdout)["hookSpecificOutput"]
            self.assertEqual(out["permissionDecision"], "deny")
            self.assertIn("Not marked ready: o/r#3", out["permissionDecisionReason"])
        self.assertEqual(calls(gh_log)[0], "api repos/o/r/pulls/3")
        r = ready_with("CI on `9ff4558`: passed", "gh api -X POST repos/o/r/pulls/3/ccr/ready_for_review")
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        asked = len(calls(gh_log))
        self.assertEqual(ready_with("CI on `1e31d09`", "git status && ls").stdout, "")
        self.assertEqual(len(calls(gh_log)), asked)  # nothing marked ready, no question to GitHub

    @unittest.skipIf(os.name == "nt", "the stand-in gh is a shell script, which Windows doesn't find on PATH, and "
                     "without a gh the hook would ask GitHub's REST API for real")
    def test_pr_standards_holds_a_push_to_a_ready_pull_request_once(self):
        root = os.path.join(ROOT, "plugins", "pr-standards")
        groups = json.load(open(os.path.join(root, "hooks", "hooks.json")))["hooks"]["PreToolUse"]
        command = [h["command"] for g in groups if g["matcher"] == "Bash" for h in g["hooks"]
                   if "/checks_run_check.py" in h["command"]][0]
        repo = os.path.join(self.home, "repo")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", repo]
        subprocess.run(["git", "init", "-q", "-b", "claude/x", repo], check=True, capture_output=True)
        subprocess.run(git + ["remote", "add", "origin", "https://github.com/o/r.git"], check=True)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "new"], check=True)
        head = subprocess.run(git + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        bin_dir, gh_log = os.path.join(self.home, "gh-bin"), os.path.join(self.home, "gh.log")
        graphql = os.path.join(self.home, "graphql.json")
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "gh"), "w", newline="\n") as f:  # GitHub's answer, offline
            f.write(f"#!/bin/sh\necho \"$*\" >> '{gh_log}'\ncat '{graphql}'\n")
        os.chmod(os.path.join(bin_dir, "gh"), 0o755)

        def push(draft, session="s"):
            node = {"number": 3, "state": "OPEN", "url": "https://github.com/o/r/pull/3", "isDraft": draft,
                    "createdAt": "2026-12-16T09:00:00Z", "baseRefName": "main", "headRefName": "claude/x",
                    "headRefOid": "1e31d09a4f0c", "body": "## Why\nx\n## Checks run\n- CI on `1e31d09`: passed\n",
                    "headRepository": {"nameWithOwner": "o/r"}}
            with open(graphql, "w") as f:
                json.dump({"data": {"repository": {"nameWithOwner": "o/r", "parent": None,
                                                   "pullRequests": {"nodes": [node]}}}}, f)
            event = json.dumps({"session_id": session, "cwd": repo, "tool_name": "Bash",
                                "tool_input": {"command": "git push"}})
            return run(command, root, self.home, event, path=bin_dir)

        self.assertEqual(push(draft=True).stdout, "")  # a draft: left alone
        r = push(draft=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.strip(), self.pr_standards_log())
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("Held once: this `git push` puts %s on o/r#3" % head[:7], out["permissionDecisionReason"])
        self.assertEqual(push(draft=False).stdout, "")  # the same push again goes through
        self.assertIn("head=claude/x", calls(gh_log)[0])


if __name__ == "__main__":
    unittest.main()
