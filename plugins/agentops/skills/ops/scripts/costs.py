"""What sessions and agents cost at API list prices, from their transcripts; and a spending limit for one run.

A subscription pays in usage limits, not dollars: list prices are the common measure across models. agentops.py keeps
each session's and agent's cost in its trace, `agentops cost` reports them, and `agentops budget` holds a run (a red-team
attack, fuzzing, mutation testing) to a limit: its PreToolUse hook on Agent and SendMessage refuses to start another
agent, or a finished one again, once the session has spent the limit since the run began, or while what its running
agents are still expected to cost could take it past."""
import contextlib
import datetime as dt
import glob
import json
import os
import time

# API list prices, dollars per million tokens: input, cache write (5-minute), cache write (1-hour), cache read, output.
# Source: https://platform.claude.com/docs/en/about-claude/pricing (US-only inference, batch and fast mode left out).
# A model priced by prompt length has a row for each: (the longest prompt it covers, or None; the prices). The
# architect's digest.py has the same table (each plugin installs alone); a test in test_agentops.py keeps them equal.
PRICES_CHECKED = "23 December 2026"
PRICES = {
    "claude-fable-5-2": [(None, (8, 10, 16, 0.20, 40))],
    "claude-opus-5-6": [(None, (4, 5, 8, 0.20, 20))],
    "claude-opus-5-5": [(None, (4, 5, 8, 0.20, 20))],
    "claude-sonnet-5-6": [(None, (2, 2.5, 4, 0.10, 10))],
    "claude-sonnet-5-5": [(None, (2, 2.5, 4, 0.10, 10))],
    "claude-haiku-5-5": [(100_000, (0.10, 0.125, 0.20, 0.01, 0.50)), (None, (0.50, 0.625, 1, 0.05, 2.50))],
}
NO_COST = "<synthetic>"  # the app's own messages (an error, an interruption), written as a reply


