"""Where the ledger is kept, and how its copies are brought level.

~/.conductor/config.json (or $CONDUCTOR_HOME's) lists the places. Two kinds:
  folder    a plain folder: this computer's own copy, or one a cloud drive syncs. The entries are in entries/, one file
            for each computer that writes there, so that two computers never write the same file: a drive that syncs
            would keep only one of two versions. A folder's copy is all of its files together.
  registry  agentops' registry on GitHub. agentops is its one writer: an entry goes in as an event of agentops' own
            (`agentops event ledger.entry`), a file of its own that nothing else writes, and `agentops sync` commits and
            pushes it with everything else. Events that agentops already holds aren't written a second time.
            What GitHub has is read from a ref of this plugin's own (refs/conductor/latest), which touches nothing
            agentops works with.

Bringing the copies level only ever adds lines. A place that can't be reached is skipped, and gets what it lacks the
next time. A folder is known by a marker file made when it was added: without it, the folder is a mount point with
nothing mounted, or another folder, and nothing is written there.
"""
import contextlib
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import importer
from entries import Ledger, dumps, imported, lost, read

try:
    import fcntl  # macOS, Linux
except ImportError:  # Windows
    fcntl = None
    import msvcrt

MARKER = "conductor-ledger.json"
OWN = "this computer"
REF = "refs/conductor/latest"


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


def in_time(what, wait):
    """what(), given up after wait seconds: a drive that hangs can't be interrupted, only left behind."""
    got = {}

    def run():
        try:
            got["value"] = what()
        except BaseException as e:
            got["error"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(wait)
    if t.is_alive():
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
            except OSError:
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
              isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"]
              and (c.get("kind") == "registry" or c.get("kind") == "folder" and isinstance(c.get("path"), str) and c["path"])
              for c in cfg["copies"]))
    if not ok or len({c["name"] for c in cfg["copies"]}) < len(cfg["copies"]):
        raise Trouble(f"{config_path()} should hold a writer id and a list of copies, each with a name of its own and a "
                      "kind (folder, with its path, or registry): repair it by hand, nothing was done")
    return cfg


def config():
    """The config, made the first time: a random writer id, this computer's own copy, and the registry. Call it with
    the lock held."""
    cfg = read_config()
    if cfg is None:
        cfg = {"writer": "w-" + uuid.uuid4().hex[:16],
               "copies": [{"name": OWN, "kind": "folder", "path": os.path.join(home(), "ledger")},
                          {"name": "registry", "kind": "registry"}]}
        write_whole(config_path(), json.dumps(cfg, indent=2) + "\n")
    return cfg


# ---------------------------------------------------------------- a folder

