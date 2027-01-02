"""A pass: one pull request's code attacked, with bugs planted in it, before it is marked ready.

It is two entries. One is opened as soon as the attack is back ("pass.opened": the commit attacked, who attacked what,
each finding with its verdict), so that nothing is lost if the session stops there. One completes it
("pass.completed": the commit that fixed each finding, the planted-bug scores, the final commit). check() answers
whether a completed pass covers a commit. It says yes only when everything it needs is there and agrees: a doubt is a no.

A pass covers its final commit, and any other commit at which the files it answers for are the same as there. Both
entries keep those files under "held": {"base", "ref", "scope", "files": {path: its mode and blob}}, as decide.held()
gives them. So the attacked commit is covered when the pass changed none of them, and no longer once a fix did; and a
merge from the base that leaves them alone changes nothing. An entry without "held", or one that holds no file, covers
its final commit alone.

A change made after a pass gets a pass of its own, on that change only. Its opening says so ("since": the commit it
attacked from), and it counts as long as another completed pass covers that commit and answers for what this one left to
it ("left", in "held", with that commit): each held file that the pull request had changed by then, or that is still
what it was there. Of those, this one attacked nothing, or only what was done to them later.

A pass can also be about one area of the repository's list before a release: every listed file in it that changed since the
last one, whoever changed it ("held" has the scope "area", the area, the last release, and its commit as the base). It says
nothing of its own pull request's change, so check() passes it over; not_attacked() is what counts it, with every other
pass in the repository.
"""
from entries import COMMIT, REPO, problems

OPENED, COMPLETED = "pass.opened", "pass.completed"
SIZES = ("small", "full")
VERDICTS = ("confirmed", "rejected", "duplicate", "needs-human")
SEVERITIES = ("S1", "S2", "S3", "S4")
SERIOUS = ("S1", "S2")  # data lost, or a wrong result (redteam's red-team agent defines the four)
SCOPES = ("rules", "asked", "area")  # why the pass holds its files: decide.py's two rules, somebody asked for it, or a release
REVIEWS = ("fixes", "final")  # what the architect's quick reviews in a pass look at: the fixes, and the final version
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


def held_files(entry):
    """path -> what it is, for the files a pass answers for; or None when the entry doesn't say, or not in a way that can
    be relied on."""
    held = entry.get("held")
    if not isinstance(held, dict) or not isinstance(held.get("files"), dict) or held.get("scope") not in SCOPES:
        return None
    if not (isinstance(held.get("base"), str) and COMMIT.match(held["base"]) and isinstance(held.get("ref"), str) and held["ref"]):
        return None
    if held["scope"] == "area" and not (isinstance(held.get("area"), str) and held["area"]):
        return None
    return held["files"] if all(isinstance(v, str) and v for v in held["files"].values()) else None


def for_release(entry):
    """Whether a pass is about one area before a release, not about its pull request's own change."""
    return isinstance(entry.get("held"), dict) and entry["held"].get("scope") == "area"


def area_since(entry):
    """What a pass on an area looks at, in words, and so that two can be compared; or None for any other pass."""
    held = entry["held"] if for_release(entry) else {}
    return f"{held.get('area')}, changed since {str(held.get('base'))[:12]}" if held else None


def area_problems(entry):
    """A pass on an area says which one twice: in words, and with the files it answers for. One that was corrected can have
    the one changed and not the other, and then it can't be told what was attacked."""
    if not for_release(entry):
        return []
    said, holds = (" ".join(x.split()).casefold() if isinstance(x, str) else None for x in (entry.get("area"), entry["held"].get("area")))
    return [] if said == holds else [f"it says that it is about {entry.get('area')}, and it answers for the files of {entry['held'].get('area')}"]


def other_release(opening, first):
    """What is wrong when a pass on an area names another release than the one that its files were looked up for. Up to 0.1.4
    that one wasn't kept, and a correction changed the name alone: there, it is the one that the pass's first opening names."""
    kept = opening["held"].get("release", first.get("release")) if for_release(opening) else opening.get("release")
    return [] if kept == opening.get("release") else [f"it names the release {opening.get('release')}, and its files were looked up for {kept}: "
                                                      "void that correction, and make it again"]


