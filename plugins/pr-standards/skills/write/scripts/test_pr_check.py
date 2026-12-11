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
        # never the owner's real list: a test that needs names writes its own file
        self._names_env = os.environ.get("PR_STANDARDS_PRIVATE_NAMES")
        os.environ["PR_STANDARDS_PRIVATE_NAMES"] = os.path.join(self.home, "no-private-names.txt")
        # the session's folder is the event's cwd, not the folder of a Claude Code session running these tests
        self._project_dir = os.environ.pop("CLAUDE_PROJECT_DIR", None)

    def tearDown(self):
        pr_check.remote_template = self._remote
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
        if self._project_dir is not None:
            os.environ["CLAUDE_PROJECT_DIR"] = self._project_dir
        if self._names_env is None:
            os.environ.pop("PR_STANDARDS_PRIVATE_NAMES", None)
        else:
            os.environ["PR_STANDARDS_PRIVATE_NAMES"] = self._names_env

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
        # from a folder outside any repo: from inside one, a pull request to another repo is held for that first
        # (OtherRepo, since 0.1.7)
        outside = tempfile.mkdtemp()
        self.remote_answer = "## Docs\n## Change\n"
        reason = self.denied(bash(f"gh api repos/other/repo/pulls -f head=h -f body={shlex.quote(GOOD)}", outside))
        self.assertEqual(self.remote_calls, ["other/repo"])
        self.assertIn('"Docs"', reason)
        self.remote_answer = None  # none there: the default applies
        self.assertIsNone(self.denied(bash(f"gh pr create -R third/repo -t T --body {shlex.quote(GOOD)}",
                                           outside)))


class OtherRepo(Base):
    """A pull request to another repo than the session's own is held once: the desktop app can bind a pull request,
    and run CI Auto-fix on it, only for the session's own repo. self.repo (o/r) is the session's folder."""

    def setUp(self):
        super().setUp()
        self.clone = self.git_repo(origin="https://github.com/o/other.git")

    def git_repo(self, **remotes):
        path = tempfile.mkdtemp()
        subprocess.run(["git", "-C", path, "init", "-q", "-b", "main"], check=True, capture_output=True)
        for name, url in remotes.items():
            subprocess.run(["git", "-C", path, "remote", "add", name, url], check=True, capture_output=True)
        return path

    def create(self, flags="", sid="s1", cwd=None, prefix=""):
        return self.denied(bash(f"{prefix}gh pr create {flags} -t T --body {shlex.quote(GOOD)}", cwd or self.repo,
                                sid=sid))

    def test_dash_R_to_another_repo_is_held_once(self):
        # Before 0.1.7 this went straight through, and the desktop app then refused CI Auto-fix for it
        for n, flags in enumerate(("-R o/other", "--repo o/other", "--repo=O/Other", "-R github.com/o/other",
                                   "-R https://github.com/o/other.git")):
            reason = self.create(flags, sid=f"s{n}")
            self.assertIsNotNone(reason, flags)
            for part in ("goes to o/other", "this session works in o/r", "start_session", "`cwd`", "CI Auto-fix"):
                self.assertIn(part, reason, flags)
            self.assertNotIn("goes through", reason)
            self.assertIsNone(self.create(flags, sid=f"s{n}"), flags)  # a deliberate second call goes through

    def test_cd_into_another_repos_clone_is_held(self):
        # the case that was missed: a session in one repo's worktree opened a pull request from a clone of another
        for prefix in (f"cd {self.clone} && ", f"cd {self.clone}; GH_PAGER= "):
            reason = self.create(prefix=prefix, sid=prefix)
            self.assertIn("goes to o/other", reason, prefix)
        self.assertIn("goes to o/other", self.create(prefix="GH_REPO=o/other "))

    def test_the_session_s_own_repo_goes_through(self):
        os.makedirs(os.path.join(self.repo, "sub"))
        for flags, prefix in (("", ""), ("-R o/r", ""), ("-R O/R", ""), ("--repo https://github.com/o/r", ""),
                              ("", "cd sub && "), ("", f"cd {self.repo} && ")):
            self.assertIsNone(self.create(flags, prefix=prefix), (flags, prefix))
        # gh api fills {owner}/{repo} from the folder it runs in
        self.assertIsNone(self.denied(bash(f"gh api repos/{{owner}}/{{repo}}/pulls -f head=h -f body={shlex.quote(GOOD)}",
                                           self.repo)))

    def test_a_fork_and_its_upstream_are_one_repo(self):
        subprocess.run(["git", "-C", self.repo, "remote", "add", "fork", "git@github.com:me/r-fork.git"], check=True)
        self.assertIsNone(self.create("-R me/r-fork"))
        self.assertIsNone(self.create("-R o/r"))
        # a clone of the fork, with the project as its upstream, or of the fork alone
        both = self.git_repo(origin="https://github.com/me/r-fork.git", upstream="https://github.com/o/r.git")
        alone = self.git_repo(origin="https://github.com/me/r-fork")
        for cwd in (both, alone):
            self.assertIsNone(self.create(prefix=f"cd {cwd} && "), cwd)

    def test_other_ways_of_opening_one_are_held_too(self):
        reason = self.denied(bash(f"gh api repos/o/other/pulls -f head=h -f body={shlex.quote(GOOD)}", self.repo))
        self.assertIn("goes to o/other", reason)
        mcp = {"session_id": "s1", "cwd": self.repo, "tool_name": "mcp__github__create_pull_request",
               "tool_input": {"owner": "o", "repo": "third", "head": "h", "title": "T", "body": GOOD}}
        self.assertIn("goes to o/third", self.denied(mcp))

    def test_held_before_the_body_is_read(self):
        # a body in a shell variable goes through the heading check, but not to the wrong repo
        self.assertIn("goes to o/other", self.denied(bash('gh pr create -R o/other -t T --body "$BODY"', self.repo)))
        # the body's own check still comes after: held for it once the repo has been held once
        bare = bash(f"gh pr create -R o/other -t T --body {shlex.quote(BARE)}", self.repo, sid="s9")
        self.assertIn("goes to o/other", self.denied(bare))
        self.assertIn('"Change"', self.denied(bare))

    def test_the_session_s_folder_is_where_claude_code_started_it(self):
        # a session that has cd'd into another repo's clone (an added folder) is still a session of its own repo
        os.environ["CLAUDE_PROJECT_DIR"] = self.clone  # Base puts it back afterwards
        self.assertIn("this session works in o/other", self.create())

    def test_let_through_when_either_repo_cant_be_told(self):
        no_repo = tempfile.mkdtemp()
        no_github = self.git_repo(origin="/srv/git/r.git")
        for session in (no_repo, no_github, os.path.join(no_repo, "gone")):
            self.assertIsNone(self.create("-R o/other", cwd=session), session)
        # the command's folder isn't a repo, or isn't there
        for prefix in (f"cd {no_repo} && ", f"cd {no_github} && ", "cd /nowhere/at/all && "):
            self.assertIsNone(self.create(prefix=prefix, sid=prefix), prefix)

    def test_a_fault_lets_it_through_to_the_other_checks(self):
        def broken(root):
            raise subprocess.TimeoutExpired("git", 5)
        saved, pr_check.github_repos = pr_check.github_repos, broken
        try:
            self.assertIsNone(self.create("-R o/other"))
            self.assertIn('"Change"', self.denied(bash(f"gh pr create -R o/other -t T --body {shlex.quote(BARE)}",
                                                       self.repo)))
        finally:
            pr_check.github_repos = saved
        with open(os.path.join(self.home, "hook.log")) as f:
            self.assertIn("other_repo: TimeoutExpired", f.read())


