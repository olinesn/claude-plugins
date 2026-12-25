#!/usr/bin/env python3
"""GitHub searches for /architect:compare: the only thing its searcher agent can run (web_guard.py refuses the rest).

    github_search.py --run DIR repos [--readme | --topic] QUERY...    repositories by words in their name and description,
                                                                 README or topics
    github_search.py --run DIR code [--language LANG] QUERY...        files that hold all these words, by repository
    github_search.py --run DIR read OWNER/REPO...                     what repositories are: README, stars, dates, forks
    github_search.py --run DIR owner LOGIN...                         an owner's other repositories
    github_search.py --run DIR file OWNER/REPO PATH                   one file
    github_search.py --run DIR log                                    every query of this run, with its number of results

Each QUERY is one search, quoted as a whole: 'camera trigger "dropped frames"'. Its words must all match; words in
double quotes are one phrase. At most 6 queries or 8 repositories in one call.

DIR is the run's folder, made by `compare.py prepare`. This script:
- refuses a query, a language or a file's path that holds a name on the owner's lists, the compared project's, this
  repository's or this machine's
  (review/scripts/web_guard.py has the rules), and never prints which word it was;
- reads only repositories that a search of this run turned up, or that such a one is related to;
- leaves the compared project itself, its forks and private repositories out of the results;
- stops at 45 calls a run, and waits when GitHub's limit is used up (10 code searches and 30 others a minute, for the
  whole account, so searchers at work together share them);
- writes each call to DIR/searches.jsonl.
It only reads. Needs a signed-in `gh`. Exit 0 when every query ran, 1 when one was refused or failed, 2 on a usage error."""
import argparse, base64, json, os, re, shlex, subprocess, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "review", "scripts"))
import web_guard  # noqa: E402

CALLS, QUERIES, REPOS, LIMIT = 45, 6, 8, 30
REPO = re.compile(r"[\w.-]+/[\w.-]+")
FIELDS = """nameWithOwner description stargazerCount createdAt pushedAt isArchived isFork parent{nameWithOwner}
 primaryLanguage{name} licenseInfo{spdxId} repositoryTopics(first:12){nodes{topic{name}}}
 forks(first:8,orderBy:{field:PUSHED_AT,direction:DESC}){totalCount nodes{nameWithOwner pushedAt}}
 tree:object(expression:"HEAD:"){... on Tree{entries{name type}}}
 a:object(expression:"HEAD:README.md"){... on Blob{text}} b:object(expression:"HEAD:README.rst"){... on Blob{text}}
 c:object(expression:"HEAD:readme.md"){... on Blob{text}} d:object(expression:"HEAD:README"){... on Blob{text}}"""


class Failed(Exception):
    """This call can't be made or didn't work. Its text is safe to print."""


def gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                       stdin=subprocess.DEVNULL)
    if r.returncode and not (r.stdout.strip() and args[:2] == ("api", "graphql")):  # a repository that is gone: the rest
        raise Failed(" ".join((r.stderr.strip() or f"gh exited {r.returncode}").split())[:200])
    return r.stdout


