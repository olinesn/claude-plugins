#!/usr/bin/env python3
"""Tests for pr_check.py, the pr-standards hook. Standard library and git only. Run: python3 test_pr_check.py"""
import json, os, shlex, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pr_check  # noqa: E402

SCRIPT = os.path.join(HERE, "pr_check.py")
GOOD = ("## What went wrong\nIt broke.\n\n## Change\n- `x.py`\n\n## Checks run\n- tests: passed\n\n"
        "## Not checked\n- live use\n\n---\n🤖 Generated with Claude Code\n")
BARE = "Fixes the thing.\n- `x.py`\n"


def bash(command, cwd, sid="s1"):
    return {"session_id": sid, "cwd": cwd, "tool_name": "Bash", "tool_input": {"command": command}}


class Base(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        pr_check.HOME = self.home
        self.repo = tempfile.mkdtemp()
        for args in (["init", "-q", "-b", "feature"], ["remote", "add", "origin", "https://github.com/o/r.git"]):
            subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True)
        self.remote_calls = []
        self._remote = pr_check.remote_template
        pr_check.remote_template = lambda repo: self.remote_calls.append(repo) or self.remote_answer
        self.remote_answer = None

    def tearDown(self):
        pr_check.remote_template = self._remote

    def write(self, rel, text):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def denied(self, data):
        answer = pr_check.check(data)
        if answer is None:
            return None
        out = answer["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        return out["permissionDecisionReason"]


class Reading(Base):
    def test_gh_pr_create_body_forms(self):
        for cmd in (f"gh pr create -t T --body {shlex.quote(GOOD)}",
                    f"gh pr create -t T -b {shlex.quote(GOOD)}",
                    f"cd {self.repo} && gh pr create --title T --body=\"$(cat <<'EOF'\n{GOOD}EOF\n)\"",
                    f"gh pr create --title T --body-file - <<'EOF'\n{GOOD}EOF"):
            pr, _ = pr_check.pull_request(bash(cmd, self.repo))
            self.assertIn("## Not checked", pr["body"], cmd)

    def test_body_files_read_relative_to_the_directory_the_command_runs_in(self):
        self.write("sub/body.md", GOOD)
        for cmd in ("gh pr create -t T --body-file sub/body.md", "gh pr create -t T -F sub/body.md",
                    "cd sub && gh pr create -t T -F body.md",
                    "gh api repos/o/r/pulls -f title=T -f head=x -F body=@sub/body.md"):
            pr, _ = pr_check.pull_request(bash(cmd, self.repo))
            self.assertEqual(pr["body"], GOOD, cmd)

    def test_gh_api_post_to_pulls_only(self):
        pr, _ = pr_check.pull_request(bash(f"gh api repos/O/R/pulls -f title=T -f head=h -f body={shlex.quote(GOOD)}"
                                           " --jq .html_url", self.repo))
        self.assertEqual((pr["repo"], pr["head"], pr["body"]), ("O/R", "h", GOOD))
        self.write("in.json", json.dumps({"title": "T", "head": "h2", "body": GOOD}))
        pr, _ = pr_check.pull_request(bash("gh api -X POST /repos/o/r/pulls --input in.json", self.repo))
        self.assertEqual((pr["head"], pr["body"]), ("h2", GOOD))
        for cmd in ("gh api repos/o/r/pulls", "gh api repos/o/r/pulls/3 -X PATCH -f body=x",
                    "gh api -X GET repos/o/r/pulls -f state=open", "gh api repos/o/r/pulls/3/comments -f body=x",
                    "echo 'gh pr create' && gh pr list", "gh pr view 3", "git commit -m 'gh pr create'"):
            self.assertIsNone(pr_check.pull_request(bash(cmd, self.repo))[0], cmd)

    def test_github_mcp_create_pull_request(self):
        data = {"session_id": "s", "cwd": self.repo, "tool_name": "mcp__github__create_pull_request",
                "tool_input": {"owner": "o", "repo": "r", "head": "h", "title": "T", "body": BARE}}
        self.assertIn('"Change"', self.denied(data))

    def test_a_body_in_a_shell_variable_is_let_through_and_logged(self):
        self.assertIsNone(pr_check.check(bash('gh pr create -t T --body "$BODY"', self.repo)))
        self.assertIsNone(pr_check.check(bash("gh pr create -t T --body-file - < body.md", self.repo)))
        self.assertIsNone(pr_check.check(bash('gh api repos/o/r/pulls -f head=h -f body="$(cat b.md)"', self.repo)))
        with open(os.path.join(self.home, "hook.log")) as f:
            self.assertIn("not readable", f.read())


class Required(Base):
    def test_a_good_body_goes_through(self):
        self.assertIsNone(self.denied(bash(f"gh pr create -t T --body {shlex.quote(GOOD)}", self.repo)))

    def test_why_and_what_went_wrong_fill_each_other(self):
        # a planned feature has nothing that "went wrong": "Why" fills that heading, and a fix's "What went
        # wrong" still fills "Why" (the default and the repos' templates since 0.1.2)
        import importlib.util
        spec = importlib.util.spec_from_file_location("pr_check_mod", os.path.join(HERE, "pr_check.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertTrue(mod.has_heading("Why", ["What went wrong"]))
        self.assertTrue(mod.has_heading("What went wrong", ["Why"]))
        self.assertTrue(mod.has_heading("Why", ["Why"]))
        self.assertFalse(mod.has_heading("Why", ["Change"]))
        self.assertIn("Why", mod.DEFAULT_HEADINGS)
        self.assertNotIn("What went wrong", mod.DEFAULT_HEADINGS)

    def test_lists_what_is_missing_and_holds_once_per_pull_request(self):
        cmd = f"gh pr create -t T --body {shlex.quote(BARE)}"
        reason = self.denied(bash(cmd, self.repo))
        for part in ('"Why"', '"Change"', '"Checks run"', '"Not checked"', "AI disclosure",
                     "pr-standards:write", "open the pull request again"):
            self.assertIn(part, reason)
        self.assertNotIn("goes through", reason)  # not advertised, so a session rewrites rather than retries
        self.assertIsNone(self.denied(bash(cmd, self.repo)))  # the second try goes through
        self.assertIsNotNone(self.denied(bash(cmd + " --head other", self.repo)))  # another PR: held once too
        self.assertIsNotNone(self.denied(bash(cmd, self.repo, sid="s2")))  # another session: held once too

    def test_no_body_at_all_is_held(self):
        self.assertIsNotNone(self.denied(bash("gh pr create --fill", self.repo)))

    def test_only_the_disclosure_missing(self):
        body = GOOD.replace("🤖 Generated with Claude Code", "")
        reason = self.denied(bash(f"gh pr create -t T --body {shlex.quote(body)}", self.repo))
        self.assertIn("AI disclosure", reason)
        self.assertNotIn('"Change"', reason)

    def test_disclosures_that_count(self):
        for line in ("🤖 *Auto-generated by Claude Code, not typed by olinesn.*", "🤖 Generated with [Claude Code](https://claude.com/claude-code)",
                     "*Auto-generated by Claude Code, not typed by olinesn.*", "_Written by Claude, an AI._",
                     "Drafted with AI assistance."):
            self.assertFalse(pr_check.DISCLOSURE.search(line) is None, line)
        self.assertIsNone(pr_check.DISCLOSURE.search("Generated the table by hand."))

    def test_heading_names_it_accepts(self):
        body = ("**Why**\nx\n### Changes\nx\n## Tests\nx\n## Not checked:\nx\n🤖 Generated with Claude Code")
        self.assertEqual(pr_check.missing(body, None), [])
        fenced = "```\n## Change\n```\n" + GOOD.replace("## Change\n", "")
        self.assertEqual(pr_check.missing(fenced, None), ['"Change"'])

    def test_the_repos_template_sets_the_headings_and_marks_optional_ones(self):
        self.write(".github/pull_request_template.md",
                   "## In short <!-- optional: larger changes -->\n\n## What went wrong\n\n## Change\n\n"
                   "## Checks run\n\n## Not checked\n\n## Version\n<!-- which plugin, from what to what -->\n")
        reason = self.denied(bash(f"gh pr create -t T --body {shlex.quote(GOOD)}", self.repo))
        self.assertIn('"Version"', reason)
        self.assertIn("template", reason)
        self.assertNotIn("In short", reason)
        self.assertEqual(self.remote_calls, [])
        self.assertIsNone(self.denied(bash(f"gh pr create -t T --head x --body {shlex.quote(GOOD + '## Version')}",
                                           self.repo)))

    def test_another_repos_template_is_fetched(self):
        self.remote_answer = "## Docs\n## Change\n"
        reason = self.denied(bash(f"gh api repos/other/repo/pulls -f head=h -f body={shlex.quote(GOOD)}", self.repo))
        self.assertEqual(self.remote_calls, ["other/repo"])
        self.assertIn('"Docs"', reason)
        self.remote_answer = None  # none there: the default applies
        self.assertIsNone(self.denied(bash(f"gh pr create -R third/repo -t T --body {shlex.quote(GOOD)}",
                                           self.repo)))


class Private(Base):
    """Private names never reach GitHub or a commit message. Made-up names only: this repo is public."""

    def setUp(self):
        super().setUp()
        self.names = os.path.join(self.home, "private-names.txt")
        with open(self.names, "w") as f:
            f.write("# machines by make and model\nBluefin rig => Acme Box 9000\nhost-zeta\n")
        self._env = os.environ.get("PR_STANDARDS_PRIVATE_NAMES")
        os.environ["PR_STANDARDS_PRIVATE_NAMES"] = self.names

    def tearDown(self):
        super().tearDown()
        if self._env is None:
            os.environ.pop("PR_STANDARDS_PRIVATE_NAMES", None)
        else:
            os.environ["PR_STANDARDS_PRIVATE_NAMES"] = self._env

    def held(self, command):
        return self.denied(bash(command, self.repo))

    def test_a_private_name_in_a_title_is_held_every_time_with_what_to_write(self):
        cmd = f"gh pr create -t {shlex.quote('docs: measured on the Bluefin rig')} --body {shlex.quote(GOOD)}"
        for _ in range(3):  # not once: it never goes through
            reason = self.held(cmd)
            self.assertIn('"Bluefin rig": write "Acme Box 9000" instead', reason)

    def test_everywhere_a_session_publishes_text(self):
        body = self.write("body.md", GOOD + "\nRan on host-zeta.\n")
        for cmd in (f"gh pr create -t T --body-file {body}",
                    "gh api repos/o/r/pulls -f title='on the bluefin-rig' -f head=x -f base=main -f body=ok",
                    f"gh api -X PATCH repos/o/r/pulls/3 -F body=@{body}",
                    "gh pr edit 3 --title 'two Bluefin rigs'",
                    "gh pr comment 3 --body 'see host-zeta'",
                    "git commit -qm 'docs: measured on the Bluefin rig'",
                    f"git -C {self.repo} commit -F {body}"):
            self.assertIsNotNone(self.held(cmd), cmd)
        mcp = {"session_id": "s1", "cwd": self.repo, "tool_name": "mcp__github__create_pull_request",
               "tool_input": {"owner": "o", "repo": "r", "title": "Bluefin rig", "body": GOOD}}
        self.assertIsNotNone(self.denied(mcp))

    def test_only_whole_names_and_only_publishing_commands(self):
        for cmd in ("git commit -qm 'docs: the Bluefin session and its pulses'",  # the experiment, not the machine
                    "git commit -qm 'host-zetas2 and bluefinrig'",  # parts of longer words
                    "grep -r 'Bluefin rig' docs/",  # reading isn't publishing
                    "cat notes-on-host-zeta.txt"):
            self.assertIsNone(self.held(cmd), cmd)

    def test_without_the_private_file_nothing_is_held_for_names(self):
        os.environ["PR_STANDARDS_PRIVATE_NAMES"] = os.path.join(self.home, "none.txt")
        self.assertIsNone(self.held("git commit -qm 'measured on the Bluefin rig'"))

    def test_git_options_before_commit_still_publish_its_message(self):
        # before 0.1.6 only `git commit` and `git -C <dir> commit` counted: these went through unchecked
        for cmd in ("git -c user.name=x commit -m 'Ran on host-zeta'",
                    "git -c 'user.name=A B' commit -qm 'measured on the Bluefin rig'",
                    "git --no-pager commit -m 'Ran on host-zeta'",
                    "git -P -C sub commit -m 'Ran on host-zeta'",
                    "git --git-dir=.git --work-tree=. commit -m 'Ran on host-zeta'",
                    "git --git-dir .git --namespace x -c commit.gpgsign=false commit -m 'Ran on host-zeta'",
                    "git -c core.hooksPath=/dev/null commit -F - <<'EOF'\nRan on host-zeta, it's done.\nEOF"):
            self.assertIsNotNone(self.held(cmd), cmd)
        for cmd in ("git -c color.ui=never log --grep host-zeta",  # reading isn't publishing
                    "git --no-pager log --grep host-zeta commit.py",
                    "git -c commit.gpgsign=false show host-zeta-notes"):
            self.assertIsNone(self.held(cmd), cmd)

    def test_a_merge_commit_message_is_checked(self):
        # gh pr merge writes --subject and --body (or --body-file) into the merge commit; before 0.1.6 unchecked
        self.write("merge.md", "Squashed; ran on host-zeta.\n")
        for cmd in ("gh pr merge 3 --squash --subject 'docs: measured on the Bluefin rig'",
                    "gh pr merge 3 -s -t 'Ran on host-zeta'",
                    "gh pr merge 3 --merge --body 'Ran on host-zeta'",
                    "gh pr merge 3 -s -b 'Ran on host-zeta'",
                    f"gh pr merge 3 --squash --body-file {os.path.join(self.repo, 'merge.md')}",
                    "gh pr merge 3 -s -F merge.md"):
            self.assertIsNotNone(self.held(cmd), cmd)
        self.assertIsNone(self.held("gh pr merge 3 --squash --subject 'docs: clean' --delete-branch"))

    def test_a_comment_left_on_closing_or_reopening_is_checked(self):
        # --comment on close and reopen posts a comment; before 0.1.6 unchecked
        for cmd in ("gh pr close 3 --comment 'superseded; ran on host-zeta'",
                    "gh issue close 3 -c 'fixed on the Bluefin rig' --reason completed",
                    "gh issue reopen 3 --comment 'back on host-zeta'",
                    "gh pr reopen 3 -c 'host-zeta again'"):
            self.assertIsNotNone(self.held(cmd), cmd)
        self.assertIsNone(self.held("gh pr close 3 --comment 'superseded by #4'"))

    def test_a_file_fed_on_stdin_or_through_cat_is_read(self):
        # before 0.1.6 the text of these files was never read: only the command line was checked
        self.write("msg.md", "Ran on host-zeta.\n")
        self.write("sub/notes.md", "measured on the Bluefin rig\n")
        for cmd in ("cat msg.md | gh pr comment 3 -F -",
                    "cat -s sub/notes.md | git commit -F -",
                    "cat sub/notes.md - | gh issue comment 3 --body-file=-",
                    "cat msg.md|gh pr comment 3 -F -",
                    "gh pr comment 3 --body-file - < msg.md",
                    "git commit -F - <msg.md",
                    "git commit -F - 0< 'sub/notes.md'",
                    "xargs git commit -m < msg.md",
                    "cat msg.md | xargs -0 git commit -m",
                    "xargs -a msg.md git commit -m",
                    "xargs --arg-file=sub/notes.md -0 git commit -m",
                    "gh api repos/o/r/issues/3/comments -F body=@- < msg.md",
                    "git commit -m \"$(cat msg.md)\"",
                    "git commit -m \"$(< sub/notes.md)\"",
                    "git commit -m \"`cat msg.md`\"",
                    "gh pr comment 3 --body-file <(cat sub/notes.md)",
                    "sed 's/^/> /' < msg.md | gh pr comment 3 -F -"):
            self.assertIsNotNone(self.held(cmd), cmd)
        self.write("clean.md", "A clean message.\n")
        for cmd in ("cat clean.md | gh pr comment 3 -F -", "xargs git commit -m < clean.md",
                    "git commit -m \"$(cat clean.md)\"",
                    "cat msg.md; git commit -m clean",  # cat's output goes to the screen, not into the commit
                    "cat msg.md || git commit -m clean",
                    "git commit -F - < missing.md"):
            self.assertIsNone(self.held(cmd), cmd)

    def test_only_regular_files_are_read_from_stdin(self):
        # a pipe or device named on stdin could block the hook; it's left unread, and the hook returns at once
        fifo = os.path.join(self.repo, "fifo")
        os.mkfifo(fifo)
        env = dict(os.environ, PR_STANDARDS_HOME=self.home)
        for cmd in ("gh pr comment 3 -F - < fifo", "cat fifo | git commit -F -", "git commit -F - < /dev/zero"):
            r = subprocess.run([sys.executable, SCRIPT, "hook"], input=json.dumps(bash(cmd, self.repo)),
                               capture_output=True, text=True, env=env, cwd=self.repo, timeout=15)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), cmd)


class Hook(Base):
    """The script as Claude Code runs it: it never fails, and prints nothing or JSON."""

    def run_hook(self, stdin):
        env = dict(os.environ, PR_STANDARDS_HOME=self.home)
        return subprocess.run([sys.executable, SCRIPT, "hook"], input=stdin, capture_output=True, text=True,
                              env=env, cwd=self.repo, timeout=30)

    def test_denies_then_lets_through(self):
        event = json.dumps(bash(f"gh pr create -t T --body {shlex.quote(BARE)}", self.repo))
        r = self.run_hook(event)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        r = self.run_hook(event)
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_a_private_name_is_held_by_the_script_too(self):
        names = os.path.join(self.home, "names.txt")
        with open(names, "w") as f:
            f.write("Bluefin rig => Acme Box 9000\n")
        env = dict(os.environ, PR_STANDARDS_HOME=self.home, PR_STANDARDS_PRIVATE_NAMES=names)
        event = json.dumps(bash("git commit -qm 'measured on the Bluefin rig'", self.repo))
        for _ in range(2):
            r = subprocess.run([sys.executable, SCRIPT, "hook"], input=event, capture_output=True, text=True,
                               env=env, cwd=self.repo, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("Acme Box 9000", json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_never_fails_and_logs_problems(self):
        for stdin in ("", "{}", "not json", "[1]", json.dumps(bash("ls", self.repo)),
                      json.dumps(bash("gh pr create -t T -F missing.md", self.repo)),
                      json.dumps(bash("gh pr create --body 'unclosed", self.repo)),
                      json.dumps({"tool_name": "Bash", "tool_input": {"command": 5}})):
            r = self.run_hook(stdin)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), stdin)
        with open(os.path.join(self.home, "hook.log")) as f:
            self.assertIn("FileNotFoundError", f.read())


if __name__ == "__main__":
    unittest.main()
