"""Wake thresholds and training cuts from reports (benji.panel.wake_tuning, the Improve page):
what's cut from a false_wake or missed_wake report, how the thresholds are chosen, the cuts on
disk and the owner's toggles, and the routes.

Usage: python -m unittest tests.test_wake_tuning (temp data and models; Whisper and the wake
word models are faked)
"""

import asyncio
import json
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

from benji import events
from benji.panel import reports, wake, wake_tuning
from tests.test_panel import AUTH, Panel

RATE = events.SAMPLE_RATE


def report(kind="false_wake", t=1000.0, wakes=(), scores=(), prompt=None, note=""):
    return {"id": "20261201-120000-" + kind, "kind": kind, "t": t, "note": note,
            "context": {"wakes": list(wakes), "wake_scores": list(scores), "prompt": prompt}}


def woke(t, phrase="benji", score=0.91, ignored=None):
    return {"t": t, "score": score, "phrase": phrase, "ignored": ignored, "source": "model",
            "threshold": 0.82}


class FalseWakes(unittest.TestCase):
    def test_cuts_the_two_seconds_up_to_the_wake(self):
        cuts, problem = wake_tuning.plan(report(wakes=[woke(990.0)]), 30.0,
                                         [(15.0, 15.5, "earlier"), (18.5, 19.0, "KG7.")])
        self.assertIsNone(problem)
        [cut] = cuts
        # The audio ends at the report (t 1000), so the wake 10 s before is at 20 s in it.
        self.assertEqual((cut["start"], cut["end"]), (18.0, 20.2))
        self.assertEqual((cut["role"], cut["label"], cut["phrase"]), ("negative", "not_wake", "benji"))
        self.assertEqual(cut["heard"], "KG7.")
        self.assertIsNone(cut["flag"])

    def test_the_wake_that_made_a_spoken_report_is_skipped(self):
        r = report(wakes=[woke(980.0), woke(997.0, "hey_benji")], prompt="Hey Benji, false wake",
                   note='Said to Benji: "Hey Benji, false wake"')
        [cut], _ = wake_tuning.plan(r, 30.0, [])
        self.assertEqual(cut["end"], 10.2)  # 980, not 997
        # Without the wake word, the last wake is the false one (the report was said after it).
        r = report(wakes=[woke(980.0), woke(997.0)], prompt="False wake")
        [cut], _ = wake_tuning.plan(r, 30.0, [])
        self.assertEqual(cut["end"], 27.2)

    def test_ignored_and_out_of_reach_wakes(self):
        cuts, problem = wake_tuning.plan(report(wakes=[woke(995.0, ignored="during an alert")]),
                                         30.0, [])
        self.assertEqual(cuts, [])
        self.assertIn("No wake word fired", problem)
        cuts, problem = wake_tuning.plan(report(wakes=[woke(965.0)]), 30.0, [])
        self.assertEqual(cuts, [])
        self.assertIn("35 s before the report", problem)

    def test_hearing_the_wake_word_there_flags_it(self):
        [cut], _ = wake_tuning.plan(report(wakes=[woke(990.0)]), 30.0,
                                    [(18.4, 18.7, "Hey"), (18.8, 19.3, "Benji,")])
        self.assertIn("Hey Benji", cut["flag"])


