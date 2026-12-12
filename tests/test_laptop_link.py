"""The laptop link at hyde's end: deploy/laptop_link.py (what the laptop's ssh runs), benji.laptop
(Benji asking for something to be opened) and the open_on_computer tool.

Usage: python -m unittest tests.test_laptop_link (opens nothing: the laptop is played here)
"""

import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from benji import laptop, local_task
from benji.tools import asker, opening

spec = importlib.util.spec_from_file_location("hyde_link", Path(__file__).parent.parent / "deploy" / "laptop_link.py")
hyde_link = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hyde_link)


class Pipe:
    """One direction of the ssh connection: lines written at one end, read at the other."""

    def __init__(self):
        r, w = os.pipe()
        self.reader, self.writer = os.fdopen(r, "r"), os.fdopen(w, "w")


class Link(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.to_laptop, self.from_laptop = Pipe(), Pipe()
        self.listener = hyde_link.Listener("nates-laptop", out=self.to_laptop.writer,
                                           inp=self.from_laptop.reader, data=self.data)
        self.thread = threading.Thread(target=self.listener.run, daemon=True)

    def tearDown(self):
        self.from_laptop.writer.close()  # the laptop hangs up
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(list((self.data / "links").iterdir()), [])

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
                except ValueError:  # hung up meanwhile (tearDown)
                    return
        self.seen = []
        threading.Thread(target=run, daemon=True).start()

    def test_never_set_up(self):
        with self.assertRaises(laptop.NotConnected) as caught:
            laptop.send({"kind": "url", "url": "https://x.com"}, data=self.data / "nothing")
        self.assertEqual(str(caught.exception), "never")
        self.from_laptop.writer.close()
        self.thread.start()  # (for tearDown)

    def test_opened_and_refused(self):
        self.laptop(lambda r: {"ok": True} if r["kind"] == "url" else {"ok": False, "error": "no"})
        self.thread.start()
        for _ in range(50):
            if laptop.links(self.data):
                break
            time.sleep(0.05)
        [link] = laptop.links(self.data)
        self.assertEqual((link["computer"], link["pid"]), ("nates-laptop", os.getpid()))
        self.assertEqual(laptop.send({"kind": "url", "url": "https://x.com"}, data=self.data), (True, ""))
        self.assertEqual(laptop.send({"kind": "file", "path": "/x"}, data=self.data), (False, "no"))
        self.assertEqual([r["kind"] for r in self.seen], ["url", "file"])
        self.assertNotIn("expires", self.seen[0])
        self.assertEqual(list((self.data / "queue").iterdir()), [])
        self.assertEqual(list((self.data / "results").iterdir()), [])

    def test_battery(self):
        self.laptop(lambda r: {"ok": True, "battery": {"percent": 61, "plugged": False,
                                                        "secs_left": 5400, "extra": "dropped"}})
        self.thread.start()
        for _ in range(50):
            if laptop.links(self.data):
                break
            time.sleep(0.05)
        self.assertEqual(laptop.battery(data=self.data),
                         {"percent": 61, "plugged": False, "secs_left": 5400})

    def test_battery_from_an_old_link(self):
        self.laptop(lambda r: {"ok": False, "error": "don't know how to open a 'battery'"})
        self.thread.start()
        for _ in range(50):
            if laptop.links(self.data):
                break
            time.sleep(0.05)
        self.assertEqual(laptop.battery(data=self.data), "don't know how to open a 'battery'")

    def test_no_answer(self):
        self.laptop(lambda r: time.sleep(1) or {"ok": True})
        self.thread.start()
        time.sleep(0.2)
        self.assertEqual(laptop.send({"kind": "url", "url": "https://x.com"}, wait=0.3, data=self.data), (None, ""))

    def test_old_requests_are_dropped(self):
        self.laptop(lambda r: {"ok": True})
        (self.data / "queue" / "old.json").write_text(json.dumps(
            {"id": "old", "kind": "url", "url": "https://x.com", "expires": time.time() - 1}))
        self.thread.start()
        for _ in range(50):
            if (self.data / "results" / "old.json").exists():
                break
            time.sleep(0.05)
        self.assertFalse(json.loads((self.data / "results" / "old.json").read_text())["ok"])
        self.assertEqual(self.seen, [])

    def test_a_dead_link_doesnt_count(self):
        self.from_laptop.writer.close()
        self.thread.start()
        (self.data / "links").mkdir(exist_ok=True)
        (self.data / "links" / "x-1.json").write_text(json.dumps(
            {"pid": os.getpid(), "computer": "x", "since": 1, "updated": time.time() - 600}))
        self.thread.join(5)
        self.assertEqual(laptop.links(self.data), [])
        with self.assertRaises(laptop.NotConnected) as caught:
            laptop.send({"kind": "url", "url": "https://x.com"}, data=self.data)
        self.assertEqual(str(caught.exception), "set up")
        (self.data / "links" / "x-1.json").unlink()


class Files(unittest.TestCase):
    def test_onedrive_files_say_where_they_are_there(self):
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp) / "OneDrive"
            (top / "353" / "PCB LAB").mkdir(parents=True)
            doc = top / "353" / "PCB LAB" / "Report.docx"
            doc.write_bytes(b"x")
            with mock.patch.object(laptop, "ONEDRIVE", top):
                self.assertEqual(laptop.file_request(doc)["onedrive"], "353/PCB LAB/Report.docx")
                self.assertNotIn("onedrive", laptop.file_request(Path(tmp) / "other.pdf"))


