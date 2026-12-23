"""dev/live-audit.sh's guard (dev/live_audit_guard.py): the headless audit may read, and do nothing else.

The first real audit, on 19 December 2026, ran with a deny list of command prefixes. Its arbiter found that such a
list can be got around (R1.T4: `gh api ... -f` posts without -X, `git -C . push` passes a `git push` prefix) and that
it also refused reading commands a reviewer needed (R1.T3: `gh pr list`). These are the commands a review runs, and
the ways around a deny list, each with what the guard must answer.

Run: python tests/test_live_audit.py
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "dev"))
import live_audit_guard as guard  # noqa: E402

DIGEST = os.path.join(ROOT, "plugins", "architect", "skills", "review", "scripts", "digest.py")
AGENTOPS = os.path.join(ROOT, "plugins", "agentops", "skills", "ops", "scripts", "agentops.py")

# what a review runs: the session, its reviewers, and the recording of the review
READS = [
    "git log --oneline -5", "git show --stat HEAD", "git diff origin/main...HEAD --stat", "git status --short",
    "git rev-parse HEAD", "git branch --show-current", "git branch -a", "git ls-files plugins | head",
    "git log -1 --format=%cI 2>/dev/null", "git diff HEAD~1 -- plugins/architect 2>&1 | head -50",
    "cat ~/.claude/architect-header.txt 2>/dev/null", "ls -la /tmp", "wc -l plugins/architect/agents/*.md",
    "grep -n 'def main' plugins/architect/skills/review/scripts/digest.py",
    "rg -n audit plugins/architect --glob '*.md' | head -20", "head -40 README.md && tail -5 README.md",
    "gh pr view 77 --json state,isDraft", "gh pr list --state open", "gh pr checks 77", "gh pr diff 77 | head",
    "gh api repos/o/r/pulls/77", "gh api -X GET repos/o/r/commits/abc/check-runs --jq '.check_runs[].name'",
    "gh api --method=GET repos/o/r/pulls", "gh run list --limit 5",
    f"python3 {DIGEST} --out /tmp/architect-digest-123.md", f"python3 {DIGEST} --arbiter",
    f"python3 {DIGEST} --audit-key", "cd /tmp && ls", f"cd /tmp && python3 {DIGEST} --audit-key",
    "python3 plugins/architect/skills/review/scripts/digest.py --audit-key",
    f"python3 {DIGEST} --out={tempfile.gettempdir()}/d.md",
    'python3 "$ARCHITECT_AGENTOPS" event review.run --data-file /tmp/architect-review-1.json',
    'python3 "$ARCHITECT_AGENTOPS" reviews --days 1', f"python3 {AGENTOPS} event review.run --data-file /tmp/r.json",
    "find plugins -name '*.md' -newer README.md", "sort -u /tmp/x.txt", "echo done",
    "date +%s", "cat ~/.claude/architect-header.txt 2>/dev/null; date +%s", f"python3 {DIGEST} --arbiter --review 1766500001",
    f"python3 {DIGEST} --audit-key --review 1766500001",
    "grep -c fable /tmp/arbiter-digest-1.md; echo $?",
]
# ways around a deny list of prefixes, and other writes
WRITES = [
    "date -s 2026-01-01", "date 010100002026", "date -f /tmp/x +%s",
    "git push", "git -C . push origin HEAD", "git -c core.pager=cat log", "git commit -am x",
    "git checkout main", "git switch -c x", "git reset --hard", "git stash", "git branch -D main", "git branch new",
    "git tag v1", "git config user.name x", "git remote add x y", "git log --output=/tmp/x",
    "git grep -O'sh -c id' foo", "git fetch origin",
    "gh api repos/o/r/pulls -f title=x -f head=b", "gh api repos/o/r/issues/1/comments -F body=@x.md",
    "gh api -X POST repos/o/r/pulls/1/ccr/ready_for_review", "gh api --method PATCH repos/o/r/pulls/1",
    "gh api --method=DELETE repos/o/r/git/refs/heads/x", "gh api -XPOST repos/o/r/x", "gh api repos/o/r/x --input b",
    "gh pr create --draft", "gh pr ready 77", "gh pr merge 77", "gh pr comment 77 -b hi", "gh pr edit 77 --body x",
    "ls\ngit push", "ls; git push", "ls && rm -rf plugins", "ls || git push", "ls | sh", "ls & git push",
    "echo $(git push)", "echo `git push`", "cat <(git push)", "(git push)", "{ git push; }",
    "echo x > README.md", "echo x >> README.md", "cat a >| b", "ls >& out.txt", "ls &> out.txt", "ls 2> err.txt",
    "cat > /tmp/r.json <<'EOF'\n{}\nEOF", "tee README.md < /dev/null", "sed -i s/a/b/ README.md",
    "python3 -c 'import os; os.system(\"git push\")'", "python3 -m http.server", "python3 /tmp/digest.py",
    f"python3 {AGENTOPS} init --remote x", 'python3 "$ARCHITECT_AGENTOPS" hook end',
    "GIT_DIR=/x git log", "env git push", "xargs git push < list", "awk 'BEGIN{system(\"id\")}'",
    "find . -name x -delete", "find . -exec rm {} ;", "sort -o README.md README.md", "rg --pre sh x",
    "tree -o out.txt", "uniq a b", "date -s 2020-01-01", "rm -rf /tmp/x", "curl -X POST https://example.com",
    "bash -c 'git push'", "sh -c ls", "unterminated 'quote",
    # from the second real audit (R1.C4): the review's own scripts and find, writing where they shouldn't
    f"python3 {DIGEST} --out {ROOT}/README.md", f"python3 {DIGEST} --out={ROOT}/x.md", "find . -fls listing.txt",
    "cd /tmp && python3 plugins/architect/skills/review/scripts/digest.py --audit-key",
]


class Guard(unittest.TestCase):
    def setUp(self):
        os.environ["LIVE_AUDIT_REPO"] = ROOT

    def bash(self, command):
        return guard.decide({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": ROOT})

    def test_a_review_can_read(self):
        for command in READS:
            decision, reason = self.bash(command)
            self.assertEqual(decision, "allow", f"{command!r}: {reason}")

    def test_nothing_else_runs(self):
        for command in WRITES:
            decision, reason = self.bash(command)
            self.assertEqual(decision, "deny", command)
            self.assertIn("this audit may only read", reason)
            self.assertIn("The reading commands it allows: basename, cat", reason)  # so a reviewer can adapt

    def test_a_checkout_in_a_temp_folder_is_still_not_written(self):
        # dev/trial-merge.sh's worktree is under /tmp: writes into the audited checkout were allowed there, as temp files
        repo = tempfile.mkdtemp()
        os.environ["LIVE_AUDIT_REPO"] = repo
        self.assertEqual(guard.decide({"tool_name": "Write", "tool_input": {
            "file_path": os.path.join(repo, "README.md")}})[0], "deny")
        self.assertEqual(self.bash(f"python3 {DIGEST} --out {repo}/README.md")[0], "deny")
        self.assertEqual(guard.decide({"tool_name": "Write", "tool_input": {
            "file_path": repo + "-review.json"}})[0], "allow")

    def test_files_are_written_only_in_a_temp_folder(self):
        tmp = os.path.join(tempfile.gettempdir(), "architect-review-1.json")
        self.assertEqual(guard.decide({"tool_name": "Write", "tool_input": {"file_path": tmp}})[0], "allow")
        for path in (os.path.join(ROOT, "README.md"), os.path.expanduser("~/.claude/settings.json"),
                     os.path.join(tempfile.gettempdir(), "..", "etc", "x")):
            self.assertEqual(guard.decide({"tool_name": "Write", "tool_input": {"file_path": path}})[0], "deny", path)
        for tool in ("Edit", "NotebookEdit", "MultiEdit"):
            self.assertEqual(guard.decide({"tool_name": tool, "tool_input": {}})[0], "deny", tool)

    def test_other_tools_are_left_to_the_settings(self):
        for tool in ("Read", "Grep", "Glob", "Agent", "Skill"):
            self.assertEqual(guard.decide({"tool_name": tool, "tool_input": {}}), (None, None), tool)

    def test_as_a_hook(self):
        def run(stdin):
            r = subprocess.run([sys.executable, os.path.join(ROOT, "dev", "live_audit_guard.py")], input=stdin,
                               capture_output=True, text=True, env=dict(os.environ, LIVE_AUDIT_REPO=ROOT))
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout else None
        self.assertEqual(run(json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status"}})), "allow")
        self.assertEqual(run(json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push"}})), "deny")
        self.assertEqual(run(json.dumps({"tool_name": "Read", "tool_input": {}})), None)
        self.assertEqual(run("not json"), "deny")  # what it can't read, it refuses


class Report(unittest.TestCase):
    """dev/live_audit_report.py, run on a made-up audit: each agent's cost comes from its model's price row."""

    def test_each_current_model_gets_a_cost(self):
        # a million tokens of each kind: input, output, cache read, 5-minute and 1-hour cache writes
        usage = {"input_tokens": 10**6, "output_tokens": 10**6, "cache_read_input_tokens": 10**6,
                 "cache_creation": {"ephemeral_5m_input_tokens": 10**6, "ephemeral_1h_input_tokens": 10**6}}
        costs = {"claude-opus-5-6": "$37.20", "claude-sonnet-5-6": "$18.60",
                 "claude-opus-5-5": "$37.20", "claude-sonnet-5-5": "$18.60"}
        with tempfile.TemporaryDirectory() as tmp:
            run, project = os.path.join(tmp, "run"), os.path.join(tmp, "config", "projects", "p")
            subagents = os.path.join(project, "sid", "subagents")
            os.makedirs(run)
            os.makedirs(subagents)

            def write(path, *records):
                with open(path, "w", encoding="utf-8") as f:
                    f.write("".join(json.dumps(r) + "\n" for r in records))
            write(os.path.join(run, "events.jsonl"), {"type": "assistant", "uuid": "u1", "session_id": "sid"})
            write(os.path.join(project, "sid.jsonl"), {"type": "assistant", "uuid": "u1", "message": {"content": [
                {"type": "tool_use", "id": f"call-{m}", "name": "Agent",
                 "input": {"subagent_type": "architect:architect", "description": m}} for m in costs]}})
            for m in costs:
                write(os.path.join(subagents, f"agent-{m}.jsonl"),
                      {"type": "assistant", "message": {"id": "r1", "model": m, "usage": usage, "content": []}})
                write(os.path.join(subagents, f"agent-{m}.meta.json"),
                      {"toolUseId": f"call-{m}", "agentType": "architect:architect", "description": m})
            r = subprocess.run([sys.executable, os.path.join(ROOT, "dev", "live_audit_report.py"), run, ROOT],
                               capture_output=True, text=True, encoding="utf-8",
                               env=dict(os.environ, CLAUDE_CONFIG_DIR=os.path.join(tmp, "config"),
                                        PYTHONIOENCODING="utf-8"))
        for model, dollars in costs.items():
            self.assertIn(f"- architect:architect '{model}': {dollars}", r.stdout, r.stderr)


if __name__ == "__main__":
    unittest.main()
