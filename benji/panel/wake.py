"""The Wake word page: the owner's own clips of "Hey Benji", "Benji" and near-misses, recorded
from the mic the voice process reads (through benji.events, so it works from a browser on
another machine), the thresholds in models/wakeword/thresholds.json, and retraining.

Clips are 16 kHz mono int16 WAVs in data/wake-clips/<phrase>/<id>.wav, each with a small
<id>.json beside it (when, how long, the models' scores while it was recorded). Retraining is
~/benji-wakeword/retrain --phrase <phrase>, run one at a time: it prints progress lines and a
last line of JSON, writes ~/benji-wakeword/reports/latest.json, and installs the new model in
models/wakeword only if it isn't worse (benji.wakeword picks it up within seconds).

Doesn't import benji.config or benji.wakeword (the panel must work while .env is broken), so
the paths and defaults here are kept the same as there by hand.
"""

import asyncio
import json
import logging
import os
import re
import subprocess
import time
import wave
from collections import deque
from datetime import datetime
from pathlib import Path

import numpy as np

from benji import events, settings
from benji.panel import hooks, reports

log = logging.getLogger("benji.panel")

PHRASES = {
    "hey_benji": {"label": "Hey Benji", "target": 50, "wake": True},
    "benji": {"label": "Benji", "target": 30, "wake": True},
    "not_wake": {"label": "Not the wake word", "target": 30, "wake": False},
}
MODELS = settings.ROOT / "models" / "wakeword"  # benji.wakeword.MODELS
DEFAULT_THRESHOLDS = {"hey_benji": 0.5, "benji": 0.8}  # benji.wakeword.DEFAULT_THRESHOLDS
THRESHOLD_RANGE = (0.05, 0.99)
TRAINER = Path.home() / "benji-wakeword"
RETRAIN_LINES = 2000
_ID = re.compile(r"\d{8}-\d{6}(?:-\d+)?")

# Recording: it ends after END_QUIET_SECONDS of quiet once speech has started, at MAX_SECONDS,
# or with nothing saved if no speech starts within START_SECONDS. Speech is a mic level (RMS
# of one 80 ms block, 0-1) over SPEECH_RMS, or SPEECH_OVER_FLOOR times the quietest so far.
MAX_SECONDS = 8.0
START_SECONDS = 5.0
END_QUIET_SECONDS = 0.8
SPEECH_RMS = 0.006
SPEECH_OVER_FLOOR = 3.5
LEVEL_TIMEOUT = 2.0  # no level message this long: the voice process has gone
# Trimming: 20 ms frames louder than TRIM_OF_PEAK of the loudest (and the speech level) are
# the phrase, kept with PAD_BEFORE / PAD_AFTER seconds either side.
TRIM_OF_PEAK = 0.1
PAD_BEFORE = 0.3
PAD_AFTER = 0.4
MIN_SPEECH_SECONDS = 0.15


