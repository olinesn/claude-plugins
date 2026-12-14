#!/usr/bin/env python3
"""Compares what two versions of pr_check.py hold: the one at a git ref (default origin/main) and the one beside
this script. Use it before changing the private-names check or how the hook reads pull request descriptions, to see
what a change newly holds or lets through.

    python3 compare.py [--ref REF] [--cwd DIR] COMMANDS.json
    python3 compare.py [--ref REF] --transcripts [GB]

COMMANDS.json is a list of shell command lines, or {"group": [command lines]}; files they name are read from --cwd
(default: the current directory). --transcripts takes the Bash commands from the most recent session transcripts
in ~/.claude/projects, up to GB gigabytes of them (default 2), each run in the directory it ran in. That reads a
lot of disk: on a shared machine, run it under the machine's test lock.

It prints counts per group, then each command whose verdict changed, with every private name masked as <NAME>,
so its output is safe to paste. It does this twice: for the private-names check, then for the description check on
the commands that open a pull request (with the default headings, not each repo's template). A changed description
verdict marked "has the line" is one whose command holds the standard's first line: look at it for a false hold. The names come from the same list as the hook's ($PR_STANDARDS_PRIVATE_NAMES or
~/.claude/private-names.txt).
"""
import argparse, glob, importlib.util, json, os, signal, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def at_ref(ref):
    """pr_check.py as it is at a git ref, loaded as a module."""
    # REF:./path is relative to the directory git runs in, so no path through a symlink (/var, /tmp) is worked out
    text = subprocess.run(["git", "-C", HERE, "show", f"{ref}:./pr_check.py"], capture_output=True, text=True,
                          check=True).stdout
    path = os.path.join(tempfile.mkdtemp(), "pr_check_at_ref.py")
    with open(path, "w") as f:
        f.write(text)
    return load(path, "pr_check_at_ref")


def transcript_commands(gigabytes):
    """{command: the directory it ran in} from the most recent transcripts, up to gigabytes of them."""
    files = sorted(glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl")), key=os.path.getmtime, reverse=True)
    budget, out = gigabytes * (1 << 30), {}
    for path in files:
        budget -= os.path.getsize(path)
        if budget < 0:
            break
        with open(path, errors="replace") as f:
            for line in f:
                if '"Bash"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                content = (record.get("message") or {}).get("content") if isinstance(record, dict) else None
                for item in content if isinstance(content, list) else []:
                    if isinstance(item, dict) and item.get("type") == "tool_use" and item.get("name") == "Bash":
                        command = (item.get("input") or {}).get("command")
                        if isinstance(command, str):
                            out.setdefault(command, record.get("cwd") or "/")
    return out


class Slow(Exception):
    pass


def _alarm(*_):
    raise Slow()


def held(module, command, cwd):
    """True when that version holds the command, False when it lets it through, or what went wrong."""
    signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(5)  # a check that blocks counts as one, not as a hang of this script
    try:
        return bool(module.private_check({"tool_name": "Bash", "tool_input": {"command": command}}, cwd))
    except Slow:
        return "slow"
    except Exception as e:
        return f"error {type(e).__name__}"
    finally:
        signal.alarm(0)


def lacks(module, command, cwd):
    """What that version says the description of the pull request a command opens lacks, with the default headings
    ([] = nothing); None when it opens none or the description can't be read; or what went wrong."""
    signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(5)
    try:
        pr, _ = module.pull_request({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd})
        if not pr or pr["body"] is module.UNKNOWN:
            return None
        # "exact" is only ever set, to False, by versions whose missing() takes it
        return module.missing(pr["body"], None, *([pr["exact"]] if "exact" in pr else []))
    except Slow:
        return "slow"
    except Exception as e:
        return f"error {type(e).__name__}"
    finally:
        signal.alarm(0)


def said(gaps):
    """A description verdict in a few words."""
    if gaps is None:
        return "not read"
    if isinstance(gaps, str):
        return gaps
    if not gaps:
        return "passes"
    return "held for " + " and ".join(sorted({"the first line" if "disclosure" in g else "headings" for g in gaps}))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("commands", nargs="?", help="a JSON list of command lines, or {group: [command lines]}")
    parser.add_argument("--ref", default="origin/main", help="the git ref to compare with (default origin/main)")
    parser.add_argument("--cwd", default=os.getcwd(), help="where the commands run (default: here)")
    parser.add_argument("--transcripts", nargs="?", type=float, const=2.0, metavar="GB",
                        help="take the commands from recent session transcripts instead (default 2 GB)")
    args = parser.parse_args(argv)
    if (args.commands is None) == (args.transcripts is None):
        parser.error("give a commands file or --transcripts")
    before, after = at_ref(args.ref), load(os.path.join(HERE, "pr_check.py"), "pr_check_here")
    before.HOME = after.HOME = tempfile.mkdtemp()  # replayed commands don't belong in the hook's log
    names = after.private_names()
    if args.transcripts is not None:
        groups = {"transcripts": transcript_commands(args.transcripts)}
    else:
        with open(args.commands) as f:
            data = json.load(f)
        groups = data if isinstance(data, dict) else {"commands": data}
        groups = {g: {c: args.cwd for c in cmds} for g, cmds in groups.items()}

    def mask(text):
        for rx, _, _ in names:
            text = rx.sub("<NAME>", text)
        return text[:240].replace("\n", " ⏎ ")

    print(f"{len(names)} private names; held on {args.ref} vs here")
    changed = []
    for group, commands in groups.items():
        a = b = 0
        for command, cwd in commands.items():
            x, y = held(before, command, cwd), held(after, command, cwd)
            a += x is True
            b += y is True
            if x != y:
                changed.append(f"  {group}: {x} -> {y}: {mask(command)}")
        print(f"{group}: {len(commands)} commands, held on {args.ref} {a}, here {b}")
    print(f"{len(changed)} changed" + (":" if changed else ""))
    for line in changed:
        print(line)

    print(f"descriptions, default headings; held on {args.ref} vs here")
    changed = []
    for group, commands in groups.items():
        read = a = b = 0
        for command, cwd in commands.items():
            x, y = lacks(before, command, cwd), lacks(after, command, cwd)
            if x is None and y is None:
                continue
            read += 1
            a += isinstance(x, list) and bool(x)
            b += isinstance(y, list) and bool(y)
            if said(x) != said(y):
                line = isinstance(after.DISCLOSURE, str) and after.DISCLOSURE in command
                changed.append(f"  {group}: {said(x)} -> {said(y)}{' (has the line)' if line else ''}: {mask(command)}")
        print(f"{group}: {read} descriptions read, held on {args.ref} {a}, here {b}")
    print(f"{len(changed)} changed" + (":" if changed else ""))
    for line in changed:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
