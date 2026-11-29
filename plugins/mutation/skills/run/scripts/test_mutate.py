#!/usr/bin/env python3
"""Tests for mutate.py on a toy project. Run: python3 test_mutate.py"""
import json, os, subprocess, sys, tempfile, textwrap, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MUTATE = os.path.join(HERE, "mutate.py")
PYTEST = f"{sys.executable} -m pytest -q -x -p no:cacheprovider"

CALC = textwrap.dedent("""\
    def clamp(x, lo, hi):
        if x < lo:
            return lo
        if x > hi:
            return hi
        return x


    def total(xs):
        s = 0
        for x in xs:
            s += x
        return s
    """)
TESTS = textwrap.dedent("""\
    from calc import clamp, total

    def test_clamp():
        assert clamp(-5, 0, 10) == 0
        assert clamp(50, 0, 10) == 10
        assert clamp(5, 0, 10) == 5

    def test_total():
        assert total([1, 2, 3]) == 6
    """)
MUTANTS = [
    {"id": "M1", "file": "calc.py", "line": 3, "operator": "RVR", "description": "below range returns hi",
     "find": "        return lo", "replace": "        return hi"},
    {"id": "M2", "file": "calc.py", "line": 2, "operator": "ROR", "description": "< becomes <=",
     "find": "if x < lo:", "replace": "if x <= lo:"},
    {"id": "M3", "file": "calc.py", "line": 12, "operator": "SYN", "description": "broken syntax",
     "find": "s += x", "replace": "s += "},
    {"id": "M4", "file": "calc.py", "line": 10, "operator": "LOOP", "description": "hangs",
     "find": "    s = 0\n", "replace": "    s = 0\n    while True: pass\n"},
    {"id": "M5", "file": "calc.py", "line": 1, "operator": "X", "description": "not in file",
     "find": "no such text", "replace": "x"},
]


def sh(*args, cwd=None):
    return subprocess.run([sys.executable, MUTATE, *args], cwd=cwd, capture_output=True, text=True)


def project(tests=TESTS):
    root = tempfile.mkdtemp()
    open(os.path.join(root, "calc.py"), "w").write(CALC)
    open(os.path.join(root, "test_calc.py"), "w").write(tests)
    return root


class Harness(unittest.TestCase):
    def test_full_cycle(self):
        root, out = project(), tempfile.mkdtemp()
        r = sh("baseline", "--root", root, "--target", "calc.py", "--tests", PYTEST, "--out", out,
               "--jobs", "2", "--rounds", "2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("canary (target emptied): tests fail", r.stdout)
        mpath = os.path.join(out, "mutants.json")
        json.dump(MUTANTS, open(mpath, "w"))
        r = sh("run", "--out", out, "--mutants", mpath, "--timeout", "5")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        res = json.load(open(os.path.join(out, "results.json")))
        self.assertEqual(res["M1"]["outcome"], "killed")
        self.assertTrue(any("test_clamp" in t for t in res["M1"]["killed_by"]))
        self.assertEqual(res["M2"]["outcome"], "survived")
        self.assertEqual(res["M3"]["outcome"], "invalid")
        self.assertIn("compile", res["M3"]["why"])
        self.assertEqual(res["M4"]["outcome"], "timeout")
        self.assertEqual(res["M5"]["outcome"], "invalid")
        # workspaces are restored: the original code passes again in every one
        for ws in json.load(open(os.path.join(out, "baseline.json")))["workspaces"]:
            self.assertEqual(open(os.path.join(ws, "calc.py")).read(), CALC)
        # the real repo is never touched
        self.assertEqual(open(os.path.join(root, "calc.py")).read(), CALC)

        # triage: M2 is equivalent (x == lo returns lo either way); the score leaves it out
        MUTANTS[1].update(equivalent=True, reason="x == lo returns lo on both paths")
        json.dump(MUTANTS, open(mpath, "w"))
        r = sh("report", "--out", out, "--mutants", mpath)
        self.assertIn("Targeted mutation score: 100%", r.stdout)
        MUTANTS[1].pop("equivalent"); MUTANTS[1].pop("reason")

    def test_new_test_kills_survivor_after_sync(self):
        weak = TESTS.replace("    assert clamp(-5, 0, 10) == 0\n", "")
        self.assertNotEqual(weak, TESTS)
        root, out = project(weak), tempfile.mkdtemp()
        self.assertEqual(sh("baseline", "--root", root, "--target", "calc.py", "--tests", PYTEST,
                            "--out", out, "--jobs", "1", "--rounds", "1").returncode, 0)
        mpath = os.path.join(out, "mutants.json")
        json.dump(MUTANTS[:1], open(mpath, "w"))
        sh("run", "--out", out, "--mutants", mpath)
        self.assertEqual(json.load(open(os.path.join(out, "results.json")))["M1"]["outcome"], "survived")
        open(os.path.join(root, "test_calc.py"), "a").write(
            "\ndef test_below():\n    assert clamp(-5, 0, 10) == 0\n")
        r = sh("run", "--out", out, "--mutants", mpath, "--sync", "test_calc.py")
        self.assertIn("synced test_calc.py", r.stdout)
        self.assertEqual(json.load(open(os.path.join(out, "results.json")))["M1"]["outcome"], "killed")

    def test_flaky_baseline_is_refused(self):
        counter = tempfile.mktemp()
        flaky = TESTS + textwrap.dedent(f"""
            def test_flaky():
                import os
                n = int(open({counter!r}).read()) if os.path.exists({counter!r}) else 0
                open({counter!r}, "w").write(str(n + 1))
                assert n != 2
            """)
        root, out = project(flaky), tempfile.mkdtemp()
        r = sh("baseline", "--root", root, "--target", "calc.py", "--tests", PYTEST, "--out", out,
               "--jobs", "2", "--rounds", "2")
        self.assertEqual(r.returncode, 1)
        self.assertIn("NOT READY", r.stdout)
        self.assertIn("test_flaky", r.stdout)
        r = sh("run", "--out", out, "--mutants", os.devnull)
        self.assertNotEqual(r.returncode, 0)

    def test_canary_catches_tests_that_do_not_use_the_target(self):
        root, out = project("def test_nothing():\n    assert True\n"), tempfile.mkdtemp()
        r = sh("baseline", "--root", root, "--target", "calc.py", "--tests", PYTEST, "--out", out,
               "--jobs", "1", "--rounds", "1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("PROBLEM", r.stdout)

    def test_ambiguous_find_needs_line(self):
        src = "a = 1\nb = 1\n"
        root, out = tempfile.mkdtemp(), tempfile.mkdtemp()
        open(os.path.join(root, "m.py"), "w").write(src)
        open(os.path.join(root, "test_m.py"), "w").write("import m\ndef test():\n    assert m.b == 1\n")
        sh("baseline", "--root", root, "--target", "m.py", "--tests", PYTEST, "--out", out,
           "--jobs", "1", "--rounds", "1")
        mpath = os.path.join(out, "mutants.json")
        json.dump([{"id": "A", "file": "m.py", "find": "= 1", "replace": "= 2"},
                   {"id": "B", "file": "m.py", "line": 2, "find": "= 1", "replace": "= 2"}], open(mpath, "w"))
        sh("run", "--out", out, "--mutants", mpath)
        res = json.load(open(os.path.join(out, "results.json")))
        self.assertEqual(res["A"]["outcome"], "invalid")
        self.assertEqual(res["B"]["outcome"], "killed")


if __name__ == "__main__":
    unittest.main()
