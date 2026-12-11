#!/usr/bin/env python3
"""Run a repo's Hypothesis property tests as a fuzzer, and check they are safe for CI.

  fuzz.py explore --root REPO --tests "CMD" --minutes M --out DIR [--first-seed N]
      Runs CMD again and again with HYPOTHESIS_PROFILE=explore and a new --hypothesis-seed each round, until the
      time is up. Collects each distinct failure (test, error, smallest falsifying example or a state machine's
      steps, seed that reproduces it) into DIR/failures.json and DIR/report.md. A round still running a minute
      past the time limit is stopped and reported as cut off, not as a round or a failure.
  fuzz.py check --root REPO --tests "CMD"
      Runs CMD twice under the ci profile: it must pass, or fail the same way both times, and Hypothesis must try
      the same inputs both times (no randomness in CI, and a fixed verdict for each mutant in mutation testing).

CMD is a pytest command run from REPO, e.g. "python -m pytest -q -p no:cacheprovider tests/test_x_properties.py".
The repo's conftest.py must register the `ci` and `explore` profiles (see SKILL.md).
"""
import argparse, json, os, re, subprocess, sys, time

# pytest pads a failure's header with underscores to the terminal width: a long test name gets just one each side
SECTION = re.compile(r"^_+ (\S+?) _+\s*$", re.M)
FAILED = re.compile(r"^FAILED (\S+)", re.M)
EXAMPLE = re.compile(r"(?:Falsifying example|Failing test case):\s*(\w+\((?:[^\n]*\)[ \t]*$|.*?^\s*\)[ \t]*$))", re.S | re.M)
# a failing state machine prints its steps instead, from `state = Machine()` to `state.teardown()`
STEPS = re.compile(r"^[ \t]*(state = \w+\(\)[ \t]*$.*?^[ \t]*state\.teardown\(\))[ \t]*$", re.S | re.M)
# each input Hypothesis tries, in verbose mode: `Trying example: f(...)` (`Test case:` in newer versions) with its
# continuation lines, and each `Draw n:` of st.data(). Not anchored: with -s, pytest's progress dot can come first
TRIED = re.compile(r"(?:Trying example|Test case|Draw \d+): [^\n]*(?:\n(?:[ \t][^\n]*|\)(?=\n|$)))*")


def run(cmd, root, profile, seed=None, timeout=1800):
    env = dict(os.environ, HYPOTHESIS_PROFILE=profile, COLUMNS="250")  # wide: headers and examples on one line
    # the profile on the command line too: Hypothesis then refuses a profile the repo never registered, where an
    # environment variable alone would be ignored and the run would quietly use the defaults
    full = cmd + f" --hypothesis-profile={profile}" + (f" --hypothesis-seed={seed}" if seed is not None else "") + " -rf"
    t0 = time.time()
    try:
        p = subprocess.run(full, shell=True, cwd=root, env=env, capture_output=True, text=True, timeout=timeout)
        out, code = p.stdout + p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        code = -1
    return code, out, time.time() - t0


def failures(out):
    """[(test, error line, falsifying example)] from pytest's failure sections."""
    found = []
    parts = SECTION.split(out)
    # parts: [before, name1, body1, name2, body2, ...]
    for name, body in zip(parts[1::2], parts[2::2]):
        if "short test summary" in name:
            continue
        elines = [ln[1:] for ln in body.splitlines() if ln.startswith("E ")]
        err = elines[0].strip() if elines else ""
        # newer Hypothesis: "Failing test case: f(...)" in the E lines; older: a "Falsifying example: f(...)" block
        text = "\n".join(elines) + "\n" + body
        steps, m = STEPS.search(text), EXAMPLE.search(text)
        if steps:  # one step per line, as Hypothesis printed them
            example = "\n".join(ln.strip() for ln in steps.group(1).splitlines())
        else:
            example = re.sub(r"\n\s+", " ", m.group(1)).replace("( ", "(").replace(", )", ")").strip() if m else ""
        found.append((name, err, example))
    if not found:  # no sections (e.g. -q with --tb=no): fall back to the summary lines
        found = [(t.split("::")[-1], "", "") for t in FAILED.findall(out)]
    return found


def inputs(out):
    """The inputs Hypothesis reported trying (verbose mode), in order; object addresses blanked."""
    return [re.sub(r"\bat 0x[0-9a-fA-F]+", "at 0x?", m.group(0)) for m in TRIED.finditer(out)]


def signature(test, err):
    # the same test failing with the same kind of error is one failure, whatever the input
    kind = re.split(r"[:(]", err, maxsplit=1)[0].strip() if err else ""
    return f"{test}|{kind}"