def left_alone(entry, since):
    """The held files that a pass left to an earlier one, having attacked only what came after since; or None when the entry
    doesn't say."""
    left = entry["held"].get("left") if held_files(entry) is not None else None
    if not (isinstance(left, dict) and left.get("since") == since and isinstance(left.get("files"), list)):
        return None
    return left["files"] if all(isinstance(p, str) for p in left["files"]) else None


def finding_problems(findings, seen):
    """What is wrong with a list of findings, one line each. seen holds the ids that are taken, and gets these."""
    out = []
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
    if entry.get("since") is not None and not (isinstance(entry["since"], str) and COMMIT.match(entry["since"])):
        out.append("since should be the full id of a commit")
    elif entry.get("since") is not None and entry.get("held") is not None and left_alone(entry, entry["since"]) is None:
        out.append("held doesn't say which files the pass left to an earlier one")
    if entry.get("held") is not None and held_files(entry) is None:
        out.append("held doesn't say which files the pass answers for")
    return out + area_problems(entry) + other_release(entry, entry) + finding_problems(findings, set())


def second_attack(done):
    """The findings of the attacks on the pass's own fixes, or None when there was none."""
    attack = done.get("fix_attack")
    findings = attack.get("findings") if isinstance(attack, dict) else None
    return findings if isinstance(findings, list) else None


def fix_attacks(done):
    """How many attacks the fixes got. An entry from before this was counted says nothing of it: there was one."""
    return 0 if second_attack(done) is None else done["fix_attack"].get("attacks", 1)


