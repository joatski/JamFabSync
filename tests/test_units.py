#!/usr/bin/python3
"""Small, standalone tests of single pieces of JamFabSync. No real network.

    py -m unittest              (runs these and the end-to-end test in test_offline.py)
"""
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import warnings
import zlib
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))  # ../src

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from jamfabsync import bps
from jamfabsync.core import Fatal, HttpError, ItemError, describe, lp, safe_rel
from jamfabsync.download import read_manifest
from jamfabsync.fab import choose_version, extra_items, file_name, format_files
from jamfabsync.net import LAUNCHER_USER_AGENT, Net, user_agent
from jamfabsync.settings import DEFAULTS, defaults_text, load_settings, read_settings_file, settings_text


# Net keeps connections open per thread for reuse; in these short tests that only causes warnings.
warnings.filterwarnings("ignore", category=ResourceWarning)


def network(**overrides):
    """A config with quick network settings, for Net."""
    n = dict(DEFAULTS["network"], retries=0, backoff_base_seconds=0.05, backoff_max_seconds=0.1,
             api_min_interval_seconds=0, timeout_seconds=5)
    n.update(overrides)
    return dict(DEFAULTS, network=n)


class Server:
    """A tiny local web server: routes {path: function(handler) -> (status, headers, body)}."""

    def __init__(self, routes):
        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                status, headers, body = routes[self.path.split("?")[0]](self)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = "http://127.0.0.1:%d" % self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Refusals(unittest.TestCase):
    """403/429 from Fab: a burst from parallel downloads counts once; repeated refusals stop the run."""

    def setUp(self):
        self.server = Server({"/no": lambda h: (429, {}, b"slow down"), "/ok": lambda h: (200, {}, b"fine")})
        self.addCleanup(self.server.close)

    def test_a_burst_counts_once(self):
        net = Net(network(max_consecutive_refusals=3))
        errors = []

        def one():
            try:
                net.request("GET", self.server.base + "/no")
            except (HttpError, Fatal) as e:
                errors.append(e)

        threads = [threading.Thread(target=one) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(errors), 16)
        self.assertTrue(all(isinstance(e, HttpError) for e in errors), errors)
        self.assertEqual(net.refusals["cdn"], 1)
        self.assertFalse(net.stop.is_set())

    def test_refusals_in_a_row_stop_the_run(self):
        net = Net(network(max_consecutive_refusals=2))
        net.refusal_gap = 0.05
        with self.assertRaises(HttpError):
            net.request("GET", self.server.base + "/no")
        time.sleep(0.25)
        with self.assertRaises(Fatal) as cm:
            net.request("GET", self.server.base + "/no")
        self.assertIn("refused 2 requests in a row", str(cm.exception))
        self.assertTrue(net.stop.is_set())

    def test_a_success_starts_the_count_again(self):
        net = Net(network(max_consecutive_refusals=2))
        net.refusal_gap = 0.05
        with self.assertRaises(HttpError):
            net.request("GET", self.server.base + "/no")
        net.request("GET", self.server.base + "/ok")
        time.sleep(0.25)
        with self.assertRaises(HttpError):
            net.request("GET", self.server.base + "/no")
        self.assertFalse(net.stop.is_set())


class MatureListings(unittest.TestCase):
    """Fab answers 403 "Mature content hidden for user" for mature store pages: not a refusal, and recorded."""

    def setUp(self):
        hidden = lambda h: (403, {"Content-Type": "application/json"}, b'{"detail":"Mature content hidden for user"}')
        self.server = Server({"/i/listings/m1": hidden, "/i/listings/m2": hidden, "/i/listings/m3": hidden})
        self.addCleanup(self.server.close)
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_hidden_store_pages_are_not_refusals_and_are_noted(self):
        from jamfabsync.fab import add_store_details
        cfg = dict(network(max_consecutive_refusals=2), endpoints={"fab": self.server.base})
        net = Net(cfg)
        net.refusal_gap = 0
        for uid in ("m1", "m2", "m3"):
            item = {"assetId": uid, "customAttributes": [{"ListingIdentifier": uid}]}
            lic = add_store_details(cfg, net, self.dir, item)
            self.assertTrue(lic["mature"] and "hidden" in lic["source"], lic)
            self.assertEqual((item["_tags"], item["_changelog"]), (None, None), "not known, rather than none")
        self.assertEqual(net.refusals["api"], 0)
        self.assertFalse(net.stop.is_set())


