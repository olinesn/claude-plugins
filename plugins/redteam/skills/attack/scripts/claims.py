#!/usr/bin/env python3
"""The red team's shared list of breaks being proved, so two attackers don't prove the same one.

    claims.py <folder> claim --lens inputs --at src/server.py:video --cause "write() has no time limit"
                       [--not lifecycle-c1,contract-c2 --new WHY]
    claims.py <folder> proven <claim> --finding inputs-1
    claims.py <folder> drop <claim> --why "held up: the write is cancelled after 5 s"
    claims.py <folder> list [--at src/server.py]

An attacker claims an idea before it writes the reproducer. `claim` answers:
  exit 0  it's yours: prints the claim's id, what was already tried there and held up, and the other claims in that file:
          two attackers can name different functions for one cause, and then the later one drops its claim
  exit 3  somebody has a claim at that place, open or proven: prints them. The same cause: leave it and go on to your
          next idea. Another one: claim it again with --not, the ids of all of them, and --new, what makes it different.
          A claim made there since you looked isn't among those ids, so it is shown to you before yours counts
--at is the file and the function (or class, or setting) where the cause is, as in the code; a file alone stands for all
of it. The folder is shared by every attacker of one round; a lock in it keeps two claims made at once apart.

Why: attackers search on their own, which finds more, but each then spent most of its time proving what another was
proving too. In two first rounds, 9 of 17 and 12 of 19 findings were duplicates, and each took one of its attacker's 5
places. One function had three different causes, so the place alone doesn't decide: the attacker does.
"""
import argparse
import json
import os
import posixpath
import re
import sys
import time

WAIT = 10  # seconds for the lock; a claim takes milliseconds, so an older lock was left by a killed process


class Locked:
    def __init__(self, folder):
        self.path = os.path.join(folder, "lock")

    def __enter__(self):
        start = time.monotonic()
        while True:
            try:
                os.mkdir(self.path)
                return self
            except FileExistsError:
                if time.monotonic() - start > WAIT:
                    self.__exit__()
                    start = time.monotonic()
                time.sleep(0.02)

    def __exit__(self, *exc):
        try:
            os.rmdir(self.path)
        except FileNotFoundError:
            pass


def load(folder):
    try:
        with open(os.path.join(folder, "claims.json"), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def save(folder, claims):
    path = os.path.join(folder, "claims.json")
    with open(path + ".new", "w", encoding="utf-8") as f:
        json.dump(claims, f, indent=1)
    os.replace(path + ".new", path)


def place(at):
    """(file, name in it or ""): src/server.py:video, src/server.py:Server.video(), ./src/server.py. A line number is no
    name, since two attackers give different ones for one cause; and each works in a checkout of its own, <out>/wt/<lens>."""
    path, _, name = at.replace("\\", "/").rpartition(":") if ":" in at else (at.replace("\\", "/"), "", "")
    path = posixpath.normpath(re.sub(r"^.*/wt/[^/]+/", "", path.strip()))
    name = re.sub(r"\(.*\)$", "", name.strip()).split(".")[-1]
    return path, "" if name.isdigit() else name


def same_place(a, b):
    (file_a, name_a), (file_b, name_b) = place(a), place(b)
    return file_a == file_b and (not name_a or not name_b or name_a == name_b)


def line(c):
    end = {"proven": f"proven as {c.get('finding')}", "dropped": f"dropped: {c.get('why')}"}.get(c["state"], "being proved")
    different = f" (not the others there: {c['new']})" if c.get("new") else ""
    return f"- {c['id']} [{end}] {c['at']}: {c['cause']}{different}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("claim")
    p.add_argument("--lens", required=True)
    p.add_argument("--at", required=True)
    p.add_argument("--cause", required=True)
    p.add_argument("--not", dest="known", default="", help="the claims there that this isn't, by id, with commas")
    p.add_argument("--new", help="what makes it different from them")
    p = sub.add_parser("proven")
    p.add_argument("id")
    p.add_argument("--finding", required=True)
    p = sub.add_parser("drop")
    p.add_argument("id")
    p.add_argument("--why", required=True)
    p = sub.add_parser("list")
    p.add_argument("--at")
    a = ap.parse_args()
    os.makedirs(a.folder, exist_ok=True)
    if a.cmd == "list":
        found = [c for c in load(a.folder) if not a.at or same_place(a.at, c["at"])]
        print("\n".join(map(line, found)) or "no claims")
        return 0
    with Locked(a.folder):
        claims = load(a.folder)
        if a.cmd == "claim":
            there = [c for c in claims if same_place(a.at, c["at"])]
            taken = [c for c in there if c["state"] != "dropped"]
            seen = {i.strip() for i in a.known.split(",")}
            unseen = [c for c in taken if c["id"] not in seen]
            if unseen or (taken and not a.new):
                print("already claimed there:\n" + "\n".join(map(line, unseen or taken)))
                print("The same cause: leave it, and go on to your next idea. Another cause: claim it again with "
                      f"--not {','.join(c['id'] for c in taken)} --new \"what makes it different\".")
                return 3
            c = {"id": f"{a.lens}-c{1 + sum(x['lens'] == a.lens for x in claims)}", "lens": a.lens, "at": a.at,
                 "cause": a.cause, "state": "open"}
            if a.new:
                c["new"] = a.new
            save(a.folder, claims + [c])
            print(f"claimed: {c['id']}")
            tried = [x for x in there if x["state"] == "dropped"]
            if tried:
                print("tried there before, and given up:\n" + "\n".join(map(line, tried)))
            near = [x for x in claims if x not in there and x["state"] != "dropped" and place(x["at"])[0] == place(a.at)[0]]
            if near:
                print("elsewhere in this file:\n" + "\n".join(map(line, near)))
                print(f"If one of these is your root cause under another name, drop yours: drop {c['id']} --why \"same as "
                      "<that claim>\".")
            return 0
        c = next((c for c in claims if c["id"] == a.id), None)
        if c is None:
            print(f"no claim {a.id}; the claims: " + (", ".join(x["id"] for x in claims) or "none"), file=sys.stderr)
            return 2
        c.update({"state": "proven", "finding": a.finding} if a.cmd == "proven" else {"state": "dropped", "why": a.why})
        save(a.folder, claims)
        print(line(c))
    return 0


if __name__ == "__main__":
    sys.exit(main())
