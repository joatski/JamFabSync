"""The local web pages: the window, the checklist and the settings page."""
import concurrent.futures as cf
import json
import os
import shutil
import sys
import threading
import time
import urllib.parse
import webbrowser

from .core import sync_running, take_lock, json_reply, CMD, PAGES, all_records, free_space, parse_version, state_dir_of, Fatal, PROGRESS, log, lp, mb, read_json, safe_id, set_tag, vstr, write_json
from .net import Net
from .settings import DEFAULTS, check_config, load_config, load_settings, save_settings_from_page, settings_page_data, user_settings_path
from .accounts import account_label, list_accounts, login_with_pasted
from .install import check_install, install, installed_in, read_installs, recent_projects
from .download import size_cache
from .fab import choose_version, format_files, format_wanted, listing_uid, LABEL, add_category_paths, delete_incomplete, existing_folders, incomplete_downloads, fab_url, get_category_tree, item_dir, listed_build, pack_status


HTML = "text/html; charset=utf-8"


TEXT = "text/plain; charset=utf-8"


class LocalPage:
    """A small web server for this computer only (127.0.0.1), at an address with a random token in it.
    routes: {(method, path after the token): handler(body, query) -> (status, content type, bytes)}.
    POST bodies are JSON; requests from other web pages cannot send those to it."""

    def __init__(self, routes):
        import http.server
        import secrets
        self.token = secrets.token_urlsafe(16)
        self.routes = routes
        page = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, ctype, body):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "SAMEORIGIN")
                self.end_headers()
                self.wfile.write(body)

            def handle_any(self, method):
                path, _, qs = self.path.partition("?")
                host = (self.headers.get("Host") or "").split(":")[0]
                if host not in ("127.0.0.1", "localhost") or not path.startswith("/" + page.token):
                    return self.send(404, TEXT, b"not found")
                fn = page.routes.get((method, path[len(page.token) + 1:].rstrip("/")))
                if not fn:
                    return self.send(404, TEXT, b"not found")
                body = None
                if method == "POST":
                    if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                        return self.send(415, TEXT, b"JSON only")
                    try:
                        n = max(0, int(self.headers.get("Content-Length") or 0))
                        body = json.loads(self.rfile.read(min(n, 10 << 20)) or b"{}")
                    except ValueError:
                        return self.send(400, TEXT, b"bad request")
                    if not isinstance(body, dict):
                        return self.send(400, TEXT, b"bad request")
                try:
                    self.send(*fn(body, urllib.parse.parse_qs(qs)))
                except Fatal as e:
                    self.send(*json_reply({"error": str(e)}, 400))
                except Exception as e:
                    self.send(*json_reply({"error": "Something went wrong: %r" % e}, 500))

            def do_GET(self):
                self.handle_any("GET")

            def do_POST(self):
                self.handle_any("POST")

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d/%s" % (self.srv.server_address[1], self.token)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def serve_until(srv, done, on_interrupt=None):
    """Keep a page served until done is set (or Ctrl+C), then close it. Returns False after Ctrl+C."""
    try:
        while not done.wait(0.5):
            pass
        return True
    except KeyboardInterrupt:
        if on_interrupt:
            on_interrupt()
        return False
    finally:
        srv.close()


def open_in_browser(url):
    try:
        webbrowser.open(url)
    except Exception:
        pass


def page_with_data(name, data):
    """One of the pages in src/jamfabsync/pages, with the shared CSS and JS put in and data in place of /*DATA*/null."""
    def text(n):
        with open(os.path.join(PAGES, n), encoding="utf-8") as f:
            return f.read()
    page = text(name).replace("/*COMMON_CSS*/", text("common.css")).replace("/*COMMON_JS*/", text("common.js"))
    return page.replace("/*DATA*/null", json.dumps(data).replace("</", "<\\/")).encode("utf-8")


def thumbnail(item):
    """The item's small picture from the library data: its thumbnail, else its first image."""
    imgs = item.get("images") or []
    return next((i.get("url") for i in imgs if (i.get("type") or "").lower() == "thumbnail"), None) \
        or next((i.get("url") for i in imgs if i.get("url")), None)


