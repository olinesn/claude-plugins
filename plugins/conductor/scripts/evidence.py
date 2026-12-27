"""The files an entry keeps: what a run produced (its findings, failing tests, verdicts, planted bugs, reports), copied
into the ledger's own store so that they outlive the scratch folder they were made in.

An entry's "evidence" lists its files, each with its size and sha256, so the files are held to the entry, and the entry
to its own checksum. They are kept under evidence/<the entry's id, and a digest of the list>/ in every folder the ledger
is copied to. Like entries, they are only ever added: a file that no longer matches is set aside under another name, and
a good one from another copy takes its place. A file goes in whole or not at all.
"""
import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
import unicodedata
import uuid

STORE = "evidence"
MEGABYTES = 25  # for one entry. A red team's contract, findings, tests and verdicts are well under 1
MOST_FILES = 1000
SKIPPED = ("__pycache__", ".DS_Store")  # made by tools as they run: nothing anybody recorded
# Names that some system can't hold: the store is copied between macOS, Linux, Windows and cloud drives
AWKWARD = re.compile(r'[<>:"|?*\\\x00-\x1f\x7f]|[. ]\Z')
DEVICE = re.compile(r"(?:con|prn|aux|nul|com\d|lpt\d)(?:\.|\Z)", re.I)
ASIDE = re.compile(r"\.damaged-[0-9a-f]{12}\Z")


class Refused(Exception):
    """This evidence can't be kept, and why."""


class Unreadable(Exception):
    """The file copied from can't be read: not a fault of the place it is copied to."""


def limit():
    try:
        return float(os.environ.get("CONDUCTOR_EVIDENCE_MB") or MEGABYTES) * 1_000_000
    except ValueError:
        return MEGABYTES * 1_000_000


def bad_name(rel):
    """Why a path can't be kept everywhere, or None."""
    if not isinstance(rel, str) or not rel:
        return "it has no name"
    try:
        rel.encode("utf-8")
    except UnicodeEncodeError:
        return "its name isn't text"
    for part in rel.split("/"):
        if part in ("", ".", ".."):
            return "its path leads out of the folder"
        if (AWKWARD.search(part) or DEVICE.match(part) or len(part.encode("utf-8")) > 200
                or any(unicodedata.category(c) == "Cn" for c in part)):  # macOS refuses a character that isn't one yet
            return "its name can't be kept on every system"
    if ASIDE.search(rel):
        return "its name is one the ledger gives to damaged files"
    return "its path is too long" if len(rel) > 400 else None


def same_name(rel):
    """What makes two paths one file on a system that ignores case, or how an accent is written."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", rel).casefold())


def survey(given):
    """[(path in the store, file)] for the files and folders given: one folder's contents as they are, several things
    each under their own name. Refuses what can't be kept as it is: a link, a device, a checkout, an awkward name."""
    out, roots = [], []
    given = [os.path.abspath(os.path.expanduser(p)) for p in given]
    for path in given:
        if os.path.islink(path):
            raise Refused(f"{path} is a link: give what it leads to")
        if not os.path.exists(path):
            raise Refused(f"{path} isn't there")
        roots.append((path, "" if len(given) == 1 and os.path.isdir(path) else os.path.basename(path)))
    for path, name in roots:
        if os.path.isfile(path):
            out.append((name, path))
            continue

        def failed(e):
            raise Refused(f"{e.filename} can't be read: {e.strerror}")
        for folder, folders, files in os.walk(path, onerror=failed):
            folders[:] = sorted(f for f in folders if f not in SKIPPED)
            rel = os.path.relpath(folder, path).replace(os.sep, "/")
            under = "/".join(x for x in (name, "" if rel == "." else rel) if x)
            if ".git" in folders or ".git" in files:
                raise Refused(f"{folder} is a git checkout: give the run's own files, not the code they ran on")
            for f in folders:
                if os.path.islink(os.path.join(folder, f)):
                    raise Refused(f"{os.path.join(folder, f)} is a link: give the folder it leads to")
            for f in sorted(files):
                if f not in SKIPPED:
                    out.append((f"{under}/{f}" if under else f, os.path.join(folder, f)))
    seen = {}
    for rel, path in out:
        why = bad_name(rel)
        if not why and not stat.S_ISREG(os.lstat(path).st_mode):
            why = "it is a link or a device, not a file"
        if not why and same_name(rel) in seen:
            why = f"{seen[same_name(rel)]} has the same name on some systems"
        if why:
            raise Refused(f"{path}: {why}")
        seen[same_name(rel)] = path
    folders = {same_name("/".join(rel.split("/")[:n])) for rel, _ in out for n in range(1, rel.count("/") + 1)}
    clash = folders & set(seen)
    if clash:
        raise Refused(f"{seen[min(clash)]}: a folder has the same name on some systems")
    if not out:
        raise Refused("there is no file in it")
    if len(out) > MOST_FILES:
        raise Refused(f"it holds {len(out)} files, over the limit of {MOST_FILES} for one entry: give only what the run produced")
    return out


