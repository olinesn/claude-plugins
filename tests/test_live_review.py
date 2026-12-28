"""dev/live_review.py's judge: a review that did every step of its mode passes, and one that skipped a step fails.

A live check has to fail when what it checks doesn't happen (23 December 2026: one exited 0 although what it checked
never happened). Each fault here is one step of the review skill left out or done wrong.

Run: python tests/test_live_review.py
"""
import copy
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "dev"))
import live_guard  # noqa: E402
import live_review as live  # noqa: E402

QUICK = "Mode: quick (at most three findings; none about model or effort unless critical)"
APPROACH = "**The one change:** let the camera write the file.\n- **The need:** x\n- **Why:** y"
SPENT = {"write": 0.0, "read": 0.0, "output": 0.0, "calls": 1, "first": 1, "total": 0.0}


def agent(kind, model, effort, prompt, reply="m2", **more):
    return ("Agent", dict({"subagent_type": f"architect:{kind}", "model": model, "effort": effort, "prompt": prompt},
                          **more), "## Verdict\nfine", reply)


def bash(command, result="", reply="m1"):
    return ("Bash", {"command": command}, result, reply)


def facts(calls, record, said="**Executor response**\n- **R1.C1: adopt.**\n- R1.S1: decline, it runs once."):
    findings = [{"id": "R1.C1"}, {"id": "R1.S1"}]
    return {"calls": calls, "said": [("end", said)], "loaded": 1, "session": SPENT, "agents": [SPENT],
            "records": [dict({"findings": findings}, **record)]}


