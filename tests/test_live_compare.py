"""dev/live_compare.py's judge and guard: a session that did every step of /architect:compare passes, and each step left out
or done wrong is named; a headless session may run the skill's scripts and nothing that writes elsewhere.

Run: python tests/test_live_compare.py
"""
import base64
import copy
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "dev"))
import live_compare as live  # noqa: E402


class Judge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        copies = {"A": {"what": "o/quillmarsh", "folder": "/tmp/c/A/repo"}, "B": {"what": "the user's project", "folder": "/tmp/c/B/repo"}}
        for name, text in (("run.json", json.dumps({"names": ["brimlock"], "copies": copies})), ("searches.jsonl", "{}\n"),
                           ("headings.md", "".join(f"{n}. H\n" for n in range(1, 9))), ("profile-A.md", "x"), ("profile-B.md", "x"),
                           ("comparison-AB.md", "x")):
            with open(os.path.join(self.tmp, name), "w") as f:
                f.write(text)
        self.pair = {
            "calls": [self.agent("profiler", "Project: A\nCopy: /tmp/c/A/repo", "m1"), self.agent("profiler", "Project: B\nCopy: /tmp/c/B/repo", "m1"),
                      self.agent("comparer", "Projects: A and B\nCopies: A: /tmp/c/A/repo; B: /tmp/c/B/repo", "m2")],
            "said": ["Compared with quillmarsh: see comparison-AB.md"], "records": [{"differences": [{"claim": "x"}]}],
            "told": ["The need: a to-do list. It costs about $7.", "Compared with quillmarsh: see comparison-AB.md"],
            "agents": [{"kind": "profiler", "instructions": [], "calls": [("Read", {}, False)]},
                       {"kind": "comparer", "instructions": [], "calls": [("Grep", {}, False)]}]}
        search = f"python3 {live.SEARCH} --run /r repos 'to-do list'"
        self.find = {"calls": [self.agent("searcher", "Need: a to-do list", "m1")], "records": [], "told": [],
                     "said": ["Which one? About $7 more for one, $12 for two."],
                     "agents": [{"kind": "searcher", "instructions": [], "calls": [("Bash", {"command": search}, False), ("Bash", {"command": "ls"}, True)]}]}

    def agent(self, kind, prompt, reply):
        return ("Agent", {"subagent_type": f"architect:{kind}", "model": "opus", "effort": "high", "prompt": prompt}, "", reply)

    def bad(self, step, change=None, names=("brimlock",)):
        facts = copy.deepcopy(self.pair if step == "pair" else self.find)
        if change:
            change(facts)
        return live.problems(step, facts, self.tmp, names)

    def test_a_session_that_did_it_all(self):
        self.assertEqual(self.bad("pair"), [])
        self.assertEqual(self.bad("find"), [])

    def test_what_a_comparison_can_get_wrong(self):
        def brief(n, text):
            return lambda f: f["calls"][n][1].update(prompt=f["calls"][n][1]["prompt"] + text)
        for change, said in (
                (lambda f: f["calls"].pop(2), "no comparer"), (lambda f: f["calls"].insert(0, f["calls"].pop(2)), "no comparer"),
                (lambda f: f["calls"].pop(0), "one message"),
                (lambda f: f["calls"].__setitem__(1, self.agent("profiler", "Copy: /tmp/c/B/repo", "m9")), "one message"),
                (lambda f: f["calls"][0][1].update(model="haiku"), "wasn't asked for on opus"),
                (brief(0, "\nThe other: /tmp/c/B/repo"), "told of another project"), (brief(2, "\nBrimlock is the user's"), "names the project"),
                (lambda f: f["agents"][0]["calls"].append(("Bash", {}, False)), "used ['Bash']"), (lambda f: f["records"].clear(), "0 compare.run"),
                (lambda f: f["agents"][1]["instructions"].append("/home/u/.claude/CLAUDE.md"), "a comparer was given the user's instructions"),
                (lambda f: f["told"].pop(0), "price was never said"),
                (lambda f: f["said"].append("Done."), "doesn't link the comparison")):
            self.assertTrue(any(said in b for b in self.bad("pair", change)), (said, self.bad("pair", change)))
        os.remove(os.path.join(self.tmp, "profile-B.md"))
        self.assertEqual(self.bad("pair"), ["profile-B.md wasn't saved"])

    def test_what_a_search_can_get_wrong(self):
        for change, said in (
                (lambda f: f["calls"].append(self.agent("profiler", "x", "m2")), "without asking"),
                (lambda f: f["calls"].clear(), "0 searchers"), (lambda f: f["said"].append("Which one?"), "what a comparison costs"),
                (lambda f: f["agents"][0]["calls"].append(("Bash", {"command": "gh search repos x"}, False)), "something else than the search"),
                (lambda f: f["calls"][0][1].update(prompt="Need: like brimlock"), "names the project")):
            self.assertTrue(any(said in b for b in self.bad("find", change)), (said, self.bad("find", change)))


    def test_a_real_runs_folder_may_not_name_the_project(self):
        project = os.path.join(self.tmp, "brimlock")
        os.mkdir(project)
        for out, said in ((os.path.join(self.tmp, "run-of-Brimlock"), "names the project"), (self.tmp, "there already"),
                          (os.path.join(ROOT, "x"), "public")):
            err = io.StringIO()
            with self.assertRaises(SystemExit), redirect_stderr(err), mock.patch.object(live, "session") as session:
                live.main(["start", project, "--out", out, "--stop-at", "1"])
            self.assertIn(said, err.getvalue())
            session.assert_not_called()


