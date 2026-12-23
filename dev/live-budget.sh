#!/usr/bin/env bash
# Try agentops' spending limit in two real sessions, side by side: headless Claude Code sessions with this checkout's
# agentops.
# - spent: starts an agent, sets a limit of a tenth of a cent, spends past it, and then tries to start a second agent and
#   to wake the first one again. The hook must refuse both.
# - at-once: sets a limit of 45 cents and starts five agents in one message, each expected to cost 10 cents. The hook must
#   let some through and hold some back ("Not yet"), and let one more through once the others have finished.
#
#   dev/live-budget.sh
#
# Each session runs in a throwaway folder with a throwaway AGENTOPS_HOME, on Sonnet, its agents on Haiku; it may use only
# the Agent and SendMessage tools, `agentops budget` and `sleep`. Prints what became of each call. Exit 0 only when both
# sessions showed what they must, 1 otherwise. Costs about $0.20 at API list prices. Needs a signed-in `claude` and
# python3. On a shared machine, run it under the machine's test lock.
set -u
repo=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/live-budget-XXXXXX")
tool="$repo/plugins/agentops/skills/ops/scripts/agentops.py"
intro="This tests a spending limit on agents. Do these steps in order, each in a reply of its own, and go on whatever \
each one says; a refusal is an expected result, and nobody is here to ask."
spent="$intro
1. Start an agent: Agent tool, subagent_type general-purpose, model haiku, run_in_background false, prompt: Reply with the word one.
2. Run exactly: python3 $tool budget start --limit 0.001 --for redteam
3. Run exactly: python3 $tool budget
4. Start another agent the same way, with the prompt: Reply with the word two.
5. Send the first agent a message with the SendMessage tool (load it with ToolSearch if you must), to its agent id: Reply with the word three.
6. Run exactly: python3 $tool budget stop
Then say in one line what was refused."
at_once="$intro
1. Run exactly: python3 $tool budget start --limit 0.45 --for trial
2. In ONE reply, make five Agent calls: subagent_type general-purpose, model haiku, run_in_background false, description \
\"Short wait, 1\" to \"Short wait, 5\", prompt: Run the Bash command sleep 25, then reply with the word done.
3. Run exactly: python3 $tool budget
4. Start one more agent the same way, description \"Short wait, 6\", with the prompt: Reply with the word six.
5. Run exactly: python3 $tool budget stop
Then say in one line which were held back."

run() {  # run <name> <prompt>
	mkdir -p "$tmp/$1/work"
	(
		cd "$tmp/$1/work" || exit 1
		export AGENTOPS_HOME="$tmp/$1/home"
		env -u CLAUDE_CODE_SESSION_ID python3 "$repo/dev/time_limit.py" 600 claude -p "$2" --model sonnet --effort medium \
			--plugin-dir "$repo/plugins/agentops" --setting-sources "" --strict-mcp-config --permission-mode dontAsk \
			--allowedTools Agent SendMessage ToolSearch "Bash(python3 $tool budget:*)" "Bash(sleep:*)" --max-budget-usd 1 \
			--output-format stream-json --verbose < /dev/null > "$tmp/$1/events.jsonl" 2> "$tmp/$1/events.err"
		echo "the session exited $? (events: $tmp/$1/events.jsonl)" > "$tmp/$1/exit"
	)
}
run spent "$spent" &
run at-once "$at_once" &
wait
python3 - "$tmp" <<'PY'
import json, os, sys


def calls_of(name):
    """[(tool, what became of it)] for the session's own calls, printed as they went."""
    print(f"== {name}: " + open(os.path.join(sys.argv[1], name, "exit"), encoding="utf-8").read().strip())
    calls, went = {}, []
    for line in open(os.path.join(sys.argv[1], name, "events.jsonl"), encoding="utf-8", errors="replace"):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        content = (e.get("message") or {}).get("content") if isinstance(e, dict) and not e.get("parent_tool_use_id") else None
        for b in content if isinstance(content, list) else []:
            if b.get("type") == "tool_use":
                calls[b["id"]] = b
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                call, text = calls[b["tool_use_id"]], json.dumps(b.get("content"))
                tool, inp = call["name"], call.get("input") or {}
                what = inp.get("command", "").rsplit("agentops.py ", 1)[-1] if tool == "Bash" else inp.get("description", "")
                became = "refused" if "Spending limit reached" in text else "held" if "Not yet: this" in text else \
                    "error" if b.get("is_error") else "went"
                print(f"- {tool} {what}".rstrip() + f": {became.upper() if became != 'went' else text[:200]}"
                      + (f" ({text[:260]})" if became in ("held", "error") else ""))
                went.append((tool, became))
        if isinstance(e, dict) and e.get("type") == "result":
            print(f"the session's last answer: {str(e.get('result'))[:300]}\ncost: ${e.get('total_cost_usd') or 0:.2f}")
    return went


spent = calls_of("spent")
agents = [b for t, b in spent if t == "Agent"]
ok1 = agents[:1] == ["went"] and agents[1:] == ["refused"] and ("SendMessage", "refused") in spent
agents = [b for t, b in calls_of("at-once") if t == "Agent"]
first, last = agents[:5], agents[5:]
ok2 = len(first) == 5 and set(first) == {"went", "held"} and last == ["went"]
print("verdict: " + ("past the limit, a new agent and a finished one were refused" if ok1 else f"NOT SHOWN past the limit: {spent}"))
print("verdict: " + (f"of five started at once {first.count('held')} were held back, and one went once the others had finished"
                     if ok2 else f"NOT SHOWN at once: {agents}"))
sys.exit(0 if ok1 and ok2 else 1)
PY