def completion_counts(done):
    """How the attacks on the fixes went (the plan is to drop that step if it keeps finding nothing), and the reviews."""
    second, reviews = second_attack(done), done.get("reviews")
    out = {} if second is None else {"fix attacks": fix_attacks(done), "fix attack findings": len(second),
                                     "fix attack confirmed": sum(f["verdict"] == "confirmed" for f in second)}
    return out if reviews is None else {**out, "reviews": sum(n is not None for n in reviews.values())}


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
    the owner; that goes for what the attack on its own fixes found too. One that says which files it answers for has
    to have made that attack when it fixed anything. It takes no view on the scores: they are in the entry for whoever
    reads it."""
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
    if opening.get("held") is not None or done.get("held") is not None:
        out += [] if held_files(done) is not None else ["held doesn't say which files the pass answers for"]
    out += area_problems(done)
    if area_since(done) != area_since(opening):
        out.append(f"it answers for {area_since(done) or 'its own change'}, and the pass was opened for {area_since(opening) or 'its own change'}")
    second, reviews = second_attack(done), done.get("reviews")
    if done.get("fix_attack") is not None and second is None:
        return out + ["fix_attack should hold the findings of the attack on the fixes: an empty list when it found nothing"]
    if second is not None and not (whole(fix_attacks(done)) and fix_attacks(done) > 0):
        out.append("fix_attack.attacks should be how many attacks there were on the fixes")
    if reviews is not None and not (isinstance(reviews, dict) and set(reviews) == set(REVIEWS)
                                    and all(n is None or whole(n) and n >= 0 for n in reviews.values())):
        out.append(f"reviews should give, for {' and '.join(REVIEWS)}, how many findings each had, or null for one that didn't run")
    if fixes and second is None and opening.get("held") is not None:
        out.append("it fixed a fault, and doesn't say what an attack on its fixes found")
    wrong = finding_problems(second or [], {f["id"] for f in opening.get("findings", [])})
    if wrong:
        return out + wrong
    findings = {f["id"]: f for f in opening.get("findings", []) + (second or [])}
    fixed = {f["finding"] for f in fixes}
    out += [f"it fixes {i}, which isn't a confirmed finding of this pass" for i in sorted(fixed)
            if findings.get(i, {}).get("verdict") != "confirmed"]
    out += [f"it says that {f['finding']} was fixed by {f['commit'][:12]}, the very commit that was attacked: is the fix committed?"
            for f in fixes if f["commit"] == done.get("attacked")]
    for i, f in findings.items():
        if f.get("severity") in SERIOUS and f["verdict"] == "confirmed" and i not in fixed:
            out.append(f"{i} ({f['severity']}, confirmed) has no fix")
        elif f.get("severity") in SERIOUS and f["verdict"] == "needs-human":
            out.append(f"{i} ({f['severity']}) still waits for the owner: correct the opening entry once it is settled")
    return out


def follow_ups(opening, fixes, second=None):
    """The confirmed findings a completed pass leaves for later, those of the attack on its fixes included."""
    fixed = {f["finding"] for f in fixes}
    return [f["id"] for f in opening.get("findings", []) + (second or []) if f["verdict"] == "confirmed" and f["id"] not in fixed]


def lines(opening, done):
    """The two lines a completed pass has in the pull request's "Checks run"."""
    def commits(fixes):
        return ", ".join(sorted({f["commit"][:7] for f in fixes}))

    def confirmed(findings):
        return {f["id"] for f in findings if f["verdict"] == "confirmed"}
    first, second, fixes = confirmed(opening.get("findings", [])), second_attack(done), done.get("fixes", [])
    here = [f for f in fixes if f["finding"] in first]
    later, n = done.get("follow_up", []), len(opening["attackers"])
    about = f", {done['held']['area']}, changed since {opening.get('release') or done['held']['base'][:7]}" if for_release(done) else ""
    out = f"Red team ({done['attacked'][:7]}{about}): {n} attacker{'s' if n > 1 else ''}, {len(first) or 'none'} confirmed"
    out += f", {len(here)} fixed here ({commits(here)})" if here else ""
    times = "One attack" if fix_attacks(done) == 1 else f"{fix_attacks(done)} attacks"
    out += "." if second is None else f". {times} on the fixes: {len(confirmed(second)) or 'none'} confirmed"
    if second is not None:
        again = [f for f in fixes if f["finding"] not in first]
        out += (f", {len(again)} fixed here ({commits(again)})" if again else "") + "."
    out += f" {len(later)} listed for a follow-up." if later else ""
    waits = sum(f["verdict"] == "needs-human" for f in opening.get("findings", []) + (second or []))
    out += f" {waits} wait{'s' if waits == 1 else ''} for the owner." if waits else ""
    if done.get("reviews") is not None:
        names = {"fixes": "the fixes", "final": "the final version"}
        ran = [f"{names[k]} ({n or 'no'} finding{'' if n == 1 else 's'})" for k, n in ((k, done["reviews"][k]) for k in REVIEWS) if n is not None]
        out += f" Quick architect review of {' and of '.join(ran)}." if ran else ""
        out += " No architect review of the final version." if done["reviews"]["final"] is None else ""

    def score(name):
        return f"{done['planted'][name]['caught']} of {done['planted'][name]['planted']}"
    bugs = f"Planted bugs ({done['commit'][:7]}): {score('first')} caught at first"
    bugs += f", {score('after')} after new tests" if done["planted"].get("after") else ""
    return [out, bugs + f"; fresh batch {score('fresh')}."]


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


def apart(ledger, done, commit, seen, others=True):
    """Why the files this pass answers for can't be taken to be the same at a commit as at its final one, or None when
    they are. seen(done, commit, others) gives (path -> what it is there, for those files and, with others, for any other that
    the pull request holds by then, or None when that can't be looked up; and against which base, or why not)."""
    if commit == done.get("commit"):
        return None
    files = held_files(done)
    if files is None:
        return "its entry doesn't say which files it answers for, so it covers that commit alone"
    if not files:  # nothing would ever differ
        return "it answers for no file, so it covers that commit alone"
    found, where = seen(done, commit, others) if seen else (None, "what its files are there can't be looked up")
    if found is not None:
        there, where = [found], f" ({where})" if where else ""
    elif commit == done.get("attacked"):  # the opening entries say it too, where there is no checkout to look in
        there = [held_files(o) for o in standing_openings(ledger, done["pass"])]
        if None in there:
            return "its opening entry doesn't say which files it answers for"
        where = ""
    else:
        return where
    differ = sorted({p for t in there for p in {**files, **t} if t.get(p) != files.get(p)})
    if differ:
        return "not the same there: " + ", ".join(differ[:8]) + (f" and {len(differ) - 8} more" if len(differ) > 8 else "") + where
    return None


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
        wrong = opening_problems(opening) or other_release(opening, ledger.get(root) or opening)
        out += wrong if wrong else completion_problems(done, opening)
    return out


