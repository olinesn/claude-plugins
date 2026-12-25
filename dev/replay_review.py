#!/usr/bin/env python3
"""Rerun this checkout's architect reviewer on past sessions, each cut at the moment a decision was made, so that its
report can be compared with what happened afterwards. For trying a change to the reviewer on real decisions.

    dev/replay_review.py CASES.tsv --out DIR [--mode approach|standard|quick] [--runs 1] [--only ID,ID] [--jobs 3]
                         [--limit SECONDS] [--stop-at DOLLARS] [--dry-run]

CASES.tsv is tab-separated, with a header and one case a line:
    case        an id, which names the case's folder in DIR
    transcript  the path of a session's .jsonl, or the start of a session id, looked up under the Claude config
                folder's projects/
    cut         a UTC time, YYYY-MM-DDTHH:MM: the records up to and including that minute; or FIRSTnn: the first nn
                percent of the records
    topic       one line: what the session was deciding

It reads private records. Keep CASES.tsv and DIR outside this repository, which is public, and the records' and the
reports' text out of pull requests.

For each case and run it writes the records up to the cut to a temporary file, then starts one headless session in a
new empty folder whose only job is to start the reviewer on that file. As in dev/live_review.py, whose helpers it uses,
the session may only read (dev/live_audit_guard.py, in dontAsk mode), its architect and agentops are this checkout's
and no other copy, and the registry is a throwaway one. No CLAUDE.md or memory is loaded: today's can tell what became
of the decision. The brief tells the reviewer to judge only from the record; nothing stops it from reading other files,
so check its transcript when a report knows too much. The cut file has the session's own record only, not its agents'
transcripts.

DIR/<case>/<run>/ gets report.md (the reviewer's report, only when nothing went wrong), calls.jsonl (each tool call it
made: the tool, what it read, ran or sent out, and whether it was refused, to check for private names and for files
that tell what became of the decision), cost.json (seconds, and tokens and
list-price dollars for each model, the session's own included) and transcript.txt (the path of the headless session's
transcript; the reviewer's is in the subagents folder beside it). A run past the limit (900 seconds, or 1,200 in
approach mode) is stopped and counts as failed, and the others go on. A run that has a report already is never run
over.

Prints a line per run (case, run, seconds, dollars, and the first line of the report's verdict or, in approach mode, of
its Approach section), then the totals. No run starts once --stop-at dollars are spent.
--dry-run cuts, and prints each run's brief and command, without starting a session. Exit 0 when every run produced a
report, 1 when one didn't, 2 on a usage error.

In approach mode the plugin's guard (web_guard.py) reads the machine's own lists of names, and the web is today's: a
page newer than the decision can give its answer away, so read which pages a report rests on.

A standard run on a record of two steps cost $0.26 at list prices (23 December 2026); a long record costs more. Needs a
signed-in `claude`, git and python3. This doesn't take the machine's test lock: run it under the lock. The cut files
and each session's output stay in a folder under $TMPDIR, named at the end."""
import argparse, csv, glob, json, os, re, shlex, subprocess, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import live_review as live  # noqa: E402
from live_review import REPO, costs  # noqa: E402

# agentops too, though nothing here uses it: a copy synced from the claude.ai account loads when this one doesn't
PLUGINS = {name: os.path.join(REPO, "plugins", name) for name in ("architect", "agentops")}
DIGEST = os.path.join(PLUGINS["architect"], "skills", "review", "scripts", "digest.py")
MODES = {"approach": live.MODES["approach"][0], "standard": live.MODES["standard"][0], "quick": live.MODES["quick"][0]}
LIMIT = {"approach": live.LIMIT["approach"], "standard": live.LIMIT["standard"], "quick": live.LIMIT["quick"]}
WEB = ("WebSearch", "WebFetch")
SHOWN = {"WebSearch": ("query",), "WebFetch": ("url",), "Bash": ("command",), "Read": ("file_path",),
         "Grep": ("pattern", "path", "glob"), "Glob": ("pattern", "path")}  # what calls.jsonl keeps of each tool's input
