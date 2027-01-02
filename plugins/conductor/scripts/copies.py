"""Where the ledger is kept, and how its copies are brought level.

~/.conductor/config.json (or $CONDUCTOR_HOME's) lists the places: this computer's own copy, and any other plain folder,
such as one a cloud drive syncs. In each, the entries are in entries/, one file for each computer that writes there, so
that two computers never write the same file: a drive that syncs would keep only one of two versions. A folder's copy is
all of its files together. The files that entries keep are in evidence/ (evidence.py).

The ledger never goes to GitHub, or to any git remote: a folder inside a git working tree is refused, each time.

Bringing the copies level only ever adds. A place that can't be reached is skipped, and gets what it lacks the next
time. A folder is known by a marker file that this computer made when it was added (each computer has its own, so that a
drive never has to choose between two): without it, the folder is a mount point with nothing mounted, or another folder,
and nothing is written there.
"""
import contextlib
import errno
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import uuid

import evidence
from entries import Ledger, digest, imported, line_of, lost, read

try:
    import fcntl  # macOS, Linux
except ImportError:  # Windows
    fcntl = None
    import msvcrt

MARKERS = "computers"
OWN = "this computer"


class Trouble(Exception):
    """Something the caller has to be told about, and that stops the command."""


class NotReached(Exception):
    """A copy that can't be read or written now."""


