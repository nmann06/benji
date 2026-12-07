"""Wake word detection: "Hey Benji" and bare "Benji" (custom openWakeWord models, bare "Benji"
needing a higher score), and openWakeWord's hey_jarvis model as the fallback when
WAKE_HEY_JARVIS=1.

The Benji models are trained elsewhere and installed as models/wakeword/<phrase>.onnx, with
each phrase's threshold in models/wakeword/thresholds.json (WAKE_THRESHOLD_HEY_BENJI and
WAKE_THRESHOLD_BENJI in .env override it; hey_jarvis uses WAKE_THRESHOLD). Every few seconds
the files are looked at again, and a new model or threshold takes over between two blocks, so
a retrain needs no restart.

While a Benji model file is missing, Vosk stands in for it (VoskWake). While the Wake word
page records a clip (benji.events.recording()), nothing fires.

Run: python -m benji.wakeword  to print WAKE and the captured utterance on each detection.
"""

import json
import logging
import re
import threading
import time
from collections import deque
from functools import cache

import numpy as np
from openwakeword.model import Model
from openwakeword.utils import download_models

from benji import audio, config, events

log = logging.getLogger("benji.wakeword")

MODEL = "hey_jarvis"  # openWakeWord's own model: the fallback wake word (config.WAKE_HEY_JARVIS)
PHRASES = ("hey_benji", "benji")  # the Benji models, models/wakeword/<phrase>.onnx
LABELS = {"hey_benji": "Hey Benji", "benji": "Benji", MODEL: "Hey Jarvis"}
MODELS = config.ROOT / "models" / "wakeword"
THRESHOLDS = MODELS / "thresholds.json"
DEFAULT_THRESHOLDS = {"hey_benji": 0.5, "benji": 0.8}
RELOAD_SECONDS = 3.0
PREROLL_BLOCKS = 5  # 400 ms: the model fires late in "Benji", so keep the audio just before


def model_files():
    """{phrase: path} of the Benji models that are installed."""
    return {p: MODELS / f"{p}.onnx" for p in PHRASES if (MODELS / f"{p}.onnx").is_file()}