def count(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 else 0


def rows(model):
    """The model's price rows, also for a dated id (claude-haiku-5-5-20261101), or None."""
    return next((r for name, r in PRICES.items() if model == name or str(model).startswith(name + "-")), None)


def dollars(model, tokens):
    """One reply's cost, or None for a model with no price here."""
    table = rows(model)
    if table is None:
        return None
    prompt = sum(tokens[:4])
    price = next(p for longest, p in table if longest is None or prompt <= longest)
    return sum(n * p for n, p in zip(tokens, price)) / 1e6


def tokens_of(usage):
    made = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    hour = count(made.get("ephemeral_1h_input_tokens"))
    # without the split, a cache write is a 5-minute one
    short = count(made.get("ephemeral_5m_input_tokens")) if made else count(usage.get("cache_creation_input_tokens"))
    return [count(usage.get("input_tokens")), short, hour, count(usage.get("cache_read_input_tokens")),
            count(usage.get("output_tokens"))]


def seconds(stamp):
    try:
        return dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def cost_of(path, since=None):
    """(dollars, {models with no price}) for one transcript, or for its replies from `since` (epoch seconds) on."""
    days, unpriced = cost_days(path, since)
    return sum(days.values()), unpriced


def cost_days(path, since=None):
    """({UTC day: dollars}, {models with no price}), as cost_of(): a session can run for days, and a report covers some.
    Every line of a reply repeats its usage, which can grow while the reply is written: each count's largest is it."""
    replies = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"usage"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                m = e.get("message") if isinstance(e, dict) and e.get("type") == "assistant" else None
                if not isinstance(m, dict) or not isinstance(m.get("usage"), dict):
                    continue
                if since is not None and (seconds(e.get("timestamp")) or 0) < since:
                    continue
                seen = replies.setdefault(str(m.get("id") or e.get("uuid")),
                                          [m.get("model"), [0] * 5, str(e.get("timestamp") or "")[:10]])
                seen[1] = [max(a, b) for a, b in zip(seen[1], tokens_of(m["usage"]))]
    except OSError:
        pass
    days, unpriced = {}, set()
    for model, tokens, day in replies.values():
        d = dollars(model, tokens)
        if d is not None:
            days[day] = days.get(day, 0.0) + d
        elif model != NO_COST and any(tokens):
            unpriced.add(str(model))
    return days, unpriced


def agent_files(transcript, since=None):
    """The transcripts of a session's agents, from every project folder it used; since: only those written to after."""
    sid = os.path.basename(transcript)[:-len(".jsonl")]
    root = os.path.dirname(os.path.dirname(os.path.abspath(transcript)))
    found = {}
    for d in [transcript[:-len(".jsonl")]] + glob.glob(os.path.join(glob.escape(root), "*", sid)):
        for p in glob.glob(os.path.join(glob.escape(d), "subagents", "*.jsonl")):
            if since is None or os.path.getmtime(p) >= since:
                found.setdefault(os.path.basename(p), p)
    return sorted(found.values(), key=os.path.getmtime)


def agent_meta(path):
    try:
        with open(path[:-len(".jsonl")] + ".meta.json", encoding="utf-8") as f:
            meta = json.load(f)
        return meta if isinstance(meta, dict) else {}
    except (OSError, ValueError):
        return {}


def session_cost(transcript, since=None):
    """{"session", "agents", "total": dollars, "by_agent": [(type, description, dollars)], "unpriced": [models]}."""
    own, unpriced = cost_of(transcript, since)
    agents = []
    for p in agent_files(transcript, since):
        d, u = cost_of(p, since)
        meta = agent_meta(p)
        unpriced |= u
        if d or u:
            agents.append((str(meta.get("agentType") or "?"), str(meta.get("description") or ""), d))
    spent = sum(d for _, _, d in agents)
    return {"session": own, "agents": spent, "total": own + spent, "by_agent": agents, "unpriced": sorted(unpriced)}


# ---------------------------------------------------------------- from the registry's traces

def estimate(tokens, models, hour):
    """A cost for a trace saved before agentops 0.1.31, which kept one sum of tokens for all models and no cache-write
    lifetime: shared out by each model's replies; hour: cache writes taken as 1-hour ones (a session's), else 5-minute."""
    priced = {m: n for m, n in models.items() if rows(m)}
    replies = sum(priced.values())
    if not replies:
        return None
    write = count(tokens.get("cache_write"))
    t = [count(tokens.get("input")), 0 if hour else write, write if hour else 0, count(tokens.get("cache_read")),
         count(tokens.get("output"))]
    # the prices of the longest prompts: a sum of tokens doesn't say how long each was
    return sum(n / replies * sum(a * b for a, b in zip(t, rows(m)[-1][1])) for m, n in priced.items()) / 1e6


def in_period(days, since):
    return sum(d for day, d in days.items() if not since or day >= since[:10])


def trace_costs(trace, since=None):
    """(the session's own dollars, [(agent type, dollars)], whether any is an estimate) for a trace, from the day of
    `since` (an ISO time) on where it keeps its cost by day; None for what has no price."""
    old = False
    own = in_period(trace["cost_days"], since) if isinstance(trace.get("cost_days"), dict) else None
    if own is None:
        own, old = estimate(trace.get("tokens") or {}, trace.get("models") or {}, True), True
    agents = []
    for s in trace.get("subagents") or []:
        d = in_period(s["cost_days"], since) if isinstance(s.get("cost_days"), dict) else None
        if d is None:
            ran = {}
            for m, _, n in s.get("ran_on") or []:
                ran[m] = ran.get(m, 0) + n
            d, old = estimate(s.get("tokens") or {}, ran, False), True
        agents.append((s.get("agent_type") or "?", d))
    return own, agents, old


TECHNIQUES = {"architect": "architect reviews", "redteam": "red team", "fuzz": "fuzzing", "mutation": "mutation testing"}


def technique(agent_type):
    return TECHNIQUES.get(str(agent_type).split(":")[0], "other agents")


def report(traces, events, since=None):
    """What was spent since the day of `since` (an ISO time; None: ever): in all, the sessions' own part, agents by
    technique, projects, the dearest sessions, and the runs `agentops budget` measured. A trace saved before agentops
    0.1.31 has no cost by day: one that started in the period is estimated whole, and an older one still active in it
    is only counted as left out."""
    own_total, by_tech, by_project, sessions, estimated, unpriced, left_out = 0.0, {}, {}, [], 0, 0, 0
    for t in traces:
        if since and str(t.get("updated") or t.get("ended") or t.get("started") or "") < since:
            continue
        if since and not isinstance(t.get("cost_days"), dict) and str(t.get("started") or "") < since:
            left_out += 1
            continue
        own, agents, old = trace_costs(t, since)
        estimated += old
        unpriced += (own is None and bool(t.get("models"))) + sum(d is None for _, d in agents)
        own = own or 0
        own_total += own
        for kind, d in agents:
            by_tech.setdefault(technique(kind), []).append(d or 0)
        total = own + sum(d or 0 for _, d in agents)
        repo = (t.get("project") or {}).get("repo") or "?"
        by_project.setdefault(repo, []).append(total)
        sessions.append({"id": t.get("id"), "repo": repo, "usd": round(total, 2), "own_usd": round(own, 2),
                         "started": t.get("started"), "hours": round((t.get("wall_s") or 0) / 3600, 1)})

    def table(groups):
        return {k: {"n": len(v), "usd": round(sum(v), 2), "median_usd": round(sorted(v)[len(v) // 2], 2),
                    "max_usd": round(max(v), 2)} for k, v in sorted(groups.items(), key=lambda kv: -sum(kv[1]))}
    agents_total = sum(sum(v) for v in by_tech.values())
    return {"total_usd": round(own_total + agents_total, 2), "sessions_usd": round(own_total, 2),
            "agents_usd": round(agents_total, 2), "by_technique": table(by_tech), "by_project": table(by_project),
            "dearest": sorted(sessions, key=lambda s: -s["usd"])[:8], "since": since and since[:10],
            "traces": len(sessions), "estimated": estimated, "left_out": left_out, "unpriced": unpriced,
            "runs": [dict(e.get("data") or {}, at=e.get("at")) for e in events
                     if e.get("type") == "cost.run" and str(e.get("at") or "") >= (since or "")]}


def report_text(r):
    share = r["sessions_usd"] / r["total_usd"] if r["total_usd"] else 0
    out = ["# What it cost" + (f" since {r['since']} (days in UTC)" if r["since"] else ""), "",
           f"**${r['total_usd']:,.0f} at API list prices** (checked {PRICES_CHECKED}; a subscription pays in usage limits "
           f"instead): the sessions themselves ${r['sessions_usd']:,.0f} ({share:.0%}), the agents they started "
           f"${r['agents_usd']:,.0f}.", ""]
    if r["estimated"]:
        out += [f"{r['estimated']} of {r['traces']} sessions were traced before agentops kept costs, so theirs are "
                "estimates from their token counts, each in full.", ""]
    if r["left_out"]:
        out += [f"**Not counted: {r['left_out']} older sessions** that were active in this period but traced before "
                "agentops kept costs by day. The real total is higher.", ""]
    if r["unpriced"]:
        out += [f"{r['unpriced']} sessions or agents ran on a model with no price here and count as $0.", ""]

    def table(title, head, groups):
        return [f"## {title}", "", f"| {head} | n | cost | median | most |", "|---|---|---|---|---|"] + [
            f"| {k} | {v['n']} | ${v['usd']:,.2f} | ${v['median_usd']:,.2f} | ${v['max_usd']:,.2f} |"
            for k, v in list(groups.items())[:10]] + [""]
    if r["by_technique"]:
        out += table("Agents, by technique (without the session that ran them)", "technique", r["by_technique"])
    if r["runs"]:
        out += ["## Runs held to a limit (the session's own part included)", "",
                "| run | when | cost | limit | session / agents |", "|---|---|---|---|---|"]
        out += [f"| {x.get('technique', '?')} | {str(x.get('at', ''))[:10]} | ${count(x.get('usd')):,.2f} | "
                f"${count(x.get('limit_usd')):,.2f} | ${count(x.get('session_usd')):,.2f} / ${count(x.get('agents_usd')):,.2f} |"
                for x in r["runs"][-10:]] + [""]
    out += table("By project", "project", r["by_project"])
    out += ["## The dearest sessions", "", "| session | project | started | hours open | cost | its own part |",
            "|---|---|---|---|---|---|"]
    out += [f"| {str(s['id'])[:8]} | {s['repo']} | {str(s['started'] or '')[:10]} | {s['hours']} | ${s['usd']:,.2f} | "
            f"${s['own_usd']:,.2f} |" for s in r["dearest"]]
    return "\n".join(out)


# ---------------------------------------------------------------- a run's spending limit

WARN_AT = 0.8  # of the limit: the session is told, and tells the user
# What an agent of a kind that hasn't finished in this session yet is expected to cost, by its model: about what nine in
# ten cost or less, in 1,100 agents on one Mac up to 23 December 2026. Too high only makes a run start fewer at once.
EXPECT = {"fable": 6.0, "opus": 4.0, "sonnet": 1.0, "haiku": 0.1}
EXPECT_OTHER = 4.0  # no model named: it runs on its own setting or the session's
BUILT_IN = ("general-purpose", "claude", "fork", "?")  # agents for any task: what one costs depends on its task
STARTING_S = 300  # a start let through counts this long without a transcript, which can take 40 s to appear; after it,
#                   the call was refused elsewhere
QUIET_S = 900  # an agent that wrote nothing for this long was stopped or lost: a command of its own ends in 10 minutes


def budget_path(home, sid):
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in str(sid))[:120]
    return os.path.join(home, "budgets", safe + ".json")


def read_budget(home, sid):
    """The session's open limit, or None."""
    try:
        with open(budget_path(home, sid), encoding="utf-8") as f:
            b = json.load(f)
        return b if isinstance(b, dict) and count(b.get("limit_usd")) and count(b.get("started")) else None
    except (OSError, ValueError):
        return None


def write_budget(home, sid, budget):
    path = budget_path(home, sid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".new", "w", encoding="utf-8") as f:
        json.dump(budget, f)
    os.replace(path + ".new", path)


def last_reply(path):
    """An agent's last assistant entry, or None."""
    last = None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"assistant"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("type") == "assistant":
                    last = e
    except OSError:
        pass
    return last


def finished(path):
    """Whether an agent's transcript ends as one that is done: its last reply calls no tool, or only hands its report
    back. A message then starts it again; to one still working, a message is only read. A reply's text is written before
    its tool calls, as a line of its own: only why the reply stopped tells that line from an agent's last."""
    message = (last_reply(path) or {}).get("message") or {}
    content = message.get("content")
    calls = [b.get("name") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"] \
        if isinstance(content, list) else []
    return all(name == "SubagentHandback" for name in calls) if calls else message.get("stop_reason") not in (None, "", "tool_use")


def running(path, now):
    """Whether an agent is still working: not done, not stopped (its meta file then says finished), not long quiet."""
    try:
        wrote = os.path.getmtime(path)
        if now - wrote > QUIET_S:
            return False
        if agent_meta(path).get("finished") is True and os.path.getmtime(path[:-len(".jsonl")] + ".meta.json") >= wrote:
            return False
    except OSError:
        return False
    return not finished(path)


def kind_of(what):
    """What makes two agents alike in cost: their type and model; and, for the built-in agents that take any task, the
    description up to its first comma, without numbers ("Full check, case P01" and "Full check, case K04" are one kind).
    what: an Agent call's input, or an agent's meta file."""
    agent = str(what.get("agentType") or what.get("subagent_type") or "general-purpose")
    task = " ".join(w for w in str(what.get("description") or "").split(",")[0].lower().split()
                    if not any(c.isdigit() for c in w)) if agent in BUILT_IN else ""
    return agent, str(what.get("model") or ""), task


def expected(kind, done):
    """What one more agent of this kind is expected to cost: what nine in ten of those that finished in this session
    cost or less; for a kind with none, EXPECT. done: {kind: [dollars]}."""
    known = sorted(done.get(kind) or [])
    if known:
        return known[min(len(known) - 1, int(0.9 * len(known)))]
    return next((usd for name, usd in EXPECT.items() if name in kind[1]), EXPECT_OTHER)


def woken(transcript, tool_name, tool_input):
    """The transcript of the finished agent that a SendMessage starts again, else None: a message to another session,
    or to an agent still working (to stop it, say), starts none."""
    to = str((tool_input or {}).get("to") or "").split(" [")[0].strip() if tool_name == "SendMessage" else ""
    for p in agent_files(transcript) if to else []:
        if to in (os.path.basename(p)[len("agent-"):-len(".jsonl")], agent_meta(p).get("name")):
            return p if finished(p) else None
    return None


def waiting_on(transcript, caller):
    """The files of the agent making a call and of those that started it: none can finish before the call does."""
    kin = []
    while caller and f"agent-{caller}.jsonl" not in kin:
        kin.append(f"agent-{caller}.jsonl")
        caller = next((agent_meta(p).get("parentAgentId") for p in agent_files(transcript) if p.endswith(os.sep + kin[-1])), None)
    return kin


def outlook(transcript, starts, now):
    """What this session's agents at work are still expected to cost: ([(name, dollars)], {kind: [dollars of each that
    finished]}, the starts still worth keeping). starts: what the gate let through, each {"at", "id": the call's id,
    "kind"}, or for a finished agent started again {"at", "agent": its file, "base": its cost till then}. An agent is
    counted from the moment it is let through: its transcript can take most of a minute to appear."""
    done, at_work, waiting, seen, keep = {}, [], [], set(), []
    again = {s["agent"]: s for s in starts if s.get("agent")}
    for p in agent_files(transcript):
        meta, name, usd = agent_meta(p), os.path.basename(p), cost_of(p)[0]
        kind, start = kind_of(meta), again.get(name)
        seen.add(meta.get("toolUseId"))
        busy = running(p, now)
        if start and not busy and now - start["at"] < STARTING_S:  # told to go on, and no reply since
            busy = (seconds((last_reply(p) or {}).get("timestamp")) or 0) < start["at"]
        if busy:
            at_work.append((name, kind, usd - (start["base"] if start else 0)))
            if start:  # what it cost till then is what its kind costs
                keep.append(start)
                done.setdefault(kind, []).append(start["base"])
        elif usd:
            done.setdefault(kind, []).append(usd)
    for s in starts:
        if not s.get("agent") and s.get("id") not in seen and now - s["at"] < STARTING_S:
            waiting.append(("", tuple(s["kind"]), 0))
            keep.append(s)
    return [(name, max(0.0, expected(kind, done) - so_far)) for name, kind, so_far in at_work + waiting], done, keep


def spent_text(budget, cost):
    return (f"this {budget.get('technique', 'run')} run has spent ${cost['total']:.2f} of its ${budget['limit_usd']:.2f} "
            f"limit at API list prices (the session ${cost['session']:.2f}, its agents ${cost['agents']:.2f})")


def opened(budget):
    return dt.datetime.fromtimestamp(budget["started"]).strftime("%d %B at %I:%M %p").replace(" 0", " ").lstrip("0")


def gate(home, sid, transcript, tool, tool_name="Agent", tool_input=None, call_id=None, caller=None, lock=None, now=None):
    """The PreToolUse answer when a session with an open limit starts an agent, or a finished one again: refuse past the
    limit, and while the agents at work could take it past; tell it from WARN_AT on, else None.
    call_id: this call's id; caller: the agent making it, if one is; lock: held while a start is judged and noted, so
    that of several started at once each counts those before it."""
    again = woken(transcript, tool_name, tool_input)
    if read_budget(home, sid) is None or (tool_name == "SendMessage" and again is None):
        return None
    with lock or contextlib.nullcontext():
        budget = read_budget(home, sid)
        if budget is None:
            return None
        now = time.time() if now is None else now
        cost = session_cost(transcript, budget["started"])
        said, limit = spent_text(budget, cost), budget["limit_usd"]
        if cost["total"] >= limit:
            return deny(
                f"Spending limit reached: {said}, opened {opened(budget)}. If that run is already finished, close it with "
                f"`python3 {tool} budget stop` and go on. Otherwise no agent starts, and no finished one starts again, until "
                "the user decides; agents already running go on. "
                "Tell the user what the run has found so far, what is left and about what it would cost, and ask whether to "
                f"raise the limit or stop. Only on their word: `python3 {tool} budget raise --limit <dollars>`, or "
                f"`python3 {tool} budget stop`.")
        at_work, done, keep = outlook(transcript, budget.get("starts") or [], now)
        kind = kind_of(agent_meta(again) if again else tool_input or {})
        one, rest = expected(kind, done), sum(usd for _, usd in at_work)
        kin = waiting_on(transcript, caller)
        # with none at work that it could wait for, one always may start
        if any(name not in kin for name, _ in at_work) and cost["total"] + rest + one > limit:
            return deny(
                f"Not yet: {said}. {at_work_text(at_work)}, and this "
                f"one about ${one:.2f}, which could pass the limit. The user needn't decide anything now: wait until some "
                "finish, then start this one again. What they really cost then replaces the estimate, so more may fit. "
                f"`python3 {tool} budget` shows where it stands. Don't raise the limit without the user's word.")
        start = {"at": now, "agent": os.path.basename(again), "base": cost_of(again)[0]} if again else \
            {"at": now, "id": call_id, "kind": kind}
        write_budget(home, sid, dict(budget, starts=keep + [start]))
    if cost["total"] >= WARN_AT * limit:
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext":
                                       f"agentops: {said}. Tell the user in one line; no new agent starts past the limit."}}
    return None


def at_work_text(at_work):
    n = len(at_work)
    return f"{n} agent{'' if n == 1 else 's'} at work, expected to cost about ${sum(usd for _, usd in at_work):.2f} more"


def deny(why):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": why}}
