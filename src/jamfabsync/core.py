"""Shared basics: errors, output, progress, paths, JSON files, the run lock."""
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import threading

# The tool's folder (where jamfabsync.py is) and the folder of its web pages.
# the folder with jamfabsync.py (this file is in src/jamfabsync/ below it)
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PAGES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pages")

# How to run this tool, for messages: "py" picks the newest Python installed on Windows.
CMD = ("py " if os.name == "nt" else "python3 ") + "jamfabsync.py"


VERSION = "1.0"

# Public client id of the Epic Games Launcher, as used by the open-source launchers.
CLIENT_ID = "34a02cf8f4414e29b15921876da36f9a"
CLIENT_SECRET = "daafbccc737745039dffe53d94fc76cf"


def json_reply(obj, code=200):
    """A JSON answer for the local web pages: (status, content type, body)."""
    return code, "application/json", json.dumps(obj).encode("utf-8")


class Fatal(Exception):
    """Stops the whole run."""


class ItemError(Exception):
    """Fails one item; the run goes on."""


class HttpError(Exception):
    def __init__(self, status, url, body=b""):
        super().__init__("HTTP %s for %s" % (status, url.split("?")[0]))
        self.status = status
        self.body = body


THREAD = threading.local()


OUT_LOCK = threading.Lock()


STATE_LOCK = threading.RLock()      # guards the shared state dict and the files written from it


def set_tag(tag):
    """Prefix for this thread's output lines (the item's number when several run at once)."""
    THREAD.tag = tag


def log(msg=""):
    tag = getattr(THREAD, "tag", "")
    with OUT_LOCK:
        print(tag + msg if tag and msg else msg, flush=True)


def log_dots(i, n):
    """Progress on one line: a dot per item, with the count every tenth item and at the end."""
    with OUT_LOCK:
        sys.stdout.write("." if i % 10 and i != n else ". %d/%d\n" % (i, n))
        sys.stdout.flush()


class Progress:
    """How far the current job is, for the window's status bar: a phase with done/total, a few counters,
    and the items being worked on right now (each with its own done/total)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.data = {"phase": None, "done": 0, "total": 0, "unit": "", "counts": {}, "items": {}}
            self.planned = set()        # asset ids the running sync will work on

    def phase(self, name, total=0, done=0, unit=""):
        with self.lock:
            self.data.update(phase=name, total=total, done=done, unit=unit)

    def step(self, done=None, add=0):
        with self.lock:
            self.data["done"] = (self.data["done"] if done is None else done) + add

    def count(self, **counts):
        with self.lock:
            self.data["counts"].update(counts)

    def item(self, key, remove=False, **info):
        if key is None:
            return
        with self.lock:
            if remove:
                self.data["items"].pop(key, None)
            else:
                self.data["items"].setdefault(key, {}).update(info)

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data))


PROGRESS = Progress()


def lp(path):
    """Absolute path that is allowed to exceed 260 characters on Windows (also on network shares)."""
    path = os.path.abspath(path)
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):                         # \\server\share\... -> \\?\UNC\server\share\...
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def free_space(path):
    """Free bytes on the drive holding path, or None if that cannot be told."""
    try:
        return shutil.disk_usage(lp(path)).free
    except OSError:
        return None


def all_records(state):
    """Every download record: Unreal Engine packs and files of other formats."""
    return list(state.get("assets", {}).values()) + list(state.get("files", {}).values())


def describe(e):
    """An error, in words, for 'FAILED: ...' lines."""
    if isinstance(e, (ItemError, HttpError, Fatal)):
        return str(e)
    return "%s: %s" % (type(e).__name__, e)


PART = ".jamfabsync-part"           # a file still being written


def state_dir_of(cfg):
    """The tool's own folder inside the output folder."""
    return os.path.join(cfg["output_dir"], ".jamfabsync")


def safe_id(account_id):
    return re.sub(r"[^0-9A-Za-z_-]", "_", str(account_id))


def parse_version(s):
    m = re.search(r"(\d+)\.(\d+)", str(s))
    return (int(m.group(1)), int(m.group(2))) if m else None


def vstr(v):
    return "%d.%d" % v if v else "-"


def safe_name(title, asset_id):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title or "untitled").strip(" .")[:80].strip(" .")
    return "%s [%s]" % (name or "untitled", asset_id[:8])


def safe_rel(name):
    rel = name.replace("\\", "/")
    parts = rel.split("/")
    if (not rel or rel.startswith("/") or ":" in rel
            or any(p in ("", ".", "..") for p in parts)):
        raise ItemError("manifest contains an unsafe path: %r" % name)
    return os.path.join(*parts)


def write_json(path, obj):
    os.makedirs(lp(os.path.dirname(path)), exist_ok=True)
    tmp = "%s.tmp%d-%d" % (path, os.getpid(), threading.get_ident())     # never shared by two writers
    with open(lp(tmp), "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(lp(tmp), lp(path))


def read_json(path, default):
    try:
        with open(lp(path), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except ValueError:
        log("  note: %s is damaged (interrupted write?); ignoring it" % path)
        return default


def sha1_file(path):
    h = hashlib.sha1()
    with open(lp(path), "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.digest()


def mb(n):
    return "%.1f MB" % (n / 1048576) if n < 1 << 30 else "%.2f GB" % (n / (1 << 30))


def sync_running(state_dir):
    """True while a sync or refresh holds the lock on this download folder (in this process or another)."""
    try:
        with take_lock(state_dir):
            return False
    except Fatal:
        return True


@contextlib.contextmanager
def take_lock(state_dir):
    """Only one sync or refresh may work on an output folder at a time:  with take_lock(state_dir): ..."""
    path = os.path.join(state_dir, "lock")
    fh = open(lp(path), "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise Fatal("Another JamFabSync sync is already running on %s. Wait for it to finish, or stop it first."
                    % os.path.dirname(state_dir))
    try:
        yield
    finally:
        fh.close()
