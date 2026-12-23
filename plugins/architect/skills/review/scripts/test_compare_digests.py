#!/usr/bin/env python3
"""Tests for compare_digests.py, which compares two versions of digest.py on real transcripts. Every digest here is
written by the real digest.py, or by a copy with one line changed, from made-up transcripts.
Run: python3 test_compare_digests.py"""
import json, os, re, shutil, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_digest import entry, finished, ran, reviewers  # noqa: E402
SCRIPT = os.path.join(HERE, "compare_digests.py")
DIGEST = os.path.join(HERE, "digest.py")

# one line of digest.py each, and what a mistake there could make it: a replaced line that digest.py no longer has
# fails the test that uses it
OFF_BY_ONE = ("number = order.index(current) + 1 if current in order else len(order or relays) + 1",
              "number = order.index(current) + 1 if current in order else len(order or relays) + 2")
CALLS_SHOWN = ('        for c in hidden.values():\n            if c["call_step"]:', '        for c in ():\n            if 1:')
SUBAGENTS_SHOWN = ("    if hidden is not None and is_hidden_reviewer(sf, hidden):\n        return",
                   "    if False:\n        return")
ONE_REPORT = ('        for r in judged:\n            out.append(f"\\n## Reviewer',
              '        for r in judged[1:]:\n            out.append(f"\\n## Reviewer')
OTHER_REPORTS = ("{hide(clip(report_body(r['text'], r['message']), REVIEW_CHARS), words)}", "{'some other review'}")
LETTERS_TRADED = ("        for r in judged:\n            out.append(f\"\\n## Reviewer {r['label']}",
                  "        for r in judged:\n            out.append(f\"\\n## Reviewer {'BA'[ord(r['label']) - 65]}")
NO_WARNING = ("    if keyed:\n        out.append(f\"WARNING", "    if False:\n        out.append(f\"WARNING")
LETTERS_SWAPPED = ('.encode()).hexdigest())\n    return group', '.encode()).hexdigest(), reverse=True)\n    return group')
NO_NUMBER = ('out.append(f"this review is number {number} in this session: number', 'out.append(f"review {number}: number')
CRASH = ("    path = a.transcript or find_transcript()", "    path = a.transcript\n    sys.exit(open(path).read())")
STILL_WRITTEN = ("    path = a.transcript or find_transcript()",
                 "    path = a.transcript\n    open(path, 'a').write('\\n')")


