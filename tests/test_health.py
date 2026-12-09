"""The Health page's scan (benji.health): results, the #benji posts, and its panel routes.

Usage: python -m unittest tests.test_health (no network: systemctl, tailscale, the integration
tests, the machine checks and Discord are all faked; results go in a temporary folder)
"""

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from benji import config, extras, health, integrations, notify
from tests.test_panel import FAKE_SECRET, Panel

FAKE_INTEGRATIONS = [{"id": "trello", "name": "Trello", "configured": lambda v: True},
                     {"id": "onedrive", "name": "OneDrive", "configured": lambda v: False}]
TAILSCALE = {"BackendState": "Running",
             "Peer": {"a": {"HostName": "laptop", "Online": True},
                      "b": {"HostName": "phone", "Online": False},
                      "c": {"HostName": "funnel-ingress-node", "Online": True}}}


class Run:
    """A fake health._run: answers systemctl and tailscale."""

    def __init__(self):
        self.units = {u[0]: ("enabled", "active") for u in health.UNITS}

    def __call__(self, cmd, timeout=10):
        if cmd[0] == "systemctl":
            unit = cmd[-1]
            enabled, active = self.units.get(unit, ("not-found", "inactive"))
            if cmd[-2] == "is-enabled":
                return mock.Mock(stdout=enabled + "\n", stderr="", returncode=0 if enabled == "enabled" else 1)
            return mock.Mock(stdout=active + "\n", stderr="", returncode=0 if active == "active" else 3)
        if cmd[0] == "tailscale":
            return mock.Mock(stdout=json.dumps(TAILSCALE), stderr="", returncode=0)
        raise AssertionError(f"unexpected command {cmd}")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.run = Run()
        self.tests = {"trello": {"ok": True, "message": "Connected: 3 open boards."}}
        self.extra = []
        self.posted = []
        for p in (mock.patch.object(health, "RESULTS", self.dir / "health.json"),
                  mock.patch.object(health, "HEARTBEAT", self.dir / "heartbeat.json"),
                  mock.patch.object(health, "_run", self.run),
                  mock.patch.object(health.shutil, "disk_usage", return_value=mock.Mock(free=50e9)),
                  mock.patch.object(integrations, "INTEGRATIONS", FAKE_INTEGRATIONS),
                  mock.patch.object(integrations, "test", lambda id: self.tests[id]),
                  mock.patch.object(integrations, "checks", lambda: [
                      {"id": "gpu", "name": "NVIDIA GPU", "ok": True, "detail": "RTX", "fix": ""},
                      {"id": "service", "name": "Benji service", "ok": True, "detail": "", "fix": ""}]),
                  mock.patch.object(extras, "health_checks", lambda: self.extra),
                  mock.patch.object(notify, "post", self.posted.append),
                  mock.patch.object(config, "DISCORD_TOKEN", "token"),
                  mock.patch.object(config, "ONEDRIVE_FOLDER", self.dir / "OneDrive"),
                  mock.patch.object(config, "VOICE_ENABLED", True)):
            p.start()
            self.addCleanup(p.stop)
        self.write_beat()

    def write_beat(self, age=0, discord=True, voice=True):
        health.HEARTBEAT.write_text(json.dumps({"t": time.time() - age, "pid": 1,
                                                "discord": discord, "voice": voice}))

    def by_id(self, saved):
        return {r["id"]: r for r in saved["results"]}


