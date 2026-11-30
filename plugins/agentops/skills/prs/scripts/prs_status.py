#!/usr/bin/env python3
"""One line per open pull request: is it ready to merge, and if not, why not.

  python3 prs_status.py [owner/repo] [--author LOGIN] [--head BRANCH] [--head-prefix PREFIX] [--base BRANCH] [--update] [--json]

Reads GitHub through `gh api` (REST only, which works in cloud sessions where `gh pr` and GraphQL are blocked).
Standard library only, and Python 3.9 or later, so it runs on macOS's system python3.
"""
import argparse, json, os, re, subprocess, sys, time
from urllib.parse import quote

PASS = {"success", "neutral", "skipped"}
# A required check that ended in any other conclusion (failure, cancelled, timed_out, action_required, stale,
# startup_failure; for commit statuses failure or error) blocks the merge.
RETRY_DELAY = float(os.environ.get("PRS_STATUS_RETRY_DELAY", "2"))


class GhError(Exception):
    pass


def gh(path, method=None, fields=None):
    """Run `gh api` and return its JSON. Raises GhError with gh's message on failure."""
    cmd = ["gh", "api"]
    if method:
        cmd += ["-X", method]
    for k, v in (fields or {}).items():
        cmd += ["-f", "%s=%s" % (k, v)]
    cmd.append(path)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        raise GhError("the GitHub CLI `gh` is not installed or not on PATH") from None
    if r.returncode != 0:
        raise GhError((r.stderr or r.stdout).strip() or "gh api %s failed" % path)
    return json.loads(r.stdout) if r.stdout.strip() else None


def try_gh(path):
    try:
        return gh(path)
    except GhError:
        return None


def pages(path, key=None):
    """Every item of a paginated list. `--paginate` can stop after one page, so page by hand."""
    out, page = [], 1
    sep = "&" if "?" in path else "?"
    while True:
        data = gh("%s%sper_page=100&page=%d" % (path, sep, page))
        items = data.get(key, []) if key else data
        out.extend(items)
        if len(items) < 100:
            return out
        page += 1


def repo_from_git(cwd=None):
    """owner/name from the `origin` remote: github.com URLs, ssh form, or a proxy URL ending in /owner/name."""
    try:
        url = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True, text=True,
                             cwd=cwd).stdout.strip()
    except FileNotFoundError:
        return None
    return parse_repo(url)


def parse_repo(url):
    m = re.search(r"[/:]([^/:]+)/([^/]+?)(?:\.git)?/?$", url)
    return "%s/%s" % (m.group(1), m.group(2)) if m else None


def required_checks(repo, base):
    """Names of the base branch's required checks, from its rulesets and its branch protection.
    None when neither says (unprotected, or not readable with this token): then every check counts."""
    names, known = set(), False
    b = quote(base, safe="")
    rules = try_gh("repos/%s/rules/branches/%s" % (repo, b))
    for rule in rules or []:
        if rule.get("type") == "required_status_checks":
            known = True
            for c in (rule.get("parameters") or {}).get("required_status_checks", []):
                names.add(c["context"])
    prot = try_gh("repos/%s/branches/%s/protection/required_status_checks" % (repo, b))
    if prot:
        known = True
        names.update(prot.get("contexts") or [])
        names.update(c["context"] for c in prot.get("checks") or [])
    return sorted(names) if known else None


def checks_for(repo, sha):
    """{name: conclusion} for a commit: the latest check run of each name, plus commit statuses.
    A conclusion is GitHub's (success, failure, ...), or `running` while it hasn't finished."""
    latest = {}
    for run in pages("repos/%s/commits/%s/check-runs" % (repo, sha), "check_runs"):
        if run["name"] not in latest or run["id"] > latest[run["name"]]["id"]:
            latest[run["name"]] = run
    out = {n: (r.get("conclusion") or "running") if r.get("status") == "completed" else "running"
           for n, r in latest.items()}
    status = try_gh("repos/%s/commits/%s/status" % (repo, sha)) or {}
    for s in status.get("statuses") or []:
        out.setdefault(s["context"], "running" if s["state"] == "pending" else s["state"])
    return out


def verdict(pr):
    """The one-word answer for a row (see row())."""
    inner = None
    if pr["mergeable_state"] == "dirty":
        inner = "conflict"
    else:
        waiting = ("running", "missing", "cancelled")
        failing = [n for n, c in pr["checks"].items() if c not in PASS and c not in waiting]
        # A cancelled run is usually a runner outage or a newer push, not a broken check: re-run it, don't fix code
        cancelled = [n for n, c in pr["checks"].items() if c == "cancelled"]
        if failing:
            inner = "failing: " + ", ".join(failing)
        elif cancelled:
            inner = "cancelled: " + ", ".join(cancelled) + " (re-run)"
        elif pr["behind_by"] is None:
            inner = "behind: unknown"  # the compare call failed, so nobody knows
        elif pr["behind_by"]:
            inner = "behind: update"
        elif any(c in ("running", "missing") for c in pr["checks"].values()) or pr["mergeable_state"] == "unknown":
            inner = "checks running"
        elif not pr["checks"] and pr["required"] is None:
            inner = "checks running"  # nothing has reported yet
        elif pr["mergeable_state"] == "blocked" and not pr["draft"]:
            inner = "blocked: review or rule"  # checks pass and it's current, but a review or rule still holds it
    if pr["draft"]:
        return "draft" + ("; " + inner if inner else "")
    return inner or "ready (as of %s@%s)" % (pr["base"], pr["base_sha"][:7])


