"""The laptop link's app_update at hyde's end: benji.laptop.app_update (the request, the answer,
an old link that doesn't know it) and deploy/laptop_link.py passing the laptop's report back.

Usage: python -m unittest tests.test_laptop_app_update (installs nothing: the laptop is played here)
"""

import hashlib
import importlib.util
import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from benji import laptop

spec = importlib.util.spec_from_file_location("hyde_link", Path(__file__).parent.parent / "deploy" / "laptop_link.py")
hyde_link = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hyde_link)


class Pipe:
    def __init__(self):
        r, w = os.pipe()
        self.reader, self.writer = os.fdopen(r, "r"), os.fdopen(w, "w")


class AppUpdate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.data = root / "link"
        self.onedrive = root / "OneDrive"
        (self.onedrive / "Benji").mkdir(parents=True)
        self.setup_exe = self.onedrive / "Benji" / "Benji-setup.exe"
        self.setup_exe.write_bytes(b"MZ installer bytes")
        patcher = mock.patch.object(laptop, "ONEDRIVE", self.onedrive)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.to_laptop, self.from_laptop = Pipe(), Pipe()
        self.listener = hyde_link.Listener("nates-laptop", out=self.to_laptop.writer,
                                           inp=self.from_laptop.reader, data=self.data)
        self.thread = threading.Thread(target=self.listener.run, daemon=True)

    def tearDown(self):
        self.from_laptop.writer.close()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def laptop(self, answer):
        """Play the laptop: answer each request (not pings) with answer(request)."""
        def run():
            for line in self.to_laptop.reader:
                request = json.loads(line)
                if request.get("kind") == "ping":
                    continue
                self.seen.append(request)
                try:
                    self.from_laptop.writer.write(json.dumps({"id": request["id"], **answer(request)}) + "\n")
                    self.from_laptop.writer.flush()
                except ValueError:
                    return
        self.seen = []
        threading.Thread(target=run, daemon=True).start()
        self.thread.start()
        for _ in range(50):
            if laptop.links(self.data):
                break
            time.sleep(0.05)

    def test_the_request(self):
        request = laptop.app_update_request(self.setup_exe, sync_wait=120)
        self.assertEqual(request, {"kind": "app_update", "onedrive": "Benji/Benji-setup.exe",
                                   "name": "Benji-setup.exe", "size": 18, "sync_wait": 120,
                                   "sha256": hashlib.sha256(b"MZ installer bytes").hexdigest()})
        self.assertEqual(laptop.app_update_request()["onedrive"], "Benji/Benji-setup.exe")  # the default
        outside = Path(self.tmp.name) / "Benji-setup.exe"
        outside.write_bytes(b"x")
        with self.assertRaises(ValueError):  # the laptop could only get it through OneDrive
            laptop.app_update_request(outside)
        self.from_laptop.writer.close()
        self.thread.start()

    def test_updated(self):
        report = {"installed": r"C:\Users\n\AppData\Local\Programs\Benji", "started": True,
                  "was_running": True, "seconds": 41.26, "waited": 30, "extra": "dropped"}
        self.laptop(lambda r: {"ok": True, "update": report})
        result = laptop.app_update(self.setup_exe, data=self.data)
        self.assertEqual(result, {"ok": True, "error": "", "outdated": False, "update": {
            "installed": report["installed"], "started": True, "was_running": True,
            "seconds": 41.3, "waited": 30.0}})
        [sent] = self.seen
        self.assertEqual((sent["kind"], sent["onedrive"]), ("app_update", "Benji/Benji-setup.exe"))
        self.assertNotIn("expires", sent)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(laptop._print_app_update(result), 0)
        self.assertIn("updated on the laptop", out.getvalue())
        self.assertIn("30 s of it waiting for OneDrive", out.getvalue())

    def test_bad_report_fields_are_dropped(self):
        self.laptop(lambda r: {"ok": True, "update": {"installed": 5, "started": "yes",
                                                      "seconds": -1, "waited": True}})
        self.assertEqual(laptop.app_update(self.setup_exe, data=self.data)["update"],
                         {"installed": None, "started": None, "was_running": None,
                          "seconds": None, "waited": None})

    def test_failed(self):
        self.laptop(lambda r: {"ok": False, "error": "the installer failed (exit code 2)"})
        result = laptop.app_update(self.setup_exe, data=self.data)
        self.assertEqual((result["ok"], result["outdated"]), (False, False))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(laptop._print_app_update(result), 1)
        self.assertIn("exit code 2", out.getvalue())

    def test_an_old_link_is_out_of_date(self):
        self.laptop(lambda r: {"ok": False, "error": "don't know how to open a 'app_update'"})
        result = laptop.app_update(self.setup_exe, data=self.data)
        self.assertTrue(result["outdated"])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(laptop._print_app_update(result), 3)
        self.assertIn("benji --update", out.getvalue())

    def test_no_answer_in_time(self):
        self.laptop(lambda r: time.sleep(1) or {"ok": True})
        result = laptop.app_update(self.setup_exe, wait=0.3, data=self.data)
        self.assertIsNone(result["ok"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(laptop._print_app_update(result), 4)

    def test_not_connected(self):
        with self.assertRaises(laptop.NotConnected):
            laptop.app_update(self.setup_exe, data=self.data / "nothing")
        with mock.patch.object(laptop, "DATA", self.data / "nothing"), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(laptop.main(["app_update", str(self.setup_exe)]), 2)
        self.assertIn("isn't connected", out.getvalue())
        self.from_laptop.writer.close()
        self.thread.start()


if __name__ == "__main__":
    unittest.main()
