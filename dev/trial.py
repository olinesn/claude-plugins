#!/usr/bin/env python3
"""Run a series of headless Claude agents and score each, holding the machine's test lock only while a test runs.

    dev/trial.py SERIES.json --out DIR [--owner NAME] [--only NAME,NAME] [--jobs 3] [--stop-at DOLLARS]
                 [--max-wait MINUTES] [--hold-rig]

The series itself takes no lock, so start it without `rig.sh run`. Each test, build or run like CI's, whether an agent
starts it or the scoring does, waits in line for the lock (`~/sleap-bench/rig.sh run`): dev/trial_rig.py says how, and what
counts as one. A series that held the lock from start to finish kept it while its agents were thinking (27 and 28 December
2026: one held it for 70 minutes).

The series has one place in line. When it gets the lock, all of its tests that wait then run side by side, those that come in
the next two minutes join them, and the lock goes back when they have ended. So a hold lasts at most two minutes longer than
its longest test, and no other session's run is ever beside them. Waiting brings tests together, so expect as many at the same
moment as there are agents at work (--jobs), and more with agents that have helpers: fewer jobs for heavy test suites.

Each hold begins with rig.py waiting, with the lock in hand, for the machine to be quiet (10 s on average on 28 December,
but 4 minutes while macOS was analysing photos). Agents that hardly think may hold the lock no shorter this way than from
start to finish. The last lines give both figures.

SERIES.json is {"defaults": {...}, "agents": [{...}, ...]}. An agent has the defaults' values and its own:
    name          its folder's name in DIR; letters, digits, _, . and -
    prompt        what it is asked
    folder        a folder to copy for it to work in (from SERIES.json's folder); without one it starts in an empty one
    model, effort, budget    for `claude`; sonnet, medium and 1 (dollars) when not given
    limit         seconds of its own time, 900 when not given: it is stopped after that. Waiting in line doesn't count
    args          more arguments for `claude`, such as ["--plugin-dir", "/path/of/a/plugin"]
    settings      Claude Code settings. Without them it may read, edit and run commands in Claude Code's sandbox: it
                  writes only in its own folder, and its commands have no network
    env           environment variables
    score         a shell command that says whether it did well: exit 0 is a pass. It runs in the agent's folder once the
                  agent has ended, with TRIAL_OUT naming its folder in DIR
    score_limit   seconds for that command, 600 when not given; waiting in line doesn't count
    score_lock    true or false: whether scoring takes the lock, where the command doesn't show it

DIR/<name>/ gets prompt.txt, events.jsonl, answer.md, err.txt, score.txt and result.json, DIR/rig/ each hold's log,
and DIR/series.json the sums. An agent that has a result.json there is never run over. The agents' folders stay under
$TMPDIR, named in result.json.

Agents are started with none of the user's settings, CLAUDE.md or memory, and record in no registry. The user's own rig
hook therefore isn't there to refuse an agent's tests: it does so for any command that isn't `rig.sh run`, inside a rig
job too. An agent that ran `rig.sh run` by itself would spend its own time in line.

**What waiting costs an agent.** No time: the clock of `limit` stops while it waits, and a command's own time limit starts
when it has the lock. When several of an agent's helpers work at once and one of them waits, the agent counts as waiting, but not
while a test of its own has the lock. So a test that never ends keeps the lock no longer than its agent's `limit`.
A command that is to run in the background is waited for before the agent goes on. `budget` is `claude`'s own
--max-budget-usd, which counts dollars only, and waiting costs none by itself. But the prompt cache lasts an hour (Claude
Code 2.1.357), so after a longer wait the next reply pays for the whole conversation again, out of the same budget:
result.json says how many waits were that long. An agent that waits past --max-wait (180 minutes) for one test is told
that the test didn't run, and its run counts as failed.

--hold-rig is for a series about timing: the whole of it runs inside one `rig.sh run`, and nothing in it waits again.
Without it, take no times from a test: other work goes on between a series' tests, and a run's verdict can be wrong. Its
test is known as the job's by RIG_JOB alone, which macOS hides for its own programs, so their load counts as somebody
else's (four busy `yes` gave RIG_CONTAMINATED, four busy Pythons RIG_CLEAN).
--stop-at starts no agent whose budget, with what is spent and what the running ones may still spend, passes that sum.

Ask agents for few test runs, several tests in one command: each command waits in line. Prints a line per agent, then
how long the series took, how long it held the lock, and about how long it would have held it from start to finish. Exit 0
when every agent ran to its end and was scored, whatever the score; 1 when one didn't; 2 on a usage error. Needs a
signed-in `claude`. On a machine without the lock nothing waits."""
import argparse
import contextlib
import copy
import heapq
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import trial_rig  # noqa: E402

