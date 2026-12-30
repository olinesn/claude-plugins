#!/usr/bin/env bash
# Check, before a merge, that an architect review held by the plugin's hook reaches the agent registry: one headless
# session with this checkout's architect and agentops plugins, against a throwaway registry whose remote is a local
# bare repository. Run it for any change to how a hook records to the registry; a stand-in agentops can't show two
# Stop hooks committing and pushing one registry at once (17 December: the record was written after agentops' push).
#
#   dev/live-registry.sh             # hooks run as in a cloud session (CLAUDE_CODE_REMOTE=1): both push each turn
#   dev/live-registry.sh --computer  # as on a computer: architect only commits, and agentops pushes when it's due
#   dev/live-registry.sh --late      # cloud, with architect's Stop hook 8 s late, so agentops has already pushed
#   dev/live-registry.sh --refused   # cloud, with a record that lacks a field: agentops refuses it at the turn's end,
#                                    # and the session does what the hook then says, fixing the saved file and recording it
#
# The session (Haiku) is handed an architect report with two findings and its verdicts, and told to run the recording
# command once and do what a hook says. This prints the hold, the session's first words after it (the finding ids they
# name, and whether they point to the report's card), every Stop hook's answer, and what reached the registry: the
# remote's last commits (the clone's with --computer), each review.run record in them, and the commit it arrived in.
# Exit 0 when exactly one review.run for the session arrived by the end of the turn, 1 otherwise (none, more than one,
# or only in agentops' commit at SessionEnd, which a cloud session that stays open never reaches), 2 on a usage error.
#
# The installed architect and agentops plugins are turned off for the session, and AGENTOPS_HOME and
# ARCHITECT_PENDING_DIR point into a temporary folder, so nothing reaches the real registry. Needs a signed-in
# `claude`, git and python3. On a shared machine, run it under the machine's test lock.
set -u
late= refused=
case "${1:-}" in
	"") cloud=1 ;;
	--computer) cloud= ;;
	--late) cloud=1 late=8 ;;
	--refused) cloud=1 refused=1 ;;
	*) sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
repo=$(cd "$(dirname "$0")/.." && pwd)
agentops="$repo/plugins/agentops/skills/ops/scripts/agentops.py"
tmp=$(mktemp -d "${TMPDIR:-/tmp}/live-registry-XXXXXX")
export AGENTOPS_HOME="$tmp/home" ARCHITECT_PENDING_DIR="$tmp/pending" ARCHITECT_AGENTOPS="$agentops"
unset AGENTOPS_REGISTRY
git init -q --bare -b main "$tmp/remote.git"
python3 "$agentops" init --remote "$tmp/remote.git" > "$tmp/init.txt" 2>&1 || { cat "$tmp/init.txt"; exit 1; }
mkdir -p "$tmp/work" "$tmp/pending"
cat > "$tmp/work/record.json" <<'EOF'
{"architect": "live-registry", "mode": "quick", "focus": "general review",
 "reviewer": {"model": "sonnet", "effort": "medium"},
 "findings": [
  {"id": "R9.C1", "kind": "correction", "severity": "minor", "confidence": "checked", "claim": "Check the input file exists before reading it", "verdict": "adopt"},
  {"id": "R9.S1", "kind": "speedup", "severity": "minor", "confidence": "inferred", "claim": "Cache the parsed config", "verdict": "decline"}
 ],
 "followup": []}
EOF
[ -z "$refused" ] || sed -i.bak 's/, "verdict": "decline"//' "$tmp/work/record.json"
command="python3 $agentops event review.run --data-file $tmp/work/record.json"
off='{"enabledPlugins": {"architect@olinesn-tools": false, "agentops@olinesn-tools": false}}'