def _stamp():
    """Changes whenever a model file or thresholds.json does."""
    stamp = []
    for path in [MODELS / f"{p}.onnx" for p in PHRASES] + [THRESHOLDS]:
        try:
            st = path.stat()
            stamp.append((path.name, st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            stamp.append((path.name, None))
    return tuple(stamp)


def _setting(phrase):
    return getattr(config, f"WAKE_THRESHOLD_{phrase.upper()}", None)


def thresholds():
    """Each phrase's threshold: thresholds.json, with any WAKE_THRESHOLD_<PHRASE> setting over
    it; hey_jarvis's is WAKE_THRESHOLD. Bare "Benji" never needs less than "Hey Benji"."""
    try:
        saved = json.loads(THRESHOLDS.read_text())
        if not isinstance(saved, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        saved = {}
    except (OSError, ValueError) as e:
        log.warning("%s isn't usable (%s): using the default thresholds", THRESHOLDS, e)
        saved = {}
    limits = {}
    for phrase in PHRASES:
        value = _setting(phrase)
        if value is None:
            value = saved.get(phrase, DEFAULT_THRESHOLDS[phrase])
        try:
            limits[phrase] = min(max(float(value), 0.01), 1.0)
        except (TypeError, ValueError):
            limits[phrase] = DEFAULT_THRESHOLDS[phrase]
    limits["benji"] = max(limits["benji"], limits["hey_benji"])
    if config.WAKE_HEY_JARVIS:
        limits[MODEL] = config.WAKE_THRESHOLD
    return limits


def _build(files):
    """The openWakeWord model for files (plus hey_jarvis if it's on), or None if there's nothing
    to load: given no models, openWakeWord would load every one it ships with."""
    names = [str(path) for path in files.values()] + ([MODEL] if config.WAKE_HEY_JARVIS else [])
    return Model(wakeword_models=names, inference_framework="onnx") if names else None


# The stand-in

def _words(text):
    return re.sub(r"[^a-z ]+", " ", text.lower().replace("'", " ")).split()


_BENJI = {"benji", "benjy", "benjie", "benjee", "benjey"}  # how Whisper may spell it


def _whisper_words(clip):
    """What Whisper hears in int16 clip, as words. Without stt.transcribe's hotwords: told to
    expect "Benji", it hears it in anything."""
    from benji import stt
    segments, _ = stt.get_model().transcribe(clip.astype(np.float32) / 32768, language="en",
                                             beam_size=1, vad_filter=True,
                                             condition_on_previous_text=False)
    return _words(" ".join(s.text for s in segments))


@cache
def _vosk_model():
    import vosk
    vosk.SetLogLevel(-1)
    return vosk.Model(str(config.VOSK_MODEL))


class VoskWake:
    """Stands in for a Benji model that isn't installed yet: Vosk (the small model the stop
    listener uses, which knows "benji") with a grammar of the phrases, near-misses and [unk].

    "Hey Benji" counts once Vosk has kept it for CONFIRM_BLOCKS more blocks (or settled on it).
    Bare "Benji" needs more: it has to be the first thing Vosk heard after a pause (not "I
    asked Benji"), kept BARE_CONFIRM_BLOCKS, and Whisper has to hear it in the clip too.

    Nothing fires for NEAR_MISS_BLOCKS after Vosk last heard a word like "benjamin": Vosk can
    take "Benja-" for "benji" for a moment, or end the utterance after "Benjamin" and hear the
    rest of a longer name as "hi benji" for a quarter of a second or more.
    """

    GRAMMAR = ["hey benji", "okay benji", "hi benji", "benji",
               # Near-misses, so Vosk has somewhere else to put them:
               "benjamin", "benny", "ben", "hey ben", "bent", "binge", "bend", "and", "hey",
               "hey you", "you", "who", "hello", "big", "jarvis", "hey jarvis", "okay jarvis",
               "sir", "yes sir", "okay", "[unk]"]
    HEY = ("hey benji", "okay benji", "hi benji")
    CONFIRM_BLOCKS = 3
    BARE_CONFIRM_BLOCKS = 4
    CLIP_BLOCKS = 20  # the 1.6 s Whisper checks a bare "Benji" in
    NEAR_MISSES = {"benjamin"}
    NEAR_MISS_BLOCKS = 25  # 2 s

    def __init__(self, phrases):
        import vosk
        self.phrases = set(phrases)
        self._rec = vosk.KaldiRecognizer(_vosk_model(), audio.SAMPLE_RATE,
                                         json.dumps(self.GRAMMAR))
        self.reset()

    def reset(self):
        self._rec.Reset()
        self._held = 0  # blocks in a row the phrase has been in what Vosk heard
        self._rejected = False  # Whisper didn't hear "Benji" in this utterance
        self._near_miss = self.NEAR_MISS_BLOCKS + 1  # blocks since a near-miss was heard

    def _phrase(self, text):
        words = text.split()
        if "hey_benji" in self.phrases and any(p in text for p in self.HEY):
            return "hey_benji"
        if "benji" in self.phrases and words[:1] == ["benji"]:
            return "benji"
        return None

    def heard(self, block, recent):
        """Feed one block (recent: the blocks heard up to it): (phrase, blocks it has been heard
        for) when that completed one, else None."""
        final = self._rec.AcceptWaveform(block.tobytes())
        text = json.loads(self._rec.Result())["text"] if final else \
            json.loads(self._rec.PartialResult())["partial"]
        if self.NEAR_MISSES & set(text.split()):
            self._near_miss = 0
        else:
            self._near_miss += 1
        phrase = None if self._rejected or self._near_miss <= self.NEAR_MISS_BLOCKS \
            else self._phrase(text)
        self._held = self._held + 1 if phrase else 0
        if final:
            self._rejected = False  # Vosk starts a new utterance
        if phrase is None:
            return None
        if phrase == "hey_benji":
            if not (final or self._held > self.CONFIRM_BLOCKS):
                return None
        else:
            if not (final or self._held > self.BARE_CONFIRM_BLOCKS):
                return None
            clip = np.concatenate(list(recent)[-self.CLIP_BLOCKS:])
            words = _whisper_words(clip)
            if not _BENJI & set(words):
                log.info("Vosk heard 'benji', Whisper heard %r: not a wake", " ".join(words))
                self._held, self._rejected = 0, not final
                return None
        held = self._held
        self.reset()
        return phrase, held


class WakeWord:
    def __init__(self):
        if config.WAKE_HEY_JARVIS:
            download_models([MODEL])  # no-op once the model files are downloaded
        self._stamp = _stamp()
        self._files = model_files()
        self._model = _build(self._files)
        self._limits = thresholds()
        self._stopgap = self._make_stopgap(self._files)
        self._checked = time.monotonic()
        self._next = None  # (stamp, files, model, stopgap) built in the background, to swap in
        self._building = False
        self._recording = False
        self.preroll = deque(maxlen=PREROLL_BLOCKS)
        self._recent = deque(maxlen=VoskWake.CLIP_BLOCKS)
        self.phrase = None  # the phrase that last fired
        events.set_thresholds(self._limits)
        log.info("wake words: %s", self.describe())

    def describe(self):
        parts = [f"{LABELS[p]} ({self._limits[p]:.2f})" for p in self._files]
        if config.WAKE_HEY_JARVIS:
            parts.append(f"{LABELS[MODEL]} ({self._limits[MODEL]:.2f})")
        if self._stopgap:
            parts.append("Vosk standing in for " + ", ".join(
                LABELS[p] for p in PHRASES if p in self._stopgap.phrases))
        return ", ".join(parts)

    def _make_stopgap(self, files):
        missing = [p for p in PHRASES if p not in files]
        if not missing:
            return None
        try:
            return VoskWake(missing)
        except Exception:
            log.exception("the Vosk stand-in for %s couldn't start", ", ".join(missing))
            return None

    def _reload(self, stamp):
        """Build the models for what's installed now (in a thread: it takes about 0.4 s)."""
        try:
            files = model_files()
            self._next = (stamp, files, _build(files), self._make_stopgap(files))
        except Exception:
            log.exception("couldn't load the new wake word models: keeping the old ones")
            self._next = (stamp, None, None, None)
        finally:
            self._building = False

    def _check(self):
        """Every RELOAD_SECONDS, look for new model files or thresholds; swap in what's ready."""
        if self._next is not None:
            stamp, files, model, stopgap = self._next
            self._next = None
            self._stamp = stamp
            if files is not None and (model is not None or not files):
                self._model, self._files, self._stopgap = model, files, stopgap
            if files is not None:
                self._limits = thresholds()
                events.set_thresholds(self._limits)
                log.info("wake words now: %s", self.describe())
        now = time.monotonic()
        if self._building or now - self._checked < RELOAD_SECONDS:
            return
        self._checked = now
        stamp = _stamp()
        if stamp == self._stamp:
            return
        models_changed = [s for s in stamp if s[0] != THRESHOLDS.name] != \
            [s for s in self._stamp if s[0] != THRESHOLDS.name]
        if not models_changed:  # only thresholds.json: nothing to build
            self._next = (stamp, self._files, None, self._stopgap)
            return
        self._building = True
        threading.Thread(target=self._reload, args=(stamp,), name="wake-reload",
                         daemon=True).start()

    def wait(self, mic, interrupt=None, also=None):
        """Block until the wake word is heard; returns the detection score. If interrupt is
        given, it's checked every block, and wait returns None as soon as it's true. If also
        is given, it's fed every block too (voice's silent listeners), and wait returns None
        as soon as it returns True.

        Afterwards self.preroll holds the last blocks heard, which may contain the start of
        the request if it followed "Hey Benji" without a pause.
        """
        self.preroll = deque(maxlen=PREROLL_BLOCKS)
        while True:
            if interrupt and interrupt():
                return None
            block = mic.read()
            if also and also(block):
                return None
            if (score := self.heard(block)) is not None:
                return score

    def reset(self):
        """Forget the audio heard so far, so it can't count towards the next detection."""
        if self._model:
            self._model.reset()
        if self._stopgap:
            self._stopgap.reset()
        self.preroll = deque(maxlen=PREROLL_BLOCKS)
        self._recent.clear()

    def heard(self, block):
        """Feed one block; the detection score if that completed a wake word, else None (with
        self.phrase the phrase that fired)."""
        try:
            self._check()
        except Exception:
            log.exception("checking for new wake word models failed")
        self.preroll.append(block)
        self._recent.append(block)
        scores = {name: float(s) for name, s in self._model.predict(block).items()} \
            if self._model else {}
        limits = {name: self._limits.get(name, config.WAKE_THRESHOLD) for name in scores}
        lead = max(scores, key=lambda name: scores[name] / limits[name]) if scores else None
        if lead:
            events.wake_score(scores[lead], limits[lead], lead, scores)
        if events.recording():
            # A clip for the Wake word page: scored, never acted on.
            self._recording = True
            return None
        if self._recording:  # the recording just ended: none of it counts
            self._recording = False
            self.reset()
            return None
        if lead and scores[lead] >= limits[lead]:
            self.phrase = lead
            events.wake_fired(scores[lead], lead, limits[lead])
            # Clear the model's rolling buffer so one "Hey Benji" can't trigger twice.
            self._model.reset()
            if self._stopgap:
                self._stopgap.reset()
            return scores[lead]
        if self._stopgap and (heard := self._stopgap.heard(block, self._recent)):
            self.phrase, held = heard
            # Vosk is later than the model: keep from just before it first heard the phrase.
            self.preroll = deque(list(self._recent)[-(held + PREROLL_BLOCKS):])
            events.wake_fired(1.0, self.phrase, None, source="vosk")
            if self._model:
                self._model.reset()
            self._recent.clear()
            return 1.0
        return None


if __name__ == "__main__":
    from benji import stt

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    wake = WakeWord()
    stt.get_model()
    print(f"Listening for {wake.describe()}. Ctrl+C to stop.")
    with audio.Mic() as mic:
        try:
            while True:
                score = wake.wait(mic)
                woke = time.perf_counter()
                print(f"WAKE: {LABELS[wake.phrase]} (score {score:.2f})", flush=True)
                utterance = audio.record_utterance(mic, stt.transcribe, preroll=wake.preroll)
                if utterance is None:
                    print("  (no speech after wake word)", flush=True)
                    continue
                text, _, _ = utterance.transcribe()
                print(f"  utterance {utterance.seconds:.1f}s, recorded in "
                      f"{utterance.ended - woke:.1f}s ({utterance.endpoint} end), text ready "
                      f"{time.perf_counter() - utterance.ended:.2f}s after, "
                      f"peak {np.abs(utterance.audio).max():.2f}", flush=True)
                print(f"  > {text}", flush=True)
        except KeyboardInterrupt:
            pass