class FolderCopy:
    def __init__(self, item, writer):
        self.name, self.writer, self.mark = item["name"], writer, item.get("marker")
        self.path = os.path.abspath(os.path.expanduser(item["path"]))
        self.own = os.path.realpath(self.path) == os.path.realpath(os.path.join(home(), "ledger"))
        self.damaged, self.ledger, self.added = [], None, 0

    def marker(self):
        with open(os.path.join(self.path, MARKER), encoding="utf-8") as f:
            return json.load(f).get("copy")

    def create(self):
        """Makes the folder and its marker, and returns the marker. The folder above it has to be there."""
        with contextlib.suppress(FileExistsError):
            os.mkdir(self.path, 0o700)
        with contextlib.suppress(OSError, ValueError, AttributeError):
            if isinstance(self.marker(), str):  # another computer added this folder before
                return self.marker()
        mark = uuid.uuid4().hex
        write_whole(os.path.join(self.path, MARKER), json.dumps(
            {"copy": mark, "about": "A copy of the conductor plugin's ledger. Start with LEDGER.md. Entries are only ever "
                                    "added to entries/: don't change or remove a line there."}) + "\n")
        return mark

    def reach(self):
        """Reads the copy. A drive that doesn't answer in time counts as not reached."""
        try:
            self.ledger, self.damaged = in_time(self.read, seconds("CONDUCTOR_FOLDER_WAIT", 30))
        except OSError as e:
            raise NotReached(f"{type(e).__name__}: {e.strerror or e}") from None
        return self.ledger

    def fill(self, everything, then=lambda c: None):
        """Adds what the copy lacks, then does the rest (its two files). Returns (how many it added, what then gave).
        It reads the copy again first: another command here may have filled it since."""
        def run():
            with contextlib.nullcontext() if self.own else locked("lock-" + hashlib.sha256(self.path.encode()).hexdigest()[:16]):
                self.ledger, self.damaged = self.read()
                return self.add(self.lacks(everything)), then(self)
        try:
            return in_time(run, seconds("CONDUCTOR_FOLDER_WAIT", 30) * 2)
        except OSError as e:
            raise NotReached(f"{type(e).__name__}: {e.strerror or e}") from None

    def read(self):
        if self.own:
            os.makedirs(os.path.join(self.path, "entries"), mode=0o700, exist_ok=True)
        else:
            try:
                mark = self.marker()
            except FileNotFoundError:
                raise NotReached("the folder, or the marker that says it is this ledger's, isn't there: is the drive "
                                 "mounted?") from None
            except (ValueError, AttributeError):
                raise NotReached(f"its {MARKER} can't be read") from None
            if self.mark and mark != self.mark:
                raise NotReached("the folder there belongs to another ledger")
        ledger, damaged = Ledger(), []
        for path in sorted(glob.glob(os.path.join(glob.escape(self.path), "entries", "*.jsonl"))):
            with open(path, "rb") as f:
                entries, wrong = read(f.read())
            for e in entries:
                ledger.add(e)
            damaged += [(raw, f"{os.path.basename(path)}, {why}") for raw, why in wrong]
        return ledger, damaged

    def lost(self):
        return lost(self.damaged, self.ledger)

    def add(self, entries):
        """Adds these entries' lines to this computer's file in the folder, all or, if the disk fills, as many as fit."""
        lines = [dumps(e) for e in entries]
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

    def lacks(self, everything):
        return self.ledger.missing(everything)


# ---------------------------------------------------------------- the registry

