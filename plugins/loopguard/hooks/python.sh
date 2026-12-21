#!/bin/sh
# Runs a plugin's Python script with a Python that really runs: hooks.json calls
#   sh "${CLAUDE_PLUGIN_ROOT}/hooks/python.sh" <script.py> [args...]
# PLUGINS_PYTHON, if set, is used as is (a full path, e.g. C:/Users/me/miniconda3/python.exe).
# On macOS and Linux it is python3, as before. On Windows (Git Bash) python3 is often the Microsoft Store's
# shortcut, which runs no Python, so it is checked first, and python runs next; with neither, this says what
# to set.
# On Windows it also sets PYTHONUTF8=1, unless already set.
# Exits with the script's own code, or 1 when no Python starts: never 2, which would block the action.
# Every copy of this file (one per plugin with Python hooks) is the same; tests/test_hooks.py checks that.
if [ -n "${PLUGINS_PYTHON:-}" ]; then
	[ "${OS:-}" = Windows_NT ] && export PYTHONUTF8="${PYTHONUTF8:-1}"
	exec "$PLUGINS_PYTHON" "$@"
fi
if [ "${OS:-}" != Windows_NT ]; then
	exec python3 "$@"
fi
# Windows: Python reads and writes pipes in the system's code page (cp1252), not the UTF-8 Claude Code sends and
# reads, so a hook's answer with a non-ASCII character (pr-standards' disclosure line) failed to print and was lost
export PYTHONUTF8="${PYTHONUTF8:-1}"
if python3 -c "" </dev/null >/dev/null 2>&1; then
	exec python3 "$@"
fi
python "$@"  # with no trial start: its own exit code says whether it ran
code=$?
case $code in
127 | 49 | 9009)  # not found, or the Store's shortcut (9009, which Git Bash sees as 49)
	echo "No Python runs here: python3 and python are missing or are the Microsoft Store's shortcut. Set PLUGINS_PYTHON to python.exe's full path (in ~/.claude/settings.json, under \"env\")." >&2
	exit 1 ;;
esac
exit $code
