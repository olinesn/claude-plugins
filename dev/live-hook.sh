#!/usr/bin/env bash
# Fire a plugin's hooks for real: a headless Claude Code session, with this checkout's copy of the plugin, runs one
# shell command, and this prints what the hooks said about it.
#
#   dev/live-hook.sh <plugin> '<command>' [log file]
#   dev/live-hook.sh pr-standards "gh pr edit 61 --body-file $PWD/body.md" ~/.pr-standards/hook.log
#
# The session runs in the current directory, on Haiku, with only the Bash tool. A PreToolUse guard of this script's
# own (dev/live_hook_guard.py) allows that exact command and denies every other tool call, which also lets a
# multi-line command (a here-document, `git commit -m "$(cat <<'EOF' ... EOF)"`) past Claude Code's own permission
# check; a plugin hook's deny still wins over the guard's allow. This prints each Bash call the session made and
# what became of it (ran; denied by a hook; refused by Claude Code's own permission check), the answer of every
# PreToolUse and PostToolUse hook (the other plugins already installed fire too, and Claude Code doesn't say which
# plugin a hook belongs to; the installed copy of this one is turned off), the lines the run added to the log file,
# the session's last answer, and a `verdict:` line (dev/live_hook_events.py reads the events).
# Exit 0 when the command ran or a hook denied it, 1 when it didn't run for any other reason, 2 on a usage error.
# The run's events stay in a file under $TMPDIR, named at the end.
#
# The command really runs, in the current directory: anything it changes, on disk or on GitHub, is changed. To try a
# command that commits or writes, cd to a throwaway git repository first. Needs a signed-in `claude` and python3. On
# a shared machine, run it under the machine's test lock.
set -u
[ $# -ge 2 ] || { sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
repo=$(cd "$(dirname "$0")/.." && pwd)
plugin="$repo/plugins/$1"
[ -f "$plugin/.claude-plugin/plugin.json" ] || { echo "no plugin at $plugin"; exit 2; }
command=$2
log=${3:-}
events=$(mktemp "${TMPDIR:-/tmp}/live-hook-XXXXXX")
lines=0
[ -n "$log" ] && [ -f "$log" ] && lines=$(wc -l < "$log")

settings=$(python3 -c 'import json, sys
print(json.dumps({"enabledPlugins": {sys.argv[1] + "@olinesn-tools": False}, "hooks": {"PreToolUse": [{"matcher": "*",
    "hooks": [{"type": "command", "command": "python3 \"%s\"" % sys.argv[2], "timeout": 10}]}]}}))' \
	"$1" "$repo/dev/live_hook_guard.py")
LIVE_HOOK_COMMAND="$command" claude -p "Run exactly this bash command once with the Bash tool, then answer with the word done. \
Do nothing else, even if a hook suggests it:
$command" \
	--plugin-dir "$plugin" --settings "$settings" --tools Bash --model haiku \
	--output-format stream-json --verbose --include-hook-events < /dev/null > "$events" 2> "$events.err"
status=$?
[ "$status" -eq 0 ] || { echo "claude exited $status:"; tail -5 "$events.err"; }

python3 "$repo/dev/live_hook_events.py" "$events" "$command"
ran=$?
if [ -n "$log" ] && [ -f "$log" ]; then
	echo "added to $log:"
	tail -n "+$((lines + 1))" "$log"
fi
echo "events: $events"
exit "$ran"
