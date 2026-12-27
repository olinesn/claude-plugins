"""A pass: one pull request's code attacked, with bugs planted in it, before it is marked ready.

It is two entries. One is opened as soon as the attack is back ("pass.opened": the commit attacked, who attacked what,
each finding with its verdict), so that nothing is lost if the session stops there. One completes it
("pass.completed": the commit that fixed each finding, the planted-bug scores, the final commit). check() answers
whether a completed pass covers a commit. It says yes only when everything it needs is there and agrees: a doubt is a no.
"""
from entries import COMMIT, REPO, problems

OPENED, COMPLETED = "pass.opened", "pass.completed"
SIZES = ("small", "full")
VERDICTS = ("confirmed", "rejected", "duplicate", "needs-human")
SEVERITIES = ("S1", "S2", "S3", "S4")
SERIOUS = ("S1", "S2")  # data lost, or a wrong result (redteam's red-team agent defines the four)
SCORES = ("first", "after", "fresh")  # the first batch, the same batch after new tests, and a batch planted after that


def same_repo(a, b):
    """GitHub ignores case in a repository's name."""
    return isinstance(a, str) and isinstance(b, str) and a.casefold() == b.casefold()


def whole(n):
    return isinstance(n, int) and not isinstance(n, bool)


def opening_counts(entry):
    """Counts by verdict, and of the confirmed ones by severity."""
    counts = {"attackers": len(entry["attackers"]), "findings": len(entry["findings"])}
    for f in entry["findings"]:
        for name in [f["verdict"]] + ([f"confirmed {f['severity']}"] if f["verdict"] == "confirmed" else []):
            counts[name] = counts.get(name, 0) + 1
    return counts


def opening_problems(entry):
    """What keeps an entry from being a pass's opening, one line each."""
    out = problems(entry)
    out += [f"{f} is missing" for f in ("repo", "pr", "commit") if entry.get(f) is None]
    if entry.get("size") not in SIZES:
        out.append("size should be small or full")
    attackers, findings = entry.get("attackers"), entry.get("findings", [])
    if not (isinstance(attackers, list) and attackers
            and all(isinstance(a, dict) and isinstance(a.get("lens"), str) and a["lens"].strip() for a in attackers)):
        out.append('attackers should be a list, each with its "lens"')
    if not isinstance(findings, list):
        return out + ["findings should be a list, empty when the attack found nothing"]
    seen = set()
    for n, f in enumerate(findings):
        if not isinstance(f, dict) or not isinstance(f.get("id"), str) or not f["id"].strip():
            out.append(f"findings[{n}] has no id")
            continue
        if f["id"] in seen:
            out.append(f"two findings are called {f['id']}")
        seen.add(f["id"])
        if f.get("verdict") not in VERDICTS:
            out.append(f"finding {f['id']}: its verdict should be one of {', '.join(VERDICTS)}")
        if f.get("severity") not in SEVERITIES and f.get("verdict") in ("confirmed", "needs-human"):
            out.append(f"finding {f['id']}: its severity should be one of {', '.join(SEVERITIES)}")
    return out


def score_problems(planted):
    if not isinstance(planted, dict):
        return ["planted should give the first and the fresh batch's scores"]
    out = [f"planted.{name} is missing" for name in ("first", "fresh") if planted.get(name) is None]
    for name, score in planted.items():
        if name not in SCORES:
            out.append(f"planted.{name} isn't one of {', '.join(SCORES)}")
        elif not (isinstance(score, dict) and whole(score.get("caught")) and whole(score.get("planted"))
                  and 0 <= score["caught"] <= score["planted"] and score["planted"] > 0):
            out.append(f"planted.{name} should be a number caught out of a number planted")
    return out


def completion_problems(done, opening):
    """What keeps done from completing the pass that opening opened, one line each. A pass isn't complete while a
    confirmed finding that loses data or gives a wrong result has no fix, or while whether one is real still waits for
    the owner. It takes no view on the scores: they are in the entry for whoever reads it."""
    out = problems(done)
    out += [f"{f} is missing" for f in ("repo", "pr", "commit", "attacked", "pass") if done.get(f) is None]
    if not isinstance(done.get("attacked"), str) or not COMMIT.match(done["attacked"]):
        out.append("attacked should be the full id of the commit that was attacked")
    out += score_problems(done.get("planted"))
    fixes = done.get("fixes", [])
    if not (isinstance(fixes, list) and all(isinstance(f, dict) and isinstance(f.get("finding"), str)
                                            and isinstance(f.get("commit"), str) and COMMIT.match(f["commit"])
                                            for f in fixes)):
        return out + ["fixes should be a list, each with its finding and the full id of the commit that fixed it"]
    if not same_repo(done.get("repo"), opening.get("repo")) or done.get("pr") != opening.get("pr"):
        out.append(f"it is for {done.get('repo')} #{done.get('pr')}, and the pass was opened for "
                   f"{opening.get('repo')} #{opening.get('pr')}")
    if done.get("attacked") != opening.get("commit"):
        out.append(f"it says {str(done.get('attacked'))[:12]} was attacked, and the pass was opened at "
                   f"{str(opening.get('commit'))[:12]}")
    findings = {f["id"]: f for f in opening.get("findings", [])}
    fixed = {f["finding"] for f in fixes}
    out += [f"it fixes {i}, which isn't a confirmed finding of this pass" for i in sorted(fixed)
            if findings.get(i, {}).get("verdict") != "confirmed"]
    for i, f in findings.items():
        if f.get("severity") in SERIOUS and f["verdict"] == "confirmed" and i not in fixed:
            out.append(f"{i} ({f['severity']}, confirmed) has no fix")
        elif f.get("severity") in SERIOUS and f["verdict"] == "needs-human":
            out.append(f"{i} ({f['severity']}) still waits for the owner: correct the opening entry once it is settled")
    return out