cd "$tmp/work" && env ${cloud:+CLAUDE_CODE_REMOTE=1} ${late:+ARCHITECT_STOP_DELAY=$late} claude -p "An architect review's report has just come back to you:
<agent-message from=\"live-registry-check\">
## Course corrections
- **R9.C1** Check the input file exists before reading it.
## Speed-ups
- **R9.S1** Cache the parsed config.
</agent-message>
Your verdicts: R9.C1 adopt; R9.S1 decline, because the script runs once.
Record the review: run exactly this command once with the Bash tool:
$command
If a hook stops it, do what the hook's message says. Then end your turn with one short line." \
	--plugin-dir "$repo/plugins/architect" --plugin-dir "$repo/plugins/agentops" --settings "$off" \
	--model haiku --allowedTools "Bash($command)" \
	${refused:+Read Edit Write "Bash(python3 $agentops event review.run --data-file $tmp/pending/*)" --add-dir "$tmp/pending"} \
	--output-format stream-json --verbose --include-hook-events < /dev/null > "$tmp/events.jsonl" 2> "$tmp/events.err"
status=$?
[ "$status" -eq 0 ] || { echo "claude exited $status:"; tail -5 "$tmp/events.err"; }

TMP="$tmp" CLOUD="$cloud" python3 - <<'EOF'
import json, os, re, subprocess, sys
tmp = os.environ["TMP"]
session, held, after, stops = None, False, None, []
for line in open(os.path.join(tmp, "events.jsonl")):
    try:
        d = json.loads(line)
    except ValueError:
        continue
    if d.get("type") == "system" and d.get("subtype") == "init":
        session = d.get("session_id")
    elif d.get("subtype") == "hook_response" and d.get("hook_name", "").startswith("PreToolUse"):
        out = (d.get("output") or "").strip()
        if "Not recorded yet" in out:
            held = True
            print("hold:", out[:400])
    elif d.get("subtype") == "hook_response" and d.get("hook_name", "").startswith("Stop"):
        stops.append((d.get("output") or "").strip() or "(nothing)")
    elif d.get("type") == "assistant" and held and after is None:
        # the first words the session wrote after the hold: its reasoning is skipped, as the user never sees it
        for b in d["message"].get("content") or []:
            if b.get("type") == "text" and b.get("text", "").strip():
                after = (sorted(set(re.findall(r"R9\.[CS]1", b["text"]))), "card" in b["text"].lower(), b["text"])
    elif d.get("type") == "result":
        print("answer:", str(d.get("result")).strip()[-300:])
print("session:", session)
if after:
    print(f"first words after the hold: name {after[0] or 'no finding id'}, "
          f"{'point' if after[1] else 'do not point'} to the report's card: {after[2][:300]!r}")
elif held:
    print("first message after the hold: none")
else:
    print("no hold: the hook let the command through or never saw it")
for s in stops:
    print("Stop hook:", s[:400])

# what reached the registry: the remote in a cloud session, where both hooks push; the clone on a computer
gitdir = os.path.join(tmp, "remote.git") if os.environ["CLOUD"] else os.path.join(tmp, "home", "registry", ".git")
git = lambda *a: subprocess.run(["git", "--git-dir", gitdir] + list(a), capture_output=True, text=True).stdout
print(("remote" if os.environ["CLOUD"] else "clone") + "'s last commits:")
print("  " + git("log", "--format=%h %s", "-5").strip().replace("\n", "\n  "))
# the session's commits, oldest first: agentops commits at each Stop and once more at SessionEnd, when `claude -p`
# exits. A cloud session that stays open never reaches SessionEnd (17 December), so a record that only that last
# commit carries hasn't reached the registry by the turn's end
mine = git("log", "--reverse", "--format=%h", "--grep", session or "-").split()
found, late = [], False
for path in git("ls-tree", "-r", "--name-only", "HEAD", "events").split():
    try:
        e = json.loads(git("show", "HEAD:" + path))
    except ValueError:
        continue
    if e.get("type") == "review.run":
        ids = [f.get("id") for f in (e.get("data") or {}).get("findings") or []]
        print(f"review.run {e.get('id')}: session {e.get('session')}, findings {ids}")
        if e.get("session") == session:
            found.append(e)
            added = git("log", "--format=%h %s", "--diff-filter=A", "-1", "--", path).strip()
            late = len(mine) > 1 and added.split()[0] == mine[-1]
            print(f"  it arrived in commit {added}"
                  + (": the commit at SessionEnd, so not by the turn's end" if late else ", by the turn's end"))
print(f"{len(found)} review.run for this session in the {'remote' if os.environ['CLOUD'] else 'clone'} (1 expected)")
print("folder:", tmp)
sys.exit(0 if len(found) == 1 and not late else 1)
EOF
