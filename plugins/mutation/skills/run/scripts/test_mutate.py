#!/usr/bin/env python3
"""Tests for mutate.py on a toy project. Run: python3 test_mutate.py"""
import json, os, shutil, subprocess, sys, tempfile, textwrap, unittest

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
        # an absolute path inside the root works too (it used to raise shutil.SameFileError)
        r = sh("run", "--out", out, "--mutants", mpath, "--sync", os.path.join(root, "test_calc.py"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("synced test_calc.py", r.stdout)
        self.assertEqual(json.load(open(os.path.join(out, "results.json")))["M1"]["outcome"], "killed")
        # both rounds are kept, and the report shows the score before and after
        rounds = json.load(open(os.path.join(out, "rounds.json")))
        self.assertEqual([x["results"]["M1"]["outcome"] for x in rounds], ["survived", "killed"])
        self.assertEqual(rounds[1]["synced"], ["test_calc.py"])
        r = sh("report", "--out", out, "--mutants", mpath)
        self.assertIn("## Rounds", r.stdout)
        self.assertIn("| 1 | 1 |", r.stdout)
        self.assertRegex(r.stdout, r"\| 1 \|.*\| 0% \(0/1\) \|")
        self.assertRegex(r.stdout, r"\| 2 \|.*\| 100% \(1/1\) \|")
        self.assertIn("round 2: M1 survived → killed by `test_below`", r.stdout)
        # a path outside the root is refused, not copied
        r = sh("run", "--out", out, "--mutants", mpath, "--sync", os.path.join(tempfile.mkdtemp(), "x.py"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not inside", r.stderr)

    def test_every_sync_is_kept(self):
        # `--sync a --sync b` used to keep only b, without a word: the round ran against the old copy of a
        weak = TESTS.replace("    assert clamp(-5, 0, 10) == 0\n", "")
        root, out = project(weak), tempfile.mkdtemp()
        self.assertEqual(sh("baseline", "--root", root, "--target", "calc.py", "--tests", PYTEST,
                            "--out", out, "--jobs", "1", "--rounds", "1").returncode, 0)
        mpath = os.path.join(out, "mutants.json")
        json.dump(MUTANTS[:1], open(mpath, "w"))
        # only the first file named holds the test that kills M1
        open(os.path.join(root, "test_calc.py"), "a").write(
            "\ndef test_below():\n    assert clamp(-5, 0, 10) == 0\n")
        for name in ("test_b.py", "test_c.py"):
            open(os.path.join(root, name), "w").write("def test_other():\n    assert True\n")
        r = sh("run", "--out", out, "--mutants", mpath, "--sync", "test_calc.py", "test_b.py", "--sync", "test_c.py")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.load(open(os.path.join(out, "rounds.json")))[0]["synced"],
                         ["test_calc.py", "test_b.py", "test_c.py"])
        self.assertEqual(json.load(open(os.path.join(out, "results.json")))["M1"]["outcome"], "killed")

    def test_flaky_baseline_is_refused(self):
        counter = tempfile.mktemp()
        flaky = TESTS + textwrap.dedent(f"""
            def test_flaky():
                # each run claims the next number atomically (O_EXCL), so exactly one of the parallel runs gets 1 and
                # fails; a shared counter file could be read by two runs at once and then fail in none of them
                import itertools, os
                for n in itertools.count():
                    try:
                        os.close(os.open({counter!r} + "." + str(n), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                        break
                    except FileExistsError:
                        pass
                assert n != 1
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

    def test_custom_check_marks_mutant_invalid_not_killed(self):
        root, out = project(), tempfile.mkdtemp()
        # a check that rejects any file containing "BAD"
        check = f'{sys.executable} -c "import sys; sys.exit(\'BAD\' in open(sys.argv[1]).read())" {{file}}'
        self.assertEqual(sh("baseline", "--root", root, "--target", "calc.py", "--tests", PYTEST,
                            "--out", out, "--jobs", "1", "--rounds", "1", "--check", check).returncode, 0)
        mpath = os.path.join(out, "mutants.json")
        json.dump([{"id": "C1", "file": "calc.py", "find": "return lo", "replace": "return hi  # BAD"},
                   {"id": "C2", "file": "calc.py", "find": "return lo", "replace": "return hi"}],
                  open(mpath, "w"))
        sh("run", "--out", out, "--mutants", mpath)
        res = json.load(open(os.path.join(out, "results.json")))
        self.assertEqual(res["C1"]["outcome"], "invalid")
        self.assertIn("syntax check", res["C1"]["why"])
        self.assertEqual(res["C2"]["outcome"], "killed")
        self.assertEqual(open(os.path.join(root, "calc.py")).read(), CALC)
        # --check none on run turns it off: the same mutant now reaches the tests
        sh("run", "--out", out, "--mutants", mpath, "--only", "C1", "--check", "none")
        self.assertEqual(json.load(open(os.path.join(out, "results.json")))["C1"]["outcome"], "killed")

    def test_link_puts_shared_folder_in_each_workspace(self):
        root, out = project(TESTS + textwrap.dedent("""
            def test_needs_node_modules():
                assert open("node_modules/pkg/marker").read() == "ok"
            """)), tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "node_modules", "pkg"))
        open(os.path.join(root, "node_modules", "pkg", "marker"), "w").write("ok")
        args = ["baseline", "--root", root, "--target", "calc.py", "--tests", PYTEST, "--out", out,
                "--jobs", "2", "--rounds", "1"]
        # without --link the copy leaves node_modules out and the baseline fails
        self.assertEqual(sh(*args).returncode, 1)
        r = sh(*args, "--link", "node_modules")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for ws in json.load(open(os.path.join(out, "baseline.json")))["workspaces"]:
            self.assertTrue(os.path.islink(os.path.join(ws, "node_modules")))
        # a second baseline rebuilds the workspaces: removing a link must not delete the repo's folder
        self.assertEqual(sh(*args, "--link", "node_modules").returncode, 0)
        self.assertEqual(open(os.path.join(root, "node_modules", "pkg", "marker")).read(), "ok")
        self.assertNotEqual(sh(*args, "--link", "nope").returncode, 0)
        # given twice, both folders are linked (only the last one used to be)
        os.makedirs(os.path.join(root, "venv"))
        r = sh(*args, "--link", "node_modules", "--link", "venv")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for ws in json.load(open(os.path.join(out, "baseline.json")))["workspaces"]:
            for name in ("node_modules", "venv"):
                self.assertTrue(os.path.islink(os.path.join(ws, name)), name)


NODE = shutil.which("node")
CALC_JS = "export function clamp(x, lo, hi) {\n  if (x < lo) return lo;\n  if (x > hi) return hi;\n  return x;\n}\n"
TEST_JS = textwrap.dedent("""\
    import assert from "node:assert/strict";
    import { clamp } from "../src/calc.mjs";
    assert.equal(clamp(-5, 0, 10), 0);
    assert.equal(clamp(50, 0, 10), 10);
    console.log("ok");
    """)


@unittest.skipUnless(NODE, "node is not installed")
class Node(unittest.TestCase):
    def test_js_mutant_that_does_not_parse_is_invalid_not_killed(self):
        root, out = tempfile.mkdtemp(), tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "src")); os.makedirs(os.path.join(root, "tests"))
        open(os.path.join(root, "src", "calc.mjs"), "w").write(CALC_JS)
        open(os.path.join(root, "tests", "test-calc.mjs"), "w").write(TEST_JS)
        r = sh("baseline", "--root", root, "--target", "src/calc.mjs", "--tests",
               "node tests/test-calc.mjs && node tests/test-calc.mjs", "--out", out, "--jobs", "2", "--rounds", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        mpath = os.path.join(out, "mutants.json")
        json.dump([{"id": "J1", "file": "src/calc.mjs", "find": "if (x < lo) return lo;",
                    "replace": "if (x < lo) return lo;;}"},
                   {"id": "J2", "file": "src/calc.mjs", "find": "return lo;", "replace": "return hi;"},
                   {"id": "J3", "file": "src/calc.mjs", "find": "x > hi", "replace": "x >= hi"}],
                  open(mpath, "w"))
        sh("run", "--out", out, "--mutants", mpath, "--timeout", "30")
        res = json.load(open(os.path.join(out, "results.json")))
        self.assertEqual(res["J1"]["outcome"], "invalid", res["J1"])
        self.assertIn("node --check", res["J1"]["why"])
        self.assertEqual(res["J2"]["outcome"], "killed")
        self.assertEqual(res["J3"]["outcome"], "survived")
        r = sh("report", "--out", out, "--mutants", mpath)
        self.assertIn("Targeted mutation score: 50%", r.stdout)


if __name__ == "__main__":
    unittest.main()
