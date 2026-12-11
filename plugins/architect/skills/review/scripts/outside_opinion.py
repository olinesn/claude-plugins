#!/usr/bin/env python3
"""An outside opinion for deep reviews: a model from another provider reads the same session record. Off unless
this machine turns it on.

Turn it on with one line naming a command that reads a prompt on standard input and prints its answer, either in
~/.claude/architect-outside-reviewer (lines starting with # are ignored) or in the ARCHITECT_OUTSIDE_REVIEWER
environment variable. Check the tool's own documentation for the flags that make it read standard input.

Turning it on sends the architect's rubric and this session's digest - what the person typed and what the tools
printed, not redacted - to whoever runs that model. Turn it on only on machines and for work where that is fine.

Usage: outside_opinion.py [--mode deep] [--focus TEXT] [--timeout SECONDS]
Prints "off" when not turned on (exit 0); otherwise the outside reviewer's report (exit 0), or why it failed (exit 1).
"""
import argparse, os, shlex, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
RUBRIC = os.path.join(HERE, "..", "..", "..", "agents", "architect.md")
OUTSIDE = """## This review
Mode: {mode}
Focus: {focus}

You are an outside reviewer from another provider. You can't run commands or open files: the digest below is all
you have. Mark every finding inferred unless the digest itself shows it. Number your findings R<n>.O1, R<n>.O2 and so
on, where <n> is the review number the digest's header gives. Leave out "Model and effort".

"""


def setting():
    cmd = os.environ.get("ARCHITECT_OUTSIDE_REVIEWER", "").strip()
    path = os.path.expanduser("~/.claude/architect-outside-reviewer")
    if not cmd and os.path.exists(path):
        lines = [ln.strip() for ln in open(path) if ln.strip() and not ln.lstrip().startswith("#")]
        cmd = lines[0] if lines else ""
    return cmd


def rubric():
    text = open(RUBRIC).read()
    if text.startswith("---"):  # drop the agent's frontmatter
        text = text.split("---", 2)[2]
    return text.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="deep")
    ap.add_argument("--focus", default="general review")
    ap.add_argument("--timeout", type=int, default=600)
    a = ap.parse_args()
    cmd = setting()
    if not cmd:
        print("off")
        return 0
    d = subprocess.run([sys.executable, os.path.join(HERE, "digest.py")], capture_output=True, text=True)
    if d.returncode:
        print("outside opinion: the digest failed: " + d.stderr.strip()[-300:])
        return 1
    prompt = rubric() + "\n\n" + OUTSIDE.format(mode=a.mode, focus=a.focus) + d.stdout
    try:
        r = subprocess.run(shlex.split(cmd), input=prompt, capture_output=True, text=True, timeout=a.timeout)
    except FileNotFoundError:
        print(f"outside opinion: command not found: {shlex.split(cmd)[0]}")
        return 1
    except subprocess.TimeoutExpired:
        print(f"outside opinion: no answer within {a.timeout} s")
        return 1
    if r.returncode or not r.stdout.strip():
        print(f"outside opinion: the command failed (exit {r.returncode}): " + (r.stderr.strip()[-300:] or "no output"))
        return 1
    print(r.stdout.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