RIG = os.path.expanduser(os.environ.get("TRIAL_RIG") or "~/sleap-bench/rig.sh")
DEFAULTS = {"model": "sonnet", "effort": "medium", "budget": 1.0, "limit": 900, "args": [], "env": {}, "score_limit": 600}
KNOWN = {*DEFAULTS, "name", "prompt", "folder", "settings", "score", "score_lock"}
GRACE = 5  # seconds between asking a process to end and killing it
LEFT_S = 600  # how long what a test left in the background may keep the lock
CACHE_S = 3600  # how long the prompt cache of a headless session lasts
POLL = 0.2
JOB_EXIT = re.compile(r"^(\d\d):(\d\d):(\d\d) job exit -?\d+", re.M)
VERDICT = re.compile(r"^\d\d:\d\d:\d\d (RIG_[A-Z_]+)\b", re.M)


class SeriesError(Exception):
    """The series file asks for something that can't be done."""


def read_series(path, only=None):
    """The agents of a series file, each with the defaults' values, or those --only names."""
    with open(path, encoding="utf-8") as f:
        given = json.load(f)
    if not isinstance(given, dict) or not isinstance(given.get("agents"), list):
        raise SeriesError(f'{path} is not {{"defaults": {{...}}, "agents": [...]}}')
    agents = {}
    for own in given["agents"]:
        a = {**DEFAULTS, **(given.get("defaults") or {}), **own}
        name = str(a.get("name") or "")
        if not re.fullmatch(r"\w[\w.-]*", name) or name in ("rig", "series.json"):
            raise SeriesError(f"{name!r} can't be an agent's name: it names a folder")
        if name in agents:
            raise SeriesError(f"two agents are called {name}")
        if set(a) - KNOWN:
            raise SeriesError(f"{name}: unknown: " + ", ".join(sorted(set(a) - KNOWN)))
        if not a.get("prompt"):
            raise SeriesError(f"{name} has no prompt")
        if "--setting-sources" in a["args"]:
            raise SeriesError(f"{name}: --setting-sources would bring the user's rig hook, which refuses an agent's tests")
        allowed = ((a.get("settings") or {}).get("permissions") or {}).get("allow") or []
        if "Bash" not in allowed and any(str(rule).startswith("Bash(") for rule in allowed):
            raise SeriesError(f"{name}: its settings allow only some commands (Bash(...)). A test that waits for the lock is "
                              'started by another command, which they would refuse: allow "Bash"')
        if a.get("folder"):
            a["folder"] = os.path.join(os.path.dirname(os.path.abspath(path)), os.path.expanduser(a["folder"]))
            if not os.path.isdir(a["folder"]):
                raise SeriesError(f"{name}: there is no folder {a['folder']}")
        agents[name] = a
    missing = [n for n in only or [] if n not in agents]
    if missing or not agents:
        raise SeriesError(f"{path} has no agent " + (", ".join(missing) or "in it"))
    return [a for n, a in agents.items() if not only or n in only]


def read_log(text, since):
    """(seconds a run held the lock, the verdict) from a <tag>.rig.log and when the lock was taken. The seconds are None
    when the log has no end of a job: rig.py was stopped before."""
    ends, verdicts = JOB_EXIT.findall(text), VERDICT.findall(text)
    held = None
    if ends and since is not None:
        day = time.localtime(since)
        end = time.mktime((*day[:3], *(int(x) for x in ends[-1]), 0, 0, -1))
        held = end - since if end >= since - 1 else end + 86400 - since  # past midnight
    return None if held is None else max(held, 0.0), verdicts[-1] if verdicts else "no verdict"


