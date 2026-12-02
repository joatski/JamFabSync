"""Downloading: Unreal Engine packs (manifests and chunks) and files of other formats."""
import concurrent.futures as cf
import hashlib
import os
import shutil
import sys
import threading
import time
import urllib.parse

from . import bps
from .core import (Fatal, HttpError, ItemError, PART, PROGRESS, STATE_LOCK, THREAD, free_space, log, lp, mb, read_json,
                   safe_rel, set_tag, sha1_file, vstr, write_json)
from .fab import file_name, item_dir, listed_build, write_item_json


def get_manifest(cfg, sess, net, item, pv):
    url = "%s/e/artifacts/%s/manifest" % (cfg["endpoints"]["fab"], pv["artifactId"])
    try:
        info = sess.call("POST", url, {"item_id": item["assetId"],
                                       "namespace": item.get("assetNamespace", ""),
                                       "platform": cfg["platform"]})
    except HttpError as e:
        raise ItemError("Fab would not hand out a download manifest (HTTP %s)" % e.status)
    return manifest_from_info(net, info)


def size_cache(state_dir, item, pv):
    return os.path.join(state_dir, "sizes", "%s_%s.json" % (item["assetId"], pv["artifactId"]))


def pack_size(cfg, sess, net, state_dir, item, pv):
    """(bytes, files) of an Unreal Engine pack, read from its manifest; remembered for a while."""
    cache = size_cache(state_dir, item, pv)
    info = read_json(cache, None)
    if info and time.time() - info.get("fetched", 0) < float(cfg["formats_cache_days"]) * 86400:
        return info["bytes"], info["files"]
    raw, _, _ = get_manifest(cfg, sess, net, item, pv)
    man = read_manifest(raw)
    write_json(cache, {"fetched": time.time(), "bytes": man.total_size, "files": len(man.files)})
    return man.total_size, len(man.files)


def manifest_from_info(net, info):
    last = "no download information in the reply"
    for di in info.get("downloadInfo") or []:
        bases = [b.rstrip("/") for b in di.get("distributionPointBaseUrls") or []]
        for dp in di.get("distributionPoints") or []:
            murl = dp.get("manifestUrl")
            if not murl:
                continue
            try:
                _, _, data = net.request("GET", murl)
            except (HttpError, ItemError) as e:
                last = str(e)
                continue
            if di.get("manifestHash") and hashlib.sha1(data).hexdigest() != di["manifestHash"].lower():
                last = "manifest hash mismatch"
                continue
            matching = [b for b in bases if murl.startswith(b)]
            ordered = matching + [b for b in bases if b not in matching]
            if not ordered:
                ordered = [murl.split("?")[0].rsplit("/", 1)[0]]
            return data, ordered, di
    raise ItemError("could not fetch the manifest: %s" % last)


def read_manifest(raw):
    """Parse a download manifest; anything wrong with it fails this item only."""
    try:
        return bps.parse_manifest(raw)
    except Exception as e:              # damaged data can raise many kinds of error
        raise ItemError("manifest could not be read: %s" % (e if isinstance(e, bps.FormatError)
                                                             else "%s: %s" % (type(e).__name__, e)))


