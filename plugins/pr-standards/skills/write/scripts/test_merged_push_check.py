#!/usr/bin/env python3
"""Tests for merged_push_check.py, pr-standards' hook that refuses a `git push` to a merged pull request's branch, and
push_note.py, the one that says when a push leaves a description behind.

Standard library and git only, and offline: gh and GitHub's REST API are replaced by canned answers.
Run: python3 test_merged_push_check.py"""
import io, json, os, shutil, subprocess, sys, tempfile, unittest
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import merged_push_check as m  # noqa: E402
import push_note  # noqa: E402

SCRIPT = os.path.join(HERE, "merged_push_check.py")
REAL_RUN = subprocess.run
FAKE_GH = os.path.join(os.sep, "fake", "gh")

# (command, [(cwd relative to the test root, push args)])
PARSE_CASES = [
    ("git push", [(".", [])]),
    ("git push -u origin claude/x", [(".", ["-u", "origin", "claude/x"])]),
    ("cd sub && git push origin HEAD", [("sub", ["origin", "HEAD"])]),
    ("git -C sub push", [("sub", [])]),
    ("[ \"$(gh pr view 736 --repo o/r --json state --jq .state)\" = OPEN ] && git push", [(".", [])]),
    ("gh pr view 736 --json state && git fetch && git push", [(".", [])]),  # the command of campy #736
    ("git commit -m 'git push later' && git status", []),
    ("echo git push", []),
    ("cat > body.md <<'EOF'\ngit push origin claude/x\nEOF\ngit status", []),
    ("bash -c 'cd sub; git push'", [("sub", [])]),
    ("GIT_SSH_COMMAND=ssh git push origin a:refs/heads/b", [(".", ["origin", "a:refs/heads/b"])]),
    ("if true; then git push; fi", [(".", [])]),
    ("git log --oneline | head; git push --force-with-lease", [(".", ["--force-with-lease"])]),
    ("git push origin x  # note: git push", [(".", ["origin", "x"])]),
    ("timeout 60 git push", [(".", [])]),
    ("git push 2>&1 | tail -3", [(".", [])]),
    ("git push origin x > out.txt 2>/dev/null", [(".", ["origin", "x"])]),
    ("git push &>/dev/null", [(".", [])]),
    ("cat <<EOF > f.md\ngit push origin y\nEOF\ncd sub\ngit push", [("sub", [])]),
    ("git push --signed origin x", [(".", ["--signed", "origin", "x"])]),
    ("git.exe push origin x", [(".", ["origin", "x"])]),  # Windows
]
# (push args, current branch, upstream merge ref, expected (skip reason or None, names))
TARGET_CASES = [
    (["origin", "--delete", "claude/x"], "w", None, ("delete", [])),
    (["origin", ":claude/x"], "w", None, (None, [])),
    (["--dry-run"], "w", None, ("dry-run", [])),
    (["--tags"], "w", None, ("tags", [])),
    (["origin", "v1.0"], "w", None, (None, ["v1.0"])),
    (["origin", "refs/tags/v1.0"], "w", None, (None, [])),
    (["origin", "HEAD"], "w", None, (None, ["w"])),
    (["origin", "+HEAD:refs/heads/other"], "w", None, (None, ["other"])),
    ([], "w", None, (None, ["w"])),
    ([], "w", "refs/heads/upstream-name", (None, ["w", "upstream-name"])),
    (["-u", "origin", "a", "b:c"], "w", None, (None, ["a", "c"])),
    (["--all"], "w", None, ("all", [])),
    (["-fd", "origin", "x"], "w", None, ("delete", [])),
    (["--signed", "-o", "ci.skip", "origin", "x"], "w", None, (None, ["x"])),
]
MERGED = {"number": 3, "state": "MERGED", "url": "https://github.com/o/r/pull/3", "createdAt": "2026-12-16T09:00:00Z",
          "mergedAt": "2026-12-17T12:29:00Z", "closedAt": "2026-12-17T12:29:00Z", "baseRefName": "dev",
          "headRepository": {"nameWithOwner": "o/r"}}
CLOSED = dict(MERGED, number=4, state="CLOSED", mergedAt=None, url="https://github.com/o/r/pull/4")
OPEN = dict(MERGED, number=6, state="OPEN", mergedAt=None, closedAt=None, createdAt="2026-12-17T13:00:00Z",
            url="https://github.com/o/r/pull/6")