class MissedWakes(unittest.TestCase):
    def spoken(self, words, wakes=()):
        # The timeline ends at second 993, so the cut-off is 994: 24 s into the audio.
        r = report("missed_wake", wakes=wakes, prompt="Missed wake",
                   scores=[{"t": 992, "score": 0.1}, {"t": 993, "score": 0.2}])
        return wake_tuning.plan(r, 30.0, words)

    def test_each_attempt_before_the_wake_that_worked(self):
        cuts, problem = self.spoken([(10.0, 10.2, "Hey,"), (10.3, 10.7, "Benji."),
                                     (15.0, 15.4, "Benji?"),
                                     (24.5, 24.7, "Hey"), (24.8, 25.2, "Benji"),  # the one that worked
                                     (26.0, 26.5, "missed"), (26.5, 27.0, "wake")])
        self.assertIsNone(problem)
        self.assertEqual([(c["label"], c["start"], c["end"], c["heard"]) for c in cuts],
                         [("hey_benji", 9.7, 11.1, "Hey, Benji."), ("benji", 14.7, 15.8, "Benji?")])
        self.assertTrue(all(c["role"] == "positive" for c in cuts))

    def test_a_benji_a_wake_fired_on_was_heard(self):
        cuts, _ = self.spoken([(10.0, 10.4, "Benji"), (19.9, 20.3, "Benji")],
                              wakes=[woke(1000 - 30 + 20.6)])
        self.assertEqual([c["start"] for c in cuts], [9.7])

    def test_hey_jarvis_and_nothing(self):
        cuts, problem = self.spoken([(5.0, 5.2, "Hey"), (5.3, 5.8, "Jarvis.")])
        self.assertEqual(cuts, [])
        self.assertIn("Hey Jarvis", problem)
        _, problem = self.spoken([(5.0, 5.2, "hello")])
        self.assertIn("didn't hear", problem)
        _, problem = wake_tuning.plan(report("missed_wake", prompt="missed wake"), 30.0, [])
        self.assertIn("no wake score timeline", problem)

    def test_pressed_on_the_page_looks_at_all_of_it(self):
        r = report("missed_wake", wakes=[woke(990.0)])
        cuts, _ = wake_tuning.plan(r, 30.0, [(19.5, 19.9, "Benji"), (28.0, 28.4, "Benji")])
        self.assertEqual([c["start"] for c in cuts], [27.7])  # the first one woke it


class Choose(unittest.TestCase):
    def test_between_the_two(self):
        pos = np.array([[s, 0.0] for s in (0.9, 0.93, 0.95, 0.97, 0.99)])
        neg = np.array([[s, 0.0] for s in (0.2, 0.5, 0.8)])
        hey, bare = wake_tuning.choose(pos, neg)
        self.assertTrue(0.8 < hey <= 0.9, hey)
        self.assertGreaterEqual(bare, hey)

    def test_a_false_wake_counts_for_more(self):
        pos = np.array([[0.99, 0.0]] * 8 + [[0.8, 0.0]] * 2)
        neg = np.array([[0.1, 0.0]] * 9 + [[0.85, 0.0]])
        hey, _ = wake_tuning.choose(pos, neg)
        self.assertGreater(hey, 0.85)  # two misses of ten, rather than one false wake of ten
        with mock.patch.object(wake_tuning, "FALSE_WAKE_COST", 1.0):
            hey, _ = wake_tuning.choose(pos, neg)
        self.assertLessEqual(hey, 0.8)

    def test_never_below_the_floors_and_bare_benji_follows(self):
        hey, bare = wake_tuning.choose(np.array([[0.99, 0.99]] * 5), np.array([[0.01, 0.01]] * 5))
        self.assertGreaterEqual(hey, wake_tuning.FLOORS["hey_benji"])
        self.assertGreaterEqual(bare, max(hey, wake_tuning.FLOORS["benji"]))
        # Bare "Benji" fires on a negative "Hey Benji" doesn't: only its threshold goes up.
        hey, bare = wake_tuning.choose(np.array([[0.95, 0.95]] * 5),
                                       np.array([[0.1, 0.9]] * 5))
        self.assertLessEqual(hey, 0.95)
        self.assertGreater(bare, 0.9)


def write_wav(path, samples):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
        w.writeframes(np.asarray(samples, dtype="<i2").tobytes())


def save_report(data, kind, wakes=(), level=5000, seconds=30, rid=None, t=None):
    """A report as reports.create leaves it, with level in the 2 s before each wake."""
    t = time.time() if t is None else t
    rid = rid or f"20261201-12{len(list((data / 'reports').glob('*'))):04d}-{kind}"
    folder = data / "reports" / rid
    folder.mkdir(parents=True)
    audio = np.zeros(seconds * RATE, dtype=np.int16)
    for w in wakes:
        at = int((seconds - (t - w["t"])) * RATE)
        audio[max(0, at - 2 * RATE):at] = level
    write_wav(folder / "audio.wav", audio)
    meta = {"id": rid, "kind": kind, "t": t, "note": "", "has_audio": True, "status": "open",
            "context": {"wakes": list(wakes), "wake_scores": [], "prompt": None}}
    (folder / "meta.json").write_text(json.dumps(meta))
    return rid