def cmd_explore(a):
    os.makedirs(a.out, exist_ok=True)
    seen, rounds, seed, cut = {}, 0, a.first_seed, None
    deadline = time.time() + a.minutes * 60
    profile_error = re.compile(r"(?:Profile|profile) '?\w+'? (?:is not registered|has not been registered)|"
                               r"InvalidArgument.*profile|unrecognized arguments: --hypothesis")
    while time.time() < deadline:
        code, out, secs = run(a.tests, a.root, "explore", seed, timeout=max(60, deadline - time.time() + 60))
        if profile_error.search(out):
            sys.exit("the repo's conftest.py doesn't register the 'explore' profile (see SKILL.md)")
        if code == -1:
            # the timeout is a minute past the time limit: this round was unfinished, not failed, so it isn't counted
            cut = (seed, secs)
            print(f"seed {seed}: cut off at the time limit after {secs:.0f}s, unfinished, so not counted", flush=True)
            break
        rounds += 1
        if code not in (0, 1):
            if "no tests ran" in out or code == 5:
                sys.exit("no tests ran: check the test command")
            print(f"round {rounds} (seed {seed}): pytest exited {code}\n" + out[-1500:])
            break
        for test, err, example in failures(out) if code == 1 else []:
            sig = signature(test, err)
            if sig not in seen:
                seen[sig] = {"test": test, "error": err, "example": example, "seed": seed,
                             "reproduce": f"HYPOTHESIS_PROFILE=explore {a.tests} --hypothesis-seed={seed}",
                             "first_round": rounds}
                print(f"  NEW FAILURE {test}: {err[:100]}")
        print(f"round {rounds}: seed {seed}, {'pass' if code == 0 else 'fail'}, {secs:.0f}s, "
              f"{len(seen)} distinct failure(s) so far", flush=True)
        seed += 1
    report = {"rounds": rounds, "seeds": [a.first_seed, seed - 1], "minutes": a.minutes, "tests": a.tests,
              "cut_off_seed": cut[0] if cut else None, "failures": list(seen.values())}
    with open(os.path.join(a.out, "failures.json"), "w") as f:
        json.dump(report, f, indent=2)
    done = (f"{rounds} rounds of `{a.tests}` under the explore profile, seeds {a.first_seed}–{seed - 1}." if rounds
            else f"No round of `{a.tests}` finished under the explore profile.")
    if cut:
        done += (f" Seed {cut[0]} was cut off at the time limit after {cut[1]:.0f}s, unfinished, so it isn't counted"
                 + ("." if rounds else ": give it more minutes, or rerun that seed alone, since a test that never "
                    "finishes is a finding."))
    lines = [f"# Fuzz run: {len(seen)} distinct failure(s)", "", done, ""]
    for i, x in enumerate(seen.values(), 1):
        lines += [f"## {i}. `{x['test']}`", "", f"Error: `{x['error']}`", "", "Smallest failing input:", "```",
                  x["example"] or "(not printed)", "```", f"Reproduce: `{x['reproduce']}`", ""]
    with open(os.path.join(a.out, "report.md"), "w") as f:
        f.write("\n".join(lines))
    print(f"\n{len(seen)} distinct failure(s) in {rounds} rounds" + (f" (seed {cut[0]} cut off, not counted)" if cut
          else "") + f"; report in {a.out}/report.md")


def cmd_check(a):
    results, tried = [], []
    for i in (1, 2):
        # verbose and uncaptured, so Hypothesis prints each input it tries: a profile that isn't derandomized passes
        # twice just as well, while trying other inputs each time
        code, out, secs = run(a.tests + " -s --hypothesis-verbosity=verbose", a.root, "ci")
        if re.search(r"Profile '\w+' (?:is not registered|has not been registered)", out):
            sys.exit("the repo's conftest.py doesn't register the 'ci' profile (see SKILL.md)")
        results.append((code, sorted(t for t, _, _ in failures(out)) if code == 1 else []))
        tried.append(inputs(out))
        print(f"ci run {i}: exit {code}, {secs:.1f}s, {len(tried[-1])} inputs"
              + (f", failing: {results[-1][1]}" if results[-1][1] else ""))
    if results[0] != results[1]:
        sys.exit("NOT DETERMINISTIC: the ci profile gave different results on two runs; it would flake in CI. "
                 "Check derandomize=True, database=None and deadline=None in the ci profile")
    if tried[0] != tried[1]:
        n = next((i for i, (x, y) in enumerate(zip(*tried)) if x != y), min(map(len, tried)))
        first = [t[n][:200] if n < len(t) else "(none)" for t in tried]
        sys.exit(f"NOT DETERMINISTIC: the ci profile tried different inputs on two runs (input {n + 1}: "
                 f"{first[0]!r}, then {first[1]!r}). A rare input could turn CI red at random, and a mutant's verdict "
                 "could change from run to run. Check derandomize=True and database=None in the ci profile, and any "
                 "@settings on a test that overrides them")
    if not tried[0]:
        print("note: Hypothesis reported no inputs (verbosity set on the tests?), so only the results were compared")
    print("deterministic: the same result and the same inputs both runs" + ("" if results[0][0] == 0 else
          " (failing the same way both times: pin and fix, or mark xfail(strict=True) with the finding's link)"))
    sys.exit(0 if results[0][0] == 0 else 1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("explore")
    e.add_argument("--root", required=True)
    e.add_argument("--tests", required=True)
    e.add_argument("--minutes", type=float, default=10)
    e.add_argument("--out", required=True)
    e.add_argument("--first-seed", type=int, default=1)
    e.set_defaults(fn=cmd_explore)
    c = sub.add_parser("check")
    c.add_argument("--root", required=True)
    c.add_argument("--tests", required=True)
    c.set_defaults(fn=cmd_check)
    a = ap.parse_args()
    a.root = os.path.abspath(a.root)
    a.fn(a)


if __name__ == "__main__":
    main()