class CompareDigests(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.projects = os.path.join(self.home, "projects")
        self.folder = os.path.join(self.projects, "-Users-zebra-private")
        self.temp = os.path.join(self.home, "temp")
        os.makedirs(self.folder)
        os.makedirs(self.temp)

    def write(self, name, entries, folder=None):
        path = os.path.join(folder or self.folder, name + ".jsonl")
        with open(path, "w") as f:
            f.write("".join(json.dumps(e) + "\n" for e in entries))
        return path

    def review(self, n):
        return [entry("user", "/architect:review quick zebra", f"2026-01-01T0{n}:00:00Z"),
                reviewers(f"2026-01-01T0{n}:01:00Z", f"m{n}", (f"q{n}", "sonnet", "architect"),
                          description="Zebra review"),
                finished(f"q{n}", f"a900000000000000{n}", "## Verdict\nZEBRA REPORT", f"2026-01-01T0{n}:05:00Z")]

    def audit(self):
        """An audit as the skill runs it: two reviewers, the arbiter, then the key, as the real digest.py prints it."""
        start = [entry("user", "/architect:review audit zebra", "2026-01-01T00:00:00Z"),
                 reviewers("2026-01-01T00:01:00Z", "m1", ("t1", "fable", "architect"), ("t2", "opus", "architect"),
                           description="Zebra reviewer"),
                 finished("t1", "a1000000000000001", "## Verdict\nZEBRA ONE", "2026-01-01T00:05:00Z"),
                 finished("t2", "a1000000000000002", "## Verdict\nZEBRA TWO", "2026-01-01T00:05:01Z"),
                 reviewers("2026-01-01T00:06:00Z", "m2", ("t3", "fable", "arbiter")),
                 finished("t3", "a1000000000000003", "## Verdict\nZEBRA ARBITER", "2026-01-01T00:10:00Z")]
        path = self.write("zebra-audit", start)
        subagents = os.path.join(self.folder, "zebra-audit", "subagents")
        os.makedirs(subagents)
        for tid, aid in (("t1", "a1000000000000001"), ("t2", "a1000000000000002")):
            with open(os.path.join(subagents, f"agent-{aid}.jsonl"), "w") as f:
                f.write(json.dumps(entry("assistant", [{"type": "text", "text": "zebra"}], "2026-01-01T00:02:00Z",
                                         isSidechain=True)) + "\n")
            with open(os.path.join(subagents, f"agent-{aid}.meta.json"), "w") as f:
                json.dump({"agentType": "architect:architect", "description": "Zebra reviewer", "toolUseId": tid}, f)
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "ARCHITECT_OUTSIDE_REVIEWER")}
        key = subprocess.run([sys.executable, DIGEST, path, "--audit-key"], capture_output=True, text=True, env=env,
                             timeout=60)
        self.assertIn("Reviewer B: model", key.stdout, key.stderr)
        self.write("zebra-audit", start + ran("t4", "python3 digest.py --audit-key", key.stdout,
                                              "2026-01-01T00:11:00Z", "m3"))

    def sessions(self):
        """Three sessions with a reviewer (one review, two reviews, an audit), and two without."""
        self.write("zebra-one", self.review(1))
        self.write("zebra-two", self.review(1) + self.review(2))
        self.audit()
        self.write("zebra-none", [entry("user", "zebra", "2026-01-01T00:00:00Z")])
        self.write("zebra-quoted", [entry("user", json.dumps(self.review(1)), "2026-01-01T00:00:00Z")])

    def changed(self, *plants):
        """A copy of the real digest.py with these lines changed."""
        with open(DIGEST, encoding="utf-8") as f:
            text = f.read()
        for old, new in plants:
            self.assertEqual(text.count(old), 1, f"digest.py has changed: plant this difference another way: {old}")
            text = text.replace(old, new)
        path = os.path.join(self.home, "changed_digest.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def files(self):
        out = {}
        for folder, _, names in os.walk(self.projects):
            for name in names:
                with open(os.path.join(folder, name), "rb") as f:
                    out[os.path.join(folder, name)] = f.read()
        return out

    def compare(self, *args, base=DIGEST, code=0, script=SCRIPT, untouched=True):
        """compare_digests.py's output, once checked for what must hold on every run: its exit code, no word of a
        transcript or its path, the transcripts as they were, and no digest left behind."""
        before = self.files()
        r = subprocess.run([sys.executable, script, "--projects", self.projects, "--base", base, *args],
                           env=dict(os.environ, TMPDIR=self.temp), capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        for secret in ("zebra", "verdict", "fable", "opus", "sonnet", "projects", "a1000000", self.home.lower()):
            self.assertNotIn(secret, (r.stdout + r.stderr).lower())
        if untouched:
            self.assertEqual(self.files(), before)
        self.assertEqual(os.listdir(self.temp), [])
        return r.stdout if code == 0 else r.stdout + r.stderr

    def test_the_same_digest_shows_no_difference(self):
        self.sessions()
        out = self.compare()
        self.assertIn("(the same file: no difference is expected)", out)
        self.assertIn("3 main-session transcripts with a reviewer call compared\n", out)
        self.assertIn("digest: exit base 0, new 0: 3\n  review number: the same on 3 of 3\n", out)
        self.assertIn("--arbiter on the 1 audits: exit base 0, new 0: 1\n  review number: the same on 1 of 1\n"
                      "  reports judged: the same on 1 of 1 (base 2, new 2 in all)\n"
                      "  report text: the same on 1 of 1\n"
                      "  audits where a reviewer still shows its model: base 0, new 0\n"
                      "  audits it says are no longer blind: base 1, new 1\n", out)
        self.assertIn("--audit-key on them: exit base 0, new 0: 1\n  review number: the same on 1 of 1\n"
                      "  letters: the same on 1 of 1\n", out)
        self.assertIn("0 of 3 transcripts differ\n", out)

    def test_a_difference_in_review_number_is_reported(self):
        self.sessions()
        out = self.compare("--new", self.changed(OFF_BY_ONE))
        self.assertNotIn("the same file", out)
        self.assertIn("digest: exit base 0, new 0: 3\n  review number: the same on 0 of 3\n", out)
        self.assertIn("3 of 3 transcripts differ\n", out)
        # one review before it, two before it, and the audit's one
        self.assertEqual(sorted(re.findall(r"(?m)^  [0-9a-f]{12}: (.*)$", out)),
                         ["number 2 -> 3", "number 2 -> 3", "number 3 -> 4"])

    def test_a_difference_in_the_arbiters_view_is_reported(self):
        self.sessions()
        for plant, line, row in (
                (CALLS_SHOWN, "audits where a reviewer still shows its model: base 0, new 1", "models shown 0 -> 2"),
                (SUBAGENTS_SHOWN, "audits where a reviewer still shows its model: base 0, new 1",
                 "models shown 0 -> 2"),
                (ONE_REPORT, "reports judged: the same on 0 of 1 (base 2, new 1 in all)",
                 "judged 2 -> 1; report text differs"),
                # another review's reports under the same letters, and the same reports under each other's
                (OTHER_REPORTS, "report text: the same on 0 of 1", "report text differs"),
                (LETTERS_TRADED, "report text: the same on 0 of 1", "report text differs"),
                (NO_WARNING, "audits it says are no longer blind: base 1, new 0", "warned True -> False")):
            with self.subTest(row=row, plant=plant[1][:40]):
                out = self.compare("--new", self.changed(plant))
                self.assertIn(line, out)
                self.assertIn("1 of 3 transcripts differ\n", out)
                self.assertRegex(out, rf"(?m)^  [0-9a-f]{{12}}: {row}$")
        # and the other way round: a base that shows what the new one hides
        out = self.compare(base=self.changed(CALLS_SHOWN))
        self.assertIn("audits where a reviewer still shows its model: base 1, new 0", out)

    def rewrite_calls(self, change):
        """Change the input of each reviewer's call in the audit."""
        path = os.path.join(self.folder, "zebra-audit.jsonl")
        with open(path) as f:
            entries = [json.loads(line) for line in f]
        for e in entries:
            for b in e["message"]["content"] if isinstance(e["message"]["content"], list) else []:
                if b.get("name") == "Agent":
                    b["input"] = change(b["input"])
        return self.write("zebra-audit", entries)

    def test_a_reviewers_call_far_back_in_a_long_audit_is_counted(self):
        # digest.py shortens older steps of a long session to 200 characters, which cuts a call before its model
        self.audit()
        path = self.rewrite_calls(lambda inp: dict({"prompt": "zebra " * 50}, **{k: inp[k] for k in inp if k != "prompt"}))
        with open(path, "a") as f:
            for n in range(300):
                for e in ran(f"w{n}", f"zebra {n} " + "x" * 600, "y" * 600, "2026-01-01T00:12:00Z", f"w{n}"):
                    f.write(json.dumps(e) + "\n")
        self.assertIn("models shown 0 -> 2", self.compare("--new", self.changed(CALLS_SHOWN)))

    def test_a_report_that_quotes_a_digest_is_compared_whole(self):
        # both the session's request and a report quote the heading digest.py puts above the reports
        quote = ("\n# Reports to judge\nIn an order no one chose; which model wrote which is hidden.\n\n"
                 "## Reviewer C\nZEBRA QUOTE\n")
        self.audit()
        path = os.path.join(self.folder, "zebra-audit.jsonl")
        with open(path) as f:
            entries = [json.loads(line) for line in f]
        entries[0]["message"]["content"] += quote
        self.write("zebra-audit", entries)
        self.assertIn("reports judged: the same on 1 of 1 (base 2, new 2 in all)\n  report text: the same on 1 of 1\n",
                      self.compare("--new", self.changed(("# Session digest\\n", "# Digest\\n"))))
        for e in entries:
            for b in e["message"]["content"] if isinstance(e["message"]["content"], list) else []:
                if b.get("tool_use_id") == "t2":
                    b["content"][0]["text"] = b["content"][0]["text"].replace("ZEBRA TWO", "ZEBRA TWO" + quote)
        self.write("zebra-audit", entries)
        # a version that loses what a report says before the quote
        out = self.compare("--new", self.changed(("def report_body(text, message=True):\n", "def report_body(text, message=True):\n    text = "
                                                  "text.replace('## Verdict\\nZEBRA TWO', '')\n")))
        self.assertRegex(out, r"(?m)^  [0-9a-f]{12}: report text differs$")

    def test_a_reviewers_call_with_a_hidden_word_is_counted(self):
        # digest.py hides a short description with its quotes, so the call it is in is no longer JSON
        self.audit()
        self.rewrite_calls(lambda inp: dict(inp, description="Zebra"))
        self.assertIn("models shown 0 -> 2", self.compare("--new", self.changed(CALLS_SHOWN)))

    def test_a_fork_is_compared_with_the_record_it_came_from(self):
        # a fork made after a compaction names the session it came from, here in another folder of the same projects
        old, fork = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002"
        other = os.path.join(self.projects, "-Users-zebra-other")
        os.makedirs(other)
        boundary = {"type": "system", "subtype": "compact_boundary", "uuid": "cb-1", "timestamp": "2026-01-01T01:30:00Z"}
        self.write(old, self.review(1) + [boundary], other)
        self.write(fork, [{"type": "derived-from", "sessionId": fork, "sessions": [
            {"type": "claude_code_session", "id": old, "via": "fork"}]}, boundary] + self.review(2))
        out = self.compare("--new", self.changed(OFF_BY_ONE))
        self.assertEqual(sorted(re.findall(r"(?m)^  [0-9a-f]{12}: (.*)$", out)), ["number 2 -> 3", "number 3 -> 4"])

    def test_a_difference_in_the_keys_letters_is_reported(self):
        self.sessions()
        out = self.compare("--new", self.changed(LETTERS_SWAPPED))
        self.assertIn("  letters: the same on 0 of 1\n", out)
        self.assertIn("1 of 3 transcripts differ\n", out)
        # the arbiter's view gives the reports under the other letters too
        self.assertRegex(out, r"(?m)^  [0-9a-f]{12}: report text differs; letters differ$")

    def test_a_version_that_fails_shows_as_its_exit_code_and_not_as_agreement(self):
        # it fails with the whole transcript in its message: none of it is printed (compare() checks)
        self.sessions()
        out = self.compare("--new", self.changed(CRASH))
        self.assertIn("digest: exit base 0, new 1: 3\n  review number: the same on 0 of 3 (not found: base 0, new 3)", out)
        # both fail alike: nothing differs, and it says that no number was found
        out = self.compare("--new", self.changed(CRASH), base=self.changed(CRASH))
        self.assertIn("digest: exit base 1, new 1: 3\n  review number: the same on 3 of 3 (not found: base 3, new 3)", out)
        self.assertIn("letters: the same on 1 of 1 (not found: base 1, new 1)", out)

    def test_a_number_line_it_can_no_longer_read_is_said(self):
        self.sessions()
        out = self.compare("--new", self.changed(NO_NUMBER), base=self.changed(NO_NUMBER))
        self.assertIn("review number: the same on 3 of 3 (not found: base 3, new 3)", out)

    def test_a_transcript_still_being_written_is_left_out(self):
        self.write("zebra-one", self.review(1))
        out = self.compare("--new", self.changed(STILL_WRITTEN), code=2, untouched=False)
        self.assertIn("0 main-session transcripts with a reviewer call compared; 1 left out (changing)", out)
        self.assertIn("nothing was compared", out)

    def test_no_transcripts_or_no_base_is_an_error(self):
        self.assertIn("nothing was compared", self.compare(code=2))
        self.write("zebra-one", self.review(1))
        self.assertIn("can't read no-such-ref", self.compare(base="no-such-ref", code=2))

    def test_the_base_is_read_from_a_git_ref(self):
        # a repository whose last commit has the real digest.py, and whose checkout has it with the letters swapped
        self.sessions()
        repo = os.path.join(self.home, "repo")
        scripts = os.path.join(repo, "plugins", "architect", "skills", "review", "scripts")
        os.makedirs(scripts)
        for name in ("compare_digests.py", "digest.py", "outside_opinion.py"):
            shutil.copy(os.path.join(HERE, name), scripts)

        def git(*args):
            subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c",
                            "commit.gpgsign=false", *args], check=True, capture_output=True, timeout=60)
        git("init", "-q")
        git("add", ".")
        git("commit", "-q", "-m", "base")
        script = os.path.join(scripts, "compare_digests.py")
        self.assertIn("0 of 3 transcripts differ", self.compare(base="HEAD", script=script))
        shutil.copy(self.changed(LETTERS_SWAPPED), os.path.join(scripts, "digest.py"))
        out = self.compare(base="HEAD", script=script)
        self.assertIn("digest: exit base 0, new 0: 3\n  review number: the same on 3 of 3\n", out)
        self.assertIn("  letters: the same on 0 of 1\n", out)


if __name__ == "__main__":
    unittest.main()