def row(repo, p, required, retry_delay):
    n, sha, base = p["number"], p["head"]["sha"], p["base"]["ref"]
    detail = gh("repos/%s/pulls/%d" % (repo, n))
    if detail.get("mergeable_state") in (None, "unknown"):
        time.sleep(retry_delay)  # GitHub computes mergeability in the background on first request
        detail = gh("repos/%s/pulls/%d" % (repo, n))
    cmp_ = try_gh("repos/%s/compare/%s...%s" % (repo, quote(base, safe=""), sha)) or {}
    all_checks = checks_for(repo, sha)
    if required is None:
        checks = all_checks
    else:
        checks = {name: all_checks.get(name, "missing") for name in required}
    r = {
        "number": n, "title": p["title"], "author": (p.get("user") or {}).get("login"),
        "head": p["head"]["ref"], "sha": sha, "draft": bool(p.get("draft")), "base": base,
        "base_sha": ((cmp_.get("base_commit") or {}).get("sha") or p["base"]["sha"]),
        "behind_by": cmp_.get("behind_by"), "mergeable_state": detail.get("mergeable_state") or "unknown",
        "required": required, "checks": checks, "url": p.get("html_url"),
    }
    if r["mergeable_state"] == "dirty" or detail.get("mergeable") is False:
        r["mergeable_state"] = "dirty"
    r["verdict"] = verdict(r)
    return r


def fmt(r):
    checks = " ".join("%s=%s" % kv for kv in sorted(r["checks"].items())) or "no checks"
    behind = "?" if r["behind_by"] is None else str(r["behind_by"])
    return "#%d %s %s %s behind=%s merge=%s %s -> %s" % (
        r["number"], r["head"], r["sha"][:7], "draft" if r["draft"] else "ready", behind,
        r["mergeable_state"], checks, r["verdict"])


def main(argv=None):
    ap = argparse.ArgumentParser(description="One line per open PR: draft, behind, checks, mergeability, verdict.")
    ap.add_argument("repo", nargs="?", help="owner/name (default: this checkout's origin)")
    ap.add_argument("--author", help="only PRs opened by this login")
    ap.add_argument("--head", help="only the PR from this head branch")
    ap.add_argument("--head-prefix", help="only PRs whose head branch starts with this, e.g. redteam/")
    ap.add_argument("--base", help="only PRs into this base branch")
    ap.add_argument("--update", action="store_true",
                    help="bring each PR that is behind its base, with no conflict, up to date (update-branch)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of lines")
    a = ap.parse_args(argv)
    repo = a.repo or repo_from_git()
    if not repo:
        ap.error("give owner/name: this directory has no GitHub origin")
    try:
        prs = pages("repos/%s/pulls?state=open" % repo)
        prs = [p for p in prs
               if (not a.author or ((p.get("user") or {}).get("login") or "").lower() == a.author.lower())
               and (not a.head or p["head"]["ref"] == a.head)
               and (not a.head_prefix or p["head"]["ref"].startswith(a.head_prefix))
               and (not a.base or p["base"]["ref"] == a.base)]
        req_cache, rows = {}, []
        for p in sorted(prs, key=lambda p: p["number"]):
            base = p["base"]["ref"]
            if base not in req_cache:
                req_cache[base] = required_checks(repo, base)
            rows.append(row(repo, p, req_cache[base], RETRY_DELAY))
        updates = []
        if a.update:
            for r in rows:
                if r["behind_by"] and r["mergeable_state"] != "dirty":
                    try:
                        gh("repos/%s/pulls/%d/update-branch" % (repo, r["number"]), "PUT",
                           {"expected_head_sha": r["sha"]})
                        updates.append((r["number"], "update requested"))
                    except GhError as e:
                        updates.append((r["number"], "update failed: %s" % e))
    except GhError as e:
        print("prs_status: %s" % e, file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps({"repo": repo, "required": req_cache, "prs": rows,
                          "updates": [{"number": n, "result": s} for n, s in updates]}, indent=2))
        return 0
    for base, req in sorted(req_cache.items()):
        print("%s into %s: %s" % (repo, base, "required checks: " + ", ".join(req) if req is not None
                                  else "no required checks readable; showing every check"))
    if not rows:
        print("%s: no open PRs match" % repo)
    for r in rows:
        print(fmt(r))
    for n, s in updates:
        print("#%d %s" % (n, s))
    return 0


if __name__ == "__main__":
    sys.exit(main())