class Names(Base):
    """A made-up private list. Made-up names only: this repo is public."""

    def setUp(self):
        super().setUp()
        self.names = os.path.join(self.home, "private-names.txt")
        with open(self.names, "w") as f:
            f.write("# machines by make and model\nBluefin rig => Acme Box 9000\nhost-zeta\n")
        os.environ["PR_STANDARDS_PRIVATE_NAMES"] = self.names  # Base puts the variable back afterwards

    def held(self, command):
        return self.denied(bash(command, self.repo))

    def private(self, command):
        """The private-names check alone, without the heading check."""
        return pr_check.private_check(bash(command, self.repo), self.repo)


class Private(Names):
    """Private names never reach GitHub or a commit message."""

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
                    "git commit -qm 'the host has a zeta index; Bluefin and the rig'",  # its words, apart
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
        for cmd in ("gh pr comment 3 -F - < fifo", "cat fifo | git commit -F -", "git commit -F - < /dev/zero",
                    "gh pr comment 3 -F fifo", "ssh host-other ls && git commit -F fifo"):
            r = subprocess.run([sys.executable, SCRIPT, "hook"], input=json.dumps(bash(cmd, self.repo)),
                               capture_output=True, text=True, env=env, cwd=self.repo, timeout=15)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), cmd)

    def test_a_description_from_a_pipe_or_device_does_not_block_the_heading_check(self):
        # the heading check read --body-file, -F body=@ and --input with a plain open(): a FIFO blocked the hook
        fifo = os.path.join(self.repo, "fifo")
        os.mkfifo(fifo)
        env = dict(os.environ, PR_STANDARDS_HOME=self.home)
        for cmd in ("gh pr create -t T --body-file fifo", "gh pr create -t T -F /dev/zero",
                    "gh api repos/o/r/pulls -f title=T -f head=x -f base=main -F body=@fifo",
                    "gh api -X POST repos/o/r/pulls --input fifo"):
            r = subprocess.run([sys.executable, SCRIPT, "hook"], input=json.dumps(bash(cmd, self.repo)),
                               capture_output=True, text=True, env=env, cwd=self.repo, timeout=15)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), cmd)


