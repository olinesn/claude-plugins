#!/usr/bin/env python3
"""Where the other plugins' tools that a pass uses are on this computer: one line each, "<name>: <path>". A tool that isn't
there is named on stderr, with what installs it. Exit 0 when all that a pass can't do without are there, 1 when not.

They are looked for beside this plugin first (a checkout, or the same marketplace's folder), then wherever Claude Code
keeps plugins. Of several versions, the newest."""
import glob
import json
import os
import re
import sys

TOOLS = (("claims.py", "redteam", "skills/attack/scripts/claims.py", True), ("mutate.py", "mutation", "skills/run/scripts/mutate.py", True),
         ("mutants.md", "mutation", "skills/run/mutants.md", True), ("fuzz.py", "fuzz", "skills/run/scripts/fuzz.py", False),
         ("agentops.py", "agentops", "skills/ops/scripts/agentops.py", False), ("/architect:review", "architect", "skills/review/SKILL.md", False))
OWN = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def version(folder):
    try:
        with open(os.path.join(folder, ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
            said = str(json.load(f).get("version"))
    except (OSError, ValueError, AttributeError):
        said = ""
    return [int(n) for n in re.findall(r"\d+", said)]


def places(plugin, own=OWN):
    """Folders the plugin could be in, in groups: the first group that has it wins."""
    beside, config = os.path.dirname(own), os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    kept = os.path.join(glob.escape(config), "plugins")
    return ([os.path.join(glob.escape(beside), plugin), os.path.join(glob.escape(beside), plugin + "~g*")],
            [os.path.join(glob.escape(os.path.dirname(beside)), plugin, "*")],
            [os.path.join(kept, "cache", "*", plugin, "*"), os.path.join(kept, "synced", "*", plugin), os.path.join(kept, "synced", "*", plugin + "~g*")])


def find(plugin, tool, own=OWN):
    for group in places(plugin, own):
        found = [d for pattern in group for d in glob.glob(pattern) if os.path.isfile(os.path.join(d, *tool.split("/")))]
        if found:
            return os.path.join(max(found, key=lambda d: (version(d), d)), *tool.split("/"))
    return None


def main():
    missing = False
    for name, plugin, tool, needed in TOOLS:
        path = find(plugin, tool)
        if path:
            print(f"{name}: {path}")
        else:
            missing |= needed
            print(f"{name}: not here: /plugin install {plugin}@olinesn-tools" + ("" if needed else " (a pass can do without)"), file=sys.stderr)
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
