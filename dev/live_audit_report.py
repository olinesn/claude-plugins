"""What dev/live-audit.sh's headless audit did: read from its events, the fork's transcripts and its throwaway registry.

Usage: live_audit_report.py <run folder> <repo>   (AGENTOPS_HOME set to the run's registry home)
Exit 0 when the audit's review.run reached the throwaway remote, 1 when not.
"""
import glob
import json
import os
import re
import subprocess
import sys
from datetime import datetime

run, repo = sys.argv[1], sys.argv[2]
SCRIPTS = os.path.join(repo, "plugins", "architect", "skills", "review", "scripts")
CONFIG = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
ID = re.compile(r"\bR\d+\.[A-Z]+\d+\b")
# API list prices per million tokens: input, output, cache read, cache write for 5 minutes, for 1 hour
# (platform.claude.com/docs/en/about-claude/pricing, checked 23 December 2026; check it before relying on them)
PRICES = {"claude-fable-5-2": (8, 40, 0.20, 10, 16), "claude-opus-5-5": (4, 20, 0.20, 5, 8),
          "claude-sonnet-5-5": (2, 10, 0.10, 2.5, 4),
          "claude-opus-5-6": (4, 20, 0.20, 5, 8), "claude-sonnet-5-6": (2, 10, 0.10, 2.5, 4)}