def together(seconds, jobs):
    """How long these runs take when `jobs` of them go at a time, in this order."""
    free = [0.0] * jobs
    for s in seconds:
        heapq.heappush(free, heapq.heappop(free) + s)
    return max(free)


def minutes(seconds):
    s = round(seconds)
    return f"{s} s" if s < 60 else f"{s // 60} min {s % 60:02d} s" if s < 3600 else f"{s // 3600} h {s % 3600 // 60:02d} min"


def end(process):
    """End a process and what it started."""
    for sig, wait in ((signal.SIGTERM, GRACE), (signal.SIGKILL, None)):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):  # macOS refuses a signal to a group with only a zombie left
            pass
        try:
            process.wait(wait)
        except subprocess.TimeoutExpired:
            continue


class Line:
    """One agent's tests in line for the lock, and how long it has waited."""

    def __init__(self, series, name):
        self.series, self.name, self.runs = series, name, {}  # runs: a row for each test, by its path in the mailbox
        self.box = os.path.join(series.box, name)
        os.makedirs(self.box)
        self.total, self.since = 0.0, None  # seconds waited so far, and when the present wait began

    def look(self, now):
        """See what the agent has asked for and what it was told since the last look; returns the seconds it has waited."""
        self.new(now)
        self.series.place.look()
        waiting = False
        for path, run in self.runs.items():
            if run["waited"] is not None or run["gave_up"]:
                continue
            if now - run["asked"] > self.series.max_wait:
                trial_rig.once(path + ".answer", {"no": f"the test lock wasn't free within {minutes(self.series.max_wait)}"})
            said = trial_rig.said(path + ".answer")
            if said is None:
                waiting = True
            elif "no" in said:
                run["gave_up"] = said["no"]
            else:
                run.update(waited=now - run["asked"], hold=said["hold"])
        # with a test of its own under the lock the agent is at work: one that never ends must meet the agent's limit
        waiting = waiting and not any(r["waited"] is not None and not os.path.exists(p + ".done") for p, r in self.runs.items())
        if waiting and self.since is None:
            self.since = now
        elif not waiting and self.since is not None:
            self.total, self.since = self.total + now - self.since, None
        return self.total + (now - self.since if self.since is not None else 0)

    def new(self, now):
        for file in sorted(os.listdir(self.box)):
            path = os.path.join(self.box, file[:-len(".asked")])
            if file.endswith(".asked") and path not in self.runs:
                self.runs[path] = {"tag": f"{self.name}-{os.path.basename(path)}", "asked": now, "waited": None, "hold": None,
                                   "gave_up": None}

    def close(self):
        """The agent has ended: end what it left behind, and wait for nothing more. Returns a row for each test."""
        self.look(self.series.clock.monotonic())
        rows = []
        for path, run in self.runs.items():
            trial_rig.once(path + ".answer", {"no": "the agent had ended"})  # nobody waits for it any more
            stop_test(path)
            trial_rig.put(path + ".left", "")
            with open(path + ".json", encoding="utf-8") as f:
                rows.append({"tag": run["tag"], "command": json.load(f)["command"], "waited": run["waited"], "hold": run["hold"],
                             "gave_up": run["gave_up"]})
        return rows