def library_items(cfg, accounts=None):
    """The items in the signed-in accounts' libraries, as last read from Fab (no requests)."""
    state_dir = state_dir_of(cfg)
    items, seen = [], set()
    for k, a in enumerate(list_accounts() if accounts is None else accounts):
        mine = read_json(os.path.join(state_dir, "library-%s.json" % safe_id(a["account_id"])), []) or []
        for n, it in enumerate(mine):
            if isinstance(it, dict) and it.get("assetId") and it["assetId"] not in seen:
                seen.add(it["assetId"])
                it["_account"] = account_label(a)
                it["_order"] = k + n / len(mine)              # account by account, each in Fab's order
                items.append(it)
    return items


def estimated_size(cfg, state_dir, item, read=read_json):
    """{"bytes", "complete"} for what downloading an item would take, from sizes looked up before (by a plan);
    complete is False when part of it is not known. None when nothing is known. Makes no requests.
    read: read_json, or something that answers the same way more quickly (see library_data)."""
    total, known, unknown = 0, False, False
    pv, _, _ = choose_version(item, parse_version(cfg["target_engine_version"]), cfg["when_only_newer"])
    if pv and format_wanted(cfg, "unreal-engine"):
        got = read(size_cache(state_dir, item, pv), None)
        if got and got.get("bytes") is not None:
            total, known = total + got["bytes"], True
        else:
            unknown = True
    uid = listing_uid(item)
    saved = read(os.path.join(state_dir, "formats", "%s.json" % uid), None) if uid else None
    if saved:
        for _, _, f in format_files(cfg, saved.get("formats") or []):
            if f.get("fileSize"):
                total, known = total + f["fileSize"], True
            else:
                unknown = True
    elif uid and ("*" in cfg["formats"] or any(c != "unreal-engine" for c in cfg["formats"])):
        unknown = True
    return {"bytes": total, "complete": not unknown} if known else None


def update_of(cfg, item, state):
    """What kind of update Fab has for a downloaded pack: "build" (the seller uploaded a new build), "version"
    (a version closer to your engine appeared) or None."""
    pv, _, _ = choose_version(item, parse_version(cfg["target_engine_version"]), cfg["when_only_newer"])
    rec = state.get("assets", {}).get(item["assetId"])
    if not rec or not pv:
        return None
    built = listed_build(cfg, pv)
    if rec.get("artifactId") == pv["artifactId"] and not (built and rec.get("buildVersion")
                                                          and rec["buildVersion"] != built):
        return None     # what Fab lists is what was downloaded: no need to look at the (maybe slow) drive
    return {"update": "build", "newer-version": "version"}.get(pack_status(cfg, rec, pv))


READ_CACHE = {}         # path: ((mtime, size), what read_json gave) for library_data's looked-up sizes and formats


