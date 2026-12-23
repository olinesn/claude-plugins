#!/usr/bin/env python3
"""Compare two versions of digest.py on real sessions: what each one tells the next reviewer, an audit's arbiter and
the session that records the audit.

Before changing how digest.py groups or hides reviews, run this on the owner's Mac (where the transcripts are) and
give its counts in the pull request. It runs both versions on every main-session transcript that started a reviewer
and compares the exit code and the review number; and, for each that started an audit's arbiter too:
- --arbiter: the exit code, the number, how many reports it judges, their text under each letter, how many reviewer
  calls and reviewer subagents still show their model, and whether it warns that the audit is no longer blind
  (expected here: most audits' keys were printed after they ended). It is written with no length limit, so no call is
  cut before it can be counted;
- --audit-key: the exit code, the number, and whether the letters stand for the same models and efforts.

    compare_digests.py                    origin/main's digest.py (git fetch first) against the one beside this script
    compare_digests.py --base e53b693     another git ref, or a file
    compare_digests.py --projects DIR     transcripts elsewhere than ~/.claude/projects

Prints counts, and for each transcript that differs an id (the first 12 characters of its path's SHA-256) and what
differs: never a transcript's text, path or title. The digests it writes hold all of that, so they go to a temporary
folder and are deleted. It only reads the transcripts; one that is written to while it is compared (a session still
running) is tried again, and left out if it keeps changing. Exit 0 whether or not anything differs, or 2 when the
base can't be read or nothing was compared."""
import argparse, glob, hashlib, io, json, os, re, subprocess, sys, tarfile, tempfile, time
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
TRIES = 3
COMPARED = ("letters", "report text")  # what is only compared, never printed
NO_LIMIT = str(10 ** 9)  # characters, for --max-chars
NUMBER = re.compile(r"^this review is number (\d+) in this session", re.M)
KEY_NUMBER = re.compile(r"^review (\d+) is an audit", re.M)
KEY_LETTER = re.compile(r"^Reviewer ([A-Z]): (model \S+ effort \S+|the outside opinion)", re.M)
STEPS = re.compile(r"^steps: (\d+)", re.M)
JUDGED = re.compile(r"\n# Reports to judge\n[^\n]*\n\n(?=## Reviewer [A-Z]\n)")
LETTER = re.compile(r"^## Reviewer ([A-Z])$", re.M)
CALL = re.compile(r"^\[\d+\] (?:\(\+\d+s\) )?CALL Agent: (\{.*)$", re.M)
# a reviewer's line in the list of subagents, unless it only says that it is one
SUBAGENT = re.compile(r"^- (?:architect:)?architect: (?!a reviewer \(hidden)", re.M)


class Unreadable(Exception):
    """The base version can't be read."""


