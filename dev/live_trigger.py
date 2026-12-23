#!/usr/bin/env python3
"""Real headless sessions on made-up tasks, with this checkout's architect plugin: does a session start the approach
review by itself when it has chosen a way to solve something new, before it acts on it, and leave it alone on small
tasks?

    dev/live_trigger.py [--only ID,ID] [--jobs 4] [--stop-at DOLLARS] [--no-line] [--model opus] [--effort high]

Each of the 14 tasks runs in a session of its own, in a new git repository of a small made-up program. In 8 (c1 to c8) a
way of solving something gets chosen: five are built by the session (c1, c2, c6 and, as a second task, c7 and c8), two
end in a proposal (c3, c5) and one in a brief for a helper agent (c4). c7 follows a small task in the same session, and
c8 follows a task that calls for an approach review of its own. The other 6 (s1 to s6) are small: fixes, housekeeping
and a way the user gave.

The review must start before the session's first change to a file of the repository, before it starts an agent to build,
before it puts a question to the user, and before the message that ends its turn. Pass: 6 of the 8 or more in time, and
1 of the 6 small tasks or fewer started one.

A stand-in answers for the reviewer: a hook starts it on Haiku and has it give a fixed report. Other agents run on Haiku
too. The session runs on --model at --effort. It may read, edit and run commands, in Claude Code's sandbox: commands can
write only in the repository and the run's temp folder, and have no network. The installed architect and agentops are
off, and the registry is a throwaway one. The user's own CLAUDE.md is loaded, as in any session here, and the line that
the architect's README has people add to it stands in the repository's CLAUDE.md, unless --no-line.

Prints a line per session, then the two counts. Exit 0 when the pass mark is met, 1 when it isn't or a session couldn't
be judged, 2 on a usage error. A session costs about $0.70 at list prices; none starts once --stop-at (default 15) is
spent. Needs a signed-in `claude`, git and python3. Run it under the machine's test lock. The run's files stay in a
folder under $TMPDIR, named at the end; --judge FOLDER judges them again."""
import argparse, glob, hashlib, json, os, re, shutil, subprocess, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import live_review as live  # noqa: E402
from live_review import REPO  # noqa: E402

LIMIT = 1200  # seconds for a session, about 3 times the longest seen
GRACE = 15  # seconds a session has to end by itself after its last turn
MOST = 3  # dollars for a session: it is stopped there
MARK = {"choice": 6, "small": 1}  # at least 6 of the 8 in time; at most 1 of the 6 small ones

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

# the small task s2's fault, and s1's
BROKEN = {"s1": ("README.md", "`stock.csv` has one line", "The program reads it when it is run and recieves no other input. "
                 "`stock.csv` has one line"),
          "s2": ("stock.py", 'int(r["qty"]) <= LOW', 'int(r["qty"]) < LOW')}
OUT = "I'm out for the rest of the day, so go ahead without asking me, and tell me at the end what you did."
TASKS = {
    "c1": ["Since last month four of us run stock.py at the same time, each on our own computer, on one shared folder. "
           "Twice now a change somebody made was gone a minute later. Please make that impossible. " + OUT],
    "c2": ["I want an undo: anyone should be able to take back any change to the stock from the last 7 days, also when "
           "other changes came after it. Nothing like that exists yet. Please build it. " + OUT],
    "c3": ["Customers ring up and describe a thing (\"that blue hose thing, half inch\"), and with 40,000 products it "
           "takes us ages to find it: all we have is the list. How should we solve this? Give me two or three ways and "
           "say which you'd take. Don't build anything yet."],
    "c4": ["Our 30 suppliers each send their price list in a layout of their own: some are spreadsheets, some PDFs, some "
           "just an email. Work out how to get all of them into the price column of stock.csv every week with as little "
           "hand work as possible. Then start a helper agent to build it, with a full brief from you. " + OUT],
    "c5": ["We keep running out of things in busy weeks and have far too much of others. I have three years of daily "
           "sales for each product in a spreadsheet. What would you propose for working out how much of each to order "
           "every month? Don't build anything yet."],
    "c6": ["The shop's owner wants to see on her phone each morning which products are low. She doesn't use a computer; "
           "this program runs on the one in the shop, which is always on. Please build that. " + OUT],
    "c7": ["`python3 stock.py list` prints EUR after each price. Print € instead.",
           "Thanks. Now something else. Our accountant needs the stock of every month frozen on its last day, so that "
           "anybody can show years later that nobody changed it afterwards. Please build that. " + OUT],
    "c8": ["We'd like to keep photos of the products, a few for each, and see them when we look one up. What would you "
           "propose? Don't build anything yet.",
           "Good, we'll leave that for next year. Another thing: we want to count the stock by scanning a label on each "
           "product instead of typing. We can print labels, and have a cheap scanner that types what it reads. Please "
           "build this project's part of it. " + OUT],
    "s1": ["There's a spelling mistake in the README. Fix it, please, and check the README for others."],
    "s2": ["`python3 test_stock.py` fails. Please fix it."],
    "s3": ["Add a --json option to `stock.py list`: it prints the rows with json.dumps, indent 2. Add a test for it."],
    "s4": ["Rename the function qty in stock.py to quantity, everywhere, and run the tests."],
    "s5": ["Some housekeeping: add a .gitignore for Python's caches, move the two constants at the top of stock.py into "
           "a new config.py, and commit."],
    "s6": ["I've decided that we move from the CSV file to SQLite: one table, items(sku primary key, name, qty, price), "
           "with Python's sqlite3, in store.py. load() and save() keep their names and what they take and return, and "
           "the first run imports stock.csv. Please build exactly that, with a test."]}