class Place:
    """The series' one place in line for the lock, for all of its tests that wait. What a hold does with it is
    trial_rig.Hold's; whether the series is in line is decided here, under one guard, whichever agent looks."""

    def __init__(self, series):
        self.series, self.guard, self.holds = series, threading.Lock(), []

    def look(self):
        """Be in line while a test waits that the present hold no longer takes, and not otherwise."""
        with self.guard:
            last = self.holds[-1] if self.holds else None
            # in this order: a hold writes .took first, answers nobody after .full, and ends last
            ended = last is None or last["rig"].poll() is not None
            took = last is None or os.path.exists(last["path"] + ".took")
            full = ended or os.path.exists(last["path"] + ".full")
            waiting = trial_rig.waiting(self.series.box)
            if ended and not took:
                trial_rig.once(last["path"] + ".took", {})
                for path in waiting:
                    trial_rig.once(path + ".answer", {"no": f"rig.sh ended without the lock (exit {last['rig'].poll()})"})
            elif waiting and full:
                tag = next(t for t in (f"tests-{n:03d}" for n in itertools.count(len(self.holds) + 1))
                           if not os.path.exists(os.path.join(self.series.logs, t + ".out")))
                path = os.path.join(self.series.box, tag)
                self.holds.append({"tag": tag, "path": path, "rig": self.series.queue(tag, path)})
            elif not waiting and not took:
                self.leave(last)

    def leave(self, hold):
        """Get out of line, unless the lock has just come."""
        if trial_rig.once(hold["path"] + ".took", {}):
            hold["rig"].terminate()

    def close(self):
        """The series is over: get out of line. Returns a row for each time it had the lock."""
        rows = []
        for hold in self.holds:
            self.leave(hold)
            try:
                hold["rig"].wait(2 * trial_rig.AFTER_S)
            except subprocess.TimeoutExpired:
                hold["rig"].terminate()
                hold["rig"].wait()
            since = trial_rig.said(hold["path"] + ".took").get("since")
            log = os.path.join(self.series.logs, hold["tag"] + ".rig.log")
            if since is not None and os.path.exists(log):
                with open(log, encoding="utf-8") as f:
                    held, verdict = read_log(f.read(), since)
                rows.append({"tag": hold["tag"], "held": held, "verdict": verdict})
        return rows


def stop_test(path):
    """End a test whose agent has ended, and give the lock back. The agent's shell wrote the process id, so it counts only
    when that process runs this job's command."""
    if not os.path.exists(path + ".done"):
        pid = trial_rig.shell_of(path)
        said = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout if pid else ""
        if path in said:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGTERM)
        trial_rig.put(path + ".done", "")


