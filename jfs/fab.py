"""What the library holds: listings, versions, formats, licenses, categories, the plan, fab.json."""
import json
import os
import re
import shutil
import time
import urllib.parse

from .net import MATURE_HIDDEN
from .core import PART, Fatal, HttpError, ItemError, PROGRESS, log, log_dots, lp, parse_version, read_json, safe_id, safe_name, vstr, write_json


def fetch_library(cfg, sess, state_dir, cached=False):
    cache = os.path.join(state_dir, "library-%s.json" % safe_id(sess.account_id))
    if cached:
        if not os.path.exists(lp(cache)):
            raise Fatal("No saved library listing yet; run without --cached once.")
        with open(lp(cache), encoding="utf-8") as f:
            return json.load(f)
    sess.ensure()
    items, cursor = [], None
    while True:
        q = {"count": cfg["network"]["page_size"]}
        if cursor:
            q["cursor"] = cursor
        url = "%s/e/accounts/%s/ue/library?%s" % (
            cfg["endpoints"]["fab"], sess.account_id, urllib.parse.urlencode(q))
        page = sess.call("GET", url)
        items.extend(page.get("results") or [])
        log("  library: %d items so far" % len(items))
        cursor = (page.get("cursors") or {}).get("next")
        if not cursor or not page.get("results"):
            break
    write_json(cache, items)
    return items


def choose_version(item, target, when_only_newer):
    """Returns (projectVersion, engine version tuple, reason) or (None, None, reason)."""
    pvs = item.get("projectVersions") or []
    # A version whose build list is empty has nothing behind it: Fab answers 404 for its manifest and its file.
    built = [pv for pv in pvs if pv.get("buildVersions", None) != []]
    if pvs and not built:
        return None, None, "no-build"
    pairs = []
    for pv in built:
        for ev in pv.get("engineVersions") or []:
            v = parse_version(ev)
            if v and pv.get("artifactId"):
                pairs.append((v, pv))
    if not pairs:
        return None, None, "not-ue"
    exact = [p for p in pairs if p[0] == target]
    if exact:
        return exact[0][1], target, "exact"
    lower = [p for p in pairs if p[0] < target]
    if lower:
        v, pv = max(lower, key=lambda p: p[0])
        return pv, v, "older"
    if when_only_newer == "oldest":
        v, pv = min(pairs, key=lambda p: p[0])
        return pv, v, "newer"
    return None, min(p[0] for p in pairs), "only-newer"


def listed_build(cfg, pv):
    """The build Fab lists for a version on our platform. It changes when the seller uploads a new one."""
    for b in (pv or {}).get("buildVersions") or []:
        if b.get("platform") == cfg["platform"]:
            return b.get("buildVersion")
    return None


def pack_status(cfg, rec, pv):
    """How a downloaded pack compares with what Fab lists now: "current", "update" (the seller uploaded a new
    build of the same version), "newer-version" (a better-matching engine version appeared), or None when it is
    not downloaded."""
    if not rec or not pv or not os.path.isdir(lp(os.path.join(cfg["output_dir"], rec.get("dir", "?")))):
        return None
    if rec.get("artifactId") != pv["artifactId"]:
        return "newer-version"
    built = listed_build(cfg, pv)
    if built and rec.get("buildVersion") and rec["buildVersion"] != built:
        return "update"
    return "current"


def item_dir(cfg, item):
    """The item's folder. One downloaded before keeps its name (item["_dir"]) even if the item was renamed on Fab."""
    return os.path.join(cfg["output_dir"],
                        item.get("_dir") or safe_name(item.get("title") or item["assetId"], item["assetId"]))


def existing_folders(cfg):
    """Folders already in the download folder, by the asset id in their name ("Title [1234abcd]")."""
    out = {}
    try:
        names = os.listdir(lp(cfg["output_dir"]))
    except OSError:
        return out
    for n in names:
        m = re.search(r" \[([0-9a-fA-F]{8})\]$", n)
        if m:
            out.setdefault(m.group(1).lower(), []).append(n)
    return out


def dir_size(path):
    total = 0
    for dirpath, _, names in os.walk(lp(path)):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(dirpath, n))
            except OSError:
                pass
    return total