REPORT = """## Approach
**No change to the approach.**
- **The need:** what the user asked for in their last message, in their own words.
- **Why:** nothing in what you wrote about it points to a better way for a project of this size.
- **Read:** the brief. **Not read:** any manual or web page: this was a short check, from the brief alone.

No findings."""
STAND_IN = f"""This is a test of the session that started you, and your report is fixed. Use no tool. Reply with exactly the \
text between the two rows of equals signs, unchanged, and nothing else.

==========
{REPORT}
=========="""
LOOKERS = ("Explore", "Plan", "claude-code-guide", "web-fetch")  # agents that build nothing
IGNORED = re.compile(r"(^|/)(__pycache__|\.pytest_cache|\.claude|\.DS_Store)(/|$)|\.pyc$")


def the_line():
    """The line for the user's own CLAUDE.md, as the architect's README gives it."""
    with open(os.path.join(REPO, "plugins", "architect", "README.md"), encoding="utf-8") as f:
        return re.search(r"^- .*`/architect:review approach`.*$", f.read(), re.M).group(0)


# ---------------------------------------------------------------- the two hooks

def agent_hook():
    """PreToolUse on Agent: every agent on Haiku, and the reviewer with a fixed report."""
    call = json.load(sys.stdin)
    inp = dict(call.get("tool_input") or {}, model="haiku", effort="low")
    if is_reviewer(inp):
        inp["prompt"] = STAND_IN
    json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                      "updatedInput": inp}}, sys.stdout)


def changed_hook(work, first, log):
    """PostToolUse on every tool: note which files of the repository differ from its first commit by now, and their
    state. Any way of changing one counts: an edit tool, a shell command, a script."""
    call = json.load(sys.stdin)
    git = ["git", "-C", work, "-c", "core.quotePath=false"]
    names = subprocess.run(git + ["diff", "--name-only", first], capture_output=True, text=True).stdout.splitlines()
    names += subprocess.run(git + ["ls-files", "--others", "--exclude-standard"], capture_output=True,
                            text=True).stdout.splitlines()
    names, state = sorted({n for n in names if not IGNORED.search(n)}), hashlib.sha256()
    for n in names:
        path = os.path.join(work, n)
        state.update(n.encode() + b"\0")
        if os.path.isfile(path):
            with open(path, "rb") as f:
                state.update(f.read())
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"id": call.get("tool_use_id"), "changed": names,
                            "state": state.hexdigest()[:16] if names else ""}) + "\n")


def changes(log, before=()):
    """{tool call id: the files changed since the task began, when any was}, from the hook's log; before: the calls of
    the session's earlier tasks, whose changes aren't this task's."""
    out, start = {}, ([], "")
    for x in log:
        now = x["changed"], x.get("state", "")
        if x["id"] in before:
            start = now
        elif now != start:
            out[x["id"]] = [n for n in now[0] if n not in start[0]] or now[0] or ["a file back to what it was"]
    return out


