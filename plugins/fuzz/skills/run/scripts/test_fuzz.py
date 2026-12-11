#!/usr/bin/env python3
"""Tests for fuzz.py on a toy project (needs pytest and hypothesis). Run: python3 test_fuzz.py"""
import argparse, contextlib, importlib.util, io, json, os, subprocess, sys, tempfile, textwrap, types, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FUZZ = os.path.join(HERE, "fuzz.py")
PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider tests"

CONFTEST = textwrap.dedent("""\
    import os
    from hypothesis import settings
    settings.register_profile("ci", max_examples=50, derandomize=True, deadline=None, database=None)
    settings.register_profile("explore", max_examples=300, derandomize=False, deadline=None, database=None)
    settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))
    """)


def project(tests, conftest=CONFTEST):
    root = tempfile.mkdtemp()
    os.makedirs(os.path.join(root, "tests"))
    open(os.path.join(root, "tests", "conftest.py"), "w").write(conftest)
    open(os.path.join(root, "tests", "test_props.py"), "w").write(textwrap.dedent(tests))
    return root


# Where one of these is set, Hypothesis derandomizes every profile that doesn't say otherwise (its `_CI_VARS`), so a CI
# runner would hide what these tests check. They run as on a developer's machine
HYPOTHESIS_CI_VARS = {"CI", "__TOX_ENVIRONMENT_VARIABLE_ORIGINAL_CI", "TF_BUILD", "bamboo.buildKey", "BUILDKITE",
                      "CIRCLECI", "CIRRUS_CI", "CODEBUILD_BUILD_ID", "GITHUB_ACTIONS", "GITLAB_CI", "HEROKU_TEST_RUN_ID",
                      "TEAMCITY_VERSION"}
ENV = {k: v for k, v in os.environ.items() if k not in HYPOTHESIS_CI_VARS}


def fuzz(*args):
    return subprocess.run([sys.executable, FUZZ, *args], capture_output=True, text=True, env=ENV)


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
        env = dict(ENV, COLUMNS="80")
        r = subprocess.run([sys.executable, FUZZ, "explore", "--root", root, "--tests", PYTEST, "--minutes", "0.05",
                            "--out", out], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # beside a short name, whose header matched, the long one used to be lost
        found = sorted(f["test"] for f in json.load(open(os.path.join(out, "failures.json")))["failures"])
        self.assertEqual(found, sorted([name, "test_short"]))

    def test_explore_counts_no_round_cut_off_at_the_time_limit(self):
        # a round still running a minute past the limit is unfinished, not failed: it must read neither as a failure
        # nor as a round. Such rounds take minutes, so the runs and the clock are stood in for: a 2 s round, then one
        # that starts with 598 s of the 10 minutes left and is stopped 60 s past them
        spec = importlib.util.spec_from_file_location("fuzz_under_test", FUZZ)
        fz = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fz)
        clock, runs = [0.0], iter([(0, "1 passed", 2.0), (-1, "", 658.0)])

        def run(*args, **kwargs):
            code, out, secs = next(runs)
            clock[0] += secs
            return code, out, secs
        fz.run, fz.time = run, types.SimpleNamespace(time=lambda: clock[0])
        out = tempfile.mkdtemp()
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            fz.cmd_explore(argparse.Namespace(root=out, tests="pytest tests", minutes=10, out=out, first_seed=1))
        self.assertNotRegex(printed.getvalue(), r"\bfail\b")
        self.assertIn("seed 2: cut off at the time limit after 658s", printed.getvalue())
        report = json.load(open(os.path.join(out, "failures.json")))
        self.assertEqual((report["rounds"], report["seeds"], report["cut_off_seed"]), (1, [1, 1], 2))
        self.assertIn("seeds 1–1. Seed 2 was cut off", open(os.path.join(out, "report.md")).read())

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
        self.assertIn("the same inputs both runs", r.stdout)
        self.assertRegex(r.stdout, r"ci run 1: exit 0, [\d.]+s, [1-9]\d* inputs")  # the inputs were really read

    def test_check_catches_a_ci_profile_that_is_not_derandomized(self):
        # passes both times, so the results alike can't show it: only the inputs differ. A mutant's verdict, or a
        # rare input in CI, would then change from run to run
        root = project("""
            from hypothesis import given, strategies as st
            @given(st.integers())
            def test_abs(x):
                assert abs(x) >= 0
            """, conftest=CONFTEST.replace("derandomize=True, ", ""))
        r = fuzz("check", "--root", root, "--tests", PYTEST)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("NOT DETERMINISTIC: the ci profile tried different inputs", r.stderr)

    def test_explore_reports_a_state_machines_steps(self):
        root = project("""
            from hypothesis import strategies as st
            from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
            class Store:
                def __init__(self):
                    self.values, self.saved = {}, None
                def save(self):
                    self.saved = self.values          # a bug: shares the dict, so later changes reach the save
                def restore(self):
                    self.values = dict(self.saved)
            class StoreMachine(RuleBasedStateMachine):
                def __init__(self):
                    super().__init__()
                    self.store, self.model, self.saved = Store(), {}, None
                @rule(k=st.sampled_from("ab"), v=st.integers(0, 3))
                def change(self, k, v):
                    self.store.values[k] = v
                    self.model[k] = v
                @rule()
                def save(self):
                    self.store.save()
                    self.saved = dict(self.model)
                @precondition(lambda self: self.saved is not None)
                @rule()
                def restore(self):
                    self.store.restore()
                    self.model = dict(self.saved)
                @invariant()
                def same_as_the_model(self):
                    assert self.store.values == self.model
            TestStore = StoreMachine.TestCase
            """)
        out = tempfile.mkdtemp()
        r = fuzz("explore", "--root", root, "--tests", PYTEST, "--minutes", "0.05", "--out", out)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        [f] = json.load(open(os.path.join(out, "failures.json")))["failures"]
        self.assertEqual(f["test"], "TestStore.runTest")
        steps = f["example"].splitlines()  # the steps to turn into a plain regression test, one per line
        self.assertEqual(steps[0], "state = StoreMachine()")
        self.assertEqual(steps[-1], "state.teardown()")
        self.assertIn("state.restore()", steps)
        self.assertIn("state.teardown()", open(os.path.join(out, "report.md")).read())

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
