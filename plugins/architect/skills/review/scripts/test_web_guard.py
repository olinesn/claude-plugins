#!/usr/bin/env python3
"""Tests of web_guard.py. Run: python3 test_web_guard.py

testdata/web-guard holds a real PreToolUse event of a WebSearch the reviewer made in a headless run (Claude Code
2.1.357, 23 December 2026), and the start of that reviewer's own transcript as it was at that moment. Only their ids
and paths are replaced. Most tests change one thing in that pair."""
import contextlib, glob, io, json, os, re, shutil, sys, tempfile, unittest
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
        env = {k: v for k, v in os.environ.items() if k not in ("LOGNAME", "USER", "USERNAME", "LNAME")}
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