def library_data(cfg, incomplete=()):
    """Everything in the signed-in accounts' libraries (as last read from Fab), with what of it is on disk,
    for the Library tab. Reads only saved data; makes no requests. incomplete: ids of unfinished downloads."""
    state_dir = state_dir_of(cfg)
    accounts = list_accounts()
    items = library_items(cfg, accounts)
    add_category_paths(items, get_category_tree(cfg, None, state_dir, look_up=False))
    folders = existing_folders(cfg)
    state = read_json(os.path.join(state_dir, "state.json"), {"assets": {}})
    on_disk = {}
    for aid, rec in state.get("assets", {}).items():
        on_disk.setdefault(aid, []).append({"what": "Unreal Engine " + str(rec.get("engineVersion")),
                                            "bytes": rec.get("bytes") or 0, "when": rec.get("completed")})
    for rec in state.get("files", {}).values():
        if rec.get("assetId"):
            on_disk.setdefault(rec["assetId"], []).append({"what": "%s: %s" % (rec.get("format"), rec.get("file")
                                                                              or "files"),
                                                           "bytes": rec.get("bytes") or 0,
                                                           "when": rec.get("downloaded")})
    # The download folder can be on a network drive, where every file opened costs a round trip: list the
    # folders of looked-up sizes and formats once (most items have no file there), read the installs once,
    # and read the size files that are there side by side.
    # What was read is kept (READ_CACHE) and read again only when the listing shows the file changed.
    def listed(sub):
        try:
            with os.scandir(lp(os.path.join(state_dir, sub))) as it:
                return {e.name: (e.stat().st_mtime_ns, e.stat().st_size) for e in it}
        except OSError:
            return {}
    present = {sub: listed(sub) for sub in ("sizes", "formats")}

    def read(path, default):
        stamp = present.get(os.path.basename(os.path.dirname(path)), {}).get(os.path.basename(path))
        if stamp is None:
            return default
        hit = READ_CACHE.get(path)
        if not hit or hit[0] != stamp:
            hit = READ_CACHE[path] = (stamp, read_json(path, None))
        return default if hit[1] is None else hit[1]
    with cf.ThreadPoolExecutor(32) as pool:
        estimates = dict(zip([it["assetId"] for it in items], pool.map(
            lambda it: None if on_disk.get(it["assetId"]) else estimated_size(cfg, state_dir, it, read), items)))
    installs = read_installs(cfg)
    names = {n for ns in folders.values() for n in ns}

    entries = []
    for it in items:
        here = folders.get(it["assetId"][:8].lower()) or []
        if len(here) == 1:
            it["_dir"] = here[0]
        downloads = sorted(on_disk.get(it["assetId"], []), key=lambda d: d["what"])
        versions = sorted({ev for pv in it.get("projectVersions") or [] for ev in pv.get("engineVersions") or []},
                          key=lambda v: parse_version(v) or (0, 0))
        entries.append({
            "id": it["assetId"], "title": it.get("title") or it["assetId"],
            "url": fab_url(it) if fab_url(it).startswith("https://") else None,
            "thumb": thumbnail(it), "path": it.get("_catpath") or ["Other"], "seller": it.get("seller") or "",
            "account": it["_account"] if len(accounts) > 1 else None,
            "downloads": downloads, "bytes": sum(d["bytes"] for d in downloads),
            "estimate": None if downloads else estimates[it["assetId"]],
            "when": max((d["when"] or "" for d in downloads), default=""),
            "versions": [v.replace("UE_", "") for v in versions],
            "incomplete": it["assetId"] in incomplete,
            "canInstall": bool(downloads and any(d["what"].startswith("Unreal Engine") for d in downloads)
                               and it.get("distributionMethod") != "COMPLETE_PROJECT"),
            "completeProject": it.get("distributionMethod") == "COMPLETE_PROJECT",
            "update": update_of(cfg, it, state),
            "installedIn": installed_in(cfg, it["assetId"], state.get("assets", {}).get(it["assetId"]), installs),
            "order": it.get("_order", 1e9),
            # from the listing of the download folder (an item's folder carries its id), not a look per item
            "folder": os.path.basename(item_dir(cfg, it)) if os.path.basename(item_dir(cfg, it)) in names else None})
    return {"items": entries, "outputDir": cfg["output_dir"], "free": free_space(cfg["output_dir"]),
            "accounts": len(accounts)}


def pick_project_file():
    """Ask for a .uproject file with the system's file picker; None when cancelled or not possible."""
    try:
        import tkinter
        from tkinter import filedialog
    except ImportError:
        return None
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        path = filedialog.askopenfilename(parent=root, title="Pick the Unreal Engine project to install into",
                                          filetypes=[("Unreal Engine project", "*.uproject"), ("All files", "*.*")])
    finally:
        root.destroy()
    return os.path.normpath(path) if path else None


def library_item(cfg, asset_id):
    return next((it for it in library_items(cfg) if it["assetId"] == asset_id), {})


def short_report(rep, limit=400):
    """An install check for the page: file lists cut to a readable length, with their full counts."""
    out = dict(rep)
    for k in ("add", "update", "same", "remove", "modified"):
        if k in rep:
            out[k + "Count"] = len(rep[k])
            out[k] = rep[k][:limit]
    return out


def show_folder(path):
    """Open a folder in Explorer (or the system's file browser)."""
    if not os.path.isdir(lp(path)):
        raise Fatal("The folder is not there any more: %s" % path)
    if os.name == "nt":
        os.startfile(path)
    else:
        webbrowser.open("file://" + os.path.abspath(path))


def open_item_folder(cfg, asset_id):
    """Show an item's folder in Explorer (only folders inside the download folder)."""
    name = next((e["folder"] for e in library_data(cfg)["items"] if e["id"] == asset_id and e["folder"]), None)
    if not name:
        raise Fatal("That item has no folder in the download folder yet.")
    show_folder(os.path.join(cfg["output_dir"], name))