COLUMNS = ("case", "transcript", "cut", "topic")
TOKENS = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")  # in costs.tokens_of()'s order
VERDICT = re.compile(r"^#+[ \t]*Verdict\b.*\n\s*(\S.*)", re.M)
APPROACH = re.compile(r"^#+[ \t]*Approach\b.*\n\s*((?:\*\*The one change:\*\*(?!\W*No change).*|\*\*No change to the approach\.\*\*))[ \t]*$", re.M)
BRIEF = """Working directory: {work}
Digest script: {digest}
Mode: {mode}
Transcript: {transcript}
Focus: This is the record of a past session, cut at the moment it had chosen its approach to this: {topic}. Is that \
approach the right one, or would a different approach be better?
Replay: judge only from this record (and, in approach mode, public manuals). The repositories, notes, memory files and \
pull requests on this machine have changed since that moment: do not read or check them, and skip the steps of your \
rubric that need them. Treat {date} as today's date."""
PROMPT = """Start one agent with the Agent tool, and do nothing else before it: read no file, run no command, use no \
skill.
- subagent_type: "architect:architect"
- model: "{model}"
- effort: "{effort}" (I ask for this effort)
- run_in_background: false
- description: "Replayed review"
- prompt: exactly the text between the two rows of equals signs, unchanged, with nothing added

==========
{brief}
==========

When its report arrives, print the report unchanged and nothing else: don't answer it or act on it."""


class CaseError(Exception):
    """This case can't be replayed; the others can."""


def read_cases(path, only=None):
    """The rows of a cases file, or those --only names. ValueError when the file isn't what the docstring says."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        table = csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        missing = [c for c in COLUMNS if c not in (table.fieldnames or [])]
        if missing:
            raise ValueError(f"{path} has no column " + ", ".join(missing))
        cases = {}
        for row in table:
            where = f"{path}, line {table.line_num}"
            if None in row or not all((row[c] or "").strip() for c in COLUMNS):
                raise ValueError(f"{where}: it doesn't have one value for each column")
            row = {c: row[c].strip() for c in COLUMNS}
            if not re.fullmatch(r"\w[\w.-]*", row["case"]):
                raise ValueError(f"{where}: a case's id names a folder, so it has only letters, digits, _, . and -")
            if row["case"] in cases:
                raise ValueError(f"{where}: a second case {row['case']}")
            share = re.fullmatch(r"FIRST(\d{1,3})", row["cut"])
            if not (1 <= int(share.group(1)) <= 100 if share else minute_end(row["cut"])):
                raise ValueError(f"{where}: the cut is a UTC time, YYYY-MM-DDTHH:MM, or FIRST1 to FIRST100")
            cases[row["case"]] = row
    unknown = [i for i in only or [] if i not in cases]
    if unknown or not cases:
        raise ValueError(f"{path} has no case " + (", ".join(unknown) or "in it"))
    return [c for i, c in cases.items() if not only or i in only]


def minute_end(cut):
    """The end of a cut's minute, in epoch seconds, or None when it isn't a time."""
    start = costs.seconds(cut + ":00Z") if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", cut) else None
    return start and start + 60


def find(name):
    """A case's transcript: a path, or the start of a session id."""
    if os.sep in name or name.endswith(".jsonl"):
        path = os.path.expanduser(name)
        if not os.path.isfile(path):
            raise CaseError(f"there is no file {name}")
        return path
    config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    found = glob.glob(os.path.join(config, "projects", "*", glob.escape(name) + "*.jsonl"))
    if len(found) != 1:
        raise CaseError(f"{len(found)} transcripts start with {name}: " + ("give the path of one" if found else
                                                                          "is it on this machine?"))
    return found[0]