class PublishedOnly(Names):
    """Only what a command publishes is checked, not the ssh, scp or cd run beside it. What it can't read with
    confidence it checks whole, as before 0.1.5."""

    def assertHeldByTheReader(self, cmd):
        """Held, and for the name in what the command publishes, not only by the whole-line fallback."""
        self.assertIsNotNone(self.private(cmd), cmd)
        self.assertRegex("\n".join(pr_check.published_parts(cmd, self.repo)), r"(?i)host-zeta|bluefin rig", cmd)

    def test_a_name_only_beside_what_is_published_goes_through(self):
        # Before 0.1.5 each of these was held for the name in the ssh, scp, cd or ls next to a clean commit or comment
        msg = self.write("msg.md", "A clean message.\n")
        for cmd in ("ssh host-zeta 'ls /data' && git commit -m 'clean message'",
                    "scp host-zeta:/tmp/x.csv . && git add x.csv && git commit -qm \"clean\"",
                    "ssh host-zeta uptime\ngit commit -F - <<'EOF'\nA clean message, it's fine.\nEOF",
                    "git commit -m \"$(cat <<'EOF'\nA clean message, it's fine.\nEOF\n)\" && "
                    "ssh host-zeta 'cd ~/r && git pull'",
                    f"cd {self.repo} && ssh host-zeta ls; git commit -F msg.md",
                    "git -C /tmp/host-zeta-copy commit -m clean 2>&1 | tail -3",
                    "ls ~/Bluefin-rig-notes || true; gh pr comment 3 --body 'clean'",
                    f"ssh host-zeta ls && gh pr create -t T --body-file {msg}",
                    "gh pr create -R o/host-zeta-tools -t T --body 'clean'",
                    "gh api repos/o/r/pulls/3/comments --jq '.[].body' | grep -i host-zeta",
                    "rsync -a host-zeta:/data/ ./data/ && gh api repos/o/r/issues/3/comments -f body='clean'"):
            self.assertIsNone(self.private(cmd), cmd)

    def test_a_name_in_a_commit_message_is_still_held(self):
        for cmd in ("ssh host-other ls && git commit -m 'measured on host-zeta'",
                    "git add . && git commit -qam 'docs: on the Bluefin rig'",
                    "git commit --message='Ran on host-zeta'",
                    "git commit -m 'clean' -m 'Ran on host-zeta.'",
                    "git commit -m clean --trailer 'Tested-on: host-zeta'",
                    "GIT_EDITOR='sed -i s/x/host-zeta/' git commit -m x"):
            self.assertHeldByTheReader(cmd)

    def test_a_name_in_a_heredoc_is_still_held(self):
        for cmd in ("ssh host-other ls && git commit -F - <<'EOF'\nRan on host-zeta, it's done.\nEOF",
                    "git commit -m \"$(cat <<'EOF'\nRan on the Bluefin rig.\n\nCo-Authored-By: x\nEOF\n)\"",
                    "git commit -F- <<EOF\nRan on host-zeta\nEOF",
                    "gh pr comment 3 --body-file - <<'EOF'\nsee host-zeta\nEOF",
                    "cd /tmp && gh pr create -t T --body \"$(cat <<'EOF'\n## Why\nRan on host-zeta.\nEOF\n)\""):
            self.assertHeldByTheReader(cmd)

    def test_a_name_in_a_body_file_is_still_held(self):
        self.write("sub/body.md", GOOD + "\nRan on host-zeta.\n")
        for cmd in ("ssh host-other ls && gh pr create -t T --body-file sub/body.md",
                    "gh pr create -t T --body-file=sub/body.md",
                    "cd sub && gh issue comment 3 -F body.md",
                    "gh pr review 3 -r -F sub/body.md",  # -r takes no value in a review: -F is the body file
                    "gh pr create -dF sub/body.md -t T",  # -d is a flag, and -F its body file
                    "gh release create v1 -n x --notes-file sub/body.md",
                    "git commit -F sub/body.md",
                    "git commit --file=sub/body.md"):
            self.assertHeldByTheReader(cmd)

    def test_a_name_in_a_gh_api_comment_body_is_still_held(self):
        self.write("body.md", "see host-zeta\n")
        self.write("in.json", json.dumps({"body": "see host-zeta"}))
        for cmd in ("gh api repos/o/r/issues/3/comments -f body='see host-zeta'",
                    "ssh host-other ls && gh api repos/o/r/issues/3/comments -F body=@body.md",
                    "gh api -X POST repos/o/r/pulls/3/comments --input in.json",
                    "gh api repos/o/r/issues/3/comments -F body=@- <<'EOF'\nsee host-zeta\nEOF",
                    "gh api --method=POST repos/o/r/issues/3/comments --raw-field=body='host-zeta'"):
            self.assertHeldByTheReader(cmd)

    def test_what_it_cannot_read_is_checked_whole(self):
        self.write("msg.txt", "A clean old message.\n")
        for cmd in ("MSG='Ran on host-zeta'; git commit -m \"$MSG\"",  # set in a command that doesn't publish
                    "ssh host-zeta 'cd r && git commit -m clean'",  # a commit inside another command
                    "echo 'Ran on host-zeta' | git commit -F -",  # its message from a pipe
                    "echo 'Ran on host-zeta' > msg.txt && git commit -F msg.txt",  # a file the line writes first
                    "export GIT_AUTHOR_NAME=host-zeta && git commit -m clean",
                    "ssh host-zeta ls && git commit --amend",  # the message from an editor
                    "ssh host-zeta ls && git commit --mess clean",  # an abbreviated option
                    "ssh host-zeta ls && git commit -m \"$(cat <<EOF\nclean $X\nEOF\n)\"",  # an expanding heredoc
                    "ssh host-zeta ls && git commit -m \"clean $(date)\"",
                    "ssh host-zeta ls && git commit -m 'clean",  # unbalanced quotes
                    "ssh host-zeta ls && gh pr comment 3 --body \"$BODY\""):
            self.assertIsNotNone(self.private(cmd), cmd)
            with self.assertRaises(pr_check.Unsure, msg=cmd):
                pr_check.published_parts(cmd, self.repo)

    def test_the_shell_forms_it_must_get_right(self):
        """Quoting, grouping, prefixes, options and heredoc forms: each holds a name it publishes, by its reader or
        by the whole-line fallback, and lets through a name only beside what it publishes."""
        self.write("named.txt", "Ran on host-zeta\n")
        held = [
            'git commit -m"host-zeta"', 'git commit -qm"host-zeta"', 'git commit -am host-zeta',
            'git commit -m clean -- host-zeta.txt', 'git commit --author="host-zeta <a@b>" -m x',
            'git commit -m clean --trailer="Ran-on: host-zeta"', 'git commit -m clean -F named.txt',
            'gh pr create --title=host-zeta --body x', 'gh pr create -thost-zeta -b x',
            'gh pr create -t T -F=named.txt', 'gh pr create -t T -Fnamed.txt', 'gh pr edit 3 --add-label host-zeta',
            'gh issue create -t x -b "host-zeta"', 'gh release create v1 --notes host-zeta',
            'gh pr comment 3 -b host-zeta', 'gh pr comment 3 -F named.txt -R o/r',
            'gh pr review 3 --approve -b host-zeta',
            'gh api repos/o/r/issues/3/comments -f body=host-zeta --paginate',
            'gh api repos/o/r/issues/3/comments --field body=host-zeta',
            'gh api repos/o/r/issues -f title=host-zeta -f body=x',
            'gh api repos/o/r/issues/comments/5 -X PATCH -f body=host-zeta',
            '(cd /tmp && git commit -m host-zeta)', '{ git commit -m host-zeta; }',
            'if true; then git commit -m host-zeta; fi', 'git commit -m host-zeta &',
            'nohup git commit -m host-zeta', 'sudo git commit -m host-zeta',
            'GIT_COMMITTER_NAME=host-zeta git commit -m x', 'git -C . commit -m host-zeta',
            "git commit -m $'host-zeta'", 'git commit -m "host"-zeta', 'git commit -m host\\-zeta',
            "git commit -m 'host'\"-zeta\"", 'git commit -m "x\nhost-zeta"',
            'git commit -F - <<< "host-zeta"', 'git commit -F - < named.txt',
            'git commit -F - <<-EOF\n\thost-zeta\n\tEOF',
            "git commit -m \"$(cat <<'EOF'\nclean\nEOF\n)\" -m host-zeta",
            "git commit -F - <<'A' && gh pr comment 3 -F - <<'B'\nclean\nA\nhost-zeta\nB",
            "git commit -m \"$(cat <<'EOF'\nok\nEOF\n)\" && git commit -m \"$(printf host-zeta)\"",
            'git commit -m `echo host-zeta`', 'git commit -m "${X:-host-zeta}"',
            'cat named.txt | gh pr comment 3 -F -', 'xargs git commit -m < named.txt',  # read since 0.1.6
        ]
        let_through = [
            'git commit -m x # on host-zeta', 'git commit -m x\nssh host-zeta ls',
            "cd ~/r && ssh host-zeta 'nvidia-smi' && git add -A && git commit -m \"$(cat <<'EOF'\nFix the thing\n\n"
            "Co-Authored-By: x\nEOF\n)\"",
            "ssh host-zeta 'tail -5 /var/log/x' 2>/dev/null; gh pr comment 7 --body-file - <<'EOF'\n"
            "It's fixed: see \"logs\" && more.\nEOF",
            'scp a host-zeta:/b && git push && gh pr create -t "Faster" --body ok -H fix/x -B main',
        ]
        for cmd in held:
            self.assertIsNotNone(self.private(cmd), cmd)
        for cmd in let_through:
            self.assertIsNone(self.private(cmd), cmd)

    def test_merge_close_reopen_and_cat_pipes_are_read_by_the_reader(self):
        # since 0.1.6: the reader reads these itself, so a name beside them goes through and a name in them is held
        self.write("clean.md", "A clean message.\n")
        self.write("named.md", "Ran on host-zeta.\n")
        for cmd in ("gh pr merge 3 --squash --subject 'Ran on host-zeta' --delete-branch",
                    "gh pr merge 3 -s -t clean -b 'on the Bluefin rig'", "gh pr merge 3 --auto -m -F named.md",
                    "gh pr close 3 --comment='superseded; ran on host-zeta' -d",
                    "gh issue close 3 -r completed -c 'host-zeta fixed'", "gh issue reopen 3 --comment host-zeta",
                    "ssh host-other ls && cat named.md | gh pr comment 3 -F -",
                    "cat -s clean.md named.md | git commit -F -",
                    "cat <<'EOF' | gh issue comment 3 --body-file -\nRan on host-zeta.\nEOF",
                    "git -c user.name=x --namespace n commit -m 'Ran on host-zeta'",
                    "git --config-env=user.name=HOSTZ commit -m 'on host-zeta'"):
            self.assertHeldByTheReader(cmd)
        for cmd in ("ssh host-zeta ls && gh pr merge 3 --squash --subject 'docs: clean' --delete-branch",
                    "ssh host-zeta ls; gh pr close 3 --comment 'superseded by #4'",
                    "scp host-zeta:/x . && cat clean.md | gh pr comment 3 -F -",
                    "ssh host-zeta ls && git --no-pager -c core.pager=cat commit -m clean"):
            self.assertIsNone(self.private(cmd), cmd)
        for cmd in ("cat named.md - | gh pr comment 3 -F -",  # cat's own stdin: from outside the line
                    "tail -3 named.md | gh pr comment 3 -F -", "cat named.md > x | git commit -F -"):
            with self.assertRaises(pr_check.Unsure, msg=cmd):
                pr_check.published_parts(cmd, self.repo)

    def test_when_the_whole_line_is_checked_every_file_fed_on_it_is_read(self):
        # fails closed on purpose: once the reader can't follow a line ($MSG), every `< f` and `cat f |` on it is
        # read, even one feeding a command that publishes nothing; a line it can read checks only what it publishes
        self.write("notes.md", "Measured on host-zeta.\n")
        for cmd in ('wc -l < notes.md && git commit -m "$MSG"', 'cat notes.md | grep -c x; git commit -m "$MSG"'):
            self.assertIsNotNone(self.private(cmd), cmd)
        for cmd in ("wc -l < notes.md && git commit -m clean", "cat notes.md | grep -c x; git commit -m clean"):
            self.assertIsNone(self.private(cmd), cmd)

    def test_a_fault_in_the_reader_checks_the_whole_command(self):
        def broken(command, cwd):
            raise RuntimeError("a bug")
        real = pr_check.published_parts
        pr_check.published_parts = broken
        try:
            self.assertIsNotNone(self.private("ssh host-zeta ls && git commit -m clean"))
        finally:
            pr_check.published_parts = real
        with open(os.path.join(self.home, "hook.log")) as f:
            self.assertIn("RuntimeError", f.read())


