#!/usr/bin/python3
"""Small, standalone tests of single pieces of JamFabSync. No real network.

    py -m unittest              (runs these and the end-to-end test in test_offline.py)
"""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import warnings
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from jfs import bps
from jfs.core import Fatal, HttpError, ItemError, describe, lp, safe_rel
from jfs.download import read_manifest
from jfs.fab import choose_version, extra_items, file_name, format_files
from jfs.net import LAUNCHER_USER_AGENT, Net, user_agent
from jfs.settings import DEFAULTS, defaults_text, load_settings, read_settings_file, settings_text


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

    def test_errors_in_words(self):
        self.assertEqual(describe(ItemError("no link")), "no link")
        self.assertEqual(describe(ValueError("bad")), "ValueError: bad")


if __name__ == "__main__":
    unittest.main()