def seconds(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def home():
    return os.environ.get("CONDUCTOR_HOME") or os.path.join(os.path.expanduser("~"), ".conductor")


def write_whole(path, text):
    """Replaces a file at once: a reader sees the old text or the new, never a part."""
    fd, tmp = tempfile.mkstemp(prefix=".writing-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def in_git(path):
    """The git working tree a path is in, or would be: the first folder on the way up that holds a .git. None when it is
    in none."""
    for at in {os.path.abspath(path), os.path.realpath(path)}:
        while True:
            if os.path.lexists(os.path.join(at, ".git")):
                return at
            if os.path.dirname(at) == at:
                break
            at = os.path.dirname(at)
    return None


def in_time(what, wait):
    """what(beat), given up when it hasn't called beat for wait seconds: a drive that hangs can't be interrupted, only
    left behind."""
    got, last = {}, [time.monotonic()]

    def beat():
        last[0] = time.monotonic()

    def run():
        try:
            got["value"] = what(beat)
        except BaseException as e:
            got["error"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    while t.is_alive():
        t.join(min(0.2, wait))
        if t.is_alive() and time.monotonic() - last[0] > wait:
            raise NotReached(f"it didn't answer in {wait:g} s")
    if "error" in got:
        raise got["error"]
    return got["value"]


@contextlib.contextmanager
def locked(name="lock", wait=None):
    """One ledger command at a time writes on this computer. The system lets go of the lock when its process ends,
    however it ends. Each folder besides this computer's own has a lock of its own, so that a drive that hangs keeps
    nobody from recording."""
    wait = seconds("CONDUCTOR_LOCK_WAIT", 60) if wait is None else wait
    tree = in_git(home())
    if tree:
        raise Trouble(f"{home()} is inside a git working tree ({tree}), and nothing of the ledger may ever be committed or "
                      "pushed: nothing was recorded or read. Set $CONDUCTOR_HOME to a folder outside")
    os.makedirs(home(), mode=0o700, exist_ok=True)
    f = open(os.path.join(home(), name), "a")
    try:
        end = time.monotonic() + wait
        while True:
            try:
                if fcntl:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as e:
                if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES, errno.EDEADLK):
                    raise Trouble(f"{os.path.join(home(), name)} can't be locked: {e.strerror or e}") from None
                if time.monotonic() >= end:
                    raise Trouble(f"another ledger command has been at work for over {wait:g} s; nothing was done: "
                                  "try again") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            if fcntl:
                fcntl.flock(f, fcntl.LOCK_UN)
            else:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        f.close()


# ---------------------------------------------------------------- the config

def config_path():
    return os.path.join(home(), "config.json")


def read_config():
    """The config, or None when there is none yet. One that can't be read stops the command: starting afresh would give
    this computer a second writer id and forget the other places."""
    try:
        with open(config_path(), encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise Trouble(f"{config_path()} can't be read ({type(e).__name__}: {e}): repair it by hand, nothing was done") from None
    ok = (isinstance(cfg, dict) and isinstance(cfg.get("writer"), str) and re.fullmatch(r"[A-Za-z0-9-]{4,64}", cfg["writer"])
          and isinstance(cfg.get("copies"), list) and all(
              isinstance(c, dict) and all(isinstance(c.get(k), str) and c[k] for k in ("name", "path")) for c in cfg["copies"]))
    if not ok or len({c["name"] for c in cfg["copies"]}) < len(cfg["copies"]):
        raise Trouble(f"{config_path()} should hold a writer id and a list of copies, each with a name of its own and a "
                      "path: repair it by hand, nothing was done")
    return cfg


def config():
    """The config, made the first time: a random writer id, and this computer's own copy. Call it with the lock held."""
    cfg = read_config()
    if cfg is None:
        cfg = {"writer": "w-" + uuid.uuid4().hex[:16],
               "copies": [{"name": OWN, "path": os.path.join(home(), "ledger")}]}
        write_whole(config_path(), json.dumps(cfg, indent=2) + "\n")
    return cfg


# ---------------------------------------------------------------- how the last updates went

IMPORT, UPDATE = "(import)", "(update)"  # beside the copies' names: what isn't about one copy


def read_state():
    try:
        with open(os.path.join(home(), "state.json"), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) and isinstance(state.get("parts"), dict) else {}


def note(results, every=True):
    """Writes down how an update went, for the Stop hook (auto.py) and the `copies` command: {name: what was wrong, or None}.
    A part that is wrong keeps the time since when, and on how many days it was tried and failed; one that is right again
    starts afresh. With every, parts that aren't
    named are forgotten: a copy that was taken out of the config."""
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    with locked():
        was = read_state().get("parts", {})
        parts = {} if every else dict(was)
        for name, why in results.items():
            old = was.get(name) if isinstance(was.get(name), dict) else {}
            known = isinstance(old.get("since"), (int, float)) and isinstance(old.get("days"), int)
            parts[name] = {"good": now} if why is None else {
                "good": old.get("good"), "since": old["since"] if known else now, "why": why, "day": today,
                "days": old["days"] + (old.get("day") != today) if known else 1}
        write_whole(os.path.join(home(), "state.json"), json.dumps({"tried": now, "parts": parts}, indent=2) + "\n")


# ---------------------------------------------------------------- a folder

class FolderCopy:
    def __init__(self, item, writer):
        self.name, self.writer = item["name"], writer
        self.path = os.path.abspath(os.path.expanduser(item["path"]))
        self.own = os.path.realpath(self.path) == os.path.realpath(os.path.join(home(), "ledger"))
        self.damaged, self.ledger = [], None

    def refuse_git(self):
        inside = [self.path] + [os.path.join(self.path, d) for d in ("entries", "share", MARKERS, evidence.STORE)]
        tree = next(filter(None, map(in_git, inside)), None)
        with contextlib.suppress(OSError), os.scandir(inside[-1]) as kept:
            tree = tree or next((e.path for e in kept if os.path.lexists(os.path.join(e.path, ".git"))), None)
        if tree:
            raise NotReached(f"{self.path} is inside a git working tree ({tree}), and the ledger must never be committed or "
                             "pushed: keep it in a folder outside" + (" ($CONDUCTOR_HOME sets one)" if self.own else ""))

    def marker(self):
        return os.path.join(self.path, MARKERS, self.writer + ".json")

    def create(self):
        """Makes the folder and this computer's marker in it. The folder above it has to be there."""
        self.refuse_git()
        with contextlib.suppress(FileExistsError):
            os.mkdir(self.path, 0o700)
        os.makedirs(os.path.dirname(self.marker()), mode=0o700, exist_ok=True)
        write_whole(self.marker(), json.dumps({
            "computer": self.writer, "about": "This folder is a copy of the conductor plugin's ledger, and this computer writes to "
            "it. Start with LEDGER.md. Entries are only ever added to entries/: don't change or remove a line there."}) + "\n")

    def in_time(self, what):
        """what(beat) on this copy's files. A drive that doesn't answer counts as not reached."""
        try:
            return in_time(what, seconds("CONDUCTOR_FOLDER_WAIT", 30))
        except OSError as e:
            raise NotReached(f"{type(e).__name__}: {e.strerror or e}") from None

    def reach(self):
        self.ledger, self.damaged = self.in_time(lambda beat: self.read())
        return self.ledger

    def held(self, what="lock-"):
        """This copy's own lock: one command here at a time changes it."""
        name = what + hashlib.sha256(self.path.encode("utf-8", "backslashreplace")).hexdigest()[:16]
        return locked(name, seconds("CONDUCTOR_FOLDER_WAIT", 30) * 0.8)

    def fill(self, everything, then):
        """Adds what the copy lacks, then does the rest with what it holds now. Returns (how many it added, what then
        gave). It reads the copy again first: another command here may have filled it since. For this computer's own copy,
        hold the lock."""
        def run(beat):
            with contextlib.nullcontext() if self.own else self.held():
                self.ledger, self.damaged = self.read()
                beat()
                return self.add(self.ledger.missing(everything)), then(self, beat)
        return self.in_time(run)

    def evidence_wrong(self, everything, deep=False):
        """[(entry, {file: what is wrong})] for the evidence that this copy lacks."""
        def run(beat):
            found = ((e, evidence.wrong(self.path, e, deep, beat)) for e in everything.entries())
            return [(e, bad) for e, bad in found if bad]
        return self.in_time(run)

    def strays(self, everything):
        """({import's id: folder}, [folders]) of the kept files that no entry names. A command stopped after it copied them
        and before it wrote the entry, or the line that named them is lost: an import's can be written again from them."""
        named = {evidence.folder_name(e["id"], e["evidence"]["files"]) for e in everything.lines.values() if evidence.files_of(e)}

        def run(beat):
            try:
                left = sorted(n for n in os.listdir(os.path.join(self.path, evidence.STORE)) if not n.startswith(".") and n not in named)
            except FileNotFoundError:
                left = []
            again = {}
            for e in everything.entries() if left else []:
                beat()
                found = evidence.left_behind(self.path, e) if imported(e) and not evidence.files_of(e) else None
                if found:
                    again[e["id"]] = found["folder"].split("/")[-1]
            return again, [n for n in left if n not in again.values()]
        return self.in_time(run)

    def bring_evidence(self, everything, others, deep=False):
        """Copies in the evidence this copy lacks, from others that have it. Returns (how many files came, what is still
        lacking, one line each)."""
        def run(beat):
            came, still = 0, []
            with self.held("lock-files-"):
                evidence.tidy(self.path)
                for e in everything.entries():
                    for rel, why in evidence.wrong(self.path, e, deep, beat).items():
                        try:
                            there = evidence.bring(self.path, e, rel, [c.path for c in others], beat)
                        except OSError as err:  # this file alone: the next may well go in
                            there, why = False, f"{why}, and can't be put back: {err.strerror or err}"
                        came += there
                        if not there:
                            still.append(f"{e['id']}: {rel}: {why}")
            return came, still
        return self.in_time(run)

    def read(self):
        """What the folder holds. It makes nothing: this computer's own copy is made by the first line added to it."""
        self.refuse_git()
        if not self.own and not os.path.isfile(self.marker()):
            raise NotReached("the folder, or this computer's marker in it, isn't there: is the drive mounted? (add-copy "
                             "adds a folder)")
        ledger, damaged = Ledger(), []
        try:
            names = os.listdir(os.path.join(self.path, "entries"))
        except FileNotFoundError:  # nothing was ever written here
            names = []
        for path in sorted(os.path.join(self.path, "entries", n) for n in names if n.endswith(".jsonl")):
            with open(path, "rb") as f:
                entries, wrong = read(f.read())
            for e in entries:
                ledger.add(e)
            damaged += [(raw, f"{os.path.basename(path)}, {why}") for raw, why in wrong]
        return ledger, damaged

    def lost(self):
        return lost(self.damaged, self.ledger)

    def wrote(self, entry):
        """Whether an entry is in the copy after adding it failed: a disk can take the line and then not confirm it. None
        when that can't be told."""
        try:
            self.ledger, self.damaged = self.read()
        except (NotReached, OSError):
            return None
        return line_of(entry) in self.ledger.lines

    def behind(self, names_known=True):
        """Which of the two files made from the entries is missing, or was made from other entries than this copy holds.
        SUMMARY.md in a shared folder is for a computer that has the owner's list of names, so only one looks at it."""
        want, out = f"digest {digest(self.ledger)}", []
        for name, needed in (("LEDGER.md", True), (os.path.join("share", "SUMMARY.md"), False)):
            try:
                with open(os.path.join(self.path, name), encoding="utf-8") as f:
                    f.readline()
                    if want not in f.readline():
                        out.append(name)
            except FileNotFoundError:
                if needed:
                    out.append(name)
        return out if self.own or names_known else [n for n in out if n == "LEDGER.md"]

    def add(self, entries):
        """Adds these entries' lines to this computer's file in the folder, all or, if the disk fills, as many as fit."""
        lines = [line_of(e) for e in entries]
        if not lines:
            return 0
        os.makedirs(os.path.join(self.path, "entries"), mode=0o700, exist_ok=True)
        path = os.path.join(self.path, "entries", self.writer + ".jsonl")
        with open(path, "ab+") as f:
            size = f.seek(0, os.SEEK_END)
            if size:
                f.seek(size - 1)
                if f.read(1) != b"\n":  # a write that was cut off: its line stays as it is, and the next starts afresh
                    lines.insert(0, "")
            f.write(("\n".join(lines) + "\n").encode("ascii"))
            f.flush()
            os.fsync(f.fileno())
        for e in entries:
            self.ledger.add(e)
        return len(entries)


def copies(cfg):
    return [FolderCopy(item, cfg["writer"]) for item in cfg["copies"]]
