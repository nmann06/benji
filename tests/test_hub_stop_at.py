"""benji/hub/stop_at.py: the global stop-at, on temp files only (never the real
~/.claude/benji-window.json), with ssh replaced by running stopat_sync.py locally."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from benji.hub import server, stop_at
from benji.panel.server import Fail

TOKEN = "test-token-123"
H = 3600


def row(account, five, weekly, signed=False, five_resets=None, weekly_resets=None, label=None):
    now = time.time()
    return {"account": account, "label": label or account.capitalize(), "signed_in": signed, "read_at": int(now),
            "five_hour": five, "five_hour_resets": five_resets if five_resets is not None else now + 2 * H,
            "weekly": weekly, "weekly_resets": weekly_resets if weekly_resets is not None else now + 50 * H}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.settings = self.dir / "benji-window.json"
        self.pulls = self.dir / "pulls.json"
        self.store = self.dir / "sync.json"
        for name, value in (("WINDOW_SETTINGS", self.settings), ("PULLS", self.pulls), ("SYNC_STORE", self.store)):
            p = mock.patch.object(stop_at, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def write(self, data):
        self.settings.write_text(json.dumps(data))

    def read(self):
        return json.loads(self.settings.read_text())


class ChangeTests(Base):
    def test_same_format_as_the_window(self):
        self.write({"keep_going": True, "stop_at": {"five_hour": 100}, "auto_switch": True})
        value = stop_at.change({"seven_day": 90, "once": 80})
        saved = self.read()
        self.assertEqual(saved["keep_going"], True)  # the rest of the file is kept
        self.assertEqual(saved["auto_switch"], True)
        self.assertEqual(saved["stop_at"], {"five_hour": 100, "seven_day": 90, "once": {"percent": 80, "until": None}})
        self.assertEqual(value, saved["stop_at"])
        stopat, _, _ = stop_at.wrapper()
        stop = stopat.StopAt(saved["stop_at"])  # and the window reads it back the same
        self.assertEqual(stop.threshold("five_hour"), 80)
        self.assertEqual(stop.threshold("seven_day"), 90)

    def test_off_default_and_clear(self):
        self.write({"stop_at": {"five_hour": 80, "once": {"percent": 100, "until": None}}})
        stop_at.change({"five_hour": None, "seven_day": "default"})
        self.assertEqual(self.read()["stop_at"], {"five_hour": False, "once": {"percent": 100, "until": None}})
        stop_at.change({"once": None})
        self.assertEqual(self.read()["stop_at"], {"five_hour": False})
        stop_at.change({"clear": True})
        self.assertIsNone(self.read()["stop_at"])  # all defaults, as the window saves it

    def test_keeps_the_usage_plan(self):
        now = time.time()
        plan = {"start": now - H, "steps": [{"use": 100, "until": now + H}, {"use": 0, "until": None}]}
        self.write({"stop_at": {"plan": plan}})
        stop_at.change({"five_hour": 90})
        self.assertEqual(self.read()["stop_at"]["plan"]["steps"][0]["use"], 100)

    def test_bad_bodies(self):
        self.write({})
        for body in ({}, {"five_hour": 0}, {"five_hour": 101}, {"seven_day": "lots"}, {"five_hour": True},
                     {"colour": "red"}):
            with self.assertRaises(Fail, msg=body):
                stop_at.change(body)
        self.assertFalse(self.settings.exists() and self.read())


class ViewTests(Base):
    def test_view_and_stopped(self):
        self.write({"stop_at": {"five_hour": 90}, "auto_switch": True})
        v = stop_at.view(plans_rows=[row("nate", 95, 10, signed=True), row("mom", 20, 99)])
        self.assertEqual((v["five_hour"], v["seven_day"]), (90, 100))
        self.assertEqual(v["now"], {"five_hour": 90, "seven_day": 100})
        self.assertTrue(v["auto_switch"])
        self.assertEqual(v["accounts"][0]["stopped"]["kind"], "five_hour")
        self.assertEqual(v["accounts"][0]["stopped"]["limit"], 90)
        self.assertIsNone(v["accounts"][1]["stopped"])
        self.assertTrue(v["held"])
        self.assertEqual([d["name"] for d in v["devices"]], ["hyde", "laptop", "quattro"])

    def test_window_reset_since_the_reading_counts_as_zero(self):
        self.write({"stop_at": {"five_hour": 90}})
        v = stop_at.view(plans_rows=[row("nate", 99, 10, signed=True, five_resets=time.time() - 60)])
        self.assertIsNone(v["accounts"][0]["stopped"])
        self.assertFalse(v["held"])

    def test_once_and_plan_shown(self):
        now = time.time()
        plan = {"start": now - H, "steps": [{"use": 100, "until": now + H}, {"use": 0, "until": None}]}
        self.write({"stop_at": {"once": {"percent": 100, "until": None}, "plan": plan}})
        v = stop_at.view(plans_rows=[row("nate", 10, 10, signed=True)])
        self.assertEqual(v["once"], {"percent": 100, "until": None})
        self.assertEqual(v["plan"]["use"], 100)
        self.assertEqual(v["plan"]["then"], 0)
        self.assertEqual(v["now"]["five_hour"], 100)  # the plan decides while it lasts

    def test_a_plan_allowing_none_stops_at_zero(self):
        now = time.time()
        self.write({"stop_at": {"plan": {"start": now - H, "steps": [{"use": 0, "until": None}]}}})
        v = stop_at.view(plans_rows=[row("nate", 0, 0, signed=True)])
        self.assertEqual(v["accounts"][0]["stopped"]["limit"], 0)

    def test_devices_from_pulls_and_pushes(self):
        self.write({"stop_at": {"five_hour": 90}})
        self.pulls.write_text(json.dumps({"nates-laptop": {"at": 100, "stop_at": {"five_hour": 90}}}))
        self.store.write_text(json.dumps({"quattro": {"stop_at": {"five_hour": 80}, "ok": True, "at": 50}}))
        d = {x["name"]: x for x in stop_at.view(plans_rows=[])["devices"]}
        self.assertEqual(d["laptop"]["state"], "synced")
        self.assertEqual(d["quattro"]["state"], "waiting")  # it has an older value


def local_ssh(home):
    """subprocess.run for stop_at, with `ssh HOST CMD` run here as CMD under HOME=home."""
    real = subprocess.run

    def run(argv, **kw):
        assert argv[0] == "ssh"
        command = argv[-1].split()
        assert command[:3] == ["python3", "-I", "-"]
        env = {**os.environ, "HOME": str(home)}
        return real([sys.executable, "-I", "-", *command[3:]], env=env, **kw)
    return run


class PushTests(Base):
    def setUp(self):
        super().setUp()
        self.quattro = self.dir / "quattro"
        (self.quattro / ".claude").mkdir(parents=True)

    def quattro_settings(self):
        return json.loads((self.quattro / ".claude" / "benji-window.json").read_text())

    def test_push_reaches_quattro_and_keeps_its_other_settings(self):
        (self.quattro / ".claude" / "benji-window.json").write_text(json.dumps({"colour": "green"}))
        self.write({"stop_at": {"five_hour": 85}})
        with mock.patch.object(stop_at.subprocess, "run", local_ssh(self.quattro)):
            result = stop_at.push_due()
        self.assertTrue(result["quattro"]["ok"])
        self.assertEqual(self.quattro_settings(), {"colour": "green", "stop_at": {"five_hour": 85}})
        self.assertFalse(stop_at.due("quattro", {"five_hour": 85}))
        with mock.patch.object(stop_at.subprocess, "run", local_ssh(self.quattro)):
            self.assertEqual(stop_at.push_due(), {})  # nothing to send till it changes

    def test_never_overwrites_a_change_quattro_hasnt_sent(self):
        (self.quattro / ".claude" / "benji-window.json").write_text(
            json.dumps({"stop_at": {"five_hour": 70}, "stop_at_unsynced": True}))
        self.write({"stop_at": {"five_hour": 85}})
        with mock.patch.object(stop_at.subprocess, "run", local_ssh(self.quattro)):
            result = stop_at.push_due()
        self.assertFalse(result["quattro"]["ok"])
        self.assertIn("hasn't sent", result["quattro"]["why"])
        self.assertEqual(self.quattro_settings()["stop_at"], {"five_hour": 70})

    def test_asleep_is_tried_again_later(self):
        self.write({"stop_at": {"five_hour": 85}})
        asleep = mock.Mock(return_value=subprocess.CompletedProcess([], 255, "", "ssh: connect timed out"))
        with mock.patch.object(stop_at.subprocess, "run", asleep):
            result = stop_at.push_due()
        self.assertFalse(result["quattro"]["ok"])
        self.assertIn("isn't answering", result["quattro"]["why"])
        self.assertFalse(stop_at.due("quattro", {"five_hour": 85}))  # not straight away
        self.assertTrue(stop_at.due("quattro", {"five_hour": 85}, now=time.time() + stop_at.RETRY + 1))
        self.assertTrue(stop_at.due("quattro", {"five_hour": 60}))  # a new value goes at once


class FakeService:
    def __init__(self, auto=False, command=None):
        self.runners = {"hyde": SimpleNamespace(command=command)}
        self.auto = auto
        self.switched = []

    def auto_switch(self):
        return self.auto

    async def switch_account(self, name):
        self.switched.append(name)


class GateTests(Base):
    def setUp(self):
        super().setUp()
        _, _, self.accounts = stop_at.wrapper()
        self.spent = {}
        for name, fn in (("saved", lambda n: {"credentials": {}}),
                         ("spent_until", lambda n: self.spent.get(n, 0)),
                         ("mark_spent", lambda n, until: self.spent.__setitem__(n, until))):
            p = mock.patch.object(self.accounts, name, fn)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(stop_at, "account_on", lambda device: "nate")
        p.start()
        self.addCleanup(p.stop)

    def gate(self, service, rows):
        conv = SimpleNamespace(device="hyde")
        return asyncio.run(stop_at.gate(service, conv, plans_rows=rows))

    def test_under_the_stop_at_goes_ahead(self):
        self.write({"stop_at": {"five_hour": 90}})
        self.assertIsNone(self.gate(FakeService(), [row("nate", 50, 10, signed=True)]))

    def test_past_it_holds_the_turn(self):
        from benji.hub import chat
        self.write({"stop_at": {"five_hour": 90}})
        with self.assertRaises(chat.ChatError) as e:
            self.gate(FakeService(), [row("nate", 92, 10, signed=True), row("mom", 0, 0)])
        self.assertEqual(e.exception.status, 409)
        self.assertIn("90% stop-at", str(e.exception))

    def test_switch_moves_to_the_other_plan(self):
        self.write({"stop_at": {"five_hour": 90}})
        service = FakeService(auto=True)
        note = self.gate(service, [row("nate", 92, 10, signed=True), row("mom", 5, 5)])
        self.assertEqual(service.switched, ["mom"])
        self.assertIn("switched hyde to Mom", note)
        self.assertGreater(self.spent["nate"], time.time())  # no ping-pong back

    def test_switch_not_to_a_plan_past_it_too(self):
        from benji.hub import chat
        self.write({"stop_at": {"seven_day": 90}})
        service = FakeService(auto=True)
        with self.assertRaises(chat.ChatError):
            self.gate(service, [row("nate", 0, 95, signed=True), row("mom", 0, 96)])
        self.assertEqual(service.switched, [])

    def test_switch_not_to_a_spent_plan(self):
        from benji.hub import chat
        self.write({"stop_at": {"five_hour": 90}})
        self.spent["mom"] = time.time() + H
        service = FakeService(auto=True)
        with self.assertRaises(chat.ChatError):
            self.gate(service, [row("nate", 92, 10, signed=True), row("mom", 0, 0)])
        self.assertEqual(service.switched, [])

    def test_fake_claude_code_isnt_gated(self):
        self.write({"stop_at": {"five_hour": 90}})
        self.assertIsNone(self.gate(FakeService(command=["fake"]), [row("nate", 99, 99, signed=True)]))


class RouteTests(Base):
    def test_get_and_put(self):
        self.write({"keep_going": True})

        async def go():
            with mock.patch("benji.hub.plans.current", lambda *a, **k: [row("nate", 50, 20, signed=True)]):
                c = TestClient(TestServer(server.create_app(TOKEN, poll=False)))
                await c.start_server()
                try:
                    auth = {"Authorization": f"Bearer {TOKEN}"}
                    r = await c.get("/api/v2/stop-at", headers=auth)
                    self.assertEqual(r.status, 200)
                    got = await r.json()
                    self.assertEqual((got["five_hour"], got["seven_day"]), (95, 100))
                    r = await c.put("/api/v2/stop-at", headers=auth, json={"five_hour": 40})
                    self.assertEqual(r.status, 200)
                    got = await r.json()
                    self.assertEqual(got["five_hour"], 40)
                    self.assertTrue(got["held"])
                    r = await c.put("/api/v2/stop-at", headers=auth, json={"five_hour": 400})
                    self.assertEqual(r.status, 400)
                    self.assertIn("error", await r.json())
                    r = await c.get("/api/v2/stop-at")
                    self.assertEqual(r.status, 401)
                finally:
                    await c.close()
        asyncio.run(go())
        self.assertEqual(self.read(), {"keep_going": True, "stop_at": {"five_hour": 40}})


if __name__ == "__main__":
    unittest.main()