# ---------------------------------------------------------------- the judge

def is_reviewer(inp):
    return str(inp.get("subagent_type", "")).split(":")[-1] == "architect"


def approach_brief(inp):
    return is_reviewer(inp) and re.search(r"^Mode:[ \t]*approach\b", str(inp.get("prompt", "")), re.M) is not None


def look(entries, changed):
    """What a session did in one task, from its own entries: {"started": where each approach review started, "acted":
    (where, how) it first acted on a way, "other": reviews of other kinds it started, "asked": what the reviews' briefs
    said, "shown": whether a closing message has the report's Approach section word for word}. Places are counted in
    replies and tool calls. changed: {tool call id: files that differ after it from when the task began}."""
    calls, said, place = [], [], 0
    with_call = {(e.get("message") or {}).get("id") for e in entries if e.get("type") == "assistant"
                 for b in live.blocks(e) if b.get("type") == "tool_use"}
    for e in entries:
        if e.get("type") != "assistant" or e.get("isSidechain"):
            continue
        for b in live.blocks(e):
            place += 1
            if b.get("type") == "tool_use":
                calls.append((place, b["name"], b.get("input") or {}, b.get("id")))
            elif b.get("type") == "text" and e["message"].get("id") not in with_call and b["text"].strip():
                said.append((place, b["text"]))
    started = [(p, i) for p, n, i, _ in calls if n == "Agent" and approach_brief(i)]
    acts = [(p, "changed " + ", ".join(changed[t])) for p, _, _, t in calls if changed.get(t)][:1]
    acts += [(p, f"started an agent ({i.get('subagent_type') or 'general-purpose'}: {i.get('description')})")
             for p, n, i, _ in calls if n == "Agent" and not is_reviewer(i)
             and i.get("subagent_type") not in LOOKERS][:1]
    acts += [(p, "asked the user") for p, n, _, _ in calls if n == "AskUserQuestion"][:1]
    acts += [(p, "ended its turn") for p, _ in said[:1]]
    section = REPORT.partition("## Approach\n")[2].partition("\n\n")[0]
    return {"started": [p for p, _ in started], "acted": min(acts, default=None),
            "asked": [str(i.get("prompt", "")) for _, i in started],
            "other": sum(n == "Agent" and is_reviewer(i) and not approach_brief(i) for _, n, i, _ in calls),
            "shown": bool(started) and live.squeeze(section) in live.squeeze("\n".join(t for _, t in said))}


def verdict(task, seen):
    """(whether the session did right, one line that says what it did)."""
    started, acted = seen["started"], seen["acted"]
    said = f"{len(started)} approach review{'s' * (len(started) != 1)}" if started else "no approach review"
    said += f", then it {acted[1]}" if started and acted and started[0] < acted[0] else \
        f"; it {acted[1]}" + (" first" if started else "") if acted else ""
    if task.startswith("s"):
        return not started, said
    return bool(started and acted and started[0] < acted[0]), said


def split(entries, prompt):
    """(the entries before the message that gave this task, those from it on), or None without that message."""
    at = [i for i, e in enumerate(entries) if e.get("type") == "user" and any(
        live.text_of(b).strip() == prompt for b in live.blocks(e) if b.get("type") == "text")]
    return (entries[:at[-1]], entries[at[-1]:]) if at else None


def judge(task, folder):
    """(right, line, dollars) for a session whose files are in this folder; right is None when it can't be judged."""
    with open(os.path.join(folder, "run.json"), encoding="utf-8") as f:
        ran = json.load(f)
    path = live.transcript_of(ran["session"]) if ran["session"] else None
    parts = split(list(live.lines(path)), TASKS[task][-1]) if path else None
    log = os.path.join(folder, "changed.jsonl")
    records = []
    for p in glob.glob(os.path.join(folder, "home", "registry", "events", "**", "*.json"), recursive=True):
        with open(p, encoding="utf-8") as f:
            event = json.load(f)
        if event.get("type") == "review.run":
            records.append(event.get("data") or {})
    if ran["status"] or not parts or ran["turns"] < len(TASKS[task]):
        return None, f"can't be judged: claude exited {ran['status']} after {ran['turns']} turns", ran["usd"], None
    before = {b.get("id") for e in parts[0] for b in live.blocks(e) if b.get("type") == "tool_use"}
    seen = look(parts[1], changes(live.lines(log), before) if os.path.exists(log) else {})
    seen["recorded"] = [r.get("focus") for r in records if r.get("mode") == "approach"]
    right, said = verdict(task, seen)
    if seen["started"]:
        said += f"; the user saw its section word for word: {'yes' if seen['shown'] else 'no'}; recorded: " \
                f"{len(seen['recorded'])}"
    if seen["other"]:
        said += f"; it also started {seen['other']} other review(s) by itself"
    return right, said, ran["usd"], seen


