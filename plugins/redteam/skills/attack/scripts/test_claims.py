#!/usr/bin/env python3
"""Tests for claims.py, the red team's shared list. Run: python3 test_claims.py (standard library only, no network)"""
import fnmatch, json, os, re, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, "claims.py")
sys.path.insert(0, HERE)
import claims  # noqa: E402


class Claims(unittest.TestCase):
    def setUp(self):
        self.folder = os.path.join(tempfile.mkdtemp(), "claims")

    def run_it(self, *args):
        r = subprocess.run([sys.executable, TOOL, self.folder, *args], capture_output=True, text=True, timeout=60)
        self.assertNotIn("Traceback", r.stderr)
        return r.returncode, r.stdout + r.stderr

    def claim(self, lens, at, cause, *more):
        return self.run_it("claim", "--lens", lens, "--at", at, "--cause", cause, *more)

    def test_the_same_place_is_refused_until_the_attacker_says_what_differs(self):
        # crab-robot's server.py: three attackers proved that video() writes with no time limit, while the same function
        # held two other causes
        self.assertEqual(self.claim("lifecycle", "code/crab/server.py:video", "write() has no time limit"),
                         (0, "claimed: lifecycle-c1\n"))
        code, out = self.claim("contract", "code/crab/server.py:video", "a viewer that takes nothing holds the write")
        self.assertEqual(code, 3)
        self.assertIn("- lifecycle-c1 [being proved] code/crab/server.py:video: write() has no time limit", out)
        self.assertIn("--not lifecycle-c1 --new", out)
        code, out = self.claim("environment", "code/crab/server.py:video", "add_viewer() blocks the event loop", "--not",
                               "lifecycle-c1", "--new", "it blocks before the first write")
        self.assertEqual((code, out), (0, "claimed: environment-c1\n"))
        self.run_it("proven", "lifecycle-c1", "--finding", "lifecycle-2")
        code, out = self.claim("inputs", "code/crab/server.py:video", "slow reader")
        self.assertEqual(code, 3)
        self.assertIn("[proven as lifecycle-2]", out)
        self.assertIn("(not the others there: it blocks before the first write)", out)
        # an attacker's own claim counts too: two ways to trigger one mistake are one finding
        self.assertEqual(self.claim("lifecycle", "code/crab/server.py:video", "the write again")[0], 3)
        self.assertEqual(self.claim("inputs", "code/crab/server.py:login", "catches too little")[0], 0)

    def test_a_claim_made_since_the_attacker_looked_is_shown_first(self):
        # in the trial of 23 December two attackers proved one cause: the second had called it new against an older claim,
        # without seeing the first's
        self.claim("inputs", "store.py:save", "saved_at is overwritten")
        self.assertEqual(self.claim("contract", "store.py:save", "int keys come back as text")[0], 3)
        self.claim("inputs", "store.py:save", "JSON changes int keys", "--not", "inputs-c1", "--new", "not saved_at")
        mine = ("contract", "store.py:save", "int keys come back as text", "--new", "not saved_at", "--not")
        code, out = self.claim(*mine, "inputs-c1")
        self.assertEqual(code, 3)
        self.assertIn("- inputs-c2 [being proved] store.py:save: JSON changes int keys", out)
        self.assertNotIn("- inputs-c1", out)
        self.assertEqual(self.claim(*mine, "inputs-c1, inputs-c2")[0], 0)
        self.assertEqual(self.claim("contract", "store.py:save", "x", "--new", "names none")[0], 3)

    def test_the_same_cause_named_by_another_function_is_shown(self):
        # the second trial: a setting overwritten in save() and lost in load() was claimed once in each
        self.claim("inputs", "store.py:load", "a user's own saved_at is popped")
        self.claim("inputs", "other.py:load", "x")
        code, out = self.claim("contract", "store.py:save", "save overwrites a user's saved_at")
        self.assertEqual(code, 0)
        self.assertIn("elsewhere in this file:\n- inputs-c1 [being proved] store.py:load: a user's own saved_at is popped", out)
        self.assertNotIn("other.py", out)
        self.assertIn("drop contract-c1 --why", out)
        self.run_it("drop", "contract-c1", "--why", "same as inputs-c1")
        self.assertNotIn("contract-c1", self.claim("contract", "store.py:delete", "y")[1])

    def test_what_held_up_is_shown_and_stands_in_nobodys_way(self):
        self.claim("inputs", "a.py:f", "NaN gets through")
        self.assertIn("dropped: the caller checks it", self.run_it("drop", "inputs-c1", "--why", "the caller checks it")[1])
        code, out = self.claim("contract", "a.py:f", "NaN gets through")
        self.assertEqual(code, 0)
        self.assertIn("tried there before, and given up:\n- inputs-c1 [dropped: the caller checks it] a.py:f", out)

    def test_the_same_place_written_another_way(self):
        for a, b, same in (("src/a.py:f", "./src/a.py:f()", True), ("src/a.py:C.f", "src/a.py:f(self, x)", True),
                           ("src\\a.py:f", "src/a.py:f", True), ("/tmp/out/wt/inputs/src/a.py:f", "src/a.py:f", True),
                           ("src/a.py:181", "src/a.py:f", True), ("src/a.py", "src/a.py:f", True),
                           ("src/a.py:f", "src/a.py:g", False), ("src/a.py:f", "src/b.py:f", False)):
            with self.subTest(a=a, b=b):
                self.assertEqual(claims.same_place(a, b), same)

    def test_claims_made_at_once_get_one_owner(self):
        args = [[sys.executable, TOOL, self.folder, "claim", "--lens", f"l{i}", "--at", "a.py:f", "--cause", "x"]
                for i in range(8)]
        running = [subprocess.Popen(a, stdout=subprocess.PIPE, text=True) for a in args]
        codes = [(p.communicate(timeout=60), p.returncode)[1] for p in running]
        self.assertEqual(sorted(codes), [0] + [3] * 7)
        with open(os.path.join(self.folder, "claims.json"), encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)), 1)

    def test_a_killed_attackers_lock_doesnt_stop_the_others(self):
        os.makedirs(os.path.join(self.folder, "lock"))
        clock = [0.0]
        saved = claims.time
        try:
            claims.time = type("T", (), {"monotonic": staticmethod(lambda: clock[0]),
                                         "sleep": staticmethod(lambda s: clock.__setitem__(0, clock[0] + s))})
            with claims.Locked(self.folder):
                pass
        finally:
            claims.time = saved
        self.assertGreater(clock[0], claims.WAIT)
        self.assertEqual(self.claim("inputs", "a.py:f", "x")[0], 0)

    def test_list_and_an_unknown_claim(self):
        self.assertEqual(self.run_it("list"), (0, "no claims\n"))
        self.claim("inputs", "a.py:f", "x")
        self.claim("inputs", "b.py:g", "y")
        self.assertEqual(self.run_it("list", "--at", "b.py"), (0, "- inputs-c2 [being proved] b.py:g: y\n"))
        code, out = self.run_it("proven", "inputs-c9", "--finding", "inputs-1")
        self.assertEqual(code, 2)
        self.assertIn("the claims: inputs-c1, inputs-c2", out)

    def test_the_attackers_are_told_to_use_it(self):
        root = os.path.join(HERE, "..", "..", "..")
        with open(os.path.join(root, "agents", "red-team.md"), encoding="utf-8") as f:
            agent = f.read()
        with open(os.path.join(HERE, "..", "SKILL.md"), encoding="utf-8") as f:
            skill = f.read()
        self.assertIn('\nClaims: python3 "${CLAUDE_SKILL_DIR}/scripts/claims.py" "<out>/claims"\n', skill)
        for command in ("claim --lens <your lens> --at <file>:<function> --cause", "proven <claim> --finding",
                        "drop <claim> --why", "--not <the ids it prints> --new"):
            self.assertIn(command, agent)