class NamesFile(Base):
    """How the private file is read: comments, blank lines, a line with no name, and how a name is written there.
    Its own made-up names, so each test sets the file it needs."""

    def names(self, text):
        path = os.path.join(self.home, "names.txt")
        with open(path, "w") as f:
            f.write(text)
        os.environ["PR_STANDARDS_PRIVATE_NAMES"] = path  # Base puts the variable back afterwards

    def private(self, command):
        return pr_check.private_check(bash(command, self.repo), self.repo)

    def test_a_comment_after_a_name_is_not_part_of_it(self):
        self.names("Zorblax rig => the lab box  # the one in the basement\n")
        self.assertIn('"Zorblax rig": write "the lab box" instead',
                      self.private("git commit -m 'measured on the Zorblax rig'"))

    def test_names_after_a_blank_line_are_still_read(self):
        self.names("Zorblax rig\n\n# hosts\n\nquillfeather\n")
        self.assertIsNotNone(self.private("git commit -m 'ran on quillfeather'"))

    def test_a_line_with_no_name_holds_nothing(self):
        self.names("=> a stray replacement\nZorblax rig\n")
        self.assertIsNone(self.private("git commit -m 'docs: fix the link.'"))

    def test_a_name_written_with_a_hyphen_matches_any_spacing(self):
        self.names("quill-feather\n")
        for text in ("quill feather", "Quill_Feather", "quill-feather", "QUILL  FEATHER"):
            self.assertIsNotNone(self.private(f"git commit -m 'ran on {text}'"), text)

    def test_any_capitals(self):
        # whether a name inside a longer word is held changed in pr-standards 0.1.8, whose own tests cover it
        self.names("Zorblax rig\nquillfeather\n")
        for text in ("zorblax rig", "ZORBLAX RIG", "QuillFeather", "QUILLFEATHER's logs"):
            self.assertIsNotNone(self.private(f'git commit -m "ran on the {text}"'), text)