class Tool(unittest.TestCase):
    """open_on_computer, with the laptop and the windows faked."""

    def setUp(self):
        token = asker.set("voice")
        self.addCleanup(asker.reset, token)
        self.send = mock.patch.object(laptop, "send", return_value=(True, "")).start()
        self.addCleanup(mock.patch.stopall)
        self.entry = {"name": "PCB lab 6", "session_id": "dddd-4", "folder": "/home/nate"}
        mock.patch.object(local_task, "find", return_value=self.entry).start()

    def test_a_link(self):
        said = opening.open_on_computer("url", "https://onq.queensu.ca/d2l/home", "laptop")
        self.assertEqual(said, "Opened onq.queensu.ca on the laptop.")
        self.assertEqual(self.send.call_args.args[0], {"kind": "url", "url": "https://onq.queensu.ca/d2l/home"})
        self.assertIn("Only web links", opening.open_on_computer("url", "file:///etc/passwd", "laptop"))

    def test_a_file(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as tmp:
            doc = Path(tmp) / "Lab 6.docx"
            doc.write_bytes(b"x")
            self.assertEqual(opening.open_on_computer("file", str(doc), "laptop"), "Opened Lab 6.docx on the laptop.")
            self.assertEqual(self.send.call_args.args[0]["path"], str(doc.resolve()))
            self.assertIn("no file", opening.open_on_computer("file", str(doc) + ".nope", "laptop"))
        self.assertIn("home folder", opening.open_on_computer("file", "/etc/hostname", "laptop"))
        self.assertIn("full path", opening.open_on_computer("file", "Lab 6.docx", "laptop"))

    def test_a_running_task_is_attached(self):
        with mock.patch.object(local_task, "window", return_value={"detached_tmux": "benji-9", "tmux_socket": "benji"}):
            said = opening.open_on_computer("local_task", "lab 6", "laptop")
        self.assertEqual(said, 'Opened "PCB lab 6" on the laptop.')
        self.assertEqual(self.send.call_args.args[0], {"kind": "terminal", "title": "Local task: PCB lab 6",
                                                       "command": "tmux -L benji attach-session -t =benji-9"})

    def test_a_finished_task_is_reopened_there(self):
        with mock.patch.object(local_task, "window", return_value=None), \
                mock.patch.object(local_task, "is_running", return_value=False):
            opening.open_on_computer("local_task", "", "laptop")
        command = self.send.call_args.args[0]["command"]
        self.assertEqual(command, f"cd /home/nate && exec {local_task.WINDOW} -r dddd-4")

    def test_an_old_window_still_working_stays(self):
        with mock.patch.object(local_task, "window", return_value={"busy": True}), \
                mock.patch.object(local_task, "stop") as stop:
            said = opening.open_on_computer("local_task", "", "laptop")
        stop.assert_not_called()
        self.send.assert_not_called()
        self.assertIn("once it's done", said)

    def test_laptop_not_there(self):
        self.send.side_effect = laptop.NotConnected("set up")
        self.assertIn("isn't connected", opening.open_on_computer("url", "https://x.com", "laptop"))
        self.send.side_effect = laptop.NotConnected("never")
        self.assertIn("benji --update", opening.open_on_computer("url", "https://x.com", "laptop"))
        self.send.side_effect = None
        self.send.return_value = (False, ".exe files aren't opened")
        self.assertIn("couldn't open", opening.open_on_computer("url", "https://x.com", "laptop"))

    def test_on_hyde(self):
        with mock.patch.object(local_task, "graphical_env", return_value={"DISPLAY": ":0"}), \
                mock.patch.object(opening.shutil, "which", return_value="/usr/bin/xdg-open"), \
                mock.patch.object(opening.subprocess, "Popen") as popen:
            self.assertEqual(opening.open_on_computer("url", "https://x.com/a", "hyde"), "Opened x.com on hyde.")
        self.assertEqual(popen.call_args.args[0][-2:], ["xdg-open", "https://x.com/a"])
        self.send.assert_not_called()

    def test_only_the_owner(self):
        token = asker.set("claude")
        self.addCleanup(asker.reset, token)
        self.assertIn("Only the owner", opening.open_on_computer("url", "https://x.com", "laptop"))
        self.send.assert_not_called()


class Batteries(unittest.TestCase):
    """laptop_battery (the Windows laptop, through the link) and hyde's own in system_status."""

    def test_laptop_battery(self):
        from benji.tools import system
        reading = {"percent": 61, "plugged": False, "secs_left": 5400}
        with mock.patch.object(laptop, "battery", return_value=reading):
            self.assertEqual(system.laptop_battery(), "61%, on battery, about 1 h 30 min left (read just now)")
        with mock.patch.object(laptop, "battery", return_value={"percent": 100, "plugged": True, "secs_left": None}):
            self.assertEqual(system.laptop_battery(), "100%, plugged in (read just now)")
        with mock.patch.object(laptop, "battery", return_value="don't know how to open a 'battery'"):
            self.assertIn("benji --update", system.laptop_battery())
        with mock.patch.object(laptop, "battery", side_effect=laptop.NotConnected("set up")):
            self.assertIn("isn't connected", system.laptop_battery())
        with mock.patch.object(laptop, "battery", return_value=None):
            self.assertIn("didn't answer", system.laptop_battery())

    def test_hydes_battery(self):
        from types import SimpleNamespace
        from benji.tools import system
        with mock.patch.object(system.psutil, "sensors_battery",
                               return_value=SimpleNamespace(percent=43.2, secsleft=3078, power_plugged=False)):
            self.assertEqual(system.battery(), "43%, on battery, about 51 min left")
        with mock.patch.object(system.psutil, "sensors_battery",
                               return_value=SimpleNamespace(percent=80, secsleft=-2, power_plugged=True)):
            self.assertEqual(system.battery(), "80%, plugged in")
        with mock.patch.object(system.psutil, "sensors_battery", return_value=None):
            self.assertEqual(system.battery(), "unavailable")


class MacVM(unittest.TestCase):
    """Opening the Mac's screen starts the VM first if it's off."""

    def setUp(self):
        token = asker.set("voice")
        self.addCleanup(asker.reset, token)
        mock.patch.object(laptop, "send", return_value=(True, "")).start()
        self.addCleanup(mock.patch.stopall)

    def systemctl(self, state):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return mock.Mock(stdout=state + "\n", returncode=0)
        mock.patch.object(opening.subprocess, "run", side_effect=run).start()
        return calls

    def test_running(self):
        calls = self.systemctl("active")
        self.assertEqual(opening.open_on_computer("mac_screen", "", "laptop"),
                         "Opened the Mac's screen on the laptop.")
        self.assertEqual(len(calls), 1)

    def test_off(self):
        calls = self.systemctl("inactive")
        said = opening.open_on_computer("mac_screen", "", "laptop")
        self.assertIn("Opened the Mac's screen on the laptop.", said)
        self.assertIn("starting now", said)
        self.assertEqual(calls[1], ["systemctl", "--user", "start", "--no-block", "macos-vm"])


class StaleRefusals(unittest.TestCase):
    """Once Benji has new tools, its own earlier "I can't" (which Claude copies) is left out of
    a new conversation's history, and the rest from before then is marked."""

    def test_new_tools(self):
        from benji import learn, llm, tools
        with tempfile.TemporaryDirectory() as tmp:
            names = Path(tmp) / "tool-names.json"
            names.write_text(json.dumps({"names": sorted(set(tools.REGISTRY) - {"open_on_computer"}),
                                         "changed": 0, "added": []}))
            old = time.time() - 600
            said = [{"channel": "voice", "heard": "open my lab on my laptop", "time": old,
                     "reply": "I can't open files on your computer from here, sir."},
                    {"channel": "voice", "heard": "eyesight", "time": old, "reply": "Eyesight mode on."}]
            with mock.patch.object(llm, "TOOL_NAMES", names), mock.patch.object(llm, "_tools_seen", None), \
                    mock.patch.object(llm, "_when", lambda r: r["time"]), \
                    mock.patch.object(learn, "exchanges_since", return_value=said), \
                    mock.patch.object(llm.anthropic, "Anthropic"):
                history = llm.Brain("voice")._history
                self.assertEqual(json.loads(names.read_text())["added"], ["open_on_computer"])
        [[heard, note, reply]] = history
        self.assertEqual(heard["content"], "eyesight")
        self.assertIn("from before you had open_on_computer", note["content"])


if __name__ == "__main__":
    unittest.main()