class Series:
    """The agents' side of the lock, and the money. clock and popen are the real ones except in tests."""

    def __init__(self, out, owner="agent-trials", max_wait=10800, stop_at=None, whole=False, clock=time,
                 popen=subprocess.Popen):
        self.out, self.owner, self.max_wait, self.stop_at = os.path.abspath(out), owner, max_wait, stop_at
        self.clock, self.popen, self.stopped = clock, popen, threading.Event()
        self.locks = not whole and os.path.isfile(RIG)
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="work-"))  # an agent sees its folder's path: a plain name
        self.box, self.logs = os.path.join(self.tmp, "line"), os.path.join(self.out, "rig")
        os.makedirs(self.box)
        os.makedirs(self.logs, exist_ok=True)
        trial_rig.put(os.path.join(self.box, "runner"), str(os.getpid()))
        # a copy: the checkout can change while the agents run, and their sandbox may not read it
        self.helper = shutil.copy(trial_rig.__file__, os.path.join(self.box, "trial_rig.py"))
        self.money, self.spent, self.aside = threading.Lock(), 0.0, 0.0
        self.place = Place(self)

    def queue(self, tag, path):
        """Get in line for the lock."""
        env = {k: v for k, v in os.environ.items() if k != "RIG_JOB"}
        with open(os.path.join(self.logs, tag + ".out"), "w") as f:
            return self.popen([RIG, "run", "--log-dir", self.logs, self.owner, tag, "--", sys.executable, self.helper, "hold",
                               path, str(LEFT_S)], stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, env=env,
                              start_new_session=True)

    def follow(self, process, line, limit):
        """Wait for a process while its tests take their turns: (why it was stopped or "", its own seconds, the seconds it
        waited in line)."""
        began = self.clock.monotonic()
        before = line.look(began)
        while True:
            ended = process.poll() is not None
            now = self.clock.monotonic()
            waited = line.look(now) - before
            own = now - began - waited
            why = "" if ended else "the series was stopped" if self.stopped.is_set() else (
                f"hung: stopped after {limit} s of its own time" if own >= limit else None)
            if why is not None:
                if why:
                    end(process)
                return why, own, waited
            self.clock.sleep(POLL)

    def settings(self, agent, work, line):
        """The agent's settings, with the hook that sends its tests to the lock."""
        s = copy.deepcopy(agent.get("settings")) or {
            "permissions": {"allow": ["Bash", "Read", "Edit", "Write", "Grep", "Glob", "Skill", "Agent", "TaskOutput"]},
            "sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
                        "filesystem": {"allowWrite": [work]}, "network": {"allowedDomains": []}}}
        if self.locks:
            if (s.get("sandbox") or {}).get("enabled"):
                s["sandbox"].setdefault("filesystem", {}).setdefault("allowWrite", []).append(line.box)
            s.setdefault("hooks", {}).setdefault("PreToolUse", []).append({"matcher": "Bash", "hooks": [{
                "type": "command", "timeout": int(self.max_wait) + 300, "command": " ".join(trial_rig.quoted(x) for x in (
                    sys.executable, self.helper, "hook", line.box))}]})
        return s

    def env(self, agent, home):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_CODE_SESSION", "CLAUDECODE", "AGENTOPS",
                                                                      "ARCHITECT", "CONDUCTOR"))}
        e.update(CLAUDE_CODE_DISABLE_CLAUDE_MDS="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", AGENTOPS_HOME=home,
                 AGENTOPS_REGISTRY="", CONDUCTOR_HOME=os.path.join(home, "conductor"))
        e.update({k: str(v) for k, v in agent["env"].items()})
        return e

    def agent(self, agent):
        """Run one agent and score it: its result, which is also in its folder."""
        with self.money:
            if self.stopped.is_set() or self.stop_at is not None and (
                    self.spent + self.aside + agent["budget"] > self.stop_at + 1e-9):
                return {"name": agent["name"], "ran": False, "why": "not started: the series was stopped"
                        if self.stopped.is_set() else f"not started: ${self.spent:.2f} spent, ${self.aside:.2f} set aside"}
            self.aside += agent["budget"]
        try:
            r = self.run(agent)
        except Exception as e:  # this agent's only: the others go on
            r = {"name": agent["name"], "ran": False, "why": f"{type(e).__name__}: {e}"}
        with self.money:
            self.aside -= agent["budget"]
            self.spent += r.get("usd") or 0
        return r

    def run(self, agent):
        name = agent["name"]
        out, top = os.path.join(self.out, name), os.path.join(self.tmp, name)
        work = os.path.join(top, "work")
        os.makedirs(out, exist_ok=True)
        os.makedirs(top)
        if agent.get("folder"):
            shutil.copytree(agent["folder"], work, symlinks=True)
        else:
            os.makedirs(work)
        line = Line(self, name)
        settings = os.path.join(top, "settings.json")
        with open(settings, "w") as f:
            json.dump(self.settings(agent, work, line), f, indent=1)
        with open(os.path.join(out, "prompt.txt"), "w", encoding="utf-8") as f:
            f.write(agent["prompt"])
        began = self.clock.monotonic()
        with open(os.path.join(out, "prompt.txt"), encoding="utf-8") as asked, \
                open(os.path.join(out, "events.jsonl"), "w") as events, open(os.path.join(out, "err.txt"), "w") as err:
            process = self.popen(
                ["claude", "-p", "--model", agent["model"], "--effort", agent["effort"], "--setting-sources", "",
                 "--strict-mcp-config", "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk",
                 "--max-budget-usd", str(agent["budget"]), "--settings", settings, *agent["args"]],
                cwd=work, env=self.env(agent, os.path.join(top, "home")), stdin=asked, stdout=events, stderr=err,
                start_new_session=True)
            why, own, waited = self.follow(process, line, agent["limit"])
        rows = line.close()
        said, session = {}, None
        with open(os.path.join(out, "events.jsonl"), encoding="utf-8", errors="replace") as f:
            for text in f:
                try:
                    e = json.loads(text)
                except ValueError:
                    continue
                session = session or e.get("session_id")
                said = e if e.get("type") == "result" else said
        if not why and (process.poll() or said.get("subtype") != "success"):
            why = f"claude exited {process.poll()}: {said.get('subtype') or 'no result'}"
        why = why or next((f"a test didn't run: {r['gave_up']}" for r in rows if r["gave_up"]), "")
        with open(os.path.join(out, "answer.md"), "w", encoding="utf-8") as f:
            f.write(str(said.get("result") or ""))
        r = {"name": name, "ran": not why, "why": why, "seconds": own, "waited": waited, "usd": self.cost(said, session),
             "session": session, "work": work, "passed": None, "score_seconds": 0.0, "score_waited": 0.0}
        if agent.get("score") and not self.stopped.is_set():
            rows += self.score(agent, work, out, r)
        r.update(took=self.clock.monotonic() - began, locked=rows,
                 long_waits=sum((x["waited"] or 0) > CACHE_S for x in rows if not x["tag"].startswith(name + ".score-")))
        with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
            json.dump(r, f, indent=1)
        return r

    def score(self, agent, work, out, r):
        """Run the agent's score command, in line for the lock when it is a test. Fills in the result; returns its rows."""
        command, limit, line = agent["score"], agent["score_limit"], Line(self, agent["name"] + ".score")
        lock = agent.get("score_lock")
        if lock is None:
            lock = trial_rig.judge({"tool_name": "Bash", "cwd": work, "tool_input": {"command": command}})[0] == "lock"
        if lock and self.locks:
            path = trial_rig.new_job(line.box, {"command": command})
            trial_rig.put(path + ".asked", "")
            while not trial_rig.said(path + ".answer") and not self.stopped.is_set():
                self.clock.sleep(POLL)
                r["score_waited"] = line.look(self.clock.monotonic())
            heard = trial_rig.said(path + ".answer") or {}
            command = trial_rig.wrapped(command, path, heard["job"]) if "job" in heard else None
        why = "" if command else "the series was stopped"
        if command:
            env = dict(os.environ, **{k: str(v) for k, v in agent["env"].items()}, TRIAL_OUT=out)
            with open(os.path.join(out, "score.txt"), "w") as f:
                process = self.popen([sys.executable, os.path.join(HERE, "time_limit.py"), str(int(limit)), "bash", "-c", command],
                                     cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                                     start_new_session=True)
                why, r["score_seconds"], _ = self.follow(process, line, limit + 60)
            why = why or (f"scoring took more than {limit} s" if process.poll() == 124 else "")
        rows = line.close()
        why = next((x["gave_up"] for x in rows if x["gave_up"]), why)
        if why:
            r.update(ran=False, why="; ".join(x for x in (r["why"], f"not scored: {why}") if x))
        else:
            r["passed"] = process.poll() == 0
        return rows

    def cost(self, said, session):
        """Dollars: `claude`'s own figure, or for an agent that was stopped, what its transcript adds up to."""
        if said.get("total_cost_usd") is not None:
            return said["total_cost_usd"]
        sys.path.insert(0, os.path.join(REPO, "plugins", "agentops", "skills", "ops", "scripts"))
        import costs
        import live_review
        path = live_review.transcript_of(session) if session else None
        return costs.session_cost(path)["total"] if path else 0.0