class GapsFound(Names):
    """Behaviour no test pinned until this repo's own mutation testing planted a bug there and every test still
    passed (since 0.1.7)."""

    def test_git_config_values_before_commit_are_checked(self):
        # -c user.name=... sets the commit's author: it's published with the commit
        self.assertIsNotNone(self.private("git -c user.name=host-zeta commit -m clean"))
        self.assertRegex("\n".join(pr_check.published_parts("git -c user.name=host-zeta commit -m clean", self.repo)),
                         "host-zeta")

    def test_a_message_opened_in_an_editor_is_checked_whole(self):
        for cmd in ("ssh host-zeta ls && git commit -m clean -e", "ssh host-zeta ls && git commit -m clean --edit"):
            with self.assertRaises(pr_check.Unsure, msg=cmd):
                pr_check.published_parts(cmd, self.repo)
            self.assertIsNotNone(self.private(cmd), cmd)

    def test_a_published_file_it_cannot_read_is_checked_whole(self):
        with self.assertRaises(pr_check.Unsure):
            pr_check.published_parts("git commit -F missing.md", self.repo)

    def test_a_hash_inside_a_word_is_not_a_comment(self):
        # bash starts a comment only at the start of a word: `see#host-zeta` is one word
        self.assertIsNotNone(self.private("git commit -m see#host-zeta"))

    def test_a_publishing_command_in_a_heredoc_fed_to_a_shell_is_checked(self):
        cmd = "git commit -m clean && bash <<'EOF'\ngh pr comment 3 --body 'see host-zeta'\nEOF"
        self.assertIsNotNone(self.private(cmd))

    def test_a_body_file_given_as_a_typed_field_is_read_when_the_whole_line_is_checked(self):
        self.write("named.md", "Ran on host-zeta.\n")
        cmd = 'gh api repos/o/r/issues/3/comments -F body=@named.md -f title="$TITLE"'
        with self.assertRaises(pr_check.Unsure):
            pr_check.published_parts(cmd, self.repo)
        self.assertIsNotNone(self.private(cmd))

    def test_a_name_in_any_capitals_is_held_by_the_name_check_itself(self):
        # private(), not held(): a gh api pulls POST with a bare body is also held by the heading check
        for text in ("on the bluefin-rig", "on the BLUEFIN RIG", "see HOST-ZETA"):
            self.assertIsNotNone(self.private(f"gh pr comment 3 --body '{text}'"), text)

    def test_mcp_tools_that_write_issues_are_checked_and_reading_tools_are_not(self):
        create = {"session_id": "s1", "cwd": self.repo, "tool_name": "mcp__github__create_issue",
                  "tool_input": {"owner": "o", "repo": "r", "title": "T", "body": "Ran on host-zeta"}}
        self.assertIsNotNone(self.denied(create))
        read = {"session_id": "s1", "cwd": self.repo, "tool_name": "mcp__github__get_file_contents",
                "tool_input": {"owner": "o", "repo": "r", "path": "notes/host-zeta.md"}}
        self.assertIsNone(self.denied(read))

    def test_a_body_glued_to_its_flag_is_read_whole(self):
        pr, _ = pr_check.pull_request(bash(f"gh pr create -t T -b{shlex.quote(GOOD)}", self.repo))
        self.assertEqual(pr["body"], GOOD)

    def test_the_repos_own_template_is_used_whatever_the_case_of_dash_R(self):
        self.write(".github/pull_request_template.md", "## Why\n\n## Change\n\n## Version\n")
        reason = self.denied(bash(f"gh pr create -R O/R -t T --body {shlex.quote(GOOD)}", self.repo))
        self.assertIsNotNone(reason)
        self.assertIn('"Version"', reason)
        self.assertEqual(self.remote_calls, [])

    def test_dash_R_wins_over_gh_repo(self):
        # GH_REPO points elsewhere, but -R names the session's own repo: not held as another repo
        reason = self.denied(bash(f"GH_REPO=o/other gh pr create -R o/r -t T --body {shlex.quote(GOOD)}", self.repo))
        self.assertIsNone(reason)

    def test_a_heading_that_only_starts_with_the_name_does_not_count(self):
        body = GOOD.replace("## Change\n", "## Changelog\n")
        self.assertEqual(pr_check.missing(body, None), ['"Change"'])


