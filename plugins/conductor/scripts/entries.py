"""One ledger entry, and what a set of them says together.

An entry is a JSON object, kept as one line of text. The line is always written the same way (its id first, then the
other keys sorted, no spaces, ASCII), so the same entry is the same line on every computer, and merging two copies of
the ledger is a union of lines: any order, any number of times, gives the same set. Each line carries a checksum of
itself. A line that was cut off, or changed by hand, no longer matches it: it stays in its file, is not read as an
entry, and `verify` names it until its entry is back, or an entry says that it is lost for good.

Entries are never changed or removed. Three things decide what a set of entries says:
  - An imported entry (one with "mapping") can have several versions under one id, when a later version of this plugin
    reads the same event better, or the event's repository, or its run's files, are found later. chosen() picks one, the same everywhere.
  - Any other entry has one version. Two different ones under one id are a conflict: `verify` names it, and a pass with
    one covers nothing.
  - A correction names the entry it corrects ("corrects") and takes its place, or, with "void": true, only says that
    the other is wrong. standing() is what is left.
"""
import datetime as dt
import hashlib
import json
import math
import re
import uuid

FORMAT = 1
PLUGINS = ("redteam", "mutation", "fuzz", "architect", "pr-standards", "agentops", "loopguard", "conductor")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*/(?!\.{1,2}\Z)[A-Za-z0-9._-]+\Z")
COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
STAMP = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:?\d\d)\Z")


class Damaged(ValueError):
    """A line that isn't a whole, unchanged entry."""


# ---------------------------------------------------------------- writing one

def plain(value):
    """value as JSON can hold it everywhere: NaN and infinities, and numbers past 64 bits, become text."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) >= 2 ** 63:
        return str(value)
    return value


def dumps(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def line_of(entry):
    """The line an entry is kept as. Its id comes first, so that a line that was cut off still says whose it was."""
    rest = dumps({k: v for k, v in entry.items() if k != "id"})
    return '{"id":' + dumps(entry["id"]) + ("," + rest[1:] if rest != "{}" else "}")


def checksum(entry):
    return hashlib.sha256(dumps({k: v for k, v in entry.items() if k != "sum"}).encode("ascii")).hexdigest()[:16]


def sealed(entry):
    """The entry as it is kept: without the fields that hold nothing, and with its checksum."""
    out = {k: plain(v) for k, v in entry.items() if k != "sum" and v is not None and v != "" and v != [] and v != {}}
    out["v"] = entry.get("v", FORMAT)
    out["sum"] = checksum(out)
    return out


def now():
    return dt.datetime.now(dt.timezone.utc)


def stamp(t):
    """A time as every entry writes it: UTC, to the microsecond, so that sorting the text sorts the times."""
    return t.astimezone(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"


def read_stamp(text):
    """The time a stamp names, or None. Takes a time with or without a fraction, in UTC or with an offset."""
    m = STAMP.match(text) if isinstance(text, str) else None
    if not m:
        return None
    *parts, fraction, zone = m.groups()
    try:
        t = dt.datetime(*map(int, parts), int((fraction or "0")[:6].ljust(6, "0")), dt.timezone.utc)
        if zone != "Z":
            minutes = int(zone[1:3]) * 60 + int(zone[-2:])
            t -= dt.timedelta(minutes=minutes if zone[0] == "+" else -minutes)
    except (ValueError, OverflowError):
        return None
    return t


def new_id(t=None):
    return (t or now()).strftime("%Y%m%dT%H%M%S%f") + "-" + uuid.uuid4().hex[:12]


def new(writer, plugin, kind, **fields):
    """A new entry of this computer's own, happening now."""
    t = now()
    return sealed(dict({"id": new_id(t), "at": stamp(t), "writer": writer, "plugin": plugin, "kind": kind}, **fields))


