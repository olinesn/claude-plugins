#!/usr/bin/env bash
# Run a real architect audit of a session, with this checkout's architect and agentops plugins, without touching
# the session: a headless fork of it runs `/architect:review audit`, records the review in a throwaway registry, and
# this prints what happened.
#
#   dev/live-audit.sh [--session <id>] [--focus <text>] [--outside <setting>] [--model <m>] [--effort <e>]
#
# --session: the session to audit (default: $CLAUDE_CODE_SESSION_ID, the session that runs this). Its transcript
#   must be in this machine's ~/.claude/projects.
# --focus: the review's focus (default: none, a general review).
# --outside: an outside reviewer for this run only, as ARCHITECT_OUTSIDE_REVIEWER takes it (e.g. ollama:gpt-oss:120b).
#   Without it, this machine's own setting applies, if any.
# --model, --effort: the fork's own model and effort, which relays the reports and answers the findings (default
#   opus and high, the model guide's setting for reviews). The reviewers and the arbiter run on their own settings.
#
# Why a fork: a new agent type (the arbiter, before it is released) loads only when a session starts, so a session
# can't audit itself with its own checkout's plugins; a fork of it starts fresh with them and the same record.
#
# The fork may only read. dev/live_audit_guard.py, a PreToolUse hook on every tool, allows a Bash command only if
# every part of it is a reading command it knows (git log/show/diff, gh pr view and gh api GET, the review's own
# scripts...), lets Write write only temp files, and refuses Edit; dontAsk mode refuses every tool the settings don't
# allow. The installed architect and agentops are turned off; AGENTOPS_HOME points at a throwaway registry whose
# remote is a local bare repository, so the record goes nowhere real.
#
# A fork of a session that was compacted holds only what came after the compaction; digest.py puts the record from
# before it first, from the session's own transcript, so the reviewers and the arbiter read the whole session. The
# report says whether the arbiter's digest has it, and whether its steps match the session's own digest. This warns
# before it starts when the record from before can't be found (the session is itself a fork whose origin is gone).
#
# Prints: the checkout's commit, and whether its files changed while the audit ran; each reviewer's and the arbiter's model, effort, time and tokens; the arbiter's digest and what in it could
# say who wrote which report; what the arbiter read; the audit key; its findings' ids, and the file its whole report is
# saved in; the answer check's hold and
# the turn-end record; what reached the throwaway remote, with the grades; the CLI's own cost figures; and the
# guard's refusals. Exit 0 when the audit was recorded, 1 when not, 2 on a usage error.
# Ask the owner before each run (CLAUDE.md): it takes 15 to 25 minutes and a real audit's use of the plan, about $18 at
# API list prices for a long session (see the architect README). Needs a signed-in `claude`,
# python3 and git. dev/time_limit.py stops a run after 70 minutes, about three times the longest so far (23), or after
# LIVE_AUDIT_LIMIT seconds. The run's files stay in a folder under $TMPDIR, named at the end.
set -u
repo=$(cd "$(dirname "$0")/.." && pwd)
session=${CLAUDE_CODE_SESSION_ID:-}
focus=""
outside=""
model=opus
effort=high
while [ $# -gt 0 ]; do
	case $1 in
	--session) session=$2; shift 2 ;;
	--focus) focus=$2; shift 2 ;;
	--outside) outside=$2; shift 2 ;;
	--model) model=$2; shift 2 ;;
	--effort) effort=$2; shift 2 ;;
	*) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit 2 ;;
	esac
