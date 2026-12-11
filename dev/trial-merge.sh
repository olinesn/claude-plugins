#!/usr/bin/env bash
# Trial-merge open pull requests onto main, in a throwaway worktree, and run CI's checks on the result.
#
#   dev/trial-merge.sh            every open pull request into main, lowest number first
#   dev/trial-merge.sh 48 54 56   just these, in this order
#
# It reports, without changing any branch:
#   - each pull request that doesn't merge cleanly onto the ones before it (left out of the rest);
#   - plugins bumped by more than one pull request (CLAUDE.md: at most one open bump per plugin), and
#     two that set the same version, whose identical lines merge silently;
#   - ruff, `claude plugin validate .` and every `python ...` step of .github/workflows/checks.yml,
#     run on the merged tree.
# Exit code: 0 if all of that is clean, 1 otherwise. Needs git, gh and python3 (bash 3.2 is enough).
set -u
repo=$(git rev-parse --show-toplevel) || exit 2
cd "$repo" || exit 2
# owner/name: the last two parts of origin's URL (https, ssh or a proxy's)
slug=$(git remote get-url origin | sed -E 's#(\.git)?/*$##' | awk -F'[/:]' '{print $(NF-1)"/"$NF}')

if [ $# -gt 0 ]; then
	prs="$*"
else
	prs=$(gh api "repos/$slug/pulls?state=open&base=main&per_page=100" --jq '.[].number' | sort -n | tr '\n' ' ')
fi
[ -n "${prs// /}" ] || { echo "no open pull requests"; exit 0; }

git fetch -q origin main || exit 2
tree=$(mktemp -d "${TMPDIR:-/tmp}/trial-merge-XXXXXX")
trap 'cd "$repo"; git worktree remove --force "$tree" >/dev/null 2>&1; rm -rf "$tree"' EXIT
git worktree add -q --detach "$tree" origin/main || exit 2
cd "$tree" || exit 2
git config user.name "trial merge" && git config user.email "trial-merge@localhost"

bad=0
merged=""
echo "== merging onto main ($(git rev-parse --short HEAD))"
for n in $prs; do
	if ! git fetch -q origin "pull/$n/head:refs/trial/$n" 2>/dev/null; then
		echo "#$n: can't fetch it"; bad=1; continue
	fi
	if git merge -q --no-edit "refs/trial/$n" >/dev/null 2>&1; then
		echo "#$n: merged"; merged="$merged $n"
	else
		echo "#$n: CONFLICT in $(git diff --name-only --diff-filter=U | tr '\n' ' ')- left out"
		git merge --abort; bad=1
	fi
done

echo "== version bumps"
python3 - "$prs" <<'EOF' || bad=1
import json, re, subprocess, sys
def git(*a):
    return subprocess.run(["git", *a], capture_output=True, text=True).stdout
bumps = {}  # plugin -> [(pr, version)]
for n in sys.argv[1].split():
    ref = f"refs/trial/{n}"
    base = git("merge-base", "origin/main", ref).strip()
    if not base:
        continue
    for path in git("diff", "--name-only", base, ref, "--", "plugins/*/.claude-plugin/plugin.json").split():
        try:
            new = json.loads(git("show", f"{ref}:{path}")).get("version")
            old = json.loads(git("show", f"{base}:{path}") or "{}").get("version")
        except ValueError:
            continue
        if new != old:
            bumps.setdefault(path.split("/")[1], []).append((n, new))
problem = False
for plugin, bs in sorted(bumps.items()):
    line = ", ".join(f"#{n} to {v}" for n, v in bs)
    versions = [v for _, v in bs]
    if len(set(versions)) < len(versions):
        print(f"{plugin}: SAME VERSION in more than one PR ({line}): the second to merge never reaches installed copies")
        problem = True
    elif len(bs) > 1:
        print(f"{plugin}: bumped by {len(bs)} PRs ({line}): CLAUDE.md wants one open bump per plugin")
        problem = True
    else:
        print(f"{plugin}: {line}")
if not bumps:
    print("none")
sys.exit(1 if problem else 0)
EOF

echo "== checks on the merged tree (PRs:${merged:- none})"
check() {  # check <label> <command...>
	local label=$1; shift
	local out
	if out=$("$@" 2>&1); then
		echo "ok    $label"
	else
		echo "FAIL  $label"; echo "$out" | tail -15 | sed 's/^/      /'; bad=1
	fi
}
if command -v ruff >/dev/null; then check "ruff check ." ruff check -q .; else echo "skip  ruff (not installed)"; fi
if command -v claude >/dev/null; then check "claude plugin validate ." claude plugin validate .; else echo "skip  claude plugin validate (not installed)"; fi
# every `run: python ...` step of the workflow, once each, with python3 for python
steps=$(sed -n -E 's/^[[:space:]]*run:[[:space:]]*python[0-9.]*[[:space:]]+(.*)$/\1/p' .github/workflows/checks.yml |
	grep -v -- '-m pip' | awk '!seen[$0]++')
while IFS= read -r step; do
	[ -n "$step" ] || continue
	case "$step" in
	"-m pytest"*) python3 -c "import pytest, hypothesis" 2>/dev/null ||
		{ echo "skip  python3 $step (needs pytest and hypothesis)"; continue; } ;;
	esac
	# shellcheck disable=SC2086
	check "python3 $step" python3 $step
done <<EOF
$steps
EOF

echo
if [ $bad -eq 0 ]; then echo "CLEAN"; else echo "PROBLEMS above"; fi
exit $bad