class Downloads(unittest.TestCase):
    def test_redirect_loop_ends(self):
        server = Server({"/loop": lambda h: (302, {"Location": "/loop"}, b"")})
        self.addCleanup(server.close)
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        with self.assertRaises(ItemError) as cm:
            Net(network()).download(server.base + "/loop", os.path.join(work, "f.bin"))
        self.assertIn("too many redirects", str(cm.exception))

    def test_resume_that_does_not_continue_starts_over(self):
        data = b"0123456789" * 1000

        def ranged(h):                  # answers a resume with the wrong part of the file
            if h.headers.get("Range"):
                return 206, {"Content-Range": "bytes 0-%d/%d" % (len(data) - 1, len(data))}, data
            return 200, {}, data
        server = Server({"/f": ranged})
        self.addCleanup(server.close)
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        path = os.path.join(work, "f.bin")
        with open(path + ".jamfabsync-part", "wb") as f:
            f.write(b"junk")
        Net(network(retries=2)).download(server.base + "/f", path)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), data)


class Manifests(unittest.TestCase):
    def test_chunk_paths(self):
        c = bps.Chunk(guid=(1, 2, 3, 0xABCDEF01), hash=0x1122334455667788, group=7)
        self.assertEqual(bps.chunk_path(18, c), "ChunksV4/07/1122334455667788_000000010000000200000003ABCDEF01.chunk")
        self.assertTrue(bps.chunk_path(24, c).startswith("ChunksV5/plain/"))
        self.assertTrue(bps.chunk_path(12, c).startswith("ChunksV3/07/"))

    def test_damaged_manifest_fails_the_item_only(self):
        damaged = bps.MANIFEST_MAGIC.to_bytes(4, "little") + bytes(36) + zlib.compress(b"x")[:5]
        for raw in (b"garbage", damaged, b'{"FileManifestList": 5}'):
            with self.assertRaises(ItemError):
                read_manifest(raw)


class Paths(unittest.TestCase):
    def test_unsafe_names_in_a_manifest(self):
        for bad in ("../evil.txt", "C:/x", "/abs", "a//b", "a/../b"):
            with self.assertRaises(ItemError, msg=bad):
                safe_rel(bad)
        self.assertEqual(safe_rel("Content/Maps/A.umap"), os.path.join("Content", "Maps", "A.umap"))

    @unittest.skipUnless(os.name == "nt", "Windows paths")
    def test_long_paths_also_on_network_shares(self):
        self.assertTrue(lp("C:/x").startswith("\\\\?\\C:"))
        self.assertEqual(lp("\\\\nas\\share\\x"), "\\\\?\\UNC\\nas\\share\\x")
        self.assertEqual(lp("\\\\?\\C:\\x"), "\\\\?\\C:\\x")

    def test_files_with_the_same_name_are_kept_apart(self):
        formats = [{"assetFormatType": {"code": "fbx", "name": "FBX"},
                    "files": [{"uid": "aaaaaaaa1", "name": "Textures.zip"}, {"uid": "bbbbbbbb2", "name": "textures.ZIP"},
                              {"uid": "cccccccc3", "name": "Other.zip"}]}]
        names = [file_name(f) for _, _, f in format_files(dict(DEFAULTS, formats=["*"]), formats)]
        self.assertEqual(names, ["Textures.zip", "textures (bbbbbbbb).ZIP", "Other.zip"])


class Versions(unittest.TestCase):
    def item(self, *versions):
        return {"projectVersions": [{"artifactId": "a" + v, "engineVersions": ["UE_" + v]} for v in versions]}

    def test_exact_then_older(self):
        self.assertEqual(choose_version(self.item("5.6", "5.8"), (5, 8), "skip")[2], "exact")
        pv, ev, reason = choose_version(self.item("5.4", "5.6"), (5, 8), "skip")
        self.assertEqual((pv["artifactId"], ev, reason), ("a5.6", (5, 6), "older"))

    def test_versions_without_a_build_are_left_out(self):
        item = self.item("5.6", "5.8")
        item["projectVersions"][1]["buildVersions"] = []            # 5.8 listed, but Fab has no build of it
        item["projectVersions"][0]["buildVersions"] = [{"platform": "Windows"}]
        pv, ev, reason = choose_version(item, (5, 8), "skip")
        self.assertEqual((pv["artifactId"], reason), ("a5.6", "older"))
        item["projectVersions"][0]["buildVersions"] = []
        self.assertEqual(choose_version(item, (5, 8), "skip"), (None, None, "no-build"))

    def test_only_newer(self):
        self.assertEqual(choose_version(self.item("5.9"), (5, 8), "skip")[0], None)
        pv, ev, reason = choose_version(self.item("6.0", "5.9"), (5, 8), "oldest")
        self.assertEqual((pv["artifactId"], ev, reason), ("a5.9", (5, 9), "newer"))