def copy(source, target, room=None, beat=lambda: None):
    """Copies a file's bytes and returns (sha256, size) of what was written. Refuses past room bytes."""
    digest, size = hashlib.sha256(), 0
    try:
        f = open(source, "rb")
    except OSError as e:
        raise Unreadable(f"{source} can't be read: {e.strerror or e}") from None
    with f, open(target, "xb") as g:
        while True:
            try:
                block = f.read(1 << 20)
            except OSError as e:
                raise Unreadable(f"{source} can't be read: {e.strerror or e}") from None
            if not block:
                break
            size += len(block)
            if room is not None and size > room:
                raise Refused(f"it is over the limit of {limit() / 1e6:g} MB for one entry: give only what the run produced")
            digest.update(block)
            g.write(block)
            beat()
        g.flush()
        os.fsync(g.fileno())
    return digest.hexdigest(), size


def digest_of(path, beat=lambda: None):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
            beat()
    return digest.hexdigest()


def folder_name(entry_id, files):
    """The store's folder for an entry's files. The list is part of the name, so two versions of an entry with different
    files never share a folder."""
    text = json.dumps(files, sort_keys=True)
    return f"{readable(entry_id)}-{hashlib.sha256((entry_id + text).encode('utf-8', 'backslashreplace')).hexdigest()[:12]}"