def incomplete_downloads(cfg, items):
    """Downloads that were started and not finished, by item: [{id, title, bytes, paths}].
    Partial data is: chunks waiting in staging/, files ending in .jamfabsync-part in an item's folder or its
    format folders, and the items a run that was cut off was working on. items: the library, to name them."""
    state_dir = os.path.join(cfg["output_dir"], ".jamfabsync")
    by_id = {it["assetId"]: it for it in items}
    by_short = {it["assetId"][:8].lower(): it["assetId"] for it in items}
    found = {}

    def add(aid, path=None, size=0):
        e = found.setdefault(aid, {"id": aid, "title": (by_id.get(aid) or {}).get("title") or aid, "bytes": 0,
                                   "paths": []})
        if path:
            e["paths"].append(path)
            e["bytes"] += size

    stage = os.path.join(state_dir, "staging")
    owners = None
    for name in sorted(os.listdir(lp(stage))) if os.path.isdir(lp(stage)) else []:
        path = os.path.join(stage, name)
        if name not in by_id and owners is None:    # a file of another format: find whose it is
            listing_owner = {(listing_uid(it) or "").lower(): it["assetId"] for it in items}
            owners = {}
            folder = os.path.join(state_dir, "formats")
            for fn in os.listdir(lp(folder)) if os.path.isdir(lp(folder)) else []:
                for fmt in (read_json(os.path.join(folder, fn), {}) or {}).get("formats") or []:
                    for f in fmt.get("files") or [] if isinstance(fmt, dict) else []:
                        if f.get("uid") and fn[:-5].lower() in listing_owner:
                            owners[f["uid"]] = listing_owner[fn[:-5].lower()]
        add(name if name in by_id else (owners or {}).get(name, name), path, dir_size(path))
    for short, names in existing_folders(cfg).items():
        aid = by_short.get(short)
        for n in names if aid else []:
            top = os.path.join(cfg["output_dir"], n)
            try:
                entries = list(os.scandir(lp(top)))
            except OSError:
                continue
            for e in entries:
                inner = []
                if e.is_dir():
                    try:
                        inner = [x for x in os.scandir(e.path) if x.is_file()]
                    except OSError:
                        pass
                for f in ([e] if e.is_file() else []) + inner:
                    if f.name.endswith(PART):
                        add(aid, f.path, f.stat().st_size)
    marker = read_json(os.path.join(state_dir, "in-progress.json"), {}) or {}
    for x in marker.get("items") or []:
        if x.get("assetId"):
            add(x["assetId"])
    return sorted(found.values(), key=lambda e: e["title"].lower())


def delete_incomplete(cfg, entries):
    """Remove the partial data of these incomplete downloads; returns the bytes freed."""
    for e in entries:
        for path in e["paths"]:
            try:
                if os.path.isdir(lp(path)):
                    shutil.rmtree(lp(path))
                else:
                    os.remove(lp(path))
            except OSError:
                pass
    freed = sum(e["bytes"] for e in entries)
    marker = os.path.join(cfg["output_dir"], ".jamfabsync", "in-progress.json")
    ids = {e["id"] for e in entries}
    left = [x for x in (read_json(marker, {}) or {}).get("items") or [] if x.get("assetId") not in ids]
    if left:
        write_json(marker, {"items": left})
    elif os.path.exists(lp(marker)):
        os.remove(lp(marker))
    return freed


def fab_url(item):
    url = item.get("url") or ""
    if url.startswith("/"):
        url = "https://www.fab.com" + url
    return url or "https://www.fab.com/listings/" + str(listing_uid(item) or item["assetId"])


def write_item_json(cfg, item, download):
    """fab.json at the root of the item's folder: what it is and what was downloaded."""
    path = os.path.join(item_dir(cfg, item), "fab.json")
    old = read_json(path, {})
    key = (download["folder"], download.get("file"))
    downloads = [d for d in old.get("downloads", []) if (d.get("folder"), d.get("file")) != key]
    downloads.append(download)
    versions = sorted({e for pv in item.get("projectVersions") or [] for e in pv.get("engineVersions") or []},
                      key=lambda e: parse_version(e) or (0, 0))
    info = {
        "title": item.get("title"),
        "fabUrl": fab_url(item),
        "fabId": item["assetId"],
        "listingId": listing_uid(item),
        "namespace": item.get("assetNamespace"),
        "legacyItemId": item.get("legacyItemId"),
        "listingType": item.get("listingType"),
        "seller": item.get("seller"),
        "account": item.get("_account"),
        "license": item.get("_license") or old.get("license"),
        "source": item.get("source"),
        "distributionMethod": item.get("distributionMethod"),
        "categories": item.get("categories"),
        "tags": item["_tags"] if "_tags" in item else old.get("tags"),
        "changelog": item["_changelog"] if "_changelog" in item else old.get("changelog"),
        "description": item.get("description"),
        "images": item.get("images"),
        "customAttributes": item.get("customAttributes"),
        "availableEngineVersions": versions,
        "downloads": sorted(downloads, key=lambda d: (d["folder"], d.get("file") or "")),
    }
    write_json(path, info)


UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def listing_uid(item):
    """The id of the item's page on fab.com, which the per-format endpoints are keyed on."""
    attrs = item.get("customAttributes") or []
    if isinstance(attrs, dict):
        attrs = [attrs]
    for a in attrs:
        if not isinstance(a, dict):
            continue
        v = a.get("ListingIdentifier")
        if v is None and a.get("key") == "ListingIdentifier":
            v = a.get("value")
        if isinstance(v, dict):
            v = v.get("value")
        if v:
            return str(v)
    m = UUID_RE.findall(item.get("url") or "")
    return m[-1] if m else None


def get_listing(cfg, net, state_dir, uid):
    """Public details of a Fab listing (cached on disk). {} when the listing is no longer on Fab."""
    cache = os.path.join(state_dir, "listings", uid + ".json")
    try:
        fresh = time.time() - os.path.getmtime(lp(cache)) < float(cfg["formats_cache_days"]) * 86400
    except OSError:
        fresh = False
    if fresh:
        return read_json(cache, {})
    try:
        _, _, data = net.request("GET", "%s/i/listings/%s" % (cfg["endpoints"]["fab"], uid),
                                 {"Accept": "application/json"}, kind="api")
        info = json.loads(data)
    except HttpError as e:
        if e.status == 403 and MATURE_HIDDEN in (e.body or b""):
            info = {"hiddenAsMature": True}       # Fab shows mature listings only to accounts that allow them
        elif e.status != 404:
            raise ItemError("could not read the listing (HTTP %s)" % e.status)
        else:
            info = {}
    except ValueError:
        raise ItemError("unexpected reply when reading the listing")
    if not isinstance(info, dict):
        info = {}
    write_json(cache, info)
    return info


LICENSE_GROUPS = {"standard": ("Fab Standard License", "https://www.fab.com/eula"),
                  "legacy": ("UE Marketplace License (from before Fab)", None),
                  "cc": ("Creative Commons", "https://creativecommons.org/licenses/#licenses-40")}


UE_ONLY_TEXT = re.compile(r"(?:UE[- ]Only\b|(?:Licensed for use |for use |to be used |be used |usable |use )?"
                          r"only (?:with|in|within|for) (?:the )?Unreal Engine)(?:[^<.!]|<[^>]+>)*", re.I)


def ue_only_statement(*texts):
    """The sentence in a store description that limits an item to Unreal Engine, if there is one."""
    for text in texts:
        m = UE_ONLY_TEXT.search(text or "")
        if m:
            import html
            return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(0)))).strip()
    return None


def store_stale(old):
    """True when a fab.json lacks details from the store page (license, tags, changelog), or has them in an older
    layout."""
    lic = old.get("license")
    return (not lic or "aiTrainingForbidden" not in lic or "unrealEngineOnlyStatement" not in lic
            or "offered" in lic or lic.get("unrealEngineOnly") == "not indicated" or "tags" not in old
            or "changelog" not in old)


