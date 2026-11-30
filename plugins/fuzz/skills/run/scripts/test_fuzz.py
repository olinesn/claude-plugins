#!/usr/bin/env python3
"""Tests for fuzz.py on a toy project (needs pytest and hypothesis). Run: python3 test_fuzz.py"""
import json, os, subprocess, sys, tempfile, textwrap, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FUZZ = os.path.join(HERE, "fuzz.py")
PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider tests"

CONFTEST = textwrap.dedent("""\
    import os
    from hypothesis import settings
    settings.register_profile("ci", max_examples=50, derandomize=True, deadline=None, database=None)
    settings.register_profile("explore", max_examples=300, deadline=None, database=None)
    settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))
    """)


def project(tests, conftest=CONFTEST):
    root = tempfile.mkdtemp()
    os.makedirs(os.path.join(root, "tests"))
    open(os.path.join(root, "tests", "conftest.py"), "w").write(conftest)
    open(os.path.join(root, "tests", "test_props.py"), "w").write(textwrap.dedent(tests))
    return root


def fuzz(*args):
    return subprocess.run([sys.executable, FUZZ, *args], capture_output=True, text=True)


class Fuzz(unittest.TestCase):
    def test_explore_finds_shrinks_and_dedupes(self):
        root = project("""
            from hypothesis import given, strategies as st
            def clamp(x, lo, hi):            # a bug: hi is never applied
                return max(lo, x)
            @given(st.integers(), st.integers(0, 10))
            def test_clamp_stays_in_range(x, hi):
                assert 0 <= clamp(x, 0, hi) <= hi
            @given(st.lists(st.integers()))
            def test_sorted_is_sorted(xs):
                assert sorted(xs) == sorted(sorted(xs))
            """)
        out = tempfile.mkdtemp()
        r = fuzz("explore", "--root", root, "--tests", PYTEST, "--minutes", "0.15", "--out", out)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rep = json.load(open(os.path.join(out, "failures.json")))
        self.assertEqual(len(rep["failures"]), 1)  # one bug, however many rounds hit it
        f = rep["failures"][0]
        self.assertEqual(f["test"], "test_clamp_stays_in_range")
        self.assertIn("test_clamp_stays_in_range(", f["example"])
        self.assertIn("--hypothesis-seed=", f["reproduce"])
        self.assertGreater(rep["rounds"], 1)
        self.assertIn("1 distinct failure", open(os.path.join(out, "report.md")).read())

    def test_a_long_test_name_is_still_reported(self):
        # pytest pads a failing test's header to the terminal width; a long name once left one underscore each side,
        # and its failures went unreported
        name = "test_" + "a_rule_with_a_long_name_that_fills_the_header_" * 3
        root = project(f"""
            from hypothesis import given, strategies as st
            @given(st.integers())
            def {name}(x):
                assert x < 50
            @given(st.integers())
            def test_short(x):
                assert x > -50
            """)
        out = tempfile.mkdtemp()
        env = dict(os.environ, COLUMNS="80")
        r = subprocess.run([sys.executable, FUZZ, "explore", "--root", root, "--tests", PYTEST, "--minutes", "0.05",
                            "--out", out], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # beside a short name, whose header matched, the long one used to be lost
        found = sorted(f["test"] for f in json.load(open(os.path.join(out, "failures.json")))["failures"])
        self.assertEqual(found, sorted([name, "test_short"]))

    def test_explore_needs_the_profiles(self):
        root = project("""
            from hypothesis import given, strategies as st
            @given(st.integers())
            def test_x(x):
                assert True
            """, conftest="")
        r = fuzz("explore", "--root", root, "--tests", PYTEST, "--minutes", "0.1", "--out", tempfile.mkdtemp())
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("explore", r.stderr)

    def test_check_passes_a_deterministic_ci_profile(self):
        root = project("""
            from hypothesis import given, strategies as st
            @given(st.integers())
            def test_abs(x):
                assert abs(x) >= 0
            """)
        r = fuzz("check", "--root", root, "--tests", PYTEST)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("deterministic", r.stdout)

    def test_check_catches_a_ci_profile_that_would_flake(self):
        # stands in for an input-dependent rare failure: passes on one run, fails on the next (a counter file)
        counter = tempfile.mktemp()
        root = project(f"""
            import os
            from hypothesis import given, settings, strategies as st
            @settings(max_examples=1)
            @given(st.integers())
            def test_alternates(x):
                n = int(open({counter!r}).read()) if os.path.exists({counter!r}) else 0
                open({counter!r}, "w").write(str(n + 1))
                assert n % 2 == 0
            """)
        r = fuzz("check", "--root", root, "--tests", PYTEST)
        self.assertEqual(r.returncode, 1)
        self.assertIn("NOT DETERMINISTIC", r.stderr)

if __name__ == "__main__":
    unittest.main()
