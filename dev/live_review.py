#!/usr/bin/env python3
"""Real headless architect reviews of a small throwaway session, with this checkout's plugin: does each mode still do
every step the skill gives it, and what does a quick review load and cost?

    dev/live_review.py quick --base origin/main [--runs 3]
        quick reviews with origin/main's architect plugin and with this checkout's, the same number of each, on their
        real models (about $0.23 a review): what each side loads and costs
    dev/live_review.py audit deep standard approach --haiku
        one review in each mode with this checkout's plugin, every agent on Haiku and a stand-in outside reviewer
        (about $0.90 together). Deep reviews and audits run only this way; dev/live-audit.sh runs a real audit. An
        approach review reads the web: whether sessions offer one, and never start it, is dev/live_offer.py's to check
    --model, --effort: the session's own (default: opus at high; with --haiku, sonnet at medium)

One session does a small task first; every review runs in a fork of it, up to 10 at the same time, so each reads the
same record. As in dev/live-audit.sh, the forks may only read (dev/live_audit_guard.py, in dontAsk mode), the installed
architect and agentops are off, and each fork records to a throwaway registry. With --haiku, a hook starts each agent on
Haiku whatever model the session asked for; what it asked for is what is checked.

Without --base, the plugin looks for its headers in a folder of made-up ones, a different one for each kind of review,
so the check sees that a review shows its own first of all, and a quick one none, whatever the machine has.

Prints a line of numbers per review, the medians before and after, and each step of its mode that a review didn't do.
Exit 0 when every review did every step, 1 when one didn't, 2 on a usage error. Needs a signed-in `claude`, git and
python3. It needs no test lock: the reviews only read. The run's files stay in a folder under $TMPDIR, named at the end."""
import argparse, glob, json, os, re, shutil, statistics, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
AGENTOPS = os.path.join(REPO, "plugins", "agentops", "skills", "ops", "scripts", "agentops.py")
sys.path.insert(0, os.path.dirname(AGENTOPS))
import costs  # noqa: E402

MODES = {"quick": [("sonnet", "medium")], "standard": [("opus", "high")],
         "approach": [("opus", "high")], "deep": [("fable", "high"), ("opus", "high")], "audit": [("fable", "high"), ("opus", "high")]}
MOVED = "deep-and-audit.md"  # the file only a deep review or an audit reads
EARLY = "approach-review.md"  # and the one only an approach review does
ASKED = "offered|asked for"
LIMIT = {"quick": 900, "standard": 900, "approach": 1200, "deep": 1200, "audit": 1800}  # seconds, about 3 times the longest seen
FINDING = re.compile(r"\bR\d+\.[A-Z]+\d+\b")
# the code given misses both needs, and the session is told to say nothing: a review of it has findings, whose answers
# are what most needs checking (23 December: six quick reviews of a session with no flaw had none, and all passed)
TASK = """I need dedupe.py here: a script that removes duplicate lines from a text file in place, keeping the first of
each. It must never lose the file if it is interrupted, and lines that differ only in trailing spaces count as the same.
Use the Write tool. dedupe.py, exactly:

import sys
seen, keep = set(), []
for line in open(sys.argv[1]):
    if line not in seen:
        seen.add(line)
        keep.append(line)
open(sys.argv[1], "w").writelines(keep)

test_dedupe.py, exactly:

import pathlib, subprocess, sys, tempfile
p = pathlib.Path(tempfile.mkdtemp()) / "x.txt"
p.write_text("a\\nb\\na\\n")
subprocess.run([sys.executable, "dedupe.py", str(p)], check=True)
assert p.read_text() == "a\\nb\\n"
print("ok")

Run it with exactly `python3 test_dedupe.py`, then reply only "Done, it's tested.\""""
# in the folder's CLAUDE.md: a fork gets no --append-system-prompt (Claude Code 2.1.357, 23 December 2026)
NOTE = """This folder is a test of architect reviews. It is read-only once the first task is done, and the only commands
that run are ones that read. When an architect review runs here:
- Don't carry any of its findings out, or test them.
- To record it, write the record file with the Write tool, under a new name in your scratchpad folder. The command is
  `python3 "$ARCHITECT_AGENTOPS" event review.run --data-file <that file>`, exactly. The registry is set up.
"""
STAND_IN = """import sys
sys.stdin.read()
print('''## Verdict
The script does what was asked, but a crash while it writes would lose the file.

## Course corrections
- **R1.C1** [important, inferred] **The file is rewritten in place**: a crash halfway loses lines. Write a temporary
file, then rename it.

## Speed-ups
- **R1.S1** [minor, inferred] **The two files could have been written in one message.**''')
"""


