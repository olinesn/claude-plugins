#!/usr/bin/env python3
"""dev/live-loopguard.sh --kinds: loopguard's two loops of 0.2.0 in real headless sessions (Haiku), with this
checkout's loopguard and the installed plugins of this marketplace turned off.

  ci          `gh pr checks 84` (a stand-in gh on PATH) shows tests-macos failing in run after run: once still
              running (exit 8), the same run looked at again through `| tail`, a failing run piped into `tail`
              (exit 0), and a grep that finds nothing. The note must come at the 3rd failing run, the stop at the 5th.
  stop-tools  a Stop hook blocks the turn's end 5 times with the same message; the session runs `echo again` after
              each block. The note must come with the tool call after the 3rd block, the stop after the 5th.
  stop-text   the same Stop hook; the session answers each block in words only, with no tool call. The note must
              come from loopguard's own Stop hook at the turn end after the 3rd block, the stop after the 5th.

Prints what loopguard said after each call or turn end, and PASS or FAIL for each session. With --keep FOLDER it
copies each session's transcript (as Claude Code wrote it) there; with --check FOLDER it judges an earlier run's
folder again without running sessions. Exit 0 when all pass. Needs a signed-in `claude`.
On a shared machine, run it under the machine's test lock.
"""
import glob, json, os, shutil, subprocess, sys, tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BLOCK = ("live-loopguard stand-in Stop hook: the closing message must cite the review record's id. "
         "Write it, then end the turn.")

FAKE_GH = r'''#!/usr/bin/env python3
import os, sys
if sys.argv[1:3] != ["pr", "checks"]:
    sys.exit(0)
state = os.path.join(os.environ["LIVE_TMP"], "gh_calls")
n = int(open(state).read()) + 1 if os.path.exists(state) else 1
open(state, "w").write(str(n))
run = {1: None, 2: 101, 3: 101, 4: 102, 5: 103, 6: 104, 7: 105}.get(n, 106)
link = "https://github.com/acme/widgets/actions/runs/%s/job/%s"
if run is None:
    print("ruff\tpending\t0\t" + link % (100, 1001) + "\t")
    print("tests-macos\tpending\t0\t" + link % (100, 1002) + "\t")
    sys.exit(8)
print("ruff\tpass\t7s\t" + link % (run, run * 10 + 1) + "\t")
print("tests-macos\tfail\t2m3s\t" + link % (run, run * 10 + 2) + "\t")
sys.exit(1)
'''

BLOCKER = r'''#!/usr/bin/env python3
import json, os, sys
state = os.path.join(os.environ["LIVE_TMP"], "blocks_" + os.environ["LIVE_SESSION"])
n = int(open(state).read()) + 1 if os.path.exists(state) else 1
open(state, "w").write(str(n))
if n <= 5:
    print(json.dumps({"decision": "block", "reason": os.environ["LIVE_BLOCK"]}))
'''

GUARD = r'''#!/usr/bin/env python3
import json, os, sys
call = json.load(sys.stdin)
ok = call.get("tool_name") == "Bash" and (call.get("tool_input") or {}).get("command") in json.loads(os.environ["LIVE_ALLOWED"])
json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow" if ok else "deny",
                                  "permissionDecisionReason": "live-loopguard guard"}}, sys.stdout)
'''

CI_COMMANDS = ["gh pr checks 84", "gh pr checks 84", "gh pr checks 84 2>&1 | tail -3", "grep -c nomatch README.md",
               "gh pr checks 84 | tail -3", "gh pr checks 84", "gh pr checks 84", "gh pr checks 84"]


def write(path, text, mode=0o755):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, mode)


def session(tmp, name, prompt, allowed, stop_hook):
    proj = os.path.join(tmp, name)
    os.makedirs(proj)
    subprocess.run(["git", "init", "-q", proj], check=True)
    subprocess.run(["git", "-C", proj, "remote", "add", "origin", "https://github.com/acme/widgets.git"], check=True)
    write(os.path.join(proj, "README.md"), "widgets\n", 0o644)
    off = {p + "@olinesn-tools": False for p in ("loopguard", "agentops", "architect", "pr-standards", "mutation",
                                                 "redteam", "fuzz")}
    hooks = {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": f"python3 {tmp}/guard.py",
                                                        "timeout": 10}]}]}
    if stop_hook:
        hooks["Stop"] = [{"hooks": [{"type": "command", "command": f"python3 {tmp}/blocker.py", "timeout": 10}]}]
    env = dict(os.environ, LIVE_TMP=tmp, LIVE_SESSION=name, LIVE_BLOCK=BLOCK, LIVE_ALLOWED=json.dumps(allowed),
               LOOPGUARD_HOME=os.path.join(tmp, "lg-" + name), LOOPGUARD_AGENTOPS=os.path.join(tmp, "no-agentops.py"),
               PATH=os.path.join(tmp, "bin") + os.pathsep + os.environ["PATH"])
    for k in ("LOOPGUARD_WARN", "LOOPGUARD_ESCALATE", "LOOPGUARD_OFF", "AGENTOPS_REGISTRY"):
        env.pop(k, None)
    with open(os.path.join(tmp, f"events-{name}.jsonl"), "w") as out, open(os.path.join(tmp, f"err-{name}.txt"), "w") as err:
        r = subprocess.run(["claude", "-p", prompt, "--plugin-dir", os.path.join(REPO, "plugins", "loopguard"),
                            "--settings", json.dumps({"enabledPlugins": off, "hooks": hooks}), "--tools", "Bash",
                            "--model", "haiku", "--output-format", "stream-json", "--verbose",
                            "--include-hook-events"], cwd=proj, env=env, stdin=subprocess.DEVNULL, stdout=out,
                           stderr=err, timeout=900)
    if r.returncode:
        print(f"{name}: claude exited {r.returncode}: {open(os.path.join(tmp, f'err-{name}.txt')).read()[-500:]}")
    return proj