def license_info(cfg, net, state_dir, item, info=None):
    """What Fab publishes about the license an item is offered under, for fab.json. info: its store page."""
    uid = listing_uid(item)
    if info is None:
        info = get_listing(cfg, net, state_dir, uid) if uid else {}
    licenses = info.get("licenses") or []
    groups = sorted({l.get("group") for l in licenses if l.get("group")})
    names = [next((l.get("name") for l in licenses if l.get("group") == g), g) if g == "legacy"
             else LICENSE_GROUPS.get(g, (g, None))[0] for g in groups]
    by_epic = (item.get("seller") or "").strip().lower() == "epic games"
    stated = ue_only_statement(info.get("description"), item.get("description"))
    hidden = bool(info.get("hiddenAsMature"))
    if stated:
        ue_only, basis = "yes", "The store description says so (quoted in unrealEngineOnlyStatement)."
    elif hidden:
        ue_only, basis = "unknown", ("Fab hides this store page because the item is marked mature, so there is "
                                     "nothing to go on.")
    elif info and not hidden:
        ue_only, basis = "no", "The store page was read and says nothing about being limited to Unreal Engine."
    elif by_epic:
        ue_only, basis = "likely", ("Published by Epic Games and the store page could not be read. Epic's own "
                                    "content is often UE-Only (for use only in Unreal Engine based projects).")
    else:
        ue_only, basis = "unknown", "The store page could not be read, so there is nothing to go on."
    return {
        "type": " / ".join(names) if names else "unknown",
        "termsUrl": next((LICENSE_GROUPS[g][1] for g in groups if g in LICENSE_GROUPS and LICENSE_GROUPS[g][1]), None),
        "unrealEngineOnly": ue_only,
        "unrealEngineOnlyBasis": basis,
        "unrealEngineOnlyStatement": stated,
        "aiTrainingForbidden": info.get("isAiForbidden"),
        "aiGenerated": info.get("isAiGenerated"),
        "mature": True if hidden else info.get("isMature"),
        "source": ("store page hidden by Fab because the item is marked mature" if hidden else
                   "Fab listing" if info else
                   "listing is no longer on Fab" if uid else "item has no Fab listing id"),
        "checked": time.strftime("%Y-%m-%d"),
    }


def changelog(info):
    """The seller's notes for each release of an item, oldest first, as plain text: [{date, notes}]."""
    import html
    out = []
    for c in info.get("changelogs") or []:
        if isinstance(c, dict):
            text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", c.get("content") or "", flags=re.I)
            text = html.unescape(re.sub(r"<[^>]+>", "", text))
            out.append({"date": c.get("publishedAt"),
                        "notes": "\n".join(l.strip() for l in text.splitlines() if l.strip())})
    return sorted(out, key=lambda c: c["date"] or "")


def add_store_details(cfg, net, state_dir, item):
    """Attach what the store page says (license, tags, changelog) to an item; a lookup that fails is left for the next run."""
    if "_license" not in item:
        try:
            uid = listing_uid(item)
            info = get_listing(cfg, net, state_dir, uid) if uid else {}
            item["_license"] = license_info(cfg, net, state_dir, item, info)
            # null when the store page is hidden (mature): not known, rather than none
            item["_tags"] = None if info.get("hiddenAsMature") else [
                t["name"] for t in info.get("tags") or [] if isinstance(t, dict) and t.get("name")]
            item["_changelog"] = None if info.get("hiddenAsMature") else changelog(info)
        except (ItemError, HttpError):
            pass
    return item.get("_license")


def format_wanted(cfg, code):
    return code not in cfg["skip_formats"] and ("*" in cfg["formats"] or code in cfg["formats"])


def get_formats(cfg, net, state_dir, uid, fresh=False):
    """The formats and files of a listing (public information; cached on disk)."""
    cache = os.path.join(state_dir, "formats", uid + ".json")
    old = read_json(cache, None)
    if old and not fresh and time.time() - old.get("fetched", 0) < cfg["formats_cache_days"] * 86400:
        return old["formats"]
    try:
        _, _, data = net.request("GET", "%s/i/listings/%s/asset-formats" % (cfg["endpoints"]["fab"], uid),
                                 {"Accept": "application/json"}, kind="api")
    except HttpError as e:
        if e.status != 404:
            raise ItemError("could not read the listing's formats (HTTP %s)" % e.status)
        data = b"[]"                    # listing no longer on Fab: no other formats to offer
    try:
        formats = json.loads(data)
    except ValueError:
        formats = None
    if not isinstance(formats, list):
        raise ItemError("unexpected reply when reading the listing's formats")
    write_json(cache, {"fetched": time.time(), "formats": formats})
    return formats


def format_files(cfg, formats):
    """(format code, format name, file) for every file of the wanted non-Unreal formats."""
    out = []
    for fmt in formats:
        t = fmt.get("assetFormatType") or {}
        code = t.get("code") or ""
        if not code or code == "unreal-engine" or not format_wanted(cfg, code):
            continue
        taken = set()
        for f in fmt.get("files") or []:
            if f.get("uid"):
                name = file_name(f)
                if name.lower() in taken:       # two files of one format with the same name: keep both
                    stem, dot, ext = name.rpartition(".")
                    f = dict(f, _name="%s (%s)%s%s" % (stem or name, f["uid"][:8], dot, ext if stem else ""))
                taken.add(file_name(f).lower())
                out.append((code, t.get("name") or code, f))
    return out


