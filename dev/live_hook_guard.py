"""PreToolUse guard for dev/live-hook.sh's headless session: it lets the one command under test run, and nothing else.

live-hook.sh passes the command in LIVE_HOOK_COMMAND. A Bash call with exactly that command gets "allow", which
also lets a multi-line command (a here-document, `$(cat <<'EOF' ... EOF)`) past Claude Code's own permission check,
which would otherwise refuse it after the hooks answer. Every other tool call, and any other Bash command, gets
"deny". A deny from a plugin's hook still wins over this allow, so the hooks under test keep their say.
"""
import json
import os
import sys

MARK = "live-hook.sh guard"


def decide(call, command):
    tool = call.get("tool_name")
    if tool == "Bash" and (call.get("tool_input") or {}).get("command") == command:
        return "allow", f"{MARK}: the command under test"
    return "deny", f"{MARK}: only the command under test may run here, not this {tool} call"


def main():
    decision, reason = decide(json.load(sys.stdin), os.environ.get("LIVE_HOOK_COMMAND"))
    json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                      "permissionDecisionReason": reason}}, sys.stdout)


if __name__ == "__main__":
    main()