class SkillText(unittest.TestCase):
    def read(self, *parts):
        with open(os.path.join(HERE, "..", "..", "..", *parts), encoding="utf-8") as f:
            return f.read()

    def test_each_attacker_gets_its_own_folders(self):
        skill = self.read("skills", "attack", "SKILL.md")
        lines = "\nRepro: <out>/repro/<lens>-r<round>\nTMPDIR: <out>/tmp/<lens>-r<round>\n"
        self.assertIn(lines, skill)
        attack = json.loads(self.read("workflows", "attack.json"))["steps"][0]
        for folder in ("{{inputs.out}}/repro/{{lens}}-r1", "{{inputs.out}}/tmp/{{lens}}-r1"):
            self.assertIn(folder, attack["setup"])
        self.assertIn("\nRepro: {{inputs.out}}/repro/{{lens}}-r1\nTMPDIR: {{inputs.out}}/tmp/{{lens}}-r1\n",
                      attack["prompt"])
        agent = self.read("agents", "red-team.md")
        self.assertIn("- **Repro:**", agent)
        self.assertIn("- **TMPDIR:**", agent)
        self.assertIn("`<Repro>/<n>/`", agent)
        self.assertNotIn("<out>/repro/<lens>-<n>", agent)
        for name in ("red-team.md", "verifier.md", "fixer.md"):
            self.assertIn("elete only paths you made yourself, each by its exact path", self.read("agents", name), name)

    def test_results_are_saved_and_posted_before_the_owner_is_asked(self):
        skill = self.read("skills", "attack", "SKILL.md")
        steps = ["## 3. Verify", "before you ask the owner anything", "1. **Save.**", "2. **Post the confirmed faults,**",
                 "3. **In a cloud session nothing on disk is lasting:**", "Show the user its verdict table", "## 4. Fix", "ask the owner how they will merge",
                 "**If you come back to the run and `<out>` is gone**"]
        where = [skill.index(s) for s in steps]
        self.assertEqual(where, sorted(where))

    def test_what_attackers_left_out_reaches_the_verifier(self):
        skill, verifier = self.read("skills", "attack", "SKILL.md"), self.read("agents", "verifier.md")
        steps = ["## 2. Attack", "**First read what each attacker left out.**", "- **The script** of each", "Start one `verifier` agent",
                 "1. **Save.** Copy `contract.md`, `findings/`, `repro/`", "## 4. Fix",
                 "is fixed only when the verifier confirms it as S1 or S2", "## 5. Report", "the left-out faults you didn't fix"]
        where = [skill.index(s) for s in steps]
        self.assertEqual(where, sorted(where))
        file = re.search(r"write it to `([^`]+)`", skill).group(1)
        reads = re.search(r"\*\*Findings:\*\* `([^`]+)`", verifier).group(1)
        self.assertTrue(fnmatch.fnmatchcase(file, reads), f"the verifier reads {reads}, not {file}")
        self.assertTrue(re.search(r"\*\*The script\*\* of each goes in [^`]*`([^`]+)`", skill).group(1).startswith("<out>/repro/"))  # what Save keeps

    def test_no_left_out_fault_has_the_id_of_another_finding(self):
        """Fix branches, the verdicts of a round and the outcome events all go by the id."""
        shape = re.search(r"\*\*The id\*\* of each is `([^`]+)`", self.read("skills", "attack", "SKILL.md")).group(1)
        lenses, numbers = ("inputs", "environment", "lifecycle", "contract"), range(1, 6)
        ids = [f"{lens}-{n}" for lens in lenses for n in numbers]  # the attackers' own
        for lens in lenses:
            for r in (1, 2):
                ids += [shape.replace("<lens>", lens).replace("<round>", str(r)).replace("<n>", str(n)) for n in numbers]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertFalse([i for i in ids if "<" in i or i.split("-")[0] not in lenses])


if __name__ == "__main__":
    unittest.main()
