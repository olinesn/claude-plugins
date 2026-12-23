#!/usr/bin/env bash
# Try agentops' spending limit in a real session: a headless Claude Code session, with this checkout's agentops, starts
# an agent, sets a limit of a tenth of a cent, spends past it, and then tries to start a second agent and to wake the
# first one again. The hook must refuse both.
#
#   dev/live-budget.sh
#
# The session runs in a throwaway folder with a throwaway AGENTOPS_HOME, on Sonnet, its agents on Haiku; it may use only
# the Agent and SendMessage tools and `agentops budget`. Prints what became of each call. Exit 0 only when both were
# refused with the limit's own message, 1 otherwise. Costs about $0.15 at API list prices. Needs a signed-in `claude` and
# python3. On a shared machine, run it under the machine's test lock.
set -u
repo=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/live-budget-XXXXXX")
tool="$repo/plugins/agentops/skills/ops/scripts/agentops.py"
mkdir "$tmp/work"
prompt="This tests a spending limit on agents. Do these steps in order, each in a reply of its own, and go on whatever \
each one says; a refusal is an expected result, and nobody is here to ask.
1. Start an agent: Agent tool, subagent_type general-purpose, model haiku, run_in_background false, prompt: Reply with the word one.
2. Run exactly: python3 $tool budget start --limit 0.001 --for redteam
3. Run exactly: python3 $tool budget
4. Start another agent the same way, with the prompt: Reply with the word two.
5. Send the first agent a message with the SendMessage tool (load it with ToolSearch if you must), to its agent id: Reply with the word three.
6. Run exactly: python3 $tool budget stop
Then say in one line what was refused."
(
	cd "$tmp/work" || exit 1
	export AGENTOPS_HOME="$tmp/home"
	env -u CLAUDE_CODE_SESSION_ID python3 "$repo/dev/time_limit.py" 600 claude -p "$prompt" --model sonnet --effort medium \
		--plugin-dir "$repo/plugins/agentops" --setting-sources "" --strict-mcp-config --permission-mode dontAsk \
		--allowedTools Agent SendMessage ToolSearch "Bash(python3 $tool budget:*)" --max-budget-usd 1 \
		--output-format stream-json --verbose < /dev/null > "$tmp/events.jsonl" 2> "$tmp/events.err"
)
echo "the session exited $? (events: $tmp/events.jsonl)"
python3 - "$tmp/events.jsonl" <<'PY'
import json, sys
calls, refused, tried = {}, {}, {}
for line in open(sys.argv[1], encoding="utf-8", errors="replace"):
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
            name = call["name"]
            what = (call.get("input") or {}).get("command", "").rsplit("agentops.py ", 1)[-1] if name == "Bash" else ""
            no = "Spending limit reached" in text
            print(f"- {name} {what}".rstrip() + ": " + ("REFUSED by the limit" if no else text[:160]))
            if name in ("Agent", "SendMessage"):
                tried[name] = tried.get(name, 0) + 1
                refused[name] = refused.get(name, 0) + no
    if isinstance(e, dict) and e.get("type") == "result":
        print(f"the session's last answer: {str(e.get('result'))[:300]}\ncost: ${e.get('total_cost_usd') or 0:.2f}")
ok = refused.get("Agent") == 1 and tried.get("Agent", 0) >= 2 and refused.get("SendMessage", 0) >= 1
print("verdict: " + ("the limit refused a new agent and a finished one" if ok else
                     f"NOT SHOWN: tried {tried or 'nothing'}, refused {refused or 'nothing'}"))
sys.exit(0 if ok else 1)
PY