def open_installed_folder(cfg, asset_id, project):
    """Show where an item was installed in a project (only places recorded by an install)."""
    hit = next((x for x in installed_in(cfg, asset_id) if (x["project"] or "").lower() == project.lower()), None)
    if not hit:
        raise Fatal("There is no record of installing that item into that project.")
    show_folder(hit["folder"])


def checklist(cfg, state_dir, pending, many_accounts):
    """The checklist page of items not yet downloaded: {"page", "offered", "sizes", "count"}."""
    before = set(read_json(os.path.join(state_dir, "selection.json"), {}).get("assetIds") or [])
    entries = []
    for r in sorted(pending, key=lambda r: -(r.get("need") or 0)):
        it = r["item"]
        thumb = thumbnail(it)
        ue = None
        if r["pv"] and not r["done"]:
            ue = {"version": vstr(r["ev"]), "size": r.get("ue_size"),
                  "how": ("update to the one you have; only changed files are fetched. " if r.get("update") else "")
                         + LABEL[r["reason"]]}
        entries.append({
            "id": it["assetId"], "title": it.get("title") or it["assetId"],
            "url": fab_url(it) if fab_url(it).startswith("https://") else None,
            "thumb": thumb, "type": it.get("listingType") or "",
            "categories": [c["name"] for c in it.get("categories") or [] if c.get("name")],
            "path": it.get("_catpath") or [it.get("listingType") or "Other"],
            "seller": it.get("seller") or "", "account": it.get("_account") if many_accounts else None,
            "ue": ue, "other": r.get("other") or [], "problem": r.get("problem"),
            "size": r.get("need") or 0, "checked": it["assetId"] in before, "order": it.get("_order", 1e9),
            "accountName": it.get("_account")})
    try:
        free = free_space(cfg["output_dir"])
    except OSError:
        free = None
    page = page_with_data("choose.html", {"items": entries, "free": free, "drive": cfg["output_dir"]})
    return {"page": page, "offered": {e["id"] for e in entries}, "sizes": {e["id"]: e["size"] for e in entries},
            "count": len(entries), "state_dir": state_dir}


def save_selection(chk, ids):
    """Keep the ticked items (only ones offered on the page). Returns (ids, total size)."""
    ids = [i for i in ids or [] if i in chk["offered"]]
    write_json(os.path.join(chk["state_dir"], "selection.json"),
               {"saved": time.strftime("%Y-%m-%d %H:%M:%S"), "assetIds": ids})
    return ids, sum(chk["sizes"][i] for i in ids)


def choose_items(cfg, state_dir, pending, many_accounts, chooser=None):
    """Show the items still to download as a checklist in the browser, served from this computer only.
    Saves the ticks to selection.json. Returns True when the page asked to start downloading them.
    chooser: shows the checklist somewhere else instead (the interactive window passes its own)."""
    if chooser:
        return chooser(cfg, state_dir, pending, many_accounts)
    chk = checklist(cfg, state_dir, pending, many_accounts)
    result = {}
    done = threading.Event()

    def save(body, q):
        ids, size = save_selection(chk, body.get("assetIds"))
        result.update(ids=ids, size=size, start=bool(body.get("start")))
        done.set()
        return 200, TEXT, b"saved"

    srv = LocalPage({("GET", ""): lambda b, q: (200, HTML, chk["page"]), ("POST", "/save"): save})
    log("\nThe checklist of %d items not yet downloaded is open in your browser:\n  %s" % (chk["count"], srv.url))
    log("Tick what you want, then press Save (or Download selected). Ctrl+C here to give up.")
    open_in_browser(srv.url)
    if not serve_until(srv, done):
        raise KeyboardInterrupt
    ids = result["ids"]
    log("Saved %d chosen items (%s) to %s" % (len(ids), mb(result["size"]),
                                              os.path.join(state_dir, "selection.json")))
    if result["start"] and ids:
        return True
    if ids:
        log("To download them:  " + CMD + " sync --selected")
    return False


def cmd_config(args):
    done = threading.Event()

    def close(body, q):
        done.set()
        return 200, TEXT, b"bye"

    srv = LocalPage({
        ("GET", ""): lambda b, q: (200, HTML, page_with_data("config.html", settings_page_data(args.config))),
        ("POST", "/save"): lambda b, q: save_settings_from_page(b, args.config),
        ("POST", "/close"): close})
    log("The settings page is open in your browser:\n  %s" % srv.url)
    log("Settings are saved to %s. Press Done on the page, or Ctrl+C here, when finished."
        % (args.config or user_settings_path()))
    open_in_browser(srv.url)
    serve_until(srv, done)
    return 0


