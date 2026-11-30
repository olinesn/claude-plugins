#!/usr/bin/env python3
"""Tests for prs_status.py, with a stub `gh` on PATH that answers from a fixture file. No network.
Run: python3 test_prs_status.py (Python 3.9 or later, macOS or Linux)."""
import json, os, stat, subprocess, sys, tempfile, textwrap, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, "prs_status.py")
sys.path.insert(0, HERE)
import prs_status  # noqa: E402

# Stands in for `gh api`: looks the endpoint up in $FAKE_GH_FIXTURES, logs each call to $FAKE_GH_LOG.
# A fixture {"__error__": "..."} makes the call fail like gh does on an HTTP error.
FAKE_GH = textwrap.dedent("""\
    #!{python}
    import json, os, sys
    args = sys.argv[1:]
    with open(os.environ["FAKE_GH_LOG"], "a") as f:
        f.write(json.dumps(args) + "\\n")
    assert args[0] == "api", args
    path = args[-1]  # prs_status always passes the endpoint last
    with open(os.environ["FAKE_GH_FIXTURES"]) as f:
        fixtures = json.load(f)
    if path not in fixtures:
        sys.stderr.write("gh: Not Found (HTTP 404) " + path + "\\n")
        sys.exit(1)
    body = fixtures[path]
    if isinstance(body, dict) and "__error__" in body:
        sys.stderr.write("gh: " + body["__error__"] + "\\n")
        sys.exit(1)
    print(json.dumps(body))
    """)

R = "o/r"
BASE_SHA = "b" * 40


def pr(n, ref, sha, draft=False, base="dev", login="claude"):
    return {"number": n, "title": "PR %d" % n, "draft": draft, "user": {"login": login},
            "head": {"ref": ref, "sha": sha}, "base": {"ref": base, "sha": "0" * 40},
            "html_url": "https://github.com/o/r/pull/%d" % n}


def run_(name, conclusion, id_=1, status="completed"):
    return {"id": id_, "name": name, "status": status, "conclusion": conclusion if status == "completed" else None}


class Fixture:
    def __init__(self):
        self.f = {}

    def pr(self, p, mergeable_state="clean", behind_by=0, runs=(), statuses=()):
        n, sha = p["number"], p["head"]["sha"]
        self.f["repos/%s/pulls/%d" % (R, n)] = dict(p, mergeable_state=mergeable_state,
                                                     mergeable=mergeable_state != "dirty")
        self.f["repos/%s/compare/%s...%s" % (R, p["base"]["ref"], sha)] = {
            "behind_by": behind_by, "base_commit": {"sha": BASE_SHA}}
        self.f["repos/%s/commits/%s/check-runs?per_page=100&page=1" % (R, sha)] = {
            "total_count": len(runs), "check_runs": list(runs)}
        self.f["repos/%s/commits/%s/status" % (R, sha)] = {"statuses": list(statuses)}


