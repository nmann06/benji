"""The owner's corrections on misheard reports: the fix-ups and hotwords made of them
(benji.panel.corrections.derive), applying them (benji.stt_fixes), saving one with its clip for
the dataset, and the panel routes.

Usage: python -m pytest -q tests/test_stt_corrections.py (temp data; Whisper is faked)
"""

import json
import os
import tempfile
import time
import unittest
import wave
from datetime import datetime
from pathlib import Path
from unittest import mock

import numpy as np

from benji import extras, stt_fixes
from benji.panel import corrections, reports
from tests.test_panel import AUTH, Panel


def fix(heard, said, t=0, report="r", turn=0):
    return {"heard": heard, "said": said, "t": t, "report": report, "turn": turn}


class Derive(unittest.TestCase):
    def test_a_misheard_request_becomes_a_whole_fix_up(self):
        fixes, _ = corrections.derive([fix("Benji, missed week.", "Benji, missed wake")])
        self.assertEqual(fixes, [{"kind": "whole", "heard": "missed week", "said": "missed wake",
                                  "count": 1}])

    def test_a_word_that_isnt_english_becomes_a_phrase_fix_up(self):
        fixes, _ = corrections.derive([fix("Hey Benji, Ghostwake", "Hey Benji, false wake")])
        self.assertIn({"kind": "phrase", "heard": "ghostwake", "said": "false wake", "count": 1},
                      fixes)

    def test_ordinary_words_never_make_a_phrase_fix_up(self):
        fixes, _ = corrections.derive([fix("Turn the lights of", "Turn the lights off")])
        self.assertEqual([f["kind"] for f in fixes], ["whole"])

    def test_one_ordinary_word_makes_nothing(self):
        # A lone "stop" must never become something else.
        self.assertEqual(corrections.derive([fix("Stop.", "Spot")]), ([], []))

    def test_words_cut_off_or_left_out_are_no_mishearing(self):
        self.assertEqual(corrections.derive([fix("Benji, what time to...",
                                                 "Benji, what time to take the salmon out")]),
                         ([], []))
        self.assertEqual(corrections.derive([fix("Benji, missed week", "Benji, missed week")]),
                         ([], []))

    def test_whispers_noise_phrases_are_never_a_whole_fix_up(self):
        fixes, _ = corrections.derive([fix("Thank you.", "Turn the lights off")])
        self.assertEqual(fixes, [])

    def test_the_newest_correction_wins_and_they_are_counted(self):
        fixes, _ = corrections.derive([fix("missed week", "missed wake", t=2),
                                       fix("missed week", "Missed wick", t=1)])
        self.assertEqual((fixes[0]["said"], fixes[0]["count"]), ("missed wake", 2))

    def test_hotwords_are_repeated_corrections_and_names(self):
        _, hotwords = corrections.derive([fix("missed week", "missed wake"),
                                          fix("false week", "false wake"),
                                          fix("Text hide I'm late", "Text Hyde I'm late")])
        self.assertEqual(hotwords, ["Hyde"])
        _, hotwords = corrections.derive([fix("Benji, Mist Wake", "Benji, missed wake"),
                                          fix("Miss Wick", "Missed wake"),
                                          fix("missed week", "missed wake")])
        self.assertEqual(hotwords, ["missed wake"])

    def test_removed_ones_stay_removed(self):
        corrections_ = [fix("Ghostwake", "false wake"), fix("Text hide", "Text Hyde")]
        fixes, hotwords = corrections.derive(corrections_, ["whole:ghostwake", "phrase:ghostwake",
                                                            "hotword:hyde"])
        self.assertNotIn("ghostwake", [f["heard"] for f in fixes])
        self.assertNotIn("Hyde", hotwords)

    def test_hotwords_are_capped(self):
        many = [fix(f"Text zork{i}", f"Text Zorkname{i}") for i in range(40)]
        _, hotwords = corrections.derive(many)
        self.assertLessEqual(len(hotwords), corrections.MAX_HOTWORDS)
        self.assertLessEqual(sum(map(len, hotwords)), corrections.MAX_HOTWORD_CHARS)