def follow_ups(opening, fixes):
    """The confirmed findings a completed pass leaves for later."""
    fixed = {f["finding"] for f in fixes}
    return [f["id"] for f in opening.get("findings", []) if f["verdict"] == "confirmed" and f["id"] not in fixed]


def standing_openings(ledger, pass_id):
    """The entries that open this pass and still stand, oldest first: the opening, or what took its place. Two corrections
    made on two computers can both stand."""
    root, stands = ledger.root(pass_id), ledger.standing()
    return sorted((e for e in ledger.entries() if e["id"] in stands and e.get("kind") == OPENED and ledger.root(e["id"]) == root),
                  key=lambda e: e["id"])


def fallen(ledger, entry_id):
    """Why an entry no longer stands, in a few words."""
    at = ledger.get(entry_id)
    against = [c for c in ledger.corrected_by().get(entry_id, []) if ledger.in_effect(c["id"])]
    for c in against:
        if c.get("void"):
            return "was voided: " + str(c.get("note") or "no reason given")
    return "was corrected by a later one" if against or not at.get("corrects") else "replaced one that was voided"


def covered_commits(done):
    fixes = done.get("fixes")
    return [c for c in [done.get("attacked"), *(f.get("commit") for f in (fixes if isinstance(fixes, list) else [])
                                                if isinstance(f, dict)), done.get("commit")] if isinstance(c, str)]


def why_not(ledger, done):
    """Why a completed entry can't be relied on, one line each; nothing when it can."""
    conflicts = set(ledger.conflicts())
    if done["id"] in conflicts:
        return ["there are two different versions of its completed entry"]
    if done["id"] not in ledger.standing():
        return ["its completed entry " + fallen(ledger, done["id"])]
    name = done.get("pass")
    if not isinstance(name, str) or name not in ledger:
        return [f"its opening entry {name} isn't in this copy of the ledger: run `ledger.py update`"]
    root = ledger.root(name)
    if any(i in conflicts for i in ledger.versions if ledger.root(i) == root):
        return ["there are two different versions of its opening entry"]
    openings = standing_openings(ledger, name)
    if not openings:
        return ["its opening entry " + fallen(ledger, name) if ledger.get(name).get("kind") == OPENED else "it names no pass"]
    out = []
    for opening in openings:  # it has to agree with each
        wrong = opening_problems(opening)
        out += wrong if wrong else completion_problems(done, opening)
    return out


def check(ledger, repo, pr, commit):
    """(whether a completed pass covers this commit of this pull request, why or why not: one line each)."""
    if not (isinstance(repo, str) and REPO.match(repo)):
        raise ValueError(f"{repo!r} isn't owner/name")
    if not whole(pr) or pr <= 0:
        raise ValueError(f"{pr!r} isn't a pull request's number")
    if not (isinstance(commit, str) and COMMIT.match(commit)):
        raise ValueError(f"{commit!r} isn't a full commit id")
    mine = [e for e in ledger.entries() if same_repo(e.get("repo"), repo) and e.get("pr") == pr and not e.get("void")]
    opened = [e for e in mine if e.get("kind") == OPENED]
    done = [e for e in mine if e.get("kind") == COMPLETED]
    if not opened and not done:
        return False, [f"no pass is on record for {repo} #{pr}"]
    said = []
    for e in done:
        covers = covered_commits(e)
        if commit not in covers:
            said.append(f"the completed pass {e.get('pass')} covers {', '.join(sorted({c[:12] for c in covers}))}, "
                        f"not {commit[:12]}")
            continue
        wrong = why_not(ledger, e)
        if not wrong:
            return True, [f"pass {e['pass']} covers {commit[:12]}: attacked at {e['attacked'][:12]}, completed at "
                          f"{e['commit'][:12]}"]
        said += [f"the pass {e.get('pass')} names {commit[:12]}, but {w}" for w in wrong]
    completed = {ledger.root(e["pass"]) for e in done if isinstance(e.get("pass"), str)}
    said += [f"pass {e['id']} was opened at {str(e.get('commit'))[:12]} and never completed" for e in opened
             if e["id"] in ledger.standing() and ledger.root(e["id"]) not in completed]
    return False, said or [f"every pass on record for {repo} #{pr} was voided"]