class PrsStatus(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        gh = os.path.join(bindir, "gh")
        with open(gh, "w") as f:
            f.write(FAKE_GH.replace("{python}", sys.executable))
        os.chmod(gh, os.stat(gh).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.log = os.path.join(self.tmp, "gh.log")
        self.fixtures = os.path.join(self.tmp, "fixtures.json")
        self.env = dict(os.environ, PATH=bindir + os.pathsep + os.environ.get("PATH", ""),
                        FAKE_GH_LOG=self.log, FAKE_GH_FIXTURES=self.fixtures, PRS_STATUS_RETRY_DELAY="0")

    def run_tool(self, fx, prs, *args, check=True):
        fx.f["repos/%s/pulls?state=open&per_page=100&page=1" % R] = prs
        with open(self.fixtures, "w") as f:
            json.dump(fx.f, f)
        r = subprocess.run([sys.executable, TOOL, R, *args], env=self.env, capture_output=True, text=True,
                           cwd=self.tmp)
        if check:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return [json.loads(line) for line in f]

    def lines(self, r):
        return {int(line.split()[0][1:]): line for line in r.stdout.splitlines() if line.startswith("#")}

    def test_verdicts_with_required_checks(self):
        fx = Fixture()
        fx.f["repos/%s/rules/branches/dev" % R] = [
            {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "tests"}]}}]
        fx.f["repos/%s/branches/dev/protection/required_status_checks" % R] = {"__error__": "HTTP 403"}
        ok = pr(1, "redteam/a", "1" * 40)
        behind = pr(2, "redteam/b", "2" * 40)
        failing = pr(3, "redteam/c", "3" * 40)
        running = pr(4, "redteam/d", "4" * 40)
        conflict = pr(5, "redteam/e", "5" * 40)
        draft = pr(6, "redteam/f", "6" * 40, draft=True)
        missing = pr(7, "redteam/g", "7" * 40)
        fx.pr(ok, runs=[run_("tests", "failure", 1), run_("tests", "success", 2), run_("lint", "failure", 3)])
        fx.pr(behind, behind_by=3, mergeable_state="behind", runs=[run_("tests", "success")])
        fx.pr(failing, behind_by=2, mergeable_state="blocked", runs=[run_("tests", "timed_out")])
        fx.pr(running, runs=[run_("tests", None, status="in_progress")])
        fx.pr(conflict, mergeable_state="dirty", behind_by=4, runs=[run_("tests", "success")])
        fx.pr(draft, runs=[run_("tests", "failure")])
        fx.pr(missing, runs=[run_("lint", "success")])
        r = self.run_tool(fx, [ok, behind, failing, running, conflict, draft, missing])
        out = self.lines(r)
        self.assertIn("required checks: tests", r.stdout)
        # only the required check counts; a re-run's latest result wins
        self.assertEqual(out[1], "#1 redteam/a 1111111 ready behind=0 merge=clean tests=success "
                                 "-> ready (as of dev@bbbbbbb)")
        self.assertTrue(out[2].endswith("behind=3 merge=behind tests=success -> behind: update"), out[2])
        self.assertTrue(out[3].endswith("-> failing: tests"), out[3])
        self.assertTrue(out[4].endswith("tests=running -> checks running"), out[4])
        self.assertTrue(out[5].endswith("-> conflict"), out[5])
        self.assertIn(" draft ", out[6])
        self.assertTrue(out[6].endswith("-> draft; failing: tests"), out[6])
        self.assertTrue(out[7].endswith("tests=missing -> checks running"), out[7])
        # reads only: no update without --update
        self.assertFalse([c for c in self.calls() if "PUT" in c])

    def test_cancelled_unknown_behind_and_blocked(self):
        fx = Fixture()
        cancelled = pr(1, "x/a", "1" * 40)
        unknown = pr(2, "x/b", "2" * 40)
        blocked = pr(3, "x/c", "3" * 40)
        fx.pr(cancelled, runs=[run_("tests", "success"), run_("macos", "cancelled")])
        fx.pr(unknown, runs=[run_("tests", "success")])
        del fx.f["repos/%s/compare/dev...%s" % (R, "2" * 40)]  # compare fails: 404
        fx.pr(blocked, mergeable_state="blocked", runs=[run_("tests", "success")])
        out = self.lines(self.run_tool(fx, [cancelled, unknown, blocked]))
        self.assertTrue(out[1].endswith("-> cancelled: macos (re-run)"), out[1])
        self.assertTrue(out[2].endswith("behind=? merge=clean tests=success -> behind: unknown"), out[2])
        self.assertTrue(out[3].endswith("-> blocked: review or rule"), out[3])

    def test_no_required_checks_uses_every_check_and_statuses(self):
        fx = Fixture()  # rules and protection both unreadable (404)
        a = pr(1, "fix/a", "a" * 40)
        b = pr(2, "fix/b", "c" * 40)
        fx.pr(a, runs=[run_("lint", "success"), run_("tests", "skipped")],
              statuses=[{"context": "ci/legacy", "state": "error"}])
        fx.pr(b, runs=[])
        r = self.run_tool(fx, [a, b])
        out = self.lines(r)
        self.assertIn("no required checks readable; showing every check", r.stdout)
        self.assertIn("ci/legacy=error lint=success tests=skipped", out[1])
        self.assertTrue(out[1].endswith("-> failing: ci/legacy"), out[1])
        self.assertTrue(out[2].endswith("no checks -> checks running"), out[2])

    def test_filters(self):
        fx = Fixture()
        a = pr(1, "redteam/a", "1" * 40, login="Claude")
        b = pr(2, "other/b", "2" * 40, login="claude")
        c = pr(3, "redteam/c", "3" * 40, login="someone")
        d = pr(4, "redteam/d", "4" * 40, base="main", login="claude")
        for p in (a, b, c, d):
            fx.pr(p, runs=[run_("tests", "success")])
        r = self.run_tool(fx, [a, b, c, d], "--author", "claude", "--head-prefix", "redteam/", "--base", "dev")
        self.assertEqual(sorted(self.lines(r)), [1])
        r = self.run_tool(fx, [a, b, c, d], "--head", "redteam/c")
        self.assertEqual(sorted(self.lines(r)), [3])
        r = self.run_tool(fx, [a, b, c, d], "--head", "redteam/")
        self.assertIn("no open PRs match", r.stdout)
        r = self.run_tool(fx, [a, b, c, d], "--author", "nobody")
        self.assertIn("no open PRs match", r.stdout)

    def test_update_only_behind_without_conflict(self):
        fx = Fixture()
        behind = pr(1, "x/a", "1" * 40)
        conflict = pr(2, "x/b", "2" * 40)
        current = pr(3, "x/c", "3" * 40)
        fx.pr(behind, behind_by=2, mergeable_state="behind")
        fx.pr(conflict, behind_by=2, mergeable_state="dirty")
        fx.pr(current)
        fx.f["repos/%s/pulls/1/update-branch" % R] = {"message": "Updating pull request branch."}
        r = self.run_tool(fx, [behind, conflict, current], "--update")
        puts = [c for c in self.calls() if "PUT" in c]
        self.assertEqual(puts, [["api", "-X", "PUT", "-f", "expected_head_sha=" + "1" * 40,
                                 "repos/o/r/pulls/1/update-branch"]])
        self.assertIn("#1 update requested", r.stdout)

    def test_update_failure_is_reported(self):
        fx = Fixture()
        behind = pr(1, "x/a", "1" * 40)
        fx.pr(behind, behind_by=1, mergeable_state="behind")
        fx.f["repos/%s/pulls/1/update-branch" % R] = {"__error__": "expected head sha didn't match (HTTP 422)"}
        r = self.run_tool(fx, [behind], "--update")
        self.assertIn("#1 update failed: gh: expected head sha didn't match (HTTP 422)", r.stdout)

    def test_unknown_mergeability_is_asked_again(self):
        fx = Fixture()
        p = pr(1, "x/a", "1" * 40)
        fx.pr(p, mergeable_state="unknown", runs=[run_("tests", "success")])
        r = self.run_tool(fx, [p])
        self.assertTrue(self.lines(r)[1].endswith("merge=unknown tests=success -> checks running"), r.stdout)
        self.assertEqual(sum(1 for c in self.calls() if c == ["api", "repos/o/r/pulls/1"]), 2)

    def test_json_output(self):
        fx = Fixture()
        p = pr(1, "x/a", "1" * 40)
        fx.pr(p, runs=[run_("tests", "success")])
        data = json.loads(self.run_tool(fx, [p], "--json").stdout)
        self.assertEqual(data["prs"][0]["verdict"], "ready (as of dev@bbbbbbb)")
        self.assertEqual(data["prs"][0]["behind_by"], 0)

    def test_gh_error_exits_2(self):
        fx = Fixture()
        fx.f["repos/%s/pulls?state=open&per_page=100&page=1" % R] = {"__error__": "HTTP 401: Bad credentials"}
        with open(self.fixtures, "w") as f:
            json.dump(fx.f, f)
        r = subprocess.run([sys.executable, TOOL, R], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("Bad credentials", r.stderr)

    def test_paginates_by_hand(self):
        seen = []

        def fake(path, method=None, fields=None):
            seen.append(path)
            page = int(path.rsplit("=", 1)[1])
            return {"check_runs": [{"id": i} for i in range(100 if page < 3 else 7)]}

        real, prs_status.gh = prs_status.gh, fake
        try:
            items = prs_status.pages("repos/o/r/commits/s/check-runs", "check_runs")
        finally:
            prs_status.gh = real
        self.assertEqual(len(items), 207)
        self.assertEqual(seen[-1], "repos/o/r/commits/s/check-runs?per_page=100&page=3")

    def test_parse_repo(self):
        for url in ("https://github.com/o/r.git", "git@github.com:o/r.git", "https://github.com/o/r",
                    "http://local_proxy@127.0.0.1:1234/git/o/r"):
            self.assertEqual(prs_status.parse_repo(url), "o/r", url)
        self.assertIsNone(prs_status.parse_repo(""))


if __name__ == "__main__":
    unittest.main()