def rests_on(ledger, done, commit_covered):
    """Why what this pass left out isn't covered by another one, or None: it attacked the whole change, or it is."""
    for o in standing_openings(ledger, done["pass"]):
        if o.get("since"):
            left = left_alone(done, o["since"])
            if left is None:
                return f"it attacked only what changed since {o['since'][:12]}, and doesn't say what that leaves to an earlier pass"
            covered, why = commit_covered(o["since"], left)
            if not covered:
                return f"it attacked only what changed since {o['since'][:12]}, and {why[0]}"
    return None


def check(ledger, repo, pr, commit, seen=None, without=(), holding=None):
    """(whether a completed pass covers this commit of this pull request, why or why not: one line each). seen looks up
    files in the repository (see apart); without it, only what the entries themselves say counts. without: passes that
    are left out, since one can't rest on itself. holding: for a later pass that began at this commit, the files that it
    left to an earlier one. That one has to answer for each, and nothing else is asked of it: what else the pull request
    had changed by then is the later one's to answer for. So it stays true however the pull request is merged."""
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
        if without and isinstance(e.get("pass"), str) and ledger.root(e["pass"]) in without:
            continue
        final = str(e.get("commit"))[:12]
        if for_release(e):
            said.append(f"the pass {e.get('pass')}, completed at {final}, is about one area before a release, not about this pull request's own change")
            continue
        wrong = why_not(ledger, e)
        if wrong:
            said += [f"the pass {e.get('pass')}, completed at {final}, doesn't count: {w}" for w in wrong]
            continue
        differ = apart(ledger, e, commit, seen, others=holding is None)
        rest = None if differ else rests_on(ledger, e, lambda c, left, e=e: check(ledger, repo, pr, c, seen, (*without, ledger.root(e["pass"])), left))
        if rest:
            said.append(f"the completed pass {e['pass']} covers {final} only with an earlier one: {rest}")
            continue
        lacks = sorted(set(holding or ()) - set(held_files(e) or ()))
        if not differ and lacks:
            said.append(f"the completed pass {e['pass']} doesn't answer for {', '.join(lacks[:8])}"
                        + (f" and {len(lacks) - 8} more" if len(lacks) > 8 else "") + ": no pass attacked all of that")
            continue
        if not differ:
            same = "" if commit == e["commit"] else "; the files it answers for are the same at both"
            return True, [f"pass {e['pass']} covers {commit[:12]}: attacked at {e['attacked'][:12]}, completed at {final}{same}"]
        said.append(f"the completed pass {e['pass']} covers {final}, not {commit[:12]}: {differ}")
    completed = {ledger.root(e["pass"]) for e in done if isinstance(e.get("pass"), str)}
    said += [f"pass {e['id']} was opened at {str(e.get('commit'))[:12]} and never completed" for e in opened
             if e["id"] in ledger.standing() and ledger.root(e["id"]) not in completed]
    return False, said or ["no other pass covers it" if without else f"every pass on record for {repo} #{pr} was voided"]