def files_of(entry):
    """{path: {"sha256", "bytes"}} of an entry's evidence: only what is well formed, {} when it keeps none."""
    held = entry.get("evidence")
    files = held.get("files") if isinstance(held, dict) else None
    if not isinstance(files, dict):
        return {}
    return {rel: f for rel, f in files.items() if not bad_name(rel) and isinstance(f, dict) and isinstance(f.get("sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", f["sha256"]) and isinstance(f.get("bytes"), int) and not isinstance(f["bytes"], bool)}


def place(root, entry):
    return os.path.join(root, STORE, folder_name(entry["id"], entry["evidence"]["files"]))


class Taken:
    """Evidence copied into the store's waiting room, before its entry has an id."""

    def __init__(self, root, given, beat=lambda: None):
        """Copies the files given. Raises Refused, and leaves nothing, when they can't all be kept whole."""
        self.root, found = root, survey(given)
        os.makedirs(os.path.join(root, STORE), mode=0o700, exist_ok=True)
        self.waiting, self.files, left = tempfile.mkdtemp(prefix=".adding-", dir=os.path.join(root, STORE)), {}, limit()
        try:
            for rel, path in found:
                target = os.path.join(self.waiting, *rel.split("/"))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                try:
                    sha, size = copy(path, target, left, beat)
                except Unreadable as e:
                    raise Refused(str(e)) from None
                except OSError as e:
                    raise Refused(f"{path} can't be copied: {e.strerror or e}") from None
                left -= size
                self.files[rel] = {"sha256": sha, "bytes": size}
        except BaseException:
            self.drop()
            raise

    def field(self, entry_id):
        return {"folder": f"{STORE}/{folder_name(entry_id, self.files)}", "files": self.files}

    def settle(self, entry):
        """Gives the files their place under the entry's id. The place can be there already, left by a command that stopped
        before it wrote the entry's line: then it gets what it lacks."""
        self.placed = place(self.root, entry)
        if not os.path.lexists(self.placed):
            os.rename(self.waiting, self.placed)
            self.waiting = None
            return
        self.placed = None
        for rel in wrong(self.root, entry, deep=True):
            target = os.path.join(place(self.root, entry), *rel.split("/"))
            set_aside(target)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.replace(os.path.join(self.waiting, *rel.split("/")), target)

    placed = None

    def drop(self, undo=False):
        """Takes away what is still waiting; with undo, the place these files were given as well, when it was new."""
        for folder in [self.waiting] + ([self.placed] if undo else []):
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
        self.waiting = None


def set_aside(path):
    """Gives a file that isn't what its entry says another name beside it, one made from what it holds. It is moved
    first and looked at then, so that a good file another computer just put there is seen for what it is."""
    if not os.path.lexists(path):
        return
    tmp = f"{path}.damaged-{uuid.uuid4().hex[:12]}"
    os.rename(path, tmp)
    with contextlib.suppress(OSError):  # one that can't be read keeps the name it has now
        name = f"{path}.damaged-{digest_of(tmp)[:12]}"
        if os.path.isfile(tmp) and not os.path.lexists(name):
            os.rename(tmp, name)


def wrong(root, entry, deep=False, beat=lambda: None):
    """{path: what is wrong} for the files of an entry that a copy lacks: missing, or not the size, or with deep not the
    sha256, that the entry says."""
    out = {}
    for rel, f in files_of(entry).items():
        path = os.path.join(place(root, entry), *rel.split("/"))
        beat()
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                out[rel] = "not a file"
            elif info.st_size != f["bytes"]:
                out[rel] = f"{info.st_size} bytes, not {f['bytes']}"
            elif deep and digest_of(path, beat) != f["sha256"]:
                out[rel] = "changed"
        except FileNotFoundError:
            out[rel] = "missing"
        except OSError as e:
            out[rel] = f"can't be read: {e.strerror or e}"
    if isinstance(entry.get("evidence"), dict) and isinstance(entry["evidence"].get("files"), dict):
        out.update({str(rel)[:100]: "not a file the ledger can keep" for rel in entry["evidence"]["files"] if rel not in files_of(entry)})
    return out


def bring(root, entry, rel, sources, beat=lambda: None):
    """Puts one of an entry's files into a copy, from the first other copy that has it as the entry says. A file already
    there that doesn't match is kept beside it, under another name. Returns whether it is there now."""
    want, target = files_of(entry).get(rel), os.path.join(place(root, entry), *rel.split("/"))
    if want is None:
        return False
    for source in sources:
        path = os.path.join(place(source, entry), *rel.split("/"))
        if not os.path.isfile(path) or os.path.islink(path):
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = os.path.join(root, STORE, f".adding-{os.getpid()}-{time.time_ns()}")
        try:
            try:
                got = copy(path, tmp, beat=beat)
            except Unreadable:
                continue
            if got != (want["sha256"], want["bytes"]):
                continue
            if os.path.isfile(target) and not os.path.islink(target) and digest_of(target) == want["sha256"]:
                return True  # another computer has just mended it
            set_aside(target)
            os.replace(tmp, target)
            return True
        finally:
            with contextlib.suppress(OSError):
                os.remove(tmp)
    return False


def readable(entry_id):
    return re.sub(r"[^A-Za-z0-9_-]+", "-", entry_id)[:80].strip("-")


def left_behind(root, entry):
    """The list of an entry's files, read back from the store, when the line that named them is lost: the folder's name
    holds a digest of the list, so it can only be the right one. None when there is no such folder."""
    store = os.path.join(root, STORE)
    try:
        names = [n for n in os.listdir(store) if n.startswith(readable(entry["id"]) + "-")]
    except FileNotFoundError:
        return None
    for name in sorted(names):
        files = {}
        for folder, _, found in os.walk(os.path.join(store, name)):
            for f in found:
                path = os.path.join(folder, f)
                rel = os.path.relpath(path, os.path.join(store, name)).replace(os.sep, "/")
                if not ASIDE.search(rel) and os.path.isfile(path) and not os.path.islink(path):
                    files[rel] = {"sha256": digest_of(path), "bytes": os.path.getsize(path)}
        if files and folder_name(entry["id"], files) == name:
            return {"folder": f"{STORE}/{name}", "files": files}
    return None


def tidy(root):
    """Takes away what a command that was killed left in the waiting room more than a day ago."""
    store = os.path.join(root, STORE)
    with contextlib.suppress(OSError):
        for name in os.listdir(store):
            path = os.path.join(store, name)
            if name.startswith(".adding-") and time.time() - os.lstat(path).st_mtime > 86400:
                shutil.rmtree(path, ignore_errors=True) if os.path.isdir(path) and not os.path.islink(path) else os.remove(path)