def agentops_script():
    """agentops.py, from the newest agentops plugin installed, or else the newest synced from the claude.ai account;
    None when there is neither. As loopguard finds it."""
    if os.environ.get("CONDUCTOR_AGENTOPS"):
        p = os.environ["CONDUCTOR_AGENTOPS"]
        return p if os.path.isfile(p) else None
    plugins = os.path.join(os.path.expanduser("~"), ".claude", "plugins")
    tail = ("skills", "ops", "scripts", "agentops.py")

    def number(v):
        return [int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", v)]

    found = glob.glob(os.path.join(plugins, "cache", "*", "agentops", "*", *tail))
    if found:
        return max(found, key=lambda p: number(p.split(os.sep)[-5]))

    def synced_version(p):
        try:
            top = p
            for _ in tail:
                top = os.path.dirname(top)
            with open(os.path.join(top, ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
                return number(str(json.load(f).get("version")))
        except (OSError, ValueError, AttributeError):
            return []

    found = [p for name in ("agentops", "agentops~g*") for p in glob.glob(os.path.join(plugins, "synced", "*", name, *tail))]
    return max(found, key=synced_version) if found else None


def registry_path():
    """The registry's clone, as agentops finds it; None when there is none. A cloud session works in agentops' own clone
    of the configured registry, once agentops has made it."""
    p = os.environ.get("AGENTOPS_REGISTRY")
    if p:
        return p if os.path.isdir(p) else None
    ahome = os.environ.get("AGENTOPS_HOME") or os.path.join(os.path.expanduser("~"), ".agentops")
    try:
        with open(os.path.join(ahome, "config.json"), encoding="utf-8") as f:
            p = json.load(f).get("registry")
    except (OSError, ValueError, AttributeError):
        return None
    clone = os.path.join(ahome, "registry")
    if os.environ.get("CLAUDE_CODE_REMOTE") and os.path.isdir(os.path.join(clone, ".git")):
        return clone
    return p if isinstance(p, str) and os.path.isdir(p) else None


class RegistryCopy:
    own = False

    def __init__(self, item, writer):
        self.name, self.writer = item["name"], writer
        self.damaged, self.ledger, self.added = [], None, 0

    def folder(self):
        reg = registry_path()
        if not reg:
            raise NotReached("agentops has no registry on this computer")
        return reg

    def agentops(self, *args, timeout=60):
        script = agentops_script()
        if not script:
            raise NotReached("the agentops plugin isn't installed here")
        try:
            r = subprocess.run([sys.executable, script, *args], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            raise NotReached(f"agentops {args[0]} took over {timeout} s") from None
        except OSError as e:
            raise NotReached(f"agentops {args[0]}: {e}") from None
        if r.returncode:
            raise NotReached(f"agentops {args[0]}: " + ((r.stderr or r.stdout).strip()[-200:] or f"exit {r.returncode}"))
        return r.stdout.strip()

    def reach(self):
        """Reads this computer's clone, which agentops brings up to date at each session's start and at sync(). While
        agentops rebases it, files that aren't on GitHub yet are gone from it for a moment: then it is read again."""
        reg = self.folder()

        def rebasing():
            return any(os.path.isdir(os.path.join(reg, ".git", d)) for d in ("rebase-merge", "rebase-apply"))

        def head():
            return subprocess.run(["git", "-C", reg, "rev-parse", "HEAD"], capture_output=True, text=True).stdout

        end = time.monotonic() + seconds("CONDUCTOR_REBASE_WAIT", 10)
        while True:
            before, busy = head(), rebasing()
            if not busy:
                entries, unread = importer.registry_entries(importer.Folder(reg))
                if not rebasing() and head() == before:
                    break
            if time.monotonic() >= end:
                raise NotReached("agentops has been rebasing its clone all the while")
            time.sleep(0.1)
        self.ledger, self.damaged = Ledger(entries), [f"{n} can't be read" for n in unread]
        return self.ledger

    def lost(self):
        return self.damaged

    def on_github(self):
        """What GitHub has now, read from a fetch of its own: agentops' branches and files are left alone."""
        reg = self.folder()
        try:
            r = subprocess.run(["git", "-C", reg, "fetch", "-q", "--no-write-fetch-head", "origin", "+HEAD:" + REF],
                               capture_output=True, text=True, timeout=seconds("CONDUCTOR_FETCH_WAIT", 60),
                               env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
            if r.returncode:
                raise NotReached("GitHub: " + (r.stderr.strip().splitlines() or ["git fetch failed"])[-1][:200])
            entries, unread = importer.registry_entries(importer.Commit(reg, REF))
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            raise NotReached(f"GitHub: {type(e).__name__}: {e}") from None
        self.ledger = Ledger(entries)
        self.damaged = [f"{n} can't be read" for n in unread]
        return self.ledger

    def lacks(self, everything):
        """An import counts as there when its event is: only the event is needed to make it again."""
        return [e for e in self.ledger.missing(everything) if not (imported(e) and e["id"] in self.ledger)]

    def add(self, entries):
        """Hands each entry to agentops, which writes it to the clone; sync() sends it on."""
        for e in entries:
            fd, path = tempfile.mkstemp(prefix="conductor-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="ascii") as f:
                    f.write(dumps(e))
                self.agentops("event", importer.LEDGER_EVENT, "--data-file", path)
            finally:
                os.remove(path)
            self.ledger.add(e)
        return len(entries)

    def sync(self):
        """agentops' own commit, pull and push. It prints what happened and exits 0 even when the push failed."""
        self.folder()
        said = ""
        for wait in (0, 1, 3):
            time.sleep(wait)
            said = self.agentops("sync", "-m", "conductor: ledger", timeout=180)
            if said.endswith("; pushed"):
                return said
            if "failed" not in said:
                raise NotReached("this registry has no GitHub remote")
            if "push failed" in said:  # it has tried four times itself
                break
            # its rebase is refused while a session's trace is being written, which is over in a moment
        raise NotReached("agentops sync: " + said[-200:])


def copies(cfg):
    kinds = {"folder": FolderCopy, "registry": RegistryCopy}
    return [kinds[item["kind"]](item, cfg["writer"]) for item in cfg["copies"]]
