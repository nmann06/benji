"""The wake words (benji.wakeword): per-phrase thresholds, bare "Benji" needing more, hot reload
of models/wakeword, the Vosk stand-in while a Benji model is missing, and nothing firing while
the Wake word page records.

Offline: the openWakeWord models are faked where a score is needed (the Benji models may not
exist yet), and the stand-in hears phrases Piper renders to memory (never played). Whisper's
check of a bare "Benji" is faked.
Usage: python -m unittest tests.test_wake_words
"""

import json
import os
import tempfile
import time
import unittest
from functools import lru_cache
from pathlib import Path
from unittest import mock

import numpy as np

from benji import audio, config, events, wakeword

VOICE = config.ROOT / "models" / "piper" / "en_GB-alan-medium.onnx"


@lru_cache(maxsize=None)
def render(text, length_scale=1.0, noise=0.0):
    """text said by the Piper voice, 16 kHz int16, with half a second of quiet either side and
    a second after. With noise 0 the same every time; Piper's own noise (0.667) is random and
    can't be seeded, so it's only for sweeps, never for a test that must pass every run."""
    from piper import SynthesisConfig
    from scipy.signal import resample_poly
    voice = _voice()
    said = np.concatenate([c.audio_int16_array for c in voice.synthesize(
        text, syn_config=SynthesisConfig(length_scale=length_scale, noise_scale=noise,
                                         noise_w_scale=noise))])
    said = resample_poly(said.astype(np.float32), audio.SAMPLE_RATE // 100,
                         voice.config.sample_rate // 100)
    quiet = np.zeros(audio.SAMPLE_RATE // 2, dtype=np.int16)
    return np.concatenate([quiet, np.clip(said, -32768, 32767).astype(np.int16), quiet, quiet,
                           quiet])


@lru_cache(maxsize=None)
def _voice():
    from piper import PiperVoice
    return PiperVoice.load(str(VOICE))


def blocks(samples):
    return [samples[i:i + audio.BLOCK] for i in range(0, len(samples) - audio.BLOCK + 1,
                                                       audio.BLOCK)]


class FakeModel:
    """openWakeWord's Model for the files given: scores come from self.next, a {phrase: score}
    per block (0 for any phrase left out)."""

    def __init__(self, files):
        self.names = [*files] + ([wakeword.MODEL] if config.WAKE_HEY_JARVIS else [])
        self.next = []
        self.resets = 0

    def predict(self, block):
        given = self.next.pop(0) if self.next else {}
        return {name: np.float32(given.get(name, 0.0)) for name in self.names}

    def reset(self):
        self.resets += 1


class Models(unittest.TestCase):
    """A temp models/wakeword, hey_jarvis on at 0.5, and fake openWakeWord models."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ww")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "wakeword"
        self.dir.mkdir()
        self.built = []

        def build(files):
            model = FakeModel(files)
            self.built.append(model)
            return model
        for patcher in (mock.patch.object(wakeword, "MODELS", self.dir),
                        mock.patch.object(wakeword, "THRESHOLDS", self.dir / "thresholds.json"),
                        mock.patch.object(wakeword, "download_models"),
                        mock.patch.object(wakeword, "_build", build),
                        mock.patch.object(wakeword, "RELOAD_SECONDS", 0.0),
                        mock.patch.object(config, "WAKE_HEY_JARVIS", True),
                        mock.patch.object(config, "WAKE_THRESHOLD", 0.5),
                        mock.patch.object(config, "WAKE_THRESHOLD_HEY_BENJI", None),
                        mock.patch.object(config, "WAKE_THRESHOLD_BENJI", None)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(events.stop)
        events.stop()
        events.start(path=Path(self.tmp.name) / "s.sock")

    def install(self, *phrases, thresholds=None):
        for phrase in phrases:
            tmp = self.dir / f"{phrase}.onnx.tmp"
            tmp.write_bytes(os.urandom(64))
            os.replace(tmp, self.dir / f"{phrase}.onnx")  # as the trainer installs them
        if thresholds is not None:
            (self.dir / "thresholds.json").write_text(json.dumps(thresholds))

    def word(self, stopgap=False):
        if not stopgap:
            patcher = mock.patch.object(wakeword.WakeWord, "_make_stopgap", return_value=None)
            patcher.start()
            self.addCleanup(patcher.stop)
        return wakeword.WakeWord()

    def feed(self, word, scores):
        """Feed one quiet block per {phrase: score}: what heard() said for each."""
        word._model.next = list(scores)
        quiet = np.zeros(audio.BLOCK, dtype=np.int16)
        return [word.heard(quiet) for _ in scores]

    def settle(self, word):
        """Let a reload started by the last block finish, then swap it in."""
        deadline = time.monotonic() + 10
        while word._building and time.monotonic() < deadline:
            time.sleep(0.01)
        word._check()


class Thresholds(Models):
    def test_defaults_file_and_settings(self):
        self.assertEqual(wakeword.thresholds(),
                         {"hey_benji": 0.5, "benji": 0.8, "hey_jarvis": 0.5})
        self.install(thresholds={"hey_benji": 0.42, "benji": 0.9})
        self.assertEqual(wakeword.thresholds()["hey_benji"], 0.42)
        self.assertEqual(wakeword.thresholds()["benji"], 0.9)
        with mock.patch.object(config, "WAKE_THRESHOLD_BENJI", 0.95), \
                mock.patch.object(config, "WAKE_THRESHOLD", 0.6):
            self.assertEqual(wakeword.thresholds()["benji"], 0.95)  # the setting wins
            self.assertEqual(wakeword.thresholds()["hey_jarvis"], 0.6)
        (self.dir / "thresholds.json").write_text("{not json")
        with self.assertLogs("benji.wakeword", "WARNING"):
            self.assertEqual(wakeword.thresholds()["benji"], 0.8)

    def test_hey_jarvis_off(self):
        self.install("hey_benji", "benji", thresholds={"hey_benji": 0.5, "benji": 0.8})
        with mock.patch.object(config, "WAKE_HEY_JARVIS", False):
            self.assertEqual(wakeword.thresholds(), {"hey_benji": 0.5, "benji": 0.8})
            word = self.word()
            self.assertEqual(word.describe(), "Hey Benji (0.50), Benji (0.80)")
            self.assertEqual(self.feed(word, [{"hey_jarvis": 0.99}]), [None])
            self.assertIsNotNone(self.feed(word, [{"hey_benji": 0.6}])[0])

    def test_bare_benji_never_needs_less_than_hey_benji(self):
        self.install(thresholds={"hey_benji": 0.7, "benji": 0.4})
        self.assertEqual(wakeword.thresholds()["benji"], 0.7)

    def test_each_phrase_against_its_own_threshold(self):
        self.install("hey_benji", "benji", thresholds={"hey_benji": 0.5, "benji": 0.8})
        word = self.word()
        self.assertEqual(sorted(word._files), ["benji", "hey_benji"])
        # Hey Benji at 0.55 is enough; bare Benji at 0.7 isn't, at 0.85 it is; Hey Jarvis too.
        results = self.feed(word, [{"hey_benji": 0.3}, {"hey_benji": 0.55}, {"benji": 0.7},
                                   {"benji": 0.85}, {"hey_jarvis": 0.45}, {"hey_jarvis": 0.6}])
        self.assertEqual([r is not None for r in results], [False, True, False, True, False, True])
        wakes = events.context()["wakes"]
        self.assertEqual([(w["phrase"], w["threshold"], w["source"]) for w in wakes],
                         [("hey_benji", 0.5, "model"), ("benji", 0.8, "model"),
                          ("hey_jarvis", 0.5, "model")])
        self.assertEqual(events.status()["thresholds"],
                         {"hey_benji": 0.5, "benji": 0.8, "hey_jarvis": 0.5})
        json.dumps(events.context())

    def test_bare_benji_needs_the_higher_score(self):
        self.install("hey_benji", "benji", thresholds={"hey_benji": 0.5, "benji": 0.8})
        word = self.word()
        # The same score fires "Hey Benji" and not bare "Benji".
        self.assertIsNotNone(self.feed(word, [{"hey_benji": 0.6}])[0])
        self.assertIsNone(self.feed(word, [{"benji": 0.6}])[0])
        self.assertEqual(word.phrase, "hey_benji")

    def test_the_phrase_nearest_firing_is_reported(self):
        self.install("hey_benji", "benji", thresholds={"hey_benji": 0.5, "benji": 0.8})
        word = self.word()
        self.feed(word, [{"hey_benji": 0.2, "benji": 0.6, "hey_jarvis": 0.1}])
        context = events.context()
        self.assertEqual((context["peak_wake_phrase"], context["peak_wake_score"],
                          context["threshold"]), ("benji", 0.6, 0.8))


class Reload(Models):
    def test_new_models_and_thresholds_without_a_restart(self):
        word = self.word()
        self.assertEqual(word._files, {})
        self.assertIsNone(self.feed(word, [{"hey_benji": 0.9}])[0])  # no such model yet
        self.install("hey_benji", thresholds={"hey_benji": 0.6, "benji": 0.85})
        self.feed(word, [{}])
        self.settle(word)
        self.assertEqual(list(word._files), ["hey_benji"])
        self.assertEqual(len(self.built), 2)
        self.assertEqual(self.feed(word, [{"hey_benji": 0.65}])[0], np.float32(0.65))
        self.assertEqual(word.phrase, "hey_benji")

        # Only the thresholds change: nothing is rebuilt.
        (self.dir / "thresholds.json").write_text(json.dumps({"hey_benji": 0.7, "benji": 0.85}))
        self.feed(word, [{}])
        self.settle(word)
        self.assertEqual(len(self.built), 2)
        self.assertIsNone(self.feed(word, [{"hey_benji": 0.65}])[0])
        self.assertEqual(events.status()["thresholds"]["hey_benji"], 0.7)

        # A retrain installs a new file in its place: rebuilt.
        self.install("hey_benji")
        self.feed(word, [{}])
        self.settle(word)
        self.assertEqual(len(self.built), 3)

    def test_a_broken_model_keeps_the_old_one(self):
        word = self.word()
        old = word._model
        self.install("benji")
        with mock.patch.object(wakeword, "_build", side_effect=ValueError("bad onnx")), \
                self.assertLogs("benji.wakeword", "ERROR"):
            self.feed(word, [{}])
            self.settle(word)
        self.assertIs(word._model, old)
        self.feed(word, [{}])  # the same files aren't tried again and again
        self.assertFalse(word._building)


class StandIn(Models):
    """The Vosk stand-in, on rendered speech."""

    def setUp(self):
        super().setUp()
        if not (VOICE.exists() and config.VOSK_MODEL.exists()):
            self.skipTest("needs the Piper voice and the Vosk model")

    def run_vosk(self, samples, phrases=("hey_benji", "benji"), whisper=("benji",)):
        """What VoskWake makes of samples: [(block index, phrase)], and Whisper's clips."""
        stand_in = wakeword.VoskWake(phrases)
        recent, fired, clips = wakeword.deque(maxlen=wakeword.VoskWake.CLIP_BLOCKS), [], []

        def heard_by_whisper(clip):
            clips.append(clip)
            return list(whisper)
        with mock.patch.object(wakeword, "_whisper_words", heard_by_whisper):
            for i, block in enumerate(blocks(samples)):
                recent.append(block)
                if result := stand_in.heard(block, recent):
                    fired.append((i, result[0]))
        return fired, clips

    def test_hey_benji(self):
        for scale in (0.9, 1.1):
            fired, clips = self.run_vosk(render("Hey Benji", scale))
            self.assertEqual([p for _, p in fired], ["hey_benji"], scale)
            self.assertEqual(clips, [])  # no Whisper needed

    def test_bare_benji_needs_whisper_too(self):
        fired, clips = self.run_vosk(render("Benji"))
        self.assertEqual([p for _, p in fired], ["benji"])
        self.assertEqual(len(clips), 1)
        fired, _ = self.run_vosk(render("Benji"), whisper=("benjamin",))
        self.assertEqual(fired, [])
        fired, _ = self.run_vosk(render("Benji, what time is it?"))
        self.assertEqual([p for _, p in fired], ["benji"])

    def test_bare_benji_only_after_a_pause(self):
        fired, clips = self.run_vosk(render("I talked to Benji yesterday."))
        self.assertEqual((fired, clips), ([], []))

    def test_near_misses(self):
        for text in ("Benjamin.", "Benny.", "Hey Ben.", "Hey Jarvis.", "Bring the bin in."):
            fired, _ = self.run_vosk(render(text))
            self.assertEqual(fired, [], text)

    def test_nothing_fires_soon_after_a_near_miss(self):
        """Vosk ends an utterance after "Benjamin" and hears the rest of a longer name as
        "hi benji" (seen with Piper's random prosody): no wake for NEAR_MISS_BLOCKS after."""
        heard = (["benjamin"] * 6 + ["benjamin [unk]"] * 3 + ["F:benjamin [unk]"] + ["hi"] * 6
                 + ["hi benji"] * 9 + ["F:[unk]"])
        self.assertEqual(self.scripted(heard), [])
        # The same "hi benji" with no near-miss before it is a wake.
        self.assertEqual(self.scripted(["hi"] * 6 + ["hi benji"] * 5 + ["F:[unk]"]),
                         ["hey_benji"])
        # And so is one well after the near-miss.
        later = ["F:benjamin"] + [""] * wakeword.VoskWake.NEAR_MISS_BLOCKS + ["hey benji"] * 5
        self.assertEqual(self.scripted(later), ["hey_benji"])
        # "Benja-" heard as "benji" for a moment, then "benjamin" in the same utterance.
        self.assertEqual(self.scripted(["benji"] * 3 + ["benjamin"] * 8 + ["F:benjamin"]), [])

    def scripted(self, heard):
        """The phrases VoskWake fires on when Vosk hears heard, one result per block ("F:"
        marks a final result), Whisper agreeing."""
        stand_in = wakeword.VoskWake(wakeword.PHRASES)
        rec = mock.Mock()
        results = iter(heard)
        current = {}

        def accept(_):
            text = next(results)
            current["final"], current["text"] = text.startswith("F:"), text.removeprefix("F:")
            return current["final"]
        rec.AcceptWaveform.side_effect = accept
        rec.Result.side_effect = lambda: json.dumps({"text": current["text"]})
        rec.PartialResult.side_effect = lambda: json.dumps({"partial": current["text"]})
        stand_in._rec = rec
        quiet = np.zeros(audio.BLOCK, dtype=np.int16)
        recent, fired = wakeword.deque([quiet] * 20, maxlen=20), []
        with mock.patch.object(wakeword, "_whisper_words", return_value=["benji"]):
            for _ in heard:
                if result := stand_in.heard(quiet, recent):
                    fired.append(result[0])
        return fired

    def test_only_for_missing_models(self):
        fired, _ = self.run_vosk(render("Hey Benji"), phrases=("benji",))
        self.assertEqual(fired, [])
        fired, _ = self.run_vosk(render("Benji"), phrases=("hey_benji",))
        self.assertEqual(fired, [])

    def test_on_while_a_model_is_missing_then_off(self):
        word = self.word(stopgap=True)
        self.assertEqual(word._stopgap.phrases, {"hey_benji", "benji"})
        self.install("hey_benji")
        self.feed(word, [{}])
        self.settle(word)
        self.assertEqual(word._stopgap.phrases, {"benji"})
        self.install("benji")
        self.feed(word, [{}])
        self.settle(word)
        self.assertIsNone(word._stopgap)
        self.assertIn("Hey Benji (0.50), Benji (0.80), Hey Jarvis (0.50)", word.describe())

    def test_hey_benji_and_the_request_through_wait(self):
        """ "Hey Benji, what's the weather?" said without a pause: the stand-in fires, and the
        preroll goes back to before the end of "Benji", so the request is all there."""
        word = self.word(stopgap=True)
        said = render("Hey Benji, what's the weather?")
        alone = render("Hey Benji")
        end_of_name = len(alone) - 2 * audio.SAMPLE_RATE  # where "Hey Benji" stops on its own
        mic = mock.Mock()
        mic.read.side_effect = blocks(said)
        self.assertEqual(word.wait(mic), 1.0)
        self.assertEqual(word.phrase, "hey_benji")
        fired_at = mic.read.call_count * audio.BLOCK
        preroll_start = fired_at - len(word.preroll) * audio.BLOCK
        self.assertLessEqual(preroll_start, end_of_name)
        self.assertGreater(fired_at, end_of_name)  # not before the name was said
        self.assertEqual(events.context()["wakes"][-1]["source"], "vosk")


class Recording(Models):
    """While the Wake word page records a clip, nothing wakes Benji."""

    def test_no_wakes_while_recording_or_just_after(self):
        self.install("hey_benji", "benji")
        word = self.word()
        with mock.patch.object(events, "RECORD_GRACE_SECONDS", 0.0):
            events.record_start()
            self.assertTrue(events.recording())
            for _ in range(3):
                events.mic_block(np.ones(audio.BLOCK, dtype=np.int16))
            self.assertEqual(self.feed(word, [{"hey_benji": 0.9}, {"benji": 0.95}]),
                             [None, None])
            samples, peaks = events.record_stop()
            self.assertFalse(events.recording())
        self.assertEqual(len(samples), 3 * audio.BLOCK)
        self.assertEqual(peaks["hey_benji"], 0.9)
        self.assertEqual(peaks["benji"], 0.95)
        resets = word._model.resets
        # The first block after: the model's buffer still holds the clip, so it's cleared.
        self.assertEqual(self.feed(word, [{"hey_benji": 0.9}]), [None])
        self.assertGreater(word._model.resets, resets)
        self.assertIsNotNone(self.feed(word, [{"hey_benji": 0.9}])[0])
        self.assertEqual(len(events.context()["wakes"]), 1)

    def test_a_forgotten_recording_runs_out(self):
        """The panel never says stop (it crashed): wakes come back after RECORD_MAX_SECONDS."""
        with mock.patch.object(events, "RECORD_MAX_SECONDS", 0), \
                mock.patch.object(events, "RECORD_GRACE_SECONDS", 0.0):
            events.record_start()
            for _ in range(3):
                events.mic_block(np.ones(audio.BLOCK, dtype=np.int16))
            self.assertEqual(events._recording, [])  # nothing kept past the limit
            self.assertFalse(events.recording())


class NothingToLoad(unittest.TestCase):
    def test_no_model_rather_than_every_bundled_one(self):
        # Given no models, openWakeWord loads all it ships with (Alexa, Hey Mycroft, ...).
        with mock.patch.object(config, "WAKE_HEY_JARVIS", False):
            self.assertIsNone(wakeword._build({}))

    def test_vosk_alone_when_no_benji_model_and_hey_jarvis_off(self):
        with mock.patch.object(config, "WAKE_HEY_JARVIS", False), \
                mock.patch.object(wakeword, "model_files", return_value={}), \
                mock.patch.object(wakeword.WakeWord, "_make_stopgap") as stopgap:
            stopgap.return_value.phrases = {"hey_benji", "benji"}
            stopgap.return_value.heard.return_value = None
            word = wakeword.WakeWord()
            self.assertIsNone(word._model)
            self.assertIsNone(word.heard(np.zeros(audio.BLOCK, dtype=np.int16)))
            word.reset()
            self.assertEqual(word.describe(), "Vosk standing in for Hey Benji, Benji")

if __name__ == "__main__":
    unittest.main()
