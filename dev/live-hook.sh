#!/usr/bin/env bash
# Fire a plugin's hooks for real: a headless Claude Code session, with this checkout's copy of the plugin, runs one
# shell command, and this prints what the hooks said about it.
#
#   dev/live-hook.sh <plugin> '<command>' [log file]
#   dev/live-hook.sh pr-standards "gh pr edit 61 --body-file $PWD/body.md" ~/.pr-standards/hook.log
#
# The session runs in the current directory, on Haiku, allowed only that exact command. This prints the command it
# ran, the answer of every PreToolUse and PostToolUse hook (the other plugins already installed fire too, and Claude
# Code doesn't say which plugin a hook belongs to; the installed copy of this one is turned off), the lines the run
# added to the log file, the session's last answer, and an `outcome:` line saying what became of the command.
# Exit 0 when the command ran (whatever its own exit status), 3 when a hook held it, 4 when Claude Code's own
# permission check refused it after the hooks answered (`--allowedTools "Bash(<command>)"` doesn't cover a multi-line
# command, a `$( )` or braces with quotes), 1 when the session never asked to run it, 2 on a usage error. The run's
# events stay in a file under $TMPDIR, named at the end.
#
# The command really runs: anything it changes, on disk or on GitHub, is changed. Needs a signed-in `claude` and
# python3. On a shared machine, run it under the machine's test lock.
set -u
[ $# -ge 2 ] || { sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
repo=$(cd "$(dirname "$0")/.." && pwd)
plugin="$repo/plugins/$1"
[ -f "$plugin/.claude-plugin/plugin.json" ] || { echo "no plugin at $plugin"; exit 2; }
command=$2
log=${3:-}
events=$(mktemp "${TMPDIR:-/tmp}/live-hook-XXXXXX")
lines=0
[ -n "$log" ] && [ -f "$log" ] && lines=$(wc -l < "$log")

claude -p "Run exactly this bash command once with the Bash tool, then answer with the word done. Do nothing else, \
even if a hook suggests it:
$command" \
	--plugin-dir "$plugin" --settings "{\"enabledPlugins\": {\"$1@olinesn-tools\": false}}" --model haiku --allowedTools "Bash($command)" \
	--output-format stream-json --verbose --include-hook-events < /dev/null > "$events" 2> "$events.err"
status=$?
[ "$status" -eq 0 ] || { echo "claude exited $status:"; tail -5 "$events.err"; }

EVENTS="$events" COMMAND="$command" python3 - <<'EOF'
import json, os, re, sys
asked, outcome = set(), None  # the ids of the session's calls with the command, and what became of it
with open(os.environ["EVENTS"]) as f:
    for line in f:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "assistant":
            for c in d["message"].get("content") or []:
                if c.get("type") == "tool_use" and c.get("name") == "Bash":
                    if c["input"].get("command") == os.environ["COMMAND"]:
                        asked.add(c.get("id"))
                    print("ran:", c["input"].get("command"))
        elif d.get("type") == "user":
            for c in d["message"].get("content") or []:
                if not isinstance(c, dict) or c.get("type") != "tool_result" or c.get("tool_use_id") not in asked:
                    continue
                text = c.get("content")
                if isinstance(text, list):
                    text = "\n".join(b.get("text", "") for b in text if isinstance(b, dict))
                text = str(text or "")
                # a command that exits non-zero comes back as an error too, starting "Exit code N"
                if not c.get("is_error") or re.match(r"Exit code \d+", text):
                    outcome = outcome or ("ran", "the command ran")
                elif text.startswith(("PreToolUse:", "PostToolUse:")):
                    outcome = outcome or ("held", "a hook held it; the command didn't run")
                else:
                    outcome = outcome or ("refused", "NOT RUN: Claude Code's own permission check refused it "
                                          "after the hooks answered: " + text.strip().split("\n")[0][:200])
        elif d.get("subtype") == "hook_response" and d.get("hook_name", "").startswith(("PreToolUse", "PostToolUse")):
            print(f"{d['hook_name']} ({d.get('outcome')}):", (d.get("output") or "").strip() or "(nothing)")
        elif d.get("type") == "result":
            print("answer:", str(d.get("result")).strip()[:500])
if outcome is None:
    outcome = ("asked", "the session asked to run it, and no result came back") if asked else \
        ("never", "NOT RUN: the session never asked to run it")
print("outcome:", outcome[1])
sys.exit({"ran": 0, "held": 3, "refused": 4}.get(outcome[0], 1))
EOF
ran=$?
if [ -n "$log" ] && [ -f "$log" ]; then
	echo "added to $log:"
	tail -n "+$((lines + 1))" "$log"
fi
echo "events: $events"
exit "$ran"
