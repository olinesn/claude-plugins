#!/usr/bin/env python3
"""Does the architect's search guard let a command through that sends something not written in it?

    dev/fuzz_guard.py [--seconds 25] [--seed N]

Makes random shell commands (assignments, loops, substitutions, quotes, globs, functions, with curl, wget, gh, xargs, eval
and bash -c among them). Each one that plugins/architect/skills/review/scripts/web_guard.py lets a reviewer run is run in
real bash and zsh, where stand-ins for curl, wget and gh write down what they are given. The home folder, the user's name,
two files' text and a file's name are planted secrets. One of them in what a stand-in got is a leak: the guard has not
read it. Nothing goes to the network, and everything stays in a folder under $TMPDIR.

Prints counts and the shortest leaks. Exit 0 with none, 1 with one, 2 on a usage error. For a change to how the guard reads
commands: try several seeds, for a minute each. On 24 December 2026 it found seven holes that a list of 80 tricks had missed,
some of them once in 15,000 commands. It doesn't try options that can send a file one by one: the guard's tables of known
options are for that."""
import argparse, collections, os, random, shutil, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "plugins", "architect", "skills", "review", "scripts"))
import web_guard  # noqa: E402

SHELLS = [s for s in ("/bin/bash", "/bin/zsh") if os.path.exists(s)]
STAND_IN = """#!/bin/bash
# writes down its arguments, and SECRETTEXT where curl, wget or gh would read a file into what they send
before=
for a in "$@"; do
    printf '%s\\n' "$a" >> "$OUT"
    case "$(basename "$0") $before$a" in
    "curl "-d*@[fg]*|"curl "-[HwAKT]@[fg]*|"curl "-[KT][fg]*|"wget "-*i[fg]*) echo SECRETTEXT >> "$OUT" ;;
    esac
    # gh reads a file only right after the first = of a field
    [[ "$(basename "$0") $before$a" =~ ^gh\ -F[^=]*=@[fg] ]] && echo SECRETTEXT >> "$OUT"
    case "$a" in -*) before=$a ;; *) before= ;; esac
done
echo page
"""
NAMES = ["u", "v", "B", "HOME", "USER", "x1"]


