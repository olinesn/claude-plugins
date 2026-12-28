#!/usr/bin/env python3
"""The open draft pull requests that wait on their owner's answer, for /architect:retro.

    python3 drafts.py [--author LOGIN]

A session that needs the owner's decision writes the question into the pull request's description and leaves it a
draft. The card that asked it is gone once its session ends, so nothing else brings the question back. This reads the
owner's open drafts, in every repository their GitHub login can see, and lists those whose description carries a
question for them, the longest waiting first.

A question is a heading, or the bold or plain words that open a line, that says so: "For the owner to decide",
"Question for you", "Decisions to review", "Choices for the owner", "Needs your call", "Your decision", "Decision
needed", "Waiting on you". One that says it was answered, or with "none" or "answered" under it, doesn't count. Words in
the middle of a sentence don't either.

Prints one JSON object:
  drafts    how many open drafts it read, or null
  waiting   one entry each: repo, number, title, url, questions (each question's first words), since, since_is, days,
            waited ("9 days"). since_is "asked": when the question entered the description, from its edit history;
            "opened": GitHub didn't give that history, so since is the pull request's start and the wait at most that
  failed    why the drafts couldn't be read, or null. Then nothing is known about them: it is not "none"
  partial   true when GitHub said its answer was incomplete

Needs `gh`, signed in. Reads only: one search, and the edit history of each pull request it lists."""
import argparse, datetime as dt, json, re, subprocess, sys

YOU = r"(?:you|the\s+owner|the\s+user)"
YOURS = r"(?:your|the\s+owner['’]?s|the\s+user['’]?s)"
ASKS = re.compile(
    rf"\b(?:question|decision|choice)s?,?\s+(?:for\s+{YOU}|to\s+review|{YOU}\s+(?:need|have)s?\s+to\s+make)\b"
    rf"|\bfor\s+{YOU}\s+to\s+(?:decide|answer|choose|confirm|settle)\b"
    rf"|\bneeds?\s+{YOURS}\s+(?:call|answer|decision|choice|word|ok|okay|approval)\b"
    rf"|\bwaiting\s+(?:on|for)\s+(?:{YOU}\b|{YOURS}\s+(?:call|answer|decision|choice|word|ok|okay|approval)\b)"
    rf"|\b(?:decision|answer|choice)s?\s+(?:is\s+|are\s+)?needed\b"
    r"|^your\s+(?:call|decision|choice)\s*(?:[:?]|$)", re.I)  # "The owner's choice (3 December):" tells of one made
# a question that is over says so right before or after those words, or at the start of what stands under them. The same
# words inside the question itself ("delete the closed branches?", "keep nothing?") don't settle it
OVER = r"(?:answered|decided|settled|resolved|done)"
BEFORE = re.compile(rf"(?:\b(?:no\s+longer|not|nothing|none|no)|\b{OVER}\s*[:,–—-]?)\s*$", re.I)
AFTER = re.compile(rf"^\s*[(\[:,;–—-]*\s*(?:now\s+|all\s+|already\s+)?(?:{OVER}|none)\s*(?:$|[).:\]]|(?:on|by|in|at|with|above|below)\b)", re.I)
NOTHING = re.compile(rf"^(?:(?:none|nothing|no\s+questions?|n/a)\b|{OVER}\s*(?:$|[).:,–—-]|(?:on|by|in|at|with)\b))", re.I)
HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
OPENING = re.compile(r"^\s*(?:>\s*)*(?:(?:[-*+]|\d+[.)])\s+)?(?:\*\*(?P<bold>.+?)\*\*|__(?P<under>.+?)__|(?P<plain>[^:*_]{3,60}):)(?P<rest>.*)$")
ITEM = re.compile(r"^(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.*)$")
EDITS = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number)
{createdAt userContentEdits(first:100){totalCount nodes{editedAt diff}}}}}"""
SHOWN = 200  # characters of each question


class GhError(Exception):
    pass


def gh(*args):
    """`gh api`'s JSON."""
    try:
        r = subprocess.run(["gh", "api", *args], capture_output=True, text=True, encoding="utf-8", timeout=60)
    except FileNotFoundError:
        raise GhError("the GitHub CLI `gh` is not installed or not on PATH") from None
    except subprocess.TimeoutExpired:
        raise GhError("GitHub didn't answer in 60 s") from None
    if r.returncode:
        raise GhError(((r.stderr or r.stdout).strip() or f"gh api failed ({r.returncode})").split("\n")[0])
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise GhError("gh api printed no JSON") from None


def plain(text):
    """A line as a reader sees it: no bold, code or link marks, one space between words."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", " ", re.sub(r"\*\*|__|`", "", text)).strip()


def asks(label):
    """Whether a heading, or the words that open a line, put a question to the owner. Quoted code doesn't count."""
    label = re.sub(r"\s+", " ", re.sub(r"`[^`]*`", " ", label)).strip(" *_:.")
    m = ASKS.search(label)
    return bool(m) and not BEFORE.search(label[:m.start()]) and not AFTER.search(label[m.end():])