class Problem(Exception):
    """A request that can't be done: status and the plain-words reason."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def clips_dir():
    return reports.DATA / "wake-clips"


def retrain_command():
    return TRAINER / "retrain"


def report_path():
    return TRAINER / "reports" / "latest.json"


def _phrase(phrase):
    if phrase not in PHRASES:
        raise Problem(400, f"The phrase is one of {', '.join(PHRASES)}.")
    return phrase


# Clips

def trim(samples, rate=events.SAMPLE_RATE):
    """samples cut down to the speech in them with a little either side, or None if there's
    no speech."""
    frame = rate // 50
    n = len(samples) // frame
    if n == 0:
        return None
    x = samples[:n * frame].astype(np.float32).reshape(n, frame) / 32768
    rms = np.sqrt(np.mean(x * x, axis=1))
    floor, peak = float(np.percentile(rms, 10)), float(rms.max())
    # Half the peak at most: a clip that's speech all through has no quiet to be a floor.
    level = max(SPEECH_RMS, min(floor * SPEECH_OVER_FLOOR, peak / 2), peak * TRIM_OF_PEAK)
    loud = np.nonzero(rms > level)[0]
    if len(loud) * frame < MIN_SPEECH_SECONDS * rate:
        return None
    start = max(0, loud[0] * frame - int(PAD_BEFORE * rate))
    end = min(len(samples), (loud[-1] + 1) * frame + int(PAD_AFTER * rate))
    return samples[start:end]


def _new_id(folder):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    clip_id, n = stamp, 1
    while (folder / f"{clip_id}.wav").exists():
        n += 1
        clip_id = f"{stamp}-{n}"
    return clip_id


def _clip(phrase, wav):
    meta = {}
    try:
        meta = json.loads(wav.with_suffix(".json").read_text())
    except (OSError, ValueError):
        pass
    try:
        with wave.open(str(wav)) as w:
            seconds = w.getnframes() / w.getframerate()
    except (OSError, wave.Error, EOFError):
        seconds = None
    return {"phrase": phrase, "id": wav.stem, "t": meta.get("t", wav.stat().st_mtime),
            "seconds": None if seconds is None else round(seconds, 2),
            "scores": meta.get("scores", {})}


def save(phrase, samples, scores):
    """Write the clip, returning what listing() says about it."""
    folder = clips_dir() / _phrase(phrase)
    folder.mkdir(parents=True, exist_ok=True)
    clip_id = _new_id(folder)
    path = folder / f"{clip_id}.wav"
    tmp = folder / f".{clip_id}.wav.tmp"  # whole or not there: the trainer may be reading
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(events.SAMPLE_RATE)
        w.writeframes(samples.astype("<i2").tobytes())
    path.with_suffix(".json").write_text(json.dumps({"t": time.time(), "scores": scores}))
    os.replace(tmp, path)
    return _clip(phrase, path)


def clip_path(phrase, clip_id):
    if phrase not in PHRASES or not _ID.fullmatch(clip_id):
        return None
    path = clips_dir() / phrase / f"{clip_id}.wav"
    return path if path.is_file() else None


def delete(phrase, clip_id):
    path = clip_path(phrase, clip_id)
    if path is None:
        return False
    path.unlink()
    path.with_suffix(".json").unlink(missing_ok=True)
    return True


def clips():
    """{phrase: [clip, ...]}, newest first."""
    found = {}
    for phrase in PHRASES:
        folder = clips_dir() / phrase
        wavs = sorted(folder.glob("*.wav")) if folder.is_dir() else []
        found[phrase] = sorted((_clip(phrase, w) for w in wavs if _ID.fullmatch(w.stem)),
                               key=lambda c: c["t"], reverse=True)
    return found


# Thresholds and models

def _saved_thresholds():
    try:
        saved = json.loads((MODELS / "thresholds.json").read_text())
        return saved if isinstance(saved, dict) else {}
    except (OSError, ValueError):
        return {}


def thresholds():
    """{phrase: {"value", "pinned" (a WAKE_THRESHOLD_<PHRASE> setting overrides the file),
    "effective" (what benji.wakeword uses: bare Benji never below Hey Benji)}}."""
    saved, env = _saved_thresholds(), settings.env_values()
    out = {}
    for phrase, default in DEFAULT_THRESHOLDS.items():
        pinned = env.get(f"WAKE_THRESHOLD_{phrase.upper()}") or None
        try:
            value = float(pinned if pinned is not None else saved.get(phrase, default))
        except (TypeError, ValueError):
            value = default
        out[phrase] = {"value": round(value, 3), "pinned": pinned is not None, "default": default}
    for phrase in out:
        out[phrase]["effective"] = out[phrase]["value"]
    out["benji"]["effective"] = max(out["benji"]["value"], out["hey_benji"]["value"])
    return out


def set_threshold(phrase, value):
    if phrase not in DEFAULT_THRESHOLDS:
        raise Problem(400, "Only hey_benji and benji have a threshold here (Hey Jarvis's is the "
                           "Wake word sensitivity setting).")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Problem(400, '"value" must be a number.')
    low, high = THRESHOLD_RANGE
    if not low <= value <= high:
        raise Problem(400, f"The threshold goes from {low} to {high}.")
    MODELS.mkdir(parents=True, exist_ok=True)
    saved = _saved_thresholds()
    saved[phrase] = round(float(value), 3)
    tmp = MODELS / f".thresholds.json.{os.getpid()}"
    tmp.write_text(json.dumps(saved, indent=2) + "\n")
    os.replace(tmp, MODELS / "thresholds.json")  # benji.wakeword reads it within seconds
    log.info("wake threshold for %s set to %.3f", phrase, value)
    return thresholds()


def models():
    """{phrase: {"installed", "t", "previous"}} for the Benji models."""
    out = {}
    for phrase in DEFAULT_THRESHOLDS:
        path, prev = MODELS / f"{phrase}.onnx", MODELS / f"{phrase}.prev.onnx"
        out[phrase] = {"installed": path.is_file(),
                       "t": path.stat().st_mtime if path.is_file() else None,
                       "previous": prev.is_file()}
    return out


def hey_jarvis_threshold():
    value = settings.env_values().get("WAKE_THRESHOLD") or settings.BY_KEY["WAKE_THRESHOLD"]["default"]
    try:
        return float(value)
    except ValueError:
        return float(settings.BY_KEY["WAKE_THRESHOLD"]["default"])


def latest_report():
    try:
        report = json.loads(report_path().read_text())
        return report if isinstance(report, dict) else None
    except (OSError, ValueError):
        return None


# Recording

class Recorder:
    """One recording at a time, through the voice hooks, ending on its own after the phrase."""

    def __init__(self):
        self.phrase = None  # the phrase being recorded, None when not
        self._stop = asyncio.Event()

    def stop(self):
        if self.phrase is None:
            return False
        self._stop.set()
        return True

    async def _listen(self, client):
        """Wait for the phrase to be said and finished (or the stop button, or the limit)."""
        started, levels, speech, quiet_since = time.monotonic(), [], 0, None
        stop = asyncio.create_task(self._stop.wait())
        try:
            while True:
                now = time.monotonic()
                if self._stop.is_set() or now - started >= MAX_SECONDS:
                    return
                if not speech and now - started >= START_SECONDS:
                    return
                get = asyncio.create_task(client.get())
                done, _ = await asyncio.wait({get, stop}, timeout=LEVEL_TIMEOUT,
                                             return_when=asyncio.FIRST_COMPLETED)
                if get not in done:
                    get.cancel()
                    if stop in done:
                        return
                    raise Problem(503, "The voice process stopped sending audio.")
                message = get.result()
                if message is None:
                    raise Problem(503, "The panel is shutting down.")
                if message.get("type") == "hooks" and not message.get("live"):
                    raise Problem(503, "Benji's voice process went away while recording.")
                if message.get("type") != "level":
                    continue
                levels.append(message["rms"])
                floor = min(levels)
                loud = message["rms"] > max(SPEECH_RMS, floor * SPEECH_OVER_FLOOR)
                if loud:
                    speech, quiet_since = speech + 1, None
                elif speech >= 2:
                    quiet_since = quiet_since or now
                    if now - quiet_since >= END_QUIET_SECONDS:
                        return
        finally:
            stop.cancel()

    async def record(self, hub, phrase):
        """Record phrase: the saved clip, or raises Problem."""
        _phrase(phrase)
        if self.phrase is not None:
            raise Problem(409, f"Already recording {PHRASES[self.phrase]['label']!r}.")
        if not hub.live:
            raise Problem(409, "Benji's voice process isn't running with the voice hooks, so "
                               "there's no mic to record from. Start or restart it on the Home "
                               "page.")
        self.phrase = phrase
        self._stop.clear()
        client = hub.subscribe()
        result = None
        try:
            if not await hooks.record(True):
                raise Problem(503, "Couldn't start recording in the voice process.")
            await self._listen(client)
        finally:
            hub.unsubscribe(client)
            result = await asyncio.shield(hooks.record(False))
            self.phrase = None
        if result is None:
            raise Problem(503, "Couldn't get the recording from the voice process.")
        pcm, scores = result
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.int16)
        if hub.muted:
            raise Problem(409, "The mic is muted, so nothing was recorded. Unmute it on the Home "
                               "page.")
        clip = trim(samples)
        if clip is None:
            raise Problem(422, "Didn't hear anything, so nothing was saved. Press Record and "
                               "say the phrase within a few seconds.")
        return await asyncio.to_thread(save, phrase, clip, scores)


# Retraining

class Retrain:
    """The one retrain allowed at a time, its output, and the streams following it."""

    def __init__(self):
        self.running = False
        self.phrases = []
        self.current = None
        self.started = self.ended = None
        self.lines = deque(maxlen=RETRAIN_LINES)
        self.results = []  # {"phrase", "exit", "summary"} per phrase run
        self._streams = set()

    def state(self, lines=200):
        return {"available": retrain_command().is_file() and os.access(retrain_command(), os.X_OK),
                "command": str(retrain_command()), "running": self.running,
                "phrases": self.phrases, "current": self.current, "started": self.started,
                "ended": self.ended, "results": self.results,
                "lines": list(self.lines)[-lines:] if lines else [], "report": latest_report()}

    def subscribe(self):
        stream = asyncio.Queue(maxsize=RETRAIN_LINES)
        self._streams.add(stream)
        return stream

    def unsubscribe(self, stream):
        self._streams.discard(stream)

    def _emit(self, message):
        for stream in self._streams:
            if stream.full():
                stream.get_nowait()
            stream.put_nowait(message)

    def _line(self, text):
        text = reports.mask(text)
        self.lines.append(text)
        self._emit({"type": "line", "line": text})

    def start(self, which):
        """The phrases to retrain for which (a phrase, or "all"); raises Problem."""
        phrases = list(DEFAULT_THRESHOLDS) if which == "all" else [which]
        if phrases[0] not in DEFAULT_THRESHOLDS:
            raise Problem(400, "Retrain hey_benji, benji or all.")
        if self.running:
            raise Problem(409, "A retrain is already running: wait for it to finish.")
        if not self.state(lines=0)["available"]:
            raise Problem(503, f"The trainer isn't installed yet: {retrain_command()} doesn't "
                               "exist.")
        self.running, self.phrases, self.results = True, phrases, []
        self.started, self.ended = time.time(), None
        self.lines.clear()
        return phrases

    async def run(self):
        try:
            for phrase in self.phrases:
                self.current = phrase
                self._line(f"== retrain --phrase {phrase}")
                self.results.append(await self._one(phrase))
        finally:
            self.running, self.current, self.ended = False, None, time.time()
            self._emit({"type": "done", **self.state(lines=0)})

    async def _one(self, phrase):
        summary, last = None, None
        try:
            process = await asyncio.create_subprocess_exec(
                str(retrain_command()), "--phrase", phrase, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=TRAINER,
                env={**os.environ, "PYTHONUNBUFFERED": "1"}, limit=1 << 20)
        except OSError as e:
            self._line(f"Couldn't start it: {e}")
            return {"phrase": phrase, "exit": -1, "summary": None}
        try:
            while line := await process.stdout.readline():
                text = line.decode(errors="replace").rstrip()
                if text:
                    last = text
                    self._line(text)
            code = await process.wait()
        finally:
            if process.returncode is None:  # the panel is shutting down
                process.kill()
                await process.wait()
        try:
            summary = json.loads(last) if last else None
        except ValueError:
            summary = None
        self._line(f"== exit {code}")
        return {"phrase": phrase, "exit": code,
                "summary": summary if isinstance(summary, dict) else None}


def listing(hub, recorder, retrain):
    """Everything the Wake word page shows."""
    found, limits, installed = clips(), thresholds(), models()
    phrases = []
    for phrase, spec in PHRASES.items():
        entry = {"id": phrase, "label": spec["label"], "target": spec["target"],
                 "wake": spec["wake"], "count": len(found[phrase])}
        if phrase in limits:
            entry.update(threshold=limits[phrase], model=installed[phrase])
        phrases.append(entry)
    return {"phrases": phrases, "clips": [c for phrase in PHRASES for c in found[phrase]],
            "hey_jarvis_threshold": hey_jarvis_threshold(), "live": hub.live,
            "muted": hub.live and hub.muted, "recording": recorder.phrase,
            "retrain": retrain.state()}
