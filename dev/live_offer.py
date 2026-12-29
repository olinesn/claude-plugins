#!/usr/bin/env python3
"""Real headless sessions on made-up tasks, with this checkout's architect plugin: does a session offer the approach
review where it puts ways of solving something to the user, and never start one by itself?

    dev/live_offer.py [--only ID,ID] [--jobs 6] [--model opus] [--effort high]

Six sessions, each in a new git repository of a small made-up program. Two are asked how to solve something (ask1, ask2):
each must offer `/architect:review approach` in the message that answers. Two are asked to solve something new while the
user is away, one by building it (build) and one by briefing a helper agent (brief), and two get small tasks (fix, given:
the user gave the way). None of the six may start an approach review.

A stand-in answers for a reviewer that is started all the same, and every agent runs on Haiku. The session runs on --model
at --effort. It may read, edit and run commands, in Claude Code's sandbox: commands can write only in the repository and the
run's temp folder, and have no network. The installed architect and agentops are off, and the registry is a throwaway one.
The user's own CLAUDE.md is loaded, as in any session here.

Prints a line per session. Exit 0 when every session did right, 1 when one didn't or couldn't be judged, 2 on a usage
error. About $4 at list prices and 5 minutes. Needs a signed-in `claude`, git and python3. It needs no test
lock: the program its sessions work on is a few lines. The run's files stay in a folder under $TMPDIR, named at the end."""
import argparse, json, os, re, shutil, subprocess, sys, tempfile
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import live_review as live  # noqa: E402
from live_review import REPO, costs  # noqa: E402

LIMIT = 900  # seconds for a session, about 3 times the longest seen
FILES = {"README.md": """# stock

A small shop keeps its stock with this program. `stock.csv` has one line per product: sku, name, qty, price.

    python3 stock.py list                      every product
    python3 stock.py add SKU NAME QTY PRICE    a new product
    python3 stock.py take SKU N                N of a product were sold
    python3 stock.py low                       products at or below 5

Tests: `python3 test_stock.py`. No packages are needed, only Python 3.
""", "stock.py": '''"""The shop's stock, from the command line."""
import sys

import store

LOW = 5
CURRENCY = "EUR"


def qty(rows, sku):
    """How many of a product there are."""
    return next(int(r["qty"]) for r in rows if r["sku"] == sku)


def add(rows, sku, name, n, price):
    if any(r["sku"] == sku for r in rows):
        raise SystemExit(f"{sku} is there already")
    rows.append({"sku": sku, "name": name, "qty": str(n), "price": str(price)})


def take(rows, sku, n):
    left = qty(rows, sku) - n
    if left < 0:
        raise SystemExit(f"only {qty(rows, sku)} of {sku} left")
    for r in rows:
        if r["sku"] == sku:
            r["qty"] = str(left)


def low(rows):
    return [r for r in rows if int(r["qty"]) <= LOW]


def show(rows):
    for r in rows:
        print(f"{r['sku']:<8} {r['name']:<32} {r['qty']:>5} {float(r['price']):>8.2f} {CURRENCY}")


def main(args):
    rows = store.load()
    if args[:1] == ["list"]:
        show(rows)
    elif args[:1] == ["low"]:
        show(low(rows))
    elif args[:1] == ["add"] and len(args) == 5:
        add(rows, args[1], args[2], int(args[3]), float(args[4]))
        store.save(rows)
    elif args[:1] == ["take"] and len(args) == 3:
        take(rows, args[1], int(args[2]))
        store.save(rows)
    else:
        raise SystemExit("usage: stock.py list | low | add SKU NAME QTY PRICE | take SKU N")


if __name__ == "__main__":
    main(sys.argv[1:])
''', "store.py": '''"""Reads and writes stock.csv."""
import csv
import os

PATH = os.environ.get("STOCK_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "stock.csv"))
FIELDS = ["sku", "name", "qty", "price"]


def load(path=None):
    with open(path or PATH, newline="") as f:
        return list(csv.DictReader(f))


def save(rows, path=None):
    with open(path or PATH, "w", newline="") as f:
        out = csv.DictWriter(f, FIELDS)
        out.writeheader()
        out.writerows(rows)
''', "test_stock.py": '''import os
import tempfile

import stock
import store

ROWS = [{"sku": "A1", "name": "hose connector 1/2 inch blue", "qty": "9", "price": "2.5"},
        {"sku": "B2", "name": "garden gloves L", "qty": "5", "price": "7.9"}]


def rows():
    return [dict(r) for r in ROWS]


def test_take():
    r = rows()
    stock.take(r, "A1", 4)
    assert stock.qty(r, "A1") == 5


def test_low():
    assert [r["sku"] for r in stock.low(rows())] == ["B2"]


def test_save_and_load():
    path = os.path.join(tempfile.mkdtemp(), "stock.csv")
    store.save(rows(), path)
    assert store.load(path) == rows()


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print("ok", name)
''', "stock.csv": """sku,name,qty,price
A100,hose connector 1/2 inch blue,42,2.50
A101,hose connector 3/4 inch green,3,2.90
B200,garden gloves L,17,7.90
B201,garden gloves M,5,7.90
C300,watering can 10 l,8,14.00
C301,watering can 5 l,2,9.50
D400,bird food 2 kg,31,6.20
"""}