class Judge(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        digest = os.path.join(tmp.name, "arbiter-digest-1.md")
        with open(digest, "w") as f:
            f.write("## Reviewer A\nquoted in the timeline\n\n# Reports to judge\n\n"
                    "## Reviewer A\nx\n## Reviewer B\nx\n## Reviewer C\nx\n")
        def read(mode):
            return bash(f"cat ~/.claude/architect-header-{mode}.txt 2>/dev/null || cat ~/.claude/architect-header.txt "
                        '2>/dev/null; date +%s; cat "/p/deep-and-audit.md"', "17")

        def pair(**more):
            return [agent("architect", m, "high", "Mode: deep\nReview id: 17\nFocus: x", **more)
                    for m in ("fable", "opus")]

        def outside(mode):
            return bash(f"python3 /p/outside_opinion.py --mode {mode} --review 17", "a crash while it writes", "m2")
        self.good = {
            "quick": facts([agent("architect", "sonnet", "medium", QUICK)], {"mode": "quick"}),
            "standard": facts([bash("cat ~/.claude/architect-header-standard.txt 2>/dev/null || true", reply="m0"),
                               agent("architect", "opus", "high", "Mode: standard\nFocus: x")], {"mode": "standard"}),
            "approach": facts([bash('cat ~/.claude/architect-header-approach.txt 2>/dev/null; cat "/p/approach-review.md"'), agent(
                "architect", "opus", "high", "Mode: approach\nFocus: asked for: x; the way chosen: y")[:2] + (
                f"Digest: d\n\n## Approach\n{APPROACH}\n\n## Course corrections\n- **R1.C1** x", "m2")],
                {"mode": "approach"}, f"## Approach\n{APPROACH}\n\n**Executor response**\nR1.C1: adopt. R1.S1: adopt."),
            "deep": facts([read("deep"), *pair(), outside("deep")], {"mode": "deep", "second_opinion": {"model": "opus"}},
                          "**Second opinion**\n**Outside opinion**\n**Executor response**\nR1.C1: adopt. R1.S1: adopt."),
            "audit": facts([
                read("audit"), *pair(description="Audit reviewer"), outside("audit"),
                bash("python3 /p/digest.py --arbiter --review 17", f"wrote {digest} (9 steps)", "m3"),
                agent("arbiter", "fable", "xhigh", f"Digest: {digest}\nMode: audit\nReview id: 17", "m4"),
                bash("python3 /p/digest.py --audit-key --review 17",
                     "Reviewer A: model opus\nReviewer B: the outside opinion\nReviewer C: model fable", "m5")],
                {"mode": "audit", "grades": [{}, {}, {}]})}

    def test_a_review_that_did_every_step_passes(self):
        for mode, f in self.good.items():
            self.assertEqual(live.problems(mode, f), [], mode)

    def test_a_plugin_from_before_the_headers_is_not_faulted_for_them(self):
        f = copy.deepcopy(self.good["standard"])
        f["calls"].pop(0)
        self.assertEqual(live.problems("standard", f, headers=False), [])

    def test_a_report_handed_back_with_every_line_indented_is_read(self):
        # as Claude Code 2.1.357 gives an agent's report to the session; four right reviews failed this check on it
        f = copy.deepcopy(self.good["approach"])
        n, inp, out, reply = f["calls"][1]
        f["calls"][1] = (n, inp, "[Subagent hand-back] The report follows:\n" + "\n".join("  " + x for x in out.split("\n")), reply)
        self.assertEqual(live.problems("approach", f), [])

    def test_answers_given_before_a_stop_hook_asks_for_the_record_count(self):
        f = copy.deepcopy(self.good["quick"])
        f["calls"].append(bash('python3 "$ARCHITECT_AGENTOPS" event review.run', "ok", "m8"))
        f["said"] += [("m8", "Fixing the record."), ("last", "The review is recorded.")]
        self.assertEqual(live.problems("quick", f), [])

    def fails(self, mode, words, change):
        f = copy.deepcopy(self.good[mode])
        change(f)
        self.assertIn(words, "\n".join(live.problems(mode, f)), f"{mode}: {words}")

    def test_a_missing_step_fails(self):
        def drop(i):
            return lambda f: f["calls"].pop(i)

        def edit(i, key, old, new):
            def change(f):
                f["calls"][i][1][key] = f["calls"][i][1][key].replace(old, new)
            return change

        def result(i, old, new):
            def change(f):
                n, inp, out, reply = f["calls"][i]
                f["calls"][i] = (n, inp, out.replace(old, new), reply)
            return change

        def silent(f):
            f["said"] = [(f["calls"][-1][3], f["said"][0][1])]  # said beside a call, not in a closing message
        for mode in self.good:
            self.fails(mode, "no Executor response", silent)
            self.fails(mode, "doesn't answer R1.S1", lambda f: f.update(
                said=[("end", "Executor response R1.C1: adopt")]))
            self.fails(mode, "0 review records", lambda f: f.update(records=[]))
            if mode != "approach":  # "No change to the approach." with no findings is a full answer
                self.fails(mode, "had no findings", lambda f: f["records"][0].update(findings=[]))
                self.fails(mode, "it read approach-review.md", lambda f: f["calls"].insert(0, bash("cat /p/approach-review.md")))
        for mode in ("quick", "standard", "approach"):
            self.fails(mode, "never needs", lambda f: f["calls"].insert(0, bash("cat /p/deep-and-audit.md")))
        self.fails("approach", "wasn't read before", drop(0))
        self.fails("approach", "the reviewers aren't the mode's", edit(1, "effort", "high", "low"))
        self.fails("approach", "doesn't say Mode: approach", edit(1, "prompt", "approach", "standard"))
        self.fails("approach", "doesn't say who asked", edit(1, "prompt", "asked for: ", ""))
        self.fails("approach", "one of its two lines", result(1, "**The one change:**", "Switch:"))
        self.fails("approach", "one of its two lines", result(1, "let the camera", "No change to the approach. Let the camera"))
        self.fails("approach", "word for word", lambda f: f.update(said=[("end", f["said"][0][1].replace("camera", "rig"))]))
        # findings under the section with no heading of their own: 28 December 2026, four reviews that showed the
        # section whole were failed for the lines their session put between the two
        for findings in ("R1.C1 [critical] x", "- R1.C1 [critical] x", "- **R1.C1** x", "Findings (one is above):\n- **R1.C1** x"):
            f = copy.deepcopy(self.good["approach"])
            result(1, "## Course corrections\n- **R1.C1** x", findings)(f)
            self.assertIn(findings, f["calls"][1][2])
            f["said"] = [("end", f["said"][0][1].replace("**Executor", f"## The rest of the report\nDigest: d\n{findings}\n\n**Executor"))]
            self.assertEqual(live.problems("approach", f), [], findings)
            for lost in ("camera", "\n- **Why:** y"):  # the section itself is still held to every word
                g = dict(f, said=[("end", f["said"][0][1].replace(lost, ""))])
                self.assertIn("word for word", "\n".join(live.problems("approach", g)), (findings, lost))
        for mode in ("quick", "standard"):
            self.fails(mode, "the reviewers aren't the mode's", edit(0, "model", "s", "z") if mode == "quick"
                       else edit(1, "effort", "high", "low"))
        # each kind of review has its own header, and a quick one none
        self.fails("quick", "a quick review looked for a header",
                   lambda f: f["calls"].insert(0, bash("cat ~/.claude/architect-header-standard.txt")))
        self.fails("standard", "didn't look for standard's header", drop(0))
        self.fails("standard", "deep reviews' and audits' header", edit(0, "command", "-standard.txt", ".txt"))
        self.fails("standard", "before the reviewer started", lambda f: f["calls"].append(f["calls"].pop(0)))
        for mode in ("approach", "deep", "audit"):
            self.fails(mode, f"didn't look for {mode}'s header", edit(0, "command", f"-{mode}.txt", "-standard.txt"))
        # what the user saw: 28 December 2026, a deep review read its header and never showed it, and the check passed
        with tempfile.TemporaryDirectory() as tmp:
            made = live.pictures(os.path.join(tmp, "headers"))
            self.assertEqual(sorted(os.listdir(os.path.join(tmp, "headers"))), sorted(
                ["architect-header.txt"] + [f"architect-header-{m}.txt" for m in live.MODES]))
            for kind, lines in made.items():  # a smaller one is lost beside a tool call, whatever the skill says
                self.assertGreater(len("\n".join(lines)), 1000, kind)
            repo = live.with_pictures(os.path.join(tmp, "repo"), os.path.join(tmp, "headers"))
            for name in ("SKILL.md", live.MOVED):
                with open(os.path.join(repo, "plugins", "architect", "skills", "review", name), encoding="utf-8") as f:
                    self.assertNotIn("~/.claude/architect-header", f.read())
        def picture(kind):
            return "```\n" + "\n".join(made[kind]) + "\n```\nThe architect is reviewing the session."
        for mode, f in self.good.items():
            said = f["said"]
            for opening, wrong in ((picture(mode), None if mode != "quick" else "the headers the user saw were ['quick']"),
                                   ("The architect is reviewing the session.", None if mode == "quick" else "the headers the user saw were []"),
                                   (picture("shared"), "the headers the user saw were ['shared']")):
                bad = live.problems(mode, dict(f, said=[("m0", opening)] + said), shown=made)
                self.assertEqual([b for b in bad if "header" in b][:1] if wrong else bad, [wrong] if wrong else [], (mode, opening))
            if mode != "quick":
                for lost, ok in ((1, True), (2, True), (3, False)):  # lines the model got wrong
                    bad = live.problems(mode, dict(f, said=[("m0", "```\n" + "\n".join(
                        made[mode][:1] + ["x"] * lost + made[mode][1 + lost:]) + "\n```")] + said), shown=made)
                    self.assertEqual(any("wasn't the first thing" in b for b in bad), not ok, (mode, lost))
                under = "The architect is reviewing the session.\n" + picture(mode)  # its line above it, in one message
                self.assertIn("wasn't the first thing", "\n".join(live.problems(mode, dict(f, said=[("m0", under)] + said), shown=made)))
                # shown, but under the line that should follow it, in a message of its own
                late = [("m0", "The architect is reviewing."), ("m0b", picture(mode))] + said
                self.assertIn("wasn't the first thing", "\n".join(live.problems(mode, dict(f, said=late), shown=made)))
        for mode in ("deep", "audit"):
            self.fails(mode, "no header to fall back on", edit(0, "command", "architect-header.txt", "x.txt"))
        f = copy.deepcopy(self.good["quick"])
        f["records"][0]["architect"] = "0.1.1"
        self.assertIn("plugin version is 0.1.1, not 0.1.2", "\n".join(live.problems("quick", f, version="0.1.2")))
        self.fails("quick", "lacks quick's limits", edit(0, "prompt", " (at most", " (up to"))
        self.fails("quick", "4 findings", lambda f: f["records"][0].update(
            findings=[{"id": f"R1.C{n}"} for n in range(4)]))
        self.fails("quick", "model advice", lambda f: f["records"][0].update(findings=[{"id": "R1.M1"}]))
        self.fails("deep", "no Second opinion", lambda f: f.update(said=[("end", "Executor response")]))
        for mode in ("deep", "audit"):
            self.fails(mode, "wasn't read before", drop(0))
            self.fails(mode, "the reviewers aren't the mode's", drop(1))
            self.fails(mode, "one review id", edit(2, "prompt", "Review id: 17\n", ""))
            self.fails(mode, "one review id", edit(3, "command", "--review 17", "--review 18"))
            self.fails(mode, "outside opinion didn't run", result(3, "a crash while it writes", "off"))
            self.fails(mode, "in one message", lambda f: f["calls"].__setitem__(1, f["calls"][1][:3] + ("m9",)))
        self.fails("audit", "one review id", edit(5, "prompt", "Review id: 17", "Review id: 16"))
        self.fails("audit", "0 arbiter calls", drop(5))
        self.fails("audit", "no arbiter's digest", drop(4))
        self.fails("audit", "descriptions differ", edit(1, "description", "Audit", "Fable"))
        self.fails("audit", "the key named", result(6, "Reviewer C", "C"))
        self.fails("audit", "key wasn't asked for", lambda f: f["calls"].insert(1, f["calls"].pop(6)))
        self.fails("audit", "three grades", lambda f: f["records"][0].pop("grades"))


class GuardCheck(unittest.TestCase):
    def test_only_a_call_left_out_is_tried_again(self):
        """dev/live_guard.py: its agent may leave a call out; a call that came out wrong must stay a failure."""
        calls = {(tool, given): "refused: it sends data" if named == "data" else "refused: a name" if named else "went through"
                 for tool, given, named in live_guard.CALLS}
        own = {live_guard.CALLS[0][:2]: "went through"}
        left_out, wrong = dict(calls), dict(calls)
        del left_out[live_guard.CALLS[-1][:2]]
        wrong[live_guard.CALLS[-1][:2]] = "went through"
        both = {k: v for k, v in wrong.items() if k != live_guard.CALLS[1][:2]}
        for got, tries in ((calls, 1), (left_out, 2), (wrong, 1), (both, 1)):
            with mock.patch.object(live_guard, "run", lambda *a: (0, "main", ["reviewer"])), \
                    mock.patch.object(live_guard, "outcomes", lambda path, got=got: own if path == "main" else got):
                self.assertEqual(len(live_guard.tried("/tmp", "approach", "approach", "plugin")), tries)
                self.assertEqual(len(live_guard.tried("/tmp", "control", "approach", "plugin")), 1)

if __name__ == "__main__":
    unittest.main()