VERDICT_CASES = [  # (prs, refused?)
    ([], False),
    ([OPEN], False),
    ([MERGED], True),
    ([CLOSED], True),
    ([OPEN, MERGED], False),  # a new pull request from the same branch is open
]


def init_repo(path, branch="w", url="https://github.com/o/r.git"):
    REAL_RUN(["git", "init", "-q", "-b", branch, path], check=True, capture_output=True)
    REAL_RUN(["git", "-C", path, "remote", "add", "origin", url], check=True, capture_output=True)


def graphql(nodes, parent=None, me="o/r"):
    repo = {"nameWithOwner": me, "pullRequests": {"nodes": nodes}, "parent": None}
    if parent:
        repo["parent"] = {"nameWithOwner": parent[0], "pullRequests": {"nodes": parent[1]}}
    return json.dumps({"data": {"repository": repo}})


def rest_pr(number, state, merged_at=None, head="o/r", created="2026-12-16T09:00:00Z", base="dev"):
    return {"number": number, "state": state, "html_url": "https://github.com/x/pull/%d" % number,
            "created_at": created, "merged_at": merged_at, "closed_at": merged_at if state == "closed" else None,
            "base": {"ref": base}, "head": {"repo": {"full_name": head}}}


class Fakes(unittest.TestCase):
    """gh and GitHub's REST API replaced by canned answers; every call to either is recorded."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.saved = (m.HOME, m.GH, m.rest, m.subprocess.run)
        m.HOME = self.home
        m.GH = FAKE_GH
        self.gh_calls, self.rest_calls = [], []
        self.gh_answer = (0, graphql([]), "")
        self.rest_answers = {}
        m.rest = self.fake_rest
        m.subprocess.run = self.fake_run

    def tearDown(self):
        m.HOME, m.GH, m.rest, m.subprocess.run = self.saved
        shutil.rmtree(self.home, ignore_errors=True)

    def fake_run(self, argv, **kw):
        if argv[0] != FAKE_GH:
            return REAL_RUN(argv, **kw)
        self.gh_calls.append(argv)
        if isinstance(self.gh_answer, BaseException):
            raise self.gh_answer
        code, out, err = self.gh_answer
        return subprocess.CompletedProcess(argv, code, out, err)

    def fake_rest(self, path):
        self.rest_calls.append(path)
        for prefix, answer in self.rest_answers.items():
            if path.startswith(prefix):
                if isinstance(answer, BaseException):
                    raise answer
                return answer
        raise urllib.error.HTTPError("https://api.github.com/" + path, 404, "Not Found", {}, io.BytesIO(b""))

    def hook_log(self):
        path = os.path.join(self.home, "hook.log")
        if not os.path.exists(path):
            return ""
        with open(path, encoding="utf-8") as f:
            return f.read()


class Parse(unittest.TestCase):
    def test_finds_each_push_and_the_folder_it_runs_in(self):
        root = os.path.realpath(tempfile.mkdtemp())
        for cmd, want in PARSE_CASES:
            with self.subTest(cmd=cmd):
                exp = [(os.path.normpath(os.path.join(root, c)), a) for c, a in want]
                self.assertEqual(m.find_pushes(cmd, root), exp)

    def test_cd_alone_goes_home(self):
        self.assertEqual(m.find_pushes("cd && git push", "/x"), [(os.path.expanduser("~"), [])])


class Targets(unittest.TestCase):
    def setUp(self):
        self.repo = os.path.join(os.path.realpath(tempfile.mkdtemp()), "repo")
        init_repo(self.repo)

    def test_the_branches_a_push_writes(self):
        for args, cur, up, want in TARGET_CASES:
            with self.subTest(args=args, upstream=up):
                REAL_RUN(["git", "-C", self.repo, "config", "--unset-all", "branch.%s.merge" % cur],
                         capture_output=True)
                if up:
                    REAL_RUN(["git", "-C", self.repo, "config", "branch.%s.merge" % cur, up], check=True)
                remote, refspecs, skip = m.parse_push(args)
                names = [] if skip else m.targets(self.repo, remote, refspecs)[1]
                self.assertEqual((skip, names), want)

    def test_the_remote_a_push_goes_to(self):
        self.assertEqual(m.targets(self.repo, None, [])[0], "origin")
        REAL_RUN(["git", "-C", self.repo, "config", "remote.pushDefault", "fork"], check=True)
        self.assertEqual(m.targets(self.repo, None, [])[0], "fork")
        REAL_RUN(["git", "-C", self.repo, "config", "branch.w.pushRemote", "mine"], check=True)
        self.assertEqual(m.targets(self.repo, None, [])[0], "mine")

    def test_the_github_repository(self):
        self.assertEqual(m.github_repo(self.repo, "origin"), ("o", "r"))
        self.assertEqual(m.github_repo(self.repo, "git@github.com:a/b.git"), ("a", "b"))
        self.assertEqual(m.github_repo(self.repo, "https://github.com/a/b/"), ("a", "b"))
        self.assertIsNone(m.github_repo(self.repo, "https://gitlab.com/a/b.git"))
        # a cloud session's remotes go through a local proxy to GitHub
        for url in ("http://local_proxy@127.0.0.1:43017/git/a/b", "http://local_proxy@127.0.0.1:43017/git/a/b.git",
                    "http://localhost:8080/git/a/b/"):
            self.assertEqual(m.github_repo(self.repo, url), ("a", "b"), url)
        for url in ("http://10.0.0.5:8080/git/a/b", "http://127.0.0.1:43017/a/b", "https://git.example.org/git/a/b"):
            self.assertIsNone(m.github_repo(self.repo, url), url)
        REAL_RUN(["git", "-C", self.repo, "remote", "add", "proxy", "http://local_proxy@127.0.0.1:43017/git/o/p"],
                 check=True)
        self.assertEqual(m.github_repo(self.repo, "proxy"), ("o", "p"))
        self.assertIsNone(m.github_repo(self.repo, "no-such-remote"))


class Verdict(unittest.TestCase):
    def test_refused_only_when_none_is_open(self):
        for prs, refused in VERDICT_CASES:
            with self.subTest(prs=[p["state"] for p in prs]):
                self.assertEqual(bool(m.verdict("o", "r", "x", prs)), refused)

    def test_a_merged_ones_message(self):
        text = m.verdict("o", "r", "claude/x", [MERGED])
        for part in ("`claude/x`", "o/r#3", "https://github.com/o/r/pull/3", "was merged on 1", "December 2026",
                     "origin/dev", "new draft pull request", "the pr-standards:write skill",
                     "\"After a pull request is merged or closed\""):
            self.assertIn(part, text)
        self.assertNotIn("CLAUDE.md", text)  # a plugin's message points at the plugin's own rule

    def test_a_closed_ones_message(self):
        text = m.verdict("o", "r", "x", [CLOSED])
        self.assertIn("was closed without merging", text)
        self.assertIn("`gh pr reopen 4`", text)

    def test_the_rule_the_message_names_is_in_the_skill(self):
        with open(os.path.join(os.path.dirname(HERE), "SKILL.md"), encoding="utf-8") as f:
            skill = f.read()
        self.assertIn("**After a pull request is merged or closed", skill)
        self.assertIn("merged_push_check.py", skill)

    def test_one_in_the_parent_is_named_there(self):
        self.assertIn("up/r#3", m.verdict("o", "r", "x", [dict(MERGED, inParent="up/r")]))


class Asking(Fakes):
    def test_one_graphql_call_for_the_branch(self):
        self.gh_answer = (0, graphql([MERGED]), "")
        self.assertEqual([p["number"] for p in m.pulls("o", "r", "claude/x")], [3])
        self.assertEqual(len(self.gh_calls), 1)
        argv = self.gh_calls[0]
        self.assertEqual(argv[:3], [FAKE_GH, "api", "graphql"])
        for field in ("owner=o", "name=r", "head=claude/x"):
            self.assertIn(field, argv)
        self.assertEqual(self.rest_calls, [])

    def test_a_fork_and_its_parent_newest_first_from_this_fork_only(self):
        other = dict(OPEN, number=9, headRepository={"nameWithOwner": "someone/r"})  # same branch name, their fork
        in_parent = dict(MERGED, number=7, createdAt="2026-12-17T08:00:00Z")
        self.gh_answer = (0, graphql([MERGED], parent=("up/r", [other, in_parent])), "")
        got = m.pulls("o", "r", "x")
        self.assertEqual([(p["number"], p.get("inParent")) for p in got], [(7, "up/r"), (3, None)])

    def test_an_unknown_repository_is_no_pull_request(self):
        self.gh_answer = (0, json.dumps({"data": {"repository": None}}), "")
        self.assertEqual(m.pulls("o", "r", "x"), [])

    def test_any_gh_failure_falls_back_to_the_rest_api(self):
        # a cloud session: gh has a token, but GitHub's GraphQL API is blocked for it (found in a cloud check of #68)
        self.rest_repo()
        for answer in ((1, "", "gh: GitHub GraphQL is not available from Claude Code sessions; use the REST API (gh api repos/{owner}/{repo}/...)."), (1, "", "error connecting to api.github.com"), (0, "not json", ""),
                       subprocess.TimeoutExpired("gh", 10), OSError("exec format error")):
            with self.subTest(answer=answer):
                self.gh_answer, self.rest_calls = answer, []
                self.assertEqual([p["state"] for p in m.pulls("o", "r", "x")], ["MERGED"])
                self.assertEqual(len(self.rest_calls), 2)

    def test_when_neither_answers_it_says_why_for_each(self):
        self.gh_answer = (1, "", "gh: GitHub GraphQL is not available from Claude Code sessions; use the REST API (gh api repos/{owner}/{repo}/...).")
        with self.assertRaises(m.Unreachable) as e:
            m.pulls("o", "r", "x")
        self.assertTrue(str(e.exception).startswith("gh: GitHub GraphQL is not available"), str(e.exception))
        self.assertIn("REST API: HTTPError: HTTP Error 404", str(e.exception))
        m.GH = None
        with self.assertRaises(m.Unreachable) as e:
            m.pulls("o", "r", "x")
        self.assertTrue(str(e.exception).startswith("no gh; REST API: "), str(e.exception))

    def rest_repo(self, parent=None):
        self.rest_answers["repos/o/r/pulls?"] = [rest_pr(3, "closed", "2026-12-17T12:29:00Z"),
                                                 rest_pr(9, "open", head="someone/r")]
        self.rest_answers["repos/o/r"] = dict({"full_name": "o/r"}, **({"parent": {"full_name": parent}}
                                                                       if parent else {}))

    def test_without_gh_it_asks_the_rest_api(self):
        m.GH = None
        self.rest_repo()
        got = m.pulls("o", "r", "claude/x")
        self.assertEqual([(p["number"], p["state"], p["baseRefName"]) for p in got], [(3, "MERGED", "dev")])
        self.assertEqual(self.rest_calls[0], "repos/o/r")
        self.assertIn("head=o%3Aclaude%2Fx", self.rest_calls[1])
        self.assertIn("state=all", self.rest_calls[1])
        self.assertEqual(self.gh_calls, [])

    def test_a_signed_out_gh_falls_back_to_the_rest_api(self):
        self.rest_repo()
        for answer in ((4, "", "To get started with GitHub CLI, please run:  gh auth login"),
                       (1, "", "To get started with GitHub CLI, please run:  gh auth login")):
            self.gh_answer, self.rest_calls = answer, []
            self.assertEqual([p["state"] for p in m.pulls("o", "r", "x")], ["MERGED"])
            self.assertEqual(len(self.rest_calls), 2)

    def test_rest_asks_the_parent_with_this_forks_owner(self):
        m.GH = None
        self.rest_repo(parent="up/r")
        self.rest_answers = dict([("repos/up/r/pulls?", [rest_pr(7, "open", head="o/r",
                                                                 created="2026-12-17T13:00:00Z")])],
                                 **self.rest_answers)
        got = m.pulls("o", "r", "x")
        self.assertEqual([(p["number"], p["state"], p.get("inParent")) for p in got],
                         [(7, "OPEN", "up/r"), (3, "MERGED", None)])
        self.assertTrue(self.rest_calls[2].startswith("repos/up/r/pulls?"))
        self.assertIn("head=o%3Ax", self.rest_calls[2])

    def test_rest_states(self):
        self.assertEqual(m.rest_node(rest_pr(1, "open"))["state"], "OPEN")
        self.assertEqual(m.rest_node(rest_pr(1, "closed", "2026-12-17T12:29:00Z"))["state"], "MERGED")
        self.assertEqual(m.rest_node(rest_pr(1, "closed"))["state"], "CLOSED")
        gone = dict(rest_pr(1, "closed"), head={"repo": None})  # its fork was deleted
        self.assertEqual(m.rest_node(gone)["headRepository"], {"nameWithOwner": ""})

    def test_rest_failing_is_unreachable(self):
        m.GH = None
        with self.assertRaises(m.Unreachable):  # 404: a private repository without a token
            m.pulls("o", "r", "x")
        for err in (urllib.error.URLError("no network"), ValueError("not JSON"), OSError("timed out")):
            self.rest_answers = {"repos/o/r": err}
            with self.assertRaises(m.Unreachable):
                m.pulls("o", "r", "x")


class Rest(unittest.TestCase):
    """rest() itself: the request it makes, with urlopen replaced."""

    def setUp(self):
        import urllib.request
        self.urllib = urllib.request
        self.saved = (urllib.request.urlopen, os.environ.get("GH_TOKEN"), os.environ.get("GITHUB_TOKEN"))
        self.requests = []

        def urlopen(req, timeout=None):
            self.requests.append((req, timeout))
            return io.BytesIO(b'{"full_name": "o/r"}')
        urllib.request.urlopen = urlopen
        os.environ.pop("GH_TOKEN", None)
        os.environ.pop("GITHUB_TOKEN", None)

    def tearDown(self):
        self.urllib.urlopen = self.saved[0]
        for k, v in (("GH_TOKEN", self.saved[1]), ("GITHUB_TOKEN", self.saved[2])):
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def test_no_token_no_sign_in(self):
        self.assertEqual(m.rest("repos/o/r"), {"full_name": "o/r"})
        req, timeout = self.requests[0]
        self.assertEqual(req.full_url, "https://api.github.com/repos/o/r")
        self.assertIsNone(req.get_header("Authorization"))
        self.assertTrue(req.get_header("User-agent"))
        self.assertLessEqual(timeout, 5)

    def test_a_token_from_the_environment(self):
        for var in ("GITHUB_TOKEN", "GH_TOKEN"):
            os.environ[var] = "t-" + var
            m.rest("repos/o/r")
            self.assertEqual(self.requests[-1][0].get_header("Authorization"), "Bearer t-" + var)


class Hook(Fakes):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.home, "repo")
        init_repo(self.repo)

    def event(self, command, tool="Bash"):
        return {"session_id": "s", "cwd": self.repo, "tool_name": tool, "tool_input": {"command": command}}

    def test_a_push_to_a_merged_pull_requests_branch_is_refused(self):
        self.gh_answer = (0, graphql([MERGED]), "")
        out = m.answer(self.event("gh pr view 3 --json state && git fetch && git push"))["hookSpecificOutput"]
        self.assertEqual((out["hookEventName"], out["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn("branch `w` of o/r", out["permissionDecisionReason"])
        self.assertIn("head=w", self.gh_calls[0])

    def test_open_or_none_goes_through(self):
        for nodes in ([OPEN], [], [OPEN, MERGED]):
            self.gh_answer = (0, graphql(nodes), "")
            self.assertIsNone(m.answer(self.event("git push origin HEAD")))

    def test_in_a_cloud_session_it_refuses_through_rest(self):
        self.gh_answer = (1, "", "gh: GitHub GraphQL is not available from Claude Code sessions; use the REST API (gh api repos/{owner}/{repo}/...).")
        REAL_RUN(["git", "-C", self.repo, "remote", "set-url", "origin",
                  "http://local_proxy@127.0.0.1:43017/git/o/r"], check=True)
        self.rest_answers = {"repos/o/r/pulls?": [rest_pr(67, "closed", "2026-12-17T12:29:00Z", base="main")],
                             "repos/o/r": {"full_name": "o/r"}}
        out = m.answer(self.event("git push origin no-such-ref:refs/heads/w"))["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("o/r#67", out["permissionDecisionReason"])

    def test_without_a_signed_in_gh_it_still_refuses_through_rest(self):
        m.GH = None
        self.rest_answers = {"repos/o/r/pulls?": [rest_pr(3, "closed", "2026-12-17T12:29:00Z", base="main")],
                             "repos/o/r": {"full_name": "o/r"}}
        out = m.answer(self.event("git push"))["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("origin/main", out["permissionDecisionReason"])

    def test_when_github_cant_be_asked_it_says_so_once_per_session_and_repository_and_logs_each(self):
        for gh in (FAKE_GH, None):  # gh failing, or no gh: both then ask REST, which doesn't answer here
            with self.subTest(gh=gh):
                m.GH = gh
                self.gh_answer = (1, "", "HTTP 502")
                session = "s-%s" % bool(gh)
                ev = dict(self.event("git push"), session_id=session)
                note = m.answer(ev)["hookSpecificOutput"]
                self.assertNotIn("permissionDecision", note)
                for part in ("couldn't ask GitHub about branch `w` of o/r", "HTTPError", "won't say so again for o/r",
                             "gh api 'repos/o/r/pulls?head=o:w&state=all'"):
                    self.assertIn(part, note["additionalContext"])
                self.assertNotIn("gh pr list", note["additionalContext"])  # GraphQL: blocked where this happens
                self.assertIsNone(m.answer(ev))  # the same session and repository: told already
                self.assertIsNone(m.answer(dict(ev, tool_input={"command": "git push origin HEAD:other"})))
                url = dict(ev, tool_input={"command": "git push https://github.com/a/c.git x"})
                self.assertIn("of a/c", m.answer(url)["hookSpecificOutput"]["additionalContext"])  # another one
        other = dict(self.event("git push"), session_id="s3")
        self.assertIn("couldn't ask GitHub", m.answer(other)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.hook_log().count("not checked: branch"), 9)
        self.assertIn("not checked: branch other of o/r", self.hook_log())

    def test_a_session_id_cant_reach_outside_its_folder(self):
        m.GH = None
        m.answer(dict(self.event("git push"), session_id="../../escape"))
        self.assertEqual(os.listdir(os.path.join(self.home, "merged-push-unchecked")), [".._.._escape--o--r"])
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.home), "escape")))

    def test_github_is_not_asked_when_nothing_is_judged(self):
        for command in ("ls -la", "git status", "echo git push", "git push --delete origin x", "git push origin :x",
                        "git push --dry-run", "git push --tags", "git push --all",
                        "git push https://gitlab.com/a/b.git HEAD", "cat <<'EOF' > b.md\ngit push\nEOF"):
            with self.subTest(command=command):
                self.assertIsNone(m.answer(self.event(command)))
        self.assertIsNone(m.answer(self.event("git push", tool="Read")))
        self.assertIsNone(m.answer({"tool_name": "Bash", "tool_input": {"command": ["git", "push"]}}))
        self.assertEqual((self.gh_calls, self.rest_calls), ([], []))

    def test_each_branch_is_asked_once(self):
        REAL_RUN(["git", "-C", self.repo, "config", "branch.w.merge", "refs/heads/up"], check=True)
        self.gh_answer = (0, graphql([]), "")
        self.assertIsNone(m.answer(self.event("git push origin w w up")))
        self.assertEqual([[a for a in c if a.startswith("head=")] for c in self.gh_calls], [["head=w"], ["head=up"]])

    def test_a_cloud_sessions_proxy_remote(self):
        REAL_RUN(["git", "-C", self.repo, "remote", "set-url", "origin",
                  "http://local_proxy@127.0.0.1:43017/git/o/r"], check=True)
        self.gh_answer = (0, graphql([MERGED]), "")
        for command in ("git push", "git push origin HEAD",
                        "git push http://local_proxy@127.0.0.1:43017/git/o/r x:refs/heads/w"):
            with self.subTest(command=command):
                out = m.answer(self.event(command))["hookSpecificOutput"]
                self.assertEqual(out["permissionDecision"], "deny")
                self.assertIn("branch `w` of o/r", out["permissionDecisionReason"])
        self.assertIn("owner=o", self.gh_calls[0])
        self.assertIn("name=r", self.gh_calls[0])

    def test_a_url_remote_and_a_cd(self):
        sub = os.path.join(self.home, "other")
        init_repo(sub, branch="b", url="git@github.com:a/c.git")
        self.gh_answer = (0, graphql([dict(MERGED, headRepository={"nameWithOwner": "a/c"})], me="a/c"), "")
        out = m.answer(self.event("cd ../other && git push"))["hookSpecificOutput"]
        self.assertIn("branch `b` of a/c", out["permissionDecisionReason"])


class PushNote(Fakes):
    """push_note.py: a pull request's description that is older than the commits on it, after real pushes to a local
    repository standing in for GitHub."""
    PR = dict(OPEN, createdAt="2026-12-23T10:00:00Z", lastEditedAt="2026-12-23T12:00:00Z")

    def setUp(self):
        super().setUp()
        self.repo, self.hub = os.path.join(self.home, "repo"), os.path.join(self.home, "hub.git")
        REAL_RUN(["git", "init", "-q", "--bare", self.hub], check=True, capture_output=True)
        init_repo(self.repo, "dev")
        self.commit("base", "09:00")
        self.push("dev")
        self.git("switch", "-q", "-c", "w")
        self.commit("first", "09:30")
        self.push("w")
        self.gh_answer = (0, graphql([self.PR]), "")

    def git(self, *args, at="09:00"):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", GIT_COMMITTER_DATE="2026-12-23T%s:00Z" % at)
        return REAL_RUN(["git", "-C", self.repo, *args], check=True, capture_output=True, text=True, env=env).stdout

    def commit(self, subject, at):
        self.git("commit", "-q", "--allow-empty", "-m", subject, at=at)

    def push(self, branch):
        self.git("remote", "set-url", "origin", self.hub)
        self.git("push", "-q", "origin", branch)
        self.git("remote", "set-url", "origin", "https://github.com/o/r.git")

    def note(self, command="git push", session="s", output=""):
        out = push_note.answer({"session_id": session, "cwd": self.repo, "tool_name": "Bash", "tool_response": {
            "stdout": output, "stderr": ""}, "tool_input": {"command": command}})
        return out and out["hookSpecificOutput"]["additionalContext"]

    def test_commits_newer_than_the_description_are_named(self):
        self.commit("change the limit", "12:30")
        self.push("w")
        note = self.note("git add -A && git commit -qm x && git push 2>&1 | tail -1")
        self.assertIn("https://github.com/o/r/pull/6's description was last written on 23 December 2026 at", note)
        self.assertIn("before 1 commit now on it:\n- ", note)
        self.assertIn(" change the limit\n", note)
        self.assertNotIn("first", note)
        self.assertIn("lastEditedAt", " ".join(self.gh_calls[0]))

    def test_nothing_to_say(self):
        self.assertIsNone(self.note())  # the description was edited after every commit
        self.commit("described before it was pushed", "11:30")
        self.push("w")
        self.assertIsNone(self.note())
        self.commit("not pushed: the push failed, or never ran", "12:30")
        self.assertIsNone(self.note("git push | tail -1"))
        self.push("w")
        for command in ("git status", "git push --dry-run", "git push origin :w", "echo git push"):
            self.assertIsNone(self.note(command), command)
        for prs in ([], [MERGED]):
            self.gh_answer = (0, graphql(prs), "")
            self.assertIsNone(self.note())

    def test_the_base_branchs_commits_dont_count(self):
        self.git("switch", "-q", "dev")
        self.commit("someone else's work", "12:10")
        self.push("dev")
        self.git("switch", "-q", "w")
        self.git("merge", "-q", "--no-ff", "-m", "merge dev", "dev", at="12:20")
        self.push("w")
        self.assertIsNone(self.note())

    def test_once_per_session_and_version_of_the_description(self):
        self.commit("a", "12:30")
        self.push("w")
        self.assertIsNotNone(self.note())
        self.commit("b", "12:40")
        self.push("w")
        self.assertIsNone(self.note())
        self.assertIsNotNone(self.note(session="another"))
        self.gh_answer = (0, graphql([dict(self.PR, lastEditedAt="2026-12-23T12:45:00Z")]), "")
        self.assertIsNone(self.note())
        self.commit("c", "12:50")
        self.push("w")
        note = self.note()
        self.assertIn("1 commit now on it", note)
        self.assertIn(" c\n", note)

    def test_a_description_never_edited_counts_from_when_it_was_opened(self):
        self.gh_answer = (0, graphql([dict(self.PR, lastEditedAt=None)]), "")
        self.commit("later", "10:30")
        self.push("w")
        self.assertIn(" later\n", self.note())

    def test_a_long_list_is_cut(self):
        for i in range(8):
            self.commit("change %d" % i, "12:3%d" % i)
        self.push("w")
        note = self.note()
        self.assertIn("before 8 commits now on it", note)
        self.assertEqual(note.count("\n- "), 7)
        self.assertIn("- and 2 more", note)

    def test_where_only_the_rest_api_answers_it_names_what_the_push_sent(self):
        # a cloud session: GraphQL is blocked, and REST has no time for a description's last edit
        self.gh_answer = (1, "", "blocked")
        self.rest_answers = {"repos/o/r/pulls": [rest_pr(6, "open")], "repos/o/r": {"full_name": "o/r"}}
        self.commit("sent now", "11:00")
        self.push("w")
        note = self.note()
        self.assertIn("this push added 1 commit to https://github.com/x/pull/6, whose description may be older", note)
        self.assertIn(" sent now\n", note)

    def test_marked_ready_with_an_older_description(self):
        def pr(edited, body="", edits=()):
            commits = [("a1", "2026-12-23T11:00:00Z", "old", 1), ("b2", "2026-12-23T12:30:00Z", "new", 1),
                       ("c3", "2026-12-23T12:40:00Z", "merge dev", 2)]
            return json.dumps({"data": {"repository": {"pullRequest": {
                "url": "https://github.com/o/r/pull/6", "state": "OPEN", "createdAt": "2026-12-23T10:00:00Z",
                "lastEditedAt": edited, "body": body, "userContentEdits": {"nodes": [
                    {"editedAt": at, "diff": text} for at, text in edits]}, "commits": {"nodes": [{"commit": {
                    "abbreviatedOid": oid, "committedDate": at, "messageHeadline": subject,
                    "parents": {"totalCount": parents}}} for oid, at, subject, parents in commits]}}}}})
        said = '\u2713 Pull request o/r#6 is marked as "ready for review"\n'  # as gh 2 prints it
        self.gh_answer = (0, pr("2026-12-23T12:00:00Z"), "")
        for _ in range(2):  # each time
            note = self.note("gh pr ready 6 --repo o/r", output=said)
            self.assertIn("before 1 commit now on it:\n- b2 new\n", note)
            self.assertIn("now: it is marked ready", note)
        self.assertIsNone(self.note("gh pr ready 6 --undo", output='Pull request o/r#6 is converted to "draft"'))
        self.assertIsNone(self.note("cat notes.txt", output=said))
        self.gh_answer = (0, pr("2026-12-23T12:35:00Z"), "")
        self.assertIsNone(self.note("gh pr ready 6", output=said))
        # CI's result written into "Checks run" just before, as the owner's rule asks, leaves the rest as old as it was
        # (its architect review, R5.C2); an edit elsewhere doesn't
        old = "## Why\nx\n## Checks run\n- CI: running\n## Docs\nnone"
        checks = old.replace("running", "passed")
        history = [("2026-12-23T12:50:00Z", checks), ("2026-12-23T12:00:00Z", old), ("2026-12-23T10:00:00Z", "## Why")]
        self.gh_answer = (0, pr("2026-12-23T12:50:00Z", checks, history), "")
        note = self.note("gh pr ready 6", output=said)
        self.assertIn("description, apart from its checks, was last written on", note)
        self.assertIn("before 1 commit now on it:\n- b2 new\n", note)
        changed = checks.replace("\nx\n", "\ny\n")
        self.gh_answer = (0, pr("2026-12-23T12:50:00Z", changed, [("2026-12-23T12:50:00Z", changed), *history[1:]]), "")
        self.assertIsNone(self.note("gh pr ready 6", output=said))

    def test_it_never_fails_the_session(self):
        self.commit("a", "12:30")
        self.push("w")
        script = os.path.join(HERE, "push_note.py")
        for stdin in ("", "not json", "[]", json.dumps({"tool_name": "Bash", "tool_input": {"command": 7}}),
                      json.dumps({"tool_name": "Bash", "tool_input": {"command": "gh pr ready 6"}, "tool_response": "x"})):
            r = REAL_RUN([sys.executable, script], input=stdin, capture_output=True, text=True, timeout=60,
                         env=dict(os.environ, PR_STANDARDS_HOME=self.home))
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), stdin)

    def test_the_hook_runs_it_after_each_bash_call(self):
        with open(os.path.join(HERE, "..", "..", "..", "hooks", "hooks.json"), encoding="utf-8") as f:
            groups = json.load(f)["hooks"]["PostToolUse"]
        self.assertEqual([g["matcher"] for g in groups if any("push_note.py" in h["command"] for h in g["hooks"])],
                         ["Bash"])


class Script(unittest.TestCase):
    """The script as the hook runs it: a separate Python reading the event on stdin."""

    def run_script(self, stdin, env=None):
        return REAL_RUN([sys.executable, SCRIPT], input=stdin, capture_output=True, text=True, timeout=60,
                        env=env or dict(os.environ, PR_STANDARDS_HOME=tempfile.mkdtemp()))

    def test_quiet_and_exit_0_on_anything_but_a_push(self):
        for stdin in ("", "{}", "not json", "[]", json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})):
            with self.subTest(stdin=stdin):
                r = self.run_script(stdin)
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_gh_and_git_are_found_on_path(self):
        d = tempfile.mkdtemp()
        probe = "import merged_push_check as m; print(m.GH); print(m.GIT)"
        env = dict(os.environ, PATH=d)
        r = REAL_RUN([sys.executable, "-c", probe], cwd=HERE, env=env, capture_output=True, text=True)
        self.assertEqual(r.stdout.split(), ["None", "git"], r.stderr)  # none there: no fixed path is tried
        gh = os.path.join(d, "gh.exe" if os.name == "nt" else "gh")
        with open(gh, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(gh, 0o755)
        r = REAL_RUN([sys.executable, "-c", probe], cwd=HERE, env=env, capture_output=True, text=True)
        self.assertEqual(os.path.normcase(r.stdout.split("\n")[0]), os.path.normcase(gh), r.stderr)


if __name__ == "__main__":
    unittest.main()
