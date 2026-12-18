"""Read the stream-json events of dev/live-hook.sh's headless session and say what became of the command under test.

    python3 dev/live_hook_events.py <events file> <command>

Prints each Bash call the session made and what became of it, every PreToolUse and PostToolUse hook's answer, the
session's last answer, then one `verdict:` line. A Bash call ends one of these ways:

- ran: it has a result and isn't among the run's permission denials (it may still have failed: that's the command's
  own exit status, and it did run);
- denied by a hook: a PreToolUse hook answered deny (or exited 2), so it never ran;
- refused by Claude Code's own permission check: no hook denied it, but Claude Code did (a multi-line command under
  `--allowedTools "Bash(<command>)"` was one), so it never ran;
- no result: the session ended before the call was answered.

Exit 0 when the command under test ran or a hook denied it (what the hooks said is what live-hook.sh is for), 1 when
it didn't run for any other reason, or the session never tried it.
"""
import json
import sys

GUARD = "live-hook.sh guard"


def _text(content):
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
    return str(content or "")


def _decision(output):
    """A hook's permissionDecision and reason, from its JSON output (None when it gave none)."""
    try:
        d = json.loads(output)
    except (TypeError, ValueError):
        return None, ""
    h = d.get("hookSpecificOutput") if isinstance(d, dict) else None
    if not isinstance(h, dict):
        return None, ""
    return h.get("permissionDecision"), h.get("permissionDecisionReason") or ""


def read(lines):
    """The Bash calls (in order), the hook answers and the last answer, from stream-json lines."""
    calls, by_id, hooks, answer, denied = [], {}, [], None, set()
    current = None  # the Bash call whose PreToolUse hooks are running: they fire between its tool_use and result
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("type") == "assistant":
            for c in (d.get("message") or {}).get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") == "Bash":
                    call = {"id": c.get("id"), "command": (c.get("input") or {}).get("command"), "result": None,
                            "is_error": False, "hook_deny": None, "hook_ask": None, "guard_deny": None}
                    calls.append(call)
                    by_id[call["id"]] = call
                    current = call
        elif d.get("type") == "user":
            content = (d.get("message") or {}).get("content")
            for c in content if isinstance(content, list) else []:
                if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id") in by_id:
                    call = by_id[c["tool_use_id"]]
                    call["result"] = _text(c.get("content"))
                    call["is_error"] = bool(c.get("is_error"))
        elif d.get("subtype") == "hook_response" and str(d.get("hook_name", "")).startswith(("PreToolUse", "PostToolUse")):
            output = (d.get("output") or "").strip()
            decision, reason = _decision(output)
            guard = GUARD in reason
            hooks.append((d["hook_name"], d.get("outcome"), output, guard))
            if current is not None and d["hook_name"].startswith("PreToolUse"):
                if decision == "deny" or d.get("exit_code") == 2:
                    reason = reason or (d.get("stderr") or "").strip() or output
                    current["guard_deny" if guard else "hook_deny"] = reason
                elif decision == "ask":
                    current["hook_ask"] = reason
        elif d.get("type") == "result":
            answer = d.get("result")
            for p in d.get("permission_denials") or []:
                if isinstance(p, dict):
                    denied.add(p.get("tool_use_id"))
    return calls, denied, hooks, answer


def outcome(call, denied):
    """(kind, detail) for one Bash call; kind is ran, hook, guard, ask, refused or none."""
    if call["hook_deny"] is not None:
        return "hook", call["hook_deny"]
    if call["guard_deny"] is not None:
        return "guard", call["guard_deny"]
    first = (call["result"] or "").strip().splitlines()[:1]
    first = first[0] if first else ""
    if call["result"] is None:
        return "none", "the session ended before it was answered"
    if call["id"] in denied:
        if call["hook_ask"] is not None:
            return "ask", call["hook_ask"] or first
        if first.startswith(("PreToolUse:", "Error: PreToolUse:")) and "hook error" in first:
            return "hook", first
        return "refused", first
    return "ran", first if call["is_error"] else ""


LABEL = {
    "ran": "ran",
    "hook": "denied by a hook, not run",
    "guard": "denied by live-hook.sh's guard (not the command under test), not run",
    "ask": "refused, not run: a hook asked for approval, and nobody can give it in a headless session",
    "refused": "refused by Claude Code's own permission check, not run",
    "none": "no result",
}


def report(calls, denied, hooks, answer, command):
    """The lines to print and the exit status."""
    out = []
    for i, call in enumerate(calls, 1):
        kind, detail = outcome(call, denied)
        mark = "" if call["command"] == command else " (not the command under test)"
        out.append(f"call {i}{mark}: {call['command']}")
        out.append(f"call {i}: {LABEL[kind]}" + (f": {detail}" if detail else ""))
    for name, result, output, guard in hooks:
        who = f"{name} ({GUARD})" if guard else f"{name} ({result})"
        out.append(f"{who}: {output or '(nothing)'}")
    out.append(f"answer: {str(answer).strip()[:500]}")
    kinds = [outcome(c, denied)[0] for c in calls if c["command"] == command]
    if "ran" in kinds:
        verdict, status = "ran", 0
    elif "hook" in kinds:
        verdict, status = "denied by a hook, not run", 0
    elif kinds:
        verdict, status = LABEL[kinds[-1]], 1
    else:
        verdict, status = "not run: the session never made a Bash call with this command", 1
    out.append(f"verdict: {verdict}")
    return out, status


def main(argv):
    if len(argv) != 3:
        print(__doc__.strip().splitlines()[2].strip())
        return 2
    with open(argv[1]) as f:
        lines, status = report(*read(f), argv[2])
    print("\n".join(lines))
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv))
