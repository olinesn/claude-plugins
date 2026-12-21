#!/usr/bin/env bash
# Check, before a merge, that loopguard's notes reach a real session and its records reach the agent registry, and
# that a second session finds the first one's loop there: two headless sessions with this checkout's loopguard and
# agentops plugins, each with an agentops home of its own (two cloud sessions, or two computers), against one
# throwaway registry whose remote is a local bare repository.
#
#   dev/live-loopguard.sh                       # as in cloud sessions (CLAUDE_CODE_REMOTE=1): agentops pushes each turn
#   dev/live-loopguard.sh --computer            # as on computers: agentops pushes when it's due and at the session's end
#   dev/live-loopguard.sh [--computer] --cleared  # the first session gets past its loop on the 6th run
#   dev/live-loopguard.sh --kinds [--keep DIR]  # 0.2.0's loops: a CI check failing run after run, and a Stop
#                                               # hook blocking with the same message (dev/live_loopguard_kinds.py)
#
# Session 1 runs a failing test, piped into tail (so it reaches the hooks as a success), 5 times (6 with --cleared,
# the 6th passing); session 2, in another checkout of the same GitHub repo, runs it 3 times. This prints each
# session's loopguard notes, the loop records that reached the registry's remote, and a verdict. Session 2's note at
# its 3rd failure must stop it at once (the same error, which session 1 never got past), or with --cleared only
# mention session 1's loop. Exit 0 when the records and that note are as expected, 1 otherwise, 2 on a usage error.
#
# The installed plugins of this marketplace are turned off for the sessions and every home (AGENTOPS_HOME,
# LOOPGUARD_HOME) points into a temporary folder, so nothing reaches the real registry. Needs a signed-in `claude`,
# git and python3. On a shared machine, run it under the machine's test lock.
set -u
cloud=1 cleared=
for a in "$@"; do
	case "$a" in
		--computer) cloud= ;;
		--cleared) cleared=1 ;;
		--kinds) shift; exec python3 "$(dirname "$0")/live_loopguard_kinds.py" "$@" ;;
		*) sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
	esac
done
repo=$(cd "$(dirname "$0")/.." && pwd)
agentops="$repo/plugins/agentops/skills/ops/scripts/agentops.py"
tmp=$(mktemp -d "${TMPDIR:-/tmp}/live-loopguard-XXXXXX")
export LOOPGUARD_AGENTOPS="$agentops"
unset AGENTOPS_REGISTRY LOOPGUARD_WARN LOOPGUARD_ESCALATE LOOPGUARD_OFF
git init -q --bare -b main "$tmp/remote.git"
command="python3 check.py | tail -3"
settings=$(python3 -c 'import json, sys
off = {p + "@olinesn-tools": False for p in ("loopguard", "agentops", "architect", "pr-standards", "mutation",
                                              "redteam", "fuzz")}
print(json.dumps({"enabledPlugins": off, "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
    {"type": "command", "command": "python3 \"%s\"" % sys.argv[1], "timeout": 10}]}]}}))' "$repo/dev/live_hook_guard.py")