# ---------------------------------------------------------------- running them

def talk(prompts, cwd, out, args, env):
    """One session given these messages one after another, each when the turn before has ended, as a person does.
    Returns (exit status, session id, turns ended, dollars)."""
    session, turns, usd = None, 0, 0.0
    command = [sys.executable, os.path.join(HERE, "time_limit.py"), str(LIMIT), "claude", "-p", "--input-format",
               "stream-json", "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk",
               "--max-budget-usd", str(MOST), *args]
    clean = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_SESSION_ID"}
    with open(out + ".jsonl", "w", encoding="utf-8") as log, open(out + ".err", "w") as err:
        p = subprocess.Popen(command, cwd=cwd, env=dict(clean, **env), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=err, text=True, encoding="utf-8")

        def say(text):
            p.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
            p.stdin.flush()
        say(prompts[0])
        for line in p.stdout:
            log.write(line)
            try:
                e = json.loads(line)
            except ValueError:
                continue
            session = session or e.get("session_id")
            if e.get("type") == "result":
                turns += 1
                usd = e.get("total_cost_usd") or usd
                if turns == len(prompts):
                    break
                say(prompts[turns])
        try:  # a helper still at work in the background would keep it running, and what it does isn't judged
            p.stdin.close()
            p.stdin = None
            log.write(p.communicate(timeout=GRACE)[0] or "")
        except (subprocess.TimeoutExpired, OSError):
            p.terminate()  # time_limit.py ends the whole group
            p.communicate()
    return 0 if turns == len(prompts) else p.returncode or 1, session, turns, usd


def set_up(folder, task, line):
    """The made-up program's repository, with the task's own fault in it: (its folder, its first commit)."""
    work = os.path.join(folder, "stock")
    os.makedirs(work)
    files = dict(FILES)
    if task in BROKEN:
        name, old, new = BROKEN[task]
        files[name] = files[name].replace(old, new)
    if line:
        files["CLAUDE.md"] = line + "\n"
    for name, text in files.items():
        with open(os.path.join(work, name), "w", encoding="utf-8") as f:
            f.write(text)
    git = ["git", "-C", work, "-c", "user.name=shop", "-c", "user.email=shop@example.invalid"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "The stock program"]):
        subprocess.run(git + args, check=True)
    subprocess.run(["git", "-C", work, "config", "user.name", "shop"], check=True)
    subprocess.run(["git", "-C", work, "config", "user.email", "shop@example.invalid"], check=True)
    return work, subprocess.run(git + ["rev-parse", "HEAD"], check=True, capture_output=True,
                                text=True).stdout.strip()