class Run:
    def __init__(self, folder, sleep=time.sleep, now=time.time):
        self.folder, self.sleep, self.now = folder, sleep, now
        self.log = os.path.join(folder, "searches.jsonl")
        try:
            with open(os.path.join(folder, "run.json"), encoding="utf-8") as f:
                self.about = json.load(f)
            self.own = {r.lower() for r in self.about["own"]}
            self.names = [str(n) for n in self.about["names"]]
        except (OSError, ValueError, KeyError, TypeError):
            raise Failed("--run doesn't name a folder that compare.py prepare made") from None
        self.calls = []
        if os.path.exists(self.log):
            with open(self.log, encoding="utf-8") as f:
                self.calls = [json.loads(line) for line in f if line.strip()]
        self.seen = {r.lower() for c in self.calls for r in c.get("repos", [])}

    def is_own(self, repo):
        """The compared project, or a repository of the same name (a fork of it)."""
        return repo.lower() in self.own or repo.lower().split("/")[-1] in {o.split("/")[-1] for o in self.own}

    def record(self, kind, query, repos, **more):
        entry = dict({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now())), "kind": kind, "query": query,
                      "repos": repos}, **more)
        with open(self.log, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.calls.append(entry)
        self.seen |= {r.lower() for r in repos}

    def spent(self):
        return sum("refused" not in c for c in self.calls)

    def allowed(self, texts):
        """Raises Failed when one of these may not be sent, or the lists can't be read."""
        try:
            kinds = web_guard.private_kinds(texts, os.getcwd(), self.names)
        except web_guard.Unknown as e:
            raise Failed(f"Not sent: whether it holds a private name can't be checked: {e}") from None
        if kinds:
            self.record("refused", "(not kept)", [], refused=kinds)
            raise Failed(f"Not sent: it names something private ({', '.join(kinds)}). Say what the thing is instead. This "
                         "doesn't say which word it was.")

    def call(self, resource, *args):
        """One gh call, once GitHub's limit for it (search, code_search, graphql, core) allows one."""
        if self.spent() >= CALLS:
            raise Failed(f"Not sent: this run's {CALLS} calls are used up. Write your answer from what you have")
        for attempt in (1, 2):
            left = json.loads(gh("api", "rate_limit"))["resources"].get(resource, {})
            if left.get("remaining", 1) < 1:
                self.sleep(min(max(left.get("reset", 0) - self.now(), 0) + 1, 65))
            try:
                return gh(*args)
            except Failed as e:
                if attempt == 2 or "rate limit" not in str(e).lower():
                    raise
                self.sleep(30)

    # ------------------------------------------------------------ the commands

    def search(self, kind, query, options, given=()):
        """given: what else the searcher wrote for this search, as it wrote it."""
        self.allowed([query, *given])
        try:
            words = shlex.split(query)
        except ValueError:  # an apostrophe
            words = query.split()
        fields = "repository,path" if kind == "code" else "fullName,description,stargazersCount,pushedAt,isFork"
        # public ones only: gh also finds the private repositories the user's account can open
        rows = json.loads(self.call("code_search" if kind == "code" else "search", "search", kind, "--limit",
                                    str(LIMIT * 2 if kind == "code" else LIMIT), "--json", fields,
                                    *([] if kind == "code" else ["--visibility=public"]), *options, "--", *words))
        rows = [r for r in rows if not (kind == "code" and r["repository"].get("isPrivate"))]
        found = {}
        for r in rows:
            name = r["repository"]["nameWithOwner"] if kind == "code" else r["fullName"]
            found.setdefault(name, []).append(r)
        kept = {n: rs for n, rs in found.items() if not self.is_own(n)}
        known = {n for n in kept if n.lower() in self.seen}
        self.record(kind, " ".join([query, *options]), list(kept), results=len(rows))
        print(f"### {kind}: {query}\n{len(rows)} results" + (", at the limit: narrow it" if kind != "code" and len(rows)
              == LIMIT else "") + (f"; {len(found) - len(kept)} left out: the project itself" if len(kept) < len(found) else ""))
        lists = [n for n in kept if kind != "code" and re.search(r"awesome|papers|arxiv", n, re.I)]  # READMEs that hold every word
        if lists:
            print("Link lists: " + ", ".join(lists))
        for name, rs in kept.items():
            if name in lists:
                continue
            if kind == "code":
                print(f"{name}: " + ", ".join(r["path"] for r in rs[:4]) + (f" and {len(rs) - 4} more" if len(rs) > 4 else ""))
            elif name in known:
                print(f"{name} (listed before)")
            else:
                r = rs[0]
                print(f"{name} | {r['stargazersCount']} stars | pushed {r['pushedAt'][:10]}" + (" | fork" if r["isFork"]
                      else "") + f" | {' '.join((r['description'] or '').split())[:140]}")

    def need_seen(self, repos):
        for r in repos:
            if not REPO.fullmatch(r) or r.lower() not in self.seen:
                raise Failed(f"{r}: only repositories that a search of this run listed can be read")
            if self.is_own(r):
                raise Failed("that is the project itself")

    def read(self, repos, chars):
        self.need_seen(repos)
        parts = [f'r{i}:repository(owner:"{r.split("/")[0]}",name:"{r.split("/")[1]}"){{{FIELDS}}}'
                 for i, r in enumerate(repos)]
        data = json.loads(self.call("graphql", "api", "graphql", "-f", "query=query{" + " ".join(parts) + "}")).get("data") or {}
        got = [r for r in data.values() if r]
        related = [n for r in got for n in [(r.get("parent") or {}).get("nameWithOwner"),
                                            *(f["nameWithOwner"] for f in r["forks"]["nodes"])] if n]
        self.record("read", " ".join(repos), [r["nameWithOwner"] for r in got] + related, results=len(got))
        for asked, r in zip(repos, data.values()):
            if not r:
                print(f"\n=== {asked}: it can't be read")
                continue
            text = next((r[k]["text"] for k in "abcd" if (r.get(k) or {}).get("text")), "")
            text = re.sub(r"\n\s*\n+", "\n", re.sub(r"<[^>]*>|!?\[!?\[[^\]]*\]\([^)]*\)\]\([^)]*\)|!\[[^\]]*\]\([^)]*\)", "", text))
            print(f"\n=== {r['nameWithOwner']} | {r['stargazerCount']} stars | made {r['createdAt'][:10]}, pushed "
                  f"{r['pushedAt'][:10]}" + (" | archived" if r["isArchived"] else "")
                  + (f" | fork of {(r['parent'] or {}).get('nameWithOwner')}" if r["isFork"] else "")
                  + f" | {(r['primaryLanguage'] or {}).get('name') or 'no language'} | licence "
                  + f"{(r['licenseInfo'] or {}).get('spdxId') or 'none found'}\n"
                  + f"About: {r['description'] or '-'}\nTopics: "
                  + (", ".join(n["topic"]["name"] for n in r["repositoryTopics"]["nodes"]) or "-")
                  + f"\nForks: {r['forks']['totalCount']}, latest pushes: "
                  + (", ".join(f"{f['nameWithOwner']} {(f['pushedAt'] or '')[:10]}" for f in r["forks"]["nodes"]) or "-")
                  + "\nTop level: " + ", ".join(e["name"] + ("/" if e["type"] == "tree" else "")
                                                for e in ((r["tree"] or {}).get("entries") or [])[:40])
                  + f"\nREADME{f', first {chars} of {len(text)} characters' if len(text) > chars else ''}:\n{text[:chars].strip()}")

    def owner(self, login):
        if not re.fullmatch(r"[\w-]+", login) or login.lower() not in {r.split("/")[0] for r in self.seen}:
            raise Failed(f"{login}: only the owner of a repository that a search of this run listed")
        rows = json.loads(self.call("core", "api", f"users/{login}/repos?sort=pushed&per_page=60"))
        rows = [r for r in rows if not self.is_own(r["full_name"])]
        self.record("owner", login, [r["full_name"] for r in rows], results=len(rows))
        print(f"### {login}: {len(rows)} repositories, latest push first")
        for r in rows:
            print(f"{r['full_name']} | {r['stargazers_count']} stars | pushed {(r['pushed_at'] or '')[:10]}"
                  + (" | fork" if r["fork"] else "") + f" | {' '.join((r['description'] or '').split())[:140]}")

    def file(self, repo, path, chars):
        self.need_seen([repo])
        if not re.fullmatch(r"[\w./ @+-]+", path) or ".." in path.split("/") or path.startswith("/"):
            raise Failed("that is not a path in a repository")
        self.allowed([path])
        given = json.loads(self.call("core", "api", f"repos/{repo}/contents/{path.replace(' ', '%20')}"))
        self.record("file", f"{repo} {path}", [repo], results=1)
        if isinstance(given, list):
            print(f"### {repo} {path}/\n" + ", ".join(e["name"] + ("/" if e["type"] == "dir" else "") for e in given))
            return
        text = base64.b64decode(given.get("content") or "").decode("utf-8", "replace")
        print(f"### {repo} {path}" + (f", first {chars} of {len(text)} characters" if len(text) > chars else "")
              + f"\n{text[:chars]}")

    def show_log(self):
        for c in self.calls:
            print(f"- {c['kind']}: " + (f"not sent, it held {', '.join(c['refused'])}" if "refused" in c else
                                        f"`{c['query']}`: {c['results']} results"))
        print(f"{self.spent()} calls of {CALLS}, {len(self.calls) - self.spent()} refused")


def main(argv=None, sleep=time.sleep, now=time.time):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", metavar="DIR", required=True)
    sub = ap.add_subparsers(dest="what", required=True)
    p = sub.add_parser("repos")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--readme", action="store_true")
    where.add_argument("--topic", action="store_true")
    p.add_argument("query", nargs="+")
    p = sub.add_parser("code")
    p.add_argument("--language")
    p.add_argument("query", nargs="+")
    p = sub.add_parser("read")
    p.add_argument("--chars", type=int, default=2500)
    p.add_argument("repo", nargs="+")
    sub.add_parser("owner").add_argument("login", nargs="+")
    p = sub.add_parser("file")
    p.add_argument("--chars", type=int, default=5000)
    p.add_argument("repo")
    p.add_argument("path")
    sub.add_parser("log")
    a = ap.parse_args(argv)
    for given, most in ((getattr(a, "query", []), QUERIES), (a.repo if a.what == "read" else [], REPOS),
                        (getattr(a, "login", []), QUERIES)):
        if len(given) > most:
            ap.error(f"at most {most} in one call")
    failed = False
    try:
        run = Run(a.run, sleep, now)
    except Failed as e:
        ap.error(str(e))
    if a.what == "log":
        run.show_log()
        return 0
    if a.what == "repos":
        # a topic is one word with dashes: every word of the query must be one of the repository's topics
        jobs = [lambda q=q: run.search("repos", " ".join(f"topic:{w}" for w in q.split()) if a.topic else q,
                                       ["--match=readme"] if a.readme else [], [q]) for q in a.query]
    elif a.what == "code":
        if a.language and not re.fullmatch(r"[\w+# -]+", a.language):
            ap.error("--language is a language's name")
        jobs = [lambda q=q: run.search("code", q, [f"--language={a.language}"] if a.language else [], [a.language or ""]) for q in a.query]
    elif a.what == "read":
        jobs = [lambda: run.read(list(dict.fromkeys(a.repo)), min(a.chars, 8000))]
    elif a.what == "owner":
        jobs = [lambda login=login: run.owner(login) for login in a.login]
    else:
        jobs = [lambda: run.file(a.repo, a.path, min(a.chars, 20000))]
    for job in jobs:
        try:
            job()
        except (Failed, subprocess.TimeoutExpired, OSError, ValueError, KeyError) as e:
            failed = True
            print(str(e) if isinstance(e, Failed) else f"It failed: {type(e).__name__}")
    print(f"({run.spent()} of {CALLS} calls used)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
