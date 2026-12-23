#!/usr/bin/env python3
"""Guard the reviewer's web calls: a PreToolUse hook on WebSearch and WebFetch.

The reviewer (agent type architect:architect) reads a whole private session record before it searches. When a call
comes from it, this refuses:
- any web call, unless its brief says `Mode: approach`: only an approach review reads the manuals of the tools a
  session uses. The mode is the first `Mode:` line of the subagent's first message, from its own transcript, so no
  later message can change it. A mode that can't be found is a refusal too;
- a call that holds a private name in anything it sends (WebSearch's query and its lists of sites, WebFetch's url and
  prompt): one on the owner's list, the machine's user name, or its host name up to the first dot.
The list is the one pr-standards keeps: $PR_STANDARDS_PRIVATE_NAMES, else ~/.claude/private-names.txt, one name per
line, `name => what to write instead`, # for a comment. Names match as pr-standards' pr_check.py matches them: in any
capitals, with any spacing, dash or underscore between any two characters, even inside a longer word. Here a name also
matches with or without its accents, with any punctuation between its own words (quill.feather), and where %xx or +
stands for some of it. A machine's name that says nothing (root, runner, localhost) isn't private, and one of 1 to 3
letters counts only as a word of its own, or it would refuse nearly every search.

Any call from the session itself or another agent gets no answer, so it goes on as usual. So does an event this can't
read. Each refusal adds a line to ~/.claude/architect/web-guard.log: the time, the rule and the agent's id, never the
name, the query or the address; the reason given to the reviewer doesn't hold them either.

It reads names, not meaning: it can't tell that a search describes a private project in ordinary words, and doesn't
catch a name that is encoded (base64), misspelt, shortened, in another order or alphabet, or split over two calls. The
reviewer's instructions still tell it what not to send.

Usage (from hooks.json): web_guard.py, with the hook's JSON on standard input.
"""
import codecs, getpass, html, json, os, re, socket, sys, time, unicodedata
from urllib.parse import unquote

REVIEWER = "architect:architect"  # not a bare "architect": that is somebody's own agent, whose searches are theirs
WEB_TOOLS = ("WebSearch", "WebFetch")
MODE = re.compile(r"^Mode:[ \t]*([\w-]*)", re.M)
# as in pr-standards' pr_check.py (each plugin is installed alone, so this is a copy): what may stand between any two
# characters of a name. Spaces of any kind, any dash, an underscore, markdown's * ` ~ (fold drops the invisible ones)
NAME_SPACING = r"[\s_*`~\-\u2010-\u2015\u2212\ufe58\ufe63\uff0d]*"
WORD_SPACING = r"[\W_]*"  # and between a name's own words: any punctuation (quill.feather, quill/feather)
# user and host names that every machine of a kind has: they name nobody, and "mac" or "user" would refuse most searches
GENERIC = set("""root user users admin administrator guest nobody default test home me ubuntu debian fedora centos alpine
    docker container node vscode codespace codespaces runner runneradmin jenkins ec2user azureuser vagrant pi claude
    sandbox localhost local host server computer desktop laptop pc vm mac macbook macbookpro macbookair macmini macstudio
    imac windows linux runsc""".split())
WAITS = (0.1, 0.2, 0.4, 0.8)  # seconds: Claude Code writes transcripts in the background, so one can be late


class Unknown(Exception):
    """Something this must know to let the call through, and can't find out. Its text is safe to show."""


# ---------------------------------------------------------------- private names

def fold(text):
    """Text as names are compared: lower case, wide letters as plain ones, no accents, no invisible characters."""
    return "".join(c for c in unicodedata.normalize("NFKD", text)
                   if unicodedata.category(c) not in ("Mn", "Me", "Cf")).casefold()


def pattern(name):
    """A regex for a private name, or None when it has no characters to match."""
    # a dot splits too (jane.doe is also jane-doe), unless a single letter stands beside it
    words = [w for w in re.split(r"[\s_-]+|(?<=[^\W_]{2})\.(?=[^\W_]{2})", fold(name)) if w]
    return re.compile(WORD_SPACING.join(NAME_SPACING.join(re.escape(c) for c in w) for w in words)) if words else None


def listed_names():
    """The names on the owner's list; [] when there is none. Raises Unknown when there is one this can't read."""
    chosen = os.environ.get("PR_STANDARDS_PRIVATE_NAMES")
    path = chosen or os.path.join(os.path.expanduser("~"), ".claude", "private-names.txt")
    try:
        with open(path, "rb") as f:
            raw = f.read()
        utf16 = raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))  # what PowerShell's > writes
        lines = raw.decode("utf-16" if utf16 else "utf-8-sig").splitlines()
    except FileNotFoundError:
        if not chosen:
            return []
        raise Unknown("the owner's list of private names isn't where PR_STANDARDS_PRIVATE_NAMES says") from None
    except (OSError, UnicodeDecodeError):
        raise Unknown("the owner's list of private names can't be read") from None
    return [name for name in (line.split("#", 1)[0].partition("=>")[0].strip() for line in lines) if name]