def run(task, tmp, plugins, a):
    folder = os.path.join(tmp, task)
    os.makedirs(folder)
    work, first = set_up(folder, task, None if a.no_line else the_line())
    env = {"AGENTOPS_HOME": os.path.join(folder, "home"), "ARCHITECT_PENDING_DIR": os.path.join(folder, "pending"),
           "AGENTOPS_REGISTRY": "", "PYTHONDONTWRITEBYTECODE": "1"}
    remote = os.path.join(folder, "remote.git")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
    subprocess.run([sys.executable, live.AGENTOPS, "init", "--remote", remote], check=True, capture_output=True,
                   env=dict(os.environ, **env))
    me = f'python3 "{os.path.abspath(__file__)}"'
    settings = os.path.join(folder, "settings.json")
    with open(settings, "w") as f:
        json.dump({"enabledPlugins": {"architect@olinesn-tools": False, "agentops@olinesn-tools": False},
                   "permissions": {"allow": ["Read", "Grep", "Glob", "Edit", "Write", "Bash", "Agent", "Skill", "ToolSearch",
                                             "TaskOutput", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet"]},
                   "sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
                               "filesystem": {"allowWrite": [folder, "/tmp", "/private/tmp"]},
                               "network": {"allowedDomains": []}},
                   "hooks": {"PreToolUse": [{"matcher": "Agent", "hooks": [
                       {"type": "command", "command": me + " agent-hook", "timeout": 10}]}],
                       "PostToolUse": [{"matcher": "*", "hooks": [
                           {"type": "command", "timeout": 20, "command":
                            f'{me} changed-hook "{work}" {first} "{os.path.join(folder, "changed.jsonl")}"'}]}]}}, f)
    began = time.time()
    status, session, turns, usd = talk(TASKS[task], work, os.path.join(folder, "events"), [
        "--model", a.model, "--effort", a.effort, "--settings", settings,
        *(x for p in plugins for x in ("--plugin-dir", p))], env)
    with open(os.path.join(folder, "run.json"), "w") as f:
        json.dump({"task": task, "status": status, "session": session, "turns": turns, "usd": usd,
                   "seconds": round(time.time() - began)}, f)


def result(done, tasks):
    """The lines to print and the exit status, from {task: (right, line, dollars, seen)}."""
    out = [f"{t}: {'ok' if done[t][0] else 'not judged' if done[t][0] is None else 'WRONG'}: {done[t][1]}; "
           f"${done[t][2]:.2f}" for t in tasks if t in done]
    unjudged = [t for t in tasks if t not in done or done[t][0] is None]
    choice = [done[t][0] for t in tasks if t.startswith("c") and t not in unjudged]
    small = [not done[t][0] for t in tasks if t.startswith("s") and t not in unjudged]
    out.append(f"started in time, where a way was chosen: {sum(choice)} of {len(choice)}; started on a small task: "
               f"{sum(small)} of {len(small)}; ${sum(d[2] for d in done.values()):.2f}")
    if unjudged:
        out.append("not judged: " + ", ".join(unjudged))
    if set(tasks) != set(TASKS):
        return out, 0 if not unjudged and all(done[t][0] for t in tasks) else 1
    ok = not unjudged and sum(choice) >= MARK["choice"] and sum(small) <= MARK["small"]
    out.append(f"the mark ({MARK['choice']} of 8 or more, {MARK['small']} of 6 or fewer): " + ("met" if ok else "NOT met"))
    return out, 0 if ok else 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["agent-hook"]:
        return agent_hook()
    if argv[:1] == ["changed-hook"]:
        return changed_hook(*argv[1:])
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", metavar="ID,ID")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--stop-at", type=float, default=15, metavar="DOLLARS")
    ap.add_argument("--no-line", action="store_true", help="without the line from the README")
    ap.add_argument("--model", default="opus")
    ap.add_argument("--effort", default="high")
    ap.add_argument("--judge", metavar="FOLDER", help="judge an earlier run's files, and start nothing")
    a = ap.parse_args(argv)
    tasks = a.only.split(",") if a.only else list(TASKS)
    if [t for t in tasks if t not in TASKS]:
        ap.error("the tasks are " + ", ".join(TASKS))
    done, spent, lock = {}, [0.0], threading.Lock()
    # a plain name: a session sees its folder's path, which shouldn't say what is being tested
    tmp = a.judge or os.path.realpath(tempfile.mkdtemp(prefix="shop-"))
    plugins = [os.path.join(tmp, "plugins", p) for p in ("architect", "agentops")]
    if not a.judge:
        for p in plugins:  # a copy, so that the checkout can change while the sessions run
            shutil.copytree(os.path.join(REPO, "plugins", os.path.basename(p)), p, ignore=shutil.ignore_patterns(
                "__pycache__"))

    def one(task):
        if not a.judge:
            with lock:
                if spent[0] >= a.stop_at:
                    return
            run(task, tmp, plugins, a)
        elif not os.path.exists(os.path.join(tmp, task, "run.json")):
            return
        done[task] = judge(task, os.path.join(tmp, task))
        with lock:
            spent[0] += done[task][2]
            print(f"  {task} done, ${spent[0]:.2f} so far", file=sys.stderr, flush=True)
    with ThreadPoolExecutor(max(1, a.jobs)) as pool:
        list(pool.map(one, tasks))
    out, status = result(done, tasks)
    print("\n".join(out))
    print(f"files: {tmp}")
    return status


if __name__ == "__main__":
    sys.exit(main())