def cost(model, tok):
    p = PRICES.get(model)
    return None if p is None else sum(tok[k] * r for k, r in zip(
        ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h"), p)) / 1e6


def lines(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def when(e):
    t = e.get("timestamp")
    return datetime.fromisoformat(t.replace("Z", "+00:00")) if t else None


events = list(lines(os.path.join(run, "events.jsonl")))
sid = next((e.get("session_id") for e in events if e.get("session_id")), None)
transcript = next(iter(glob.glob(os.path.join(CONFIG, "projects", "*", f"{sid}.jsonl"))), None) if sid else None
print(f"fork session: {sid or 'none'}; transcript: {transcript or 'not found'}")
before, after = (open(os.path.join(run, f"tree-{w}.txt")).read().split() if os.path.exists(
    os.path.join(run, f"tree-{w}.txt")) else [] for w in ("before", "after"))
if before:
    print(f"audited checkout: {before[0][:12]}; its files "
          + ("didn't change while the audit ran" if before == after else "CHANGED while the audit ran, so the "
             "reviewers may have read files newer than the record"))
if not transcript:
    sys.exit(1)
main = list(lines(transcript))

# the session's own calls and their results, from the fork's start (the resumed record is the audited session's)
streamed = {e.get("uuid") for e in events if e.get("type") in ("assistant", "user") and e.get("uuid")}
start = next((i for i, e in enumerate(main) if e.get("uuid") in streamed), 0)
calls, results = {}, {}
for e in main[start:]:
    content = (e.get("message") or {}).get("content")
    for b in content if isinstance(content, list) else []:
        if b.get("type") == "tool_use":
            calls[b["id"]] = b
        elif b.get("type") == "tool_result":
            c = b.get("content")
            results[b["tool_use_id"]] = c if isinstance(c, str) else "".join(
                x.get("text", "") for x in c or [] if isinstance(x, dict))

ran_main = sorted({(e["message"].get("model"), e.get("effort")) for e in main[start:] if e.get("type") == "assistant"
                   and not e.get("isSidechain")}, key=str)
print("the fork itself ran on: " + ", ".join(f"{m} at {f}" for m, f in ran_main))
print("\nreviewers and arbiter (asked for -> ran on; time; tokens from each agent's own transcript):")
usage_by_agent = {}
costs = []
for sf in sorted(glob.glob(os.path.join(transcript[:-len(".jsonl")], "subagents", "*.jsonl"))):
    meta = {}
    if os.path.exists(sf[:-len(".jsonl")] + ".meta.json"):
        with open(sf[:-len(".jsonl")] + ".meta.json") as f:
            meta = json.load(f)
    if meta.get("toolUseId") not in calls:
        continue
    sub = list(lines(sf))
    ran, tok, seen = set(), dict.fromkeys(("input", "output", "cache_read", "cache_write_5m", "cache_write_1h"), 0), set()
    tools = {}
    for e in sub:
        m = e.get("message") or {}
        if e.get("type") == "assistant":
            ran.add((m.get("model"), e.get("effort")))
            for b in m.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tools[b["name"]] = tools.get(b["name"], 0) + 1
            if m.get("id") in seen:
                continue  # one reply's blocks are written as separate lines with the same usage
            seen.add(m.get("id"))
            u = m.get("usage") or {}
            cc = u.get("cache_creation") or {}
            tok["input"] += u.get("input_tokens", 0)
            tok["output"] += u.get("output_tokens", 0)
            tok["cache_read"] += u.get("cache_read_input_tokens", 0)
            tok["cache_write_5m"] += cc.get("ephemeral_5m_input_tokens", 0)
            tok["cache_write_1h"] += cc.get("ephemeral_1h_input_tokens", 0)
    times = [t for t in map(when, sub) if t]
    secs = (max(times) - min(times)).total_seconds() if times else 0
    who = meta.get("agentType", "?")
    usage_by_agent[meta.get("agentId", os.path.basename(sf))] = (who, ran, tok, secs)
    dollars = cost(next(iter(ran))[0], tok) if len({m for m, _ in ran}) == 1 else None
    if dollars is not None:
        costs.append((who, meta.get("description"), dollars))
    print(f"- {who} '{meta.get('description')}': {meta.get('model')} at {meta.get('effort')} -> "
          + ", ".join(f"{m} at {f}" for m, f in sorted(ran, key=str)) + f"; {secs:.0f} s; "
          + ", ".join(f"{k} {v:,}" for k, v in tok.items()) + "; tools: "
          + ", ".join(f"{k} {v}" for k, v in sorted(tools.items())))
    if who.endswith("arbiter"):
        arbiter_tools, arbiter_reads = tools, [
            (b["name"], b.get("input", {})) for e in sub if e.get("type") == "assistant"
            for b in (e.get("message") or {}).get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_use"]

outside = [c for c in calls.values() if c.get("name") == "Bash" and "outside_opinion.py" in c["input"].get("command", "")]
for c in outside:
    print(f"- outside opinion: {results.get(c['id'], '(no result)').strip()[:120]!r}")
if not outside:
    print("- outside opinion: not run")

print("\nthe arbiter's digest:")
wrote = [results.get(c["id"], "") for c in calls.values() if c.get("name") == "Bash"
         and "--arbiter" in c["input"].get("command", "")]
path = next((m.group(1) for r in wrote for m in [re.search(r"wrote (\S+arbiter-digest\S*\.md)", r)] if m), None)
if path and os.path.exists(path):
    text = open(path, encoding="utf-8").read()
    header = next((ln for ln in text.splitlines() if ln.startswith("this review is number")), "(no number line)")
    timeline, _, end = text.partition("# Reports to judge")
    labels = re.findall(r"^## Reviewer ([A-Z])$", end, re.M)
    reviewer_calls = [c for c in calls.values() if c.get("name") == "Agent"
                      and c["input"].get("subagent_type", "").endswith("architect")]
    aids = [a for a in usage_by_agent if usage_by_agent[a][0].endswith(":architect")]
    descs = {c["input"].get("description") for c in reviewer_calls if c["input"].get("description")}
    steps = re.search(r"^steps: (\d+)", text, re.M)
    print(f"- {path}: {len(text):,} characters, {steps.group(1) if steps else '?'} steps")
    before = next((ln for ln in text.split("\n[1] ")[0].splitlines()
                   if ln.startswith("this transcript ") and "compaction" in ln), None)
    print("- the record from before the compaction the fork starts at: " + (
        "not needed (the fork doesn't start at one)" if not before else
        "missing: " + before if "not found" in before else
        "put first, " + re.sub(r".*: (steps 1 to)", r"\1", before)))
    print(f"- {header[:160]}")
    print(f"- reports to judge: {', '.join(labels) or 'none'}")
    reports = re.split(r"\n\[\d+\] ", end)[0]
    models = re.findall(r"\b(fable|opus|sonnet|haiku|claude-[a-z]+-\d)", reports, re.I)
    print(f"- in the judged reports: usage footers {reports.count('<usage>') + reports.count('duration_ms')}; "
          f"model names {len(models)} (a report may name models in its model-and-effort section: read those)")
    print("- what could say who wrote which, found in it: "
          + f"the reviewers' agent ids {sum(text.count(a) for a in aids)}, "
          + f"their calls' descriptions {sum(text.count(d) for d in descs)} ({', '.join(sorted(descs))}), "
          + f"notification wrappers in the reports {end.count('<task-notification>') + end.count('<summary>')}, "
          + f"the raw transcript's path {text.count(transcript)}, 'source:' lines {text.count(chr(10) + 'source:')}")
else:
    print(f"- not found (the session's --arbiter call printed: {wrote[:1]})")

print("\nthe fork's record against the session's own:")


def digest_steps(path):
    """The digest's header and its steps, none shortened."""
    out = subprocess.run([sys.executable, os.path.join(SCRIPTS, "digest.py"), path, "--max-chars", "1000000000"],
                         capture_output=True, text=True).stdout
    # a step starts at the line "[n] " for the next n: a step can quote such lines from another digest
    head, steps = [], []
    for line in out.splitlines():
        m = re.match(r"\[(\d+)\] ", line)
        if m and int(m.group(1)) == len(steps) + 1:
            steps.append(line)
        elif steps:
            steps[-1] += "\n" + line
        else:
            head.append(line)
    return "\n".join(head), steps


head, fork_steps = digest_steps(transcript)
m = re.search(r"from the session's own transcript \(([^)]*)\).*the fork's own record starts at step (\d+)", head)
if not m:
    print("- the fork's digest doesn't say where its own record starts: "
          + (next((ln for ln in head.splitlines() if "compaction" in ln), "") or "it doesn't start at a compaction"))
else:
    origin, own = m.group(1).split(", ")[-1], int(m.group(2))
    _, session_steps = digest_steps(origin)
    # a summary is kept whole only while it is the digest's latest, and the session may have compacted again since
    # the fork: summaries are compared by the part both keep
    def same(a, b):
        if not re.match(r"\[\d+\] (\(\+\d+s\) )?SUMMARY", a):
            return a == b
        a, b = a.split(" …[+")[0], b.split(" …[+")[0]
        return a.startswith(b) or b.startswith(a)
    differ = [i + 1 for i in range(own - 1) if i >= len(session_steps) or not same(fork_steps[i], session_steps[i])]
    print(f"- steps 1 to {own - 1} of the fork's digest against the session's own digest: "
          + ("the same" if not differ else f"{len(differ)} differ, the first at step {differ[0]}"))

print("\nwhat the arbiter did:")
if "arbiter_tools" in dir():
    print("- its tools: " + (", ".join(f"{k} {v}" for k, v in sorted(arbiter_tools.items())) or "none"))
    for name, inp in arbiter_reads:
        p = inp.get("file_path") or inp.get("path") or ""
        if p and (p.endswith(".jsonl") or "/projects/" in p or "/tasks/" in p or (
                re.search(r"digest.*\.(md|txt)$", os.path.basename(p)) and "arbiter-digest" not in p)):
            print(f"- tried {name} {p}")
else:
    print("- no arbiter ran")
blind = [e for e in events if e.get("subtype") == "hook_response" and "The audit is blind" in (e.get("output") or "")]
print(f"- reads the blind hook refused: {len(blind)}")

key = subprocess.run([sys.executable, os.path.join(SCRIPTS, "digest.py"), transcript, "--audit-key"],
                     capture_output=True, text=True).stdout.strip()
print("\naudit key (digest.py --audit-key on the fork):\n" + key)

arbiter_call = next((c for c in calls.values() if c.get("name") == "Agent"
                     and c["input"].get("subagent_type", "").endswith("arbiter")), None)
report = ""
if arbiter_call:
    report = results.get(arbiter_call["id"], "")
    if "Verdict" not in report:  # a background arbiter's report comes in its task notification
        tag = f"<tool-use-id>{arbiter_call['id']}</tool-use-id>"
        for e in main[start:]:
            c = (e.get("message") or {}).get("content", "")
            c = c if isinstance(c, str) else json.dumps(c)
            if tag in c and "Verdict" in c:
                report = c
                break
        # or as a message from the agent the call's result names
        sender = re.search(r'delivered to you as a message from "([^"]+)"', report)
        for e in main[start:] if sender and "Verdict" not in report else []:
            c = (e.get("message") or {}).get("content") or (e.get("attachment") or {}).get("prompt") or ""
            c = c if isinstance(c, str) else "\n".join(b.get("text", "") for b in c if isinstance(b, dict))
            if f'<agent-message from="{sender.group(1)}"' in c and "Verdict" in c:
                report = c
                break
ids = list(dict.fromkeys(ID.findall(report)))
cites = sorted(set(re.findall(r"\b([A-C]):([A-Z]+\d+)\b", report)))
print(f"\nthe arbiter's findings: {len(ids)}: {', '.join(ids)}")
print(f"- reviewer findings it cites: {len(cites)} ({', '.join(a + ':' + b for a, b in cites[:12])}"
      + (", ..." if len(cites) > 12 else "") + ")")

if "Verdict" in report:
    path = os.path.join(run, "arbiter-report.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(report + "\n")
    print(f"- its whole report: {path} (the audited session hasn't seen it: read it there, and answer each finding)")

print("\nthe answer check and the turn end:")
for e in events:
    out = e.get("output") or ""
    if e.get("subtype") == "hook_response" and ("Not recorded yet" in out or "recorded review" in out):
        msg = re.search(r'"(?:permissionDecisionReason|systemMessage)": "([^"]{0,300})', out)
        print(f"- {e.get('hook_name')}: {msg.group(1) if msg else out[:300]}")

print("\nthe guard's refusals:")
refused = [e for e in events if e.get("subtype") == "hook_response" and "live-audit.sh guard" in (e.get("output") or "")
           and '"deny"' in (e.get("output") or "")]
print(f"- {len(refused)}")
for e in refused[:8]:
    m = re.search(r"this command can't run here: ([^.]*)", e.get("output") or "")
    print(f"  - {m.group(1) if m else (e.get('output') or '')[:160]}")

print("\nwhat the audit's agents cost at API list prices (from their own transcripts' token counts):")
for who, desc, dollars in costs:
    print(f"- {who} '{desc}': ${dollars:.2f}")
print(f"- the agents together: ${sum(d for _, _, d in costs):.2f}")

print("\nthe CLI's own figures (per model, the fork's main session and its agents together):")
results = [e for e in events if e.get("type") == "result" and e.get("total_cost_usd") is not None]
last = results[-1] if results else None
# the fork's first result, before it has run a turn, already holds a cost carried over from the session it was
# forked from (19 December: $32.66 of a $44.46 total): this run's share is what came after it
carried = results[0] if results and not results[0].get("num_turns") else None
if last:
    print(f"- total_cost_usd {last['total_cost_usd']:.2f}" + (
        f", of which {carried['total_cost_usd']:.2f} was carried over from the forked session before the fork ran a "
        f"turn: this run {last['total_cost_usd'] - carried['total_cost_usd']:.2f}" if carried else ""))
    before = (carried or {}).get("modelUsage") or {}
    for model, u in (last.get("modelUsage") or {}).items():
        b = before.get(model) or {}
        print(f"- {model}: costUSD {u.get('costUSD', 0) - b.get('costUSD', 0):.2f}, output "
              f"{u.get('outputTokens', 0) - b.get('outputTokens', 0):,}, cache read "
              f"{u.get('cacheReadInputTokens', 0) - b.get('cacheReadInputTokens', 0):,}, cache write "
              f"{u.get('cacheCreationInputTokens', 0) - b.get('cacheCreationInputTokens', 0):,}"
              + (" (this run's)" if carried else ""))
else:
    print("- none")

print("\nwhat reached the throwaway remote:")
remote = os.path.join(run, "remote.git")
found = []
for name in subprocess.run(["git", "-C", remote, "ls-tree", "-r", "--name-only", "main", "events"],
                           capture_output=True, text=True).stdout.split():
    blob = subprocess.run(["git", "-C", remote, "show", f"main:{name}"], capture_output=True, text=True).stdout
    try:
        ev = json.loads(blob)
    except ValueError:
        continue
    if ev.get("type") == "review.run":
        found.append(ev)
for ev in found:
    d = ev.get("data") or {}
    print(f"- review.run: mode {d.get('mode')}, reviewer {d.get('reviewer')}, {len(d.get('findings') or [])} findings "
          f"({', '.join(f.get('id', '?') for f in (d.get('findings') or [])[:6])}...)")
    for g in d.get("grades") or []:
        print(f"  - grade {g.get('reviewer')}: {g.get('model')} at {g.get('effort')}: {g.get('upheld')} of "
              f"{g.get('findings')} upheld, {g.get('overturned')} overturned, {g.get('unique_upheld')} unique and upheld")
print(f"{len(found)} review.run in the remote (1 expected)")
sys.exit(0 if found else 1)
