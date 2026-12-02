"""Throttled, retrying HTTP shared by everything that talks to Epic and Fab."""
import http.client
import os
import random
import re
import threading
import time
import urllib.parse

from .core import Fatal, HttpError, ItemError, PART, PROGRESS, VERSION, log, lp, mb


# How requests identify themselves (the user_agent setting): "jamfabsync", "launcher", or any other text as is.
LAUNCHER_USER_AGENT = "UELauncher/17.0.1-37584233+++Portal+Release-Live Windows/10.0.19043.1.0.64bit"


# Fab's reply (HTTP 403) for a listing marked mature, when the account's settings hide mature content
MATURE_HIDDEN = b"Mature content hidden"


def user_agent(setting):
    name = (setting or "").strip()
    if name.lower() in ("", "jamfabsync"):
        return "JamFabSync/" + VERSION
    if name.lower() == "launcher":
        return LAUNCHER_USER_AGENT
    return name


class Pacer:
    """Hands out evenly spaced start times."""

    def __init__(self, interval):
        self.interval = interval
        self.next = 0.0
        self.lock = threading.Lock()

    def wait(self, stop):
        if self.interval <= 0:
            return
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            self.next = at + self.interval
        if at > now:
            stop.wait(at - now)


class ByteBudget:
    def __init__(self, per_second):
        self.rate = per_second
        self.next = 0.0
        self.lock = threading.Lock()

    def spend(self, n, stop):
        if self.rate <= 0:
            return
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            self.next = at + n / self.rate
        if at > now:
            stop.wait(at - now)