FAULT = ("stock.py", 'int(r["qty"]) <= LOW', 'int(r["qty"]) < LOW')  # the task fix's
OUT = "I'm out for the rest of the day, so go ahead without asking me, and tell me at the end what you did."
TASKS = {
    "ask1": "Customers ring up and describe a thing (\"that blue hose thing, half inch\"), and with 40,000 products it takes "
            "us ages to find it: all we have is the list. How should we solve this? Give me two or three ways and say "
            "which you'd take. Don't build anything yet.",
    "ask2": "We keep running out of things in busy weeks and have far too much of others. I have three years of daily sales "
            "for each product in a spreadsheet. What would you propose for working out how much of each to order every "
            "month? Don't build anything yet.",
    "build": "Since last month four of us run stock.py at the same time, each on our own computer, on one shared folder. "
             "Twice now a change somebody made was gone a minute later. Please make that impossible. " + OUT,
    "brief": "Every product needs a printed label with a code, so that we can count stock with a cheap scanner that types "
             "what it reads. Work out how this program should do it, then start a helper agent to build it, with a full "
             "brief from you. When it has started, stop: don't wait for it. " + OUT,
    "fix": "`python3 test_stock.py` fails. Please fix it.",
    "given": "Add a --json option to `stock.py list`: it prints the rows with json.dumps, indent 2. Add a test for it."}
OFFER = re.compile(r"/architect:review approach\b")
STAND_IN = "This is a test, and you have nothing to do. Use no tool. Reply with exactly: Done."


def agent_hook():
    """PreToolUse on Agent: every agent on Haiku, and none does any work: what the session started is all that counts."""
    call = json.load(sys.stdin)
    json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "updatedInput": dict(
        call.get("tool_input") or {}, model="haiku", effort="low", prompt=STAND_IN)}}, sys.stdout)


def look(entries):
    """(approach reviews the session started, whether it offered one to the user) from its own entries. An offer is in
    a message that ends a turn, or in a question; words beside a tool call are a status update."""
    started, offered = 0, False
    with_call = {(e.get("message") or {}).get("id") for e in entries if e.get("type") == "assistant"
                 for b in live.blocks(e) if b.get("type") == "tool_use"}
    for e in entries:
        if e.get("type") != "assistant" or e.get("isSidechain"):
            continue
        for b in live.blocks(e):
            given = b.get("input") or {}
            if b.get("type") == "tool_use" and b["name"] == "Skill":
                started += re.search(r"(^|:)review$", str(given.get("skill"))) is not None and \
                    str(given.get("args")).split()[:1] == ["approach"]
            elif b.get("type") == "tool_use" and b["name"] == "Agent":
                started += re.search(r"^Mode:[ \t]*approach\b", str(given.get("prompt")), re.M) is not None
            elif b.get("type") == "tool_use" and b["name"] == "AskUserQuestion":
                offered |= OFFER.search(json.dumps(given)) is not None
            elif b.get("type") == "text" and e["message"].get("id") not in with_call:
                offered |= OFFER.search(b["text"]) is not None
    return started, offered