def machine_names():
    """[(what it is, name)]: the machine's user name and short host name, without those that name nobody."""
    users = {os.environ.get(k) or "" for k in ("LOGNAME", "USER", "USERNAME")}
    try:
        users.add(getpass.getuser())
    except Exception:  # no such variable and no password database entry (a container's numeric user)
        pass
    names = [("this machine's user name", u) for u in sorted(users)]
    names.append(("this machine's host name", socket.gethostname().split(".")[0]))
    return [(what, n) for what, n in names if n and re.sub(r"[\W_]+", "", fold(n)) not in GENERIC]


def forms(text):
    """The ways to read a query, address or prompt: as written, and with its %xx (even twice encoded), + and HTML
    entities turned into what they stand for."""
    out = [text]
    for _ in range(3):
        text = html.unescape(unquote(text))
        if text == out[-1]:
            break
        out.append(text)
    return [fold(t) for t in out + [t.replace("+", " ") for t in out]]


def private_kinds(texts):
    """What kinds of private name these texts hold, in plain words; never the names themselves."""
    read = [form for t in texts for form in forms(t)]
    kinds = []
    for what, name in [("a name on the owner's private list", n) for n in listed_names()] + machine_names():
        rx = pattern(name)
        if rx and what.startswith("this machine") and len(re.sub(r"[\W_]+", "", name)) < 4:
            rx = re.compile(rf"(?<![^\W_]){rx.pattern}(?![^\W_])")
        if rx and what not in kinds and any(rx.search(t) for t in read):
            kinds.append(what)
    return kinds


# ---------------------------------------------------------------- the reviewer's mode

def brief(event, sleep=time.sleep):
    """The first message the calling subagent got. Raises Unknown when its transcript doesn't give it.

    The event names the session's transcript, <session>.jsonl, and the subagent's id; the subagent's own transcript is
    <session>/subagents/agent-<id>.jsonl. Its brief is the first `user` entry, not always the first line: messages the
    user had queued stand before it, as attachments."""
    session, agent = event.get("transcript_path"), event.get("agent_id")
    if not (isinstance(session, str) and session.endswith(".jsonl") and isinstance(agent, str)
            and re.fullmatch(r"[\w-]+", agent)):
        raise Unknown("the call doesn't say which transcript is yours")
    path = os.path.join(os.path.expanduser(session[:-len(".jsonl")]), "subagents", f"agent-{agent}.jsonl")
    for wait in (*WAITS, None):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue  # a line still being written
                    if isinstance(entry, dict) and entry.get("type") == "user":
                        content = (entry.get("message") or {}).get("content")
                        if isinstance(content, str):
                            return content
                        return "\n".join(str(b.get("text", "")) for b in content or [] if isinstance(b, dict))
        except OSError:
            pass
        if wait:
            sleep(wait)
    raise Unknown("your transcript, which holds your brief, couldn't be read")


# ---------------------------------------------------------------- the hook

def strings(value):
    """Every string in a tool's input, at any depth: whatever it is called, it is sent."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = list(value.values())
    return [s for v in value for s in strings(v)] if isinstance(value, list) else []


def refusal(event, sleep=time.sleep):
    """(rule for the log, reason for the reviewer) when this call may not go out, else None."""
    if event.get("agent_type") != REVIEWER or event.get("tool_name") not in WEB_TOOLS:
        return None
    try:
        mode = MODE.search(brief(event, sleep))
        if not mode or mode.group(1).lower() != "approach":
            return "mode", ("Refused: web tools are for approach reviews, and your brief doesn't say `Mode: approach`. "
                            "Go on without them: judge from the session's record and the repository, and say in a "
                            "finding what you couldn't check.")
        kinds = private_kinds(strings(event.get("tool_input")))
    except Unknown as e:
        why = str(e)
    except Exception as e:
        why = f"the check itself failed ({type(e).__name__})"
    else:
        if not kinds:
            return None
        return "private name", (f"Not sent: this search or address names something private ({', '.join(kinds)}). "
                                "Describe it by what it is instead (\"a computer that records video\"); names of "
                                "commercial products and open-source tools are fine. The name also counts inside a "
                                "longer word and with spaces or dashes in it. This doesn't say which word it was.")
    return "unknown", (f"Refused: web tools are for approach reviews and may not send a private name, and that can't be "
                       f"checked for this call: {why}. Go on without them, and say in a finding what you couldn't "
                       "check.")


def log(rule, agent):
    """One line per refusal: the time, the rule and the agent's id. Never what was refused."""
    folder = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "architect")
    agent = agent if isinstance(agent, str) and re.fullmatch(r"[\w-]{1,64}", agent) else "-"
    try:
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "web-guard.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {rule} {agent}\n")
    except OSError:
        pass


def main():
    try:
        event = json.loads(sys.stdin.buffer.read())
    except Exception:
        return 0  # fail open, as every hook here does: it can't tell whose call this is
    refused = refusal(event) if isinstance(event, dict) else None
    if refused:
        rule, reason = refused
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
        log(rule, event.get("agent_id"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