class Scan(Base):
    def test_onedrive_through_the_synced_folder(self):
        (self.dir / "OneDrive").mkdir()  # not set up, but the onedrive_* tools use this instead
        got = self.by_id(health.scan())
        self.assertEqual(got["int-onedrive"]["status"], "ok")
        self.assertIn("synced folder", got["int-onedrive"]["detail"])

    def test_everything_up(self):
        saved = health.scan()
        got = self.by_id(saved)
        self.assertEqual(health.summary(saved)[0], 0, [r for r in saved["results"] if r["status"] == "down"])
        self.assertEqual(got["benji.service"]["status"], "ok")
        self.assertIn("Scheduled", got["hc-sync.timer"]["detail"])
        self.assertEqual(got["int-trello"]["status"], "ok")
        self.assertEqual(got["int-onedrive"]["status"], "off")
        self.assertNotIn("check-service", got)  # Services already has it
        self.assertEqual((got["device-laptop"]["status"], got["device-laptop"]["online"]), ("info", True))
        self.assertFalse(got["device-phone"]["online"])
        self.assertNotIn("device-funnel-ingress-node", got)
        groups = [r["group"] for r in saved["results"]]
        self.assertEqual(groups, sorted(groups, key=health.GROUPS.index))
        self.assertEqual(health.latest(), saved)

    def test_off_and_missing_units(self):
        self.run.units["soloist.service"] = ("disabled", "inactive")
        del self.run.units["onedrive.service"]
        got = self.by_id(health.scan())
        self.assertEqual(got["soloist.service"]["status"], "off")
        self.assertEqual(got["onedrive.service"]["status"], "off")
        self.assertIn("Not installed", got["onedrive.service"]["detail"])

    def test_failed_unit_and_integration(self):
        self.run.units["benji-panel.service"] = ("enabled", "failed")
        self.tests["trello"] = {"ok": False, "message": "Trello refused the token."}
        got = self.by_id(health.scan())
        self.assertEqual(got["benji-panel.service"]["status"], "down")
        self.assertIn("systemctl --user restart benji-panel.service", got["benji-panel.service"]["fix"])
        self.assertEqual(got["int-trello"]["status"], "down")
        self.assertEqual(got["int-trello"]["detail"], "Trello refused the token.")

    def test_hung_and_broken_checks_are_down(self):
        def slow():
            time.sleep(2)
            return health.result("slow", "Benji", "Slow", "ok", "")

        def broken():
            raise RuntimeError("boom")

        self.extra = [("Slow", slow), ("Broken", broken),
                      ("Two", lambda: [health.result("a", "Benji", "A", "ok", "fine"),
                                       {"id": "b", "name": "B", "status": "ok", "detail": "no group"}])]
        with mock.patch.object(health, "CHECK_SECONDS", 0.3):
            started = time.time()
            got = self.by_id(health.scan())
        self.assertLess(time.time() - started, 1.5)  # the hung one didn't hold the scan up
        self.assertEqual(got["Slow"]["status"], "down")
        self.assertIn("didn't answer", got["Slow"]["detail"])
        self.assertEqual(got["Broken"]["status"], "down")
        self.assertIn("RuntimeError", got["Broken"]["detail"])
        self.assertEqual(got["a"]["status"], "ok")
        self.assertEqual((got["b"]["group"], got["b"]["fix"]), ("Benji", ""))  # filled in

    def test_heartbeat(self):
        got = self.by_id(health.scan())
        self.assertEqual([got[i]["status"] for i in ("heartbeat", "discord-bot", "voice")], ["ok"] * 3)
        self.write_beat(discord=False)
        self.assertEqual(self.by_id(health.scan())["discord-bot"]["status"], "down")
        self.write_beat(age=health.STALE_BEAT + 60)
        got = self.by_id(health.scan())
        self.assertEqual(got["heartbeat"]["status"], "down")
        self.assertNotIn("discord-bot", got)  # what a stale beat says is out of date
        health.HEARTBEAT.unlink()
        self.assertEqual(self.by_id(health.scan())["heartbeat"]["status"], "down")

    def test_discord_and_voice_off(self):
        with mock.patch.object(config, "DISCORD_TOKEN", ""), mock.patch.object(config, "VOICE_ENABLED", False):
            self.write_beat(discord=False, voice=False)
            got = self.by_id(health.scan())
        self.assertEqual((got["discord-bot"]["status"], got["voice"]["status"]), ("off", "off"))


class Alerts(Base):
    def test_down_twice_then_posted_once_then_back(self):
        state = {}
        self.run.units["soloist.service"] = ("enabled", "failed")
        health.check(state, None)
        self.assertEqual(self.posted, [])  # once might be a blip
        health.check(state, None)
        self.assertEqual(len(self.posted), 1)
        self.assertIn("Spotify speaker", self.posted[0])
        self.assertIn("To fix:", self.posted[0])
        health.check(state, None)
        self.assertEqual(len(self.posted), 1)  # not again while it stays down
        self.run.units["soloist.service"] = ("enabled", "active")
        health.check(state, None)
        self.assertEqual(len(self.posted), 2)
        self.assertIn("is back", self.posted[1])
        health.check(state, None)
        self.assertEqual(len(self.posted), 2)
        json.dumps(state)  # the proactive loop saves it as JSON

    def test_a_blip_isnt_posted(self):
        state = {}
        self.run.units["soloist.service"] = ("enabled", "failed")
        health.check(state, None)
        self.run.units["soloist.service"] = ("enabled", "active")
        health.check(state, None)
        self.run.units["soloist.service"] = ("enabled", "failed")
        health.check(state, None)
        self.assertEqual(self.posted, [])

    def test_off_units_never_alert(self):
        state = {}
        self.run.units["soloist.service"] = ("disabled", "inactive")
        self.tests["trello"] = {"ok": True, "message": "fine"}
        for _ in range(3):
            health.check(state, None)
        self.assertEqual(self.posted, [])
        self.assertNotIn("soloist.service", state["health"])

    def test_switched_off_while_down_is_forgotten(self):
        state = {}
        self.run.units["soloist.service"] = ("enabled", "failed")
        health.check(state, None)
        health.check(state, None)
        self.run.units["soloist.service"] = ("disabled", "inactive")
        health.check(state, None)
        self.assertNotIn("soloist.service", state["health"])
        self.assertEqual(len(self.posted), 1)  # no "back" for switching it off


