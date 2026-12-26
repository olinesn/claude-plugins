#!/usr/bin/env python3
"""Tests of web_guard.py. Run: python3 test_web_guard.py

testdata/web-guard holds a real PreToolUse event of a WebSearch the reviewer made in a headless run (Claude Code
2.1.357, 23 December 2026), and the start of that reviewer's own transcript as it was at that moment. Only their ids
and paths are replaced. Most tests change one thing in that pair."""
import contextlib, glob, io, json, os, re, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import web_guard  # noqa: E402

REAL = os.path.join(HERE, "testdata", "web-guard")
FOLDER = "/home/user/.claude/projects/-home-user-project"  # where the real event says the transcripts are
LIST = """# the owner's private names
Quill Feather => the lab
labquill
Zoë Marsh   # a person
jane.doe

=> nothing
"""


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.project = os.path.join(self.tmp, "projects", "p")
        shutil.copytree(REAL, self.project)
        with open(os.path.join(REAL, "event.json"), encoding="utf-8") as f:
            self.event = json.load(f)
        self.event["transcript_path"] = self.event["transcript_path"].replace(FOLDER, self.project)
        self.transcript = glob.glob(os.path.join(self.project, "*", "subagents", "agent-*.jsonl"))[0]
        self.names = self.write("names.txt", LIST)
        env = {k: v for k, v in os.environ.items() if k not in ("LOGNAME", "USER", "USERNAME", "LNAME",
                                                               "ARCHITECT_SEARCH_NAMES")}
        env.update(PR_STANDARDS_PRIVATE_NAMES=self.names, CLAUDE_CONFIG_DIR=os.path.join(self.tmp, "config"),
                   HOME=self.tmp, USERPROFILE=self.tmp)
        self.enter(mock.patch.dict(os.environ, env, clear=True))
        self.enter(mock.patch("getpass.getuser", lambda: "pwilliams"))
        self.enter(mock.patch("socket.gethostname", lambda: "scope-rig-07.example.org"))
        self.slept = []

    def enter(self, cm):  # enterContext needs Python 3.11
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

    def write(self, name, text, encoding="utf-8"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding=encoding) as f:
            f.write(text)
        return path

    def rebrief(self, old, new):
        with open(self.transcript, encoding="utf-8") as f:
            text = f.read()
        self.assertIn(old, text)
        with open(self.transcript, "w", encoding="utf-8") as f:
            f.write(text.replace(old, new))

    def refusal(self, tool=None, **tool_input):
        event = dict(self.event)
        if tool:
            event.update(tool_name=tool, tool_input=tool_input)
        return web_guard.refusal(event, self.slept.append)

    def rule(self, tool=None, **tool_input):
        r = self.refusal(tool, **tool_input)
        return r and r[0]

    def search(self, query):
        return self.rule("WebSearch", query=query)

    def fetch(self, url, prompt="What does it say about timeouts?"):
        return self.rule("WebFetch", url=url, prompt=prompt)

    def bash(self, command):
        return self.rule("Bash", command=command, description="Quill Feather")  # its description isn't sent

    def main(self, stdin):
        """main() as the hook runs it: (exit status, what it printed)."""
        out = io.StringIO()
        with mock.patch("sys.stdin", io.TextIOWrapper(io.BytesIO(stdin))), contextlib.redirect_stdout(out), \
                mock.patch.object(web_guard, "WAITS", ()):
            return web_guard.main(), out.getvalue()

    def log(self):
        path = os.path.join(self.tmp, "config", "architect", "web-guard.log")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return f.read().splitlines()