done
[ -n "$session" ] || { echo "no session: pass --session <id>, or run this from a Claude Code session"; exit 2; }
config=${CLAUDE_CONFIG_DIR:-$HOME/.claude}
transcript=$(ls "$config"/projects/*/"$session".jsonl 2> /dev/null | head -1)
[ -n "$transcript" ] || { echo "no transcript for session $session in $config/projects"; exit 2; }
# the digest's header only (steps can quote any text)
if python3 "$repo/plugins/architect/skills/review/scripts/digest.py" "$transcript" 2> /dev/null |
	awk '/^\[1\] / { exit } { print }' | grep -q "^this transcript starts at a compaction, and the record from before it was not found"; then
	echo "note: this session's transcript starts at a compaction, and the record from before it isn't on this machine:"
	echo "the audit will see the summary and what came after"
fi

tmp=$(mktemp -d "${TMPDIR:-/tmp}/live-audit-XXXXXX")
agentops="$repo/plugins/agentops/skills/ops/scripts/agentops.py"
git init -q --bare -b main "$tmp/remote.git"
AGENTOPS_HOME="$tmp/home" python3 "$agentops" init --remote "$tmp/remote.git" > "$tmp/init.txt" 2>&1 \
	|| { cat "$tmp/init.txt"; exit 1; }

python3 - "$tmp/settings.json" "$repo/dev/live_audit_guard.py" <<'EOF'
import json, sys
settings = {
    "enabledPlugins": {"architect@olinesn-tools": False, "agentops@olinesn-tools": False},
    # dontAsk refuses every tool not allowed here; the guard decides Bash, Write and Edit
    "permissions": {"allow": ["Read", "Grep", "Glob", "Agent", "Skill", "ToolSearch", "TaskCreate", "TaskUpdate",
                              "TaskList", "TaskGet", "TaskOutput"]},
    "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
        {"type": "command", "command": 'python3 "%s"' % sys.argv[2], "timeout": 10}]}]},
}
json.dump(settings, open(sys.argv[1], "w"), indent=1)
EOF

prompt="/architect:review audit${focus:+ $focus}"
note="This is a test run of an architect audit, in a fork of a session. Run the review and answer its findings in your \
closing message, as the skill says, but don't carry any of them out: don't edit files, commit, push or touch GitHub. \
To record the review, write the record file with the Write tool and run \
python3 \"\$ARCHITECT_AGENTOPS\" event review.run --data-file <that file>."
tree_state() { git -C "$repo" rev-parse HEAD; git -C "$repo" status --porcelain | cksum; git -C "$repo" diff | cksum; }
tree_state > "$tmp/tree-before.txt"
echo "auditing session $session in a fork, on $model at $effort effort; this takes 15 to 25 minutes (files: $tmp)"
start=$(date +%s)
limit=${LIVE_AUDIT_LIMIT:-4200}
(
	cd "$repo" || exit 1
	export AGENTOPS_HOME="$tmp/home" ARCHITECT_PENDING_DIR="$tmp/pending" ARCHITECT_AGENTOPS="$agentops" \
		LIVE_AUDIT_REPO="$repo"
	[ -n "$outside" ] && export ARCHITECT_OUTSIDE_REVIEWER="$outside"
	env -u CLAUDE_CODE_SESSION_ID python3 "$repo/dev/time_limit.py" "$limit" claude -p "$prompt" --resume "$session" --fork-session \
		--model "$model" --effort "$effort" --plugin-dir "$repo/plugins/architect" --plugin-dir "$repo/plugins/agentops" \
		--settings "$tmp/settings.json" --permission-mode dontAsk --append-system-prompt "$note" \
		--output-format stream-json --verbose --include-hook-events < /dev/null > "$tmp/events.jsonl" 2> "$tmp/events.err"
)
status=$?
tree_state > "$tmp/tree-after.txt"
echo "the fork exited $status after $(( ($(date +%s) - start) / 60 )) min"
[ "$status" -ne 124 ] || echo "it was stopped at the time limit ($limit s), so what follows is of an unfinished audit"
[ "$status" -eq 0 ] || tail -5 "$tmp/events.err"

AGENTOPS_HOME="$tmp/home" python3 "$repo/dev/live_audit_report.py" "$tmp" "$repo"
recorded=$?
echo "files: $tmp"
exit "$recorded"