class Shell(unittest.TestCase):
    """How the hook reads a command line: enough of bash to tell its commands, words and heredocs apart."""

    def words(self, command):
        return [[w for w, _ in seg["words"]] for seg in pr_check.shell_segments(command)]

    def test_splits_where_bash_does(self):
        self.assertEqual(self.words("a && b || c; d | e & f\ng"), [["a"], ["b"], ["c"], ["d"], ["e"], ["f"], ["g"]])
        self.assertEqual(self.words("echo 'x && y' \"a;b\" c\\;d # it's a comment\nls 2>&1 >/dev/null"),
                         [["echo", "x && y", "a;b", "c;d"], ["ls"]])
        self.assertEqual(self.words("git add . &&\n  git commit -m x"), [["git", "add", "."], ["git", "commit", "-m", "x"]])

    def test_a_heredoc_belongs_to_its_command(self):
        segs = pr_check.shell_segments("git commit -F - <<'EOF' && git push\nit's \"odd\" && here\nEOF\nls")
        self.assertEqual([[w for w, _ in s["words"]] for s in segs],
                         [["git", "commit", "-F", "-"], ["git", "push"], ["ls"]])
        self.assertEqual(segs[0]["heredocs"], [("it's \"odd\" && here", True)])

    def test_which_words_are_all_there(self):
        def sure(command):
            return [ok for seg in pr_check.shell_segments(command) for _, ok in seg["words"]]
        self.assertEqual(sure("git commit -m \"$(cat <<'EOF'\nit's done)\nEOF\n)\""), [True] * 4)
        for cmd in ('echo "$X"', "echo $(date)", "echo `date`", "echo ${X:-a}", "echo $'a\\nb'",
                    "echo \"$(cat <<EOF\n$X\nEOF\n)\""):
            self.assertFalse(all(sure(cmd)), cmd)

    def test_what_it_cannot_follow(self):
        for cmd in ("echo 'open", 'echo "open', "cat <<EOF\nno end", "echo )", "echo $(open", "ls >"):
            with self.assertRaises(pr_check.Unsure, msg=cmd):
                pr_check.shell_segments(cmd)


