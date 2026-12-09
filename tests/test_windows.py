"""benji.tools.windows: the Benji windows open on hyde, from their presence files."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from benji.tools import windows


class WindowStatus(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.presence = root / "benji-windows"
        self.presence.mkdir()
        for name, value in (("DIRS", (self.presence,)), ("PROJECTS", root / "projects")):
            p = mock.patch.object(windows, name, value)
            p.start()
            self.addCleanup(p.stop)
        transcript = root / "projects" / "-home-nate" / "s1.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("".join(json.dumps(r) + "\n" for r in [
            {"type": "ai-title", "aiTitle": "Fix the alarm"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed it, sir."}]}}]))

    def write(self, pid, **state):
        record = {"pid": pid, "busy": False, "session": "s1", "cwd": "/home/nate", "updated": time.time(),
                  "title": None, "waiting": False, "turn_started": None, "turn_ended": None, "threads": 0,
                  "local_task": None, "detached_tmux": "benji-1", **state}
        (self.presence / f"{pid}.json").write_text(json.dumps(record))

    def test_idle_window_with_its_title_and_last_message(self):
        self.write(os.getpid(), turn_ended=time.time() - 300)
        said = windows.window_status("")
        self.assertIn("- Fix the alarm (idle, finished 5 min ago; tmux benji-1)", said)
        self.assertIn("Last message: Fixed it, sir.", said)

    def test_working_and_waiting(self):
        self.write(os.getpid(), busy=True, turn_started=time.time() - 120, title="Power page")
        self.assertIn("Power page (working, for 2 min", windows.window_status("power"))
        self.write(os.getpid(), busy=True, waiting=True, title="Power page")
        self.assertIn("waiting for the owner", windows.window_status(""))

    def test_closed_windows_are_left_out(self):
        self.write(2 ** 22 + 12345)  # no such process
        self.assertEqual(windows.window_status(""), "No Benji windows are open on hyde.")

    def test_no_match(self):
        self.write(os.getpid())
        self.assertIn("No open Benji window matches", windows.window_status("calendar"))