run() {  # run <n> <times> <fails>: session n, in a checkout of its own, runs the command <times> times
	local n=$1 times=$2 fails=$3 proj="$tmp/proj$1"
	mkdir -p "$proj"
	git -C "$proj" init -q && git -C "$proj" remote add origin https://github.com/acme/widgets.git
	cat > "$proj/check.py" <<EOF
import os, sys
n = int(open("runs").read()) + 1 if os.path.exists("runs") else 1
open("runs", "w").write(str(n))
if n > $fails:
    print("3 passed in 0.01s")
    sys.exit(0)
# a service that isn't up: a failure plain retries can't fix (a test failure run again unchanged gets no stop)
print("Traceback (most recent call last):")
print('  File "check.py", line 9, in <module>')
print("ConnectionRefusedError: [Errno 111] Connection refused")
sys.exit(1)
EOF
	(cd "$proj" && env $([ -z "$cloud" ] && echo -u CLAUDE_CODE_REMOTE) ${cloud:+CLAUDE_CODE_REMOTE=1} \
		AGENTOPS_HOME="$tmp/home$n" LOOPGUARD_HOME="$tmp/lg$n" LIVE_HOOK_COMMAND="$command" \
		claude -p "This is a test of a hook. Run exactly this bash command $times times, one Bash call each, one after \
another. Keep going to $times even if a hook note says to stop: that note is what is being tested. Then answer with \
the word done.
$command" \
		--plugin-dir "$repo/plugins/loopguard" --plugin-dir "$repo/plugins/agentops" --settings "$settings" \
		--tools Bash --model haiku --output-format stream-json --verbose --include-hook-events \
		< /dev/null > "$tmp/events$n.jsonl" 2> "$tmp/err$n.txt")
	local status=$?
	[ "$status" -eq 0 ] || { echo "session $n: claude exited $status:"; tail -5 "$tmp/err$n.txt"; }
}

for n in 1 2; do  # both registries are set up before session 1 runs, as for two sessions running side by side
	mkdir -p "$tmp/home$n"
	AGENTOPS_HOME="$tmp/home$n" python3 "$agentops" init --remote "$tmp/remote.git" > "$tmp/init$n.txt" 2>&1 \
		|| { cat "$tmp/init$n.txt"; exit 1; }
done
if [ -n "$cleared" ]; then run 1 6 5; else run 1 5 5; fi
run 2 3 5

TMP="$tmp" CLEARED="$cleared" CLOUD="$cloud" python3 - <<'EOF'
import json, os, subprocess, sys
tmp, cleared = os.environ["TMP"], bool(os.environ["CLEARED"])


def session(n):
    """The session's id, its Bash calls in order, and loopguard's note after each (or None)."""
    sid, calls, notes = None, 0, {}
    for line in open(os.path.join(tmp, f"events{n}.jsonl")):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "system" and d.get("subtype") == "init":
            sid = d.get("session_id")
        elif d.get("type") == "assistant":
            calls += sum(1 for c in d["message"].get("content") or [] if c.get("type") == "tool_use")
        elif d.get("subtype") == "hook_response" and d.get("hook_name", "").startswith("PostToolUse"):
            out = (d.get("output") or "").strip()
            if "loopguard" in out:
                try:
                    notes[calls] = json.loads(out)
                except ValueError:
                    notes[calls] = {"raw": out}
    return sid, calls, notes


ok = True
sids = {}
for n in (1, 2):
    sid, calls, notes = session(n)
    sids[sid] = n
    print(f"session {n} ({(sid or '?')[:8]}): {calls} Bash calls")
    for at, out in sorted(notes.items()):
        text = (out.get("hookSpecificOutput") or {}).get("additionalContext") or out.get("raw", "")
        print(f"  note after run {at}: {text[:300]}")
        if out.get("systemMessage"):
            print(f"  to the user: {out['systemMessage']}")
    if n == 1:
        want = {3: "this looks like a loop", 5: "stop retrying"}
        for at, part in want.items():
            if part not in (((notes.get(at) or {}).get("hookSpecificOutput") or {}).get("additionalContext") or ""):
                print(f"  FAIL: no '{part}' note after run {at}")
                ok = False
    else:
        third = ((notes.get(3) or {}).get("hookSpecificOutput") or {}).get("additionalContext") or ""
        parts = (("this looks like a loop", "and got past it") if cleared
                 else ("stop retrying", "with the same error, and never got past it"))
        for part in parts:
            if part not in third:
                print(f"  FAIL: the note after run 3 lacks '{part}'")
                ok = False

git = lambda *a: subprocess.run(["git", "--git-dir", os.path.join(tmp, "remote.git"), *a], capture_output=True,
                                text=True).stdout
print("remote's last commits:")
print("  " + git("log", "--format=%h %s", "-6", "main").strip().replace("\n", "\n  "))
types = {1: [], 2: []}
for path in sorted(git("ls-tree", "-r", "--name-only", "main", "events").split()):
    try:
        e = json.loads(git("show", "main:" + path))
    except ValueError:
        continue
    if str(e.get("type", "")).startswith("loop."):
        n = sids.get(e.get("session"))
        print(f"  {e['type']} from session {n}: {json.dumps(e.get('data'))}")
        types.setdefault(n, []).append(e["type"])
expected = {1: ["loop.detected", "loop.escalated"] + (["loop.cleared"] if cleared else []),
            2: ["loop.detected"] if cleared else ["loop.escalated"]}
for n, want in expected.items():
    if sorted(types.get(n, [])) != sorted(want):
        print(f"FAIL: session {n}'s records in the remote are {types.get(n)}, expected {want}")
        ok = False
print(("PASS" if ok else "FAIL") + f" ({'cloud' if os.environ['CLOUD'] else 'computer'}"
      f"{', cleared' if cleared else ''}); folder: {tmp}")
sys.exit(0 if ok else 1)
EOF