class Spellings(Names):
    """A private name is held whatever surrounds it, in any capitals or spacing (the owner's rule). Before 0.1.8
    each of these went through: found by this repo's own fuzz testing (tests/test_pr_check_properties.py)."""

    def test_with_no_spacing_or_in_camel_case(self):
        for text in ("bluefinrig", "BluefinRig", "the BLUEFINRIG", "hostzeta", "ssh HostZeta.local"):
            self.assertIsNotNone(self.private(f"git commit -m 'ran on {text}'"), text)

    def test_next_to_a_number(self):
        for text in ("host-zeta2", "host-zeta01", "host-zetas2", "2host-zeta", "bluefin-rig3 and 4"):
            self.assertIsNotNone(self.private(f"git commit -m 'ran on {text}'"), text)

    def test_at_either_end_of_a_camel_case_word(self):
        for text in ("MyBluefinRig", "HostZetaLogs", "~/notes/HostZetaNotes.md", "theBluefin rig"):
            self.assertIsNotNone(self.private(f"git commit -m 'see {text}'"), text)

    def test_any_dash_or_invisible_spacing_between_its_words(self):
        for sep in ("‐", "‑", "–", "—", "−", " – ", "​", "­"):
            self.assertIsNotNone(self.private(f"git commit -m 'ran on the Bluefin{sep}rig'"), repr(sep))

    def test_markdown_around_one_of_its_words(self):
        for text in ("the **Bluefin** rig", "`bluefin`-`rig`", "*Bluefin* *rig*", "~~host~~-zeta"):
            self.assertIsNotNone(self.private(f"gh pr comment 3 --body '{text}'"), text)

    def test_inside_a_longer_word_it_is_held_too(self):
        # the owner's rule since 0.1.8: a name is held everywhere, even glued to small letters (a host name such as
        # labhost-zeta.local); an ordinary word that holds one is rewritten
        for text in ("ghost-zeta", "bluefinrigging", "rehost-zeta", "bluefinriggers", "labbluefinrig.local"):
            self.assertIn("private name", self.private(f"git commit -m 'ran on {text}'"), text)

    def test_its_words_apart_go_through(self):
        for text in ("the Bluefin session", "a host, then zeta", "Bluefin; then the rig"):
            self.assertIsNone(self.private(f"git commit -m 'ran on {text}'"), text)

    def test_text_in_json_is_read_as_it_is_published(self):
        # GitHub MCP tools' arguments and gh api --input files: in JSON a line break is \\n, and json.dumps writes
        # a curly quote as \\u201c, which put a letter right before the name
        for body in ("Ran on:\nhost-zeta", "Ran on\tthe Bluefin rig", "“Bluefin rig”"):
            mcp = {"session_id": "s1", "cwd": self.repo, "tool_name": "mcp__github__create_pull_request",
                   "tool_input": {"owner": "o", "repo": "r", "head": "h", "title": "T", "body": body}}
            self.assertIn("private name", self.denied(mcp), body)
            path = self.write("in.json", json.dumps({"title": "T", "head": "h", "body": body}))
            self.assertIsNotNone(self.private(f"gh api -X POST repos/o/r/pulls --input {path}"), body)
            self.assertIsNotNone(self.private(f"ssh host-other ls && gh api repos/o/r/pulls --input {path} -f x=\"$X\""),
                                 body)  # the whole line: --input's file read there too

    def test_bash_ansi_c_strings_are_read_as_bash_reads_them(self):
        for cmd in ("git commit -m $'Ran on:\\nhost-zeta'", "gh pr comment 3 --body $'a\\tBluefin rig'",
                    "git commit -m $'\\x48ost-zeta'"):
            self.assertIsNotNone(self.private(cmd), cmd)