class Cuts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="wt")
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.heard = []
        patcher = mock.patch.object(reports, "DATA", self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(wake_tuning, "_transcribe", self.transcribe)
        patcher.start()
        self.addCleanup(patcher.stop)

    def transcribe(self, samples):
        self.heard.append(len(samples))
        return [(1.0, 1.4, "hello")]

    def test_cut_once_kept_and_toggled(self):
        now = time.time()
        rid = save_report(self.data, "false_wake", [woke(now - 10)], t=now)
        save_report(self.data, "misheard")  # not a wake report: nothing cut
        self.assertEqual(wake_tuning.sync(), 1)
        [cut] = wake_tuning.cuts()
        self.assertEqual(cut["id"], f"{rid}-cut1")
        path = wake_tuning.cut_path(cut["id"])
        self.assertEqual(path.parent.name, "not_wake")
        with wave.open(str(path)) as w:
            self.assertAlmostEqual(w.getnframes() / RATE, 2.2, delta=0.01)
        self.assertTrue(cut["use"])
        for private in (path, path.with_suffix(".json"), path.parent, path.parent.parent / "index.json"):
            self.assertEqual(private.stat().st_mode & 0o077, 0, private)  # like the report
        self.assertEqual(wake_tuning.sync(), 0)  # nothing new
        self.assertEqual(len(self.heard), 1)

        self.assertFalse(wake_tuning.set_use(cut["id"], False)["use"])
        self.assertFalse(json.loads(path.with_suffix(".json").read_text())["use"])
        with self.assertRaises(wake.Problem):
            wake_tuning.set_use(cut["id"], "no")
        # Cut again by newer rules: Whisper isn't asked again and the toggle stays.
        with mock.patch.object(wake_tuning, "CUT_VERSION", 99):
            self.assertEqual(wake_tuning.sync(), 1)
        self.assertEqual(len(self.heard), 1)
        self.assertFalse(wake_tuning.cuts()[0]["use"])

    def test_problems_and_deleted_reports(self):
        rid = save_report(self.data, "missed_wake")
        wake_tuning.sync()
        self.assertEqual(wake_tuning.cuts(), [])
        self.assertIn("didn't hear", wake_tuning.problems()[rid])

        now = time.time()
        rid = save_report(self.data, "false_wake", [woke(now - 5)], t=now)
        wake_tuning.sync()
        self.assertEqual(len(wake_tuning.cuts()), 1)
        reports.delete(rid)
        wake_tuning.sync()
        self.assertEqual(wake_tuning.cuts(), [])
        self.assertNotIn(rid, json.loads((self.data / "wake-cuts" / "index.json").read_text())["reports"])

    def test_bad_ids(self):
        for bad in ("../index", "20261201-120000-false_wake", "x-cut1"):
            self.assertIsNone(wake_tuning.cut_path(bad))


class FakeScorer:
    """Scores by level: a positive level is Hey Benji's score x 10000, a negative one Benji's."""

    def __call__(self, samples):
        return {"hey_benji": max(0, int(samples.max())) / 10000,
                "benji": max(0, -int(samples.min())) / 10000}


class Routes(Panel):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.models = self.dir / "models" / "wakeword"
        self.models.mkdir(parents=True)
        for phrase in ("hey_benji", "benji"):
            (self.models / f"{phrase}.onnx").write_bytes(b"model")
        (self.models / "thresholds.json").write_text('{"hey_benji": 0.82, "benji": 0.6}')
        for patcher in (mock.patch.object(wake, "MODELS", self.models),
                        mock.patch.object(wake_tuning, "Scorer", FakeScorer),
                        mock.patch.object(wake_tuning, "_transcribe", lambda s: [])):
            patcher.start()
            self.addCleanup(patcher.stop)
        for phrase, level, n in (("hey_benji", 9500, 6), ("benji", -9300, 6),
                                 ("not_wake", 3000, 4)):
            for i in range(n):
                write_wav(self.dir / "wake-clips" / phrase / f"20261130-1800{i:02d}.wav",
                          np.full(RATE, level))
        # A false wake Hey Benji scored 0.9, which needs more than 0.82 to keep out.
        now = time.time()
        self.rid = save_report(self.dir, "false_wake", [woke(now - 8, "hey_benji")], level=9000,
                               t=now)

    async def tuned(self):
        """Press the button, and wait for the run to finish."""
        await self.ok(await self.post("/api/wake/tuning/run"))
        return await self.finished()

    async def finished(self):
        for _ in range(200):
            state = await self.ok(await self.get("/api/wake/tuning"))
            if not state["running"]:
                return state
            await asyncio.sleep(0.02)
        self.fail("it never finished")

    async def test_thresholds_from_clips_and_cuts(self):
        state = await self.tuned()
        self.assertIsNone(state["error"])
        res = state["result"]
        self.assertTrue(0.9 < res["suggested"]["hey_benji"] <= 0.93, res["suggested"])
        self.assertEqual(res["phrases"]["hey_benji"]["clips"], 6)
        self.assertEqual(res["phrases"]["hey_benji"]["woke_now"], 6)
        self.assertEqual(res["phrases"]["not_wake"],
                         {"clips": 4, "cuts": 1, "woke_now": 1, "woke_suggested": 0})
        self.assertEqual(res["phrases"]["benji"]["effective"], 0.82)
        [cut] = state["cuts"]
        self.assertEqual(cut["report"], self.rid)
        self.assertEqual(cut["scores"]["hey_benji"], 0.9)

        response = await self.get(f"/api/wake/cuts/{cut['id']}/audio")
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.read())[:4], b"RIFF")
        await self.failed(await self.get("/api/wake/cuts/nope-cut1/audio"), 404)

        limits = (await self.ok(await self.post("/api/wake/tuning/apply")))["thresholds"]
        saved = json.loads((self.models / "thresholds.json").read_text())
        self.assertEqual(saved, {p: res["suggested"][p] for p in ("hey_benji", "benji")})
        self.assertEqual(limits["hey_benji"]["value"], res["suggested"]["hey_benji"])
        state = await self.ok(await self.get("/api/wake/tuning"))
        self.assertEqual(state["result"]["phrases"]["not_wake"]["woke_now"], 0)

    async def test_only_worked_out_when_asked(self):
        state = await self.ok(await self.get("/api/wake/tuning"))
        self.assertFalse(state["running"])
        self.assertIsNone(state["result"])
        self.assertEqual(state["cuts"], [])  # the report isn't cut either
        self.assertFalse(state["stale"])

        first = (await self.tuned())["result"]
        self.assertFalse((await self.ok(await self.get("/api/wake/tuning")))["stale"])
        write_wav(self.dir / "wake-clips" / "not_wake" / "20261130-180099.wav",
                  np.full(RATE, 3000))
        state = await self.ok(await self.get("/api/wake/tuning"))
        self.assertFalse(state["running"])
        self.assertTrue(state["stale"])
        self.assertEqual(state["result"]["phrases"]["not_wake"]["clips"], 4)  # not counted yet

        # A panel restart keeps the latest result, and still knows it's out of date.
        again = wake_tuning.Tuning()
        self.assertEqual(again.result(), first)
        self.assertTrue(again.state()["stale"])

        state = await self.tuned()
        self.assertFalse(state["stale"])
        self.assertEqual(state["result"]["phrases"]["not_wake"]["clips"], 5)

    async def test_leaving_a_cut_out(self):
        [cut] = (await self.tuned())["cuts"]
        body = await self.ok(await self.post(f"/api/wake/cuts/{cut['id']}", {"use": False}))
        self.assertFalse(body["cut"]["use"])
        state = await self.ok(await self.get("/api/wake/tuning"))
        self.assertTrue(state["stale"])
        self.assertEqual(state["result"]["phrases"]["not_wake"]["cuts"], 1)  # until asked
        state = await self.tuned()
        self.assertEqual(state["result"]["phrases"]["not_wake"]["cuts"], 0)
        self.assertFalse(state["cuts"][0]["use"])
        await self.failed(await self.post(f"/api/wake/cuts/{cut['id']}", {"use": "no"}), 400)
        await self.failed(await self.post("/api/wake/cuts/20261201-120000-x-cut9", {"use": True}),
                          404)

    async def test_apply_needs_a_result(self):
        await self.failed(await self.post("/api/wake/tuning/apply"), 409)

    async def test_every_route_needs_the_token(self):
        for method, path in (("GET", "/api/wake/tuning"), ("POST", "/api/wake/tuning/run"),
                             ("POST", "/api/wake/tuning/apply"),
                             ("GET", "/api/wake/cuts/x-cut1/audio"),
                             ("POST", "/api/wake/cuts/x-cut1")):
            response = await self.client.request(method, path, json={})
            self.assertEqual(response.status, 401)


if __name__ == "__main__":
    unittest.main()
