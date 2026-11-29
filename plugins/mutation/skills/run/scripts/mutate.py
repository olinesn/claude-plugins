#!/usr/bin/env python3
"""Mutation-testing harness: applies hand-written mutants to isolated copies of a
repository, runs a test command against each, and records what the tests caught.

  mutate.py baseline --root REPO --target FILE --tests "CMD" --out DIR [--jobs N] [--rounds N] [--coverage]
  mutate.py run      --out DIR --mutants mutants.json [--only M1,M2] [--tests "CMD"] [--timeout S] [--sync FILE...]
  mutate.py report   --out DIR --mutants mutants.json

A mutant (one entry in mutants.json):
  {"id": "M1", "file": "pkg/mod.py", "line": 120, "operator": "ROR",
   "description": "the gap check uses > instead of >=",
   "find": "if gap >= limit:", "replace": "if gap > limit:"}
`find` must occur exactly once in the file, or `line` must say which occurrence.
After a run, triage survivors by adding "equivalent": true and "reason": "..." to
the mutant; `report` then leaves it out of the score.

Outcomes: killed (tests failed), timeout (tests hung; counted as caught),
survived (tests passed: a gap, or an equivalent mutant), invalid (did not apply or
does not compile; not counted).
"""
import argparse, concurrent.futures as cf, json, os, re, shutil, signal
import statistics, subprocess, sys, tempfile, threading, time

IGNORE = shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".venv*", "venv", "node_modules",
                                ".tox", ".nox", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                                "build", "dist", "*.egg-info", ".mutation")
FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.M)
_print_lock = threading.Lock()


def say(*a):
    with _print_lock:
        print(*a, flush=True)


def load(path):
    with open(path) as f:
        return json.load(f)