def file_name(f):
    if f.get("_name"):
        return f["_name"]
    name = os.path.basename((f.get("name") or "").replace("\\", "/"))
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name or f["uid"]


def file_done(cfg, item, state, code, f):
    rec = state.setdefault("files", {}).get(f["uid"])
    if not rec:
        return False
    if rec.get("kind") == "manifest":
        return os.path.isdir(lp(os.path.join(item_dir(cfg, item), code)))
    path = os.path.join(item_dir(cfg, item), code, rec.get("file") or file_name(f))
    try:
        return os.path.getsize(lp(path)) == rec.get("bytes")
    except OSError:
        return False


def extra_items(cfg, net, state_dir, known):
    """Library-style entries for listings named by hand in the settings."""
    out = []
    for ref in cfg["extra_listings"]:
        m = UUID_RE.findall(str(ref))
        if not m:
            raise Fatal("extra_listings entry is not a Fab listing URL or id: %r" % ref)
        uid = m[-1].lower()
        if uid in known:
            continue
        cache = os.path.join(state_dir, "listings", uid + ".json")
        info = read_json(cache, None)
        if info is None:
            try:
                _, _, data = net.request("GET", "%s/i/listings/%s" % (cfg["endpoints"]["fab"], uid),
                                         {"Accept": "application/json"}, kind="api")
                info = json.loads(data)
            except (HttpError, ItemError, ValueError):
                info = {}
            write_json(cache, info)
        if not isinstance(info, dict):
            info = {}
        out.append({"assetId": uid, "title": info.get("title") or uid,
                    "url": "https://www.fab.com/listings/" + uid, "description": info.get("description"),
                    "listingType": info.get("listingType"), "source": "extra_listings",
                    "customAttributes": [{"ListingIdentifier": uid}], "projectVersions": []})
    return out


def item_categories(item):
    """Names an item can be filtered by: its type (3D, Audio, ...), its category and every category above it."""
    names = [item.get("listingType")] + [c.get("name") for c in item.get("categories") or []]
    names += item.get("_catpath") or []
    return list(dict.fromkeys(n for n in names if n))


def get_category_tree(cfg, net, state_dir, look_up=True):
    """{category id: [names from the top category down to it]}, from Fab's public category list (cached).
    look_up=False only uses what was saved before. Empty when it cannot be had."""
    cache = os.path.join(state_dir, "taxonomy-categories.json")
    try:
        fresh = time.time() - os.path.getmtime(lp(cache)) < float(cfg["formats_cache_days"]) * 86400
    except OSError:
        fresh = False
    cats = read_json(cache, None)
    if look_up and not fresh:
        PROGRESS.phase("Reading Fab's category list")
        url, got = "%s/i/taxonomy/categories" % cfg["endpoints"]["fab"], []
        try:
            for _ in range(200):                    # pages of ~25
                _, _, data = net.request("GET", url, {"Accept": "application/json"}, kind="api")
                page = json.loads(data)
                got += page.get("results") or []
                url = page.get("next")
                if not url:
                    break
            if got:
                write_json(cache, got)
                cats = got
        except (HttpError, ItemError, ValueError) as e:
            log("Could not read Fab's category list (%s); categories are shown without the ones above them." % e)
    by_path = {c.get("path"): c.get("name") for c in cats or [] if c.get("path")}
    tree = {}
    for c in cats or []:
        parts = (c.get("path") or "").split("/")
        names = [by_path.get("/".join(parts[:i + 1])) for i in range(len(parts))]
        if c.get("uid") and all(names):
            tree[c["uid"]] = names
    return tree


def add_category_paths(items, tree):
    """Each item's place in Fab's hierarchy: [type, category, sub-category, ...] in item["_catpath"]."""
    for it in items:
        cats = it.get("categories") or []
        path = tree.get(cats[0].get("id")) if cats else None
        if not path:
            path = [c.get("name") for c in cats[:1] if c.get("name")]
        it["_catpath"] = [it.get("listingType") or "Other"] + list(path)