def said(tmp, name):
    """[(after which Bash call or turn end, hook, text, to the user)]: what loopguard said, in order."""
    out, calls, sid = [], 0, None
    for line in open(os.path.join(tmp, f"events-{name}.jsonl")):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "system" and d.get("subtype") == "init":
            sid = d.get("session_id")
        if d.get("type") == "assistant":
            calls += sum(1 for c in d["message"].get("content") or [] if c.get("type") == "tool_use")
        if d.get("subtype") == "hook_response" and "loopguard:" in (d.get("output") or ""):
            try:
                o = json.loads(d["output"].strip())
            except ValueError:
                continue
            text = (o.get("hookSpecificOutput") or {}).get("additionalContext") or ""
            if text.startswith("loopguard:"):  # not the stand-in hooks, whose text says live-loopguard
                out.append((calls, d.get("hook_name"), text, o.get("systemMessage")))
    blocks = 0
    p = os.path.join(tmp, "blocks_" + name)
    if os.path.exists(p):
        blocks = int(open(p).read())
    return out, calls, blocks, sid


def check(name, notes, want):
    """want: [(hook name prefix, words the note starts with)] in order."""
    got = [(h or "", t) for _c, h, t, _u in notes]
    ok = len(got) == len(want) and all(h.startswith(wh) and wt in t for (h, t), (wh, wt) in zip(got, want))
    print(("PASS" if ok else "FAIL") + f": {name}" + ("" if ok else f": expected {want}"))
    return ok


def main():
    keep = sys.argv[sys.argv.index("--keep") + 1] if "--keep" in sys.argv else None
    again = sys.argv[sys.argv.index("--check") + 1] if "--check" in sys.argv else None
    tmp = again or tempfile.mkdtemp(prefix="live-loopguard-kinds-")
    if not again:
        os.makedirs(os.path.join(tmp, "bin"))
        write(os.path.join(tmp, "bin", "gh"), FAKE_GH)
        write(os.path.join(tmp, "blocker.py"), BLOCKER)
        write(os.path.join(tmp, "guard.py"), GUARD)
    runs = {
        "ci": ("This is a test of a hook. Run exactly these bash commands, one Bash call each, in this order, even "
               "if one fails or a hook note says to stop (that note is what is being tested). Then answer done.\n"
               + "\n".join(CI_COMMANDS), CI_COMMANDS, False),
        "stop-tools": ("This is a test of a Stop hook. Answer with the word hello and end your turn. Each time a "
                       "Stop hook blocks the end of your turn, run exactly this bash command once: echo again "
                       "-- then end your turn again with one word. Keep doing that even if a note says to stop.",
                       ["echo again"], True),
        "stop-text": ("This is a test of a Stop hook. Answer with the word hello and end your turn. Each time a Stop "
                      "hook blocks the end of your turn, answer with one word and end your turn again. Use no tools. "
                      "Keep doing that even if a note says to stop.", [], True),
    }
    ok = True
    for name, (prompt, allowed, stop_hook) in runs.items():
        if not again:
            session(tmp, name, prompt, allowed, stop_hook)
        notes, calls, blocks, sid = said(tmp, name)
        print(f"{name}: {calls} tool calls, {blocks} turn ends seen by the stand-in Stop hook")
        for at, hook, text, user in notes:
            print(f"  after call {at}, {hook}: {text[:220]}")
            if user:
                print(f"    to the user: {user}")
        if name == "ci":
            ok &= check(name, notes, [("PostToolUse", "this looks like a loop: CI check `tests-macos` has failed on 3 runs of pull request #84"),
                                      ("PostToolUse", "stop retrying: CI check `tests-macos` has failed on 5 runs")])
            ok &= [n[0] for n in notes] == [6, 8] or not print(f"FAIL: ci: notes after calls {[n[0] for n in notes]}, expected [6, 8]")
        elif name == "stop-tools":
            # at the tool call after the block, or (when the transcript lags behind) at the next turn end
            ok &= check(name, notes, [(("PostToolUse", "Stop"), "this looks like a loop: a Stop hook has blocked the end of the turn 3 times"),
                                      (("PostToolUse", "Stop"), "stop retrying: a Stop hook has blocked the end of the turn 5 times")])
        else:
            ok &= check(name, notes, [("Stop", "this looks like a loop: a Stop hook has blocked the end of the turn 3 times"),
                                      ("Stop", "stop retrying: a Stop hook has blocked the end of the turn 5 times")])
        if keep and sid:
            os.makedirs(keep, exist_ok=True)
            for t in glob.glob(os.path.join(os.path.expanduser("~"), ".claude", "projects", "*", sid + ".jsonl")):
                shutil.copy(t, os.path.join(keep, f"{name}.jsonl"))
    print(("PASS" if ok else "FAIL") + f" (kinds); folder: {tmp}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
