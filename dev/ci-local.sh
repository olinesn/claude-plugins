#!/usr/bin/env bash
# Run CI's checks here, on each Python you name, the way .github/workflows/checks.yml runs them.
#
#   dev/ci-local.sh                       python3 only
#   dev/ci-local.sh python3 "$(uv python find 3.9)"
#
# For each Python it makes a throwaway virtual environment with the workflow's test packages (its `pip install`
# line; Hypothesis unpinned where the pinned one doesn't install, as on 3.9), puts it first on PATH so hooks'
# python3 is that Python too, and runs every `run: python ...` step of the workflow once, from the repository root.
# Then ruff and `claude plugin validate .`, once, where installed. Prints one line per check: ok or FAIL with the
# check's last lines. Exit 0 when all passed, 1 otherwise, 2 on a usage error. Needs network for pip.
set -u
repo=$(git rev-parse --show-toplevel) || exit 2
cd "$repo" || exit 2
[ $# -gt 0 ] || set -- python3
workflow=.github/workflows/checks.yml
bad=0
check() {  # check <label> <command...>
	local label=$1 out
	shift
	if out=$("$@" 2>&1); then
		echo "ok    $label: $(printf '%s\n' "$out" | grep -E '^(Ran |OK|[0-9]+ passed)' | tr '\n' ' ')"
	else
		bad=1
		echo "FAIL  $label"
		printf '%s\n' "$out" | tail -15 | sed 's/^/      /'
	fi
}
# the packages after `pip install`, e.g. "pytest hypothesis==6.170.24"
packages=$(sed -n -E 's/^[[:space:]]*-?[[:space:]]*run:[[:space:]]*python[0-9.]*[[:space:]]+-m pip install[[:space:]]+(.*)$/\1/p' \
	"$workflow" | grep -v ruff | head -1)
# every `run: python ...` step, once each
steps=$(sed -n -E 's/^[[:space:]]*-?[[:space:]]*run:[[:space:]]*python[0-9.]*[[:space:]]+(.*)$/\1/p' "$workflow" |
	grep -v -- '-m pip' | awk '!seen[$0]++')

for py in "$@"; do
	version=$("$py" --version 2>&1) || { echo "FAIL  $py: doesn't run"; bad=1; continue; }
	echo "== $version ($py)"
	env=$(mktemp -d "${TMPDIR:-/tmp}/ci-local-XXXXXX")
	if ! "$py" -m venv "$env" >/dev/null 2>&1; then
		echo "FAIL  $py: couldn't make a virtual environment"; bad=1; rm -rf "$env"; continue
	fi
	pip=("$env/bin/python" -m pip install -q --disable-pip-version-check)
	# shellcheck disable=SC2086
	"${pip[@]}" $packages >/dev/null 2>&1 ||
		"${pip[@]}" $(printf '%s\n' $packages | sed 's/[=<>!~].*//') >/dev/null 2>&1 ||
		echo "warn  couldn't install: $packages (the steps that need them will fail)"
	while IFS= read -r step; do
		[ -n "$step" ] || continue
		# shellcheck disable=SC2086
		check "$step" env PATH="$env/bin:$PATH" "$env/bin/python" $step
	done <<STEPS
$steps
STEPS
	rm -rf "$env"
done

echo "== once"
if command -v ruff >/dev/null; then check "ruff check ." ruff check -q .; else echo "skip  ruff (not installed)"; fi
if command -v claude >/dev/null; then check "claude plugin validate ." claude plugin validate .; else echo "skip  claude plugin validate (not installed)"; fi
echo
if [ $bad -eq 0 ]; then echo "ALL PASSED"; else echo "FAILURES above"; fi
exit $bad