class Facts(unittest.TestCase):
    def test_words_beside_a_call_are_told_and_reasoning_isnt(self):
        """On 25 December 2026 a session named the price beside a command: the user saw it as a status update, and the judge
        said it was never said."""
        def thought(kind, text):
            return {"type": "thinking", "thinking": text, "signature": base64.b64encode(b"\x08\x01" + kind + b"\x00" * 90).decode()}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.jsonl")
            with open(path, "w") as f:
                for n, block in enumerate((thought(b"narration", "It costs about $7."), thought(b"thinking", "I wonder: $12?"),
                                           {"type": "tool_use", "id": "t", "name": "Read", "input": {}}, {"type": "text", "text": "Done."})):
                    f.write(json.dumps({"type": "assistant", "message": {"id": f"m{n}", "role": "assistant", "content": [block]}}) + "\n")
            f = live.facts(path, tmp)
        self.assertEqual((f["told"], f["said"]), (["Done.", "It costs about $7."], ["Done."]))


class Guard(unittest.TestCase):
    def ruled(self, tool, out=None, agent=None, **given):
        printed = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps({"tool_name": tool, "tool_input": given, "cwd": ROOT, "agent_type": agent}))), \
                mock.patch.dict(os.environ, {"LIVE_AUDIT_REPO": ROOT, **({"LIVE_COMPARE_OUT": out} if out else {})}), redirect_stdout(printed):
            live.guard()
        return json.loads(printed.getvalue())["hookSpecificOutput"]["permissionDecision"] if printed.getvalue() else None

    def test_the_skills_scripts_run_and_other_programs_dont(self):
        prepare = f"python3 \"{live.COMPARE}\" prepare ~/x --also 'A b' <<'NEED'\nlists; $(tasks) | more\nNEED"
        for command in (prepare, f"python3 {live.COMPARE} copies /r o/r", f"python3 \"{live.SEARCH}\" --run /r log",
                        'python3 "$ARCHITECT_AGENTOPS" event compare.run --data-file /tmp/x.json', "git -C /some/folder log -3", "ls -la"):
            self.assertEqual(self.ruled("Bash", command=command), "allow", command)
        for command in (prepare + "\nrm -rf /x", f"python3 {live.COMPARE} copies $(cat f)", "python3 /tmp/compare.py x",
                        f"python3 {live.COMPARE} collect /r; touch y", "git -C /some/folder push", "git push",
                        'python3 "$ARCHITECT_AGENTOPS" init', "curl https://x.org"):
            self.assertEqual(self.ruled("Bash", command=command), "deny", command)

    def test_the_searchers_own_guard_answers_it(self):
        search = f"python3 \"{live.SEARCH}\" --run /r repos 'to-do list'"
        self.assertEqual(self.ruled("Bash", agent="architect:searcher", command=search), "allow")
        for command in (search + "\n--readme 'x'\nEOF", search + "; ls", "ls"):
            self.assertIsNone(self.ruled("Bash", agent="architect:searcher", command=command), command)
            self.assertFalse(live.compare.web_guard.only_searches(command), command)  # so the plugin's guard refuses it

    def test_it_writes_in_temp_folders_and_the_runs_own(self):
        out = os.path.join(os.path.expanduser("~"), "comparisons-of-a-test")
        self.assertEqual(self.ruled("Write", out, file_path=os.path.join(out, "r", "headings.md")), "allow")
        self.assertEqual(self.ruled("Write", out, file_path=out + "-2/x"), "deny")
        self.assertEqual(self.ruled("Write", out, file_path=os.path.join(ROOT, "README.md")), "deny")
        self.assertEqual(self.ruled("Edit", out, file_path=os.path.join(out, "x")), "deny")


if __name__ == "__main__":
    unittest.main()
