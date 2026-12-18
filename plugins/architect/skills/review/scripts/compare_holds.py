#!/usr/bin/env python3
"""Compare two versions of answer_check.py on real commands: which past Bash commands that name a review's recording
each one would hold.

Before changing how answer_check.py decides to hold a command, run this on the owner's Mac (where the transcripts
are) and give its counts in the pull request. It reads every Bash call in the transcripts whose command names
`event review.run`, and for each version asks whether the command would record (`would_record()`) and whether the
hook would find a record with finding ids in it (`records_in()`, which reads --data-file paths that may be gone by
now). A command is "held" when both are true and its review's findings have no answer, which this doesn't check: the
transcript is the same for both versions.

    compare_holds.py                      origin/main's answer_check.py against the one beside this script
    compare_holds.py --base 0.1.24.py     a file instead of a git ref
    compare_holds.py --projects DIR       transcripts elsewhere than ~/.claude/projects

Prints the number of commands, how each version's would_record() splits them, and each command whose would_record()
or hold changes (the first --show characters of each). Exit 0, or 2 when the base can't be read."""
import argparse, glob, importlib.util, json, os, re, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
RECORDING = re.compile(r"\bevent\s+review\.run\b")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def base_file(base):
    """The base version's file: a path, or a git ref read from this script's repository."""
    if os.path.isfile(base):
        return base
    top = subprocess.run(["git", "-C", HERE, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    rel = os.path.relpath(os.path.join(HERE, "answer_check.py"), top.stdout.strip())
    shown = subprocess.run(["git", "-C", HERE, "show", f"{base}:{rel}"], capture_output=True, text=True)
    if top.returncode or shown.returncode:
        sys.exit(f"can't read {base}:{rel}: {(shown.stderr or top.stderr).strip()}")
    fd, path = tempfile.mkstemp(suffix="-answer_check.py")
    with os.fdopen(fd, "w") as f:
        f.write(shown.stdout)
    return path


def commands(projects):
    """Each distinct Bash command in the transcripts that names the recording, with the folder it ran in."""
    seen, out = set(), []
    for path in sorted(glob.glob(os.path.join(projects, "*", "*.jsonl"))):
        try:
            with open(path, errors="replace") as f:
                for line in f:
                    if "review.run" not in line or '"tool_use"' not in line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    content = (entry.get("message") or {}).get("content")
                    for block in content if isinstance(content, list) else []:
                        if not (isinstance(block, dict) and block.get("type") == "tool_use"
                                and block.get("name") == "Bash"):
                            continue
                        command = (block.get("input") or {}).get("command") or ""
                        if RECORDING.search(command) and command not in seen:
                            seen.add(command)
                            out.append((command, entry.get("cwd") or os.getcwd()))
        except OSError:
            continue
    return out


def judge(module, command, cwd):
    """(would_record, held): held needs a record with finding ids too."""
    try:
        records = module.would_record(command)
        return records, bool(records) and any(ids for ids, _ in module.records_in(command, cwd))
    except Exception as e:  # a version that crashes on a command is worth seeing
        return f"error {e!r}", f"error {e!r}"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--base", default="origin/main", help="a git ref or a file (default origin/main)")
    p.add_argument("--new", default=os.path.join(HERE, "answer_check.py"), help="the version to compare")
    p.add_argument("--projects", default=os.path.expanduser("~/.claude/projects"))
    p.add_argument("--show", type=int, default=300, help="characters of each changed command to print")
    a = p.parse_args(argv)
    base, new = load(base_file(a.base), "answer_check_base"), load(a.new, "answer_check_new")
    rows = commands(a.projects)
    split, changed = {}, []
    for command, cwd in rows:
        b, n = judge(base, command, cwd), judge(new, command, cwd)
        split[(b[0], n[0])] = split.get((b[0], n[0]), 0) + 1
        if b != n:
            changed.append((b, n, command))
    print(f"{len(rows)} distinct Bash commands name the recording, in {a.projects}")
    for (b, n), count in sorted(split.items(), key=str):
        print(f"  would_record: base {b}, new {n}: {count}")
    holds = [c for c in changed if c[0][1] != c[1][1]]
    print(f"{len(changed)} change would_record or the hold; {len(holds)} change the hold "
          f"({sum(1 for c in holds if c[0][1] is True)} no longer held, "
          f"{sum(1 for c in holds if c[1][1] is True)} newly held)")
    for b, n, command in changed:
        print(f"--- base would_record={b[0]} held={b[1]}; new would_record={n[0]} held={n[1]}")
        print("    " + command[:a.show].replace("\n", "\n    "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