class Apply(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "stt-fixes.json"
        patcher = mock.patch.object(stt_fixes, "FILE", self.file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, fixes, hotwords=()):
        self.file.write_text(json.dumps({"fixes": fixes, "hotwords": list(hotwords)}))
        os.utime(self.file, ns=(time.time_ns(), time.time_ns()))

    def test_nothing_without_the_file(self):
        self.assertEqual(stt_fixes.apply("Benji, missed week"), "Benji, missed week")
        self.assertEqual(stt_fixes.hotwords("Benji, Jarvis"), "Benji, Jarvis")

    def test_whole_fix_ups_keep_the_wake_word_and_need_all_of_it(self):
        self.write([{"kind": "whole", "heard": "missed week", "said": "missed wake"}])
        self.assertEqual(stt_fixes.apply("Hey Benji, Missed week."), "Hey Benji, missed wake")
        self.assertEqual(stt_fixes.apply("missed week"), "missed wake")
        self.assertEqual(stt_fixes.apply("I missed week three's lecture"),
                         "I missed week three's lecture")

    def test_phrase_fix_ups_apply_anywhere_as_whole_words(self):
        self.write([{"kind": "phrase", "heard": "ghostwake", "said": "false wake"}])
        self.assertEqual(stt_fixes.apply("Benji, Ghostwake again."), "Benji, false wake again.")
        self.assertEqual(stt_fixes.apply("ghostwakes"), "ghostwakes")
        self.write([{"kind": "phrase", "heard": "zork hide", "said": "Hyde \\1"}])
        self.assertEqual(stt_fixes.apply("Text zork, hide now"), "Text Hyde \\1 now")

    def test_hotwords_follow_the_file(self):
        self.write([], ["false wake", "Hyde"])
        self.assertEqual(stt_fixes.hotwords("Benji, Jarvis"), "Benji, Jarvis, false wake, Hyde")
        self.write([], [])
        self.assertEqual(stt_fixes.hotwords("Benji, Jarvis"), "Benji, Jarvis")

    def test_a_broken_file_changes_nothing(self):
        self.file.write_text("{not json")
        self.assertEqual(stt_fixes.apply("Benji, missed week"), "Benji, missed week")
        self.write([{"kind": "whole"}])  # no heard
        self.assertEqual(stt_fixes.apply("Benji, missed week"), "Benji, missed week")
        self.assertEqual(stt_fixes.hotwords("Benji"), "Benji")

    def test_extras_fix_transcript_applies_them(self):
        self.write([{"kind": "whole", "heard": "missed week", "said": "missed wake"}])
        with mock.patch.object(extras, "private", None):
            self.assertEqual(extras.fix_transcript("Benji, missed week"), "Benji, missed wake")


class Find(unittest.TestCase):
    TIMED = [(" Go", 0.0, 0.2), (" ahead,", 0.2, 0.5), (" sir.", 0.5, 0.8),
             (" Benji,", 1.0, 1.4), (" missed", 1.5, 1.8), (" week.", 1.8, 2.1),
             (" Mist", 9.0, 9.3), (" wake.", 9.3, 9.6)]

    def test_finds_the_closest_run(self):
        self.assertEqual(corrections.find(self.TIMED, ["Benji, missed week", "Benji, missed wake"],
                                          (0.5, 2.5)), (3, 5))

    def test_the_clock_picks_between_two_alike(self):
        self.assertEqual(corrections.find(self.TIMED, ["missed wake"], (8.5, 10.0)), (6, 7))

    def test_nothing_alike_is_none(self):
        self.assertIsNone(corrections.find(self.TIMED, ["turn the lights off"], (0, 3)))


class Store(unittest.TestCase):
    """Saving a correction: the report, the fix-ups file and the dataset."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for patcher in (mock.patch.object(reports, "DATA", self.dir),
                        mock.patch.object(stt_fixes, "FILE", self.dir / "stt-fixes.json"),
                        mock.patch.object(corrections, "_timed_words", self.timed_words)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.words = []

    def timed_words(self, samples):
        self.assertEqual(len(samples), 30 * 16000)
        return self.words

    def report(self, audio=True, kind="misheard"):
        """A report saved at 30 s of audio's end, with two turns: one 8 s before it, and one
        long before the audio."""
        now = time.time()
        path = reports._new_dir(kind, now)
        spoke = int(now - 8)  # speech end, to the second, as the log has it
        turns = [{"time": datetime.fromtimestamp(now - 600).isoformat(timespec="seconds"),
                  "heard": "8.30 alarm", "audio_s": 2.0},
                 {"time": datetime.fromtimestamp(spoke).isoformat(timespec="seconds"),
                  "heard": "Benji, missed week", "audio_s": 2.5}]
        context = {"turns": turns, "states": [{"state": "thinking", "t": spoke + 0.9}]}
        report = {"id": path.name, "kind": kind, "t": now, "note": "", "has_audio": audio,
                  "context": context, "suggestion": None, "status": "open"}
        reports._write(path, report)
        if audio:
            with wave.open(str(path / "audio.wav"), "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
                w.writeframes(np.arange(30 * 16000, dtype="<i2").tobytes())
        at = 30 - (now - spoke)  # the turn's speech end, in the audio
        self.words = [(" sir.", at - 3, at - 2.6), (" Benji,", at - 1.6, at - 1.2),
                      (" missed", at - 1.1, at - 0.8), (" week.", at - 0.8, at - 0.4),
                      (" Okay.", at + 1.5, at + 1.8)]
        return report, at

    def rows(self):
        manifest = self.dir / "stt-dataset" / "metadata.jsonl"
        return [json.loads(line) for line in manifest.read_text().splitlines()]

    def test_save_keeps_it_everywhere(self):
        report, at = self.report()
        saved = corrections.save(report["id"], 1, "  Benji,  missed wake ")
        entry = saved["corrections"][0]
        self.assertEqual((entry["turn"], entry["heard"], entry["said"]),
                         (1, "Benji, missed week", "Benji, missed wake"))
        self.assertEqual(reports.load(report["id"])["corrections"], saved["corrections"])
        # The fix-up is in effect at once.
        self.assertEqual(stt_fixes.apply("Hey Benji, missed week."), "Hey Benji, missed wake")
        # The clip: from just before "Benji" to between "week" and "Okay".
        [row] = self.rows()
        self.assertEqual((row["text"], row["heard"], row["report"], row["turn"]),
                         ("Benji, missed wake", "Benji, missed week", report["id"], 1))
        clip = self.dir / "stt-dataset" / row["file_name"]
        self.assertEqual(oct(clip.stat().st_mode & 0o777), "0o600")
        with wave.open(str(clip)) as w:
            samples = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
        first = round((at - 1.6 - corrections.PAD_BEFORE) * 16000)
        self.assertEqual(samples[0], np.int64(first).astype(np.int16))
        self.assertAlmostEqual(len(samples) / 16000,
                               1.2 + corrections.PAD_BEFORE + corrections.PAD_AFTER, places=2)
        self.assertEqual(entry["clip_seconds"], row["seconds"])
        summary = corrections.summary()
        self.assertEqual((summary["dataset"]["clips"], summary["corrections"]), (1, 1))

    def test_saving_again_replaces_and_clear_takes_it_all_back(self):
        report, _ = self.report()
        corrections.save(report["id"], 1, "Benji, missed wake")
        corrections.save(report["id"], 1, "Benji, false wake")
        self.assertEqual([r["text"] for r in self.rows()], ["Benji, false wake"])
        self.assertEqual(len(reports.load(report["id"])["corrections"]), 1)
        self.assertEqual(stt_fixes.apply("Benji, missed week"), "Benji, false wake")
        corrections.clear(report["id"], 1)
        self.assertEqual(reports.load(report["id"])["corrections"], [])
        self.assertEqual(self.rows(), [])
        self.assertEqual(list((self.dir / "stt-dataset" / "clips").iterdir()), [])
        self.assertEqual(stt_fixes.apply("Benji, missed week"), "Benji, missed week")
        with self.assertRaises(ValueError):
            corrections.clear(report["id"], 1)

    def test_fix_ups_outlive_the_report(self):
        report, _ = self.report()
        corrections.save(report["id"], 1, "Benji, missed wake")
        reports.delete(report["id"])
        self.assertEqual(stt_fixes.apply("Benji, missed week"), "Benji, missed wake")
        self.assertEqual(corrections.summary()["dataset"]["clips"], 1)

    def test_a_turn_out_of_the_audio_still_teaches_a_fix_up(self):
        report, _ = self.report()
        saved = corrections.save(report["id"], 0, "8.30 alarm off")
        self.assertIn("isn't in the report's 30 s", saved["corrections"][0]["clip_problem"])
        self.assertFalse((self.dir / "stt-dataset" / "metadata.jsonl").exists())

    def test_without_audio_or_the_words_there_is_no_clip(self):
        report, _ = self.report(audio=False)
        saved = corrections.save(report["id"], 1, "Benji, missed wake")
        self.assertEqual(saved["corrections"][0]["clip_problem"], "this report has no audio")
        report, _ = self.report()
        self.words = [(" Turn", 1.0, 1.2), (" it", 1.2, 1.3), (" up.", 1.3, 1.5)]
        saved = corrections.save(report["id"], 1, "Benji, missed wake")
        self.assertIn("couldn't be found", saved["corrections"][0]["clip_problem"])

    def test_bad_input(self):
        report, _ = self.report()
        self.assertIsNone(corrections.save("20990101-000000-misheard", 0, "x"))
        with self.assertRaises(ValueError):
            corrections.save(report["id"], 5, "Benji, missed wake")
        with self.assertRaises(ValueError):
            corrections.save(report["id"], 1, "   ")

    def test_old_reports_find_audio_s_in_the_latency_log(self):
        report, _ = self.report()
        turn = dict(report["context"]["turns"][1])
        del turn["audio_s"]
        (self.dir / "latency.jsonl").write_text(
            json.dumps({"time": turn["time"], "heard": "other", "audio_s": 9}) + "\n"
            + json.dumps({"time": turn["time"], "heard": turn["heard"], "audio_s": 2.5}) + "\n")
        first, last = corrections.expected(report, turn, 30 * 16000)
        self.assertAlmostEqual(last - first, 2.5)

    def test_remove_rule(self):
        report, _ = self.report()
        corrections.save(report["id"], 1, "Benji, missed wake")
        summary = corrections.remove_rule("whole", "missed week")
        self.assertEqual(summary["fixes"], [])
        self.assertEqual(stt_fixes.apply("Benji, missed week"), "Benji, missed week")
        with self.assertRaises(ValueError):
            corrections.remove_rule("whole", "missed week")


class Routes(Panel):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for patcher in (mock.patch.object(stt_fixes, "FILE", self.dir / "stt-fixes.json"),
                        mock.patch.object(corrections, "_timed_words", lambda samples: [])):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_correct_a_report_and_remove_the_fix_up(self):
        report = await self.ok(await self.post("/api/reports", {"kind": "misheard"}))
        path = reports._path(report["id"])
        report["context"]["turns"] = [{"time": "2026-12-04T17:07:14", "heard": "false week."}]
        reports._write(path, report)
        for body in ({"turn": "0", "said": "x"}, {"turn": True, "said": "x"}, {"turn": 0},
                     {"turn": 3, "said": "false wake"}):
            r = await self.client.post(f"/api/reports/{report['id']}/corrections", json=body,
                                       headers=AUTH)
            self.assertEqual(r.status, 400, body)
        saved = await self.ok(await self.post(f"/api/reports/{report['id']}/corrections",
                                              {"turn": 0, "said": "false wake"}))
        self.assertEqual(saved["corrections"][0]["said"], "false wake")
        self.assertIn("no audio", saved["corrections"][0]["clip_problem"])
        summary = await self.ok(await self.get("/api/stt"))
        self.assertEqual(summary["fixes"][0]["heard"], "false week")
        self.assertEqual(summary["dataset"]["clips"], 0)
        listed = await self.ok(await self.get("/api/reports"))
        self.assertEqual(listed["reports"][0]["corrections"][0]["said"], "false wake")
        r = await self.post("/api/stt/remove", {"kind": "nope", "heard": "false week"})
        self.assertEqual(r.status, 400)
        summary = await self.ok(await self.post("/api/stt/remove",
                                                {"kind": "whole", "heard": "false week"}))
        self.assertEqual(summary["fixes"], [])
        r = await self.post("/api/stt/remove", {"kind": "whole", "heard": "false week"})
        self.assertEqual(r.status, 400)
        cleared = await self.ok(await self.client.delete(
            f"/api/reports/{report['id']}/corrections/0", headers=AUTH))
        self.assertEqual(cleared["corrections"], [])
        r = await self.client.delete(f"/api/reports/{report['id']}/corrections/0", headers=AUTH)
        self.assertEqual(r.status, 404)
        r = await self.post("/api/reports/20990101-000000-misheard/corrections",
                            {"turn": 0, "said": "x"})
        self.assertEqual(r.status, 404)


if __name__ == "__main__":
    unittest.main()