def over(text):
    """Whether what stands under those words says there is nothing left to answer. A line that asks never does."""
    return bool(NOTHING.match(text)) and "?" not in text


def visible(body):
    """The description's lines without code blocks and HTML comments: a template's hints aren't questions."""
    body = re.sub(r"<!--.*?(?:-->|\Z)", "", (body or "").replace("\r\n", "\n"), flags=re.S)
    out, fence = [], None
    for line in body.split("\n"):
        mark = re.match(r"^\s*(?:>\s*)*(`{3,}|~{3,})", line)
        if fence:
            if mark and mark.group(1).startswith(fence):
                fence = None
            continue
        if mark:
            fence = mark.group(1)
            continue
        out.append(line)
    return out


def under(lines, level):
    """The questions under a heading: each list item, or else each paragraph, up to the next heading of its level."""
    items, paragraphs, open_paragraph = [], [], False
    for line in lines:
        h = HEADING.match(line)
        if h and len(h.group(1)) <= level:
            break
        item = ITEM.match(line)
        if item:
            items.append(plain(item.group(1)))
        elif h or not line.strip():
            open_paragraph = False
        elif not line.startswith((" ", "\t")):  # an item's own further lines are indented
            if open_paragraph:
                paragraphs[-1] += " " + plain(line)
            else:
                paragraphs.append(plain(line))
            open_paragraph = True
    return [q for q in items or paragraphs if q]


def questions(body):
    """What a description asks its owner, each question cut to a line; [] when it asks nothing."""
    lines, out, skip = visible(body), [], 0
    for i, line in enumerate(lines):
        if i < skip:
            continue
        h = HEADING.match(line)
        if h:
            if asks(h.group(2)):
                found = under(lines[i + 1:], len(h.group(1)))
                out += [q for q in found if not over(q)] if found else [plain(h.group(2))]
                skip = i + 1 + next((n for n, x in enumerate(lines[i + 1:]) if HEADING.match(x)), len(lines))
            continue
        m = OPENING.match(line)
        label = m and (m.group("bold") or m.group("under") or m.group("plain"))
        if label and asks(label):
            rest = plain(m.group("rest")).lstrip(": ").strip()
            if not rest:  # the label stands alone: the question is what follows it
                rest = next(iter(under(lines[i + 1:], 6)), "")
            if not over(rest):
                out.append(rest or plain(label))
    return [q if len(q) <= SHOWN else q[:SHOWN - 1].rstrip() + "…" for q in out]


def when(stamp):
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def asked_at(repo, number):
    """When the question the description carries now entered it, or None when GitHub's history doesn't say. Each edit
    holds the whole description as it then was; a question taken out and put back counts from its return."""
    owner, name = repo.split("/")
    try:
        pr = gh("graphql", "-f", "query=" + EDITS, "-f", "owner=" + owner, "-f", "name=" + name, "-F",
                f"number={number}")["data"]["repository"]["pullRequest"]
        edits = pr["userContentEdits"]
        if not edits["totalCount"]:
            return pr["createdAt"]  # never edited
        since, versions = None, sorted(edits["nodes"], key=lambda e: e["editedAt"], reverse=True)
        for e in versions:
            if e["diff"] is None or not questions(e["diff"]):
                return since
            since = e["editedAt"]
        return since if edits["totalCount"] <= len(versions) else None
    except (GhError, KeyError, TypeError, AttributeError):
        return None  # no GraphQL here (a cloud session's proxy), or an answer without the history


def waited(delta):
    n, unit = (delta.days, "day") if delta.days else (int(delta.total_seconds() // 3600), "hour")
    return f"{max(n, 0)} {unit}" + ("" if n == 1 else "s")


def report(author="@me", now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    out = {"drafts": None, "waiting": [], "failed": None, "partial": False}
    items, page = [], 1
    try:
        while True:
            got = gh("-X", "GET", "search/issues", "-f", f"q=is:pr is:open draft:true author:{author}", "-f",
                     "per_page=100", "-f", f"page={page}")
            out["partial"] |= bool(got.get("incomplete_results"))
            items += got["items"]
            if len(items) >= got["total_count"] or not got["items"]:
                break
            page += 1
    except (GhError, KeyError, TypeError, AttributeError) as e:
        out["failed"] = str(e) if isinstance(e, GhError) else "GitHub's answer wasn't a search result"
        return out
    out["drafts"] = len(items)
    for p in items:
        asked = questions(p.get("body"))
        if not asked:
            continue
        repo = "/".join(p["repository_url"].split("/")[-2:])
        since = asked_at(repo, p["number"])
        start = since or p["created_at"]
        gone = now - when(start)
        out["waiting"].append({"repo": repo, "number": p["number"], "title": p["title"], "url": p["html_url"],
                               "questions": asked, "since": start, "since_is": "asked" if since else "opened",
                               "days": max(gone.days, 0), "waited": waited(gone)})
    out["waiting"].sort(key=lambda w: (w["since"], w["url"]))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--author", default="@me", help="a GitHub login (default: whoever gh is signed in as)")
    a = ap.parse_args(argv)
    json.dump(report(a.author), sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