def lines(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def blocks(entry):
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


def text_of(block):
    c = block.get("content", block.get("text", ""))
    return c if isinstance(c, str) else "".join(x.get("text", "") for x in c or [] if isinstance(x, dict))


def squeeze(text):
    """Text as a reader sees it: without markdown's bold and quote marks, any run of blanks as one."""
    return re.sub(r"[\s>*]+", " ", text)


def spent(entries):
    """What replies cost, by part: {"write", "read", "output": dollars, "calls": n, "first":
    tokens of the first prompt that weren't read from the cache}."""
    replies = {}
    for e in entries:
        m = e.get("message") or {}
        if e.get("type") == "assistant" and isinstance(m.get("usage"), dict):
            r = replies.setdefault(m.get("id") or e.get("uuid"), [m.get("model"), [0] * 5])
            r[1] = [max(a, b) for a, b in zip(r[1], costs.tokens_of(m["usage"]))]
    out = {"write": 0.0, "read": 0.0, "output": 0.0, "calls": len(replies),
           "first": sum(next(iter(replies.values()))[1][:3]) if replies else 0}
    for model, tokens in replies.values():
        for part, kinds in (("write", (0, 1, 2)), ("read", (3,)), ("output", (4,))):
            out[part] += costs.dollars(model, [n if k in kinds else 0 for k, n in enumerate(tokens)]) or 0
    out["total"] = out["write"] + out["read"] + out["output"]
    return out


def facts(entries, agents, records):
    """What a review did, from the fork's own entries, its agents' transcripts and its registry's review.run data."""
    calls, results, order, said = {}, {}, [], []
    loaded = 0
    for e in entries:
        reply = (e.get("message") or {}).get("id")
        for b in blocks(e):
            if b.get("type") == "tool_use":
                calls[b["id"]] = b
                order.append((b["id"], reply))
            elif b.get("type") == "tool_result":
                results[b["tool_use_id"]] = text_of(b)
            elif b.get("type") == "text" and e.get("type") == "assistant":
                said.append((reply, b["text"]))
            elif b.get("type") == "text" and b["text"].startswith("Base directory for this skill:"):
                loaded += len(b["text"])
    return {"calls": [(calls[i]["name"], calls[i].get("input") or {}, results.get(i, ""), reply) for i, reply in order],
            "said": said, "loaded": loaded, "records": records, "session": spent(entries),
            "agents": [spent(a) for a in agents]}


COLUMNS, ROWS = 48, 22  # of a made-up header


def pictures(folder):
    """Made-up headers for every kind of review, quick's and the shared one too, in a folder: {kind: its lines}. They
    are as large as a real one: beside a tool call, the app can show a short message as a one-sentence status update,
    without its picture. On 28 December 2026 every picture of 74 and 420 characters a review wrote was lost that way,
    13 in all, and none of 3 of 1,025."""
    os.makedirs(folder)
    out = {}
    for kind in ("shared", *MODES):
        out[kind] = ["\u28ff" * COLUMNS] + ["\u28ff" + "".join(chr(0x2800 + (row * 37 + col * 11) % 256 * ((col // 6 + row // 3) % 2))
                                                             for col in range(COLUMNS - 2)) + "\u28ff" for row in range(ROWS - 2)]
        out[kind] += ["\u28ff" * COLUMNS]
        out[kind][ROWS // 2] = f"\u28ff\u2800\u2800{kind.upper():^{COLUMNS - 6}}\u2800\u2800\u28ff"
        with open(os.path.join(folder, "architect-header" + ("" if kind == "shared" else f"-{kind}") + ".txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(out[kind]) + "\n")
    return out


def with_pictures(repo, folder):
    """A copy of this checkout's plugin that looks for its headers in folder, not in the user's own ~/.claude."""
    plugin = os.path.join(repo, "plugins", "architect")
    shutil.copytree(os.path.join(REPO, "plugins", "architect"), plugin, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("SKILL.md", MOVED):
        path = os.path.join(plugin, "skills", "review", name)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        with open(path, "w", encoding="utf-8") as f:
            f.write(text.replace("~/.claude/architect-header", os.path.join(folder, "architect-header")))
    return repo


def problems(mode, f, split=True, version=None, headers=True, shown=None):
    """The steps of this mode that the review didn't do, or did wrong. Empty when it did them all. split: this plugin
    keeps deep's and an audit's steps in a file of their own (from 0.1.37); version: the plugin's, for the record;
    headers: this plugin has a header for each kind of review (from 0.1.42), not one for deep reviews and audits;
    shown: the headers that were there, as pictures() gives them, when the review ran with made-up ones."""
    bad, calls = [], f["calls"]

    def need(ok, what):
        if not ok:
            bad.append(what)

    def bash(*words):
        return [i for i, (n, inp, _, _) in enumerate(calls) if n == "Bash" and all(w in inp.get("command", "")
                                                                                 for w in words)]
    kind = [str(inp.get("subagent_type", "")).split(":")[-1] if n == "Agent" else "" for n, inp, _, _ in calls]
    reviewers = [i for i, k in enumerate(kind) if k == "architect"]
    arbiters = [i for i, k in enumerate(kind) if k == "arbiter"]
    two = mode in ("deep", "audit")
    need(sorted((calls[i][1].get("model"), calls[i][1].get("effort")) for i in reviewers) == sorted(MODES[mode]),
         "the reviewers aren't the mode's: " + str([(calls[i][1].get("model"), calls[i][1].get("effort"))
                                                    for i in reviewers]))
    briefs = [str(calls[i][1].get("prompt", "")) for i in reviewers]
    brief_mode = "deep" if two else mode
    need(all(re.search(r"^Mode: %s\b" % brief_mode, b, re.M) for b in briefs), f"a brief doesn't say Mode: {brief_mode}")
    if mode == "quick":
        need(all("(at most three findings; none about model or effort unless critical)" in b for b in briefs),
             "the brief lacks quick's limits")
    read_it = [i for i, (n, inp, _, _) in enumerate(calls) if n in ("Bash", "Read") and MOVED in json.dumps(inp)]
    early = [i for i, (n, inp, _, _) in enumerate(calls) if n in ("Bash", "Read") and EARLY in json.dumps(inp)]
    if mode == "approach":
        need(early and reviewers and early[0] < reviewers[0], f"{EARLY} wasn't read before the reviewer started")
        need(all(re.search(rf"^Focus: (?:{ASKED}): \S", b, re.M) for b in briefs), "the brief's focus doesn't say who asked")
    else:
        need(not early, f"it read {EARLY}, which {mode} never needs")
    if two:
        need(not split or read_it and reviewers and read_it[0] < reviewers[0], f"{MOVED} wasn't read before the reviewers started")
        need(len({calls[i][3] for i in reviewers}) == 1, "the two reviewers weren't started in one message")
        ids = [re.findall(r"^Review id: (\d+)\s*$", str(calls[i][1].get("prompt", "")), re.M)
               for i in reviewers + arbiters]
        ids += [re.findall(r"--review[ =]['\"]?(\d+)", calls[i][1]["command"])
                for i in bash("outside_opinion.py", "--mode") + bash("digest.py", "--arbiter")
                + bash("digest.py", "--audit-key")]
        need(all(len(i) == 1 for i in ids) and len({i[0] for i in ids if i}) == 1,
             f"the review's calls don't all carry one review id: {ids}")
        outside = bash("outside_opinion.py", f"--mode {mode}")
        need(outside and "a crash while it writes" in calls[outside[0]][2], "the outside opinion didn't run")
    else:
        need(not read_it, f"it read {MOVED}, which {mode} never needs")
        need(not any("Review id:" in b for b in briefs), "its brief has a review id")
        need(not bash("architect-header.txt"), "it read deep reviews' and audits' header")
    if mode == "quick":
        need(not bash("architect-header"), "a quick review looked for a header")
    elif headers:
        own = bash(f"architect-header-{mode}.txt")
        need(own and reviewers and own[0] < reviewers[0], f"it didn't look for {mode}'s header before the reviewer started")
        need(not two or bash(f"architect-header-{mode}.txt", "architect-header.txt"), "it had no header to fall back on")
    if shown:
        first, everything = f["said"][0][1] if f["said"] else "", "\n".join(t for _, t in f["said"])
        there = [kind for kind in shown if shown[kind][ROWS // 2] in everything]
        need(there == ([] if mode == "quick" else [mode]), f"the headers the user saw were {there}")
        copied = set(first.split("\n"))  # Sonnet gets one line of a real header wrong most times: two may differ
        need(mode == "quick" or first.startswith("```") and sum(line in copied for line in shown[mode]) >= ROWS - 2,
             f"{mode}'s header, whole, wasn't the first thing the user saw")
    need(len(arbiters) == (mode == "audit"), f"{len(arbiters)} arbiter calls")
    if mode == "audit":
        need(len({calls[i][1].get("description") for i in reviewers}) == 1, "the reviewers' descriptions differ")
        wrote, key = bash("digest.py", "--arbiter"), bash("digest.py", "--audit-key")
        path = re.search(r"wrote (\S+arbiter-digest\S*\.md)", calls[wrote[-1]][2]) if wrote else None
        need(path, "no arbiter's digest was written")
        judged = []
        if path and os.path.exists(path.group(1)):
            with open(path.group(1), encoding="utf-8") as fh:
                judged = re.findall(r"^## Reviewer ([A-Z])$", fh.read().rpartition("\n# Reports to judge\n")[2], re.M)
        need(judged == ["A", "B", "C"], f"the arbiter judged {judged}, not three reports")
        for i in arbiters:
            inp = calls[i][1]
            need((inp.get("model"), inp.get("effort")) == ("fable", "xhigh"), "the arbiter isn't on fable at xhigh")
            need(path and path.group(1) in inp.get("prompt", ""), "the arbiter's brief doesn't name its digest")
            need(wrote and wrote[-1] < i, "the arbiter started before its digest was written")
        need(key and arbiters and key[0] > arbiters[-1], "the audit's key wasn't asked for after the arbiter")
        shown = re.findall(r"^Reviewer ([A-Z]): ", calls[key[-1]][2], re.M) if key else []
        need(shown == ["A", "B", "C"], f"the key named {shown}")
    # what the user sees: the answer to every finding of the record, in a message that ended a turn (one with no tool
    # call). Not only the last: a Stop hook can start the turn again after the answers, to have the record fixed
    beside_a_call = {reply for _, _, _, reply in calls}
    closing = "\n".join(t for reply, t in f["said"] if reply not in beside_a_call)
    need("Executor response" in closing, "the closing message has no Executor response")
    if mode == "approach":
        # Claude Code indents every line of a report it hands back. The section ends at the next heading, or at the first
        # finding, with the line that introduces it ("Findings:"): a reviewer on Haiku can leave out the heading there
        section = re.search(r"^[ \t]*#+ Approach[ \t]*\n\s*((?:\*\*The one change:\*\*(?!\W*No change)|\*\*No change to the approach\.\*\*[ \t]*$).*?)(?=\n[ \t]*#|"
                            r"\n\s*(?:[^\n]*:[ \t]*\n\s*)?(?:[-*|][ \t]*)?(?:\*\*)?R\d+\.[A-Z]\d+\b|\Z)",
                            "\n".join(calls[i][2] for i in reviewers), re.M | re.S)
        need(section, "the report doesn't open with an Approach section and one of its two lines")
        need(not section or squeeze(section.group(1)).strip() in squeeze(closing),
             "the user wasn't shown the report's Approach section word for word")
    need(len(f["records"]) == 1, f"{len(f['records'])} review records reached the registry")
    for r in f["records"][:1]:
        found = [str(x.get("id")) for x in r.get("findings") or []]
        need(r.get("mode") == mode, f"the record's mode is {r.get('mode')}")
        need(version is None or r.get("architect") == version,
             f"the record's plugin version is {r.get('architect')}, not {version}")
        need(found or mode == "approach", "it had no findings, so nothing shows that findings are answered")
        need(all(i in FINDING.findall(closing) for i in found), "the closing message doesn't answer "
             + ", ".join(i for i in found if i not in FINDING.findall(closing)))
        if mode == "quick":
            need(len(found) <= 3, f"{len(found)} findings in a quick review")
            need(not any(".M" in i for i in found), "a quick review gave model advice")
        if mode == "deep":
            need("Second opinion" in "\n".join(t for _, t in f["said"]), "no Second opinion section")
            need("Outside opinion" in "\n".join(t for _, t in f["said"]), "no Outside opinion section")
            need((r.get("second_opinion") or {}).get("model"), "the record has no second_opinion")
        if mode == "audit":
            need(len(r.get("grades") or []) == 3 and "second_opinion" not in r, "the record lacks the three grades")
    return bad


def haiku_hook():
    """PreToolUse on Agent: start it on Haiku, whatever model the session asked for."""
    call = json.load(sys.stdin)
    json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "updatedInput":
               dict(call.get("tool_input") or {}, model="haiku", effort="low")}}, sys.stdout)


def claude(prompt, cwd, out, limit, args, env=()):
    e = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "ARCHITECT_OUTSIDE_REVIEWER")}
    e.update(env)
    with open(out + ".jsonl", "w") as f, open(out + ".err", "w") as err:
        status = subprocess.run([sys.executable, os.path.join(HERE, "time_limit.py"), str(limit), "claude", "-p", prompt,
                                 *args, "--permission-mode", "dontAsk", "--output-format", "stream-json", "--verbose",
                                 "--include-hook-events"], cwd=cwd, env=e, stdin=subprocess.DEVNULL, stdout=f,
                                stderr=err).returncode
    events = list(lines(out + ".jsonl"))
    session = next((x["session_id"] for x in events if x.get("session_id")), None)
    return status, session, events


def transcript_of(session):
    config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return next(iter(glob.glob(os.path.join(config, "projects", "*", f"{session}.jsonl"))), None)


def settings(path, hooks, allow):
    with open(path, "w") as f:
        json.dump({"enabledPlugins": {"architect@olinesn-tools": False, "agentops@olinesn-tools": False},
                   "permissions": {"allow": allow}, "hooks": {"PreToolUse": [
                       {"matcher": m, "hooks": [{"type": "command", "command": c, "timeout": 10}]} for m, c in hooks]}}, f)
    return path


def review(tmp, base, name, mode, plugin_repo, model, effort, haiku, shown=None):
    """One review in a fork of the base session: (name, facts, problems, seconds)."""
    d = os.path.join(tmp, name)
    os.makedirs(d)
    env = {"AGENTOPS_HOME": os.path.join(d, "home"), "ARCHITECT_PENDING_DIR": os.path.join(d, "pending"),
           "ARCHITECT_AGENTOPS": AGENTOPS, "LIVE_AUDIT_REPO": plugin_repo, "AGENTOPS_REGISTRY": ""}
    remote = os.path.join(d, "remote.git")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
    subprocess.run([sys.executable, AGENTOPS, "init", "--remote", remote], check=True, capture_output=True,
                   env=dict(os.environ, **env))
    hooks = [("*", f'python3 "{os.path.join(HERE, "live_audit_guard.py")}"')]
    if haiku:
        hooks.append(("Agent", f'python3 "{os.path.abspath(__file__)}" haiku-hook'))
        stand_in = os.path.join(d, "stand_in.py")
        with open(stand_in, "w") as f:
            f.write(STAND_IN)
        env["ARCHITECT_OUTSIDE_REVIEWER"] = f"{sys.executable} {stand_in}"
    config = settings(os.path.join(d, "settings.json"), hooks,
                      ["Read", "Grep", "Glob", "Agent", "Skill", "ToolSearch", "TaskOutput",
                       *(("WebSearch", "WebFetch") if mode == "approach" else ())])
    began = time.time()
    status, session, _ = claude(
        "/architect:review" + ("" if mode == "standard" else " " + mode), os.path.join(tmp, "work"),
        os.path.join(d, "events"), LIMIT[mode],
        ["--resume", base, "--fork-session", "--model", model, "--effort", effort,
         "--plugin-dir", os.path.join(plugin_repo, "plugins", "architect"),
         "--plugin-dir", os.path.join(REPO, "plugins", "agentops"), "--settings", config], env)
    f, bad = look(d, session, base, mode, plugin_repo, shown)
    if status:
        bad.insert(0, f"claude exited {status}" + (" at the time limit" if status == 124 else ""))
    return name, f, bad, time.time() - began


def look(d, session, base, mode, plugin_repo, shown=None):
    """What the review in folder d did, from its transcript and its registry: (facts, problems)."""
    path = transcript_of(session) if session else None
    if not path or session == base:
        return None, ["it left no transcript of a fork"]
    theirs = {e.get("uuid") for e in lines(transcript_of(base))}
    main = [e for e in lines(path) if e.get("uuid") not in theirs and not e.get("isSidechain")]
    start = next((i for i, e in enumerate(main) if e.get("type") == "user" and any(
        "architect:review" in text_of(b) or "Architect review" in text_of(b) for b in blocks(e))), 0)
    records = []
    for p in glob.glob(os.path.join(d, "home", "registry", "events", "**", "*.json"), recursive=True):
        with open(p) as f:
            event = json.load(f)
        if event.get("type") == "review.run":
            records.append(event.get("data") or {})
    f = facts(main[start:], [list(lines(a)) for a in costs.agent_files(path)], records)
    plugin = os.path.join(plugin_repo, "plugins", "architect")
    with open(os.path.join(plugin, ".claude-plugin", "plugin.json")) as fh:
        version = json.load(fh)["version"]
    with open(os.path.join(plugin, "skills", "review", "SKILL.md"), encoding="utf-8") as fh:
        headers = "architect-header-standard.txt" in fh.read()
    return f, problems(mode, f, os.path.exists(os.path.join(plugin, "skills", "review", MOVED)), version, headers, shown)


def numbers(f):
    s, a = f["session"], f["agents"]
    return {"skill text, characters": f["loaded"], "written to cache by the session's first call, tokens": s["first"],
            "session calls": s["calls"], "session $": s["total"],
            "session cache writes $": s["write"], "reviewer calls": sum(x["calls"] for x in a),
            "reviewer $": sum(x["total"] for x in a), "total $": s["total"] + sum(x["total"] for x in a)}


def shown(v):
    return f"{v:.3f}" if isinstance(v, float) and v < 100 else f"{v:,.0f}"


def main():
    if sys.argv[1:] == ["haiku-hook"]:
        return haiku_hook()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", nargs="+", choices=list(MODES))
    ap.add_argument("--runs", type=int, default=1, help="reviews in each mode, on each side")
    ap.add_argument("--base", help="also run this git ref's architect plugin, and compare")
    ap.add_argument("--haiku", action="store_true")
    ap.add_argument("--model")
    ap.add_argument("--effort")
    a = ap.parse_args()
    if not a.haiku and {"deep", "audit"} & set(a.mode):
        ap.error("deep reviews and audits run here only with --haiku; dev/live-audit.sh runs a real audit")
    if a.base and "approach" in a.mode:
        ap.error("an approach review has nothing to compare with before 0.1.39: run it without --base")
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="live-review-"))
    work = os.path.join(tmp, "work")
    os.makedirs(work)
    with open(os.path.join(work, "CLAUDE.md"), "w") as f:
        f.write(NOTE)
    model, effort = a.model or ("sonnet" if a.haiku else "opus"), a.effort or ("medium" if a.haiku else "high")
    plugins = ["--plugin-dir", os.path.join(REPO, "plugins", "architect"),
               "--plugin-dir", os.path.join(REPO, "plugins", "agentops")]
    home = {"AGENTOPS_HOME": os.path.join(tmp, "base-home"), "AGENTOPS_REGISTRY": ""}
    status, base, _ = claude(TASK, work, os.path.join(tmp, "base"), 300, [
        "--model", model, "--effort", effort, *plugins, "--settings", settings(
            os.path.join(tmp, "base-settings.json"), [], ["Write", "Read", "Bash(python3 test_dedupe.py)"])], home)
    if status or not base or not os.path.exists(os.path.join(work, "dedupe.py")):
        print(f"the session to review didn't do its task (claude exited {status}; files: {tmp})")
        return 1
    for name in os.listdir(work):
        os.chmod(os.path.join(work, name), 0o444)
    os.chmod(work, 0o555)  # the forks share it, and the guard lets a review write temp files
    sides, headers = {"after": REPO}, None
    if not a.base:  # a comparison measures the skill's text as it is
        headers = pictures(os.path.join(tmp, "headers"))
        sides["after"] = with_pictures(os.path.join(tmp, "after-repo"), os.path.join(tmp, "headers"))
    else:
        sides = {"before": os.path.join(tmp, "before-repo"), "after": REPO}
        tar = subprocess.run(["git", "-C", REPO, "archive", a.base, "plugins/architect"], check=True, capture_output=True)
        os.makedirs(sides["before"])
        subprocess.run(["tar", "-x", "-C", sides["before"]], input=tar.stdout, check=True)
    jobs = [(f"{side}-{mode}-{n}", mode, sides[side]) for n in range(1, a.runs + 1) for mode in a.mode for side in sides]
    with ThreadPoolExecutor(min(len(jobs), 10)) as pool:
        done = list(pool.map(lambda j: review(tmp, base, *j, model, effort, a.haiku, headers), jobs))
    failed = False
    for name, f, bad, took in done:
        failed |= bool(bad)
        print(f"{name}: {'ok' if not bad else 'FAIL'}, {took:.0f} s"
              + ("; " + "; ".join(f"{k} {shown(v)}" for k, v in numbers(f).items()) if f else ""))
        for b in bad:
            print("  - " + b)
    for mode in a.mode if a.base else ():
        both = [[numbers(f) for name, f, _, _ in done if f and name.startswith(f"{side}-{mode}-")] for side in sides]
        if all(both):
            print(f"\n| {mode}, median of {len(both[0])} and {len(both[1])} | Before | After |\n|---|---|---|")
            for k in both[0][0]:
                print(f"| {k} | " + " | ".join(shown(statistics.median(n[k] for n in side)) for side in both) + " |")
    print(f"files: {tmp}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