class Settings(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work, True)

    def write(self, text):
        path = os.path.join(self.work, "s.ini")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_values_may_contain_hash_and_semicolon(self):
        path = self.write(settings_text({("general", "output_dir"): "D:/Fab #1; new",
                                         ("network", "user_agent"): "X (a ;b)"}))
        cfg, _, _ = load_settings(path)
        self.assertEqual(cfg["output_dir"], "D:/Fab #1; new")
        self.assertEqual(cfg["network"]["user_agent"], "X (a ;b)")

    def test_defaults_text_matches_the_defaults(self):
        cfg, _, _ = load_settings(self.write(defaults_text()))
        self.assertEqual(cfg, json.loads(json.dumps(DEFAULTS)))

    def test_unknown_setting(self):
        with self.assertRaises(Fatal):
            read_settings_file(self.write("[network]\nbogus = 1\n"))

    def test_user_agent(self):
        self.assertEqual(user_agent(""), user_agent("JamFabSync"))
        self.assertTrue(user_agent("jamfabsync").startswith("JamFabSync/"))
        self.assertEqual(user_agent("launcher"), LAUNCHER_USER_AGENT)
        self.assertEqual(user_agent(" Mine/2 "), "Mine/2")


class Library(unittest.TestCase):
    def test_extra_listing_with_a_damaged_saved_page(self):
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        uid = "12345678-1234-1234-1234-1234567890ab"
        os.makedirs(os.path.join(work, "listings"))
        with open(os.path.join(work, "listings", uid + ".json"), "w") as f:
            json.dump(["not", "a", "listing"], f)
        items = extra_items(dict(DEFAULTS, extra_listings=["https://www.fab.com/listings/" + uid]), None, work, set())
        self.assertEqual([(i["assetId"], i["title"]) for i in items], [(uid, uid)])

    def test_estimated_size_from_earlier_lookups(self):
        from jamfabsync.webui import estimated_size
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        uid = "12345678-1234-1234-1234-1234567890ab"
        item = {"assetId": "aaaa", "customAttributes": [{"ListingIdentifier": uid}],
                "projectVersions": [{"artifactId": "art58", "engineVersions": ["UE_5.8"], "buildVersions": [{}]}]}
        cfg = dict(DEFAULTS, formats=["*"], skip_formats=["uefn"])
        self.assertIsNone(estimated_size(cfg, work, item), "nothing looked up yet")
        os.makedirs(os.path.join(work, "sizes"))
        with open(os.path.join(work, "sizes", "aaaa_art58.json"), "w") as f:
            json.dump({"bytes": 1000, "files": 3}, f)
        self.assertEqual(estimated_size(cfg, work, item), {"bytes": 1000, "complete": False}, "formats not known yet")
        os.makedirs(os.path.join(work, "formats"))
        with open(os.path.join(work, "formats", uid + ".json"), "w") as f:
            json.dump({"formats": [{"assetFormatType": {"code": "fbx"}, "files": [{"uid": "f1", "fileSize": 500}]},
                                   {"assetFormatType": {"code": "uefn"}, "files": [{"uid": "f2", "fileSize": 9}]}]}, f)
        self.assertEqual(estimated_size(cfg, work, item), {"bytes": 1500, "complete": True}, "uefn is skipped")

    def test_errors_in_words(self):
        self.assertEqual(describe(ItemError("no link")), "no link")
        self.assertEqual(describe(ValueError("bad")), "ValueError: bad")