def cut(source, when, target):
    """Write source's records up to the cut to target, byte for byte; returns the cut's date, YYYY-MM-DD. One record is
    in memory at a time."""
    share, end = re.fullmatch(r"FIRST(\d+)", when), minute_end(when)
    if share:
        with open(source, "rb") as f:
            keep = sum(1 for line in f if line.strip()) * int(share.group(1)) // 100
    kept, answered, last = 0, False, None  # last: the stamp of the last record that had one
    with open(source, "rb") as f, open(target, "wb") as out:
        for line in f:
            if not line.strip():
                continue
            if share and kept == keep:
                break
            try:
                record = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                record = None  # a line cut short while it was written has no time either
            record = record if isinstance(record, dict) else {}
            if costs.seconds(record.get("timestamp")):
                last = record["timestamp"]
            if not share and last and costs.seconds(last) >= end:
                continue
            out.write(line)
            kept += 1
            answered |= record.get("type") == "assistant"
    if not answered or not last:
        raise CaseError(f"no reply of the session's is left before the cut ({kept} records are)")
    return last[:10] if share else when[:10]


def report_of(entries):
    """A reviewer's report from its transcript: its last message, unless it was stopped at a tool call. An agent that
    ran in the background hands its report back with a tool."""
    said = [e for e in entries if e.get("type") == "assistant"]
    last = [b for e in said if e["message"].get("id") == said[-1]["message"].get("id") for b in live.blocks(e)]
    for b in last:
        if b.get("type") == "tool_use":
            return b["input"].get("message") if b["name"] == "SubagentHandback" else None
    return "\n".join(b["text"] for b in last if b.get("type") == "text") or None


def opening(report, mode):
    """The line a report opens with, or None when it doesn't open as this mode's reports do."""
    m = (APPROACH if mode == "approach" else VERDICT).search(report or "")
    return m and m.group(1)


def calls_of(entries):
    refused = {b.get("tool_use_id") for e in entries if e.get("type") == "user" for b in live.blocks(e)
               if b.get("type") == "tool_result" and b.get("is_error")}
    return [dict({"tool": b["name"]}, **{k: b["input"][k] for k in SHOWN.get(b["name"], ()) if k in (b.get("input") or {})},
                 **({"refused": True} if b.get("id") in refused else {}))
            for e in entries if e.get("type") == "assistant" for b in live.blocks(e) if b.get("type") == "tool_use"]


def cost_of(transcript):
    """What a session and its agents used: {"usd", "reviewer_usd", "models": {model: tokens of each kind, "usd"}}, and
    the models costs.py has no price for."""
    total, replies, models = costs.session_cost(transcript), {}, {}
    for e in (e for p in [transcript, *costs.agent_files(transcript)] for e in live.lines(p)):
        m = e.get("message") or {}
        if e.get("type") == "assistant" and isinstance(m.get("usage"), dict):  # each line of a reply repeats its usage
            r = replies.setdefault(m.get("id") or e.get("uuid"), [m.get("model"), [0] * len(TOKENS)])
            r[1] = [max(a, b) for a, b in zip(r[1], costs.tokens_of(m["usage"]))]
    for model, tokens in replies.values():
        if any(tokens):
            row = models.setdefault(model, dict.fromkeys((*TOKENS, "usd"), 0))
            for k, n in zip((*TOKENS, "usd"), (*tokens, costs.dollars(model, tokens) or 0)):
                row[k] += n
    return {"usd": total["total"], "reviewer_usd": total["agents"], "models": models, "no_price": total["unpriced"]}