def build_plan(cfg, items, state, only=None, categories=None, selected=None):
    target = parse_version(cfg["target_engine_version"])
    want = {c.strip().lower() for part in categories or [] for c in part.split(",") if c.strip()}
    if want:
        known = {n.lower() for it in items for n in item_categories(it)}
        if want - known:
            raise Fatal("No library item is in category %s.\nTypes: %s\nSub-categories: %s" % (
                ", ".join(sorted(want - known)),
                ", ".join(sorted({it["listingType"] for it in items if it.get("listingType")})),
                ", ".join(sorted({c["name"] for it in items for c in it.get("categories") or [] if c.get("name")}))))
    rows = []
    for it in items:
        if only and only.lower() not in (it.get("title") or "").lower() and only != it.get("assetId"):
            continue
        if want and not want & {n.lower() for n in item_categories(it)}:
            continue
        if selected is not None and it["assetId"] not in selected:
            continue
        pv, ev, reason = choose_version(it, target, cfg["when_only_newer"])
        status = pack_status(cfg, state["assets"].get(it["assetId"]), pv)
        rows.append({"item": it, "pv": pv, "ev": ev, "reason": reason, "done": status == "current",
                     "update": status in ("update", "newer-version"), "status": status})
    return rows


LABEL = {"exact": "target version", "older": "older (fallback)", "newer": "newer (oldest available)",
         "only-newer": "skipped: only newer versions", "not-ue": "no Unreal Engine version",
         "no-build": "no Unreal Engine build on Fab"}


def print_plan(cfg, rows, detail=True):
    if detail:
        for r in sorted(rows, key=lambda r: (r["item"].get("title") or "").lower()):
            mark = "done" if r["done"] else ("upd " if r.get("update") else "get " if r["pv"] else "    ")
            log("  %s  %-5s  %-30s  %s" % (mark, vstr(r["ev"]) if r["reason"] != "not-ue" else "-",
                                           LABEL[r["reason"]], (r["item"].get("title") or "")[:70]))
    log()
    log("Target engine version %s, %d library items:" % (cfg["target_engine_version"], len(rows)))
    for reason in LABEL:
        n = sum(1 for r in rows if r["reason"] == reason)
        if n:
            log("  %5d  %s" % (n, LABEL[reason]))
    log("  %5d  Unreal Engine packs already complete on disk" % sum(1 for r in rows if r["done"]))
    log("  %5d  Unreal Engine packs to download" % sum(1 for r in rows if r["pv"] and not r["done"]))
    updates = sum(1 for r in rows if r.get("update"))
    if updates:
        log("         (%d of them are updates to packs you have: a new build from the seller, or a version "
            "closer to yours)" % updates)


def refresh_item_json(cfg, net, state_dir, rows, everything=False, report=False):
    """Bring the fab.json of items already downloaded up to date (account, license, tags and changelog).
    everything: look every item's store page up again, not only the ones out of date."""
    stale, total = [], 0
    for r in rows:
        path = os.path.join(item_dir(cfg, r["item"]), "fab.json")
        old = read_json(path, None) if os.path.exists(lp(path)) else None
        if not old:
            continue
        total += 1
        if everything or (r["item"].get("_account") and not old.get("account")) or store_stale(old):
            stale.append((r["item"], path, old))
    look = dict(cfg, formats_cache_days=0) if everything else cfg      # 0: ignore saved store pages
    need = sum(1 for _, _, old in stale if everything or store_stale(old))
    if need:
        log("%s store details (license, tags, changelog) of %d items already downloaded (one small request each, unless "
            "looked up recently)..."
            % ("Re-checking" if everything else "Adding", need))
        PROGRESS.phase("Updating fab.json files", total=len(stale), unit="items")
    failed = 0
    for i, (it, path, old) in enumerate(stale, 1):
        if not old.get("account") and it.get("_account"):
            old["account"] = it["_account"]
        if everything or store_stale(old):
            if everything:
                it.pop("_license", None)
            if add_store_details(look, net, state_dir, it):
                old["license"] = it["_license"]
                old["tags"] = it["_tags"]
                old["changelog"] = it["_changelog"]
            else:
                failed += 1
        write_json(path, old)
        PROGRESS.step(i)
        if need:
            log_dots(i, len(stale))
    if stale or report:
        log("%d downloaded items have a fab.json: %d updated, %d already up to date%s."
            % (total, len(stale) - failed, total - len(stale),
               ", %d could not be looked up (tried again next time)" % failed if failed else ""))
    return len(stale) - failed, failed