def base_file(base, folder):
    """The base version's digest.py: a file, or a git ref, whose scripts folder is copied to folder (digest.py reads
    the outside reviewer's name from the script beside it)."""
    if os.path.isfile(base):
        return os.path.abspath(base)
    top = subprocess.run(["git", "-C", HERE, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode:
        raise Unreadable(f"can't read {base}: {top.stderr.strip()}")
    root = top.stdout.strip()
    rel = os.path.relpath(HERE, os.path.realpath(root)).replace(os.sep, "/")
    tar = subprocess.run(["git", "-C", root, "archive", "--format=tar", f"{base}:{rel}"], capture_output=True)
    if tar.returncode:
        raise Unreadable(f"can't read {base}:{rel}: {tar.stderr.decode('utf-8', 'replace').strip()}")
    with tarfile.open(fileobj=io.BytesIO(tar.stdout)) as files:
        for member in files:
            if member.isfile() and member.name.endswith(".py") and "/" not in member.name:
                with open(os.path.join(folder, member.name), "wb") as f:
                    f.write(files.extractfile(member).read())
    path = os.path.join(folder, "digest.py")
    if not os.path.isfile(path):
        raise Unreadable(f"can't read {base}:{rel}: it has no digest.py")
    return path


def kinds(path):
    """The reviewers a transcript's session started: "architect", "arbiter", both or neither."""
    found = set()
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"subagent_type"' not in line or '"tool_use"' not in line:
                continue
            try:
                content = json.loads(line)["message"]["content"]
            except (ValueError, KeyError, TypeError):
                continue
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Agent":
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    found.add(str(inp.get("subagent_type", "")).split(":")[-1])
    return found & {"architect", "arbiter"}


def shows_model(call):
    """Whether an Agent call's step (its input as JSON, then maybe a note) is a reviewer's and names its model."""
    try:
        inp, _ = json.JSONDecoder().raw_decode(call)
    except ValueError:  # hiding a word can break the JSON: read the two fields as text
        kind = re.search(r'"subagent_type": "([^"]*)"', call)
        return bool(kind) and kind.group(1).split(":")[-1] == "architect" and '"model": ' in call
    return str(inp.get("subagent_type", "")).split(":")[-1] == "architect" and bool(inp.get("model"))


def number(pattern, text):
    m = pattern.search(text)
    return int(m.group(1)) if m else None


def judged(text):
    """The end of an arbiter's digest, from the first judged report on, or "". Its heading is looked for after the
    last step, since a step or a report of a session about digests can quote one."""
    last = text.find(f"\n[{number(STEPS, text)}] ")
    m = JUDGED.search(text, last) if last >= 0 else None
    return text[m.end():] if m else ""


class Version:
    """One version of digest.py, run as the skill runs it."""

    def __init__(self, script, env):
        self.script, self.env, self.seconds = script, env, 0.0

    def run(self, folder, *args):
        """(its exit code, what it printed), or ("timeout", "")."""
        start = time.monotonic()
        try:
            r = subprocess.run([sys.executable, self.script, *args], cwd=folder, env=dict(self.env, TMPDIR=folder),
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
            return r.returncode, r.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            return "timeout", ""
        finally:
            self.seconds += time.monotonic() - start

    def digest(self, folder, *args):
        """(its exit code, the digest it wrote)."""
        out = os.path.join(folder, "digest.md")
        code, _ = self.run(folder, *args, "--out", out)
        if not os.path.exists(out):
            return code, ""
        with open(out, encoding="utf-8", errors="replace") as f:
            text = f.read()
        os.remove(out)
        return code, text

    def says(self, path, audit):
        """What it says about one transcript: a dict of numbers and flags, but for the key's letters, which name
        models, and the judged reports' hash, which are only compared."""
        with tempfile.TemporaryDirectory() as folder:
            code, text = self.digest(folder, path)
            said = {"exit": code, "number": number(NUMBER, text.partition("\n[1] ")[0])}
            if audit:
                code, text = self.digest(folder, path, "--arbiter", "--max-chars", NO_LIMIT)
                head, reports = text.partition("\n[1] ")[0], judged(text)
                said.update({"arbiter exit": code, "arbiter number": number(NUMBER, head),
                             "judged": len(set(LETTER.findall(reports))),
                             "report text": hashlib.sha256(reports.encode()).hexdigest() if reports else None,
                             "models shown": sum(map(shows_model, CALL.findall(text))) + len(SUBAGENT.findall(head)),
                             "warned": "this audit is no longer blind" in head})
                code, text = self.run(folder, path, "--audit-key")
                said.update({"key exit": code, "key number": number(KEY_NUMBER, text),
                             "letters": sorted(KEY_LETTER.findall(text))})
            return said


def stamp(path):
    s = os.stat(path)
    return s.st_size, s.st_mtime_ns


def compare(path, versions):
    """[what each version says], and whether it is an audit; None when it has no reviewer; "changing" when it was
    written to during each try, "unreadable" when it can't be read."""
    try:
        for _ in range(TRIES):
            before = stamp(path)
            found = kinds(path)
            if "architect" not in found:
                return None
            said = [v.says(path, "arbiter" in found) for v in versions]
            if stamp(path) == before:
                return said, "arbiter" in found
    except OSError:
        return "unreadable"
    return "changing"


def exits(rows, field):
    count = Counter((b[field], n[field]) for _, b, n in rows)
    return ", ".join(f"base {b}, new {n}: {c}" for (b, n), c in sorted(count.items(), key=str))


def agreement(rows, field):
    """How many agree on a field, and how many versions gave none (a change of wording could hide a difference)."""
    same = sum(b[field] == n[field] for _, b, n in rows)
    none = [sum(said[i][field] in (None, []) for said in rows) for i in (1, 2)]
    return f"the same on {same} of {len(rows)}" + (f" (not found: base {none[0]}, new {none[1]})" if any(none) else "")


def report(rows):
    """The lines that say how the versions compare: rows of (id, base's, new's)."""
    audits = [r for r in rows if "judged" in r[1]]
    out = [f"digest: exit {exits(rows, 'exit')}", f"  review number: {agreement(rows, 'number')}"]
    if audits:
        def total(field):
            return "base {}, new {}".format(*(sum(bool(r[i][field]) for r in audits) for i in (1, 2)))
        out += [f"--arbiter on the {len(audits)} audits: exit {exits(audits, 'arbiter exit')}",
                f"  review number: {agreement(audits, 'arbiter number')}",
                f"  reports judged: {agreement(audits, 'judged')} (base {sum(b['judged'] for _, b, _ in audits)}, "
                f"new {sum(n['judged'] for _, _, n in audits)} in all)",
                f"  report text: {agreement(audits, 'report text')}",
                f"  audits where a reviewer still shows its model: {total('models shown')}",
                f"  audits it says are no longer blind: {total('warned')}",
                f"--audit-key on them: exit {exits(audits, 'key exit')}",
                f"  review number: {agreement(audits, 'key number')}",
                f"  letters: {agreement(audits, 'letters')}"]
    different = [(i, [k for k in b if b[k] != n[k]], b, n) for i, b, n in rows if b != n]
    out.append(f"{len(different)} of {len(rows)} transcripts differ")
    for i, fields, b, n in different:
        out.append(f"  {i}: " + "; ".join(f"{k} differ{'s' if k != 'letters' else ''}" if k in COMPARED else
                                          f"{k} {b[k]} -> {n[k]}" for k in fields))
    return out


def fingerprint(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:12]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--base", default="origin/main", help="a git ref or a digest.py (default origin/main)")
    p.add_argument("--new", default=os.path.join(HERE, "digest.py"), help="the digest.py to compare")
    p.add_argument("--projects", default=os.path.expanduser("~/.claude/projects"))
    a = p.parse_args(argv)
    projects = os.path.abspath(a.projects)
    # not this session's id, nor an outside reviewer turned on for it; no .pyc files beside either version
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "ARCHITECT_OUTSIDE_REVIEWER")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if os.path.basename(projects) == "projects":  # where digest.py looks for the session a fork came from
        env["CLAUDE_CONFIG_DIR"] = os.path.dirname(projects)
    rows, left_out = [], Counter()
    with tempfile.TemporaryDirectory() as folder:
        try:
            versions = [Version(base_file(a.base, folder), env), Version(os.path.abspath(a.new), env)]
            prints = [fingerprint(v.script) for v in versions]
        except (Unreadable, OSError) as e:
            print(e, file=sys.stderr)
            return 2
        for path in sorted(glob.glob(os.path.join(glob.escape(projects), "*", "*.jsonl"))):
            said = compare(path, versions)
            if isinstance(said, str):
                left_out[said] += 1
            elif said:
                rows.append((hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()[:12], *said[0]))
    print(f"digest.py by its SHA-256: base {prints[0]}, new {prints[1]}" +
          (" (the same file: no difference is expected)" if prints[0] == prints[1] else ""))
    print(f"{len(rows)} main-session transcripts with a reviewer call compared" +
          "".join(f"; {n} left out ({why})" for why, n in sorted(left_out.items())))
    if not rows:
        print("nothing was compared", file=sys.stderr)
        return 2
    print("\n".join(report(rows)))
    print("time: base {:.1f} s, new {:.1f} s".format(*(v.seconds for v in versions)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