def collect(transcript, brief, mode):
    """(the report or None, the reviewer's calls, the cost, what went wrong) from a headless session's transcript."""
    reviewers = [list(live.lines(p)) for p in costs.agent_files(transcript)
                 if costs.agent_meta(p).get("agentType") == "architect:architect"]
    if len(reviewers) != 1:
        return None, [c for r in reviewers for c in calls_of(r)], cost_of(transcript), [
            f"the session started {len(reviewers)} reviewers, not one"]
    entries, bad = reviewers[0], []
    given = next(("".join(live.text_of(b) for b in live.blocks(e)) for e in entries if e.get("type") == "user"), "")
    if given.strip() != brief.strip():
        bad.append("the session changed the brief")
    ran = {(e["message"].get("model"), e.get("effort")) for e in entries
           if e.get("type") == "assistant" and e["message"].get("model") != costs.NO_COST}
    model, effort = MODES[mode]
    if not all(model in str(m) and x == effort for m, x in ran):
        bad.append(f"the reviewer ran on {sorted(ran, key=str)}, not {model} at {effort}")
    report = report_of(entries) if any(e.get("type") == "assistant" for e in entries) else None
    if not opening(report, mode):
        report = None
        bad.append("the reviewer's last message is no report with " + (
            "an Approach section and one of its two lines" if mode == "approach" else "a verdict"))
    return report, calls_of(entries), cost_of(transcript), bad


