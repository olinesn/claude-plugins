#!/usr/bin/env python3
"""Keep an audit's arbiter blind: a PreToolUse hook on Read, Grep and Glob.

The arbiter (agent type architect:arbiter) has no shell, so it can't run digest.py --audit-key. It can still read
files, and some files say which model wrote which report. When a call comes from the arbiter, this denies:
- the session's transcripts and its subagents' (anything under the Claude config folder's projects/), and any .jsonl
  or .meta.json file, which hold each reviewer's call with its model;
- background agents' output files (a tasks/ folder's *.output), which are the reviewers' own transcripts;
- outside the working directory, any digest but the arbiter's own: a .md or .txt file whose name holds "digest" and
  doesn't start with "arbiter-digest". A reviewer's digest, made while both reviewers ran, shows their calls.
Grep and Glob may search only the working directory and this plugin's folder, and never a folder that holds the
config folder's projects/; Glob's pattern can't be an absolute path or climb out with "..".

Any call from the session itself or another agent gets no answer, so it goes on as usual. So does a call this can't
read: the hook fails open, and the arbiter's rubric still tells it not to look.

Usage (from hooks.json): blind_check.py, with the hook's JSON on standard input.
"""
import json, os, sys

ARBITER = ("architect:arbiter", "arbiter")


def config_dir():
    return os.path.realpath(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def resolve(path, cwd):
    path = os.path.expanduser(str(path))
    return os.path.realpath(path if os.path.isabs(path) else os.path.join(cwd, path))


def inside(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def file_problem(path, cwd):
    """Why the arbiter may not read this file, or None."""
    name = os.path.basename(path).lower()
    parts = path.split(os.sep)
    if inside(path, os.path.join(config_dir(), "projects")):
        return "it is in the Claude config folder's projects/, which holds the session's transcripts"
    if name.endswith((".jsonl", ".meta.json")):
        return "it is a transcript or a subagent's meta file"
    if "tasks" in parts and name.endswith(".output"):
        return "it is a background agent's output file: a reviewer's own transcript"
    if "digest" in name and name.endswith((".md", ".txt")) and not name.startswith("arbiter-digest") \
            and not inside(path, cwd):
        return "it is a digest other than yours: one made while the reviewers ran shows their calls"
    return None


def search_problem(root, pattern, cwd, plugin):
    """Why the arbiter may not search here (Grep's or Glob's path, and Glob's pattern), or None."""
    if os.path.isfile(root):
        return file_problem(root, cwd)
    roots = [cwd] + ([plugin] if plugin else [])
    if not any(inside(root, r) for r in roots):
        return "you may search only the working directory and the architect plugin's folder"
    if inside(os.path.join(config_dir(), "projects"), root):
        return "that folder holds the Claude config folder's projects/, with the session's transcripts"
    p = str(pattern or "")
    if os.path.isabs(os.path.expanduser(p)) or ".." in p.replace("\\", "/").split("/"):
        return "a Glob pattern can't be an absolute path or climb out of the folder with .."
    return None


def problem(event):
    if event.get("agent_type") not in ARBITER:
        return None
    tool, inp = event.get("tool_name"), event.get("tool_input") or {}
    cwd = os.path.realpath(event.get("cwd") or os.getcwd())
    plugin = os.environ.get("CLAUDE_PLUGIN_ROOT")
    plugin = os.path.realpath(plugin) if plugin else None
    if tool == "Read" and inp.get("file_path"):
        return file_problem(resolve(inp["file_path"], cwd), cwd)
    if tool in ("Grep", "Glob"):
        return search_problem(resolve(inp.get("path") or cwd, cwd), inp.get("pattern") if tool == "Glob" else "",
                              cwd, plugin)
    return None


def main():
    try:
        event = json.load(sys.stdin)
        why = problem(event) if isinstance(event, dict) else None
    except Exception:
        return 0  # fail open: the rubric still tells the arbiter not to look
    if why:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": f"The audit is blind, so this read is refused: {why}. Judge the reports "
                                        "from your digest and the repository; mark a fact you can't check there "
                                        "unverifiable."}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
