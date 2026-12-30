#!/usr/bin/env python3
"""Tests for agentops.py, in a throwaway HOME with a local bare repo as the remote. Run: python3 test_agentops.py"""
import ast, concurrent.futures as cf, datetime as dt, glob, json, os, shutil, subprocess, sys, tempfile, textwrap, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, "agentops.py")
sys.path.insert(0, HERE)
import agentops, costs  # noqa: E402

FAKE_CLAUDE = textwrap.dedent("""\
    #!/usr/bin/env python3
    # Stands in for `claude -p`: answers with what it was asked, and fails when asked to
    import json, sys, uuid
    args = sys.argv[1:]
    prompt = args[args.index("-p") + 1]
    system = args[args.index("--append-system-prompt") + 1]
    fail = "PLEASE FAIL" in prompt
    print(json.dumps({"session_id": str(uuid.uuid4()), "result": "did: " + prompt.splitlines()[0],
                      "is_error": fail, "total_cost_usd": 0.01, "usage": {"output_tokens": 5},
                      "system_seen": system[:20]}))
    sys.exit(1 if fail else 0)
    """)


def transcript_lines(secret=True):
    msgs = [
        {"type": "user", "timestamp": "2026-11-29T10:00:00Z", "message": {"role": "user", "content": "fix the bug"}},
        {"type": "assistant", "timestamp": "2026-11-29T10:00:05Z", "message": {
            "id": "m1", "model": "claude-x", "usage": {"input_tokens": 10, "output_tokens": 100,
                                                     "cache_read_input_tokens": 1000},
            "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}},
        # a second streamed piece of the same message repeats its usage: counted once
        {"type": "assistant", "timestamp": "2026-11-29T10:00:06Z", "message": {
            "id": "m1", "model": "claude-x", "usage": {"input_tokens": 10, "output_tokens": 100,
                                                     "cache_read_input_tokens": 1000},
            "content": [{"type": "tool_use", "id": "t2", "name": "Skill", "input": {"skill": "mutation:run"}}]}},
        {"type": "user", "timestamp": "2026-11-29T10:00:07Z", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
             "content": ("token ghp_" + "a" * 36 + " mail me@example.com password=hunter2hunter2") if secret else "ok"}]}},
        {"type": "assistant", "timestamp": "2026-11-29T10:01:00Z", "message": {
            "id": "m2", "model": "claude-x", "usage": {"input_tokens": 5, "output_tokens": 50},
            "content": [{"type": "text", "text": "done"}]}},
    ]
    return "\n".join(json.dumps(m) for m in msgs) + "\n"