def problems(entry):
    """What is wrong with an entry somebody wants to add, one line each. Nothing when it can be added."""
    out = []

    def want(field, ok, what, needed=False):
        value = entry.get(field)
        if value is None:
            if needed:
                out.append(f"{field} is missing: {what}")
        elif not ok(value):
            out.append(f"{field} is {json.dumps(value, default=str)[:80]}: it should be {what}")

    def text(v):
        return isinstance(v, str) and bool(v.strip())

    def number(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    want("id", text, "text", needed=True)
    want("at", lambda v: read_stamp(v) is not None, "a UTC time such as 2026-01-02T03:04:05Z", needed=True)
    want("writer", text, "this computer's writer id", needed=True)
    want("plugin", lambda v: v in PLUGINS, "one of " + ", ".join(PLUGINS), needed=True)
    want("kind", text, "a short name for what it was", needed=True)
    want("repo", lambda v: isinstance(v, str) and bool(REPO.match(v)), "owner/name")
    want("pr", lambda v: isinstance(v, int) and not isinstance(v, bool) and v > 0, "a pull request's number")
    want("commit", lambda v: isinstance(v, str) and bool(COMMIT.match(v)), "a full commit id, 40 characters")
    want("area", text, "text")
    want("files", lambda v: isinstance(v, list) and all(text(f) for f in v), "a list of paths")
    want("counts", lambda v: isinstance(v, dict) and all(number(n) for n in v.values()), "numbers by name")
    want("cost_usd", lambda v: number(v) and v >= 0, "dollars")
    want("evidence", lambda v: isinstance(v, dict) and (isinstance(v.get("files"), dict) or text(v.get("none"))),
         "the files it keeps, or why there are none")
    for field in ("verdict", "severity", "note", "corrects", "pass", "session"):
        want(field, text, "text")
    want("void", lambda v: v is True, "true, or left out")
    if entry.get("void") and not entry.get("corrects"):
        out.append("void needs corrects: the id of the entry that is wrong")
    if entry.get("corrects") is not None and entry.get("corrects") == entry.get("id"):
        out.append("corrects names the entry itself")
    return out


# ---------------------------------------------------------------- reading them back

def parse(raw):
    """The entry a line holds. Raises Damaged when it holds none, or one whose checksum doesn't match."""
    try:
        entry = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except (ValueError, RecursionError) as e:
        raise Damaged(f"not JSON ({type(e).__name__})") from None
    if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"]:
        raise Damaged("not an entry: no id")
    try:
        good = entry.get("sum") == checksum(entry)
    except (ValueError, RecursionError):
        good = False
    if not good:
        raise Damaged(f"entry {entry['id'][:60]} doesn't match its checksum: it was changed or cut")
    return entry


def lines_of(data):
    """A file's lines, as bytes. Only a line feed ends one: str.splitlines would also break at characters inside one."""
    if data.startswith(b"\xef\xbb\xbf"):  # an editor's byte-order mark
        data = data[3:]
    return [ln for ln in (raw.strip(b"\r \t") for raw in data.split(b"\n")) if ln]


def imported(entry):
    return entry.get("mapping") is not None


def chosen(versions):
    """The version of one entry that readers use, whatever order they were found in: the newest reading of its event,
    then one that keeps the run's files, then one that knows the repository, then the last by its text."""
    versions = list(versions)
    if len(versions) == 1:
        return versions[0]

    def rank(entry):
        m = entry.get("mapping")
        held = entry.get("evidence")
        return (m if isinstance(m, int) else 0, isinstance(held, dict) and "files" in held, "repo" in entry, line_of(entry))
    return max(versions, key=rank)


class Ledger:
    """A set of entries, from one copy or several."""

    def __init__(self, entries=()):
        self.lines = {}     # line -> entry
        self.versions = {}  # id -> its different versions, {line: entry}
        self._standing = self._effective = None
        for e in entries:
            self.add(e)

    def add(self, entry):
        """Adds an entry as parse() or sealed() gives it. True when it is new here."""
        line = line_of(entry)
        if line in self.lines:
            return False
        self.lines[line] = entry
        self.versions.setdefault(entry["id"], {})[line] = entry
        self._standing = None
        return True

    def merge(self, other):
        for e in other.lines.values():
            self.add(e)
        return self

    def __len__(self):
        return len(self.versions)

    def __contains__(self, entry_id):
        return entry_id in self.versions

    def get(self, entry_id):
        found = self.versions.get(entry_id)
        return chosen(found.values()) if found else None

    def missing(self, other):
        """What other holds that this one lacks. Of an import, only the version readers use counts."""
        out = []
        for i, found in other.versions.items():
            mine = self.versions.get(i, {})
            if len(found) > 1 and all(imported(e) for e in found.values()):
                best = chosen(found.values())
                found = {line_of(best): best}
            out += [e for line, e in found.items() if line not in mine]
        return out

    def conflicts(self):
        """Ids of entries, other than imports, that have more than one version."""
        return sorted(i for i, vs in self.versions.items() if len(vs) > 1 and not all(imported(e) for e in vs.values()))

    def entries(self):
        """Every entry once, oldest first."""
        return sorted((chosen(vs.values()) for vs in self.versions.values()), key=lambda e: (str(e.get("at") or ""), e["id"]))

    def corrected_by(self):
        """id -> the entries that correct it, oldest first."""
        out = {}
        for e in self.entries():
            if isinstance(e.get("corrects"), str):
                out.setdefault(e["corrects"], []).append(e)
        return out

    def standing(self):
        """The ids that still say what they say.

        A correction is in effect until it is itself voided; that a later one replaced it doesn't bring back what it
        replaced. An entry falls when a correction in effect names it. A replacement also falls when what it replaced is
        voided, since the thing it describes didn't happen. Entries that correct each other in a circle all fall: there
        is no telling which is right."""
        if self._standing is None:
            self._settle()
        return self._standing

    def in_effect(self, entry_id):
        """Whether a correction still counts against what it names."""
        self.standing()
        return entry_id in self._effective

    def _settle(self):
        by = self.corrected_by()
        waiting = {i: len(by.get(i, [])) for i in self.versions}
        ready = [i for i, n in waiting.items() if n == 0]
        effective, stands, voided = set(), set(), set()
        while ready:  # an entry is settled once everything that corrects it is
            i = ready.pop()
            entry, against = self.get(i), [c for c in by.get(i, []) if c["id"] in effective]
            if any(c.get("void") for c in against):
                voided.add(i)
            if not against:
                stands.add(i)
            if not against or i not in voided and not entry.get("void"):
                effective.add(i)
            target = entry.get("corrects")
            if isinstance(target, str) and target in waiting:
                waiting[target] -= 1
                if waiting[target] == 0:
                    ready.append(target)
        for i in list(stands):
            at, seen = self.get(i), {i}
            while isinstance(at.get("corrects"), str) and not at.get("void"):
                target = at["corrects"]
                if target in voided:
                    stands.discard(i)
                if target in voided or target in seen or target not in self.versions:
                    break
                seen.add(target)
                at = self.get(target)
        self._standing, self._effective = stands, effective

    def root(self, entry_id):
        """The first entry of a line of replacements: what a pass is known by, however often its opening was corrected."""
        seen = {entry_id}
        while entry_id in self.versions:
            target = self.get(entry_id).get("corrects")
            if not isinstance(target, str) or target in seen:
                break
            seen.add(target)
            entry_id = target
        return entry_id


ACCEPTED = "damage.accepted"  # an entry that says a damaged line is lost for good: "lines" holds the lines' digests
WHOSE = re.compile(r'\{"id":("(?:[^"\\]|\\.)*")')


def digest_of_line(raw):
    return hashlib.sha256(raw).hexdigest()[:16]


def digest(ledger):
    """What a set of entries is known by: the same for every copy that says the same."""
    return hashlib.sha256("\n".join(sorted(line_of(e) for e in ledger.entries())).encode("ascii")).hexdigest()[:16]


def read(data):
    """(the entries in a file's bytes, [(the line's bytes, what is wrong)] for the lines that hold none)."""
    found, damaged = [], []
    for n, raw in enumerate(lines_of(data), 1):
        try:
            found.append(parse(raw))
        except Damaged as e:
            damaged.append((raw, f"line {n}: {e}"))
    return found, damaged


def lost(damaged, ledger):
    """What is wrong with those of a copy's damaged lines whose entry isn't in the copy as well, each with the line's
    digest. A write that was cut off is done again the next time, and a line changed by hand is added again from another
    copy: then the bad line, which stays, has cost nothing. A line cut before its id ended says nothing about whose it
    was, so it counts as lost until an entry accepts that. An import can have several versions: the bad line has to be one
    that is here, by how it starts or by the checksum it still carries."""
    accepted = {d for e in ledger.entries() if e.get("kind") == ACCEPTED and e["id"] in ledger.standing()
                and isinstance(e.get("lines"), list) for d in e["lines"] if isinstance(d, str)}

    def here(text):
        m, sums = WHOSE.match(text), re.findall(r'"sum":"([0-9a-f]{16})"', text)
        try:
            held = ledger.versions.get(json.loads(m.group(1)), {}) if m else {}
        except ValueError:
            held = {}
        return any(not imported(e) or line.startswith(text) or e["sum"] in sums for line, e in held.items())

    out = []
    for raw, why in damaged:
        if not here(raw.decode("utf-8", "replace")) and digest_of_line(raw) not in accepted:
            out.append(f"{why} [{digest_of_line(raw)}]")
    return out
