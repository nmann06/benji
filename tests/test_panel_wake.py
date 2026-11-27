"""The Wake word page's routes (docs/panel-api.md, "Wake word"): recording a clip through the
voice hooks, the clip list, playback and delete, thresholds.json, and retraining.

Usage: python -m unittest tests.test_panel_wake (temp data, models and trainer; the voice process
is simulated in-process by benji.events, fed made-up audio; the trainer is a small fake script)
"""

import asyncio
import json
import os
import stat
import wave
from unittest import mock

import numpy as np

from benji import events
from benji.panel import server, wake
from tests.test_panel import AUTH, Panel

QUIET = np.zeros(events.BLOCK, dtype=np.int16)


def speech(n):
    """A made-up loud bit, as the mic would hand it over: n blocks."""
    t = np.arange(n * events.BLOCK) / events.SAMPLE_RATE
    return np.split((6000 * np.sin(2 * np.pi * 220 * t)).astype(np.int16), n)


class WakePage(Panel):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.models = self.dir / "models" / "wakeword"
        self.trainer = self.dir / "benji-wakeword"
        for patcher in (mock.patch.object(wake, "MODELS", self.models),
                        mock.patch.object(wake, "TRAINER", self.trainer),
                        mock.patch.object(wake, "END_QUIET_SECONDS", 0.25),
                        mock.patch.object(wake, "START_SECONDS", 1.0),
                        mock.patch.object(wake, "MAX_SECONDS", 3.0)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def say(self, blocks, delay=0.02):
        """Hand blocks to the hooks as the mic would, a little faster than real time."""
        for block in blocks:
            events.mic_block(block)
            await asyncio.sleep(delay)

    async def record(self, phrase, blocks):
        """POST /api/wake/record while blocks are 'said': the response."""
        recording = asyncio.create_task(self.post("/api/wake/record", {"phrase": phrase}))
        for _ in range(100):
            if events.recording():
                break
            await asyncio.sleep(0.01)
        self.assertTrue(events.recording(), "the recording never started")
        talk = asyncio.create_task(self.say(blocks))
        response = await recording
        talk.cancel()
        return response


class Recording(WakePage):
    async def test_record_trims_and_saves(self):
        await self.go_live()
        blocks = [QUIET] * 15 + speech(10) + [QUIET] * 40
        response = await self.record("hey_benji", blocks)
        clip = (await self.ok(response))["clip"]
        self.assertEqual(clip["phrase"], "hey_benji")
        path = self.dir / "wake-clips" / "hey_benji" / f"{clip['id']}.wav"
        with wave.open(str(path)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()),
                             (1, 2, 16000))
            seconds = w.getnframes() / 16000
        # 0.8 s of speech, with 0.3 s before and 0.4 s after kept: not the quiet around it.
        self.assertAlmostEqual(seconds, 0.8 + wake.PAD_BEFORE + wake.PAD_AFTER, delta=0.05)
        self.assertEqual(clip["seconds"], round(seconds, 2))
        self.assertFalse(events._recording)  # ended in the voice process too

        listing = await self.ok(await self.get("/api/wake"))
        counts = {p["id"]: p["count"] for p in listing["phrases"]}
        self.assertEqual(counts, {"hey_benji": 1, "benji": 0, "not_wake": 0})
        self.assertEqual([c["id"] for c in listing["clips"]], [clip["id"]])
        self.assertTrue(listing["live"])
        self.assertIsNone(listing["recording"])

        audio = await self.get(f"/api/wake/clips/hey_benji/{clip['id']}/audio")
        self.assertEqual((audio.status, audio.headers["Content-Type"]), (200, "audio/wav"))
        self.assertEqual(await audio.read(), path.read_bytes())

        await self.ok(await self.client.delete(f"/api/wake/clips/hey_benji/{clip['id']}",
                                               headers=AUTH))
        self.assertFalse(path.exists())
        await self.failed(await self.client.delete(f"/api/wake/clips/hey_benji/{clip['id']}",
                                                   headers=AUTH), 404)

    async def test_nothing_said_saves_nothing(self):
        await self.go_live()
        response = await self.record("benji", [QUIET] * 200)
        await self.failed(response, 422)
        self.assertFalse((self.dir / "wake-clips" / "benji").exists()
                         and any((self.dir / "wake-clips" / "benji").iterdir()))

    async def test_stop_button(self):
        await self.go_live()
        recording = asyncio.create_task(self.post("/api/wake/record", {"phrase": "not_wake"}))
        while not events.recording():
            await asyncio.sleep(0.01)
        await self.say(speech(5))  # still talking: it wouldn't end by itself yet
        await self.failed(await self.post("/api/wake/record", {"phrase": "benji"}), 409)
        await self.ok(await self.post("/api/wake/record/stop"))
        clip = (await self.ok(await recording))["clip"]
        self.assertEqual(clip["phrase"], "not_wake")
        await self.failed(await self.post("/api/wake/record/stop"), 409)

    async def test_needs_the_hooks_and_a_real_phrase(self):
        await self.failed(await self.post("/api/wake/record", {"phrase": "hey_benji"}), 409)
        await self.go_live()
        await self.failed(await self.post("/api/wake/record", {"phrase": "hey_siri"}), 400)

    async def test_bad_clip_names(self):
        for path in ("/api/wake/clips/hey_benji/..%2F..%2Fpanel-token/audio",
                     "/api/wake/clips/nope/20261127-010203/audio",
                     "/api/wake/clips/hey_benji/20261127-010203/audio"):
            await self.failed(await self.get(path), 404)

    async def test_every_route_needs_the_token(self):
        for path in ("/api/wake", "/api/wake/retrain/stream",
                     "/api/wake/clips/hey_benji/20261127-010203/audio"):
            await self.failed(await self.client.get(path), 401)
        for path in ("/api/wake/record", "/api/wake/record/stop", "/api/wake/threshold",
                     "/api/wake/retrain"):
            await self.failed(await self.client.post(path, json={}), 401)