def dump(obj, path):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def env_for(ws):
    env = dict(os.environ)
    # the workspace copy must win over an editable install of the original
    env["PYTHONPATH"] = ws + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    # never reuse bytecode: a mutant and the original can share size and mtime second
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_tests(cmd, ws, timeout):
    """Run the test command in a workspace. Returns (status, seconds, output tail, failing tests)."""
    t0 = time.time()
    p = subprocess.Popen(cmd, shell=True, cwd=ws, env=env_for(ws), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
        status = "pass" if p.returncode == 0 else "fail"
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = p.communicate()
        status = "timeout"
    dt = time.time() - t0
    return status, dt, (out or "")[-3000:], FAILED.findall(out or "")[:5]


def make_workspaces(root, out, n):
    paths = []
    for i in range(n):
        ws = os.path.join(out, "ws", str(i))
        if os.path.exists(ws):
            shutil.rmtree(ws)
        shutil.copytree(root, ws, ignore=IGNORE, symlinks=True)
        paths.append(ws)
    return paths


def missing_lines(cmd, ws, target, timeout):
    """Lines of the target the tests never ran, when the command is a Python pytest run."""
    m = re.match(r"^\s*(\S*python[\d.]*)\s+-m\s+pytest\b(.*)$", cmd)
    if not m:
        return None, "coverage skipped: the test command is not `<python> -m pytest ...`"
    py, rest = m.groups()
    chk = subprocess.run([py, "-c", "import coverage"], capture_output=True)
    if chk.returncode:
        return None, f"coverage skipped: `coverage` is not installed for {py}"
    data = os.path.join(ws, ".coverage.mutation")
    cov = f"{py} -m coverage run --data-file={data} --include={target} -m pytest{rest}"
    run_tests(cov, ws, timeout)
    js = os.path.join(ws, "cov.json")
    subprocess.run([py, "-m", "coverage", "json", f"--data-file={data}", "-o", js], cwd=ws,
                   capture_output=True)
    try:
        files = load(js)["files"]
    except Exception:
        return None, "coverage failed to produce data"
    for k, v in files.items():
        if os.path.normpath(k).endswith(os.path.normpath(target)):
            note = ("lines run only in child processes may show as uncovered"
                    if v["missing_lines"] else "")
            # missing_lines, not executed_lines: coverage reports a multi-line statement under its
            # first line only, so a continuation line is in neither list but did run
            return sorted(v["missing_lines"]), note
    return [], "no line of the target ran under coverage"


def cmd_baseline(a):
    root, out = os.path.abspath(a.root), os.path.abspath(a.out)
    target = os.path.normpath(a.target)
    if not os.path.isfile(os.path.join(root, target)):
        sys.exit(f"target {target} not found under {root}")
    os.makedirs(out, exist_ok=True)
    say(f"copying {root} into {a.jobs} workspace(s) under {out}/ws ...")
    wss = make_workspaces(root, out, a.jobs)

    # 1. green and stable: every workspace at once, several rounds, as the mutants will run
    runs = []
    for r in range(a.rounds):
        with cf.ThreadPoolExecutor(a.jobs) as ex:
            res = list(ex.map(lambda ws: run_tests(a.tests, ws, a.max_seconds), wss))
        for status, dt, tail, failed in res:
            runs.append({"round": r + 1, "status": status, "seconds": round(dt, 1), "failed": failed,
                         "tail": tail if status != "pass" else ""})
        say(f"baseline round {r + 1}/{a.rounds}: " +
            ", ".join(f"{s} {dt:.1f}s" for s, dt, _, _ in res))
    bad = [x for x in runs if x["status"] != "pass"]
    times = [x["seconds"] for x in runs if x["status"] == "pass"]

    # 2. canary: with the target emptied the tests must fail, or they are not testing this copy
    canary = None
    if not bad:
        path = os.path.join(wss[0], target)
        orig = open(path, "rb").read()
        try:
            open(path, "w").close()
            status, dt, tail, _ = run_tests(a.tests, wss[0], max(times) * 3 + 30)
        finally:
            open(path, "wb").write(orig)
        canary = {"status": status, "seconds": round(dt, 1)}
        say(f"canary (target emptied): tests {status} -> "
            + ("ok, the tests exercise the workspace copy" if status != "pass"
               else "PROBLEM: tests pass without the target; they are not testing it"))

    cov, cov_note = (None, "coverage not requested")
    if a.coverage and not bad:
        cov, cov_note = missing_lines(a.tests, wss[0], target, max(times) * 3 + 60)
        say(f"coverage: {len(cov)} statement line(s) of {target} never ran" if cov is not None else cov_note)

    base = {"root": root, "target": target, "tests": a.tests, "jobs": a.jobs, "workspaces": wss,
            "runs": runs, "flaky_or_failing": bool(bad),
            "median_seconds": statistics.median(times) if times else None,
            "max_seconds": max(times) if times else None,
            "canary": canary, "missing_lines": cov, "coverage_note": cov_note}
    dump(base, os.path.join(out, "baseline.json"))
    if bad:
        say(f"NOT READY: {len(bad)} of {len(runs)} baseline runs did not pass. Failing: "
            + ", ".join(sorted({t for x in bad for t in x["failed"]}) or ["see baseline.json"]))
        sys.exit(1)
    if canary and canary["status"] == "pass":
        sys.exit(1)
    say(f"ready: median {base['median_seconds']:.1f}s per test run, max {base['max_seconds']:.1f}s")


def apply(m, ws):
    """Apply a mutant in a workspace. Returns (original bytes, None) or (None, why invalid)."""
    path = os.path.join(ws, m["file"])
    if not os.path.isfile(path):
        return None, f"no such file {m['file']}"
    orig = open(path, "rb").read()
    text = orig.decode("utf-8")
    find, repl = m.get("find", ""), m.get("replace", "")
    if not find or find == repl:
        return None, "empty find, or replace equals find"
    starts = [i.start() for i in re.finditer(re.escape(find), text)]
    if not starts:
        return None, "find text not in file"
    if len(starts) > 1:
        if not m.get("line"):
            return None, f"find text occurs {len(starts)} times and no line given"
        starts = [s for s in starts if text.count("\n", 0, s) + 1 <= m["line"] <= text.count("\n", 0, s + len(find)) + 1]
        if len(starts) != 1:
            return None, f"find text not unique at line {m['line']}"
    s = starts[0]
    new = text[:s] + repl + text[s + len(find):]
    with open(path, "w", encoding="utf-8") as f:
        f.write(new)
    if path.endswith(".py"):
        try:
            compile(new, path, "exec")
        except (SyntaxError, ValueError) as e:
            open(path, "wb").write(orig)
            return None, f"does not compile: {type(e).__name__}: {e}"[:200]
    return orig, None


def cmd_run(a):
    out = os.path.abspath(a.out)
    base = load(os.path.join(out, "baseline.json"))
    if base["flaky_or_failing"]:
        sys.exit("baseline is not green and stable; fix that first (see baseline.json)")
    tests = a.tests or base["tests"]
    timeout = a.timeout or max(base["max_seconds"] * 3, base["max_seconds"] + 30)
    mutants = load(a.mutants)
    ids = [m["id"] for m in mutants]
    if len(ids) != len(set(ids)):
        sys.exit("mutant ids are not unique")
    only = set(a.only.split(",")) if a.only else None
    todo = [m for m in mutants if not only or m["id"] in only]
    rpath = os.path.join(out, "results.json")
    results = load(rpath) if os.path.exists(rpath) else {}
    missing = set(base["missing_lines"]) if base.get("missing_lines") is not None else None

    pool = list(base["workspaces"])
    for rel in a.sync or []:
        # e.g. a test written after the baseline: copy it from the real repo into every workspace
        src = os.path.join(base["root"], rel)
        for ws in pool:
            os.makedirs(os.path.dirname(os.path.join(ws, rel)), exist_ok=True)
            shutil.copy2(src, os.path.join(ws, rel))
        say(f"synced {rel} into {len(pool)} workspace(s)")
    lock = threading.Lock()
    say(f"running {len(todo)} mutant(s) on {len(pool)} worker(s), timeout {timeout:.0f}s each")

    def one(m):
        with lock:
            ws = pool.pop()
        try:
            orig, why = apply(m, ws)
            if why:
                r = {"outcome": "invalid", "why": why}
            else:
                try:
                    status, dt, tail, failed = run_tests(tests, ws, timeout)
                finally:
                    open(os.path.join(ws, m["file"]), "wb").write(orig)
                outcome = {"fail": "killed", "pass": "survived", "timeout": "timeout"}[status]
                r = {"outcome": outcome, "seconds": round(dt, 1), "killed_by": failed,
                     "tail": tail if outcome in ("killed", "timeout") and not failed else ""}
                if outcome == "survived":
                    r["tail"] = ""
            if missing is not None and m.get("line") and m["file"] == base["target"]:
                r["line_covered"] = m["line"] not in missing
            r["tests"] = tests
            with lock:
                results[m["id"]] = r
                dump(results, rpath)
            extra = (" by " + ", ".join(r["killed_by"][:2])) if r.get("killed_by") else ""
            extra += f" ({r['why']})" if r.get("why") else ""
            say(f"  {m['id']:>4} {r['outcome'].upper():9} {m.get('description', '')[:70]}{extra}")
            return r
        finally:
            with lock:
                pool.append(ws)

    with cf.ThreadPoolExecutor(len(pool)) as ex:
        list(ex.map(one, todo))
    say(f"results in {rpath}")


def score(mutants, results):
    c = {"killed": 0, "timeout": 0, "survived": 0, "equivalent": 0, "invalid": 0, "not run": 0}
    for m in mutants:
        r = results.get(m["id"])
        if not r:
            c["not run"] += 1
        elif r["outcome"] == "survived" and m.get("equivalent"):
            c["equivalent"] += 1
        else:
            c[r["outcome"]] += 1
    caught = c["killed"] + c["timeout"]
    denom = caught + c["survived"]
    return c, (caught / denom if denom else None)


def cmd_report(a):
    out = os.path.abspath(a.out)
    base = load(os.path.join(out, "baseline.json"))
    mutants = load(a.mutants)
    results = load(os.path.join(out, "results.json"))
    c, s = score(mutants, results)
    L = [f"# Mutation report: `{base['target']}`", "",
         f"Tests: `{base['tests']}` (median {base['median_seconds']:.1f}s per run)", "",
         f"**Mutation score: {s:.0%}** ({c['killed'] + c['timeout']} caught of "
         f"{c['killed'] + c['timeout'] + c['survived']})" if s is not None else "**No scorable mutants**",
         "", " · ".join(f"{k}: {v}" for k, v in c.items() if v), ""]
    if base.get("coverage_note"):
        L += [f"_Coverage: {base['coverage_note']}_", ""]
    L += ["| id | line | operator | mutant | outcome | detail |", "|---|---|---|---|---|---|"]
    order = {"survived": 0, "timeout": 1, "killed": 2, "invalid": 3}
    for m in sorted(mutants, key=lambda m: (order.get(results.get(m["id"], {}).get("outcome"), 4),
                                            m.get("line") or 0)):
        r = results.get(m["id"], {})
        o = r.get("outcome", "not run")
        if o == "survived" and m.get("equivalent"):
            o, detail = "equivalent", m.get("reason", "")
        elif o == "survived":
            o = "**SURVIVED**"
            detail = "line not covered" if r.get("line_covered") is False else m.get("gap", "")
        elif o in ("killed", "timeout"):
            detail = ", ".join(f"`{t.split('::')[-1]}`" for t in r.get("killed_by", [])[:2])
        else:
            detail = r.get("why", "")
        L.append(f"| {m['id']} | {m.get('line', '')} | {m.get('operator', '')} | "
                 f"{m.get('description', '').replace('|', '/')} | {o} | {detail.replace('|', '/')} |")
    surv = [m for m in mutants if results.get(m["id"], {}).get("outcome") == "survived"
            and not m.get("equivalent")]
    if surv:
        L += ["", "## Surviving mutants", ""]
        for m in surv:
            L += [f"### {m['id']}: {m.get('description', '')}", f"`{m['file']}:{m.get('line', '?')}`", "",
                  "```diff", *("- " + x for x in m["find"].splitlines()),
                  *("+ " + x for x in m["replace"].splitlines()), "```", ""]
            if m.get("gap"):
                L += [f"Why no test caught it: {m['gap']}", ""]
    text = "\n".join(L) + "\n"
    path = os.path.join(out, "report.md")
    open(path, "w").write(text)
    print(text)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("baseline")
    b.add_argument("--root", required=True)
    b.add_argument("--target", required=True, help="file to mutate, relative to root")
    b.add_argument("--tests", required=True, help="shell command, run from the workspace root")
    b.add_argument("--out", required=True)
    b.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1))
    b.add_argument("--rounds", type=int, default=2)
    b.add_argument("--max-seconds", type=float, default=900)
    b.add_argument("--coverage", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("--out", required=True)
    r.add_argument("--mutants", required=True)
    r.add_argument("--only")
    r.add_argument("--tests", help="override the baseline's test command (e.g. to check a new test)")
    r.add_argument("--timeout", type=float)
    r.add_argument("--sync", nargs="*", help="files (relative to root) to copy from the repo into the "
                   "workspaces first, e.g. a newly written test")
    p = sub.add_parser("report")
    p.add_argument("--out", required=True)
    p.add_argument("--mutants", required=True)
    a = ap.parse_args()
    {"baseline": cmd_baseline, "run": cmd_run, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    main()