class Compare(unittest.TestCase):
    """compare.py: what the private-names check holds at a git ref and in the working copy, names masked."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        scripts = os.path.join(self.repo, "s")
        os.makedirs(scripts)
        with open(os.path.join(HERE, "pr_check.py")) as f:
            self.code = f.read()
        old = self.code.replace("|merge|close|reopen)", ")")  # a version that didn't read merge, close or reopen
        self.assertNotEqual(old, self.code)
        with open(os.path.join(HERE, "compare.py")) as f, open(os.path.join(scripts, "compare.py"), "w") as g:
            g.write(f.read())
        self.write("s/pr_check.py", old)
        git = ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com"]
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "old"]):
            subprocess.run(git + args, check=True, capture_output=True)
        self.write("s/pr_check.py", self.code)
        self.write("names.txt", "host-zeta\n")
        self.env = dict(os.environ, PR_STANDARDS_PRIVATE_NAMES=os.path.join(self.repo, "names.txt"),
                        PR_STANDARDS_HOME=os.path.join(self.tmp, "home-pr"))

    def write(self, rel, text):
        with open(os.path.join(self.repo, rel), "w") as f:
            f.write(text)

    def compare(self, *args, env=None):
        r = subprocess.run([sys.executable, os.path.join(self.repo, "s", "compare.py"), "--ref", "HEAD", *args],
                           capture_output=True, text=True, env=env or self.env, cwd=self.repo, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_counts_per_group_and_lists_what_changed_with_names_masked(self):
        self.write("cmds.json", json.dumps({"merge": ["gh pr merge 3 -s -t 'Ran on host-zeta'",
                                                      "gh pr merge 3 -s -t clean"],
                                            "commit": ["git commit -m 'Ran on host-zeta'", "git commit -m clean"]}))
        out = self.compare("--cwd", self.repo, "cmds.json")
        self.assertIn("merge: 2 commands, held on HEAD 0, here 1", out)
        self.assertIn("commit: 2 commands, held on HEAD 1, here 1", out)
        self.assertIn("1 changed:", out)
        self.assertIn("merge: False -> True: gh pr merge 3 -s -t 'Ran on <NAME>'", out)
        self.assertNotIn("host-zeta", out)

    def test_takes_commands_from_recent_transcripts(self):
        home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(home, ".claude", "projects", "p"))
        lines = [{"cwd": self.repo, "message": {"content": [{"type": "tool_use", "name": "Bash",
                                                             "input": {"command": c}}]}}
                 for c in ("gh pr close 3 --comment 'host-zeta'", "ls", "gh pr close 3 --comment 'host-zeta'")]
        with open(os.path.join(home, ".claude", "projects", "p", "s.jsonl"), "w") as f:
            f.write("\n".join(json.dumps(x) for x in lines) + "\nnot json\n")
        out = self.compare("--transcripts", env=dict(self.env, HOME=home))
        self.assertIn("transcripts: 2 commands, held on HEAD 0, here 1", out)  # the same command counts once
        self.assertIn("True: gh pr close 3 --comment '<NAME>'", out)
        self.assertNotIn("host-zeta", out)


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

    def test_reads_the_session_s_folder_from_claude_code(self):
        # Claude Code gives hooks $CLAUDE_PROJECT_DIR: the session's own folder, whatever the event's cwd
        clone = tempfile.mkdtemp()
        for args in (["init", "-q"], ["remote", "add", "origin", "https://github.com/o/other.git"]):
            subprocess.run(["git", "-C", clone, *args], check=True, capture_output=True)
        env = dict(os.environ, PR_STANDARDS_HOME=self.home, CLAUDE_PROJECT_DIR=self.repo)
        event = json.dumps(bash(f"gh pr create -t T --body {shlex.quote(GOOD)}", clone))
        r = subprocess.run([sys.executable, SCRIPT, "hook"], input=event, capture_output=True, text=True,
                           env=env, cwd=clone, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("goes to o/other", json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])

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