def sync_item(cfg, sess, net, item, pv, ev, reason, state_dir, state, key=None):
    """Download one Unreal Engine pack. key: the item's number, for the progress shown in the window."""
    aid = item["assetId"]
    title = item.get("title") or aid
    dest = os.path.join(item_dir(cfg, item), "UE_" + vstr(ev))
    raw, bases, di = get_manifest(cfg, sess, net, item, pv)
    man, ntodo, todo_bytes = install_manifest(cfg, net, raw, bases, dest, os.path.join(state_dir, "staging", aid),
                                              key, prune=True)

    record = {
        "title": title, "assetId": aid,
        "engineVersion": vstr(ev), "artifactId": pv["artifactId"],
        "buildVersion": listed_build(cfg, pv) or man.build_version or di.get("buildVersion"),
        "files": len(man.files), "bytes": man.total_size,
        "dir": os.path.relpath(dest, cfg["output_dir"]).replace("\\", "/"),
        "completed": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    write_item_json(cfg, item, {
        "format": "unreal-engine",
        "folder": "UE_" + vstr(ev),
        "engineVersion": vstr(ev),
        "requestedEngineVersion": cfg["target_engine_version"],
        "match": reason,
        "packSupportsEngineVersions": pv.get("engineVersions"),
        "artifactId": pv["artifactId"],
        "buildVersion": man.build_version or di.get("buildVersion"),
        "platform": cfg["platform"],
        "files": len(man.files), "bytes": man.total_size,
        "downloaded": record["completed"],
    })
    write_json(size_cache(state_dir, item, pv),
               {"fetched": time.time(), "bytes": man.total_size, "files": len(man.files)})
    with STATE_LOCK:
        state["assets"][aid] = record
        write_json(os.path.join(state_dir, "state.json"), state)
    return ntodo, todo_bytes


def install_manifest(cfg, net, raw, bases, dest, stage, key=None, prune=False):
    """Bring dest in line with a BuildPatch manifest. Returns (manifest, files fetched, bytes). prune: also remove
    files in dest that the manifest does not have (only for folders that hold nothing else, like a pack's UE_ folder)."""
    man = read_manifest(raw)
    if man.is_file_data:
        raise ItemError("manifest uses the old per-file data layout, which this tool does not handle")
    todo, have = [], 0
    for f in man.files:
        if f.symlink:
            continue
        path = os.path.join(dest, safe_rel(f.name))
        try:
            ok = os.path.getsize(lp(path)) == f.size and sha1_file(path) == f.sha1
        except OSError:
            ok = False
        if ok:
            have += 1
        else:
            todo.append((f, path))
    need = {}
    for f, _ in todo:
        for p in f.parts:
            c = man.chunks.get(p.guid)
            if c is None:
                raise ItemError("manifest refers to a chunk it does not describe")
            need[p.guid] = c
    todo_bytes = sum(f.size for f, _ in todo)
    log("  %d files (%s) in the pack; %d already here; %d files / %d chunks to fetch"
        % (len(man.files), mb(man.total_size), have, len(todo), len(need)))
    if todo:
        os.makedirs(lp(dest), exist_ok=True)
        os.makedirs(lp(stage), exist_ok=True)
        free = free_space(cfg["output_dir"]) or 0
        if free < todo_bytes * 2 + (1 << 30):
            raise ItemError("not enough free disk space (%s free, about %s needed while assembling)"
                            % (mb(free), mb(todo_bytes * 2)))
        fetch_chunks(cfg, net, man, need, bases, stage, key)
        for f, path in todo:
            try:
                assemble(f, path, stage)
            except (ItemError, OSError):
                # a staged chunk left damaged by a crash or power cut: fetch this file's chunks again
                again = {p.guid: man.chunks[p.guid] for p in f.parts}
                bad = {}
                for g, c in again.items():
                    try:
                        if any(c.sha1) and sha1_file(os.path.join(stage, bps.guid_str(g))) != c.sha1:
                            bad[g] = c
                    except OSError:
                        bad[g] = c
                again = bad or again        # cannot tell which one: take them all
                for g in again:
                    try:
                        os.remove(lp(os.path.join(stage, bps.guid_str(g))))
                    except OSError:
                        pass
                fetch_chunks(cfg, net, man, again, bases, stage, key)
                assemble(f, path, stage)
    shutil.rmtree(lp(stage), ignore_errors=True)
    keep = {os.path.normcase(os.path.join(dest, safe_rel(f.name))) for f in man.files}
    gone = []
    for dirpath, _, names in os.walk(lp(dest)) if prune else ():
        for n in names:
            full = os.path.join(dirpath, n)
            plain = full[4:] if full.startswith("\\\\?\\") else full
            if os.path.normcase(plain) not in keep and not n.endswith(PART):
                gone.append(full)
    for full in gone:
        try:
            os.remove(full)
        except OSError:
            pass
    if gone:
        log("  removed %d files the new build no longer has" % len(gone))
    return man, len(todo), todo_bytes


def sync_format_file(cfg, sess, net, item, uid, code, fmt_name, f, state_dir, state, verify, key=None):
    """Download one file of a format other than Unreal Engine. key: the item's number, for progress."""
    name = file_name(f)
    dest_dir = os.path.join(item_dir(cfg, item), code)
    path = os.path.join(dest_dir, name)
    rec = state.setdefault("files", {}).get(f["uid"])
    if verify and rec and rec.get("kind") == "file":
        try:
            if sha1_file(path).hex() == rec.get("sha1"):
                log("  %s/%s verified" % (code, name))
                return 0
        except OSError:
            pass
    size = f.get("fileSize") or 0
    os.makedirs(lp(dest_dir), exist_ok=True)
    free = free_space(cfg["output_dir"]) or 0
    if free < size + (1 << 30):
        raise ItemError("not enough free disk space for %s (%s free)" % (name, mb(free)))
    url = "%s/p/egl/listings/%s/asset-formats/%s/files/%s/download-info" % (
        cfg["endpoints"]["fab"], uid, urllib.parse.quote(code, safe=""), f["uid"])
    try:
        info = sess.call("GET", url)
    except HttpError as e:
        if e.status in (401, 403):
            raise ItemError("Fab would not hand out a download link for %s/%s (HTTP %s); "
                            "the account may not own this listing" % (code, name, e.status))
        raise ItemError("no download link for %s/%s (HTTP %s)" % (code, name, e.status))
    dis = info.get("downloadInfo") or []
    if not dis:
        raise ItemError("Fab returned no download information for %s/%s" % (code, name))
    entry = {"format": code, "formatName": fmt_name, "folder": code, "file": name, "fileId": f["uid"],
             "assetFormat": dis[0].get("assetFormat")}
    link = dis[0].get("downloadUrl")
    raw = bases = None
    if link:
        log("  %s/%s (%s)" % (code, name, mb(size) if size else "size unknown"))
        got = net.download(link, path, label=name, key=key)
        with open(lp(path), "rb") as fh:
            is_manifest = fh.read(4) == bps.MANIFEST_MAGIC.to_bytes(4, "little")
        if is_manifest:
            with open(lp(path), "rb") as fh:
                raw = fh.read()
            os.remove(lp(path))
            bases = [link.split("?")[0].rsplit("/", 1)[0]]
        else:
            if size and got != size:
                os.remove(lp(path))
                raise ItemError("%s arrived with the wrong size (%d, expected %d)" % (name, got, size))
            entry.update(kind="file", bytes=got, sha1=sha1_file(path).hex())
    else:
        raw, bases, _ = manifest_from_info(net, info)
    if raw is not None:
        man, _, got = install_manifest(cfg, net, raw, bases, dest_dir,
                                       os.path.join(state_dir, "staging", f["uid"]), key)
        entry.update(kind="manifest", files=len(man.files), bytes=man.total_size,
                     buildVersion=man.build_version)
    entry["downloaded"] = time.strftime("%Y-%m-%d %H:%M:%S")
    # every download of this file, oldest first, so a seller replacing its contents under the same id shows
    entry["history"] = list((rec or {}).get("history") or []) + [
        {k: entry[k] for k in ("downloaded", "bytes", "sha1", "buildVersion") if entry.get(k) is not None}]
    last = (rec or {}).get("sha1")
    if last and entry.get("sha1") and entry["sha1"] != last:
        log("  note: %s/%s has different contents than the copy downloaded %s (Fab file id %s)"
            % (code, name, rec.get("downloaded"), f["uid"]))
    write_item_json(cfg, item, entry)
    with STATE_LOCK:
        state["files"][f["uid"]] = dict(entry, assetId=item["assetId"], title=item.get("title"))
        write_json(os.path.join(state_dir, "state.json"), state)
    return got


def fetch_chunks(cfg, net, man, need, bases, stage, key=None):
    done = {"n": 0}
    total = len(need)
    PROGRESS.item(key, done=0, total=total, unit="chunks", step="Unreal Engine pack")
    lock = threading.Lock()
    last_print = [time.monotonic()]

    def one(c):
        out = os.path.join(stage, bps.guid_str(c.guid))
        if not os.path.exists(lp(out)):
            if any(c.secret_id):
                raise ItemError("pack is encrypted; this tool cannot open it")
            rel = bps.chunk_path(man.feature_level, c)
            err = None
            for attempt in range(2):          # a second try covers a corrupted transfer
                for base in bases:
                    try:
                        _, _, data = net.request("GET", base + "/" + rel)
                        payload = bps.decode_chunk(data, c)
                    except Fatal:
                        raise
                    except Exception as e:  # refused, failed, or a damaged chunk: try the next place
                        err = e
                        continue
                    tmp = out + ".tmp%d" % threading.get_ident()
                    with open(lp(tmp), "wb") as f:
                        f.write(payload)
                    os.replace(lp(tmp), lp(out))
                    err = None
                    break
                if err is None:
                    break
            if err is not None:
                raise ItemError("chunk %s failed: %s" % (bps.guid_str(c.guid), err))
        with lock:
            done["n"] += 1
            PROGRESS.item(key, done=done["n"])
            now = time.monotonic()
            if now - last_print[0] >= 5 or done["n"] == total:
                last_print[0] = now
                log("    chunks %d/%d" % (done["n"], total))

    with cf.ThreadPoolExecutor(max_workers=cfg["network"]["max_in_flight"],
                               initializer=set_tag, initargs=(getattr(THREAD, "tag", ""),)) as pool:
        futures = [pool.submit(one, c) for c in need.values()]
        try:
            for fu in cf.as_completed(futures):
                fu.result()
        except BaseException:
            for fu in futures:
                fu.cancel()
            if isinstance(sys.exc_info()[1], (Fatal, KeyboardInterrupt)):
                net.stop.set()
            raise


def assemble(f, path, stage):
    os.makedirs(lp(os.path.dirname(path)), exist_ok=True)
    tmp = path + PART
    h = hashlib.sha1()
    cache_guid, cache_data = None, None
    with open(lp(tmp), "wb") as out:
        for p in f.parts:
            if p.guid != cache_guid:
                with open(lp(os.path.join(stage, bps.guid_str(p.guid))), "rb") as cfh:
                    cache_data = cfh.read()
                cache_guid = p.guid
            piece = cache_data[p.offset:p.offset + p.size]
            if len(piece) != p.size:
                raise ItemError("chunk is shorter than the manifest says (%s)" % f.name)
            out.write(piece)
            h.update(piece)
    if h.digest() != f.sha1:
        os.remove(lp(tmp))
        raise ItemError("file failed its integrity check after assembly: %s" % f.name)
    os.replace(lp(tmp), lp(path))