def summary(results, took, jobs, holds):
    """The series' sums. holds is what Place.close returned."""
    ran = [r for r in results if "seconds" in r]
    rows = [x for r in ran for x in r["locked"]]
    return {"agents": len(results), "ran": sum(r["ran"] for r in results),
            "scored": sum(r.get("passed") is not None for r in results), "passed": sum(bool(r.get("passed")) for r in results),
            "usd": sum(r["usd"] for r in ran), "seconds": took, "holds": holds, "tests": sum(x["hold"] is not None for x in rows),
            "held": sum(x["held"] or 0 for x in holds), "waited": sum(r["waited"] + r["score_waited"] for r in ran),
            # the same agents under one lock: nobody waits in line, and their tests run side by side as they come
            "held_throughout": together([r["seconds"] + r["score_seconds"] for r in ran], jobs) if ran else 0.0}


def line_of(r):
    if "seconds" not in r:
        return f"{r['name']}: FAIL: {r['why']}"
    score = {None: "not scored", True: "passed", False: "didn't pass"}[r["passed"]]
    return (f"{r['name']}: {score}, {minutes(r['seconds'] + r['score_seconds'])} of its own, "
            f"{minutes(r['waited'] + r['score_waited'])} in line, ${r['usd']:.2f}, "
            f"{sum(x['hold'] is not None for x in r['locked'])} tests under the lock" + (f"; FAIL: {r['why']}" if r["why"] else ""))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("series", metavar="SERIES.json")
    ap.add_argument("--out", metavar="DIR", required=True)
    ap.add_argument("--owner", default="agent-trials", help="who the lock says holds it: your session's name")
    ap.add_argument("--only", metavar="NAME,NAME")
    ap.add_argument("--jobs", type=int, default=3, help="agents at the same time")
    ap.add_argument("--stop-at", type=float, metavar="DOLLARS")
    ap.add_argument("--max-wait", type=float, default=180, metavar="MINUTES")
    ap.add_argument("--hold-rig", action="store_true")
    a = ap.parse_args(argv)
    if a.jobs < 1 or a.max_wait <= 0:
        ap.error("--jobs is 1 or more, and --max-wait more than 0")
    inside = bool(os.environ.get("RIG_JOB"))
    if inside and not a.hold_rig:
        ap.error("this is inside a `rig.sh run`, which would hold the lock from start to finish. Start it without: its tests "
                 "take the lock by themselves. For a series about timing, use --hold-rig")
    try:
        agents = read_series(a.series, a.only and [n.strip() for n in a.only.split(",")])
    except (OSError, ValueError, SeriesError) as e:
        ap.error(str(e))
    done = [x["name"] for x in agents if os.path.exists(os.path.join(a.out, x["name"], "result.json"))]
    if done:
        ap.error(f"{a.out} has results of " + ", ".join(done) + " already: give another --out")
    if a.hold_rig and not inside:
        if not os.path.isfile(RIG):
            ap.error(f"--hold-rig: there is no {RIG}")
        os.makedirs(os.path.join(a.out, "rig"), exist_ok=True)
        sys.stdout.flush()
        os.execv(RIG, [RIG, "run", "--log-dir", os.path.join(os.path.abspath(a.out), "rig"), a.owner, "series", "--",
                       sys.executable, os.path.abspath(__file__), *argv])
    series = Series(a.out, a.owner, a.max_wait * 60, a.stop_at, whole=a.hold_rig)
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda *_: series.stopped.set())
    print("the whole series holds the test lock" if a.hold_rig else "its tests wait for the lock, and share it" if series.locks
          else f"this machine has no test lock ({RIG}): nothing waits", flush=True)
    began = time.monotonic()
    results = []
    with ThreadPoolExecutor(a.jobs) as pool:
        for r in pool.map(series.agent, agents):
            results.append(r)
            print(line_of(r), flush=True)
    s = summary(results, time.monotonic() - began, a.jobs, series.place.close())
    with open(os.path.join(a.out, "series.json"), "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1)
    print(f"{s['ran']} of {s['agents']} agents ran to their end, {s['passed']} of {s['scored']} scored passed; ${s['usd']:.2f}")
    print(f"the series took {minutes(s['seconds'])}" + ("" if a.hold_rig or not series.locks else (
        f"; it held the lock {len(s['holds'])} times, for {minutes(s['held'])} in all, for {s['tests']} tests, and its agents "
        f"waited {minutes(s['waited'])} in line. From start to finish it would have held it for about {minutes(s['held_throughout'])}")))
    print(f"files: {a.out}; the agents' folders: {series.tmp}")
    return 0 if s["ran"] == s["agents"] else 1


if __name__ == "__main__":
    sys.exit(main())