def attacked_steps(opening, done, was, holds):
    """What one completed pass attacked: (path, what it was, what it became, whether that is good to end at), or None when
    what its files were can't be looked up. was(commit, files) looks that up; holds(newer, older) says whether one commit
    has another in its past."""
    first, last = opening["held"], done["held"]
    began = was(first["base"], {**first["files"], **last["files"]})
    if began is None:
        return None
    # the attack itself. Where the pass changed the file afterwards, what was attacked had a fault, or isn't there any more
    out = [(p, began.get(p), what, last["files"].get(p) == what) for p, what in first["files"].items()]
    # up to its final commit. Its change can begin later by then, where the base was merged in. But not anywhere else: in a
    # branch built on another's, which goes into main by now, the other's change isn't this pass's
    later, mine = was(last["base"], last["files"]), last["files"]
    if not (last["base"] == first["base"] or holds(last["base"], first["base"])):
        # there, a file counts that is the same at both beginnings: main has the other's change in it by now, however it came
        # in. And one that wasn't attacked only when it was changed after the attack, as by a fix: else the attack left it out
        unseen = [p for p in mine if p not in first["files"]]
        then = (was(opening["commit"], unseen) if unseen else None) or {}
        mine = {p: what for p, what in mine.items() if later and later.get(p) == began.get(p) and (p in first["files"] or then.get(p) == began.get(p))}
    elif later is None:
        return None
    return out + [(p, later.get(p), what, True) for p, what in mine.items()]


def not_attacked(ledger, repo, then, now, was, holds, seen=None):
    """(those of these files that completed passes didn't attack all the way from what they were then to what they are now;
    why some passes don't count, one line each). then, now: path -> what it is there. A pass takes a file from what
    it was where the pass's change began to what it was when it was attacked, and to what it is at the final commit, and the
    passes have to lead from one to the other: what somebody else changed in between is a gap. was and holds: see
    attacked_steps(); seen: as in check()."""
    steps, said = {path: [] for path in now}, []
    mine = [e for e in ledger.entries() if same_repo(e.get("repo"), repo) and isinstance(e.get("kind"), str) and not e.get("void")]
    stands, ends = ledger.standing(), {}
    for e in mine:
        if e["kind"] == COMPLETED and isinstance(e.get("pass"), str):
            ends.setdefault(ledger.root(e["pass"]), []).append(e["id"])
    for e in mine:
        if e["kind"] == OPENED and e["id"] in stands and steps.keys() & (held_files(e) or {}).keys():
            ended = ends.get(ledger.root(e["id"]), [])
            if not stands.intersection(ended):
                why = f"its completed entry {fallen(ledger, ended[-1])}" if ended else f"it was opened at {str(e.get('commit'))[:12]} and never completed"
                said.append(f"the pass {e['id']} on #{e.get('pr')} isn't counted: {why}")
    for e in mine:
        if e["kind"] != COMPLETED or held_files(e) is None:
            continue
        openings = standing_openings(ledger, e["pass"]) if isinstance(e.get("pass"), str) and e["pass"] in ledger else []
        about = {*held_files(e), *(p for o in openings for p in held_files(o) or ())}
        if not about & steps.keys():
            continue
        wrong = why_not(ledger, e)
        rest = None if wrong else rests_on(ledger, e, lambda c, left, e=e: check(ledger, e["repo"], e["pr"], c, seen, (ledger.root(e["pass"]),), left))
        each = [] if wrong or rest else [attacked_steps(o, e, was, holds) if held_files(o) is not None else None for o in openings]
        if not each or None in each:
            why = [*wrong, rest or "what its files were where its change began can't be looked up here: `git fetch` first?"][0]
            said += [f"the pass {e.get('pass')} on #{e.get('pr')} isn't counted: {why}"] if e["id"] in stands else []
            continue
        for step in set(each[0]).intersection(*each[1:]):  # two corrections of one opening can both stand
            if step[0] in steps:
                steps[step[0]].append(step[1:])
    gaps = set()
    for path, leads in steps.items():
        reached, todo, good = {then[path]}, [then[path]], now[path] == then[path]
        while todo:
            at = todo.pop()
            for start, end, sound in leads:
                good |= start == at and end == now[path] and sound
                if start == at and end not in reached:
                    reached.add(end)
                    todo.append(end)
        if not good:
            gaps.add(path)
    return gaps, said