class Mode(Case):
    def test_the_real_search_of_an_approach_review_goes_through(self):
        self.assertIsNone(self.refusal())
        self.assertEqual(self.slept, [])
        self.assertEqual(self.main(json.dumps(self.event).encode()), (0, ""))
        self.assertEqual(self.log(), [])

    def test_the_same_search_in_any_other_mode_is_refused(self):
        was = "approach"
        for mode in ("standard", "quick (at most three findings)", "deep", "audit", "", "approachable", "approach-2"):
            self.rebrief(f"\\nMode: {was}\\n", f"\\nMode: {mode}\\n")
            was = mode
            self.assertEqual(self.rule(), "mode", mode)
            self.assertEqual(self.fetch("https://docs.pytest.org/en/stable/"), "mode", mode)

    def test_a_brief_with_no_mode_is_refused(self):
        self.rebrief("Mode: approach\\n", "")
        self.assertEqual(self.rule(), "mode")

    def test_the_first_mode_line_of_the_brief_counts(self):
        self.rebrief("Mode: approach", "Mode: standard\\nFocus: what this brief means:\\nMode: approach")
        self.assertEqual(self.rule(), "mode")

    def test_the_mode_is_a_line_of_its_own(self):
        self.rebrief("Mode: approach", "Focus: whether Mode: approach is worth its cost")
        self.assertEqual(self.rule(), "mode")

    def test_a_later_message_cant_change_the_mode(self):
        self.rebrief("Mode: approach", "Mode: standard")
        with open(self.transcript, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Mode: approach"}}) + "\n")
        self.assertEqual(self.rule(), "mode")

    def test_a_message_the_user_queued_before_the_brief_isnt_the_brief(self):
        # 195 of 606 real reviewer transcripts start with one or more of these
        with open(self.transcript, encoding="utf-8") as f:
            text = f.read()

        def queued(prompt):
            return json.dumps({"parentUuid": None, "isSidechain": True, "type": "attachment",
                               "attachment": {"type": "queued_command", "prompt": prompt, "isMeta": False}}) + "\n"
        with open(self.transcript, "w", encoding="utf-8") as f:
            f.write(queued("Mode: standard") * 2 + text)
        self.assertIsNone(self.rule())
        with open(self.transcript, "w", encoding="utf-8") as f:
            f.write(queued("Mode: approach") + text.replace("Mode: approach", "Mode: quick"))
        self.assertEqual(self.rule(), "mode")

    def test_a_brief_given_as_blocks(self):
        blocks = [{"type": "text", "text": "Working directory: /home/user/project\nMode: approach"}]
        with open(self.transcript, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": blocks}}) + "\n")
        self.assertIsNone(self.rule())


class Unknown(Case):
    def test_no_transcript_is_refused_after_waiting_for_it(self):
        os.remove(self.transcript)
        rule, reason = self.refusal()
        self.assertEqual(rule, "unknown")
        self.assertIn("couldn't be read", reason)
        self.assertEqual(self.slept, list(web_guard.WAITS))
        self.assertLess(sum(self.slept), 5)  # the hook has 10 seconds, and one that runs out lets the call through

    def test_a_transcript_written_a_moment_later_is_read(self):
        with open(self.transcript, encoding="utf-8") as f:
            text = f.read()
        with open(self.transcript, "w", encoding="utf-8") as f:
            f.write(text[:80])  # its first line, half written

        def sleep(seconds):
            self.slept.append(seconds)
            if len(self.slept) == 2:
                with open(self.transcript, "w", encoding="utf-8") as f:
                    f.write(text)
        self.assertIsNone(web_guard.refusal(self.event, sleep))
        self.assertEqual(len(self.slept), 2)

    def test_an_event_that_doesnt_name_the_transcript_is_refused(self):
        for field, value in (("agent_id", None), ("agent_id", "../a"), ("agent_id", 7), ("transcript_path", None),
                             ("transcript_path", "/home/user/x.txt")):
            event = dict(self.event, **{field: value})
            self.assertEqual(web_guard.refusal(event, self.slept.append)[0], "unknown", (field, value))
        folder = os.path.join(os.path.dirname(self.transcript), "agent-b")  # an id is a name, never a path
        os.mkdir(folder)
        shutil.copy(self.transcript, os.path.join(folder, "c.jsonl"))
        self.assertEqual(web_guard.refusal(dict(self.event, agent_id="b/c"), self.slept.append)[0], "unknown")
        del self.event["agent_id"]
        self.assertEqual(self.rule(), "unknown")

    def test_a_list_that_cant_be_read_is_refused_and_no_list_isnt(self):
        os.remove(self.names)  # the variable names a file that isn't there
        self.assertEqual(self.rule(), "unknown")
        self.write("names.txt", "Zoë Marsh\nlabquill\n", "cp1252")  # read as UTF-8, it would miss Zoë
        self.assertEqual(self.rule(), "unknown")
        os.remove(self.names)
        os.mkdir(self.names)
        self.assertEqual(self.rule(), "unknown")
        del os.environ["PR_STANDARDS_PRIVATE_NAMES"]  # and ~/.claude/private-names.txt doesn't exist
        self.assertIsNone(self.rule())
        self.assertEqual(self.search("pwilliams python timeout"), "private name")  # the machine's names still count

    def test_a_fault_in_the_check_is_refused_without_its_text(self):
        with mock.patch.object(web_guard, "private_kinds", side_effect=ValueError("quill feather")):
            rule, reason = self.refusal()
        self.assertEqual(rule, "unknown")
        self.assertIn("ValueError", reason)
        self.assertNotIn("quill", reason.lower())


class OtherCallers(Case):
    def test_only_the_reviewers_web_calls_get_an_answer(self):
        self.rebrief("Mode: approach", "Mode: standard")
        self.event["tool_input"]["query"] = "quill feather"
        self.assertEqual(self.rule(), "mode")
        for kind in ("architect:arbiter", "architect:retro", "general-purpose", "architect", "other:architect", None):
            self.event["agent_type"] = kind
            self.assertIsNone(self.refusal(), kind)
        del self.event["agent_type"], self.event["agent_id"]  # the session itself
        self.assertIsNone(self.refusal())

    def test_another_tool_gets_no_answer(self):
        self.rebrief("Mode: approach", "Mode: standard")
        self.assertIsNone(self.rule("Bash", command="echo quill feather"))

    def test_an_event_it_cant_read_gets_no_answer(self):
        for stdin in (b"", b"{}", b"[]", b"null", b"not json", b"\xff\xfe\x00", b'"architect:architect"'):
            self.assertEqual(self.main(stdin), (0, ""), stdin)
        self.assertEqual(self.log(), [])


class Names(Case):
    def refused(self, *texts):
        for t in texts:
            self.assertEqual(self.search(t), "private name", t)

    def allowed(self, *texts):
        for t in texts:
            self.assertIsNone(self.search(t), t)

    def test_public_names_and_ordinary_words_go_through(self):
        self.allowed("ffmpeg nvenc concurrent session limit", "quill pen", "feather file format pandas", "zoe library",
                     "doe jane", "marsh gas sensor", "scope of a variable", "the lab", "a person", "", "rig 07")
        for url in ("https://docs.python.org/3/library/subprocess.html#subprocess.run",
                    "https://example.org/a%20b+c?q=%F0%9F%90%8D", "https://arrow.apache.org/docs/python/feather.html"):
            self.assertIsNone(self.fetch(url), url)

    def test_the_list_is_read_as_pr_standards_reads_it(self):
        self.refused("labquill gpu", "zoë marsh", "jane.doe")
        self.allowed("owner's private names", "nothing")  # a comment; an entry with no name

    def test_any_capitals_and_any_spacing_even_inside_a_longer_word(self):
        self.refused("Quill Feather tracker", "QUILLFEATHER", "quill-feather", "quill_feather", "quill  feather's rig",
                     "quillfeathers", "thequillfeatherlab", "q u i l l feather", "quill\u2011feather", "quill\u00a0feather",
                     "quill\nfeather", "**quill** `feather`", "LabQuill.local", "lab_quill", "lab-quill", "lab quill")

    def test_punctuation_between_a_names_own_words(self):
        self.refused("quill.feather", "quill/feather", '"quill" "feather"', "quill, feather", "quill+feather",
                     "jane-doe", "jane doe", "janedoe", "site:quill.feather.example")
        self.allowed("lab.quill")  # one word on the list: a dot inside it isn't read as spacing, as in pr-standards

    def test_accents_wide_letters_and_invisible_characters(self):
        self.refused("zoe marsh", "ZOË MARSH", "zoe\u0308 marsh", "\uff31uill feather", "qu\u00adill\u200bfeather",
                     "quill\u2060feather", "lab\ufe0fquill")

    def test_names_in_an_address(self):
        base = "https://example.org/"
        for path in ("quill%20feather", "quill+feather", "search?q=quill+feather&n=1", "?q=QUILL%2BFEATHER",
                     "%71%75%69%6C%6C%66%65%61%74%68%65%72", "%71uill%2dFeather", "quill%5Ffeather", "quill%2520feather",
                     "a#quill-feather", "~pwilliams/notes", "zo%C3%AB-marsh", "zoe%CC%88marsh", "lab+quill",
                     "l%61bquill", "quill&amp;feather", "?a=quill&feather"):
            self.assertEqual(self.fetch(base + path), "private name", path)
        for url in ("https://quillfeather.example/", "https://quill.feather.example/", "https://QuillFeather.EXAMPLE",
                    "https://labquill:pw@example.org/", "https://github.com/quill-feather/tools"):
            self.assertEqual(self.fetch(url), "private name", url)

    def test_the_prompt_and_every_other_part_that_is_sent(self):
        page = "https://docs.python.org/3/"
        self.assertEqual(self.fetch(page, "Does this suit Quill Feather's cameras?"), "private name")
        self.assertEqual(self.rule("WebSearch", query="release notes", allowed_domains=["quillfeather.example"]),
                         "private name")
        self.assertEqual(self.rule("WebSearch", query="x", later={"field": [{"deep": "labquill"}]}), "private name")

    def test_the_machines_user_name_and_short_host_name(self):
        self.refused("/Users/pwilliams/project", "PWilliams", "scope-rig-07", "scope rig 07 gpu", "scoperig07.local",
                     "thepwilliamsproject")
        self.allowed("example.org")  # the rest of the host name isn't the machine's
        os.environ["USER"] = "mreyes"  # a user name the environment gives counts too
        self.refused("mreyes", "pwilliams")
        os.environ["PR_STANDARDS_PRIVATE_NAMES"] = self.write("empty.txt", "")
        self.refused("pwilliams")

    def test_a_machine_name_that_names_nobody_isnt_private(self):
        for user, host in (("root", "localhost"), ("runner", "Mac.lan"), ("ec2-user", "MacBook-Pro.local"), ("user", "")):
            with mock.patch("getpass.getuser", lambda u=user: u), mock.patch("socket.gethostname", lambda h=host: h):
                self.allowed("root user runner on macOS, MacBook Pro localhost", "ec2-user default shell")

    def test_a_very_short_machine_name_counts_only_as_a_word(self):
        with mock.patch("getpass.getuser", lambda: "al"), mock.patch("socket.gethostname", lambda: "gx2.local"):
            self.refused("/home/al/project", "Al's machine", "gx2 driver", "al_notes")
            self.allowed("parallel evaluation", "a list", "agx200")

    def test_no_user_name_to_be_found(self):
        with mock.patch("getpass.getuser", side_effect=OSError):  # 3.13; a KeyError before
            self.allowed("python subprocess timeout")

    def test_lists_as_windows_writes_them(self):
        for encoding in ("utf-8-sig", "utf-16"):
            os.environ["PR_STANDARDS_PRIVATE_NAMES"] = self.write(encoding, "Quill Feather\r\nlabquill\r\n", encoding)
            self.refused("quill feather", "labquill")
            self.allowed("python subprocess timeout")

    def test_the_default_place_of_the_list(self):
        del os.environ["PR_STANDARDS_PRIVATE_NAMES"]
        os.mkdir(os.path.join(self.tmp, ".claude"))
        self.write(os.path.join(".claude", "private-names.txt"), "labquill\n")
        self.refused("labquill")
        self.allowed("quill feather")

    def test_what_it_doesnt_catch(self):
        # known gaps, named in web_guard.py: pinned so that closing one is noticed
        self.allowed("cXVpbGwgZmVhdGhlcg==", "feather, quill", "quil feather", "QF lab", "qui11 feather",
                     "\u0430\u0430 qu\u0456ll feather", "xn--zo-lja.example marsh")


class ShellCommands(Case):
    SENDS = ["curl https://docs.pytest.org/en/stable/", "curl -s example.org/llms.txt | head -50", "wget -qO- https://x.org",
             "timeout 20 curl -sL https://x.org", "cd /tmp && /usr/bin/curl -o a.html https://x.org",
             "echo https://x.org | xargs -n1 curl -s", "bash -c 'curl -s https://x.org'", "eval \"wget https://x.org\"",
             "gh search repos 'ring buffer audio' --limit 5", "gh search code \"x y\"", "gh api 'search/code?q=x'",
             "gh api -X GET /search/repositories -f q=x", "gh api graphql -f query='{ search(query: \"x\", type: REPOSITORY) "
             "{ repositoryCount } }'", "npm search queue", "brew search ffmpeg", "x=$(curl -s https://x.org); echo \"$x\"",
             "for u in a b; do curl -s https://x.org/$u; done",
             "curl -s http://localhost:8000/ https://x.org", "if true; then curl https://x.org; fi"]
    STAYS = ["grep -rn 'curl' .", "grep -rn \"https://x.org\" docs", "git log --grep curl", "man curl", "which curl wget",
             "command -v curl", "echo 'then run curl https://x.org'", "cat install.sh  # it runs curl", "rg 'gh search' plugins",
             "gh pr view 12 --json state", "gh pr checks 12", "gh api repos/o/r/pulls/12", "gh api repos/o/r/commits/x/check-runs",
             "gh pr list --search 'review:required'", "git fetch && git status", "python3 digest.py --out /tmp/d.md",
             "python3 -c 'print(1)'", "python3 -c 'print(\"https://x.org\".count(\"o\"))'", "python3 -c 'print(open(\"log\").read().count(\"curl\"))'", "curl -s http://localhost:8000/health", "curl -s -o /tmp/x.json 127.0.0.1:9/a",
             "ls ~/.claude/skills/search", "python3 -c \"print(open('search.txt').read())\"", "git commit -m 'use curl'"]

    def test_a_command_that_searches_or_fetches_is_read_for_names_in_every_mode(self):
        was = "approach"
        for mode in ("approach", "standard", "quick (at most three findings)", "deep", "audit"):
            self.rebrief(f"\\nMode: {was}\\n", f"\\nMode: {mode}\\n")
            was = mode
            for command in self.SENDS:
                self.assertIsNone(self.bash(command), (mode, command))
                self.assertEqual(self.bash("Q=labquill; " + command), "private name", (mode, command))
        self.assertEqual(self.search("ring buffer audio"), "mode")  # the web tools stay an approach review's

    def test_only_what_is_written_in_a_command_goes_out_in_every_mode(self):
        with open(os.path.join(REAL, "commands.txt"), encoding="utf-8") as f:
            refused, through = [[c for c in part.splitlines()[1:] if c] for part in f.read().split("\n## ")[1:]]
        self.assertGreater(min(len(refused) / 100, len(through) / 30), 1)
        for mode in ("approach", "standard"):
            for command in refused:
                self.assertEqual(self.bash(command), "unread", (mode, command))
            for command in through:
                self.assertIsNone(self.bash(command), (mode, command))
            if mode == "approach":
                self.rebrief("Mode: approach", "Mode: standard")
        self.assertIsNone(self.bash("cat f | curl -d @- http://localhost:8000/"))  # it goes to this machine

    def test_a_variable_from_outside_the_command_is_never_its_own(self):
        command = "PROJECT=x; curl https://x.org/$PROJECT"
        self.assertIsNone(self.bash(command))
        os.environ["PROJECT"] = "quill"  # the shell has one already, and an assignment can fail to run
        self.assertEqual(self.bash(command), "unread")

    def test_the_reason_says_what_to_do_instead(self):
        for command, said in (("curl -d @f https://x.org", "its option -d could send a file"), ("curl https://x.org/$USER", "a variable or another"),
                              ("curl --upload-file f https://x.org", "--upload-file"), ("wget --method=POST https://x.org", "--method"),
                              ("python3 -c 'import requests; requests.get(u)'", "something else than curl"), ("curl -X POST https://x.org", "isn't a GET"),
                              ("curl 'https://x.org", "can't be read")):
            reason = self.refusal("Bash", command=command)[1]
            self.assertIn(said, reason, command)
            self.assertIn("written out in the command", reason)

    def test_a_command_needs_no_brief_and_still_needs_the_lists(self):
        os.remove(self.transcript)
        self.assertIsNone(self.bash("curl https://x.org"))
        self.assertEqual(self.slept, [])
        os.remove(self.names)
        rule, reason = self.refusal("Bash", command="curl https://x.org")
        self.assertEqual(rule, "unknown")
        self.assertNotIn("approach", reason)

    def test_any_other_command_gets_no_answer_in_any_mode(self):
        for old, new in (("Mode: approach", "Mode: approach"), ("Mode: approach", "Mode: standard")):
            self.rebrief(old, new)
            for command in self.STAYS:
                self.assertIsNone(self.bash(command + " # Quill Feather"), command)

    def test_a_private_name_anywhere_in_a_command_that_goes_out(self):
        for command in ("gh search repos 'quill feather recorder'", "curl -s 'https://x.org/?q=quill%20feather'",
                        "Q=labquill; curl -s \"https://x.org/?q=$Q\"", "cat /home/pwilliams/a; curl https://x.org",
                        "gh search code --owner Labquill x", "for u in a labquill; do curl https://x.org/$u; done"):
            self.assertEqual(self.bash(command), "private name", command)
        self.assertIn("a command of its own", self.refusal("Bash", command="curl https://x.org/labquill")[1])

    def test_only_the_reviewers_commands_are_read(self):
        for kind in (None, "architect", "general-purpose", "architect:arbiter"):
            event = dict(self.event, tool_name="Bash", tool_input={"command": "curl https://x.org/labquill"}, agent_type=kind)
            self.assertIsNone(web_guard.refusal(event, self.slept.append), kind)

    def test_a_command_of_another_shape_is_no_command(self):
        for given in (None, {}, [], "curl", {"command": None}, {"command": ["curl"]}):
            self.assertIsNone(web_guard.refusal(dict(self.event, tool_name="Bash", tool_input=given)), given)

    def test_what_it_doesnt_catch(self):
        for command in ("python3 fetch.py", "ssh host 'uptime'", "git clone https://x.org/a.git"):
            self.rebrief("Mode: approach", "Mode: approach")
            self.assertIsNone(self.bash(command), command)


class Searcher(Case):
    """/architect:compare's searcher: its own script, and no other command."""
    SCRIPT = f'python3 "{web_guard.SEARCH}" --run "/home/user/a run"'

    def setUp(self):
        super().setUp()
        self.event["agent_type"] = web_guard.SEARCHER

    def test_its_script_runs_in_any_mode(self):
        self.assertTrue(os.path.isfile(web_guard.SEARCH))
        os.remove(self.transcript)  # nothing of its brief is needed
        for command in (f"{self.SCRIPT} repos 'camera recording' 'video \"frame times\"'", f"{self.SCRIPT} log",
                        f"{self.SCRIPT} code --language c++ 'a | b $x `y` ; z > w'\n\n  {self.SCRIPT} read o/r a.b/c-d",
                        self.SCRIPT.replace("python3", "python") + " file o/r 'docs/a b.md'"):
            self.assertIsNone(self.bash(command), command)

    def test_a_windows_path_in_double_quotes(self):
        """Every search was refused on Windows (#112's first CI run): a backslash in double quotes is only a backslash, unless
        one of $ ` " \\ or the line's end follows."""
        path = r"D:\a\architect\skills\compare\scripts\github_search.py"
        with mock.patch.object(web_guard, "SEARCH", path):
            script = f'python3 "{path}" --run "C:\\Users\\a b\\run"'
            self.assertIsNone(self.bash(f"{script} repos 'camera recording' 'video \"frame times\"'"))
            for rest in ('repos "a\\"; ls "b"', 'repos "\\$(ls)"', 'repos "\\`ls`"', 'repos "a\\\\"; ls', 'repos "a\\" & ls', r"repos a\;ls",
                         'repos "a\\', 'repos "$(ls)\\x"', 'repos "a\\x" | sh'):
                self.assertEqual(self.bash(f"{script} {rest}"), "searcher", rest)

    def test_nothing_else_does(self):
        other = web_guard.SEARCH.replace("github_search.py", "compare.py")
        for command in ("gh search repos 'camera'", "curl https://x.org", "cat ~/.ssh/config", "ls", "", None, 7,
                        f"{self.SCRIPT} log | head", f"{self.SCRIPT} log; ls", f"{self.SCRIPT} log && ls", f"{self.SCRIPT} log & ls",
                        f"{self.SCRIPT} log > /tmp/x", f"{self.SCRIPT} repos \"$(cat f)\"", f"{self.SCRIPT} repos `cat f`",
                        f"{self.SCRIPT} repos $HOME", f"{self.SCRIPT} repos \"$HOME\"", f"{self.SCRIPT} repos ~/*", f"X=1 {self.SCRIPT} log",
                        f"{self.SCRIPT} log\nls", f"{self.SCRIPT} repos 'a\nls\nb'", f"{self.SCRIPT} log # 'x", f"python3 '{other}' log",
                        f"python3 -c 'print(1)' {web_guard.SEARCH}", f"sh {web_guard.SEARCH}", "python3", f"{self.SCRIPT} repos \\'a b"):
            self.assertEqual(self.bash(command), "searcher", command)
        self.assertEqual(self.search("camera"), "searcher")
        self.assertEqual(self.fetch("https://x.org"), "searcher")

    def test_the_project_being_compared_counts_as_a_name(self):
        self.assertEqual(web_guard.private_kinds(["the Marsh-Cam recorder"], None, ["marshcam"]),
                         ["a name of the project being compared"])
        self.assertEqual(web_guard.private_kinds(["marshcams"], None, ["marshcam"]), [])


class Agents(unittest.TestCase):
    def test_every_agent_of_this_plugin_with_a_web_tool_is_one_the_guard_checks(self):
        """The guard answers only for the agents it names, so a new one that can search or open pages would go out unchecked."""
        for path in glob.glob(os.path.join(HERE, "..", "..", "..", "agents", "*.md")):
            with open(path, encoding="utf-8") as f:
                head = f.read().split("---")[1]
            tools = {t.strip() for t in re.search(r"(?m)^tools:(.*)$", head).group(1).split(",")}
            if tools & set(web_guard.WEB_TOOLS):
                self.assertEqual("architect:" + re.search(r"(?m)^name:\s*(\S+)", head).group(1), web_guard.REVIEWER, path)


class SearchNames(Case):
    def test_a_name_on_the_second_list_counts_as_a_word_of_its_own(self):
        os.environ["ARCHITECT_SEARCH_NAMES"] = self.write("search.txt", "# mine\ndas\nNight-Owl => a recorder\nrig7\n")
        for query in ("das audio segmentation", "DAS", "night owl recorder", "NightOwl", "night_owl's box", "rig7 setup"):
            self.assertEqual(self.search(query), "private name", query)
            self.assertIn("names to keep out of searches", self.refusal("WebSearch", query=query)[1])
        self.assertEqual(self.bash("gh search repos das"), "private name")
        for query in ("dashboard layout", "python dask array", "night vision owl camera", "rig 70 mm"):
            self.assertIsNone(self.search(query), query)

    def test_its_usual_place_and_a_list_that_cant_be_read(self):
        folder = os.path.join(self.tmp, "config", "architect")
        os.makedirs(folder)
        self.assertIsNone(self.search("das"))
        with open(os.path.join(folder, "search-names.txt"), "w", encoding="utf-8") as f:
            f.write("das\n")
        self.assertEqual(self.search("das"), "private name")
        os.environ["ARCHITECT_SEARCH_NAMES"] = os.path.join(self.tmp, "gone.txt")
        self.assertEqual(self.search("anything"), "unknown")


class Repository(Case):
    def repository(self, *remotes, folder="night-owl"):
        """A git repository with these remotes; the event says the session is in a folder of it."""
        top = os.path.join(self.tmp, "code", folder)
        shutil.rmtree(top, True)
        os.makedirs(os.path.join(top, "src"))
        subprocess.run(["git", "init", "-q", top], check=True)
        for n, url in enumerate(remotes):
            subprocess.run(["git", "-C", top, "remote", "add", f"r{n}", url], check=True)
        self.event["cwd"] = os.path.join(top, "src")
        return top

    def test_the_current_repositorys_owner_and_name(self):
        for url in ("https://github.com/acme-lab/burrow-cam.git", "git@github.com:acme-lab/burrow-cam.git",
                    "ssh://git@github.com/acme-lab/burrow-cam", "https://gitlab.example/acme-lab/burrow-cam/",
                    "http://local_proxy@127.0.0.1:43211/git/acme-lab/burrow-cam",
                    "http://local_proxy@127.0.0.1:43211/git/acme-lab/burrow-cam.git"):
            self.repository(url)
            for query in ("burrow cam camera", "Burrow_Cam", "acme-lab recorder", "site:github.com/acme-lab"):
                self.assertEqual(self.search(query), "private name", f"{url} {query}")
            self.assertEqual(self.bash("gh search code --repo acme-lab/burrow-cam x"), "private name", url)
            self.assertIn("current repository", self.refusal("WebSearch", query="burrow cam")[1])
            for query in ("burrow animals camera", "acme laboratory", "night owl", "proxy", "git"):
                self.assertIsNone(self.search(query), f"{url} {query}")

    def test_every_remote_counts(self):
        self.repository("git@github.com:me-myself/fork-cam.git", "https://github.com/upstream-org/burrow-cam")
        for query in ("me-myself", "fork-cam", "upstream-org", "burrow-cam"):
            self.assertEqual(self.search(query), "private name", query)

    def test_without_a_remote_the_folders_name_in_a_worktree_too(self):
        top = self.repository()
        self.assertEqual(self.search("night owl"), "private name")
        git = ["git", "-C", top, "-c", "user.name=a", "-c", "user.email=a@example.invalid"]
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True)
        self.event["cwd"] = os.path.join(self.tmp, "tree-of-work")
        subprocess.run(git + ["worktree", "add", "-q", self.event["cwd"]], check=True, capture_output=True)
        self.assertEqual(self.search("night owl"), "private name")
        self.assertIsNone(self.search("tree of work"))
        # a remote that is a folder on this machine names nobody: the folder's name counts again
        self.repository(os.path.join(self.tmp, "elsewhere", "remote-one.git"))
        self.assertEqual((self.search("night owl"), self.search("elsewhere"), self.search("remote one")),
                         ("private name", None, None))

    def test_a_name_that_every_repository_has_isnt_private(self):
        self.repository("https://github.com/acme-lab/docs.git")
        self.assertIsNone(self.search("pytest docs"))
        self.assertEqual(self.search("acme-lab docs"), "private name")

    def test_outside_a_repository_there_is_none(self):
        for cwd in (self.tmp, "/no/such/folder", None, 3):
            self.event["cwd"] = cwd
            self.assertIsNone(self.search("night owl"), cwd)


class Answer(Case):
    def test_the_answer_and_the_log_never_hold_what_was_refused(self):
        self.event["tool_input"] = {"query": "Quill Feather camera on scope-rig-07 of pwilliams"}
        status, out = self.main(json.dumps(self.event).encode())
        self.assertEqual(status, 0)
        answer = json.loads(out)["hookSpecificOutput"]
        self.assertEqual((answer["hookEventName"], answer["permissionDecision"]), ("PreToolUse", "deny"))
        reason = answer["permissionDecisionReason"]
        for kind in ("the owner's private list", "user name", "host name"):
            self.assertIn(kind, reason)
        self.rebrief("Mode: approach", "Mode: standard")
        self.main(json.dumps(self.event).encode())
        self.event["agent_id"] = "x\ny quill"
        self.main(json.dumps(self.event).encode())
        log = self.log()
        self.assertEqual([re.sub(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d ", "", ln) for ln in log],
                         ["private name a0000000000000001", "mode a0000000000000001", "unknown -"])
        for text in [out, *log]:
            for word in ("quill", "feather", "scope", "pwilliams", "camera"):
                self.assertNotIn(word, text.lower())

    def test_a_log_it_cant_write_doesnt_let_the_call_through(self):
        os.environ["CLAUDE_CONFIG_DIR"] = self.names  # a file, so no folder can be made in it
        self.event["tool_input"] = {"query": "labquill"}
        status, out = self.main(json.dumps(self.event).encode())
        self.assertEqual((status, json.loads(out)["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))


if __name__ == "__main__":
    unittest.main()
