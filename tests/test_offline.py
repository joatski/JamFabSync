#!/usr/bin/python3
"""End-to-end test of the whole tool against a fake Fab and download server on 127.0.0.1; no real network.

    py test_offline.py              (or, with the small tests too:  py -m unittest)
"""
import contextlib
import hashlib
import io
import json
import os
import random
import re
import shutil
import struct
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))      # the package lives in ../src

import types
import unittest

import jamfabsync.accounts
import jamfabsync.commands
import jamfabsync.core
import jamfabsync.download
import jamfabsync.fab
import jamfabsync.net
import jamfabsync.settings
import jamfabsync.webui
from jamfabsync import bps

# One namespace with every module's names, for the tests below (patches go to the module that uses a name).
app = types.SimpleNamespace()
for _m in (jamfabsync.core, jamfabsync.net, jamfabsync.settings, jamfabsync.accounts, jamfabsync.fab, jamfabsync.download, jamfabsync.webui, jamfabsync.commands):
    app.__dict__.update({k: v for k, v in vars(_m).items() if not k.startswith("__")})
app.bps = bps

rng = random.Random(7)


def fstr(s):
    try:
        b = s.encode("ascii") + b"\0"
        return struct.pack("<i", len(b)) + b
    except UnicodeEncodeError:
        b = (s + "\0").encode("utf-16-le")
        return struct.pack("<i", -(len(b) // 2)) + b


def block(payload, ver=0):
    return struct.pack("<IB", len(payload) + 5, ver) + payload


def make_pack(files, chunk_size=4096):
    """files: {name: bytes}. Returns (chunk list, file entries, {guid: chunk file bytes})."""
    chunks, entries, blobs = [], [], {}
    for name, data in files.items():
        parts = []
        for off in range(0, len(data), chunk_size):
            piece = data[off:off + chunk_size]
            guid = tuple(rng.getrandbits(32) for _ in range(4))
            c = bps.Chunk(guid=guid, hash=rng.getrandbits(64), sha1=hashlib.sha1(piece).digest(),
                          window_size=len(piece))
            c.group = (zlib.crc32(bps.guid_bytes(guid)) & 0xFFFFFFFF) % 100
            comp = zlib.compress(piece)
            blob = (struct.pack("<4I", bps.CHUNK_MAGIC, 3, 66, len(comp)) + bps.guid_bytes(guid)
                    + struct.pack("<QB", c.hash, 1) + c.sha1 + b"\x03" + struct.pack("<I", len(piece)) + comp)
            assert len(blob) == 66 + len(comp)
            c.file_size = len(blob)
            chunks.append(c)
            blobs[guid] = blob
            # use the middle of the chunk for one part to exercise offsets
            parts.append(bps.FilePart(guid, 0, len(piece)))
        entries.append(bps.FileEntry(name=name, sha1=hashlib.sha1(data).digest(), parts=parts))
    return chunks, entries, blobs


def binary_manifest(level, chunks, entries):
    meta = (struct.pack("<iBI", level, 0, 0) + fstr("TestApp") + fstr("1.0-bin") + fstr("") + fstr("")
            + struct.pack("<i", 0) + fstr("") + fstr("") + fstr("") + fstr("buildid"))
    cdl = struct.pack("<i", len(chunks))
    cdl += b"".join(bps.guid_bytes(c.guid) for c in chunks)
    cdl += b"".join(struct.pack("<Q", c.hash) for c in chunks)
    cdl += b"".join(c.sha1 for c in chunks)
    cdl += bytes(c.group for c in chunks)
    cdl += b"".join(struct.pack("<I", c.window_size) for c in chunks)
    cdl += b"".join(struct.pack("<q", c.file_size) for c in chunks)
    fml = struct.pack("<i", len(entries))
    fml += b"".join(fstr(e.name) for e in entries)
    fml += b"".join(fstr("") for e in entries)
    fml += b"".join(e.sha1 for e in entries)
    fml += bytes(len(entries))
    fml += b"".join(struct.pack("<i", 1) + fstr("tag") for e in entries)
    for e in entries:
        fml += struct.pack("<i", len(e.parts))
        for p in e.parts:
            fml += struct.pack("<I", 28) + bps.guid_bytes(p.guid) + struct.pack("<2I", p.offset, p.size)
    # trailing columns a newer file-list version adds; the reader must skip them
    fml += b"".join(struct.pack("<I", 0) for e in entries) + b"".join(fstr("") for e in entries)
    custom = struct.pack("<i", 1) + fstr("k") + fstr("v")
    body = block(meta, 1) + block(cdl, 0) + block(fml, 1) + block(custom, 0)
    comp = zlib.compress(body)
    header = struct.pack("<4I", bps.MANIFEST_MAGIC, 41, len(body), len(comp)) + hashlib.sha1(body).digest() \
        + b"\x01" + struct.pack("<i", level)
    return header + comp


def to_blob(value, n):
    return "".join("%03d" % b for b in value.to_bytes(n, "little"))


def json_manifest(level, chunks, entries):
    return json.dumps({
        "ManifestFileVersion": to_blob(level, 4), "bIsFileData": False, "AppID": to_blob(0, 4),
        "AppNameString": "TestJson", "BuildVersionString": "1.0-json",
        "FileManifestList": [{
            "Filename": e.name, "FileHash": "".join("%03d" % b for b in e.sha1),
            "FileChunkParts": [{"Guid": bps.guid_str(p.guid), "Offset": to_blob(p.offset, 4),
                                "Size": to_blob(p.size, 4)} for p in e.parts]} for e in entries],
        "ChunkHashList": {bps.guid_str(c.guid): to_blob(c.hash, 8) for c in chunks},
        "ChunkShaList": {bps.guid_str(c.guid): c.sha1.hex().upper() for c in chunks},
        "DataGroupList": {bps.guid_str(c.guid): to_blob(c.group, 1) for c in chunks},
        "ChunkFilesizeList": {bps.guid_str(c.guid): to_blob(c.file_size, 8) for c in chunks},
        "CustomFields": {},
    }).encode()


class Fake:
    def __init__(self):
        self.routes = {}       # path -> bytes
        self.library = []
        self.library2 = []     # what the second account owns
        self.agents = set()    # User-Agent headers seen
        self.listings = {}     # listing uid -> public listing details
        self.manifests = {}    # artifactId -> manifest path
        self.hits = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.cdn_in_flight = 0
        self.max_cdn_in_flight = 0
        self.fail_once = set()
        self.fail_always = set()   # paths answered with 500 until removed
        self.token_grants = []     # grant_type of every sign-in request
        self.formats = {}      # listing uid -> asset-formats reply
        self.links = {}        # file uid -> route path
        self.ranges = []
        self.lock = threading.Lock()


def serve(fake):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def reply(self, status, body=b"", ctype="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def handle_any(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            path = self.path.split("?")[0]
            with fake.lock:
                fake.hits.append((self.command, self.path))
                fake.agents.add(self.headers.get("User-Agent"))
                fake.in_flight += 1
                fake.max_in_flight = max(fake.max_in_flight, fake.in_flight)
                is_cdn = path.startswith(("/cdn/", "/files/"))
                if is_cdn:
                    fake.cdn_in_flight += 1
                    fake.max_cdn_in_flight = max(fake.max_cdn_in_flight, fake.cdn_in_flight)
            try:
                base = "http://127.0.0.1:%d" % self.server.server_port
                if path == "/account/api/oauth/token":
                    assert self.headers["Authorization"].startswith("basic ")
                    fake.token_grants.append(re.search(rb"grant_type=(\w+)", body).group(1).decode())
                    if b"refresh_token=S" in body:
                        return self.reply(200, {"access_token": "AT2", "refresh_token": "S2", "expires_in": 7200,
                                                "account_id": "acct2", "displayName": "second"})
                    return self.reply(200, {"access_token": "AT", "refresh_token": "RT2", "expires_in": 7200,
                                            "account_id": "acct1", "displayName": "tester"})
                if path == "/e/accounts/acct2/ue/library":
                    assert self.headers["Authorization"] == "bearer AT2"
                    return self.reply(200, {"results": fake.library2, "cursors": {"next": None}})
                if path == "/e/accounts/acct1/ue/library":
                    assert self.headers["Authorization"] == "bearer AT"
                    if "cursor=p2" in self.path:
                        return self.reply(200, {"results": fake.library[2:], "cursors": {"next": None}})
                    return self.reply(200, {"results": fake.library[:2], "cursors": {"next": "p2"}})
                if path.startswith("/e/artifacts/") and self.command == "POST":
                    art = path.split("/")[3]
                    req = json.loads(body)
                    assert req["platform"] == "Windows" and req["item_id"]
                    only2 = {i["assetId"] for i in fake.library2} - {i["assetId"] for i in fake.library}
                    want = "bearer AT2" if req["item_id"] in only2 else "bearer AT"
                    if self.headers["Authorization"] != want:
                        return self.reply(403, b"not yours")
                    return self.reply(200, {"downloadInfo": [{
                        "artifactId": art, "buildVersion": "bv",
                        "distributionPointBaseUrls": [base + "/cdn/" + art],
                        "distributionPoints": [{"manifestUrl": base + "/cdn/" + art + "/m.manifest?sig=x",
                                                "signatureExpiration": "2099-01-01T00:00:00Z"}],
                        "manifestHash": hashlib.sha1(fake.routes["/cdn/" + art + "/m.manifest"]).hexdigest()}]})
                if path == "/i/taxonomy/asset-format-types":
                    return self.reply(200, {"results": [
                        {"code": "unity", "name": "Unity", "groupName": "Game Engine Formats"},
                        {"code": "fbx", "name": "FBX", "groupName": "3D Exchange Formats"}], "next": None})
                if path == "/i/taxonomy/categories":       # Fab's category list, in two pages
                    assert "Authorization" not in self.headers
                    if "cursor=2" in self.path:
                        return self.reply(200, {"results": [{"uid": "c1", "path": "sound-effects/impacts",
                                                             "name": "Impacts", "slug": "x"}], "next": None})
                    return self.reply(200, {"results": [{"uid": "c0", "path": "sound-effects", "name": "Sound Effects",
                                                         "slug": "y"}],
                                            "next": base + "/i/taxonomy/categories?cursor=2"})
                if path.startswith("/i/listings/") and path.endswith("/asset-formats"):
                    assert "Authorization" not in self.headers
                    uid = path.split("/")[3]
                    return self.reply(200, fake.formats[uid]) if uid in fake.formats else self.reply(404, b"")
                if path.startswith("/i/listings/") and len(path.split("/")) == 4:
                    uid = path.split("/")[3]
                    return self.reply(200, fake.listings[uid]) if uid in fake.listings else self.reply(404, b"")
                if path.startswith("/p/egl/listings/") and path.endswith("/download-info"):
                    assert self.headers["Authorization"] == "bearer AT"
                    seg = path.split("/")
                    assert seg[5] == "asset-formats" and seg[7] == "files"
                    return self.reply(200, {"downloadInfo": [{
                        "assetFormat": "asset-format/x/" + seg[6], "type": "binary",
                        "downloadUrl": base + fake.links[seg[8]] + "?f_token=x"}]})
                if path in fake.routes and self.headers.get("Range"):
                    start = int(self.headers["Range"].split("=")[1].rstrip("-"))
                    data = fake.routes[path]
                    fake.ranges.append((path, start))
                    self.send_response(206)
                    self.send_header("Content-Range", "bytes %d-%d/%d" % (start, len(data) - 1, len(data)))
                    self.send_header("Content-Length", str(len(data) - start))
                    self.end_headers()
                    self.wfile.write(data[start:])
                    return
                if path in fake.fail_always:
                    return self.reply(500, b"broken")
                if path in fake.routes:
                    time.sleep(0.02)
                    with fake.lock:
                        fail = path in fake.fail_once
                        fake.fail_once.discard(path)
                    if fail:
                        return self.reply(503, b"busy")
                    return self.reply(200, fake.routes[path], "application/octet-stream")
                return self.reply(404, b"nope")
            finally:
                with fake.lock:
                    fake.in_flight -= 1
                    if is_cdn:
                        fake.cdn_in_flight -= 1

        do_GET = do_POST = do_DELETE = handle_any

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main():
    fake = Fake()
    packs = {}
    specs = {
        "artA56": (18, "bin", {"Content/Maps/Level.umap": rng.randbytes(20000),
                               "Content/Tex/\u00e9t\u00e9.uasset": rng.randbytes(5000),
                               "Content/empty.txt": b""}),
        "artA54": (18, "bin", {"old.txt": b"old"}),
        "artB55": (12, "json", {"Content/B/Mesh.uasset": rng.randbytes(9000), "readme.txt": b"hello"}),
        "artE24": (24, "bin", {"Content/E/New.uasset": rng.randbytes(6000)}),
        "artG": (18, "bin", {"scene/scene.gltf": rng.randbytes(7000), "scene/tex.png": rng.randbytes(3000)}),
        "artF56": (18, "bin", {"Content/F/Second.uasset": rng.randbytes(8000)}),
    }
    for art, (level, kind, files) in specs.items():
        chunks, entries, blobs = make_pack(files)
        man = binary_manifest(level, chunks, entries) if kind == "bin" else json_manifest(level, chunks, entries)
        fake.routes["/cdn/%s/m.manifest" % art] = man
        for c in chunks:
            fake.routes["/cdn/%s/%s" % (art, bps.chunk_path(level, c))] = blobs[c.guid]
        packs[art] = (files, chunks, level)

    # path formats per feature level
    c0 = bps.Chunk(guid=(1, 2, 3, 0xABCDEF01), hash=0x1122334455667788, group=7)
    assert bps.chunk_path(18, c0) == "ChunksV4/07/1122334455667788_000000010000000200000003ABCDEF01.chunk"
    assert bps.chunk_path(24, c0).startswith("ChunksV5/plain/") and bps.chunk_path(24, c0).endswith(".chunk")
    assert bps.chunk_path(12, c0).startswith("ChunksV3/07/")

    def pv(art, *vers):
        return {"artifactId": art, "engineVersions": ["UE_" + v for v in vers], "targetPlatforms": ["Windows"]}

    UID_A = "aaaaaaaa-0000-0000-0000-000000000001"
    UID_D = "dddddddd-0000-0000-0000-000000000004"
    big = rng.randbytes(300000)
    fake.routes["/files/big.zip"] = big
    fake.links = {"file-fbx": "/files/big.zip", "file-gltf": "/cdn/artG/m.manifest", "file-uefn": "/files/nope"}

    def fmt(code, *files):
        return {"assetFormatType": {"code": code, "name": code.upper()},
                "files": [{"uid": u, "name": n, "fileSize": z} for u, n, z in files]}

    fake.formats = {
        UID_A: [fmt("unreal-engine", ("ver1", "1.0.0", None)), fmt("converted-files")],
        UID_D: [fmt("fbx", ("file-fbx", "big.zip", len(big))), fmt("gltf", ("file-gltf", "scene.zip", None)),
                fmt("uefn", ("file-uefn", "x", 5))],
    }
    fake.listings = {UID_A: {"isAiForbidden": True, "isAiGenerated": False, "isMature": False,
                             "tags": [{"name": "Stone", "slug": "stone", "uid": "t1"},
                                      {"name": "Cave", "slug": "cave", "uid": "t2"}],
                             "changelogs": [{"content": "<p>Fixed &amp; tidied</p><p>New cave</p>",
                                             "publishedAt": "2025-02-01T00:00:00Z", "uid": "c2"},
                                            {"content": "Initial release", "publishedAt": "2024-01-01T00:00:00Z",
                                             "uid": "c1"}], "licenses": [
        {"group": "standard", "name": "Personal", "slug": "personal", "isCc": False, "isCc0": False},
        {"group": "standard", "name": "Professional", "slug": "professional", "isCc": False, "isCc0": False}]}}
    fake.library = [
        {"assetId": "aaaaaaaa1111", "assetNamespace": "ns", "title": "Pack A: exact?",
         "customAttributes": [{"ListingIdentifier": UID_A}], "projectVersions":
            [pv("artA54", "5.3", "5.4"), pv("artA56", "5.6")]},
        {"assetId": "bbbbbbbb2222", "assetNamespace": "ns", "title": "Pack B older", "listingType": "Audio",
         "categories": [{"id": "c1", "name": "Impacts"}],
         "customAttributes": [{"ListingIdentifier": "bbbbbbbb-0000-0000-0000-00000000dead"}], "projectVersions":
            [pv("artB55", "5.4", "5.5"), pv("artB58", "5.8")]},
        {"assetId": "cccccccc3333", "assetNamespace": "ns", "title": "Pack C newer only", "projectVersions":
            [pv("artC57", "5.7")]},
        {"assetId": "dddddddd4444", "assetNamespace": "ns", "title": "Model D (fbx)", "projectVersions": [],
         "url": "https://www.fab.com/listings/" + UID_D},
        {"assetId": "eeeeeeee5555", "assetNamespace": "ns", "title": "Pack E v24", "projectVersions":
            [pv("artE24", "4.27", "5.0")]},
    ]

    srv = serve(fake)
    base = "http://127.0.0.1:%d" % srv.server_port
    work = tempfile.mkdtemp(prefix="jamfabsync-test-")
    os.environ["JAMFABSYNC_USER_DIR"] = os.path.join(work, "userdir")             # never the real settings
    os.environ["JAMFABSYNC_VAULT"] = "JamFabSyncTest-" + os.path.basename(work)   # never the real entries
    out = os.path.join(work, "out").replace("\\", "/")
    cfg_path = os.path.join(work, "app.ini")
    with open(cfg_path, "w") as f:
        f.write('target_engine_version = "5.6"\noutput_dir = "%s"\n'
                '[network]\nmax_in_flight = 3\nmax_packs_at_once = 1\nmax_requests_per_second = 0\n'
                'api_min_interval_seconds = 0.05\n'
                'backoff_base_seconds = 0.05\n'
                '[endpoints]\nfab = "%s"\naccount = "%s"\n' % (out, base, base))

    app.save_token({"refresh_token": "RT1", "account_id": "acct1"})
    assert app.load_token()["refresh_token"] == "RT1"
    for dirpath, _, names in os.walk(work):
        for n in names:
            with open(os.path.join(dirpath, n), "rb") as f:
                assert b"RT1" not in f.read(), "token must not be stored in clear text: " + n
    if app.use_vault():
        assert app.vault_read("acct1")[0]["refresh_token"] == "RT1", "sign-in must be in Credential Manager"
        assert not os.path.exists(app.accounts_dir()), "no sign-in files when Credential Manager is used"

    cfg0 = app.load_config(cfg_path)
    with contextlib.redirect_stdout(io.StringIO()):
        app.login_with_pasted(cfg0, app.Net(cfg0), '{"redirectUrl":"x","authorizationCode":"0123456789abcdef0123"}')
    assert fake.token_grants == ["authorization_code"] and app.load_token("acct1")["refresh_token"] == "RT2"

    first_chunk = "/cdn/artA56/" + bps.chunk_path(18, packs["artA56"][1][0])
    fake.fail_once.add(first_chunk)

    def run(*argv):
        return app.main(["--config", cfg_path, *argv])

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert run("plan") == 0
    plan_out = buf.getvalue()
    print(plan_out)
    assert not any(".chunk" in p or "/files/" in p or "download-info" in p for _, p in fake.hits), \
        "plan must not download anything but manifests"
    with open(os.path.join(out, ".jamfabsync", "sizes", "aaaaaaaa1111_artA56.json")) as f:
        assert json.load(f)["bytes"] == 25000
    ue_total = 25000 + 9005 + 6000
    assert "3 packs  %10s" % app.mb(ue_total) in plan_out, plan_out
    assert "still to download (Unreal Engine %s, other formats %s)" % (
        app.mb(ue_total), app.mb(len(big) + 5 - 5)) in plan_out, plan_out
    assert "1 other files" in plan_out, plan_out          # the gltf file has no size
    assert "could not read the listing's formats" not in plan_out, "a delisted listing (404) is not a problem"
    assert "Not yet downloaded, by type:" in plan_out and "Impacts (1)" in plan_out, plan_out
    fake.hits.clear()
    assert run("plan") == 0
    assert not any("/cdn/" in p or "/e/artifacts/" in p for _, p in fake.hits), "pack sizes must be remembered"
    assert not any("dead/asset-formats" in p for _, p in fake.hits), "a 404 format lookup must be remembered"
    for cat in ("audio", "Sound Effects", "impacts"):     # a type, a category above the item's, its own
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert run("plan", "--category", cat) == 0
        assert "1 library items" in buf.getvalue() and "1 packs" in buf.getvalue(), buf.getvalue()
    assert run("plan", "--category", "nonsense") == 2

    # checklist: plan --choose serves a page, the page posts the ticks, sync/plan --selected use them
    assert run("plan", "--selected") == 2, "nothing chosen yet"

    def browser(start, ids, seen):
        def open_(url):
            def go():
                with urllib.request.urlopen(url) as r:
                    seen["page"] = r.read().decode("utf-8")
                try:
                    urllib.request.urlopen(url.rsplit("/", 1)[0] + "/wrong-token")
                except urllib.error.HTTPError as e:
                    seen["wrong"] = e.code
                req = urllib.request.Request(url + "/save", method="POST", headers={"Content-Type": "application/json"},
                                             data=json.dumps({"assetIds": ids, "start": start}).encode())
                with urllib.request.urlopen(req) as r:
                    seen["reply"] = r.read()
            threading.Thread(target=go, daemon=True).start()
            return True
        return open_

    seen = {}
    real_open = app.webbrowser.open
    app.webbrowser.open = browser(False, ["aaaaaaaa1111", "not-offered"], seen)
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert run("plan", "--choose", "--cached") == 0
    finally:
        app.webbrowser.open = real_open
    out_choose = buf.getvalue()
    assert "/*DATA*/null" not in seen["page"] and "Pack A" in seen["page"] and '"ue_size"' not in seen["page"]
    assert seen["reply"] == b"saved" and seen["wrong"] == 404, seen
    assert "Saved 1 chosen items" in out_choose and "sync --selected" in out_choose, out_choose
    with open(os.path.join(out, ".jamfabsync", "selection.json")) as f:
        assert json.load(f)["assetIds"] == ["aaaaaaaa1111"], "only items offered on the page may be saved"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert run("plan", "--selected", "--cached") == 0
    assert "1 library items" in buf.getvalue() and "Only the 1 items chosen" in buf.getvalue(), buf.getvalue()
    app.webbrowser.open = browser(True, ["aaaaaaaa1111"], {})
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            pend = [{"item": {"assetId": "aaaaaaaa1111", "title": "A"}, "pv": None, "done": False, "need": 5}]
            assert app.choose_items(app.load_config(cfg_path), os.path.join(out, ".jamfabsync"), pend, False)
    finally:
        app.webbrowser.open = real_open
    os.remove(os.path.join(out, ".jamfabsync", "selection.json"))
    window_test(cfg_path)
    ddir = os.path.join(out, "Model D (fbx) [dddddddd]")
    os.makedirs(os.path.join(ddir, "fbx"))
    with open(os.path.join(ddir, "fbx", "big.zip.jamfabsync-part"), "wb") as f:
        f.write(big[:1000])           # a download that was cut off earlier

    assert run("sync") == 0
    assert not os.path.exists(os.path.join(ddir, "fbx", "big.zip.jamfabsync-part"))
    assert any(start == 1000 for _, start in fake.ranges), "a partial file must be resumed"
    assert fake.agents == {"JamFabSync/" + app.VERSION}, "every request identifies itself as JamFabSync"
    assert app.user_agent("launcher").startswith("UELauncher/") and app.user_agent(" Mine/2 ") == "Mine/2"
    assert app.user_agent("") == app.user_agent("JamFabSync") == "JamFabSync/" + app.VERSION
    prog = app.PROGRESS.snapshot()
    assert prog["phase"] == "Downloading" and prog["done"] == prog["total"] == 5, prog
    assert prog["items"] == {} and prog["counts"]["worked"] >= 3 and prog["counts"]["written"] > 0, prog
    assert app.load_token()["refresh_token"] == "RT2", "rotated refresh token must be saved"
    assert fake.max_in_flight <= 3, "in-flight limit exceeded: %d" % fake.max_in_flight
    assert fake.max_in_flight >= 2, "downloads did not run in parallel"
    assert sum(1 for _, p in fake.hits if p == first_chunk) == 2, "503 should be retried once"

    def check(dirname, art):
        for name, data in packs[art][0].items():
            with open(os.path.join(out, dirname, name), "rb") as f:
                assert f.read() == data, name

    check("Pack A_ exact_ [aaaaaaaa]/UE_5.6", "artA56")
    check("Pack B older [bbbbbbbb]/UE_5.5", "artB55")
    check("Pack E v24 [eeeeeeee]/UE_5.0", "artE24")
    check("Model D (fbx) [dddddddd]/gltf", "artG")
    with open(os.path.join(ddir, "fbx", "big.zip"), "rb") as f:
        assert f.read() == big
    assert fake.ranges == [("/files/big.zip", 1000)], fake.ranges
    assert not any("file-uefn" in p or "ver1" in p for _, p in fake.hits), "uefn / unreal entries must be skipped"
    with open(os.path.join(ddir, "fab.json")) as f:
        dj = json.load(f)
    assert dj["fabUrl"].endswith(UID_D) and dj["listingId"] == UID_D and dj["fabId"] == "dddddddd4444"
    assert [(d["folder"], d["kind"]) for d in dj["downloads"]] == [("fbx", "file"), ("gltf", "manifest")]
    assert dj["downloads"][0]["sha1"] == hashlib.sha1(big).hexdigest()
    first = dj["downloads"][0]["history"]
    assert [h["sha1"] for h in first] == [hashlib.sha1(big).hexdigest()], first

    # the seller replaces the file's contents under the same file id (same size): downloading it again adds to
    # its history, and says so
    os.remove(os.path.join(ddir, "fbx", "big.zip"))
    swapped = rng.randbytes(len(big))
    fake.routes["/files/big.zip"] = swapped
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        assert run("sync", "--only", "Model D") == 0, buf.getvalue()
    assert "fbx/big.zip has different contents than the copy downloaded" in buf.getvalue(), buf.getvalue()
    with open(os.path.join(ddir, "fab.json")) as f:
        hist = next(d for d in json.load(f)["downloads"] if d["folder"] == "fbx")["history"]
    assert [h["sha1"] for h in hist] == [hashlib.sha1(big).hexdigest(), hashlib.sha1(swapped).hexdigest()], hist
    rec = json.load(open(os.path.join(out, ".jamfabsync", "state.json")))["files"]["file-fbx"]
    assert len(rec["history"]) == 2 and rec["sha1"] == hashlib.sha1(swapped).hexdigest()
    os.remove(os.path.join(ddir, "fbx", "big.zip"))           # put things back as the rest of the test expects
    fake.routes["/files/big.zip"] = big
    with contextlib.redirect_stdout(io.StringIO()):
        assert run("sync", "--only", "Model D") == 0
    with open(os.path.join(out, "Pack A_ exact_ [aaaaaaaa]", "fab.json")) as f:
        aj = json.load(f)
    assert aj["downloads"][0]["engineVersion"] == "5.6"
    lic = aj["license"]
    assert lic["type"] == "Fab Standard License" and lic["termsUrl"].endswith("/eula"), lic
    assert lic["aiTrainingForbidden"] is True and "offered" not in lic and "tierHeld" not in lic, lic
    assert lic["unrealEngineOnly"] == "no", lic
    assert dj["license"]["unrealEngineOnly"] == "unknown", dj["license"]
    assert dj["license"]["type"] == "unknown" and dj["license"]["source"] == "listing is no longer on Fab", dj["license"]
    epic = app.license_info({"formats_cache_days": 7, "endpoints": {"fab": base}}, None,
                                os.path.join(out, ".jamfabsync"), {"assetId": "x", "seller": "Epic Games"})
    assert epic["unrealEngineOnly"] == "likely" and epic["source"] == "item has no Fab listing id", epic
    assert epic["unrealEngineOnlyStatement"] is None and lic["unrealEngineOnlyStatement"] is None
    said = app.license_info({"formats_cache_days": 7, "endpoints": {"fab": base}}, None,
                                os.path.join(out, ".jamfabsync"),
                                {"assetId": "y", "seller": "Someone", "description":
                                 "<ul><li>Crowds</li></ul>UE-Only Content - Licensed for Use Only with "
                                 "Unreal Engine-based Products"})
    assert said["unrealEngineOnly"] == "yes", said
    assert said["unrealEngineOnlyStatement"] == ("UE-Only Content - Licensed for Use Only with "
                                                 "Unreal Engine-based Products"), said
    assert app.store_stale({"license": {"aiUseForbidden": True}}) and not app.store_stale(aj)
    assert aj["tags"] == ["Stone", "Cave"], aj.get("tags")
    assert dj["tags"] == [] and dj["changelog"] == [], "a listing no longer on Fab has neither"
    assert aj["changelog"] == [{"date": "2024-01-01T00:00:00Z", "notes": "Initial release"},
                               {"date": "2025-02-01T00:00:00Z", "notes": "Fixed & tidied\nNew cave"}], aj["changelog"]
    assert app.store_stale({k: v for k, v in aj.items() if k != "tags"}), "no tags yet: refresh fills them in"
    assert not any("artA54" in p or "artC57" in p or "artB58" in p for _, p in fake.hits)
    assert not os.path.exists(os.path.join(out, ".jamfabsync", "staging", "aaaaaaaa1111"))

    # second run: nothing to do, no manifest or chunk traffic
    fake.hits.clear()
    assert run("sync") == 0
    assert not any("/cdn/" in p or "/e/artifacts/" in p or "download-info" in p or "/files/" in p
                   or "/i/listings/" in p for _, p in fake.hits), fake.hits

    # damage one file; --verify fetches only that file's chunks
    victim = os.path.join(out, "Pack A_ exact_ [aaaaaaaa]/UE_5.6", "Content/Tex/\u00e9t\u00e9.uasset")
    with open(victim, "r+b") as f:
        f.write(b"XXXX")
    fake.hits.clear()
    assert run("sync", "--verify", "--only", "Pack A") == 0
    check("Pack A_ exact_ [aaaaaaaa]/UE_5.6", "artA56")
    assert sum(1 for _, p in fake.hits if p.endswith(".chunk")) == 2, fake.hits

    # a corrupted chunk is rejected, and so are unsafe paths in a manifest
    try:
        blob = bytearray(next(iter(make_pack({"x": b"abc" * 100})[2].values())))
        blob[-1] ^= 0xFF
        bps.decode_chunk(bytes(blob))
        raise AssertionError("corrupt chunk accepted")
    except bps.FormatError:
        pass
    try:
        app.safe_rel("../evil.txt")
        raise AssertionError("unsafe path accepted")
    except app.ItemError:
        pass
    for unsafe in ("C:/x", "/abs", "a//b"):
        try:
            app.safe_rel(unsafe)
            raise AssertionError(unsafe)
        except app.ItemError:
            pass

    # several items at once: one shared in-flight limit, tagged output, resume of every interrupted item
    out2 = os.path.join(work, "out2").replace("\\", "/")
    cfg2 = os.path.join(work, "jamfabsync2.ini")
    with open(cfg2, "w") as f:
        f.write('target_engine_version = "5.6"\noutput_dir = "%s"\n'
                '[network]\nmax_in_flight = 3\nmax_packs_at_once = 3\nmax_requests_per_second = 0\n'
                'api_min_interval_seconds = 0.05\nbackoff_base_seconds = 0.05\n'
                '[endpoints]\nfab = "%s"\naccount = "%s"\n' % (out2, base, base))
    os.makedirs(os.path.join(out2, ".jamfabsync"))
    with open(os.path.join(out2, ".jamfabsync", "in-progress.json"), "w") as f:
        json.dump({"items": [{"assetId": "eeeeeeee5555"}, {"assetId": "dddddddd4444"}]}, f)
    fake.hits.clear()
    fake.ranges.clear()
    fake.max_cdn_in_flight = 0
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert app.main(["--config", cfg2, "sync"]) == 0
    par = buf.getvalue()
    print(par)
    assert "picking up where it stopped" in par
    heads = [l for l in par.splitlines() if l.startswith("[") and "] " in l and not l.split("]")[1].startswith("  ")]
    assert {heads[0][4:], heads[1][4:]} == {"Pack E v24", "Model D (fbx)"}, heads
    assert any(l.startswith("[1]  ") for l in par.splitlines()), "lines should carry the item's number"
    assert 2 <= fake.max_cdn_in_flight <= 3, "shared in-flight limit: %d" % fake.max_cdn_in_flight
    for dirname, art in (("Pack A_ exact_ [aaaaaaaa]/UE_5.6", "artA56"), ("Pack B older [bbbbbbbb]/UE_5.5", "artB55"),
                         ("Pack E v24 [eeeeeeee]/UE_5.0", "artE24"), ("Model D (fbx) [dddddddd]/gltf", "artG")):
        for name, data in packs[art][0].items():
            with open(os.path.join(out2, dirname, name), "rb") as f:
                assert f.read() == data, name
    with open(os.path.join(out2, "Model D (fbx) [dddddddd]", "fbx", "big.zip"), "rb") as f:
        assert f.read() == big
    assert not os.path.exists(os.path.join(out2, ".jamfabsync", "in-progress.json"))
    with open(os.path.join(out2, ".jamfabsync", "state.json")) as f:
        st = json.load(f)
    assert len(st["assets"]) == 3 and len(st["files"]) == 2, st
    fake.hits.clear()
    assert app.main(["--config", cfg2, "sync"]) == 0
    assert not any("/cdn/" in p or "/files/" in p for _, p in fake.hits), fake.hits

    # a second signed-in account: both libraries in one run, shared items once, each fetched with its owner
    app.save_token({"refresh_token": "S1", "account_id": "acct2", "displayName": "second"})
    assert [a["account_id"] for a in app.list_accounts()] == ["acct1", "acct2"]
    fake.library2 = [fake.library[0],
                     {"assetId": "ffffffff6666", "assetNamespace": "ns", "title": "Pack F second",
                      "projectVersions": [pv("artF56", "5.6")]}]
    out3 = os.path.join(work, "out3").replace("\\", "/")
    cfg3 = os.path.join(work, "jamfabsync3.ini")
    with open(cfg3, "w") as f:
        f.write('target_engine_version = "5.6"\noutput_dir = "%s"\n'
                '[network]\nmax_in_flight = 3\nmax_packs_at_once = 2\nmax_requests_per_second = 0\n'
                'api_min_interval_seconds = 0.05\nbackoff_base_seconds = 0.05\n'
                '[endpoints]\nfab = "%s"\naccount = "%s"\n' % (out3, base, base))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert app.main(["--config", cfg3, "sync"]) == 0
    two = buf.getvalue()
    print(two)
    assert "6 library items" in two and "second: 2 items, 1 of them" in two, two
    with open(os.path.join(out3, "Pack F second [ffffffff]", "UE_5.6", "Content/F/Second.uasset"), "rb") as f:
        assert f.read() == packs["artF56"][0]["Content/F/Second.uasset"]
    with open(os.path.join(out3, "Pack F second [ffffffff]", "fab.json")) as f:
        assert json.load(f)["account"] == "second"
    with open(os.path.join(out3, "Pack A_ exact_ [aaaaaaaa]", "fab.json")) as f:
        assert json.load(f)["account"] == "tester"
    assert re.search(r"Done: \d+ items worked on, 0 failures\. .* written to disk\.", two), two
    fj = os.path.join(out3, "Pack F second [ffffffff]", "fab.json")
    with open(fj) as f:
        d = json.load(f)
    del d["account"]
    del d["license"]
    with open(fj, "w") as f:
        json.dump(d, f)
    assert app.main(["--config", cfg3, "sync"]) == 0
    with open(fj) as f:
        d = json.load(f)
    assert d["account"] == "second", "account must be filled in for items already downloaded"
    assert d["license"]["type"] == "unknown", "license must be filled in for items already downloaded"
    # refresh: only fab.json files are brought up to date; nothing is downloaded
    del d["license"]
    with open(fj, "w") as f:
        json.dump(d, f)
    fa = os.path.join(out3, "Pack A_ exact_ [aaaaaaaa]", "fab.json")
    with open(fa) as f:
        a = json.load(f)
    a["license"] = {"type": "x", "aiUseForbidden": True, "unrealEngineOnly": "not indicated"}   # older layout
    with open(fa, "w") as f:
        json.dump(a, f)
    before = len(os.listdir(os.path.join(out3)))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert app.main(["--config", cfg3, "refresh", "--cached"]) == 0
    ref = buf.getvalue()
    print(ref)
    assert "2 updated" in ref and "Done:" not in ref and "Adding store details (license, tags, changelog) of 2 items" in ref, ref
    assert len(os.listdir(out3)) == before
    with open(fj) as f:
        assert json.load(f)["license"]["type"] == "unknown"
    with open(fa) as f:
        a = json.load(f)["license"]
    assert a["type"] == "Fab Standard License" and a["unrealEngineOnly"] == "no" and "aiUseForbidden" not in a, a
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert app.main(["--config", cfg3, "refresh", "--cached"]) == 0
    assert "0 updated" in buf.getvalue() and "Adding" not in buf.getvalue(), buf.getvalue()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert app.main(["--config", cfg3, "refresh", "--cached", "--all"]) == 0
    assert "Re-checking store details (license, tags, changelog) of" in buf.getvalue() and " 0 already up to date" in buf.getvalue(), \
        buf.getvalue()
    assert app.load_token("acct2")["refresh_token"] == "S2" and app.load_token("acct1")["refresh_token"] == "RT2"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert app.main(["--config", cfg3, "list", "--account", "second"]) == 0
    assert "2 library items" in buf.getvalue(), buf.getvalue()
    assert app.main(["--config", cfg3, "accounts"]) == 0
    assert app.main(["--config", cfg3, "logout"]) == 2, "logout must ask which account when there are two"
    assert app.main(["--config", cfg3, "logout", "--account", "second"]) == 0
    assert [a["account_id"] for a in app.list_accounts()] == ["acct1"]

    # a second sync on the same folder is refused while one is running
    with app.take_lock(os.path.join(out, ".jamfabsync")):
        assert run("sync") == 2, "second sync on the same folder must be refused"
    assert run("sync") == 0

    assert run("status") == 0

    out4 = os.path.join(work, "out4").replace("\\", "/")
    cfg4 = os.path.join(work, "jamfabsync4.ini")
    with open(cfg4, "w") as f:
        f.write('target_engine_version = "5.6"\noutput_dir = "%s"\n'
                '[network]\nmax_in_flight = 1\nmax_packs_at_once = 1\nretries = 1\napi_min_interval_seconds = 0\n'
                'backoff_base_seconds = 0.05\n[endpoints]\nfab = "%s"\naccount = "%s"\n' % (out4, base, base))
    e_chunks = ["/cdn/artE24/" + bps.chunk_path(24, c) for c in packs["artE24"][1]]
    assert len(e_chunks) == 2
    fake.fail_always.add(e_chunks[1])
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        assert app.main(["--config", cfg4, "sync", "--only", "Pack E"]) == 1, "the item fails, the run does not"
    assert "FAILED" in buf.getvalue(), buf.getvalue()
    c4 = app.load_config(cfg4)
    inc = app.incomplete_downloads(c4, app.library_items(c4))
    assert [e["title"] for e in inc] == ["Pack E v24"] and inc[0]["bytes"] > 0, inc
    fake.fail_always.clear()
    fake.hits.clear()
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        assert app.main(["--config", cfg4, "sync", "--incomplete"]) == 0, buf.getvalue()
    assert "Only the 1 items with downloads that were started and not finished" in buf.getvalue(), buf.getvalue()
    got = [p for _, p in fake.hits if p.endswith(".chunk")]
    assert got == [e_chunks[1]], "only the chunk that was missing is fetched again: %s" % got
    check_dir = os.path.join(out4, "Pack E v24 [eeeeeeee]", "UE_5.0", "Content", "E", "New.uasset")
    with open(check_dir, "rb") as f:
        assert f.read() == packs["artE24"][0]["Content/E/New.uasset"]
    assert app.incomplete_downloads(c4, app.library_items(c4)) == [], "nothing left half done"

    # the seller uploads a new build of Pack E: it shows as an update, and downloading it fetches only what
    # changed and removes the file the new build no longer has
    e_dir = os.path.join(out4, "Pack E v24 [eeeeeeee]", "UE_5.0")
    e_new = {"Content/E/Added.uasset": rng.randbytes(3000)}
    chunks, entries, blobs = make_pack(e_new)
    fake.routes["/cdn/artE24/m.manifest"] = binary_manifest(24, chunks, entries)
    for c in chunks:
        fake.routes["/cdn/artE24/" + bps.chunk_path(24, c)] = blobs[c.guid]
    item_e = next(i for i in fake.library if i["assetId"] == "eeeeeeee5555")
    with contextlib.redirect_stdout(io.StringIO()):
        assert app.main(["--config", cfg4, "list"]) == 0
    state4 = json.load(open(os.path.join(out4, ".jamfabsync", "state.json")))
    assert state4["assets"]["eeeeeeee5555"]["buildVersion"], "the build is recorded"
    entry = next(e for e in app.library_data(c4)["items"] if e["id"] == "eeeeeeee5555")
    assert entry["update"] is None, "the same build: no update"
    item_e["projectVersions"][0]["buildVersions"] = [{"platform": "Windows", "buildVersion": "bv2"}]
    with contextlib.redirect_stdout(io.StringIO()):
        assert app.main(["--config", cfg4, "list"]) == 0
    entry = next(e for e in app.library_data(c4)["items"] if e["id"] == "eeeeeeee5555")
    assert entry["update"] == "build", entry
    win = app.Window(app.build_parser().parse_args(["--config", cfg4]))
    assert win.summary()["updates"] == 1
    fake.hits.clear()
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        assert app.main(["--config", cfg4, "sync", "--updates"]) == 0, buf.getvalue()
    text = buf.getvalue()
    assert "Only the 1 packs with an update" in text and "removed 1 files the new build no longer has" in text, text
    assert sorted(os.listdir(os.path.join(e_dir, "Content", "E"))) == ["Added.uasset"]
    with open(os.path.join(e_dir, "Content", "E", "Added.uasset"), "rb") as f:
        assert f.read() == e_new["Content/E/Added.uasset"]
    state4 = json.load(open(os.path.join(out4, ".jamfabsync", "state.json")))
    assert state4["assets"]["eeeeeeee5555"]["buildVersion"] == "bv2"
    assert next(e for e in app.library_data(c4)["items"] if e["id"] == "eeeeeeee5555")["update"] is None
    assert app.Window(app.build_parser().parse_args(["--config", cfg4])).summary()["updates"] == 0
    item_e["projectVersions"][0].pop("buildVersions")

    # the window lists a half-finished file and deletes it on request
    part = os.path.join(out4, "Pack E v24 [eeeeeeee]", "fbx", "half.zip.jamfabsync-part")
    os.makedirs(os.path.dirname(part))
    with open(part, "wb") as f:
        f.write(b"x" * 1000)
    win = app.Window(app.build_parser().parse_args(["--config", cfg4]))
    st = win.summary()
    assert [(e["title"], e["bytes"]) for e in st["incomplete"]] == [("Pack E v24", 1000)], st
    page = app.LocalPage(win.routes())
    try:
        req = urllib.request.Request(page.url + "/api/incomplete/delete", method="POST", data=b"{}",
                                     headers={"Content-Type": "application/json"})
        with contextlib.redirect_stdout(io.StringIO()):
            with urllib.request.urlopen(req) as r:
                assert json.loads(r.read()) == {"deleted": 1, "freed": 1000}
    finally:
        page.close()
    assert not os.path.exists(part) and win.summary()["incomplete"] == []

    # on a slow drive the window's state does not wait for the download folder, nor start look after look
    slow, calls = threading.Event(), []
    real_disk_part = win.disk_part
    win.disk_part = lambda *a: (calls.append(1), slow.wait(10), real_disk_part(*a))[2]
    t0 = time.time()
    for _ in range(4):
        st = win.summary()
        assert st["accounts"] is not None and "updates" in st, "the last look's figures are kept meanwhile"
    assert time.time() - t0 < 4 and len(calls) == 1, (time.time() - t0, calls)
    slow.set()
    win.disk_part = real_disk_part

    settings_test(work, out, base)
    srv.shutdown()
    return work


def window_test(cfg_path):
    """The interactive window: state, jobs and their output, sign-in errors, the checklist and settings."""
    args = app.build_parser().parse_args(["--config", cfg_path])
    assert args.command is None, "no command must mean the window"
    win = app.Window(args)
    started = []
    real_stdout = sys.stdout
    jamfabsync.webui.OUTPUT = app.Output(real_stdout)
    sys.stdout = jamfabsync.webui.OUTPUT
    page = app.LocalPage(win.routes())
    try:
        def get(path):
            with urllib.request.urlopen(page.url + path) as r:
                return r.read()

        def post(path, body):
            req = urllib.request.Request(page.url + path, method="POST", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req) as r:
                return r.read()

        def finished():
            for _ in range(600):
                st = json.loads(get("/api/state"))
                if st.get("job") and not st["job"]["running"]:
                    return st
                time.sleep(0.1)
            raise AssertionError("job did not finish")

        html = get("").decode("utf-8")
        assert "<title>JamFabSync</title>" in html and "/*DATA*/null" not in html
        st = json.loads(get("/api/state"))
        assert [a["name"] for a in st["accounts"]] == ["tester"] and st["problems"] == [], st
        assert st["known"] == 5 and st["itemsDownloaded"] == 0 and st["settingsFound"] is True, st
        try:
            post("/api/run", {"action": "nonsense"})
            raise AssertionError("unknown action must be refused")
        except urllib.error.HTTPError as e:
            assert e.code == 400 and "Unknown action" in json.loads(e.read())["error"]
        try:
            urllib.request.urlopen(urllib.request.Request(page.url + "/api/run", method="POST", data=b"action=sync",
                                                          headers={"Content-Type": "application/x-www-form-urlencoded"}))
            raise AssertionError("a form post from another page must be refused")
        except urllib.error.HTTPError as e:
            assert e.code == 415

        hold = threading.Event()
        win.start("Hold", fn=lambda cfg, net: hold.wait(10) and 0)
        try:
            post("/api/run", {"action": "status"})
            raise AssertionError("a second job must be refused while one runs")
        except urllib.error.HTTPError as e:
            assert e.code == 400 and "Wait for" in json.loads(e.read())["error"]
        hold.set()
        finished()

        post("/api/run", {"action": "status"})
        assert finished()["job"]["code"] == 0
        assert "downloads," in json.loads(get("/api/output?since=0"))["text"]

        post("/api/login", {"code": "not a code"})
        st = finished()
        assert st["job"]["title"] == "Sign in" and st["job"]["code"] == 2, st
        mark = json.loads(get("/api/output?since=0"))["next"]

        empty = get("/choose").decode("utf-8")
        assert "Nothing to choose from yet" in empty and '"run", action: "plan"' in empty, "no plan yet: a button"
        post("/api/run", {"action": "plan", "cached": True, "category": "Audio"})
        st = finished()
        assert st["job"]["code"] == 0 and st["checklist"]["count"] == 1, st
        assert st["progress"]["phase"] == "Plan ready" and st["progress"]["counts"]["items"] == 1, st["progress"]
        text = json.loads(get("/api/output?since=%d" % mark))["text"]
        assert "ready in the Choose tab" in text and "Reading library" in text, text
        chk = get("/choose").decode("utf-8")
        assert "Pack B older" in chk and "Pack A" not in chk, "the checklist must follow the category"
        assert '"path": ["Audio", "Sound Effects", "Impacts"]' in chk, "the item's place in Fab's hierarchy"
        assert '"order": 0.2,' in chk and 'value="order"' in chk, "Pack B is 2nd of 5 in the library listing"
        win.start = lambda title, argv=None, fn=None: started.append(argv)
        assert post("/choose/save", {"assetIds": ["bbbbbbbb2222", "aaaaaaaa1111"], "start": True}) == b"saved"
        assert started == [["sync", "--selected"]], started
        assert json.loads(get("/api/state"))["selected"] == 1, "only items on the checklist may be chosen"
        del win.start                                   # the real one again
        assert "checklist" in json.loads(get("/api/state"))
        win.start("Download", ["sync", "--cached", "--only", "no such item"])
        assert finished()["job"]["code"] == 0
        assert "checklist" not in json.loads(get("/api/state")), "a finished download makes the checklist stale"
        after = get("/choose").decode("utf-8")
        assert '"afterDownload": 0' in after and "Download finished" in after, "the Choose tab says so"

        lib = get("/library").decode("utf-8")
        assert "/*DATA*/null" not in lib and "function categoryOptions" in lib, "library page with shared script"
        data = json.loads(re.search(r"const DATA = (.*?);\n", lib).group(1).replace("<\\/", "</"))
        assert sorted(i["title"] for i in data["items"]) == sorted(i["title"] for i in app.read_json(
            os.path.join(os.path.dirname(cfg_path), "out", ".jamfabsync", "library-acct1.json"), [])), data
        assert not any(i["downloads"] for i in data["items"]), "nothing is downloaded yet at this point"
        b_item = next(i for i in data["items"] if i["title"] == "Pack B older")
        assert b_item["path"] == ["Audio", "Sound Effects", "Impacts"] and b_item["versions"] == ["5.4", "5.5", "5.8"]
        orders = [i["order"] for i in data["items"]]
        assert orders == [0, 0.2, 0.4, 0.6, 0.8], "place in the library listing, account by account"
        try:
            post("/library/open", {"id": "aaaaaaaa1111"})
            raise AssertionError("an item without a folder cannot be opened")
        except urllib.error.HTTPError as e:
            assert e.code == 400 and "no folder" in json.loads(e.read())["error"]

        conf = get("/config").decode("utf-8")
        assert "Downloads at the same time" in conf and '"embedded": true' in conf
        types = {t["code"]: t for t in app.settings_page_data(cfg_path)["formatTypes"]}
        assert types["unity"]["group"] == "Game Engine Formats" and types["fbx"]["items"] == 1, types
        assert types["gltf"]["group"] == "Other Formats", "formats seen in the library but not on Fab's list too"
        try:
            post("/config/save", {"values": {"network.retries": "lots"}})
            raise AssertionError("a bad number must be refused")
        except urllib.error.HTTPError as e:
            assert e.code == 400 and "network.retries" in json.loads(e.read())["errors"]
        r = json.loads(post("/config/save", {"values": {"network.retries": "5"}}))
        assert r["saved"] == cfg_path and r["problems"] == [], r
        cfg = app.load_config(cfg_path)
        assert cfg["network"]["retries"] == 5 and cfg["network"]["max_in_flight"] == 3, "other settings must stay"
        assert cfg["network"]["backoff_base_seconds"] == 0.05
        post("/api/quit", {})
        assert win.quit.is_set()
    finally:
        page.close()
        sys.stdout = real_stdout
        jamfabsync.webui.OUTPUT = None
    os.remove(os.path.join(os.path.dirname(cfg_path), "out", ".jamfabsync", "selection.json"))


def settings_test(work, out, base):
    """INI files: next to the tool, then the per-user one (which wins); the settings page writes only what
    differs; with no settings file the window opens on its settings."""
    here = os.path.join(work, "tool")
    os.makedirs(here)
    for n in ("choose.html", "config.html", "gui.html"):
        shutil.copy(os.path.join(jamfabsync.core.PAGES, n), here)
    real_here = jamfabsync.settings.ROOT
    jamfabsync.settings.ROOT = here
    try:
        user_ini = app.user_settings_path()
        win = app.Window(app.build_parser().parse_args([]))
        assert win.summary()["settingsFound"] is False, "no settings file: the window starts on its settings"
        with open(os.path.join(here, "jamfabsync.ini"), "w") as f:
            f.write('target_engine_version = "5.6"\noutput_dir = "%s"\nformats = *\n'
                    '[network]\nmax_in_flight = 4\napi_min_interval_seconds = 0.05\n'
                    '[endpoints]\nfab = %s\naccount = %s\n' % (out, base, base))
        cfg, origin, found = app.load_settings()
        assert found == [os.path.join(here, "jamfabsync.ini")] and win.summary()["settingsFound"] is True
        assert cfg["network"]["max_in_flight"] == 4 and cfg["output_dir"] == out and cfg["formats"] == ["*"]

        # the per-user file on top
        os.makedirs(os.path.dirname(user_ini), exist_ok=True)
        with open(user_ini, "w") as f:
            f.write("[network]\nmax_in_flight = 7\n")
        cfg, origin, found = app.load_settings()
        assert cfg["network"]["max_in_flight"] == 7 and cfg["target_engine_version"] == "5.6" and len(found) == 2
        rows = {r["key"]: r for r in app.settings_page_data()["settings"]}
        assert rows["network.max_in_flight"]["origin"] == "your settings"
        assert rows["network.max_in_flight"]["default"] == "4", "falls back to the file next to the tool"
        assert rows["general.output_dir"]["origin"] == "jamfabsync.ini next to the tool"
        assert rows["network.retries"]["origin"] == "default"

        # the page writes only what differs from what a setting would otherwise be
        sent = {r["key"]: r["value"] for r in rows.values()}
        sent["network.max_packs_at_once"] = "3"
        sent["general.formats"] = "unreal-engine, fbx"
        sent["network.max_in_flight"] = "4"
        code, _, body = app.save_settings_from_page({"values": sent})
        assert code == 200 and json.loads(body)["problems"] == [], body
        with open(user_ini) as f:
            text = f.read()
        assert "max_packs_at_once = 3" in text and "formats = unreal-engine, fbx" in text, text
        assert "max_in_flight =" not in text and "output_dir =" not in text, text
        cfg, origin, _ = app.load_settings()
        assert cfg["network"]["max_in_flight"] == 4 and cfg["formats"] == ["unreal-engine", "fbx"]
        with contextlib.redirect_stdout(io.StringIO()):
            assert app.main(["status"]) == 0, "no --config: the two files are used"

        with open(user_ini, "a") as f:
            f.write("[network]\nbogus = 1\n" if "[network]" not in text else "bogus = 1\n")
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            assert app.main(["status"]) == 2
        assert "Unknown setting bogus" in buf.getvalue(), buf.getvalue()
        os.remove(user_ini)
        os.remove(os.path.join(here, "jamfabsync.ini"))
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            assert app.main(["status"]) == 2
        assert "Set the download folder" in buf.getvalue() and "jamfabsync.py config" in buf.getvalue()
    finally:
        jamfabsync.settings.ROOT = real_here


def clean_vault():
    if app.use_vault() and os.environ.get("JAMFABSYNC_VAULT", "").startswith("JamFabSyncTest-"):
        for t in app.vault_list():
            app.vault_delete(t["account_id"])


class EndToEnd(unittest.TestCase):
    """One ordered run of the whole tool; each step builds on the one before, so it is a single test."""

    def test_everything(self):
        work = main()
        shutil.rmtree(work, ignore_errors=True)       # kept for a look when the test fails

    @classmethod
    def tearDownClass(cls):
        clean_vault()


if __name__ == "__main__":
    unittest.main()