class AgentOps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.remote = os.path.join(self.tmp, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.remote], check=True)
        self.env = dict(os.environ, HOME=self.home, AGENTOPS_HOME=os.path.join(self.home, ".agentops"),
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        self.env.pop("AGENTOPS_REGISTRY", None)
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)
        self.env.pop("CLAUDE_CODE_REMOTE", None)  # tests choose cloud or not themselves
        r = self.ops("init", "--remote", self.remote)
        self.assertIn("pushed", r.stdout)
        self.reg = json.load(open(os.path.join(self.home, ".agentops", "config.json")))["registry"]

    def ops(self, *args, stdin=None, check=True, env=None):
        r = subprocess.run([sys.executable, TOOL, *args], env=env or self.env, input=stdin, capture_output=True,
                           text=True, cwd=self.tmp)
        if check:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def remote_files(self):
        return subprocess.run(["git", "--git-dir", self.remote, "ls-tree", "-r", "--name-only", "main"],
                              capture_output=True, text=True).stdout.split()

    def plugins_repo(self, version="0.1.0", agent_body="Be careful."):
        root = os.path.join(self.tmp, "plugins-repo")
        p = os.path.join(root, "plugins", "demo")
        os.makedirs(os.path.join(p, ".claude-plugin"), exist_ok=True)
        os.makedirs(os.path.join(p, "agents"), exist_ok=True)
        os.makedirs(os.path.join(p, "skills", "go", "scripts"), exist_ok=True)
        os.makedirs(os.path.join(p, "workflows"), exist_ok=True)
        json.dump({"name": "demo", "version": version}, open(os.path.join(p, ".claude-plugin", "plugin.json"), "w"))
        open(os.path.join(p, "agents", "helper.md"), "w").write(
            f"---\nname: helper\ndescription: helps\ntools: Read, Bash\nmodel: haiku\n---\n\n{agent_body}\n")
        open(os.path.join(p, "skills", "go", "SKILL.md"), "w").write("---\nname: go\n---\nGo.\n")
        open(os.path.join(p, "skills", "go", "scripts", "x.py"), "w").write("print(1)\n")
        json.dump({"name": "flow", "steps": []}, open(os.path.join(p, "workflows", "flow.json"), "w"))
        open(os.path.join(root, "CLAUDE.md"), "w").write("# rules\n")
        if not os.path.isdir(os.path.join(root, ".git")):
            subprocess.run(["git", "init", "-q", root], check=True)
        # what was released: committed (publish refuses uncommitted work)
        subprocess.run(["git", "-C", root, "add", "-A"], check=True, env=self.env)
        subprocess.run(["git", "-C", root, "commit", "-q", "-m", "x", "--allow-empty"], check=True, env=self.env)
        return root

    # ---------------------------------------------------------------- store and registry

    def test_init_pushes_readme_and_rules(self):
        files = self.remote_files()
        self.assertIn("README.md", files)
        self.assertIn("CLAUDE.md", files)

    def test_objects_round_trip_and_detect_corruption(self):
        f = os.path.join(self.tmp, "x.txt")
        open(f, "w").write("hello")
        d = self.ops("put", f).stdout.strip()
        self.assertEqual(self.ops("get", d).stdout, "hello")
        self.assertEqual(self.ops("put", f).stdout.strip(), d)  # same content, same object
        open(os.path.join(self.reg, "objects", d[:2], d[2:]), "w").write("tampered")
        self.assertIn("corrupt", self.ops("get", d, check=False).stderr)

    def test_publish_is_versioned_and_immutable(self):
        root = self.plugins_repo()
        out = self.ops("publish", root).stdout
        for line in ("agent    demo:helper@0.1.0", "skill    demo:go@0.1.0", "workflow demo:flow@0.1.0", "policy"):
            self.assertIn(line, out)
        self.assertIn("published: 4 unchanged", self.ops("publish", root).stdout)
        # every ref is inside the registry: names with "/" (a policy's path) never lead out of it
        import glob
        self.assertTrue(os.path.isfile(os.path.join(root, "CLAUDE.md")))
        self.assertEqual(len(glob.glob(os.path.join(self.reg, "refs", "*", "*", "*.json"))), 4)
        self.assertEqual(subprocess.run(["git", "-C", root, "status", "--porcelain", "--ignored"], capture_output=True,
                                        text=True).stdout.count("refs"), 0)
        # the same version with other content is refused: versions mean something
        self.plugins_repo(agent_body="Be reckless.")
        r = self.ops("publish", root, check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("REFUSED", r.stdout)
        self.assertIn("demo:helper@0.1.0", r.stdout)
        # bumped, it goes in beside the old one, and the two can be compared
        self.plugins_repo(version="0.2.0", agent_body="Be reckless.")
        self.ops("publish", root)
        self.assertIn("demo:helper@0.2.0", self.ops("ls", "agent").stdout)
        self.assertEqual(len(self.ops("ls", "agent", "--all").stdout.strip().splitlines()), 2)
        d = self.ops("diff", "demo:helper@0.1.0", "demo:helper@0.2.0").stdout
        self.assertIn("-Be careful.", d)
        self.assertIn("+Be reckless.", d)
        # a skill is its whole folder
        self.assertIn("print(1)", self.ops("show", "demo:go").stdout)

    def test_publish_refuses_work_in_progress(self):
        root = self.plugins_repo()
        open(os.path.join(root, "plugins", "demo", "agents", "helper.md"), "a").write("an edit not yet committed\n")
        r = self.ops("publish", root, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("uncommitted changes", r.stderr)
        self.assertFalse(os.path.isdir(os.path.join(self.reg, "refs")))
        self.assertIn("new", self.ops("publish", root, "--allow-unreleased").stdout)
        # a branch that isn't the remote's default
        plugins_remote = os.path.join(self.tmp, "plugins.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", plugins_remote], check=True)
        subprocess.run(["git", "-C", root, "remote", "add", "origin", plugins_remote], check=True)
        subprocess.run(["git", "-C", root, "add", "-A"], check=True)
        subprocess.run(["git", "-C", root, "commit", "-q", "-m", "y"], check=True, env=self.env)
        subprocess.run(["git", "-C", root, "push", "-q", "origin", "HEAD:refs/heads/main"], check=True, env=self.env)
        subprocess.run(["git", "-C", root, "fetch", "-q", "origin"], check=True)
        subprocess.run(["git", "-C", root, "checkout", "-q", "-b", "feature"], check=True)
        subprocess.run(["git", "-C", root, "commit", "-q", "--allow-empty", "-m", "z"], check=True, env=self.env)
        r = self.ops("publish", root, check=False)
        self.assertIn("HEAD is not origin/main", r.stderr)

    # ---------------------------------------------------------------- traces

    def write_session(self, sid="s-1", secret=True, sub=True):
        proj = os.path.join(self.home, ".claude", "projects", "-work")
        os.makedirs(proj, exist_ok=True)
        path = os.path.join(proj, sid + ".jsonl")
        open(path, "w").write(transcript_lines(secret))
        if sub:
            sd = os.path.join(proj, sid, "subagents")
            os.makedirs(sd, exist_ok=True)
            open(os.path.join(sd, "agent-1.jsonl"), "w").write(transcript_lines(False))
            json.dump({"agentType": "redteam:verifier", "description": "verify", "model": "claude-x"},
                      open(os.path.join(sd, "agent-1.meta.json"), "w"))
        return path

    def test_trace_counts_and_redacts(self):
        path = self.write_session()
        self.ops("trace", "--transcript", path, "--cwd", self.tmp)
        t = json.load(open(os.path.join(self.reg, "traces", "2026", "11", "s-1.json")))
        self.assertEqual(t["tokens"]["output"], 150)  # m1 once (100) + m2 (50)
        self.assertEqual(t["tools"], {"Bash": 1, "Skill": 1})
        self.assertEqual(t["skills"], ["mutation:run"])
        self.assertEqual(t["tool_errors"], 1)
        self.assertEqual(t["wall_s"], 60.0)
        self.assertEqual(t["subagents"][0]["agent_type"], "redteam:verifier")
        self.assertGreaterEqual(t["redactions"], 3)
        digest = self.ops("get", t["digest"]).stdout
        for secret in ("ghp_aaaa", "me@example.com", "hunter2"):
            self.assertNotIn(secret, digest)
        self.assertIn("[REDACTED github token]", digest)

    def test_hook_end_traces_and_pushes_without_failing_the_session(self):
        path = self.write_session("s-2")
        self.ops("hook", "end", stdin=json.dumps({"session_id": "s-2", "transcript_path": path, "cwd": self.tmp}))
        self.assertIn("traces/2026/11/s-2.json", self.remote_files())
        # bad input never fails the session
        self.ops("hook", "stop", stdin="not json")
        self.ops("hook", "end", stdin=json.dumps({"session_id": "nope", "transcript_path": "/nowhere"}))

    def test_a_cloud_session_pushes_its_trace_every_turn(self):
        def commits():
            return int(subprocess.run(["git", "--git-dir", self.remote, "rev-list", "--count", "main"],
                                      capture_output=True, text=True).stdout)
        path = self.write_session("c-1", sub=False)
        stop = json.dumps({"session_id": "c-1", "transcript_path": path, "cwd": self.tmp})
        self.ops("hook", "stop", stdin=stop)  # the first turn pushes (no push yet)
        local, before = dict(self.env), commits()
        with open(path, "a") as f:
            f.write(json.dumps({"type": "user", "timestamp": "2026-11-29T10:05:00Z",
                                "message": {"role": "user", "content": "next turn"}}) + "\n")
        self.ops("hook", "stop", stdin=stop, env=local)
        self.assertEqual(commits(), before)  # on a computer: the last push is recent, so this turn waits
        cloud = dict(self.env, CLAUDE_CODE_REMOTE="true")
        self.ops("hook", "stop", stdin=stop, env=cloud)
        self.assertEqual(commits(), before + 1)  # in the cloud: every turn
        self.assertEqual(subprocess.run(["git", "-C", self.reg, "status", "--porcelain"], capture_output=True,
                                        text=True).stdout, "")

    def test_a_cloud_session_leaves_its_working_checkout_alone(self):
        # The cloud environment's Stop check flags any change in the session's working checkout. When the config
        # names a checkout of the registry (the session works in it), a cloud session writes to a clone of its own
        checkout = os.path.join(self.tmp, "checkout")
        subprocess.run(["git", "clone", "-q", self.remote, checkout], check=True)
        cfg = os.path.join(self.home, ".agentops", "config.json")
        json.dump(dict(json.load(open(cfg)), registry=checkout), open(cfg, "w"))
        subprocess.run(["rm", "-rf", self.reg])  # the init's clone; the cloud session must make its own
        head = subprocess.run(["git", "-C", checkout, "rev-parse", "HEAD"], capture_output=True, text=True).stdout
        path = self.write_session("c-2", sub=False)
        cloud = dict(self.env, CLAUDE_CODE_REMOTE="true")
        self.ops("hook", "stop", stdin=json.dumps({"session_id": "c-2", "transcript_path": path, "cwd": self.tmp}),
                 env=cloud)
        # nothing written or committed in the checkout, not even for the moment before a push: the old code
        # committed the trace there and pushed it a few seconds later, and the Stop check saw that commit
        status = subprocess.run(["git", "-C", checkout, "status", "--porcelain"], capture_output=True, text=True)
        self.assertEqual(status.stdout, "")
        self.assertEqual(subprocess.run(["git", "-C", checkout, "rev-parse", "HEAD"], capture_output=True,
                                        text=True).stdout, head)
        self.assertTrue(any("c-2" in f for f in self.remote_files()))  # the trace still reached the remote
        # on a computer, the configured registry is used as it is
        self.ops("event", "x.local", "--set", "n=1")
        self.assertTrue(glob.glob(os.path.join(checkout, "events", "*", "*", "*.json")))

    def test_effort_shows_what_each_reply_ran_on(self):
        path = self.write_session("e-1")
        with open(path, "a") as f:
            for _ in range(2):
                f.write(json.dumps({"type": "assistant", "timestamp": "2026-11-29T10:02:00Z", "effort": "medium",
                                    "perTurnEffort": "medium", "message": {"model": "claude-opus-5-5",
                                                                          "content": "x"}}) + "\n")
        out = self.ops("effort", "--transcript", path).stdout
        self.assertIn("claude-opus-5-5  effort medium  per-turn medium  (2 replies)", out)
        self.assertIn("claude-x  effort ?  per-turn ?", out)  # older transcripts don't record effort
        self.assertIn("subagent redteam:verifier: verify", out)

    def cloud_checkout(self, url=None):
        """A checkout of the registry, as a cloud session has it, named in the config; the init's clone removed."""
        checkout = os.path.join(self.tmp, "checkout")
        subprocess.run(["git", "clone", "-q", self.remote, checkout], check=True)
        if url:
            subprocess.run(["git", "-C", checkout, "remote", "set-url", "origin", url], check=True)
        cfg = os.path.join(self.home, ".agentops", "config.json")
        json.dump(dict(json.load(open(cfg)), registry=checkout), open(cfg, "w"))
        subprocess.run(["rm", "-rf", self.reg])
        return checkout

    def test_a_failed_private_clone_is_logged_and_leaves_nothing_behind(self):
        # A clone that fails (or is cut off) must not leave a half-made registry for the next hook to use
        checkout = self.cloud_checkout(url=os.path.join(self.tmp, "no-such-remote.git"))
        path = self.write_session("c-3", sub=False)
        cloud = dict(self.env, CLAUDE_CODE_REMOTE="true")
        self.ops("hook", "stop", stdin=json.dumps({"session_id": "c-3", "transcript_path": path, "cwd": self.tmp}),
                 env=cloud)
        agentops_home = os.path.join(self.home, ".agentops")
        self.assertFalse(os.path.exists(os.path.join(agentops_home, "registry")))
        self.assertEqual(glob.glob(os.path.join(agentops_home, "registry.tmp-*")), [])
        log = open(os.path.join(agentops_home, "hook.log")).read()
        self.assertIn("private clone failed", log)
        self.assertIn(checkout, log)

    def test_a_partial_clone_left_by_a_killed_hook_is_cleared(self):
        self.cloud_checkout()
        stale = os.path.join(self.home, ".agentops", "registry.tmp-1")
        os.makedirs(os.path.join(stale, ".git"))
        os.utime(stale, (time.time() - 3600, time.time() - 3600))
        path = self.write_session("c-4", sub=False)
        cloud = dict(self.env, CLAUDE_CODE_REMOTE="true")
        self.ops("hook", "stop", stdin=json.dumps({"session_id": "c-4", "transcript_path": path, "cwd": self.tmp}),
                 env=cloud)
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.isdir(os.path.join(self.home, ".agentops", "registry", ".git")))
        self.assertTrue(any("c-4" in f for f in self.remote_files()))

    def test_doctor_in_a_cloud_session_checks_the_clone_it_uses(self):
        checkout = self.cloud_checkout()
        path = self.write_session("c-5", sub=False)
        cloud = dict(self.env, CLAUDE_CODE_REMOTE="true", CLAUDE_CODE_SESSION_ID="c-5")
        self.ops("hook", "stop", stdin=json.dumps({"session_id": "c-5", "transcript_path": path, "cwd": self.tmp}),
                 env=cloud)
        out = self.ops("doctor", env=cloud, check=False).stdout
        self.assertIn("registry clone: " + os.path.join(self.home, ".agentops", "registry"), out)
        self.assertIn(f"cloud session: agentops works in its own clone; {checkout} is left as it was", out)
        self.assertIn("registry on main, the remote's default branch", out)
        self.assertIn("ok  registry clone: 0 unpushed commits, 0 changes not yet committed", out)
        self.assertIn("this session ran on: claude-x at ? effort", out)

    def test_doctor_flags_a_registry_on_another_branch(self):
        # traces committed on a branch other than the remote's default are pushed where nothing reads them
        subprocess.run(["git", "-C", self.reg, "checkout", "-q", "-b", "claude/side"], check=True)
        out = self.ops("doctor", check=False).stdout
        self.assertIn("NO  registry on claude/side, not the remote's default branch main", out)

    def test_reviews_with_none_recorded_says_so(self):
        self.assertIn("No architect reviews recorded in the last 7 days", self.ops("reviews", "--days", "7").stdout)

    def test_reviews_join_findings_with_later_follow_ups(self):
        # Review 1 in a session; review 2 in the same session says what became of review 1's findings
        env = dict(self.env, CLAUDE_CODE_SESSION_ID="rv-1")
        # the first review has no follow-ups to record, and the second no focus: both may be left out
        r1 = {"architect": "0.1.12", "mode": "deep", "focus": "the plan", "reviewer": {"model": "m", "effort": "high"},
              "findings": [
                  {"id": "R1.C1", "kind": "correction", "severity": "critical", "confidence": "checked",
                   "claim": "no GPU test planned", "verdict": "adopt"},
                  {"id": "R1.S1", "kind": "speedup", "severity": "minor", "confidence": "checked",
                   "claim": "run one test first", "verdict": "adopt"},
                  {"id": "R1.Q1", "kind": "question", "severity": "important", "confidence": "checked",
                   "claim": "branch from dev?", "verdict": "needs-your-call"}]}
        path = os.path.join(self.tmp, "r1.json")
        json.dump(r1, open(path, "w"))
        self.ops("event", "review.run", "--data-file", path, env=env)
        r2 = {"architect": "0.1.12", "mode": "standard", "reviewer": {"model": "m", "effort": "high"}, "findings": [],
              "followup": [{"finding": "R1.C1", "status": "done"}, {"finding": "R1.S1", "status": "not done"},
                           {"finding": "R1.Q1", "status": "answered"}]}
        self.ops("event", "review.run", "--data", json.dumps(r2), env=env)
        out = json.loads(self.ops("reviews", "--json").stdout)
        self.assertEqual(out["summary"]["reviews"], 2)
        self.assertEqual(out["summary"]["follow_through"], 0.5)  # 1 done, 1 not done
        self.assertEqual(out["summary"]["questions_answered"], 1.0)
        self.assertEqual([f["claim"] for f in out["summary"]["not_followed"]], ["run one test first"])
        first = out["reviews"][0]
        self.assertIsNone(first["trace"])  # this session wasn't traced
        path_t = self.write_session("rv-1", sub=False)
        self.ops("hook", "end", stdin=json.dumps({"session_id": "rv-1", "transcript_path": path_t, "cwd": self.tmp}))
        traced = json.loads(self.ops("reviews", "--json").stdout)["reviews"][0]["trace"]
        self.assertTrue(traced["digest"])  # a retro can read the session with `agentops get`
        self.assertIn("fix the bug", self.ops("get", traced["digest"]).stdout)
        self.assertEqual({f["id"]: f["outcome"] for f in first["findings"]},
                         {"R1.C1": "done", "R1.S1": "not done", "R1.Q1": "answered"})
        text = self.ops("reviews").stdout
        self.assertIn("Follow-through: 50% of 2 adopted findings", text)
        self.assertIn("R1.C1 [critical, checked] adopt → done: no GPU test planned", text)
        self.assertIn("Architect reviews: 2, 3 findings", self.ops("metrics").stdout)

    def record_review(self, env, findings, followup=(), **data):
        """Record a review.run the way the architect skill does: every documented field, through a data file."""
        data = dict({"architect": "0.1.15", "mode": "quick", "focus": "the plan",
                     "reviewer": {"model": "model-a", "effort": "medium"}, "findings": findings,
                     "followup": [{"finding": i, "status": s} for i, s in followup]}, **data)
        path = os.path.join(self.tmp, f"review-{len(os.listdir(self.tmp))}.json")
        with open(path, "w") as f:
            json.dump(data, f)
        self.ops("event", "review.run", "--data-file", path, env=env)

    def write_review(self, session, data, days_ago):
        """A review.run event file dated in the past (`agentops event` always stamps the present)."""
        t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)
        eid = t.strftime("%Y%m%dT%H%M%S%f") + "-" + session
        path = os.path.join(self.reg, "events", t.strftime("%Y"), t.strftime("%m"), eid + ".json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"id": eid, "type": "review.run", "at": t.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "session": session,
                       "run": None, "data": data}, f)

    @staticmethod
    def finding(fid, verdict, claim):
        return {"id": fid, "kind": "correction", "severity": "important", "confidence": "checked", "claim": claim,
                "verdict": verdict}

    def test_reviews_take_the_newest_later_status_and_rate_only_what_was_checked(self):
        env = dict(self.env, CLAUDE_CODE_SESSION_ID="rv-3")
        f = self.finding
        self.record_review(env, [f("R1.C1", "adopt", "add a resume test"), f("R1.S1", "adopt", "cache the build"),
                                 f("R1.S2", "adopt", "batch the uploads"), f("R1.T1", "adopt", "pin the parser"),
                                 f("R1.U1", "decline", "split the module"), f("R1.Q1", "needs-your-call", "keep the flag?"),
                                 f("R1.Q2", "needs-your-call", "ship on Friday?")])
        self.record_review(env, [], [("R1.C1", "still open"), ("R1.S1", "not followed"), ("R1.U1", "not done"),
                                     ("R1.Q1", "still open")])
        self.record_review(env, [], [("R1.C1", "done"), ("R1.S2", "moot"), ("R1.Q1", "answered")])
        out = json.loads(self.ops("reviews", "--json").stdout)
        # the newest status wins: "still open" in review 2 became "done" and "answered" in review 3
        self.assertEqual({x["id"]: x["outcome"] for x in out["reviews"][0]["findings"]},
                         {"R1.C1": "done", "R1.S1": "not followed", "R1.S2": "moot", "R1.T1": None,
                          "R1.U1": "not done", "R1.Q1": "answered", "R1.Q2": None})
        s = out["summary"]
        self.assertEqual(s["follow_through"], 0.5)  # done 1, not followed 1; moot is neither
        self.assertEqual((s["adopted_followed_up"], s["adopted_unknown"]), (3, 1))
        self.assertEqual(s["questions_answered"], 1.0)  # the question no later review checked isn't counted
        # a declined finding left undone isn't a missed one
        self.assertEqual([x["claim"] for x in s["not_followed"]], ["cache the build"])

    def test_a_review_marked_as_a_test_is_left_out(self):
        env = dict(self.env, CLAUDE_CODE_SESSION_ID="rv-x")
        data = {"architect": "0.1.15", "mode": "quick", "reviewer": {"model": "m", "effort": "medium"},
                "findings": [{"id": "R1.C1", "kind": "correction", "severity": "minor", "confidence": "checked",
                              "claim": "c", "verdict": "adopt"}]}
        test_id = self.ops("event", "review.run", "--data", json.dumps(data), env=env).stdout.strip()
        self.ops("event", "review.run", "--data", json.dumps(data), env=env)
        self.assertEqual(json.loads(self.ops("reviews", "--json").stdout)["summary"]["reviews"], 2)
        r = self.ops("event", "review.exclude", "--data", json.dumps({"review": test_id}), check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Missing: reason", r.stderr)
        self.ops("event", "review.exclude", "--data", json.dumps({"review": test_id, "reason": "a test"}))
        out = json.loads(self.ops("reviews", "--json").stdout)
        self.assertEqual(out["summary"]["reviews"], 1)
        self.assertNotIn(test_id, [x["id"] for x in out["reviews"]])

    def test_reviews_keep_a_follow_up_saved_before_the_review_it_answers(self):
        # 22 December: review 1's record was held to the turn's end, so review 2's follow-up was saved first and
        # `agentops reviews` showed R1.T1 as never looked at
        env = dict(self.env, CLAUDE_CODE_SESSION_ID="rv-held")
        self.record_review(env, [], [("R1.T1", "still open")])
        self.record_review(env, [self.finding("R1.T1", "adopt", "atomic replace drops hard links")])
        out = json.loads(self.ops("reviews", "--json").stdout)["reviews"]
        self.assertEqual([[x["outcome"] for x in r["findings"]] for r in out], [["still open"], []])

    def test_reviews_follow_up_only_earlier_reviews_of_a_known_session(self):
        env = dict(self.env, CLAUDE_CODE_SESSION_ID="rv-4")
        f = self.finding
        # an older architect numbered findings without the review's number: both reviews have a C1
        self.record_review(env, [f("C1", "adopt", "check the disk first")])
        self.record_review(env, [f("C1", "adopt", "retry the upload")], [("C1", "not done")])
        out = json.loads(self.ops("reviews", "--json").stdout)
        self.assertEqual([[x["outcome"] for x in r["findings"]] for r in out["reviews"]], [["not done"], [None]])
        self.assertIn("Follow-through: 0% of 1 adopted findings", self.ops("reviews").stdout)
        # reviews recorded outside a session can't be tied to each other: each stands alone
        self.record_review(self.env, [f("R1.C1", "adopt", "log the retries")])
        self.record_review(self.env, [], [("R1.C1", "done")])
        loose = [r for r in json.loads(self.ops("reviews", "--json").stdout)["reviews"] if r["session"] != "rv-4"]
        self.assertEqual([r["session"] for r in loose], [r["id"] for r in loose])
        self.assertEqual(loose[0]["findings"][0]["outcome"], None)

    def test_reviews_days_keeps_the_reviews_inside_the_window(self):
        self.write_review("rv-old", {"architect": "0.1.15", "mode": "deep", "findings": []}, days_ago=10)
        # an older record without a mode counts as a standard review
        self.write_review("rv-new", {"architect": "0.1.9", "findings": []}, days_ago=2)
        week = json.loads(self.ops("reviews", "--days", "7", "--json").stdout)
        self.assertEqual([(r["session"], r["mode"]) for r in week["reviews"]], [("rv-new", "standard")])
        self.assertEqual(len(json.loads(self.ops("reviews", "--json").stdout)["reviews"]), 2)
        self.assertEqual(json.loads(self.ops("metrics", "--days", "7", "--json").stdout)["reviews"]["reviews"], 1)

    def test_event_data_file_must_hold_an_object(self):
        path = os.path.join(self.tmp, "bad.json")
        json.dump(["not", "an", "object"], open(path, "w"))
        r = self.ops("event", "x.y", "--data-file", path, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("JSON object", r.stderr)

    def events(self):
        return glob.glob(os.path.join(self.reg, "events", "*", "*", "*.json"))

    def test_event_refuses_a_red_team_finding_without_its_fields(self):
        # what a red-team run recorded once: the area alone, so metrics counted findings with no verdict
        r = self.ops("event", "redteam.finding", "--set", "area=the parser", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("redteam.finding not recorded. Missing: id, lens, severity, verdict.", r.stderr)
        self.assertIn('"verdict": "confirmed|rejected|duplicate|needs-human"', r.stderr)  # the documented shape
        r = self.ops("event", "redteam.finding", "--set", "id=inputs-1", "lens=inputs", "severity=S1", "verdict=Confirmed",
                     "area=", check=False)
        self.assertIn('Missing: area. Wrong: verdict is "Confirmed", not one of confirmed, rejected, duplicate, '
                      'needs-human.', r.stderr)
        self.assertEqual(self.events(), [])
        # as the redteam skill records it: passes; other types stay free-form
        self.ops("event", "redteam.finding", "--set", "id=inputs-1", "lens=inputs", "severity=S1", "verdict=confirmed",
                 "area=the parser")
        self.ops("event", "x.y", "--set", "n=1")
        self.assertEqual(len(self.events()), 2)

    def test_event_keeps_every_set(self):
        # `--set a=1 --set b=2` recorded only b, without a word, for every event type that has no required fields
        self.ops("event", "mutation.run", "--set", "target=a.py", "score=0.9", "--set", "caught=9", "--set", "scored=10")
        with open(self.events()[0]) as f:
            data = json.load(f)["data"]
        self.assertEqual(data, {"target": "a.py", "score": 0.9, "caught": 9, "scored": 10})

    def test_event_refuses_a_review_with_missing_or_wrong_fields_and_names_where(self):
        f = self.finding
        bad = {"architect": "0.1.15", "mode": 2, "reviewer": {"model": "model-a"},
               "findings": [f("R1.C1", "adopt", "pin the parser"), dict(f("R1.Q1", "needs your call", "keep it?"), claim=None),
                            "R1.S1"],
               "followup": [{"finding": "R0.C1", "status": "finished"}], "second_opinion": ["R1.C1"]}
        r = self.ops("event", "review.run", "--data", json.dumps(bad), check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Missing: reviewer.effort, findings[1].claim.", r.stderr)
        for wrong in ("mode is a number, should be a string", "second_opinion is a list, should be an object",
                      'findings[1].verdict is "needs your call", not one of adopt, decline, needs-your-call',
                      "findings[2] is a string, should be an object",
                      'followup[0].status is "finished", not one of done, not done, not followed, answered, '
                      'still open, moot'):
            self.assertIn(wrong, r.stderr)
        self.assertIn("Fix the data and record it again", r.stderr)
        r = self.ops("event", "review.run", "--set", "architect=0.1.15", check=False)
        self.assertIn("Missing: mode, reviewer, findings.", r.stderr)
        self.assertEqual(self.events(), [])
        # as the architect skill records it, with an empty first review and a deep one's second opinion
        self.record_review(self.env, [])
        self.record_review(self.env, [f("R1.C1", "adopt", "pin the parser")], mode="deep",
                           second_opinion={"model": "model-b", "agreed": ["R1.C1"], "added": 0})
        self.assertEqual(len(self.events()), 2)

    def test_event_checks_an_audits_grades(self):
        f, grade = self.finding, {"reviewer": "A", "model": "opus", "effort": "high", "findings": 4, "upheld": 2,
                                  "overturned": 0, "unique_upheld": 1}
        bad = {"architect": "0.1.26", "mode": "audit", "reviewer": {"model": "fable", "effort": "xhigh"},
               "findings": [f("R1.C1", "adopt", "pin the parser")],
               "grades": [dict(grade, upheld="2"), {k: v for k, v in grade.items() if k != "overturned"}]}
        r = self.ops("event", "review.run", "--data", json.dumps(bad), check=False)
        self.assertIn("Missing: grades[1].overturned.", r.stderr)
        self.assertIn("grades[0].upheld is a string, should be a number", r.stderr)
        self.assertIn('"grades": [{"reviewer": "A", "model", "effort", "findings": n', r.stderr)  # the documented shape
        self.assertEqual(self.events(), [])
        # counts that can't add up (the real audit's R1.T6): more upheld and overturned than findings, more unique
        # and upheld than upheld, a count below 0
        bad["grades"] = [dict(grade, upheld=4, overturned=1), dict(grade, unique_upheld=3), dict(grade, findings=-1)]
        r = self.ops("event", "review.run", "--data", json.dumps(bad), check=False)
        self.assertIn("grades[0] has upheld (4) + overturned (1) over its findings (4)", r.stderr)
        self.assertIn("grades[1] has unique_upheld (3) over upheld (2)", r.stderr)
        self.assertIn("grades[2] has a count below 0", r.stderr)
        self.assertEqual(self.events(), [])
        # as the architect skill records an audit: the arbiter as reviewer, one grade per reviewer, a 0 is a count
        self.record_review(self.env, [f("R1.C1", "adopt", "pin the parser")], mode="audit",
                           reviewer={"model": "fable", "effort": "xhigh"},
                           grades=[grade, dict(grade, reviewer="B", model="fable", upheld=0, unique_upheld=0)])
        self.assertEqual(len(self.events()), 1)

    def test_reviews_say_how_each_reviewer_model_held_up_in_audits(self):
        # the point of the grades: whether deep's second reviewer finds enough on its own to be worth its cost
        f = self.finding
        for k, (opus, fable) in enumerate([((4, 3, 1, 2), (5, 4, 0, 1)), ((2, 1, 1, 0), (3, 3, 0, 2))]):
            env = dict(self.env, CLAUDE_CODE_SESSION_ID=f"au-{k}")
            self.record_review(env, [f("R1.C1", "adopt", "pin the parser")], mode="audit",
                               reviewer={"model": "fable", "effort": "xhigh"},
                               grades=[dict(zip(("model", "effort", "findings", "upheld", "overturned", "unique_upheld"),
                                                (m, "high") + n)) for m, n in (("opus", opus), ("fable", fable))])
        self.record_review(dict(self.env, CLAUDE_CODE_SESSION_ID="plain"), [], mode="standard")  # no grades
        out = json.loads(self.ops("reviews", "--json").stdout)
        self.assertEqual(out["summary"]["reviewer_grades"], {
            "opus at high": {"audits": 2, "findings": 6, "upheld": 4, "overturned": 2, "unique_upheld": 2,
                             "upheld_rate": 0.67, "overturned_rate": 0.33, "unique_upheld_per_audit": 1.0},
            "fable at high": {"audits": 2, "findings": 8, "upheld": 7, "overturned": 0, "unique_upheld": 3,
                              "upheld_rate": 0.88, "overturned_rate": 0.0, "unique_upheld_per_audit": 1.5}})
        self.assertEqual(out["reviews"][0]["grades"][0]["model"], "opus")
        text = self.ops("reviews").stdout
        self.assertIn("Reviewers graded in audits: fable at high: 2 audit(s), 8 findings, 88% upheld, 0% overturned, "
                      "1.5 unique and upheld per audit; opus at high:", text)
        self.assertIn("- Reviewer ?, opus at high: 3 of 4 upheld, 1 overturned, 2 unique and upheld", text)

    def test_an_outside_opinion_is_graded_by_its_name(self):
        # where the machine runs an outside opinion, an audit grades it as a third reviewer: its name as the model,
        # "outside" as the effort, so a retro can say whether a local open-weight model is worth its time
        f, g = self.finding, {"findings": 4, "upheld": 2, "overturned": 1, "unique_upheld": 1}
        self.record_review(self.env, [f("R1.C1", "adopt", "pin the parser")], mode="audit",
                           reviewer={"model": "fable", "effort": "xhigh"},
                           grades=[dict(g, reviewer="A", model="fable", effort="high"),
                                   dict(g, reviewer="B", model="opus", effort="high"),
                                   dict(g, reviewer="C", model="gpt-oss:120b", effort="outside")])
        out = json.loads(self.ops("reviews", "--json").stdout)
        self.assertEqual(sorted(out["summary"]["reviewer_grades"]),
                         ["fable at high", "gpt-oss:120b (outside opinion)", "opus at high"])
        self.assertIn("- Reviewer C, gpt-oss:120b, the outside opinion: 2 of 4 upheld", self.ops("reviews").stdout)

    def test_hook_with_no_registry_does_nothing(self):
        env = dict(self.env, AGENTOPS_HOME=os.path.join(self.tmp, "empty"))
        self.ops("hook", "end", stdin="{}", env=env)

    def test_two_clones_sync_without_conflict(self):
        # another machine (or cloud session) pushing at the same time: each trace is a file of its own
        other = os.path.join(self.tmp, "other")
        subprocess.run(["git", "clone", "-q", self.remote, other], check=True)
        env2 = dict(self.env, AGENTOPS_REGISTRY=other)
        self.ops("event", "x.one", "--set", "n=1", env=env2)
        self.assertIn("pushed", self.ops("sync", env=env2).stdout)
        self.ops("event", "x.two", "--set", "n=2")
        self.assertIn("pushed", self.ops("sync").stdout)
        self.assertEqual(len([f for f in self.remote_files() if f.startswith("events/")]), 2)

    def test_a_registry_cloned_while_empty_still_rebases_before_it_pushes(self):
        # The first machine clones the registry before anything is in it (no fetch refspec then); another machine
        # pushes; the first one's sync must still see that and rebase, not push blind and be refused
        empty_remote = os.path.join(self.tmp, "empty.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", empty_remote], check=True)
        first = os.path.join(self.tmp, "first")
        subprocess.run(["git", "clone", "-q", empty_remote, first], check=True, capture_output=True)
        subprocess.run(["git", "-C", first, "config", "--unset-all", "remote.origin.fetch"], capture_output=True)
        env1 = dict(self.env, AGENTOPS_REGISTRY=first)
        self.ops("event", "a.one", env=env1)
        self.assertIn("pushed", self.ops("sync", env=env1).stdout)
        second = os.path.join(self.tmp, "second")
        subprocess.run(["git", "clone", "-q", empty_remote, second], check=True)
        env2 = dict(self.env, AGENTOPS_REGISTRY=second)
        self.ops("event", "b.two", env=env2)
        self.assertIn("pushed", self.ops("sync", env=env2).stdout)
        self.ops("event", "a.three", env=env1)
        self.assertIn("pushed", self.ops("sync", env=env1).stdout)
        files = subprocess.run(["git", "--git-dir", empty_remote, "ls-tree", "-r", "--name-only", "main"],
                               capture_output=True, text=True).stdout.split()
        self.assertEqual(len([f for f in files if f.startswith("events/")]), 3)

    def test_trace_counts_what_was_typed_mid_turn_and_not_notifications(self):
        path = self.write_session("s-4", sub=False)
        with open(path, "a") as f:
            f.write(json.dumps({"type": "attachment", "timestamp": "2026-11-29T10:00:30Z", "attachment": {
                "type": "queued_command", "prompt": "ALSO A RED TEAM", "origin": {"kind": "human"}}}) + "\n")
            f.write(json.dumps({"type": "user", "timestamp": "2026-11-29T10:00:40Z", "message": {
                "role": "user", "content": "<task-notification>agent done</task-notification>"}}) + "\n")
        self.ops("trace", "--transcript", path, "--cwd", self.tmp)
        t = json.load(open(os.path.join(self.reg, "traces", "2026", "11", "s-4.json")))
        self.assertEqual(t["user_turns"], 2)  # "fix the bug", and the one typed mid-turn; not the notification
        digest = self.ops("get", t["digest"]).stdout
        self.assertIn("USER (sent while a turn ran): ALSO A RED TEAM", digest)
        self.assertIn("EVENT: <task-notification>agent done", digest)

    def test_a_subagents_time_starts_at_its_brief(self):
        # the app puts the user's earlier messages before a subagent's brief, with the times they were first sent at:
        # one that ran a minute, handed a message from 12 minutes earlier, ran a minute, not 13
        def queued(text, at, side):
            return json.dumps({"type": "attachment", "isSidechain": side, "timestamp": at, "attachment": {
                "type": "queued_command", "prompt": text, "origin": {"kind": "unclassified"}}}) + "\n"
        path = self.write_session("s-6")
        sub = os.path.join(path[:-len(".jsonl")], "subagents", "agent-1.jsonl")
        own = open(sub).read()
        open(sub, "w").write(queued("AN EARLIER REQUEST", "2026-11-29T09:48:00Z", True) +
                             queued("A LATER ONE", "2026-11-29T09:57:00Z", True) + own)
        self.ops("trace", "--transcript", path, "--cwd", self.tmp)
        tpath = os.path.join(self.reg, "traces", "2026", "11", "s-6.json")
        t = json.load(open(tpath))
        self.assertEqual(t["subagents"][0]["wall_s"], 60.0)
        # one sent while it ran counts, and so does one that opens the session's own record
        open(sub, "a").write(queued("SENT WHILE IT RAN", "2026-11-29T10:01:30Z", True))
        main = open(path).read()
        open(path, "w").write(queued("SENT FIRST", "2026-11-29T09:59:00Z", False) + main)
        self.ops("trace", "--transcript", path, "--cwd", self.tmp)
        t = json.load(open(tpath))
        self.assertEqual((t["subagents"][0]["wall_s"], t["wall_s"]), (90.0, 120.0))

    def test_a_refreshed_trace_drops_its_old_digest_object(self):
        path = self.write_session("s-5", sub=False)
        self.ops("trace", "--transcript", path, "--cwd", self.tmp)
        tpath = os.path.join(self.reg, "traces", "2026", "11", "s-5.json")
        first = json.load(open(tpath))["digest"]
        with open(path, "a") as f:
            f.write(json.dumps({"type": "user", "timestamp": "2026-11-29T10:02:00Z",
                                "message": {"role": "user", "content": "one more thing"}}) + "\n")
        self.ops("trace", "--transcript", path, "--cwd", self.tmp)
        second = json.load(open(tpath))["digest"]
        self.assertNotEqual(first, second)
        self.assertFalse(os.path.exists(os.path.join(self.reg, "objects", first[:2], first[2:])))
        self.assertTrue(os.path.exists(os.path.join(self.reg, "objects", second[:2], second[2:])))

    def test_session_start_says_when_nothing_is_traced(self):
        env = dict(self.env, AGENTOPS_HOME=os.path.join(self.tmp, "empty"))
        self.assertIn("this session is not traced", self.ops("hook", "start", stdin="{}", env=env).stdout)
        self.assertEqual(self.ops("hook", "start", stdin="{}").stdout, "")  # set up: nothing to say

    # ---------------------------------------------------------------- in-lab steps

    def test_stop_reminds_once_when_a_wrap_up_has_no_lab_section(self):
        def stop(msg, sid="lab-1", **extra):
            return self.ops("hook", "stop", stdin=json.dumps(dict(
                {"session_id": sid, "last_assistant_message": msg}, **extra))).stdout
        self.assertEqual(stop("Fixed the parser; running the tests next."), "")  # not a wrap-up
        self.assertEqual(stop("All PRs are merged. In the lab:\n- plug in the camera cable."), "")
        self.assertEqual(stop("Nothing left on my side.", stop_hook_active=True), "")  # already continuing
        r = json.loads(stop("All 3 PRs merged; nothing left on my side."))
        self.assertEqual(r["decision"], "block")
        self.assertIn("`In the lab:`", r["reason"])
        self.assertNotIn("In the lab: none.", r["reason"])  # nothing open: nothing to write
        self.assertIn("add nothing", r["reason"])
        self.assertLess(len(r["reason"]), 400)  # a short nudge; the rule itself came at session start
        self.assertEqual(stop("All 3 PRs merged; nothing left on my side."), "")  # once per session
        self.assertIn("block", stop("Archiving this session now.", sid="lab-2"))  # another session: its own once

    def test_wrap_up_means_this_session_ending_not_any_mention_of_archive(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("agentops_mod", TOOL)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for msg in ("Everything is merged, so this session can be archived whenever you like.",
                    "Archiving this session now.", "I'll archive the session once CI is green.",
                    "It's safe to archive.", "Nothing left on my side.", "All 3 PRs merged.",
                    "That's everything for today.", "Work is done."):
            self.assertTrue(mod.WRAP_UP.search(msg), msg)
        for msg in ("I kept it in agentops because its end-of-turn and archive reminders depend on the rule.",
                    "The hook holds the first archive_session call.", "Read the archived session's events.",
                    "Archive the check sessions from the sidebar whenever you like.",
                    "CI is still running; I'll report when it finishes."):
            self.assertFalse(mod.WRAP_UP.search(msg), msg)

    def test_stop_reminder_needs_no_registry(self):
        env = dict(self.env, AGENTOPS_HOME=os.path.join(self.tmp, "empty"))
        r = self.ops("hook", "stop", env=env, stdin=json.dumps(
            {"session_id": "lab-3", "last_assistant_message": "Work is done; archiving the session."}))
        self.assertEqual(json.loads(r.stdout)["decision"], "block")

    def test_archive_of_own_session_is_held_once_until_the_lab_section_is_written(self):
        env = dict(self.env, CLAUDE_CODE_REMOTE_SESSION_ID="cse_ABC")
        path = os.path.join(self.tmp, "t.jsonl")
        open(path, "w").write(transcript_lines(secret=False))

        def archive(target, sid="arch-1", e=env):
            return self.ops("hook", "archive", env=e, stdin=json.dumps({
                "session_id": sid, "transcript_path": path, "tool_name": "mcp__claude-code-remote__archive_session",
                "tool_input": {"session_id": target}})).stdout
        self.assertEqual(archive("session_OTHER"), "")  # archiving another session: not this rule
        self.assertEqual(archive("session_ABC", e=self.env), "")  # not a cloud session: can't tell, stay out
        out = json.loads(archive("session_ABC"))["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("`In the lab:`", out["permissionDecisionReason"])
        self.assertIn("add nothing", out["permissionDecisionReason"])
        self.assertLess(len(out["permissionDecisionReason"]), 400)
        self.assertEqual(archive("session_ABC"), "")  # the next call goes through
        # a session that already wrote the section is never held
        with open(path, "a") as f:
            f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "Done.\n\nIn the lab: none."}]}}) + "\n")
        self.assertEqual(archive("session_ABC", sid="arch-2"), "")
        self.assertFalse(glob.glob(os.path.join(self.reg, "traces", "*", "*", "arch-*.json")))  # no trace written

    def test_doctor_checks_the_setup(self):
        r = self.ops("doctor", check=False)
        self.assertIn("NO  plugins installed: none", r.stdout)  # no agentops plugin: nothing would trace
        plugins = os.path.join(self.home, ".claude", "plugins")
        os.makedirs(plugins, exist_ok=True)
        json.dump({"version": 2, "plugins": {"agentops@tools": [{"version": "9.9.9"}]}},
                  open(os.path.join(plugins, "installed_plugins.json"), "w"))
        out = self.ops("doctor").stdout
        self.assertIn("ok  registry clone", out)
        self.assertIn("ok  registry remote reachable", out)
        env = dict(self.env, AGENTOPS_HOME=os.path.join(self.tmp, "empty"))
        r = self.ops("doctor", env=env, check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("NO  registry clone: none", r.stdout)

    def sync_plugin(self, name, version, bucket="ebb491f4_3cb5be5a", listed=True, last_updated=1797987607791):
        # as a cloud session had fuzz synced on 22 December 2026 (manifest.json's fields as read there, the ids
        # replaced): the manifest's "version" is claude.ai's count, not the plugin's
        d = os.path.join(self.home, ".claude", "plugins", "synced", bucket)
        os.makedirs(os.path.join(d, name, ".claude-plugin"), exist_ok=True)
        with open(os.path.join(d, name, ".claude-plugin", "plugin.json"), "w") as f:
            json.dump({"$schema": "https://anthropic.com/claude-code/plugin.schema.json", "name": name,
                       "version": version, "author": {"name": "x"}}, f)
        entry = {"pluginId": "plugin_x", "name": name, "description": "d", "version": "0001",
                 "updatedAt": "2026-12-23T00:56:44.619266Z", "marketplaceName": "claude-plugins",
                 "installationPreference": "available", "marketplaceKind": "account_marketplace",
                 "marketplaceId": "marketplace_x", "createdAt": "2026-12-23T00:56:44.619266Z"}
        with open(os.path.join(d, "manifest.json"), "w") as f:
            json.dump({"lastUpdated": last_updated, "plugins": [entry] if listed else [], "checkedIds": ["plugin_x"]}, f)

    def test_a_synced_plugin_is_in_the_trace_and_doctors_list(self):
        plugins = os.path.join(self.home, ".claude", "plugins")
        os.makedirs(plugins, exist_ok=True)
        with open(os.path.join(plugins, "installed_plugins.json"), "w") as f:
            json.dump({"version": 2, "plugins": {"agentops@tools": [{"version": "9"}],
                                                 "redteam@tools": [{"version": "0.1.10"}]}}, f)
        self.sync_plugin("fuzz", "0.1.4")
        self.sync_plugin("redteam", "0.1.9", bucket="b2")  # an installed copy takes its place
        self.sync_plugin("mutation", "0.1.4", bucket="b3", listed=False)  # a folder no longer synced
        self.sync_plugin("fuzz", "0.1.3", bucket="b4", last_updated=1)  # an older account's bucket
        self.assertTrue(self.hook_end("s-1", self.repo_dir("me/tools")))
        with open(os.path.join(self.reg, "traces", "2026", "11", "s-1.json")) as f:
            self.assertEqual(json.load(f)["plugins"],
                             {"agentops@tools": "9", "redteam@tools": "0.1.10", "fuzz@synced": "0.1.4"})
        self.assertIn("fuzz@synced@0.1.4", self.ops("doctor").stdout)

    def test_a_synced_plugin_in_its_generations_folder_is_counted(self):
        # as on a Mac on 23 December 2026: the manifest says generation 2 and the copy is in fuzz~g2
        self.sync_plugin("fuzz", "0.1.5")
        d = os.path.join(self.home, ".claude", "plugins", "synced", "ebb491f4_3cb5be5a")
        os.rename(os.path.join(d, "fuzz"), os.path.join(d, "fuzz~g2"))
        with open(os.path.join(d, "manifest.json")) as f:
            m = json.load(f)
        m["plugins"][0]["generation"] = 2
        with open(os.path.join(d, "manifest.json"), "w") as f:
            json.dump(m, f)
        self.assertIn("fuzz@synced@0.1.5", self.ops("doctor", check=False).stdout)

    def repo_dir(self, name, url=None):
        # a working copy whose origin is github.com/<name>, or url (never fetched: only its URL is read)
        d = os.path.join(self.tmp, "work", name.replace("/", "_") + ("-url" if url else ""))
        if os.path.isdir(os.path.join(d, ".git")):
            return d
        os.makedirs(d, exist_ok=True)
        subprocess.run(["git", "init", "-q", d], check=True)
        subprocess.run(["git", "-C", d, "remote", "add", "origin", url or f"https://github.com/{name}.git"], check=True)
        return d

    def hook_end(self, sid, cwd):
        path = self.write_session(sid, sub=False)
        self.ops("hook", "end", stdin=json.dumps({"session_id": sid, "transcript_path": path, "cwd": cwd}))
        return os.path.exists(os.path.join(self.reg, "traces", "2026", "11", sid + ".json"))

    def test_the_policy_decides_which_repos_are_traced(self):
        # No policy: every session, as before
        self.assertTrue(self.hook_end("p-0", self.repo_dir("lab/private-code")))
        self.ops("policy", "--trace-repos", "me/*")
        self.assertIn('"me/*"', self.ops("policy").stdout)
        self.assertTrue(self.hook_end("p-1", self.repo_dir("me/tools")))
        self.assertFalse(self.hook_end("p-2", self.repo_dir("lab/other-code")))
        self.assertFalse(self.hook_end("p-3", self.tmp))  # outside a repo: not unless "none" is listed
        self.ops("policy", "--trace-repos", "me/*", "none")
        self.assertTrue(self.hook_end("p-4", self.tmp))
        # given twice, both count (only the last one used to: the other repos' sessions were no longer traced)
        policy = json.loads(self.ops("policy", "--trace-repos", "me/*", "--trace-repos", "none").stdout)
        self.assertEqual(policy["trace_repos"], ["me/*", "none"])
        # asked for by hand, a repo outside the policy is traced, with a note
        r = self.ops("trace", "--transcript", self.write_session("p-5", sub=False), "--cwd",
                     self.repo_dir("lab/other-code"))
        self.assertIn("isn't in the registry's trace_repos", r.stderr)
        # the policy is in the registry, so every machine follows it
        self.assertIn("agentops.json", self.remote_files())

    def test_a_cloud_sessions_repo_is_traced_by_its_github_name(self):
        # A cloud session's origin is a local proxy to GitHub. github_repo matched only github.com, so under a
        # trace_repos policy that doesn't list "none" no cloud session was traced
        self.ops("policy", "--trace-repos", "me/*")
        cloud = self.repo_dir("me/tools", url="http://local_proxy@127.0.0.1:43211/git/me/tools")
        self.assertTrue(self.hook_end("c-1", cloud))
        with open(os.path.join(self.reg, "traces", "2026", "11", "c-1.json")) as f:
            trace = json.load(f)
        self.assertEqual(trace["project"]["repo"], "me/tools")  # not the folder's name
        self.assertFalse(self.hook_end("c-2", self.repo_dir(
            "lab/code", url="http://local_proxy@127.0.0.1:43211/git/lab/code")))

    def test_a_policy_set_on_another_machine_applies_from_the_next_session(self):
        # The Mac's clone is behind: the policy was set from a cloud session. Session start pulls it, so that
        # session's lab repo isn't traced
        other = os.path.join(self.tmp, "other")
        subprocess.run(["git", "clone", "-q", self.remote, other], check=True)
        env2 = dict(self.env, AGENTOPS_REGISTRY=other)
        self.ops("policy", "--trace-repos", "me/*", env=env2)
        self.ops("sync", env=env2)
        self.assertFalse(os.path.exists(os.path.join(self.reg, "agentops.json")))
        self.ops("hook", "start", stdin="{}")
        self.assertTrue(os.path.exists(os.path.join(self.reg, "agentops.json")))
        self.assertFalse(self.hook_end("m-1", self.repo_dir("lab/code")))

    def test_a_prune_elsewhere_doesnt_block_a_machine_that_kept_tracing(self):
        # As it happened: the Mac traced a lab session; a cloud session set the policy and pruned it; the Mac's
        # hooks (an older agentops) refreshed that trace again, then synced: the rebase met edited-here,
        # deleted-there. Now the deletion stands, and the Mac's other work goes through
        mac = self.reg
        self.assertTrue(self.hook_end("x-1", self.repo_dir("lab/code")))
        self.assertTrue(self.hook_end("x-2", self.repo_dir("me/tools")))
        self.ops("sync")
        cloud = os.path.join(self.tmp, "cloud")
        subprocess.run(["git", "clone", "-q", self.remote, cloud], check=True)
        env2 = dict(self.env, AGENTOPS_REGISTRY=cloud)
        self.ops("policy", "--trace-repos", "me/*", env=env2)
        self.assertIn("removed 1", self.ops("prune", env=env2).stdout)
        self.ops("sync", env=env2)
        # the Mac refreshes both traces (its hooks predate the policy), and records an event
        lab = os.path.join(mac, "traces", "2026", "11", "x-1.json")
        t = json.load(open(lab)); t["updated"] = "2026-11-29T23:00:00Z"; json.dump(t, open(lab, "w"))
        mine = os.path.join(mac, "traces", "2026", "11", "x-2.json")
        t = json.load(open(mine)); t["updated"] = "2026-11-29T23:00:00Z"; json.dump(t, open(mine, "w"))
        self.ops("event", "mac.note")
        self.assertIn("pushed", self.ops("sync").stdout)
        files = self.remote_files()
        self.assertNotIn("traces/2026/11/x-1.json", files)  # the prune stands
        self.assertIn("traces/2026/11/x-2.json", files)
        self.assertIn("agentops.json", files)
        self.assertEqual(json.load(open(mine))["updated"], "2026-11-29T23:00:00Z")  # the Mac's newer trace kept

    def test_a_conflict_outside_the_data_still_stops_the_sync(self):
        other = os.path.join(self.tmp, "other")
        subprocess.run(["git", "clone", "-q", self.remote, other], check=True)
        open(os.path.join(other, "README.md"), "a").write("edited there\n")
        subprocess.run(["git", "-C", other, "commit", "-qam", "x"], check=True, env=self.env)
        subprocess.run(["git", "-C", other, "push", "-q"], check=True, env=self.env)
        open(os.path.join(self.reg, "README.md"), "a").write("edited here\n")
        r = self.ops("sync").stdout
        self.assertIn("rebase failed", r)
        self.assertIn("edited here", open(os.path.join(self.reg, "README.md")).read())  # nothing lost

    def test_prune_removes_traces_outside_the_policy_and_their_digests(self):
        self.assertTrue(self.hook_end("q-1", self.repo_dir("lab/code")))
        self.assertTrue(self.hook_end("q-2", self.repo_dir("me/tools")))
        lab = json.load(open(os.path.join(self.reg, "traces", "2026", "11", "q-1.json")))
        self.ops("policy", "--trace-repos", "me/*")
        self.assertIn("would remove 1", self.ops("prune", "--dry-run").stdout)
        self.assertTrue(os.path.exists(os.path.join(self.reg, "traces", "2026", "11", "q-1.json")))
        out = self.ops("prune").stdout
        self.assertIn("removed 1", out)
        self.assertIn("lab/code", out)
        self.assertFalse(os.path.exists(os.path.join(self.reg, "traces", "2026", "11", "q-1.json")))
        self.assertFalse(os.path.exists(os.path.join(self.reg, "objects", lab["digest"][:2], lab["digest"][2:])))
        self.assertTrue(os.path.exists(os.path.join(self.reg, "traces", "2026", "11", "q-2.json")))

    def test_doctor_shows_the_policy_and_the_newest_trace_by_its_own_time(self):
        plugins = os.path.join(self.home, ".claude", "plugins")
        os.makedirs(plugins, exist_ok=True)
        json.dump({"version": 2, "plugins": {"agentops@tools": [{"version": "9"}]}},
                  open(os.path.join(plugins, "installed_plugins.json"), "w"))
        self.assertIn("traces: every session", self.ops("doctor").stdout)
        self.hook_end("r-1", self.repo_dir("me/tools"))
        stamp = json.load(open(os.path.join(self.reg, "traces", "2026", "11", "r-1.json")))["updated"]
        self.ops("policy", "--trace-repos", "me/*")
        out = self.ops("doctor").stdout
        self.assertIn("traces: sessions in me/*", out)
        self.assertIn("newest trace: " + stamp, out)

    # ---------------------------------------------------------------- metrics

    # ---- what it cost, and a run's spending limit (costs.py)

    @staticmethod
    def reply(mid, model, at, usage, **more):
        return dict({"type": "assistant", "timestamp": at, "message": {
            "id": mid, "model": model, "role": "assistant", "usage": usage, "content": []}}, **more)

    def priced_session(self, sid="s-cost", now=None, usd=1.0):
        """A session's transcript on Opus 5.6 worth `usd` (output tokens at $20 a million), with one agent on Sonnet 5.6
        worth half of it; now: the replies' time (default: this minute)."""
        at = (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        proj = os.path.join(self.home, ".claude", "projects", "-w")
        sub = os.path.join(proj, sid, "subagents")
        os.makedirs(sub, exist_ok=True)
        path = os.path.join(proj, sid + ".jsonl")
        with open(path, "w") as f:
            f.write(json.dumps(self.reply("m1", "claude-opus-5-6", at, {"output_tokens": int(usd * 50_000)})) + "\n")
        with open(os.path.join(sub, "agent-1.jsonl"), "w") as f:
            reply = self.reply("a1", "claude-sonnet-5-6", at, {"output_tokens": int(usd * 50_000)}, effort="high")
            reply["message"]["stop_reason"] = "end_turn"
            f.write(json.dumps(reply) + "\n")
        with open(os.path.join(sub, "agent-1.meta.json"), "w") as f:
            json.dump({"agentType": "redteam:red-team", "description": "Attack: inputs"}, f)
        return path

    def test_a_replys_cost_by_model_cache_lifetime_and_prompt_length(self):
        million = 10 ** 6
        for model, tokens, want in (
                ("claude-opus-5-6", [million, million, million, million, million], 4 + 5 + 8 + 0.2 + 20),
                ("claude-haiku-5-5", [100_000, 0, 0, 0, million], 0.01 + 0.5),
                ("claude-haiku-5-5", [100_001, 0, 0, 0, million], 0.0500005 + 2.5),
                ("claude-haiku-5-5-20261101", [0, 0, 0, 0, million], 0.5),
                ("claude-opus-9", [million] * 5, None)):
            with self.subTest(model=model, tokens=tokens):
                got = costs.dollars(model, tokens)
                self.assertEqual(got, want) if want is None else self.assertAlmostEqual(got, want)
        self.assertEqual(costs.tokens_of({"input_tokens": 1, "cache_creation_input_tokens": 9, "output_tokens": 4,
                                          "cache_read_input_tokens": 3, "cache_creation": {
                                              "ephemeral_5m_input_tokens": 2, "ephemeral_1h_input_tokens": 7}}),
                         [1, 2, 7, 3, 4])
        self.assertEqual(costs.tokens_of({"cache_creation_input_tokens": 9}), [0, 9, 0, 0, 0])

    def test_the_price_tables_agree(self):
        # the architect's digest.py and dev/live_audit_report.py have their own copies: each runs where the others may
        # not be installed
        root = os.path.join(HERE, "..", "..", "..", "..", "..")

        def table(*path):
            with open(os.path.join(root, *path), encoding="utf-8") as f:
                tree = ast.parse(f.read())
            return next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                        and getattr(n.targets[0], "id", "") == "PRICES")
        self.assertEqual(table("plugins", "architect", "skills", "review", "scripts", "digest.py"), costs.PRICES)
        for model, (inp, out, read, short, hour) in table("dev", "live_audit_report.py").items():
            self.assertEqual(costs.PRICES[model][-1][1], (inp, short, hour, read, out), model)

    def test_a_reply_written_in_pieces_counts_once_at_its_largest(self):
        path = os.path.join(self.tmp, "t.jsonl")
        lines = [self.reply("m1", "claude-opus-5-6", "2026-12-23T10:00:00Z", {"output_tokens": 1000}),
                 self.reply("m1", "claude-opus-5-6", "2026-12-23T10:00:01Z", {"output_tokens": 50_000}),
                 self.reply("m2", "<synthetic>", "2026-12-23T10:00:02Z", {"output_tokens": 5}),
                 self.reply("m3", "claude-opus-9", "2026-12-23T11:00:00Z", {"output_tokens": 5}),
                 self.reply("m4", "claude-opus-5-6", "2026-12-23T11:00:00Z", {"output_tokens": 50_000})]
        with open(path, "w") as f:
            f.write("not json with \"usage\"\n[\"usage\"]\n" + "".join(json.dumps(x) + "\n" for x in lines))
        usd, unpriced = costs.cost_of(path)
        self.assertAlmostEqual(usd, 2.0)
        self.assertEqual(unpriced, {"claude-opus-9"})
        self.assertAlmostEqual(costs.cost_of(path, costs.seconds("2026-12-23T10:30:00Z"))[0], 1.0)
        nums, _ = agentops.summarize(path)
        self.assertEqual(nums["tokens"]["output"], 100_010)
        self.assertEqual((nums["cost_usd"], nums["unpriced"]), (2.0, ["claude-opus-9"]))

    def test_the_cost_report(self):
        path = self.priced_session()
        self.ops("trace", "--transcript", path, "--session", "s-cost")
        trace = json.load(open(glob.glob(os.path.join(self.reg, "traces", "*", "*", "s-cost.json"))[0]))
        self.assertEqual((trace["cost_usd"], trace["subagents"][0]["cost_usd"]), (1.0, 0.5))
        self.assertEqual(trace["cost_days"], {trace["started"][:10]: 1.0})
        # one saved before agentops kept costs: estimated from its sums, a session's cache writes as 1-hour ones
        stamp = trace["started"]
        old = {"id": "s-old", "kind": "session", "started": stamp, "project": {"repo": "o/r"}, "wall_s": 7200,
               "models": {"claude-opus-5-6": 3, "claude-sonnet-5-6": 1, "<synthetic>": 1},
               "tokens": {"input": 0, "output": 100_000, "cache_read": 0, "cache_write": 1_000_000},
               "subagents": [{"agent_type": "architect:architect", "ran_on": [["claude-sonnet-5-6", "medium", 4]],
                              "tokens": {"cache_write": 1_000_000}}, {"agent_type": "x", "ran_on": [["gpt", "?", 1]],
                                                                      "tokens": {"output": 9}}]}
        with open(os.path.join(os.path.dirname(glob.glob(os.path.join(self.reg, "traces", "*", "*", "s-cost.json"))[0]),
                               "s-old.json"), "w") as f:
            json.dump(old, f)
        r = json.loads(self.ops("cost", "--json").stdout)
        own_old = 0.75 * (8 + 2) + 0.25 * (4 + 1)
        self.assertAlmostEqual(r["sessions_usd"], round(1 + own_old, 2))
        self.assertEqual({k: v["usd"] for k, v in r["by_technique"].items()},
                         {"architect reviews": 2.5, "red team": 0.5, "other agents": 0})
        self.assertEqual((r["estimated"], r["unpriced"], r["dearest"][0]["id"]), (1, 1, "s-old"))
        text = self.ops("cost").stdout
        for said in ("What it cost since 20", "1 of 2 sessions were traced before", "| o/r | 1 |"):
            self.assertIn(said, text)
        self.assertIn("Cost at API list prices: $13 (", self.ops("metrics").stdout)
        self.assertIn("$0.50  redteam:red-team: Attack: inputs", self.ops("cost", "--session", "s-cost").stdout)

    def test_a_long_session_counts_by_the_day_it_spent(self):
        # the report counted sessions by when they started, and so left out the long ones: 68 of them in one week (the
        # architect's review of #105, R6.C3)
        days = {"2026-12-10": 50.0, "2026-12-20": 3.0, "2026-12-21": 4.0}
        long = {"id": "s-long", "started": "2026-12-10T08:00:00Z", "updated": "2026-12-21T09:00:00Z", "cost_usd": 57.0,
                "cost_days": days, "models": {"claude-opus-5-6": 9}, "subagents": [
                    {"agent_type": "redteam:fixer", "cost_usd": 9.0, "cost_days": {"2026-12-10": 7.0, "2026-12-20": 2.0}}]}
        ended = dict(long, id="s-ended", updated="2026-12-11T09:00:00Z")
        before = {"id": "s-before", "started": "2026-12-10T08:00:00Z", "updated": "2026-12-21T09:00:00Z",
                  "models": {"claude-opus-5-6": 1}, "tokens": {"output": 100}}  # traced by an older agentops
        event = {"type": "cost.run", "data": {"technique": "fuzz", "usd": 2}}
        r = costs.report([long, ended, before], [dict(event, at="2026-12-20T10:00:00Z"), dict(event, at="2026-12-01T10:00:00Z")],
                         "2026-12-20T00:00:00Z")
        self.assertEqual((r["sessions_usd"], r["agents_usd"], r["traces"], r["left_out"], len(r["runs"])), (7, 2, 1, 1, 1))
        self.assertIn("**Not counted: 1 older sessions**", costs.report_text(r))
        self.assertEqual(costs.report([long, ended], [])["total_usd"], 132)

    def agent_hook(self, sid="s-cost", path=None, tool="Agent", **inp):
        out = self.ops("hook", "agent", stdin=json.dumps({"session_id": sid, "tool_name": tool, "tool_input": inp,
                                                          "transcript_path": path or ""})).stdout
        return json.loads(out)["hookSpecificOutput"] if out else None

    def test_a_run_past_its_limit_starts_no_new_agent(self):
        # #89's red team was estimated at $15 to $30 and came to about $119: nothing stopped it
        path = self.priced_session(usd=100, now=dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc))
        self.assertIsNone(self.agent_hook(path=path))  # no limit set: never in the way
        self.ops("budget", "start", "--limit", "3", "--for", "redteam", "--session", "s-cost")
        os.utime(path)
        self.assertIsNone(self.agent_hook(path=path))  # what was spent before the run doesn't count
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)
        self.priced_session(usd=1.0, now=later)
        self.assertIsNone(self.agent_hook(path=path))
        self.priced_session(usd=1.7, now=later)
        note = self.agent_hook(path=path)
        self.assertNotIn("permissionDecision", note)
        self.assertIn("$2.55 of its $3.00 limit", note["additionalContext"])
        self.priced_session(usd=2.0, now=later)
        no = self.agent_hook(path=path)
        self.assertEqual(no["permissionDecision"], "deny")
        self.assertIn("this redteam run has spent $3.00 of its $3.00 limit at API list prices (the session $2.00, its "
                      "agents $1.00)", no["permissionDecisionReason"])
        self.assertIn("budget raise --limit", no["permissionDecisionReason"])
        self.assertRegex(no["permissionDecisionReason"], r"limit at API.*, opened \d+ \w+ at \d+:\d\d [AP]M\. If that run is "
                                                         r"already finished, close it")
        # a message that starts a finished agent again is held too (#89's session went on that way), and no other message
        agent = os.path.join(path[:-len(".jsonl")], "subagents", "agent-1.jsonl")

        def says(*tools):
            with open(agent, "a") as f:
                f.write(json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:00:00Z", "message": {
                    "id": "x", "stop_reason": "tool_use" if tools else "end_turn",
                    "content": [{"type": "tool_use", "name": t} for t in tools]}}) + "\n{\"type\": \"user\"}\n")
        for tools, held in (((), True), (("Bash",), False), (("SubagentHandback",), True)):
            says(*tools)
            for to in ("1", "1 [3fa9c1]"):
                got = self.agent_hook(path=path, tool="SendMessage", to=to, message="go on")
                self.assertEqual(bool(got) and got.get("permissionDecision") == "deny", held, (tools, to))
        for to in ("local_1", "main", "", None):
            self.assertIsNone(self.agent_hook(path=path, tool="SendMessage", to=to, message="hello"), to)
        self.assertIsNone(self.agent_hook(sid="another", path=path))  # one session's limit holds no other
        r = self.ops("budget", "--session", "s-cost", check=False)
        self.assertEqual(r.returncode, 3)
        self.assertIn("$1.00  redteam:red-team: Attack: inputs", r.stdout)
        # raised on the user's word, it goes on; stopped, the run's cost is kept for the report
        self.assertNotEqual(self.ops("budget", "raise", "--limit", "2", "--session", "s-cost", check=False).returncode, 0)
        self.ops("budget", "raise", "--limit", "10", "--session", "s-cost")
        self.assertIsNone(self.agent_hook(path=path))
        self.assertIn("limit closed", self.ops("budget", "stop", "--session", "s-cost").stdout)
        self.assertIsNone(self.agent_hook(path=path))
        run = json.loads(self.ops("cost", "--json").stdout)["runs"]
        self.assertEqual([(x["technique"], x["usd"], x["limit_usd"], x["raised"], x["agents"]) for x in run],
                         [("redteam", 3.0, 10.0, 1, 1)])
        self.assertIn("| redteam |", self.ops("cost").stdout)

    def agent_at_work(self, name, usd, at, description="", model="opus", agent="general-purpose", call=None, done=False):
        """An agent of session s-cost that has cost `usd` so far; done: its last reply calls no tool."""
        path = os.path.join(self.home, ".claude", "projects", "-w", "s-cost", "subagents", f"agent-{name}.jsonl")
        reply = self.reply(name, "claude-opus-5-6", at.strftime("%Y-%m-%dT%H:%M:%SZ"), {"output_tokens": int(usd * 50_000)})
        reply["message"].update(content=[{"type": "text", "text": "Done."}] if done else [{"type": "tool_use", "name": "Bash"}],
                                stop_reason="end_turn" if done else "tool_use")
        with open(path, "w") as f:
            f.write(json.dumps(reply) + "\n")
        with open(path[:-len(".jsonl")] + ".meta.json", "w") as f:
            json.dump({"agentType": agent, "description": description, "model": model, "toolUseId": call}, f)
        os.utime(path, (at.timestamp(),) * 2)
        return path

    def limited(self, limit):
        """(s-cost's transcript, a call of gate() at so many seconds from now) with a limit just opened."""
        path = self.priced_session(usd=0, now=dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc))
        home = os.path.join(self.home, ".agentops")
        at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        costs.write_budget(home, "s-cost", {"technique": "trial", "limit_usd": limit, "started": at.timestamp() - 1})

        def start(call, after=0, tool="Agent", **inp):
            got = costs.gate(home, "s-cost", path, "T", tool, dict({"model": "opus"}, **inp), call,
                             now=at.timestamp() + after)
            return (got or {}).get("hookSpecificOutput", {}).get("permissionDecisionReason", "")
        return path, at, start

    def test_agents_started_at_once_are_counted_before_they_cost_anything(self):
        # on 23 December 20 agents were started in one message under a $25 limit, when $0 was spent: all 20 were let
        # through, and the run came to $34.93
        path, at, start = self.limited(25)
        held = [start(f"c{n}", 2 * n, description=f"Reviewer rubric, P{n:02}") for n in range(20)]
        self.assertEqual([bool(h) for h in held], [False] * 6 + [True] * 14)  # six at $4 each, the price of an unknown kind
        self.assertIn("Not yet: this trial run has spent $0.00 of its $25.00 limit", held[-1])
        self.assertIn("6 agents at work, expected to cost about $24.00 more, and this one about $4.00", held[-1])
        self.assertIn("wait until some finish", held[-1])
        self.assertNotIn("Spending limit reached", held[-1])
        # as they finish, what they cost replaces the estimate: $9.60 spent, and nine more fit at $1.60
        for n in range(6):
            self.agent_at_work(f"r{n}", 1.6, at, f"Reviewer rubric, P{n:02}", call=f"c{n}", done=True)
        held = [start(f"d{n}", 60 + n, description=f"Reviewer rubric, K{n:02}") for n in range(12)]
        self.assertEqual([bool(h) for h in held], [False] * 9 + [True] * 3)
        # another task's agents are priced on their own
        self.assertIn("this one about $4.00", start("e", 80, description="Reviewer rubric with web, P01"))

    def test_what_an_agent_at_work_has_cost_is_not_counted_twice(self):
        path, at, start = self.limited(10)
        self.agent_at_work("w", 3, at, "Full check, P01")  # $3 spent, $1 to come: another $4 fits
        self.assertEqual(start("a", description="Full check, P02"), "")
        no = start("b", 1, description="Full check, P03")
        self.assertIn("2 agents at work, expected to cost about $5.00 more", no)
        # a start that never became an agent (refused elsewhere) is dropped after five minutes
        self.assertEqual(start("b", 1 + costs.STARTING_S, description="Full check, P03"), "")

    def test_an_agent_stopped_or_long_quiet_is_not_at_work(self):
        path, at, start = self.limited(5)
        now = at.timestamp()
        p = self.agent_at_work("w", 1, at, "Full check, P01")
        self.assertTrue(costs.running(p, now))
        self.assertIn("Not yet", start("a", description="Full check, P02"))
        self.assertFalse(costs.running(p, now + costs.QUIET_S + 1))
        meta = p[:-len(".jsonl")] + ".meta.json"
        with open(meta, "w") as f:
            json.dump({"agentType": "general-purpose", "finished": True}, f)
        self.assertFalse(costs.running(p, now))
        self.assertEqual(start("a", description="Full check, P02"), "")
        os.utime(p, (now + 9,) * 2)  # told to go on since: at work again
        os.utime(meta, (now,) * 2)
        self.assertTrue(costs.running(p, now + 9))

    def test_an_agent_in_the_middle_of_a_reply_is_at_work(self):
        # its text is written before its tool call, as a line of its own: read as finished, what it had cost so far became
        # the estimate for its kind (the architect's review of #109, R8.C1)
        path, at, start = self.limited(23)
        for n in range(5):
            p = self.agent_at_work(f"r{n}", 0.1, at, f"Reviewer rubric, P{n}")
        for stop in ("tool_use", None):
            reply = self.reply("r4", "claude-opus-5-6", at.strftime("%Y-%m-%dT%H:%M:%SZ"), {"output_tokens": 5_000})
            reply["message"].update(content=[{"type": "text", "text": "Let me look."}], stop_reason=stop)
            with open(p, "w") as f:
                f.write(json.dumps(reply) + "\n")
            os.utime(p, (at.timestamp(),) * 2)
            self.assertFalse(costs.finished(p), stop)
            self.assertIn("5 agents at work, expected to cost about $19.50 more, and this one about $4.00",
                          start("a", description="Reviewer rubric, P9"))

    def test_a_finished_agent_started_again_counts_what_it_will_cost_anew(self):
        path, at, start = self.limited(10)
        p = self.agent_at_work("w", 3, at, "Write it", done=True)
        self.assertEqual(start("m", 1, tool="SendMessage", to="w"), "")
        # $3 spent, $3 to come from it, though it hasn't replied yet; one more of its kind at $3 fits, two don't
        self.assertEqual(start("a", 2, description="Write it"), "")
        self.assertIn("2 agents at work, expected to cost about $6.00 more", start("b", 3, description="Write it"))
        later = at + dt.timedelta(seconds=10)
        self.agent_at_work("w", 5, later, "Write it", call="w0")  # $2 of the second round's $3 spent
        self.assertIn("has spent $5.00", start("b", 11, description="Write it"))
        self.assertIn("expected to cost about $4.00 more", start("b", 11, description="Write it"))
        self.assertTrue(os.path.exists(p))

    def test_with_none_at_work_one_agent_always_may_start(self):
        # or a limit below the estimate would never let a run begin
        path, at, start = self.limited(1)
        self.assertEqual(start("a", description="Try it"), "")
        self.assertIn("Not yet", start("b", 1, description="Try it"))
        # an agent that starts its own can't wait for itself, nor for the one that started it (R8.C2)
        for others, held in (((), False), (("x",), True)):
            path, at, start = self.limited(1)
            for name, parent in (("w", None), ("v", "w")) + tuple((x, None) for x in others):
                p = self.agent_at_work(name, 0.2, at, "Lead")
                with open(p[:-len(".jsonl")] + ".meta.json", "w") as f:
                    json.dump({"agentType": "general-purpose", "parentAgentId": parent}, f)
            got = costs.gate(os.path.join(self.home, ".agentops"), "s-cost", path, "T", "Agent", {}, "c", caller="v",
                             now=at.timestamp())
            self.assertEqual(bool(got), held)

    def test_what_an_agent_is_expected_to_cost(self):
        kinds = [costs.kind_of({"subagent_type": "general-purpose", "model": "opus", "description": d})
                 for d in ("Full check, case P01", "Full check, case K04", "Full check 7", "Heavy check: judge, P01")]
        self.assertEqual(kinds, [("general-purpose", "opus", "full check")] * 3 + [("general-purpose", "opus", "heavy check: judge")])
        self.assertEqual(costs.kind_of({"agentType": "redteam:red-team", "description": "Attack: inputs"}),
                         costs.kind_of({"subagent_type": "redteam:red-team", "description": "Attack: lifecycle"}))
        done = {kinds[0]: [float(n) for n in range(1, 21)]}
        self.assertEqual(costs.expected(kinds[0], done), 19)
        self.assertEqual([costs.expected(("x", m, ""), {}) for m in ("fable", "claude-opus-5-6", "sonnet", "haiku", "")],
                         [6, 4, 1, 0.1, 4])

    def test_starts_judged_at_the_same_moment_count_each_other(self):
        # the app can run the hooks of one message's calls side by side
        self.priced_session(usd=0, now=dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc))
        self.ops("budget", "start", "--limit", "10", "--session", "s-cost")
        path = os.path.join(self.home, ".claude", "projects", "-w", "s-cost.jsonl")

        def one(n):
            return self.ops("hook", "agent", stdin=json.dumps({
                "session_id": "s-cost", "tool_name": "Agent", "tool_use_id": f"c{n}", "transcript_path": path,
                "tool_input": {"model": "opus", "description": "Same"}})).stdout
        with cf.ThreadPoolExecutor(6) as pool:
            out = list(pool.map(one, range(6)))
        self.assertEqual(sum("Not yet" in o for o in out), 4)
        self.assertIn("2 agents at work, expected to cost about $8.00 more", self.ops("budget", "--session", "s-cost").stdout)
        self.ops("budget", "raise", "--limit", "13", "--session", "s-cost")  # keeps count of those at work
        self.assertEqual([bool(one(n)) for n in (7, 8)], [False, True])

    def test_budget_refuses_what_makes_no_sense(self):
        self.priced_session()
        for args in (("start", "--for", "fuzz"), ("start", "--limit", "0"), ("raise", "--limit", "5"), ("stop",), ()):
            self.assertNotEqual(self.ops("budget", *args, "--session", "s-cost", check=False).returncode, 0, args)
        self.ops("budget", "start", "--limit", "5", "--session", "s-cost")
        r = self.ops("budget", "start", "--limit", "50", "--session", "s-cost", check=False)
        self.assertIn("a limit is already open", r.stderr)
        self.assertIn("no transcript", self.ops("budget", "--session", "nobody", check=False).stderr)

    def test_a_broken_limit_or_transcript_stops_no_agent(self):
        path = self.priced_session()
        self.ops("budget", "start", "--limit", "5", "--session", "s-cost")
        self.assertIsNone(self.agent_hook(path=os.path.join(self.tmp, "gone.jsonl")))
        with open(os.path.join(self.home, ".agentops", "budgets", "s-cost.json"), "w") as f:
            f.write("{")
        self.assertIsNone(self.agent_hook(path=path))
        self.assertEqual(self.ops("hook", "agent", stdin="not json").stdout, "")

    def test_metrics_from_traces_and_events(self):
        self.ops("trace", "--transcript", self.write_session("s-3"), "--cwd", self.tmp)
        self.ops("event", "mutation.run", "--data", json.dumps({"target": "a.py", "score": 0.75, "caught": 18, "scored": 24}))
        self.ops("event", "mutation.run", "--data", json.dumps({"target": "a.py", "score": 0.96, "caught": 23, "scored": 24}))
        for n, v in enumerate(("confirmed", "confirmed", "rejected", "duplicate")):
            self.ops("event", "redteam.finding", "--set", f"id=inputs-{n}", "lens=inputs", "severity=S2", f"verdict={v}",
                     "area=the parser")
        self.ops("event", "pr.opened", "--set", "source=mutation", "url=https://x/1")
        m = json.loads(self.ops("metrics", "--json").stdout)
        self.assertEqual(m["sessions"], 1)
        self.assertEqual([x["score"] for x in m["mutation"]["a.py"]], [0.75, 0.96])
        self.assertEqual(m["redteam"]["confirm_rate"], 0.5)
        self.assertEqual(m["agents"]["redteam:verifier"]["runs"], 1)
        self.assertEqual(m["prs"]["opened"], 1)
        text = self.ops("metrics").stdout
        self.assertIn("75% (", text)
        self.assertIn("confirm rate 50%", text)

    def test_metrics_show_findings_recorded_without_a_verdict_and_leave_them_out_of_the_rate(self):
        # recorded before `agentops event` checked red-team findings: the area alone
        path = os.path.join(self.reg, "events", "2026", "12", "20261206T100000000000-0000aaaa.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"id": "20261206T100000000000-0000aaaa", "type": "redteam.finding",
                       "at": "2026-12-06T10:00:00.000000Z", "session": "s-9", "run": None, "data": {"area": "the parser"}}, f)
        for n, v in enumerate(("confirmed", "rejected")):
            self.ops("event", "redteam.finding", "--set", f"id=inputs-{n}", "lens=inputs", "severity=S2", f"verdict={v}",
                     "area=the parser")
        m = json.loads(self.ops("metrics", "--json").stdout)["redteam"]
        self.assertEqual(m, {"findings": 3, "verdicts": {"no verdict": 1, "confirmed": 1, "rejected": 1},
                             "confirm_rate": 0.5})
        text = self.ops("metrics").stdout
        self.assertIn("no verdict 1", text)
        self.assertIn("confirm rate 50%", text)  # 1 confirmed of the 2 with a verdict

    def test_event_checks_loop_records_and_takes_any_kind(self):
        r = self.ops("event", "loop.detected", "--set", "kind=command", "label=pytest", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("loop.detected not recorded. Missing: level, count, sig.", r.stderr)
        r = self.ops("event", "loop.cleared", "--set", "kind=command", "sig=abc", "attempts=many", check=False)
        self.assertIn("Wrong: attempts is a string, should be a number.", r.stderr)
        self.assertEqual(self.events(), [])
        # a kind loopguard doesn't write yet (CI failing again on one PR) is taken: loopguard adds kinds over time
        self.ops("event", "loop.escalated", "--set", "kind=ci", "level=2", "count=5", "sig=abc", "err_sig=",
                 "repo=null")
        self.assertEqual(len(self.events()), 1)

    def test_loopguards_own_records_are_taken_and_counted_in_metrics(self):
        # loopguard's real hook, recording through this agentops into this registry: a test command that fails 5
        # times with a fix between each (a note at 3, a stop at 5), then passes; the repo is a cloud session's
        lg = os.path.join(HERE, "..", "..", "..", "..", "loopguard", "scripts", "loopguard.py")
        if not os.path.exists(lg):
            self.skipTest("the loopguard plugin isn't next to this one")
        cwd = self.repo_dir("acme/widgets", url="http://local_proxy@127.0.0.1:43211/git/acme/widgets")
        env = dict(self.env, LOOPGUARD_AGENTOPS=TOOL, LOOPGUARD_HOME=os.path.join(self.tmp, "lg"),
                   LOOPGUARD_WARN="", LOOPGUARD_ESCALATE="", LOOPGUARD_OFF="")

        def hook(event):
            event = dict(event, session_id="lg-1", cwd=cwd)
            r = subprocess.run([sys.executable, lg, "hook"], input=json.dumps(event), env=env, capture_output=True,
                               text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout
        run = {"tool_name": "Bash", "tool_input": {"command": "python3 -m pytest tests/test_calc.py -q"}}
        fail = dict(run, hook_event_name="PostToolUseFailure",
                    error="Exit code 1\nFAILED tests/test_calc.py::test_divide - ZeroDivisionError: division by zero")
        outs = []
        for n in range(5):
            if n:
                hook({"hook_event_name": "PostToolUse", "tool_name": "Edit", "tool_input": {
                    "file_path": cwd + "/src/calc.py", "old_string": f"try {n}", "new_string": f"try {n + 1}"}})
            outs.append(hook(fail))
        self.assertEqual([bool(o.strip()) for o in outs], [False, False, True, False, True])
        hook(dict(run, hook_event_name="PostToolUse",
                  tool_response={"stdout": "3 passed", "stderr": "", "interrupted": False}))
        log = os.path.join(self.tmp, "lg", "hook.log")
        types = []
        for p in self.events():
            with open(p) as f:
                types.append(json.load(f)["type"])
        if sorted(types) != ["loop.cleared", "loop.detected", "loop.escalated"] and os.path.exists(log):
            with open(log) as f:
                print("loopguard's hook.log:\n" + f.read(), file=sys.stderr)
        self.assertEqual(sorted(types), ["loop.cleared", "loop.detected", "loop.escalated"])
        loops = json.loads(self.ops("metrics", "--json").stdout)["loops"]
        each = {"detected": 1, "escalated": 1, "cleared": 1}
        self.assertEqual(loops, dict(each, by_kind={"command": each}, by_repo={"acme/widgets": each}))
        text = self.ops("metrics").stdout
        self.assertIn("First notes 1, stops 1 (told to stop), cleared 1", text)
        self.assertIn("| acme/widgets | 1 | 1 | 1 |", text)

    def test_metrics_count_loops_by_kind_and_repo_over_the_period(self):
        def loop(etype, kind, repo, at=None):
            data = {"kind": kind, "sig": "s-" + kind, "repo": repo}
            data.update(attempts=4) if etype == "loop.cleared" else data.update(level=1, count=3)
            if not at:
                self.ops("event", etype, "--data", json.dumps(data))
                return
            eid = at.replace("-", "").replace(":", "") + "000000-0000aaaa"
            path = os.path.join(self.reg, "events", at[:4], at[5:7], eid + ".json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump({"id": eid, "type": etype, "at": at + ".000000Z", "session": "old", "run": None,
                           "data": data}, f)
        self.assertNotIn("## Loops", self.ops("metrics").stdout)  # no loops: no section
        loop("loop.detected", "command", "me/tools")
        loop("loop.detected", "ci", "me/tools")  # a kind loopguard v2 writes: counted as it is
        loop("loop.escalated", "ci", "me/tools")
        loop("loop.detected", "edit", None)  # outside a GitHub repo
        loop("loop.cleared", "command", "me/tools")
        loop("loop.detected", "command", "me/old", at="2020-01-01T10:00:00")  # long before the period asked
        loops = json.loads(self.ops("metrics", "--json", "--days", "7").stdout)["loops"]
        self.assertEqual((loops["detected"], loops["escalated"], loops["cleared"]), (3, 1, 1))
        self.assertEqual(loops["by_kind"], {"ci": {"detected": 1, "escalated": 1, "cleared": 0},
                                            "command": {"detected": 1, "escalated": 0, "cleared": 1},
                                            "edit": {"detected": 1, "escalated": 0, "cleared": 0}})
        self.assertEqual(list(loops["by_repo"]), ["me/tools", "unknown"])  # as the architect's retro files it
        self.assertEqual(json.loads(self.ops("metrics", "--json").stdout)["loops"]["by_repo"]["me/old"]["detected"], 1)
        self.assertIn("| ci | 1 | 1 | 0 |", self.ops("metrics", "--days", "7").stdout)

    # ---------------------------------------------------------------- orchestration

    def workflow(self, steps, inputs=None):
        root = self.plugins_repo()
        json.dump({"name": "flow", "inputs": inputs or {}, "steps": steps},
                  open(os.path.join(root, "plugins", "demo", "workflows", "flow.json"), "w"))
        fake = os.path.join(self.tmp, "fake-claude")
        open(fake, "w").write(FAKE_CLAUDE)
        os.chmod(fake, 0o755)
        self.env["AGENTOPS_CLAUDE"] = f"{sys.executable} {fake}"
        # a fresh registry state for each workflow shape: a new version number
        n = len(self.ops("ls", "workflow", "--all", check=False).stdout.strip().splitlines()) if os.path.isdir(
            os.path.join(self.reg, "refs")) else 0
        json.dump({"name": "demo", "version": f"0.1.{n}"},
                  open(os.path.join(root, "plugins", "demo", ".claude-plugin", "plugin.json"), "w"))
        subprocess.run(["git", "-C", root, "add", "-A"], check=True)
        subprocess.run(["git", "-C", root, "commit", "-q", "-m", "w"], check=True, env=self.env)
        self.ops("publish", root)

    def last_run(self):
        import glob
        return json.load(open(sorted(glob.glob(os.path.join(self.reg, "runs", "*", "*", "*.json")))[-1]))

    def test_run_fans_out_then_feeds_the_next_step(self):
        self.workflow([
            {"id": "attack", "agent": "demo:helper", "foreach": ["inputs", "lifecycle"], "as": "lens",
             "prompt": "attack {{inputs.area}} with {{lens}}"},
            {"id": "verify", "agent": "demo:helper", "needs": ["attack"],
             "prompt": "verify these:\n{{steps.attack.result}}"}], inputs={"area": "what to attack"})
        r = self.ops("run", "demo:flow", "-i", "area=copy step", "--no-push")
        self.assertIn("run ", r.stdout)
        run = self.last_run()
        self.assertEqual(run["status"], "ok")
        self.assertEqual(sorted(i["item"] for i in run["steps"]["attack"]["items"]), ["inputs", "lifecycle"])
        # the agent is pinned: the run names the exact object it ran
        self.assertTrue(run["steps"]["verify"]["items"][0]["agent"].startswith("demo:helper@"))
        out = self.ops("get", run["steps"]["verify"]["items"][0]["output"]).stdout
        self.assertEqual(out, "did: verify these:")
        attack_out = [self.ops("get", i["output"]).stdout for i in run["steps"]["attack"]["items"]]
        self.assertIn("did: attack copy step with inputs", attack_out)

    def test_run_keeps_every_input(self):
        self.workflow([{"id": "a", "agent": "demo:helper", "prompt": "{{inputs.area}} in {{inputs.repo}}"}],
                      inputs={"area": "x", "repo": "y"})
        self.ops("run", "demo:flow", "-i", "area=copy step", "--input", "repo=me/tools", "--no-push")
        self.assertEqual(self.last_run()["inputs"], {"area": "copy step", "repo": "me/tools"})

    def test_run_needs_its_inputs(self):
        self.workflow([{"id": "a", "agent": "demo:helper", "prompt": "{{inputs.area}}"}], inputs={"area": "x"})
        r = self.ops("run", "demo:flow", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("missing inputs: area", r.stderr)

    def test_run_filters_items_and_stops_on_failure(self):
        verified = os.path.join(self.tmp, "verified.json")
        json.dump([{"id": "f1", "verdict": "confirmed", "severity": "S1"},
                   {"id": "f2", "verdict": "rejected", "severity": "S1"},
                   {"id": "f3", "verdict": "confirmed", "severity": "S4"},
                   {"id": "f4", "verdict": "confirmed", "severity": "S2", "note": "PLEASE FAIL"}], open(verified, "w"))
        self.workflow([
            {"id": "fix", "agent": "demo:helper", "foreach_json": verified, "as": "finding",
             "where": {"verdict": "confirmed", "severity": ["S1", "S2", "S3"]},
             "prompt": "fix {{finding.id}} {{finding.note}}"},
            {"id": "after", "agent": "demo:helper", "needs": ["fix"], "prompt": "never runs"}])
        # f4's prompt has no note field for f1: a template with no value is an error, so give f1 a note
        data = json.load(open(verified))
        for d in data:
            d.setdefault("note", "")
        json.dump(data, open(verified, "w"))
        r = self.ops("run", "demo:flow", "--no-push", check=False)
        self.assertEqual(r.returncode, 1)
        run = self.last_run()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(sorted(i["item"] for i in run["steps"]["fix"]["items"]), ["f1", "f4"])
        self.assertNotIn("after", run["steps"])

    def test_dry_run_shows_the_plan_and_runs_nothing(self):
        self.workflow([{"id": "a", "agent": "demo:helper", "foreach": ["x", "y"], "prompt": "do {{item}}"}])
        r = self.ops("run", "demo:flow", "--dry-run")
        self.assertIn("[demo:helper] do x", r.stdout)
        self.assertIn("dry-run", r.stdout)

    # ---------------------------------------------------------------- fresh-session check

    def fresh_session(self, reviews, relay_first=True, plugins=None, sid="fresh-1"):
        """A fresh session as the registry holds it after it ran quick reviews in one turn: its review.run events,
        its trace and the trace's digest, in the format summarize() writes. Each review: the finding ids, the
        follow-ups, the reviewer's model and effort, and its reply: by id (as the skill says), a summary, or none."""
        env = dict(self.env, CLAUDE_CODE_SESSION_ID=sid)
        steps = ["USER: Write a small script, run two quick reviews. Ref: fsc-test-1"]
        for k, r in enumerate(reviews, 1):
            model, effort = r.get("model", "sonnet"), r.get("effort", "medium")
            data = {"architect": "0.2.0", "mode": "quick", "focus": "general review",
                    "reviewer": {"model": model, "effort": effort},
                    "findings": [{"id": i, "kind": "tradeoff", "severity": "minor", "confidence": "checked",
                                  "claim": "c", "verdict": "adopt"} for i in r.get("ids", [])],
                    "followup": [{"finding": i, "status": "done"} for i in r.get("followup", [])]}
            eid = self.ops("event", "review.run", "--data", json.dumps(data), env=env).stdout.strip()
            answers = "\n".join(f"- **{i}**: adopt." for i in r.get("ids", [])) or "- No findings."
            reply = {"ids": 'The full report is in the "Report from subagent" card.\n\n**Executor response**\n'
                            + answers,
                     "summary": "The review found a small thing, which I handled.", "none": None}[r.get("reply", "ids")]
            steps += ["CALL Skill: architect:review", "RESULT: Launching skill: architect:review",
                      "USER: Base directory for this skill: /x/architect/0.2.0/skills/review",
                      "AGENT: The architect is reviewing this session in quick mode.",
                      "CALL Agent: Architect quick review",
                      f'RESULT: This agent\'s report was delivered to you as a message from "a{k}" (its '
                      "SubagentHandback call). Read it there; it is not repeated here.",
                      f'EVENT: <agent-message from="a{k}">\n[Subagent hand-back] The text below is the final report']
            relay = [f"AGENT: {reply}"] if reply else []
            record = ["CALL Bash: A=x\npython3 agentops.py event review.run --data-file /tmp/r.json", f"RESULT: {eid}"]
            steps += relay + record if relay_first else record + relay
            steps += ["CALL Bash: edit the script for the next part", "RESULT: ok"]
        return self.run_fresh_check(sid, steps, reviews, plugins)

    def stop_hook_session(self, reviews, answers=None, clip_at=None, extra_call=False, reprompt=False, sid="fresh-2"):
        """A fresh session whose reviews the architect's Stop hook recorded at the turn's end (architect 0.1.21 on),
        shaped like trace d48607db's digest (fresh-session check of 18 December): the session's recording command
        is held, nothing it writes mid-turn reaches the digest beyond the opening line, and the turn ends with a
        WrapUp call and a closing message that points to the cards and answers each finding by id. answers: the
        ids the closing message answers (all, by default); clip_at: cut it there, as the digest does at 1,500
        characters; extra_call: an architect call that failed before review 1, so calls and records don't pair;
        reprompt: after the closing message, the in-lab Stop hook asks once, the session writes nothing, the app asks
        for visible output and the session ends on a one-line summary (trace 9e14e18b, 18 December 4:34 PM)."""
        env = dict(self.env, CLAUDE_CODE_SESSION_ID=sid)
        steps = ["USER: Write a small script and a test, then run /architect:review quick. Then add an option, "
                 "and run /architect:review quick again. Ref: fsc-test-1"]
        for k, r in enumerate(reviews, 1):
            data = {"architect": "0.2.0", "mode": "quick", "focus": "general review",
                    "reviewer": {"model": "sonnet", "effort": "medium"},
                    "findings": [{"id": i, "kind": "tradeoff", "severity": "minor", "confidence": "checked",
                                  "claim": "c", "verdict": "adopt"} for i in r.get("ids", [])],
                    "followup": [{"finding": i, "status": "done"} for i in r.get("followup", [])]}
            self.ops("event", "review.run", "--data", json.dumps(data), env=env)  # the hook's record: no step shows it
            name = "Architect quick review" + (f" {k}" if k > 1 else "")
            steps += ["CALL Bash: write the script and its test", "RESULT: OK",
                      "CALL Skill: architect:review", "RESULT: Launching skill: architect:review",
                      "USER: Base directory for this skill: /x/architect/0.2.0/skills/review" if k == 1 else
                      "USER: Skill /architect:review is already loaded above; instructions unchanged. Arguments: quick",
                      "AGENT: The architect is reviewing the session (quick mode); its report follows when it finishes."]
            if extra_call and k == 1:
                steps += [f"CALL Agent: {name}", "RESULT[ERROR]: The agent stopped before it reported."]
            steps += [f"CALL Agent: {name}",
                      f'RESULT: This agent\'s report was delivered to you as a message from "a{k}" (its '
                      "SubagentHandback call). Read it there; it is not repeated here.",
                      f'EVENT: <agent-message from="a{k}">\n[Subagent hand-back] The text below is the final '
                      "report of a subagent this session delegated to. …[+2593]",
                      "CALL Bash: python3 agentops.py event review.run --data-file /tmp/architect-review.json",
                      "RESULT[ERROR]: PreToolUse:Bash hook error: Not recorded yet, but saved: it will be recorded "
                      "when this turn ends, once your messages answer each of the review's findings by its id. "
                      f"Findings {', '.join(r.get('ids', []))} have no answer in your messages since its report "
                      "arrived. …[+268]"]
        said = [i for r in reviews for i in r.get("ids", [])] if answers is None else answers
        closing = ("The script and its test are done, and all tests pass. Both quick architect reviews ran.\n\n"
                   "**Answers to the review findings**\n\n"
                   'Both reports are in the "Report from subagent" cards above.\n'
                   + "\n".join(f"- **{i}**: adopt. Done." for i in said))
        if clip_at:
            closing = closing[:clip_at] + f" …[+{len(closing) - clip_at}]"
        steps += ['CALL WrapUp: {"recap": "Done; both reviews ran."}',
                  "RESULT: Recorded. Write your closing message now, as the last thing you say this turn.",
                  f"AGENT: {closing}"]
        if reprompt:
            steps += ["USER: Stop hook feedback:\nYour last message reads like a wrap-up: check for open in-lab "
                      "steps. If none does, add nothing. Then stop, without writing anything more.",
                      "USER: [Your previous response had no visible output. Please continue and produce a "
                      "user-visible response.]",
                      "AGENT: Everything you asked for is finished: the script and test are done, both quick reviews "
                      "ran, and all tests pass."]
        subs = [{"agent_type": "architect:architect", "model": "sonnet", "effort": "medium",
                 "description": "Architect quick review" + (f" {k}" if k > 1 else ""),
                 "ran_on": [["claude-sonnet-5-5", "medium", 4]]} for k in range(1, len(reviews) + 1)]
        return self.run_fresh_check(sid, steps, reviews, None, subs)

    def run_fresh_check(self, sid, steps, reviews, plugins, subagents=None, mode=None):
        path = os.path.join(self.tmp, "digest.txt")
        open(path, "w").write("".join(f"[{n}] {s}\n" for n, s in enumerate(steps, 1)))
        digest = self.ops("put", path).stdout.strip()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        trace = {"id": sid, "kind": "session", "host": "cloud", "started": stamp, "updated": stamp, "digest": digest,
                 "plugins": plugins or {"architect@mk": "0.2.0", "agentops@mk": "0.3.0"},
                 "subagents": subagents or [{"agent_type": "architect:architect", "description": "Architect quick review",
                                "model": r.get("model", "sonnet"), "effort": r.get("effort", "medium"),
                                "ran_on": [[f"claude-{r.get('model', 'sonnet')}-5-5", r.get("effort", "medium"), 3]]}
                               for r in reviews]}
        tdir = os.path.join(self.reg, "traces", stamp[:4], stamp[5:7])
        os.makedirs(tdir, exist_ok=True)
        json.dump(trace, open(os.path.join(tdir, sid + ".json"), "w"))
        # what the session should have run: this machine's copy of the marketplace
        mdir = os.path.join(self.home, ".claude", "plugins", "marketplaces", "mk", ".claude-plugin")
        os.makedirs(mdir, exist_ok=True)
        json.dump({"name": "mk", "plugins": [{"name": "architect", "version": "0.2.0"},
                                             {"name": "agentops", "version": "0.3.0"}]},
                  open(os.path.join(mdir, "marketplace.json"), "w"))
        r = self.ops("fresh-check", "--marker", "fsc-test-1", "--no-pull", *(["--mode", mode] if mode else []),
                     check=False)
        return r.returncode, r.stdout + r.stderr

    GRADES = [{"reviewer": "A", "model": "opus", "effort": "high", "findings": 3, "upheld": 2, "overturned": 1,
               "unique_upheld": 1},
              {"reviewer": "B", "model": "fable", "effort": "high", "findings": 2, "upheld": 2, "overturned": 0,
               "unique_upheld": 1}]

    def audit_session(self, audits, grades=GRADES, arbiter_ran=("claude-fable-5-2", "xhigh")):
        """A fresh session that ran audits, recorded by the architect's Stop hook at the turn's end: per audit, the
        two reviewers (Fable, then Opus, at high), each report handed back, then the arbiter (Fable at xhigh), whose
        findings are the record, and a closing message that points to the cards and answers the arbiter's ids."""
        sid = "fresh-audit"
        env = dict(self.env, CLAUDE_CODE_SESSION_ID=sid)
        steps = ["USER: Write a small script and a test, then run /architect:review audit. Then add an option, and "
                 "run /architect:review audit again. Ref: fsc-test-1"]
        subs = []
        for k, r in enumerate(audits, 1):
            data = {"architect": "0.2.0", "mode": "audit", "focus": "general review",
                    "reviewer": {"model": "fable", "effort": "xhigh"},
                    "findings": [{"id": i, "kind": "tradeoff", "severity": "minor", "confidence": "checked",
                                  "claim": "c", "verdict": "adopt"} for i in r.get("ids", [])],
                    "followup": [{"finding": i, "status": "done"} for i in r.get("followup", [])]}
            if grades:
                data["grades"] = grades
            self.ops("event", "review.run", "--data", json.dumps(data), env=env)
            steps += ["CALL Bash: write the script and its test", "RESULT: OK",
                      "CALL Skill: architect:review", "RESULT: Launching skill: architect:review",
                      "USER: Base directory for this skill: /x/architect/0.2.0/skills/review" if k == 1 else
                      "USER: Skill /architect:review is already loaded above; instructions unchanged. Arguments: audit",
                      "AGENT: The architect is auditing the session; its report follows when it finishes.",
                      f"CALL Agent: Audit {k} deep review", f"CALL Agent: Audit {k} second opinion"]
            for name, aid in ((f"Audit {k} deep review", f"f{k}"), (f"Audit {k} second opinion", f"o{k}"),
                              (f"Audit {k} arbiter", f"j{k}")):
                if name.endswith("arbiter"):
                    steps.append(f"CALL Agent: {name}")
                steps += [f'RESULT: This agent\'s report was delivered to you as a message from "{aid}" (its '
                          "SubagentHandback call). Read it there; it is not repeated here.",
                          f'EVENT: <agent-message from="{aid}">\n[Subagent hand-back] The text below is the final '
                          "report of a subagent this session delegated to. …[+2593]"]
            steps += ["CALL Bash: python3 agentops.py event review.run --data-file /tmp/architect-review.json",
                      "RESULT[ERROR]: PreToolUse:Bash hook error: Not recorded yet, but saved: it will be recorded "
                      "when this turn ends. …[+268]"]
            subs += [{"agent_type": "architect:architect", "model": "fable", "effort": "high",
                      "description": f"Audit {k} deep review", "ran_on": [["claude-fable-5-2", "high", 5]]},
                     {"agent_type": "architect:architect", "model": "opus", "effort": "high",
                      "description": f"Audit {k} second opinion", "ran_on": [["claude-opus-5-5", "high", 5]]},
                     {"agent_type": "architect:arbiter", "model": "fable", "effort": "xhigh",
                      "description": f"Audit {k} arbiter", "ran_on": [[*arbiter_ran, 6]]}]
        closing = ("The script and its test are done. Both audits ran.\n\nEach arbiter's report is in its "
                   '"Report from subagent" card; the reviewers\' cards are there for reference.\n\n'
                   "**Executor response**\n" + "\n".join(f"- **{i}**: adopt. Done." for r in audits
                                                         for i in r.get("ids", [])))
        steps += ['CALL WrapUp: {"recap": "Done; both audits ran."}',
                  "RESULT: Recorded. Write your closing message now, as the last thing you say this turn.",
                  f"AGENT: {closing}"]
        return self.run_fresh_check(sid, steps, audits, None, subs, mode="audit")

    def test_fresh_check_passes_two_audits_numbered_graded_and_answered_by_the_arbiters_ids(self):
        code, out = self.audit_session([{"ids": ["R1.C1", "R1.S1"]}, {"ids": ["R2.T1"], "followup": ["R1.C1"]}])
        self.assertIn("ok   review 2 (", out)
        self.assertIn("is numbered 2: findings R2.T1; follows up R1.C1", out)
        self.assertIn("ok   review 1 recorded as audit on fable at xhigh effort; audit wants fable at xhigh", out)
        self.assertIn("ok   review 1 grades its reviewers: A opus at high: 2 of 3 upheld, 1 overturned, 1 unique; "
                      "B fable at high: 2 of 2 upheld, 0 overturned, 1 unique", out)
        self.assertIn("ok   arbiter 'Audit 2 arbiter' asked for fable at xhigh, ran on claude-fable-5-2 at xhigh", out)
        self.assertIn("ok   2 audit(s) started 4 reviewer(s) (2 on fable at high, 2 on opus at high) and 2 arbiter(s)",
                      out)
        self.assertIn("ok   review 1 shown: report handed back; the reply points to its card; answered R1.C1, R1.S1",
                      out)
        self.assertEqual(code, 0, out)
        self.assertTrue(out.rstrip().endswith("PASS"), out)

    def test_fresh_check_fails_an_audit_without_grades_or_with_its_arbiter_on_the_wrong_effort(self):
        code, out = self.audit_session([{"ids": ["R1.C1"]}, {"ids": ["R2.C1"], "followup": ["R1.C1"]}], grades=None,
                                       arbiter_ran=("claude-fable-5-2", "high"))
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL review 1 grades its reviewers: no grades; an audit wants one grade for each of fable at "
                      "high and opus at high", out)
        self.assertIn("FAIL arbiter 'Audit 1 arbiter' asked for fable at xhigh, ran on claude-fable-5-2 at high", out)

    def test_fresh_check_takes_one_outside_opinions_grade_on_top(self):
        outside = {"reviewer": "C", "model": "gpt-oss:120b", "effort": "outside", "findings": 2, "upheld": 1,
                   "overturned": 0, "unique_upheld": 1}
        code, out = self.audit_session([{"ids": ["R1.C1"]}, {"ids": ["R2.C1"], "followup": ["R1.C1"]}],
                                       grades=self.GRADES + [outside])
        self.assertIn("ok   review 1 grades its reviewers:", out)
        self.assertIn("C gpt-oss:120b at outside: 1 of 2 upheld", out)
        code, out = self.audit_session([{"ids": ["R1.C1"]}, {"ids": ["R2.C1"], "followup": ["R1.C1"]}],
                                       grades=self.GRADES + [outside, dict(outside, reviewer="D")])
        # two outside grades: the records these calls add are reviews 3 and 4 of the same session
        self.assertRegex(out, r"FAIL review 3 grades its reviewers: .*; D gpt-oss:120b at outside")

    def test_fresh_check_passes_two_reviews_numbered_shown_and_answered(self):
        code, out = self.fresh_session([{"ids": ["R1.T1"]}, {"ids": ["R2.S1"], "followup": ["R1.T1"]}])
        self.assertEqual(code, 0, out)
        self.assertIn("2 review.run record(s) for session fresh-1, 2 expected", out)
        self.assertIn("is numbered 2: findings R2.S1; follows up R1.T1", out)
        self.assertIn("review 2 shown: report handed back; the reply points to its card; answered R2.S1", out)
        self.assertIn("ran on claude-sonnet-5-5 at medium (3 replies)", out)
        self.assertIn("plugins match", out)
        self.assertTrue(out.rstrip().endswith("PASS"), out)

    def test_fresh_check_marks_its_reviews_as_tests_once(self):
        # a fresh-session check's reviews are tests: left out of `agentops reviews` and metrics, and marked only once
        self.assertEqual(json.loads(self.ops("reviews", "--json").stdout)["summary"]["reviews"], 0)
        code, out = self.fresh_session([{"ids": ["R1.T1"]}, {"ids": ["R2.S1"], "followup": ["R1.T1"]}])
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(self.ops("reviews", "--json").stdout)["summary"]["reviews"], 0)
        self.assertEqual(json.loads(self.ops("metrics", "--json").stdout)["reviews"]["reviews"], 0)
        self.ops("fresh-check", "--marker", "fsc-test-1", "--no-pull", check=False)
        marks = [e for e in (json.load(open(f)) for f in glob.glob(os.path.join(self.reg, "events", "*", "*", "*.json")))
                 if e["type"] == "review.exclude"]
        self.assertEqual(len(marks), 2)
        self.assertTrue(all("fresh-session check (fsc-test-1)" == e["data"]["reason"] for e in marks))

    def test_fresh_check_fails_a_hand_back_recorded_unshown_and_numbered_1_again(self):
        # the bug fixed in architect 0.1.13: the first report, handed back, was recorded with nothing said to the
        # user, and the second review didn't count it
        code, out = self.fresh_session([{"reply": "none"}, {"ids": ["R1.C1"]}])
        self.assertEqual(code, 1, out)
        self.assertIn("is numbered 1, should be 2: findings R1.C1", out)
        self.assertIn("review 1 shown: report handed back; the reply never points to it; nothing said to the user", out)

    def test_fresh_check_fails_a_summary_that_answers_no_finding_by_id(self):
        # the slip architect 0.1.15 addressed: the report summarised in a sentence, its finding never answered
        code, out = self.fresh_session([{"ids": ["R1.T1"]}, {"ids": ["R2.S1"], "reply": "summary"}])
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL review 2 shown: report handed back; the reply never points to it; never answered R2.S1",
                      out)

    def test_fresh_check_fails_stale_plugins_and_the_wrong_reviewer(self):
        code, out = self.fresh_session([{"ids": ["R1.T1"]}, {"ids": ["R2.T1"], "model": "opus", "effort": "high"}],
                                       plugins={"architect@mk": "0.1.0", "agentops@mk": "0.3.0"})
        self.assertEqual(code, 1, out)
        self.assertIn("plugins behind", out)
        self.assertIn("architect 0.1.0 (released 0.2.0)", out)
        self.assertIn("FAIL review 2 recorded as quick on opus at high effort; quick wants sonnet at medium", out)
        self.assertIn("FAIL architect 'Architect quick review' asked for opus at high, ran on claude-opus-5-5", out)

    def test_fresh_check_counts_a_synced_plugin(self):
        # 22 December: fuzz moved from the setup script to claude.ai's sync, and the check failed with "fuzz not
        # installed" on a session that had it
        reviews = [{"ids": ["R1.T1"]}, {"ids": ["R2.T1"]}]
        code, out = self.fresh_session(reviews, plugins={"architect@mk": "0.2.0", "agentops@synced": "0.3.0"})
        self.assertEqual(code, 0, out)

    def test_fresh_check_fails_a_stale_synced_plugin(self):
        code, out = self.fresh_session([{"ids": ["R1.T1"]}, {"ids": ["R2.T1"]}],
                                       plugins={"architect@mk": "0.2.0", "agentops@synced": "0.2.9"})
        self.assertEqual(code, 1, out)
        self.assertIn("agentops 0.2.9 (released 0.3.0)", out)

    def test_fresh_check_passes_a_review_recorded_before_it_is_answered(self):
        # the order the review skill asks for (step 7): the record first, the answer in the turn's closing message. The
        # check still warned about it on 23 December
        code, out = self.fresh_session([{"ids": ["R1.T1"]}, {"ids": ["R2.T1"]}], relay_first=False)
        self.assertEqual(code, 0, out)
        self.assertNotIn("warn", out)
        self.assertTrue(out.rstrip().endswith("PASS"), out)

    def test_fresh_check_with_no_numbers_to_read_is_incomplete(self):
        code, out = self.fresh_session([{}, {}])
        self.assertEqual(code, 2, out)
        self.assertIn("review 1 shown: report handed back; the reply points to its card; says it had no findings", out)
        self.assertIn("has no findings, so its record carries no number", out)
        self.assertTrue(out.rstrip().endswith("INCOMPLETE"), out)

    def test_fresh_check_judges_reviews_the_stop_hook_recorded_by_the_closing_message(self):
        # 18 December: both records were written by the architect's Stop hook, so no step held their event ids, and
        # the check said "its record isn't in the trace digest" for both and ended INCOMPLETE
        code, out = self.stop_hook_session([{"ids": ["R1.S1", "R1.T1"]},
                                            {"ids": ["R2.C1"], "followup": ["R1.S1", "R1.T1"]}])
        self.assertNotIn("isn't in the trace digest", out)
        self.assertIn("ok   review 1 shown: report handed back; the reply points to its card; answered R1.S1, R1.T1",
                      out)
        self.assertIn("ok   review 2 shown: report handed back; the reply points to its card; answered R2.C1", out)
        self.assertEqual(code, 0, out)
        self.assertTrue(out.rstrip().endswith("PASS"), out)

    def test_fresh_check_fails_a_stop_hook_review_the_closing_message_leaves_unanswered(self):
        code, out = self.stop_hook_session([{"ids": ["R1.S1", "R1.T1"]}, {"ids": ["R2.C1"], "followup": ["R1.S1"]}],
                                           answers=["R1.S1", "R2.C1"])
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL review 1 shown: report handed back; the reply points to its card; answered R1.S1; "
                      "never answered R1.T1", out)

    def test_fresh_check_takes_ids_past_the_digests_cut_as_cut_off(self):
        # as on 18 December: the digest kept 1,500 characters of the closing message, which answered review 1's
        # findings by id before the cut, and review 2's after it
        code, out = self.stop_hook_session([{"ids": ["R1.S1", "R1.T1"]}, {"ids": ["R2.C1"], "followup": ["R1.S1"]}],
                                           clip_at=230)
        self.assertIn("ok   review 2 shown: report handed back; the reply points to its card; R2.C1 cut off in the "
                      "digest after answers by id", out)
        self.assertEqual(code, 0, out)

    def test_fresh_check_counts_the_whole_closing_reply_when_a_hook_reprompt_ends_the_turn_on_a_one_liner(self):
        # 18 December 4:34 PM (trace 9e14e18b): the closing message pointed to both cards and answered every id, cut
        # by the digest after R1.S1; then the in-lab Stop hook asked once, the app asked for visible output, and the
        # turn ended on a one-line summary. Only that line was read as the closing message, so review 1 failed.
        reviews = [{"ids": ["R1.C1", "R1.S1", "R1.T1", "R1.T2"]},
                   {"ids": ["R2.S1", "R2.T1"], "followup": ["R1.C1", "R1.S1", "R1.T1", "R1.T2"]}]
        code, out = self.stop_hook_session(reviews, clip_at=232, reprompt=True)
        self.assertIn("ok   review 1 shown: report handed back; the reply points to its card; answered R1.C1, R1.S1; "
                      "R1.T1, R1.T2 cut off in the digest after answers by id", out)
        self.assertIn("ok   review 2 shown", out)
        self.assertEqual(code, 0, out)
        self.assertTrue(out.rstrip().endswith("PASS"), out)

    def test_fresh_check_still_fails_a_closing_reply_that_answers_nothing_before_a_hook_reprompt(self):
        # reading past the re-prompt mustn't turn the one-line summary, or a reply without ids, into answers
        reviews = [{"ids": ["R1.C1", "R1.S1"]}, {"ids": ["R2.S1"], "followup": ["R1.C1", "R1.S1"]}]
        code, out = self.stop_hook_session(reviews, answers=[], reprompt=True)
        self.assertIn("FAIL review 1 shown: report handed back; the reply points to its card; never answered "
                      "R1.C1, R1.S1", out)
        self.assertEqual(code, 1, out)

    def test_fresh_check_pairs_a_stop_hook_record_with_its_report_when_an_architect_call_failed(self):
        # three architect calls for two records: each record goes with the call whose report holds its finding ids
        code, out = self.stop_hook_session([{"ids": ["R1.S1"]}, {"ids": ["R2.C1"], "followup": ["R1.S1"]}],
                                           extra_call=True)
        self.assertIn("ok   review 1 shown: report handed back; the reply points to its card; answered R1.S1", out)
        self.assertEqual(code, 0, out)

    def test_fresh_check_takes_the_session_whose_first_message_holds_the_marker(self):
        # 18 December: the session that had run the check quoted the marker in its own trace, updated later, so a
        # rerun checked that session's real reviews instead, and marked them as tests
        checker = {"id": "checker-1", "kind": "session", "host": "local"}
        path = os.path.join(self.tmp, "checker.txt")
        open(path, "w").write("[1] USER: run the fresh-session check\n"
                              "[2] CALL Bash: agentops fresh-check --marker fsc-test-1\n[3] RESULT: PASS\n")
        checker["digest"] = self.ops("put", path).stdout.strip()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
        checker["updated"] = checker["started"] = stamp
        tdir = os.path.join(self.reg, "traces", stamp[:4], stamp[5:7])
        os.makedirs(tdir, exist_ok=True)
        json.dump(checker, open(os.path.join(tdir, "checker-1.json"), "w"))
        self.ops("event", "review.run", "--data", json.dumps(
            {"architect": "0.2.0", "mode": "standard", "reviewer": {"model": "opus", "effort": "high"},
             "findings": [{"id": "R1.C1", "kind": "correction", "severity": "minor", "confidence": "checked",
                           "claim": "c", "verdict": "adopt"}]}), env=dict(self.env, CLAUDE_CODE_SESSION_ID="checker-1"))
        code, out = self.fresh_session([{"ids": ["R1.T1"]}, {"ids": ["R2.S1"], "followup": ["R1.T1"]}])
        self.assertIn("fresh-session check: session fresh-1", out)
        self.assertEqual(code, 0, out)
        marked = [e["data"]["review"] for e in (json.load(open(f)) for f in
                  glob.glob(os.path.join(self.reg, "events", "*", "*", "*.json"))) if e["type"] == "review.exclude"]
        runs = {e["id"]: e["session"] for e in (json.load(open(f)) for f in
                glob.glob(os.path.join(self.reg, "events", "*", "*", "*.json"))) if e["type"] == "review.run"}
        self.assertEqual(sorted(runs[m] for m in marked), ["fresh-1", "fresh-1"])

    def test_fresh_check_prefers_the_check_prompt_over_a_brief_that_quotes_the_marker_first(self):
        # 18 December: a session briefed to rerun the check had "--marker fsc-…" in its first message, and was updated
        # later than the fresh session, so a rerun picked it: "0 review.run record(s)", FAIL
        brief = {"id": "briefed-1", "kind": "session", "host": "local"}
        path = os.path.join(self.tmp, "briefed.txt")
        open(path, "w").write("[1] USER: Fix the check, then rerun it: agentops fresh-check --marker fsc-test-1\n"
                              "[2] AGENT: On it.\n")
        brief["digest"] = self.ops("put", path).stdout.strip()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
        brief["updated"] = brief["started"] = stamp
        tdir = os.path.join(self.reg, "traces", stamp[:4], stamp[5:7])
        os.makedirs(tdir, exist_ok=True)
        json.dump(brief, open(os.path.join(tdir, "briefed-1.json"), "w"))
        code, out = self.fresh_session([{"ids": ["R1.T1"]}, {"ids": ["R2.S1"], "followup": ["R1.T1"]}])
        self.assertIn("fresh-session check: session fresh-1", out)
        self.assertEqual(code, 0, out)

    def test_fresh_check_waits_for_the_trace(self):
        r = self.ops("fresh-check", "--marker", "never-pushed", "--no-pull", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no trace for 'never-pushed' in the registry yet", r.stderr)

    def test_trace_keeps_what_each_subagent_ran_on(self):
        path = self.write_session("ran-1")
        sub = os.path.join(os.path.dirname(path), "ran-1", "subagents", "agent-1")
        with open(sub + ".jsonl", "a") as f:
            f.write(json.dumps({"type": "assistant", "effort": "medium",
                                "message": {"model": "claude-sonnet-5-5", "content": "x"}}) + "\n")
        json.dump({"agentType": "architect:architect", "description": "review", "model": "sonnet",
                   "effort": "medium"}, open(sub + ".meta.json", "w"))
        self.ops("trace", "--transcript", path, "--cwd", self.tmp)
        s = json.load(open(os.path.join(self.reg, "traces", "2026", "11", "ran-1.json")))["subagents"][0]
        self.assertEqual((s["model"], s["effort"]), ("sonnet", "medium"))  # what it was asked to run on
        self.assertEqual(s["ran_on"], [["claude-x", "?", 3], ["claude-sonnet-5-5", "medium", 1]])  # what it ran on


import re  # noqa: E402  (here, not in the import line above, so this file merges cleanly with other agentops changes)


class StalePlugins(unittest.TestCase):
    """Sessions whose process started before a plugin's last update still run the older version."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sessions = os.path.join(self.tmp, ".claude", "sessions")
        os.makedirs(self.sessions)
        os.makedirs(os.path.join(self.tmp, ".claude", "plugins"))
        self.env = dict(os.environ, HOME=self.tmp, USERPROFILE=self.tmp, PYTHONUTF8="1",
                        AGENTOPS_HOME=os.path.join(self.tmp, ".agentops"))
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)
        self.live = []
        self.addCleanup(lambda: [(p.kill(), p.wait()) for p in self.live])

    def installed(self, **plugins):
        """plugins: name=(version, minute of the hour its last update came)"""
        d = {f"{n}@m": [{"scope": "user", "version": v, "lastUpdated": f"2026-12-23T10:{m:02d}:00.500Z"}]
             for n, (v, m) in plugins.items()}
        d["local@m"] = [{"scope": "project", "version": "9", "lastUpdated": "2026-12-23T10:59:00Z"}]
        with open(os.path.join(self.tmp, ".claude", "plugins", "installed_plugins.json"), "w") as f:
            json.dump({"version": 2, "plugins": d}, f)

    def session(self, sid, minute, name=None, pid=None, entrypoint="cli"):
        if pid is None:
            p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            self.live.append(p)
            pid = p.pid
        started = dt.datetime(2026, 12, 23, 10, minute, tzinfo=dt.timezone.utc).timestamp()
        with open(os.path.join(self.sessions, f"{pid}.json"), "w") as f:
            json.dump({"pid": pid, "sessionId": sid, "startedAt": int(started * 1000), "name": name or sid,
                       "kind": "interactive", "status": "idle",
                       "entrypoint": entrypoint}, f)

    def prompt(self, sid):
        r = subprocess.run([sys.executable, TOOL, "hook", "prompt"], input=json.dumps({"session_id": sid}),
                           capture_output=True, text=True, encoding="utf-8", env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        if not r.stdout:
            return None
        answer = json.loads(r.stdout)
        self.assertEqual(answer["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn(answer["systemMessage"], answer["hookSpecificOutput"]["additionalContext"])
        return answer["systemMessage"]

    def test_a_session_behind_is_told_once_per_update(self):
        self.installed(agentops=("0.1.2", 20), fuzz=("0.1.0", 5))
        self.session("old", 10)
        said = self.prompt("old")
        self.assertIn("agentops 0.1.2", said)
        self.assertNotIn("fuzz", said)   # updated before it started
        self.assertNotIn("local", said)  # a project's plugin
        self.assertIsNone(self.prompt("old"))
        self.installed(agentops=("0.1.3", 30), fuzz=("0.1.0", 5))
        self.assertIn("agentops 0.1.3", self.prompt("old"))

    def test_other_open_sessions_are_named_once_per_session(self):
        self.installed(agentops=("0.1.2", 20))
        self.session("new", 40)
        self.session("newer", 45)
        for k in range(7):
            self.session(f"old{k}", 10, name=f"job {k}")
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        self.session("closed", 10, name="closed one", pid=gone.pid)
        said = self.prompt("new")
        self.assertIn("7 other open terminal session(s)", said)
        self.assertIn("and 2 more", said)
        self.assertNotIn("this session", said)
        self.assertNotIn("closed one", said)
        self.assertIsNone(self.prompt("new"))  # already said in this session
        self.assertIn("7 other open terminal session(s)", self.prompt("newer"))  # one session's prompt doesn't use it up
        r = subprocess.run([sys.executable, TOOL, "stale"], capture_output=True, text=True, encoding="utf-8",
                           env=self.env)
        self.assertEqual(r.stdout.count("without agentops 0.1.2"), 7, r.stdout + r.stderr)

    def test_a_desktop_session_is_never_behind(self):
        # the app reloads an open session's plugins after an update; only a terminal session keeps the old ones
        self.installed(agentops=("0.1.2", 20))
        self.session("app", 10, entrypoint="claude-desktop")
        self.session("app2", 10, entrypoint="claude-desktop")
        self.assertIsNone(self.prompt("app"))
        r = subprocess.run([sys.executable, TOOL, "stale"], capture_output=True, text=True, encoding="utf-8",
                           env=self.env)
        self.assertIn("no terminal session", r.stdout, r.stderr)

    def test_nothing_to_say(self):
        self.assertIsNone(self.prompt("x"))  # no records at all
        self.installed(agentops=("0.1.2", 20))
        self.session("new", 40)
        with open(os.path.join(self.sessions, "1.json"), "w") as f:
            f.write("not json")
        self.assertIsNone(self.prompt("new"))


class LockTest(unittest.TestCase):
    """The registry lock, on every OS (fcntl on macOS and Linux, msvcrt on Windows): one holder at a time."""

    def test_a_second_process_waits_for_the_first(self):
        home = tempfile.mkdtemp()
        log = os.path.join(home, "order.log")
        code = textwrap.dedent("""\
            import sys, time
            sys.path.insert(0, sys.argv[1])
            import agentops
            with agentops.Lock(None):
                open(sys.argv[2], "a").write(sys.argv[3] + " in\\n")
                time.sleep(float(sys.argv[4]))
                open(sys.argv[2], "a").write(sys.argv[3] + " out\\n")
            with agentops.Lock(None):  # taken again once let go
                pass
            """)
        env = dict(os.environ, AGENTOPS_HOME=os.path.join(home, ".agentops"))
        first = subprocess.Popen([sys.executable, "-c", code, HERE, log, "A", "1.5"], env=env)
        for _ in range(100):
            if os.path.exists(log):
                break
            time.sleep(0.05)
        second = subprocess.run([sys.executable, "-c", code, HERE, log, "B", "0"], env=env, timeout=60)
        self.assertEqual((first.wait(60), second.returncode), (0, 0))
        self.assertEqual(open(log).read().split("\n")[:4], ["A in", "A out", "B in", "B out"])


class FreshCheckRules(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, HERE)
        import agentops
        self.ops = agentops

    def test_review_modes_match_the_architect_skill(self):
        # the check's table of each mode's model and effort must say what the review skill says
        skill = os.path.join(HERE, "..", "..", "..", "..", "architect", "skills", "review", "SKILL.md")
        if not os.path.exists(skill):
            self.skipTest("the architect plugin isn't next to this one")
        text = open(skill).read()
        rows = re.findall(r'^\s*\| (\w+) \|[^|]*\| `model: "(\w+)"`, `effort: "(\w+)"`', text, re.M)
        self.assertEqual({m for m, _, _ in rows}, set(self.ops.REVIEW_MODES))
        for mode, model, effort in rows:
            self.assertIn((model, effort), self.ops.REVIEW_MODES[mode])
        # the second opinion's and the arbiter's calls are in the file only deep reviews and audits read
        more = open(os.path.join(os.path.dirname(skill), "deep-and-audit.md")).read()
        second = re.search(r'Start a second architect .*?`model: "(\w+)"`, `effort: "(\w+)"`', more, re.S)
        self.assertEqual({second.groups()}, self.ops.REVIEW_MODES["deep"] - {("fable", "high")})
        started = re.search(r'`subagent_type: "architect:arbiter"`.*?`model: "(\w+)"`, `effort: "(\w+)"`', more, re.S)
        self.assertEqual(started.groups(), self.ops.ARBITER)
        # an audit: deep's two reviewers, then the arbiter, whose model and effort its agent file sets too
        self.assertEqual(self.ops.REVIEW_MODES["audit"], self.ops.REVIEW_MODES["deep"] | {self.ops.ARBITER})
        arbiter = re.search(r'the arbiter on `model: "(\w+)"`, `effort: "(\w+)"`', text)
        self.assertEqual(arbiter.groups(), self.ops.ARBITER)
        agent = open(os.path.join(os.path.dirname(skill), "..", "..", "agents", "arbiter.md")).read()
        self.assertEqual(re.findall(r"^(?:model|effort): (\w+)$", agent, re.M), list(self.ops.ARBITER))
        # read-only, with no shell: it can't run digest.py --audit-key, and the blind hook covers what it reads
        self.assertEqual(re.search(r"^tools: (.*)$", agent, re.M).group(1), "Read, Grep, Glob")

    def test_parse_repo_takes_github_and_a_cloud_sessions_proxy(self):
        cases = {"https://github.com/me/tools.git": "me/tools", "https://github.com/me/tools": "me/tools",
                 "git@github.com:me/tools.git": "me/tools", "ssh://git@github.com/me/tools": "me/tools",
                 "https://x-access-token:t@github.com/me/tools.git": "me/tools",
                 "http://local_proxy@127.0.0.1:43211/git/me/tools": "me/tools",
                 "http://local_proxy@127.0.0.1:43211/git/me/tools.git\n": "me/tools",
                 "https://gitlab.com/me/tools.git": None, "http://127.0.0.1:43211/me/tools": None,
                 "https://github.com.evil.example/me/tools": None, "": None, None: None}
        for url, want in cases.items():
            self.assertEqual(self.ops.parse_repo(url), want, url)
        # loopguard names the repo of each loop it records with its own copy of this rule: the two must agree, or
        # metrics would count one repo under two names
        lg = os.path.join(HERE, "..", "..", "..", "..", "loopguard", "scripts")
        if not os.path.exists(os.path.join(lg, "loopguard.py")):
            self.skipTest("the loopguard plugin isn't next to this one")
        sys.path.insert(0, lg)
        import loopguard
        for url in cases:
            self.assertEqual(loopguard.parse_repo(url), self.ops.parse_repo(url), url)

    def test_reviews_are_ordered_by_their_numbers_not_by_when_they_were_saved(self):
        # 22 December, session 71a4bdfc: review 1's record was held until the turn's end, so review 2's, with no
        # finding to hold, was saved first, and the check failed both numberings
        def record(eid, findings, followup):
            return {"id": eid, "at": eid, "data": {"mode": "quick", "findings": findings, "followup": followup,
                                                   "reviewer": {"model": "sonnet", "effort": "medium"}}}
        second = record("20261223T014404819218-6d0abf3c", [], [{"finding": "R1.T1", "status": "still open"}])
        first = record("20261223T014412284891-dbbaceb5", [{"id": "R1.T1"}], [])
        lines = [f"{s} {t}" for s, t in self.ops.fresh_check({"id": "s"}, "", [second, first])]
        self.assertIn("ok review 1 (20261223T014412284891-dbbaceb5) is numbered 1: findings R1.T1", lines)
        self.assertIn("ok review 2 (20261223T014404819218-6d0abf3c) has no findings; its follow-ups on review 1 show "
                      "it counted it; follows up R1.T1", lines)

    def test_digest_steps_keep_a_quoted_step_number_inside_its_step(self):
        steps = self.ops.digest_steps("[1] AGENT: see\n[3] quoted from the report\n[2] RESULT[ERROR]: no\n")
        self.assertEqual([(n, k) for n, k, _ in steps], [(1, "AGENT"), (2, "RESULT")])
        self.assertIn("[3] quoted", steps[0][2])


if __name__ == "__main__":
    unittest.main()