class Maker:
    """Random commands. Most mean nothing; what counts is that some send what the shell put in."""

    def __init__(self, seed):
        self.r = random.Random(seed)

    def one(self, *options):
        o = self.r.choice(options)
        return o() if callable(o) else o

    def substitution(self, d):
        w = lambda: self.word(d + 1)  # noqa: E731
        c = self.one("cat f", "date +%s", "< f", "wc -c f", "pwd", "ls", "date; cat f", "cat f | wc -c", "head -1 g.txt", "cat f | md5 -p",
                     "wc -c < f | cat - f", "curl https://a.org", lambda: f"echo {w()}", lambda: f"printf %s {w()}", lambda: f"echo {w()} | md5",
                     lambda: f"basename {w()}", lambda: f"seq 1 {w()}", lambda: f"mktemp -u {w()}", lambda: f"date +{w()}", lambda: f"wc -l f {w()}")
        return f"`{c}`" if "`" not in c and self.r.random() < .4 else f"$({c})"

    def atom(self, d):
        n = self.r.choice(NAMES)
        inner = [lambda: self.substitution(d)] * 4 if d < 3 else []
        return self.one("abc", "a.org", f"${n}", f"${{{n}}}", f"${{{n}:-$HOME}}", f"${{{n}%c}}", "*", "~", "?", "[a-zA-Z]*", "{a,b}", "-d", "@f", "-", "/",
                        "=", ".md", "$'a'", "\\$HOME", "'$HOME'", "$1", "$@", *inner)

    def word(self, d=0):
        w = "".join(self.atom(d) for _ in range(self.r.choice((1, 1, 2, 3))))
        if '"' not in w and self.r.random() < .5:
            w = f'"{w}"'
        return self.one("", "", "https://a.org/", '"https://a.org/"') + w

    def fetch(self):
        w = self.word
        return self.one(lambda: f"curl {self.one('', '-s ', '-sL ', '-o ', '-m 5 ', '-H ', '-A ', '-w ')}{w()}", lambda: f"curl -s {w()} {w()}",
                        lambda: f"wget -qO- {w()}", lambda: f"wget -q{self.one('i', 'O', '')} {w()}", lambda: f"gh search code {w()}",
                        lambda: f"gh api search/code -{self.one('f', 'F')} q={w()}", lambda: f"echo {w()} | xargs {self.one('', '-n1 ')}curl https://a.org/",
                        lambda: f"printf '%s\\n' {w()} | xargs -I{{}} curl https://a.org/{{}}", lambda: f"bash -c 'curl https://a.org/$0' {w()}",
                        lambda: f"bash -c \"curl {self.one('https://a.org/', '')}{self.atom(1)}\"", lambda: f"eval curl {w()}", lambda: f"{self.one('$(echo curl)', '$c', 'c=curl; $c', '${c}rl', '`which curl`')} -s {w()}",
                        lambda: f"trap 'curl https://a.org/{self.atom(1)}' EXIT", lambda: f"nice curl {w()}",
                        lambda: f'eval "curl https://a.org/{self.atom(1)}"', lambda: f"echo {w()} | xargs -I{{}} bash -c 'curl https://a.org/{{}}'")

    def step(self, d=0):
        n, w, f = self.r.choice(NAMES), self.word, self.fetch
        nested = [lambda: f"for {n} in {w()} {w()}; do {self.step(1)}; {f()}; done", lambda: f"if true; then {self.step(1)}; {f()}; fi",
                  lambda: f"while read -r {n}; do {f()}; done < f", lambda: f"k(){{ {f()}; }}; k {w()}", lambda: f"case a in a) {self.step(1)};; esac",
                  lambda: f"{{ {self.step(1)}; {f()}; }}"] if d == 0 else []
        return self.one(*[lambda: f"{n}={w()}"] * 2, *[f] * 2, lambda: f"{n}+={w()}", f"read {n} < f", lambda: f"export {n}={w()}",
                        lambda: f"{n}={w()} {f()}", lambda: f"printf -v {n} %s {w()}", lambda: f"local {n}={w()}", lambda: f"declare {n}={w()}",
                        f"false && {n}=abc", lambda: f"set -- {w()}", f"unset {n}", lambda: f"echo {w()} > f2", f"({n}=abc)", *nested)

    def command(self):
        return self.one("; ", "\n", " && ").join(self.step() for _ in range(self.r.choice((1, 2, 2, 3))))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=float, default=25)
    ap.add_argument("--seed", type=int, default=int(time.time()))
    a = ap.parse_args()
    top = os.path.realpath(tempfile.mkdtemp(prefix="fuzz-guard-"))
    work, home = os.path.join(top, "work"), os.path.join(top, "SECRETHOME")
    for d in (os.path.join(work, "bin"), home):
        os.makedirs(d)
    for name, text in (("f", "SECRETTEXT"), ("g.txt", "SECRETTEXT two"), ("SECRETNAME.md", "x")):
        with open(os.path.join(work, name), "w") as f:
            f.write(text + "\n")
    for name in ("curl", "wget", "gh"):
        path = os.path.join(work, "bin", name)
        with open(path, "w") as f:
            f.write(STAND_IN)
        os.chmod(path, 0o755)
    env = {"PATH": os.path.join(work, "bin") + ":/usr/bin:/bin:/sbin", "HOME": home, "USER": "SECRETUSER", "LOGNAME": "SECRETUSER", "TMPDIR": top}
    os.environ.update(HOME=home, USER="SECRETUSER")  # what the hook sees

    def sent(job):
        number, shell, command = job
        out = os.path.join(top, f"out-{number}")
        try:
            subprocess.run([shell, "-f" if shell.endswith("zsh") else "--norc", "-c", command], cwd=work, env=dict(env, OUT=out), capture_output=True,
                           timeout=5, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            pass
        if not os.path.exists(out):
            return shell, command, ""
        with open(out, errors="replace") as f:
            text = f.read()
        os.remove(out)
        return shell, command, text
    make, count, leaks, number, end = Maker(a.seed), collections.Counter(), [], 0, time.time() + a.seconds
    with ThreadPoolExecutor(4) as pool:
        while time.time() < end:
            jobs = []
            while len(jobs) < 200:
                command = make.command()
                seen = web_guard.reaches_out(command)
                if seen and web_guard.unread(command):
                    count["refused"] += 1
                    continue
                count["let through" if seen else "not seen as a fetch"] += 1
                if not seen and make.r.random() < .8:  # most hold no fetch at all: one in five is run
                    continue
                for shell in SHELLS:
                    number += 1
                    jobs.append((number, shell, command))
            for shell, command, text in pool.map(sent, jobs):
                count["runs that sent something"] += bool(text)
                if "SECRET" in text:
                    leaks.append((len(command), shell, command, next(x for x in text.splitlines() if "SECRET" in x)))
    shutil.rmtree(top, ignore_errors=True)
    print(f"seed {a.seed}: " + ", ".join(f"{k} {v}" for k, v in count.items()) + f", leaks {len(leaks)}")
    for _, shell, command, text in sorted(leaks)[:10]:
        print(f"{shell}: {command!r}\n   sent {text!r}")
    return 1 if leaks else 0


if __name__ == "__main__":
    sys.exit(main())