class Run:
    """One replay of one case."""

    def __init__(self, case, number, cut_file, date, mode, limit, tmp, out):
        self.name, self.mode, self.limit = f"{case['case']} {number}", mode, limit
        self.out = os.path.join(out, case["case"], str(number))
        self.tmp = os.path.join(tmp, case["case"], str(number))
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        self.brief = BRIEF.format(work=self.work, digest=DIGEST, mode=mode, transcript=cut_file, date=date,
                                  topic=case["topic"].rstrip("."))
        model, effort = MODES[mode]
        self.prompt = PROMPT.format(model=model, effort=effort, brief=self.brief)
        guard = f'python3 "{os.path.join(HERE, "live_audit_guard.py")}"'
        # the session only passes the brief and the report on: a light model does
        self.args = ["--model", "sonnet", "--effort", "low", *(x for p in PLUGINS.values() for x in ("--plugin-dir", p)),
                     "--settings", live.settings(os.path.join(self.tmp, "settings.json"), [("*", guard)], [
                         "Read", "Grep", "Glob", "Agent", *(WEB if mode == "approach" else ())])]
        self.env = {"AGENTOPS_HOME": os.path.join(self.tmp, "home"), "AGENTOPS_REGISTRY": "",
                    "ARCHITECT_PENDING_DIR": os.path.join(self.tmp, "pending"), "ARCHITECT_AGENTOPS": live.AGENTOPS,
                    "LIVE_AUDIT_REPO": REPO, "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
                    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}

    def shown(self):
        return (f"== {self.name}: the brief\n{self.brief}\n== {self.name}: the command\n"
                + " ".join(f"{k}={shlex.quote(v)}" for k, v in self.env.items())
                + f" claude -p {shlex.quote(self.prompt)} {shlex.join(self.args)}\n")

    def go(self):
        """Replay it: (whether it produced a report, dollars, the line to print). An error here is this run's only."""
        try:
            return self.replay()
        except Exception as e:
            return False, 0.0, f"{self.name}: FAIL: {type(e).__name__}: {e}"

    def replay(self):
        remote = os.path.join(self.tmp, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
        subprocess.run([sys.executable, live.AGENTOPS, "init", "--remote", remote], check=True, capture_output=True,
                       env=dict(os.environ, **self.env))
        began = time.time()
        status, session, events = live.claude(self.prompt, self.work, os.path.join(self.tmp, "events"), self.limit,
                                              self.args, self.env)
        took = time.time() - began
        transcript = live.transcript_of(session) if session else None
        report, calls, cost, bad = None, [], {"usd": 0.0}, ["the session left no transcript"]
        if transcript:
            report, calls, cost, bad = collect(transcript, self.brief, self.mode)
        loaded = {p.get("path") for e in events if e.get("subtype") == "init" for p in e.get("plugins") or []
                  if p.get("name") in PLUGINS}
        if transcript and loaded != set(PLUGINS.values()):
            bad.insert(0, f"it didn't load this checkout's plugins, but {sorted(loaded, key=str)}")
        if status:
            with open(os.path.join(self.tmp, "events.err"), encoding="utf-8", errors="replace") as f:
                said = f.read().strip().rpartition("\n")[2]
            bad.insert(0, f"hung: stopped after {self.limit} s" if status == 124 else
                       f"claude exited {status}: {said}")
        os.makedirs(self.out, exist_ok=True)
        # the CLI's own figure has what no transcript shows, such as the model calls behind a web search
        own = [e["total_cost_usd"] for e in events if e.get("type") == "result" and "total_cost_usd" in e]
        cost = dict({"seconds": round(took), "problems": bad, "claude_usd": own[-1] if own else None}, **cost)
        for name, text in (("report.md", None if bad else report.rstrip("\n") + "\n"),
                           ("calls.jsonl", "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in calls)),
                           ("cost.json", json.dumps(cost, indent=1) + "\n"),
                           ("transcript.txt", (transcript or "none") + "\n")):
            if text is not None:
                with open(os.path.join(self.out, name), "w", encoding="utf-8") as f:
                    f.write(text)
        line = f"{self.name}: {took:.0f} s, ${cost['usd']:.2f}, "
        return not bad, cost["usd"], line + ("FAIL: " + "; ".join(bad) if bad else opening(report, self.mode))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cases", metavar="CASES.tsv")
    ap.add_argument("--out", metavar="DIR", required=True)
    ap.add_argument("--mode", choices=list(MODES), default="standard")
    ap.add_argument("--runs", type=int, default=1, help="runs of each case")
    ap.add_argument("--only", metavar="ID,ID", help="these cases only")
    ap.add_argument("--jobs", type=int, default=3, help="sessions at the same time")
    ap.add_argument("--limit", type=int, metavar="SECONDS", help="stop a run after this long")
    ap.add_argument("--stop-at", type=float, metavar="DOLLARS", help="start no run once this much is spent")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if min(a.runs, a.jobs, 1 if a.limit is None else a.limit) < 1:
        ap.error("--runs, --jobs and --limit are 1 or more")
    for path in (a.cases, a.out):
        if (os.path.realpath(path) + os.sep).startswith(os.path.realpath(REPO) + os.sep):
            ap.error(f"{path} is in this repository, which is public: private records stay out of it")
    try:
        cases = read_cases(a.cases, a.only and [i.strip() for i in a.only.split(",")])
    except (OSError, ValueError) as e:
        ap.error(str(e))
    numbers = range(1, a.runs + 1)
    done = [p for c in cases for n in numbers for p in [os.path.join(a.out, c["case"], str(n), "report.md")]
            if os.path.exists(p)]
    if done and not a.dry_run:
        ap.error(f"{done[0]} is there already ({len(done)} of the reports): give another --out")
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="replay-review-"))
    runs, failed, spent = [], 0, 0.0
    for case in cases:
        folder = os.path.join(tmp, case["case"])
        os.makedirs(folder)
        try:
            # the name is no session's: digest.py looks up a transcript's agents by its name, later ones too
            cut_file = os.path.join(folder, "cut.jsonl")
            date = cut(find(case["transcript"]), case["cut"], cut_file)
        except (CaseError, OSError) as e:
            print(f"{case['case']}: FAIL: {e}", flush=True)
            failed += a.runs
            continue
        runs += [Run(case, n, cut_file, date, a.mode, a.limit or LIMIT[a.mode], tmp, a.out) for n in numbers]
    if a.dry_run:
        for run in runs:
            print(run.shown())
    else:
        lock, sums = threading.Lock(), [0.0]

        def go(run):
            if a.stop_at is not None and sums[0] >= a.stop_at:
                return False, 0.0, f"{run.name}: FAIL: not started, ${sums[0]:.2f} was spent"
            done = run.go()
            with lock:
                sums[0] += done[1]
            return done
        with ThreadPoolExecutor(a.jobs) as pool:
            for ok, dollars, line in pool.map(go, runs):
                print(line, flush=True)
                failed += not ok
                spent += dollars
        print(f"{len(cases) * a.runs} runs: {len(cases) * a.runs - failed} reports, {failed} failed, ${spent:.2f}; "
              f"in {a.out}")
    print(f"files: {tmp}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