class Output:
    """Stands in for stdout: everything printed is kept for the window and still shown in the terminal."""

    def __init__(self, real):
        self.real = real
        self.chunks = []
        self.base = 0
        self.lock = threading.Lock()
        self.encoding = getattr(real, "encoding", "utf-8")

    def write(self, text):
        with self.lock:
            self.chunks.append(text)
            if len(self.chunks) > 20000:
                drop = len(self.chunks) - 15000
                del self.chunks[:drop]
                self.base += drop
        try:
            self.real.write(text)
        except Exception:
            pass
        return len(text)

    def flush(self):
        try:
            self.real.flush()
        except Exception:
            pass

    def since(self, n):
        with self.lock:
            return "".join(self.chunks[max(0, n - self.base):]), self.base + len(self.chunks)


# What the window's buttons run: action -> (title shown while it runs, command line)
ACTIONS = {
    "plan": ("Plan and choose", ["plan", "--choose"]),
    "sync": ("Download", ["sync"]),
    "sync-selected": ("Download the chosen items", ["sync", "--selected"]),
    "refresh": ("Update fab.json files", ["refresh"]),
    "refresh-all": ("Re-check all fab.json files", ["refresh", "--all"]),
    "list": ("List the library", ["list"]),
    "status": ("What is on disk", ["status"]),
    "retry-incomplete": ("Finish incomplete downloads", ["sync", "--incomplete"]),
    "sync-updates": ("Download updates", ["sync", "--updates"]),
}
ACTIONS_BY_TITLE = {title: argv for title, argv in ACTIONS.values()}