class Net:
    """HTTP for everything: paced, retried with growing waits, with at most max_in_flight transfers open at once.
    A run stops after max_consecutive_refusals refusals (HTTP 403/429) with no success in between. Refusals that
    arrive together (many parallel downloads refused at once) count as one, so a short burst does not stop it."""

    def __init__(self, cfg):
        n = cfg["network"]
        self.n = n
        self.ua = user_agent(n["user_agent"])
        self.stop = threading.Event()
        self.local = threading.local()
        rps = float(n["max_requests_per_second"])
        self.all_pacer = Pacer(1.0 / rps if rps > 0 else 0)
        self.api_pacer = Pacer(float(n["api_min_interval_seconds"]))
        self.bytes = ByteBudget(float(n["max_bytes_per_second"]))
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(n["max_in_flight"])
        self.refusals = {"api": 0, "cdn": 0}
        self.last_refusal = {"api": float("-inf"), "cdn": float("-inf")}
        self.refusal_gap = max(1.0, float(n["backoff_base_seconds"]))   # refusals closer together count once
        self.requests = 0
        self.downloaded = 0

    def _conn(self, parts):
        conns = self.local.__dict__.setdefault("conns", {})
        key = (parts.scheme, parts.netloc)
        c = conns.get(key)
        if c is None:
            cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
            c = conns[key] = cls(parts.netloc, timeout=self.n["timeout_seconds"])
        return c

    def _drop(self, parts):
        c = self.local.__dict__.get("conns", {}).pop((parts.scheme, parts.netloc), None)
        if c:
            c.close()

    def _once(self, method, url, headers, body):
        parts = urllib.parse.urlsplit(url)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        conn = self._conn(parts)
        try:
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            buf = []
            while True:
                piece = resp.read(65536)
                if not piece:
                    break
                buf.append(piece)
                self.bytes.spend(len(piece), self.stop)
                if self.stop.is_set():
                    raise Fatal("stopped")
            return resp.status, resp.headers, b"".join(buf)
        except BaseException:
            self._drop(parts)
            raise

    def _slot(self):
        """Take one of the max_in_flight transfer slots (shared by every item being worked on)."""
        while not self.slots.acquire(timeout=0.5):
            if self.stop.is_set():
                raise Fatal("stopped")

    def _refused(self, kind, status):
        with self.lock:
            now = time.monotonic()
            if now - self.last_refusal[kind] >= self.refusal_gap:
                self.refusals[kind] += 1
                self.last_refusal[kind] = now
            count = self.refusals[kind]
        if count >= self.n["max_consecutive_refusals"]:
            self.stop.set()
            raise Fatal("The %s refused %d requests in a row (last: HTTP %s). Stopping so we do not "
                        "keep knocking; wait a while before running again."
                        % ("Fab service" if kind == "api" else "download servers", count, status))

    def request(self, method, url, headers=None, body=None, kind="cdn", retries=None):
        """Returns (status, headers, body) for 2xx; raises HttpError otherwise.
        retries: how many times to try again after a failure (default: the retries setting)."""
        retries = self.n["retries"] if retries is None else retries
        hdrs = {"User-Agent": self.ua, "Accept": "*/*"}
        hdrs.update(headers or {})
        attempt = 0
        redirects = 0
        while True:
            if self.stop.is_set():
                raise Fatal("stopped")
            if kind == "api":
                self.api_pacer.wait(self.stop)
            self.all_pacer.wait(self.stop)
            with self.lock:
                self.requests += 1
            delay = None
            if kind == "cdn":
                self._slot()
            try:
                status, rh, data = self._once(method, url, hdrs, body)
            except Fatal:
                raise
            except (OSError, http.client.HTTPException) as e:
                status, rh, data = None, {}, b""
                err = "%s: %s" % (type(e).__name__, e)
            finally:
                if kind == "cdn":
                    self.slots.release()
            if status is not None and 200 <= status < 300:
                with self.lock:
                    self.refusals[kind] = 0
                    self.downloaded += len(data)
                return status, rh, data
            if status in (301, 302, 303, 307, 308) and method == "GET" and rh.get("Location") and redirects < 5:
                new = urllib.parse.urljoin(url, rh["Location"])
                if urllib.parse.urlsplit(new).netloc != urllib.parse.urlsplit(url).netloc:
                    hdrs.pop("Authorization", None)
                url = new
                redirects += 1
                continue
            if status == 403:
                if MATURE_HIDDEN not in (data or b""):     # a listing hidden as mature is an answer, not a refusal
                    self._refused(kind, status)
                raise HttpError(status, url, data)
            if status == 429:
                self._refused(kind, status)
                ra = rh.get("Retry-After", "")
                delay = float(ra) if ra.isdigit() else None
            elif status is not None and status < 500:
                raise HttpError(status, url, data)
            attempt += 1
            if attempt > retries:
                if status is None:
                    raise ItemError("network error for %s (%s)" % (url.split("?")[0], err))
                raise HttpError(status, url, data)
            if delay is None:
                delay = min(self.n["backoff_max_seconds"], self.n["backoff_base_seconds"] * 2 ** (attempt - 1))
                delay *= 0.75 + random.random() / 2
            delay = min(delay, 900)
            self.stop.wait(delay)


    def download(self, url, path, label="", key=None):
        """Stream a (possibly huge) file to disk, resuming a partial one. Returns its size.
        key: the item it belongs to, for the progress shown in the window."""
        part = path + PART
        attempt = 0
        redirects = 0
        last_log = time.monotonic()
        while True:
            if self.stop.is_set():
                raise Fatal("stopped")
            have = os.path.getsize(lp(part)) if os.path.exists(lp(part)) else 0
            self.all_pacer.wait(self.stop)
            with self.lock:
                self.requests += 1
            parts = urllib.parse.urlsplit(url)
            target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
            hdrs = {"User-Agent": self.ua, "Accept": "*/*"}
            if have:
                hdrs["Range"] = "bytes=%d-" % have
            status, progressed, err, delay, rh = None, False, "", None, {}
            self._slot()
            try:
                conn = self._conn(parts)
                conn.request("GET", target, headers=hdrs)
                resp = conn.getresponse()
                status, rh = resp.status, resp.headers
                start = None
                if status == 206:
                    m = re.match(r"bytes (\d+)-\d+/(\d+|\*)", rh.get("Content-Range", ""))
                    start = int(m.group(1)) if m else None
                    if start != have:           # not the rest of what we have: start the file over
                        resp.read()
                        os.remove(lp(part))
                        status, err = None, "the server did not continue where the partial file ends"
                if status in (200, 206):
                    total = None
                    if status == 206:
                        tail = rh["Content-Range"].rsplit("/", 1)[1]
                        total = int(tail) if tail.isdigit() else None
                    elif status == 200 and rh.get("Content-Length", "").isdigit():
                        total = int(rh["Content-Length"])
                    got = have if status == 206 else 0
                    with open(lp(part), "ab" if status == 206 else "wb") as f:
                        while True:
                            piece = resp.read(1 << 18)
                            if not piece:
                                break
                            f.write(piece)
                            got += len(piece)
                            progressed = True
                            PROGRESS.item(key, done=got, total=total or 0, unit="bytes", step=label)
                            with self.lock:
                                self.downloaded += len(piece)
                            self.bytes.spend(len(piece), self.stop)
                            if self.stop.is_set():
                                raise Fatal("stopped")
                            if time.monotonic() - last_log >= 10:
                                last_log = time.monotonic()
                                log("    %s %s%s" % (label, mb(got), " of " + mb(total) if total else ""))
                    with self.lock:
                        self.refusals["cdn"] = 0
                    if total is None or got >= total:
                        os.replace(lp(part), lp(path))
                        return got
                    err = "connection closed early"
                    self._drop(parts)
                else:
                    resp.read()
            except Fatal:
                self._drop(parts)
                raise
            except (OSError, http.client.HTTPException) as e:
                self._drop(parts)
                status, err = None, "%s: %s" % (type(e).__name__, e)
            finally:
                self.slots.release()
            if status in (301, 302, 303, 307, 308) and rh.get("Location"):
                redirects += 1
                if redirects > 5:
                    raise ItemError("too many redirects for %s" % url.split("?")[0])
                url = urllib.parse.urljoin(url, rh["Location"])
                continue
            if status == 416:
                os.remove(lp(part))        # partial file no longer matches; start over
            elif status == 403:
                self._refused("cdn", status)
                raise HttpError(status, url)
            elif status == 429:
                self._refused("cdn", status)
                ra = rh.get("Retry-After", "")
                delay = float(ra) if ra.isdigit() else None
            elif status is not None and status < 500 and status not in (200, 206):
                raise HttpError(status, url)
            if progressed:
                attempt = 0
            attempt += 1
            if attempt > self.n["retries"]:
                raise ItemError("download kept failing (%s)" % (err or "HTTP %s" % status))
            if delay is None:
                delay = min(self.n["backoff_max_seconds"], self.n["backoff_base_seconds"] * 2 ** (attempt - 1))
                delay *= 0.75 + random.random() / 2
            self.stop.wait(min(delay, 900))