class Install(unittest.TestCase):
    """Putting a downloaded pack into a project: checks first, then the copy, then an update."""

    def setUp(self):
        from jamfabsync import install as ins
        self.ins = ins
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work, True)
        out = os.path.join(self.work, "out")
        self.cfg = dict(DEFAULTS, output_dir=out)
        self.pack = os.path.join(out, "Pet Zoo [aaaaaaaa]", "UE_5.8")
        self.files = {"Content/PetZoo/Cat.uasset": b"cat" * 100, "Content/PetZoo/Maps/Zoo.umap": b"map" * 50}
        for rel, data in self.files.items():
            self.put(os.path.join(self.pack, rel), data)
        self.put(os.path.join(self.pack, "Content", ".DS_Store"), b"junk")
        os.makedirs(os.path.join(out, ".jamfabsync"))
        with open(os.path.join(out, ".jamfabsync", "state.json"), "w") as f:
            json.dump({"assets": {"aaaaaaaa1111": {"title": "Pet Zoo", "engineVersion": "5.8",
                                                   "dir": "Pet Zoo [aaaaaaaa]/UE_5.8"}}}, f)
        self.project = os.path.join(self.work, "MyGame")
        self.put(os.path.join(self.project, "MyGame.uproject"), json.dumps({"EngineAssociation": "5.8"}).encode())
        os.makedirs(os.path.join(self.project, "Content"))

    def put(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def check(self, where=None):
        return self.ins.check_install(self.cfg, "aaaaaaaa1111", where or self.project)

    def counts(self, r):
        return {k: len(r[k]) for k in ("add", "update", "remove", "same")}

    def test_any_folder_of_the_project_will_do(self):
        for where in (self.project, os.path.join(self.project, "MyGame.uproject"), os.path.join(self.project, "Content")):
            r = self.check(where)
            self.assertEqual(r["dest"], os.path.join(self.project, "Content"), where)
        with self.assertRaises(Fatal):
            self.check(self.work)

    def test_a_clean_pack_into_a_matching_project(self):
        r = self.check()
        self.assertEqual((r["errors"], r["warnings"]), ([], []))
        self.assertEqual(self.counts(r), {"add": 2, "update": 0, "remove": 0, "same": 0})
        self.assertEqual(r["folders"], ["Content/PetZoo"])
        self.ins.install(self.cfg, "aaaaaaaa1111", self.project, {"add": 2, "update": 0, "remove": 0})
        with open(os.path.join(self.project, "Content", "PetZoo", "Cat.uasset"), "rb") as f:
            self.assertEqual(f.read(), self.files["Content/PetZoo/Cat.uasset"])
        self.assertFalse(os.path.exists(os.path.join(self.project, "Content", ".DS_Store")), "junk is left out")
        self.assertEqual(self.counts(self.check()), {"add": 0, "update": 0, "remove": 0, "same": 2})
        self.assertEqual(self.ins.installed_in(self.cfg, "aaaaaaaa1111")[0]["engineVersion"], "5.8")
        self.assertEqual(self.ins.installed_in(self.cfg, "aaaaaaaa1111")[0]["folder"],
                         os.path.join(self.project, "Content", "PetZoo"), "the pack's own folder in the project")

    def test_a_newer_pack_into_an_older_project_warns(self):
        with open(os.path.join(self.project, "MyGame.uproject"), "w") as f:
            json.dump({"EngineAssociation": "5.6"}, f)
        r = self.check()
        self.assertTrue(any("newer than this project's 5.6" in w for w in r["warnings"]), r["warnings"])

    def test_a_pack_that_spreads_out_warns(self):
        self.put(os.path.join(self.pack, "Config", "DefaultInput.ini"), b"x")
        self.put(os.path.join(self.pack, "Content", "Other", "Thing.uasset"), b"x")
        self.put(os.path.join(self.pack, "Content", "Loose.uasset"), b"x")
        r = self.check()
        text = " ".join(r["warnings"])
        self.assertIn("Besides Content, the pack holds Config", text)
        self.assertIn("does not keep to one folder in Content", text)
        self.assertIn("Content/Loose.uasset (a file)", text)

    def test_an_update_replaces_and_removes_only_its_own_files(self):
        self.ins.install(self.cfg, "aaaaaaaa1111", self.project, {"add": 2, "update": 0, "remove": 0})
        self.put(os.path.join(self.project, "Content", "PetZoo", "Mine.uasset"), b"the project's own")
        time.sleep(1.1)
        self.put(os.path.join(self.pack, "Content", "PetZoo", "Cat.uasset"), b"a new cat")
        os.remove(os.path.join(self.pack, "Content", "PetZoo", "Maps", "Zoo.umap"))
        r = self.check()
        self.assertEqual((r["update"], r["remove"], r["add"]), (["PetZoo/Cat.uasset"], ["PetZoo/Maps/Zoo.umap"], []))
        with self.assertRaises(Fatal):                  # what was agreed to no longer matches
            self.ins.install(self.cfg, "aaaaaaaa1111", self.project, {"add": 2, "update": 0, "remove": 0})
        self.ins.install(self.cfg, "aaaaaaaa1111", self.project, {"add": 0, "update": 1, "remove": 1})
        content = os.path.join(self.project, "Content", "PetZoo")
        self.assertFalse(os.path.exists(os.path.join(content, "Maps", "Zoo.umap")))
        with open(os.path.join(content, "Mine.uasset"), "rb") as f:
            self.assertEqual(f.read(), b"the project's own", "files the pack did not put there are left alone")

    def test_a_newer_download_flags_the_projects_it_is_installed_in(self):
        path = os.path.join(self.cfg["output_dir"], ".jamfabsync", "state.json")
        state = json.load(open(path))
        state["assets"]["aaaaaaaa1111"]["buildVersion"] = "b1"
        json.dump(state, open(path, "w"))
        self.ins.install(self.cfg, "aaaaaaaa1111", self.project, {"add": 2, "update": 0, "remove": 0})
        rec = state["assets"]["aaaaaaaa1111"]
        self.assertFalse(self.ins.installed_in(self.cfg, "aaaaaaaa1111", rec)[0]["older"])
        state["assets"]["aaaaaaaa1111"]["buildVersion"] = "b2"           # an update was downloaded since
        json.dump(state, open(path, "w"))
        self.assertTrue(self.ins.installed_in(self.cfg, "aaaaaaaa1111", rec)[0]["older"])
        self.assertIn("newer build", " ".join(self.check()["notes"]))

    def test_files_changed_in_the_project_are_flagged(self):
        self.ins.install(self.cfg, "aaaaaaaa1111", self.project, {"add": 2, "update": 0, "remove": 0})
        record = list(
            json.load(open(self.ins.installs_path(self.cfg))).values())[0]
        cat = record["files"]["PetZoo/Cat.uasset"]
        self.assertEqual(cat["sha1"], hashlib.sha1(self.files["Content/PetZoo/Cat.uasset"]).hexdigest())
        self.assertEqual(cat["size"], 300)
        time.sleep(1.1)
        self.put(os.path.join(self.project, "Content", "PetZoo", "Cat.uasset"), b"edited in the editor")
        self.put(os.path.join(self.pack, "Content", "PetZoo", "Maps", "Zoo.umap"), b"a newer map")
        r = self.check()
        self.assertEqual(sorted(r["update"]), ["PetZoo/Cat.uasset", "PetZoo/Maps/Zoo.umap"])
        self.assertEqual(r["modified"], ["PetZoo/Cat.uasset"], "only the file edited in the project")
        text = " ".join(r["warnings"])
        self.assertIn("1 files from the earlier install would be replaced with this version", text)
        self.assertIn("1 files were changed in the project after they were installed", text)

    @unittest.skipUnless(os.name == "nt", "file locks as Windows has them")
    def test_files_in_use_stop_it(self):
        import ctypes
        self.ins.install(self.cfg, "aaaaaaaa1111", self.project, {"add": 2, "update": 0, "remove": 0})
        self.put(os.path.join(self.pack, "Content", "PetZoo", "Cat.uasset"), b"a new cat")
        held = os.path.join(self.project, "Content", "PetZoo", "Cat.uasset")
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = ctypes.c_void_p
        h = k32.CreateFileW(held, 0x80000000, 0, None, 3, 0, None)    # read, shared with nobody, like an editor
        self.addCleanup(k32.CloseHandle, ctypes.c_void_p(h))
        r = self.check()
        self.assertTrue(any("in use by another program" in e for e in r["errors"]), r["errors"])
        with self.assertRaises(Fatal):
            self.ins.install(self.cfg, "aaaaaaaa1111", self.project, {"add": 0, "update": 1, "remove": 0})

    def test_unfinished_downloads_and_complete_projects_are_refused(self):
        os.makedirs(os.path.join(self.cfg["output_dir"], ".jamfabsync", "staging", "aaaaaaaa1111"))
        with self.assertRaises(Fatal):
            self.check()
        os.rmdir(os.path.join(self.cfg["output_dir"], ".jamfabsync", "staging", "aaaaaaaa1111"))
        r = self.ins.check_install(self.cfg, "aaaaaaaa1111", self.project, {"distributionMethod": "COMPLETE_PROJECT"})
        self.assertTrue(r["errors"])


if __name__ == "__main__":
    unittest.main()