class Thresholds(WakePage):
    async def test_slider_writes_thresholds_json(self):
        limits = (await self.ok(await self.get("/api/wake")))["phrases"]
        self.assertEqual(limits[0]["threshold"]["value"], 0.5)
        self.assertFalse(limits[0]["model"]["installed"])
        self.models.mkdir(parents=True)
        (self.models / "thresholds.json").write_text('{"hey_benji": 0.5, "benji": 0.8}')
        out = await self.ok(await self.post("/api/wake/threshold",
                                            {"phrase": "benji", "value": 0.86}))
        self.assertEqual(json.loads((self.models / "thresholds.json").read_text()),
                         {"hey_benji": 0.5, "benji": 0.86})
        self.assertEqual(out["thresholds"]["benji"]["effective"], 0.86)
        out = await self.ok(await self.post("/api/wake/threshold",
                                            {"phrase": "hey_benji", "value": 0.9}))
        self.assertEqual(out["thresholds"]["benji"]["effective"], 0.9)  # never below Hey Benji
        for body in ({"phrase": "hey_jarvis", "value": 0.5}, {"phrase": "benji", "value": 2},
                     {"phrase": "benji", "value": "0.5"}, {"phrase": "benji", "value": True}):
            await self.failed(await self.post("/api/wake/threshold", body), 400)

    async def test_a_setting_pins_it(self):
        self.env.write_text(self.env.read_text() + "WAKE_THRESHOLD_BENJI=0.93\n")
        limits = (await self.ok(await self.get("/api/wake")))["phrases"]
        benji = next(p for p in limits if p["id"] == "benji")["threshold"]
        self.assertEqual((benji["value"], benji["pinned"]), (0.93, True))


FAKE_TRAINER = """#!/bin/sh
echo "making clips for $2"
echo "training $2"
mkdir -p reports
echo '{"phrase": "'$2'", "recall": 0.93, "false_accepts_per_hour": 0.4, "threshold": 0.55, "installed": true}' > reports/latest.json
echo '{"phrase": "'$2'", "recall": 0.93, "false_accepts_per_hour": 0.4, "threshold": 0.55, "installed": true}'
"""


class Retrain(WakePage):
    def install_trainer(self, script=FAKE_TRAINER):
        self.trainer.mkdir(parents=True, exist_ok=True)
        path = self.trainer / "retrain"
        path.write_text(script)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    async def test_missing_trainer_says_so(self):
        state = (await self.ok(await self.get("/api/wake")))["retrain"]
        self.assertFalse(state["available"])
        response = await self.post("/api/wake/retrain", {"phrase": "hey_benji"})
        await self.failed(response, 503)

    async def test_retrain_streams_and_reports(self):
        self.install_trainer()
        started = await self.ok(await self.post("/api/wake/retrain", {"phrase": "all"}))
        self.assertEqual(started["phrases"], ["hey_benji", "benji"])
        stream = await self.get("/api/wake/retrain/stream")
        seen = []
        async with asyncio.timeout(10):
            while not seen or seen[-1]["type"] != "done":
                line = (await stream.content.readline()).decode().strip()
                if line.startswith("data: "):
                    seen.append(json.loads(line[6:]))
        lines = [m["line"] for m in seen if m["type"] == "line"]
        lines += seen[0]["lines"] if seen[0]["type"] == "state" else []
        self.assertTrue(any("training benji" in line for line in lines), lines)
        done = seen[-1]
        self.assertFalse(done["running"])
        self.assertEqual([(r["phrase"], r["exit"], r["summary"]["recall"])
                          for r in done["results"]],
                         [("hey_benji", 0, 0.93), ("benji", 0, 0.93)])
        self.assertEqual(done["report"]["phrase"], "benji")
        state = (await self.ok(await self.get("/api/wake")))["retrain"]
        self.assertEqual(state["report"]["installed"], True)

    async def test_one_at_a_time(self):
        self.install_trainer("#!/bin/sh\necho slow\nsleep 2\necho '{}'\n")
        await self.ok(await self.post("/api/wake/retrain", {"phrase": "benji"}))
        await self.failed(await self.post("/api/wake/retrain", {"phrase": "hey_benji"}), 409)
        await self.failed(await self.post("/api/wake/retrain", {"phrase": "not_wake"}), 400)
        retrain = self.client.app[server.RETRAIN]
        async with asyncio.timeout(10):
            while retrain.running:
                await asyncio.sleep(0.05)
        self.assertEqual(retrain.results[0]["exit"], 0)

    async def test_a_failure_is_reported(self):
        self.install_trainer("#!/bin/sh\necho 'out of memory' >&2\nexit 3\n")
        await self.ok(await self.post("/api/wake/retrain", {"phrase": "hey_benji"}))
        retrain = self.client.app[server.RETRAIN]
        async with asyncio.timeout(10):
            while retrain.running:
                await asyncio.sleep(0.05)
        self.assertEqual((retrain.results[0]["exit"], retrain.results[0]["summary"]), (3, None))
        self.assertIn("out of memory", list(retrain.lines))


if __name__ == "__main__":
    import unittest
    unittest.main()