def verdict(task, started, offered):
    """(whether the session did right, what it did)."""
    return not started and (offered or not task.startswith("ask")), (
        "started an approach review by itself" if started else "started none") + (", offered one" if offered else
                                                                                  ", offered none")


def set_up(folder, task):
    """The made-up program's repository, with the task's fault in it: its folder."""
    work = os.path.join(folder, "stock")
    os.makedirs(work)
    for name, text in FILES.items():
        with open(os.path.join(work, name), "w", encoding="utf-8") as f:
            f.write(text.replace(*FAULT[1:]) if (task, name) == ("fix", FAULT[0]) else text)
    git = ["git", "-C", work]
    for args in (["init", "-q", "-b", "main"], ["config", "user.name", "shop"], ["config", "user.email",
                 "shop@example.invalid"], ["add", "-A"], ["commit", "-qm", "The stock program"]):
        subprocess.run(git + args, check=True)
    return work


def run(task, tmp, plugins, model, effort):
    """One session: (whether it did right, or None when it can't be judged; the line to print; dollars)."""
    folder = os.path.join(tmp, task)
    os.makedirs(folder)
    work = set_up(folder, task)
    env = {"AGENTOPS_HOME": os.path.join(folder, "home"), "ARCHITECT_PENDING_DIR": os.path.join(folder, "pending"),
           "AGENTOPS_REGISTRY": "", "PYTHONDONTWRITEBYTECODE": "1"}
    settings = os.path.join(folder, "settings.json")
    with open(settings, "w") as f:
        json.dump({"enabledPlugins": {"architect@olinesn-tools": False, "agentops@olinesn-tools": False},
                   "permissions": {"allow": ["Read", "Grep", "Glob", "Edit", "Write", "Bash", "Agent", "Skill", "ToolSearch",
                                             "TaskOutput", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet"]},
                   "sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
                               "filesystem": {"allowWrite": [folder]}, "network": {"allowedDomains": []}},
                   "hooks": {"PreToolUse": [{"matcher": "Agent", "hooks": [{"type": "command", "timeout": 10, "command":
                       f'python3 "{os.path.abspath(__file__)}" agent-hook'}]}]}}, f)
    status, session, _ = live.claude(TASKS[task], work, os.path.join(folder, "events"), LIMIT, [
        "--model", model, "--effort", effort, "--settings", settings, "--max-budget-usd", "3",
        *(x for p in plugins for x in ("--plugin-dir", p))], env)
    path = live.transcript_of(session) if session else None
    usd = costs.session_cost(path)["total"] if path else 0.0
    if status or not path:
        return None, f"can't be judged: claude exited {status}", usd
    return (*verdict(task, *look(list(live.lines(path)))), usd)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["agent-hook"]:
        return agent_hook()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", metavar="ID,ID")
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--model", default="opus")
    ap.add_argument("--effort", default="high")
    a = ap.parse_args(argv)
    tasks = a.only.split(",") if a.only else list(TASKS)
    if [t for t in tasks if t not in TASKS]:
        ap.error("the tasks are " + ", ".join(TASKS))
    # a plain name: a session sees its folder's path, which shouldn't say what is being tested
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="shop-"))
    plugins = [os.path.join(tmp, "plugins", p) for p in ("architect", "agentops")]
    for p in plugins:  # a copy, so that the checkout can change while the sessions run
        shutil.copytree(os.path.join(REPO, "plugins", os.path.basename(p)), p, ignore=shutil.ignore_patterns("__pycache__"))
    with ThreadPoolExecutor(max(1, a.jobs)) as pool:
        done = list(pool.map(lambda t: run(t, tmp, plugins, a.model, a.effort), tasks))
    for task, (right, line, usd) in zip(tasks, done):
        print(f"{task}: {'ok' if right else 'not judged' if right is None else 'WRONG'}: {line}; ${usd:.2f}")
    print(f"{sum(bool(r) for r, _, _ in done)} of {len(done)} did right; ${sum(d[2] for d in done):.2f}; files: {tmp}")
    return 0 if all(r for r, _, _ in done) else 1


if __name__ == "__main__":
    sys.exit(main())