class Window:
    """State behind the interactive window: one job at a time, its output, and the last checklist."""

    def __init__(self, args):
        self.args = args
        self.lock = threading.Lock()
        self.job = None
        self.checklist = None
        self.quit = threading.Event()
        self.disk = {}
        self.library = {}
        self.incomplete_cache = None
        self.looks = {}                     # name: an Event set when that look in the background ends (see look)
        self.disk_summary = None            # what summary says about the download folder, from the last look
        self.after_download = None          # how the last download ended (its exit code), for the Choose tab

    # ---- jobs
    def busy(self):
        return bool(self.job and not self.job.get("ended"))

    def start(self, title, argv=None, fn=None):
        with self.lock:
            if self.busy():
                raise Fatal("Wait for \"%s\" to finish, or stop it first." % self.job["title"])
            job = self.job = {"title": title, "started": time.time(), "ended": None, "code": None, "net": None}

        def run():
            set_tag("")
            PROGRESS.reset()
            log("\n=== %s (%s) ===" % (title, time.strftime("%H:%M:%S")))
            code = 1
            try:
                cfg = load_config(self.args.config)
                job["net"] = Net(cfg)
                if fn:
                    code = fn(cfg, job["net"]) or 0
                else:
                    from .commands import build_parser, run_command      # here: commands imports this module
                    args = build_parser().parse_args(argv)
                    args.chooser = self.chooser                         # plan --choose: the Choose tab
                    code = run_command(cfg, job["net"], args) or 0
            except Fatal as e:
                log("\n" + str(e))
                code = 2
            except Exception:
                import traceback
                log("\nSomething went wrong:\n" + traceback.format_exc())
            job["code"] = code
            if argv and argv[0] == "sync":     # what was left to choose from has changed: plan again for a new list
                self.checklist = None
                self.after_download = code
            elif argv and argv[0] == "plan":
                self.after_download = None
            job["ended"] = time.time()
            log("=== %s: %s ===" % (title, "finished" if code == 0 else "stopped with problems"))

        threading.Thread(target=run, daemon=True).start()

    def stop(self):
        job = self.job
        if job and not job.get("ended") and job.get("net"):
            job["net"].stop.set()
            log("\nStopping after what is in progress...")

    # ---- what the page shows
    def incomplete(self, cfg):
        """Unfinished downloads that are not part of a sync running now; None when a sync runs elsewhere or
        the first look is still going on. Looked up again after each job, and at most every 30 seconds.
        The look happens in the background, one at a time: on a slow (network) drive it can take minutes,
        and the page asks every second, so it must neither wait for it nor start another."""
        if not cfg["output_dir"]:
            return []
        job = self.job
        mine = bool(job and not job.get("ended"))
        key = ((job or {}).get("ended"), cfg["output_dir"])
        cache = self.incomplete_cache
        if cache and cache["key"][1] != cfg["output_dir"]:
            cache = None                        # another download folder: what was found is not about it
        if not cache or cache["key"] != key or time.time() - cache["at"] > 30:
            self.look_for_incomplete(cfg, key, mine)
            cache = self.incomplete_cache
            if cache and cache["key"][1] != cfg["output_dir"]:
                cache = None
        if not cache or cache["found"] is None:
            return None
        if mine and ACTIONS_BY_TITLE.get(job["title"], [""])[0] == "sync" and not PROGRESS.planned:
            return None                         # a download just starting: what it covers is not known yet
        planned = PROGRESS.planned if mine else set()
        return [e for e in cache["found"] if e["id"] not in planned]

    def login_url(self):
        """The Epic sign-in page, from the settings (the default one when they cannot be read)."""
        try:
            return load_settings(self.args.config)[0]["endpoints"]["login"]
        except Fatal:
            return DEFAULTS["endpoints"]["login"]

    def look(self, name, fn, wait=0.5):
        """Run fn in the background unless a look of this name is already going on, and wait for it (the new one
        or the one going on) at most `wait` seconds. The page asks for its state every second; on a slow (network)
        drive a look can take far longer, and the page must neither wait for it nor start one look after another."""
        with self.lock:
            done = self.looks.get(name)
            if done is None:
                done = self.looks[name] = threading.Event()

                def run():
                    try:
                        fn()
                    finally:
                        with self.lock:
                            self.looks.pop(name, None)
                        done.set()
                threading.Thread(target=run, daemon=True).start()
        done.wait(wait)

    def look_for_incomplete(self, cfg, key, mine):
        """Look for unfinished downloads (see look)."""
        def find():
            try:
                other = not mine and sync_running(state_dir_of(cfg))
                found = None if other else incomplete_downloads(cfg, library_items(cfg))
                self.incomplete_cache = {"key": key, "at": time.time(), "found": found}
            except Exception:
                # keep what was found before (or nothing known); try again in 30 seconds rather than at once
                old = self.incomplete_cache
                self.incomplete_cache = {"key": key, "at": time.time(),
                                         "found": old["found"] if old and old["key"][1] == key[1] else None}
        self.look("incomplete", find)

    def disk_part(self, cfg, account_ids):
        """What summary says about the download folder. Runs in one look at a time (see look), so the caches it
        keeps (self.disk, self.library) are only ever touched by one thread."""
        out = {}
        state_dir = state_dir_of(cfg)
        path = os.path.join(state_dir, "state.json")
        try:
            stamp = os.path.getmtime(lp(path))
        except OSError:
            stamp = None
        if self.disk.get("path") != path or self.disk["stamp"] != stamp:
            state = read_json(path, {"assets": {}}) if stamp else {"assets": {}}
            recs = all_records(state)
            self.disk = {"path": path, "stamp": stamp, "downloads": len(recs),
                         "bytes": sum(r.get("bytes", 0) for r in recs),
                         "ids": {r.get("assetId") for r in recs if r.get("assetId")}, "state": state}
        out["downloads"], out["bytes"] = self.disk["downloads"], self.disk["bytes"]
        # items in the libraries of the signed-in accounts, as last read from Fab
        libs = [os.path.join(state_dir, "library-%s.json" % safe_id(a)) for a in account_ids]
        lstamp = (libs, tuple(os.path.getmtime(lp(f)) if os.path.exists(lp(f)) else None for f in libs))
        if self.library.get("stamp") != lstamp:
            items = []
            for f in libs:
                items += [it for it in read_json(f, []) if isinstance(it, dict) and it.get("assetId")]
            self.library = {"stamp": lstamp, "ids": {it["assetId"] for it in items}, "items": items}
        lib = self.library
        key = (lstamp, path, stamp, cfg["target_engine_version"], cfg["when_only_newer"])
        if lib.get("updatesFor") != key:
            lib["updates"] = len({it["assetId"] for it in lib["items"] if update_of(cfg, it, self.disk["state"])})
            lib["updatesFor"] = key
        out["updates"] = lib["updates"]
        if lib["ids"]:
            out["known"] = len(lib["ids"])
            out["itemsDownloaded"] = len(lib["ids"] & self.disk["ids"])
        out["selected"] = len(read_json(os.path.join(state_dir, "selection.json"), {}).get("assetIds") or [])
        try:
            out["free"] = free_space(cfg["output_dir"])
        except OSError:
            out["free"] = None
        return out

    def summary(self):
        try:
            cfg, _, found = load_settings(self.args.config)
        except Fatal as e:
            return {"problems": [str(e)], "settingsFound": True}
        out = {"problems": check_config(cfg), "outputDir": cfg["output_dir"], "settingsFound": bool(found)}
        try:
            out["accounts"] = [{"id": a["account_id"], "name": account_label(a)} for a in list_accounts()]
        except Fatal as e:
            out["accounts"], out["accountProblem"] = [], str(e)
        if cfg["output_dir"]:
            # everything here reads the download folder, which may be on a slow network drive: look in the
            # background, and say what the last look found (left out until there is one for this folder)
            key = (cfg["output_dir"], tuple(a["id"] for a in out["accounts"]))

            def look():
                try:
                    self.disk_summary = {"key": key, "out": self.disk_part(cfg, key[1])}
                except Exception:
                    pass                        # keep what the last look found; the next request tries again
            self.look("disk", look)
            got = self.disk_summary
            if got and got["key"] == key:
                out.update(got["out"])
        job = self.job
        if job:
            out["job"] = {"title": job["title"], "running": not job.get("ended"), "code": job.get("code"),
                          "started": job["started"], "ended": job.get("ended"), "now": time.time(),
                          "transferred": job["net"].downloaded if job.get("net") else 0}
            out["progress"] = PROGRESS.snapshot()
        if self.checklist:
            out["checklist"] = {"count": self.checklist["count"], "made": self.checklist["made"]}
        inc = self.incomplete(cfg)
        if inc is None:
            out["incompleteHidden"] = True         # not known: a sync started elsewhere, or still looking
        else:
            out["incomplete"] = [{"id": e["id"], "title": e["title"], "bytes": e["bytes"]} for e in inc]
        out["loginUrl"] = cfg["endpoints"]["login"]
        out["looking"] = sorted(self.looks)        # still being read in the background: "disk", "incomplete"
        return out

    # ---- routes
    def routes(self):
        def state(b, q):
            return json_reply(self.summary())

        def output(b, q):
            text, n = OUTPUT.since(int((q.get("since") or ["0"])[0]))
            return json_reply({"text": text, "next": n})

        def run(b, q):
            act = b.get("action")
            opts = []
            for flag, key in (("--category", "category"), ("--only", "only"), ("--account", "account")):
                if (b.get(key) or "").strip():
                    opts += [flag, b[key].strip()]
            if b.get("cached"):
                opts.append("--cached")
            if act not in ACTIONS:
                raise Fatal("Unknown action.")
            title, argv = ACTIONS[act]
            self.start(title, argv + (opts if act != "status" else []))
            return json_reply({"started": True})

        def login(b, q):
            pasted = (b.get("code") or "").strip()
            if not pasted:
                raise Fatal("Paste the authorizationCode first.")
            self.start("Sign in", fn=lambda cfg, net: login_with_pasted(cfg, net, pasted))
            return json_reply({"started": True})

        def logout(b, q):
            self.start("Sign out", ["logout", "--account", b.get("account") or "?"])
            return json_reply({"started": True})

        def delete_incomplete_(b, q):
            if self.busy():
                raise Fatal("Wait for \"%s\" to finish first." % self.job["title"])
            cfg = load_config(self.args.config)
            with take_lock(state_dir_of(cfg)):
                found = incomplete_downloads(cfg, library_items(cfg))
                freed = delete_incomplete(cfg, found)
            self.incomplete_cache = None
            log("\nDeleted the partial downloads of %d items (%s freed)." % (len(found), mb(freed)))
            return json_reply({"deleted": len(found), "freed": freed})

        def install_run(b, q):
            cfg = load_config(self.args.config)
            aid, project = str(b.get("id") or ""), str(b.get("project") or "")
            item = library_item(cfg, aid)
            expect = {k: int((b.get("expect") or {}).get(k, -1)) for k in ("add", "update", "remove")}
            self.start("Install " + (item.get("title") or aid),
                       fn=lambda cfg, net: install(cfg, aid, project, expect, item))
            return json_reply({"started": True})

        def stop(b, q):
            self.stop()
            return json_reply({"ok": True})

        def quit_(b, q):
            self.stop()
            self.quit.set()
            return json_reply({"ok": True})

        def choose_page(b, q):
            if not self.checklist:
                return 200, HTML, page_with_data("choose-empty.html", {"afterDownload": self.after_download})
            return 200, HTML, self.checklist["page"]

        def choose_save(b, q):
            if not self.checklist:
                raise Fatal("Run Plan and choose first.")
            ids, size = save_selection(self.checklist, b.get("assetIds"))
            log("\nSaved %d chosen items (%s)." % (len(ids), mb(size)))
            if b.get("start") and ids:
                for _ in range(50):                 # the plan that made the checklist may still be finishing
                    if not self.busy():
                        break
                    time.sleep(0.1)
                self.start("Download the chosen items", ["sync", "--selected"])
            return 200, TEXT, b"saved"

        return {
            ("GET", ""): lambda b, q: (200, HTML, page_with_data("gui.html", {"settingsFile": self.args.config
                                                                               or user_settings_path(),
                                                                               "loginUrl": self.login_url()})),
            ("GET", "/api/state"): state, ("GET", "/api/output"): output, ("POST", "/api/run"): run,
            ("POST", "/api/login"): login, ("POST", "/api/logout"): logout, ("POST", "/api/stop"): stop,
            ("POST", "/api/incomplete/delete"): delete_incomplete_,
            ("POST", "/api/quit"): quit_,
            ("GET", "/choose"): choose_page, ("POST", "/choose/save"): choose_save,
            ("GET", "/library"): lambda b, q: (200, HTML, page_with_data("library.html", library_data(
                load_settings(self.args.config)[0],
                {e["id"] for e in self.incomplete(load_settings(self.args.config)[0]) or []}))),
            ("GET", "/library/projects"): lambda b, q: json_reply(recent_projects()),
            ("POST", "/library/browse"): lambda b, q: json_reply({"path": pick_project_file()}),
            ("POST", "/library/install/check"): lambda b, q: json_reply(short_report(check_install(
                load_config(self.args.config), str(b.get("id") or ""), str(b.get("project") or ""),
                library_item(load_config(self.args.config), str(b.get("id") or ""))))),
            ("POST", "/library/install/run"): install_run,
            ("POST", "/library/open-installed"): lambda b, q: (open_installed_folder(
                load_settings(self.args.config)[0], str(b.get("id") or ""), str(b.get("project") or "")),
                json_reply({}))[1],
            ("POST", "/library/open"): lambda b, q: (open_item_folder(load_settings(self.args.config)[0],
                                                                      str(b.get("id") or "")), json_reply({}))[1],
            ("GET", "/config"): lambda b, q: (200, HTML, page_with_data(
                "config.html", settings_page_data(self.args.config, embedded=True))),
            ("POST", "/config/save"): lambda b, q: save_settings_from_page(b, self.args.config),
        }

    def chooser(self, cfg, state_dir, pending, many_accounts):
        chk = checklist(cfg, state_dir, pending, many_accounts)
        chk["made"] = time.time()
        self.checklist = chk
        log("\nThe checklist of %d items not yet downloaded is ready in the Choose tab." % chk["count"])
        return False


OUTPUT = None


def cmd_interactive(args):
    global OUTPUT
    if OUTPUT is None:
        OUTPUT = Output(sys.stdout)
        sys.stdout = OUTPUT
    win = Window(args)
    srv = LocalPage(win.routes())
    log("JamFabSync is open in your browser:\n  %s" % srv.url)
    log("Keep this window open while you use it. Close it with Quit on the page, or Ctrl+C here.")
    open_in_browser(srv.url)
    serve_until(srv, win.quit, on_interrupt=win.stop)
    job = win.job
    if job and not job.get("ended"):
        log("Waiting for \"%s\" to stop..." % job["title"])
        for _ in range(600):
            if job.get("ended"):
                break
            time.sleep(0.5)
    return 0