class Watch(Base):
    """The panel watching Benji itself (health.watch)."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(health, "WATCH_STATE", self.dir / "health-watch.json")
        p.start()
        self.addCleanup(p.stop)
        self.sent = []

    def watch(self):
        return health.watch(send=self.sent.append)

    def test_benji_down_twice_then_once_then_back(self):
        self.run.units["benji.service"] = ("enabled", "failed")
        self.write_beat(age=health.STALE_BEAT + 60)
        self.watch()
        self.assertEqual(self.sent, [])
        self.watch()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Benji is down", self.sent[0])
        self.assertIn("Background loop", self.sent[0])
        self.watch()
        self.assertEqual(len(self.sent), 1)  # once an outage
        self.run.units["benji.service"] = ("enabled", "active")
        self.write_beat()
        self.watch()
        self.assertEqual(len(self.sent), 2)
        self.assertIn("Benji is back", self.sent[1])
        self.watch()
        self.assertEqual(len(self.sent), 2)

    def test_only_benjis_own_checks(self):
        self.run.units["soloist.service"] = ("enabled", "failed")
        self.tests["trello"] = {"ok": False, "message": "no"}
        got = [self.watch() for _ in range(3)][-1]
        self.assertEqual(sorted(r["id"] for r in got), sorted(health.SELF))
        self.assertEqual(self.sent, [])

    def test_stuck_loop_or_lost_discord(self):
        self.write_beat(discord=False)
        self.watch()
        self.watch()
        self.assertIn("Discord bot", self.sent[0])

    def test_survives_a_panel_restart(self):
        self.run.units["benji.service"] = ("enabled", "failed")
        self.watch()  # the state file is all that's kept between looks
        self.watch()
        self.watch()
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(json.loads(health.WATCH_STATE.read_text())["told"])
        health.WATCH_STATE.write_text("not json")  # unreadable: starts again, no crash
        self.watch()
        self.assertEqual(len(self.sent), 1)

    def test_a_failed_post_is_tried_again(self):
        self.run.units["benji.service"] = ("enabled", "failed")
        self.watch()
        health.watch(send=mock.Mock(side_effect=OSError("no network")))
        self.assertFalse(json.loads(health.WATCH_STATE.read_text())["told"])
        self.watch()
        self.assertEqual(len(self.sent), 1)

    def test_a_blip_isnt_posted(self):
        self.run.units["benji.service"] = ("enabled", "failed")
        self.watch()
        self.run.units["benji.service"] = ("enabled", "active")
        self.watch()
        self.run.units["benji.service"] = ("enabled", "failed")
        self.watch()
        self.assertEqual(self.sent, [])

    def test_benji_switched_off_isnt_down(self):
        self.run.units["benji.service"] = ("disabled", "inactive")
        self.write_beat(age=health.STALE_BEAT + 60)
        self.watch()
        self.watch()
        self.assertIn("Background loop", self.sent[0])  # the heartbeat still says nothing runs
        self.assertNotIn("**Benji**:", self.sent[0])

    def test_benjis_own_loop_leaves_these_to_the_panel(self):
        state = {}
        self.write_beat(discord=False)
        for _ in range(3):
            health.check(state, None)
        self.assertEqual(self.posted, [])
        self.assertFalse(set(state["health"]) & set(health.SELF))


class Beat(Base):
    def test_writes_the_heartbeat(self):
        with mock.patch.object(notify, "_sinks", {"voice": print}), \
                mock.patch("benji.discord_bot.connected", return_value=True):
            health.beat()
        beat = json.loads(health.HEARTBEAT.read_text())
        self.assertTrue(beat["discord"] and beat["voice"])
        self.assertLess(time.time() - beat["t"], 5)


class Routes(Panel):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        p = mock.patch.object(health, "RESULTS", self.dir / "health.json")
        p.start()
        self.addCleanup(p.stop)

    async def test_latest_and_scan(self):
        body = await self.ok(await self.get("/api/health"))
        self.assertEqual((body["saved"], body["scanning"], body["every"]), (None, False, health.EVERY))
        saved = {"t": 1.0, "took": 0.1, "results": [health.result(
            "int-x", "Connections", "X", "down", f"key {FAKE_SECRET} refused", "Sign in again.")]}

        def scan():
            health.RESULTS.write_text(json.dumps(saved))
            return saved

        with mock.patch.object(health, "scan", scan):
            body = await self.ok(await self.post("/api/health/scan"))
        self.assertEqual(body["saved"]["results"][0]["status"], "down")
        self.assertNotIn(FAKE_SECRET, json.dumps(body))  # secrets masked
        body = await self.ok(await self.get("/api/health"))
        self.assertEqual(body["saved"]["t"], 1.0)
        await self.failed(await self.client.get("/api/health"), 401)

    async def test_the_panel_watches_benji(self):
        from benji.panel import server
        loop, called = asyncio.get_running_loop(), asyncio.Event()
        with mock.patch.object(server, "WATCH_FIRST_SECONDS", 0), \
                mock.patch.object(health, "watch", side_effect=lambda: loop.call_soon_threadsafe(called.set)), \
                mock.patch.object(health, "EVERY", 3600):
            task = asyncio.create_task(server.watch_benji())
            try:
                await asyncio.wait_for(called.wait(), 5)  # it ran health.watch, in a thread
            finally:
                task.cancel()
        # and the app starts it with the panel
        self.assertTrue(any("watch_benji" in repr(t.get_coro()) for t in self.client.app[server.TASKS]))


if __name__ == "__main__":
    unittest.main()
