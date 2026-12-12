"""Wake word thresholds and training data from the Improve page's reports.

A false_wake or missed_wake report keeps the last 30 s of mic audio, which also has the owner
reporting it in it, so only a cut of it is labelled data:
- false_wake: the 2 s up to where the wake fired (from the report's "wakes"), a negative;
- missed_wake: each "Hey Benji" or "Benji" Whisper hears before the wake that finally worked
  (voice.save_report leaves that one out of the score timeline, so its end is the cut-off) and
  that no wake fired on, a positive for the phrase said.

Cuts are made once and kept in data/wake-cuts/<label>/<cut id>.{wav,json}, label hey_benji,
benji or not_wake: the same layout as data/wake-clips, so ~/benji-wakeword's retrain reads them
as extra clips, skipping any whose .json says "use": false (the Improve page's toggle).
data/wake-cuts/index.json has what Whisper heard in each report, why a report couldn't be cut,
and the owner's toggles, so a cut made again keeps them.

The Improve page's suggested thresholds come from every cut in use plus the Wake word page's
clips, all scored again with the models installed now (Tuning, in a thread). That run, cutting
new reports included, happens only when the owner presses the page's button for it; the latest
result is kept in data/wake-cuts/tuning.json, so it outlives a panel restart, and the page says
when the clips, cuts, reports or models have changed since.

Doesn't import benji.config or benji.wakeword (the panel must work while .env is broken).
"""

import json
import logging
import os
import re
import threading
import time
import wave

import numpy as np

from benji import events, memtrim
from benji.panel import reports, wake

log = logging.getLogger("benji.panel")

KINDS = ("false_wake", "missed_wake")
LABELS = ("hey_benji", "benji", "not_wake")
CUT_VERSION = 1  # made again (Whisper's words kept) when the rules below change
RATE = events.SAMPLE_RATE
WHISPER_MODEL = "small.en"  # on the CPU: the GPU is the voice process's
WHISPER_THREADS = 4

# A false wake: the model sees about 2 s of audio up to the block it fires on.
FALSE_BEFORE = 2.0
FALSE_AFTER = 0.2
FALSE_MIN_BEFORE = 1.5  # less audio than this before the wake: not enough of it to cut
# A missed attempt: the words with what the Wake word page keeps around a clip.
ATTEMPT_BEFORE = wake.PAD_BEFORE
ATTEMPT_AFTER = wake.PAD_AFTER
HEY_GAP = 0.6  # "hey" this close before "Benji" makes it "Hey Benji"
HEARD_WITHIN = 1.5  # a wake firing this soon after the word heard it
_BENJI = {"benji", "benjy", "benjie", "benjee", "benjey"}  # how Whisper may spell it
_HEY = {"hey", "hi", "ok", "okay"}
_WAKE_START = re.compile(r"(?:(?:hey|hi|ok|okay) )?(?:benji|benjy|benjie|jarvis)\b")
_CUT_ID = re.compile(r"(\d{8}-\d{6}-[a-z_]+(?:-\d+)?)-cut(\d+)")

# Scoring: each clip or cut with quiet before it (so the model's 2 s window is all there) and
# after (so a late peak is seen), fed in blocks as the voice loop does.
SCORE_BEFORE = 2.0
SCORE_AFTER = 0.5
QUIET_NOISE = 30  # int16 standard deviation of the quiet: a mic's noise floor, not silence

# Choosing thresholds. Live, a wake fires when either model reaches its threshold, and bare
# "Benji" never needs less than "Hey Benji", so the two are chosen together on a grid.
# Not below the trainer's floors (bwk/retrain.py THRESHOLD_FLOOR): those keep false accepts
# on hours of everyday audio down, which reports and clips say nothing about.
FLOORS = {"hey_benji": 0.5, "benji": 0.6}
CEILING = wake.THRESHOLD_RANGE[1]
STEP = 0.01
# The cost of a pair is the share of positives missed plus FALSE_WAKE_COST times the share of
# negatives that would wake it. A false wake is worse: Benji mostly listens while the owner is
# asleep or busy, when a chime and a reply out of nowhere wakes or interrupts them, where a miss
# only means saying it again. Shares, not counts, so it doesn't matter how many clips of each
# kind there are. Among pairs that cost the same, the one whose neighbours (SMOOTH steps either
# way) cost least on average is kept, so a small drift in scores doesn't tip it, then the
# higher one.
FALSE_WAKE_COST = 3.0
SMOOTH = 2
MIN_POSITIVES = 5  # per phrase
MIN_NEGATIVES = 5

_lock = threading.RLock()  # the index and the cut files


def cuts_dir():
    return reports.DATA / "wake-cuts"


def _index_path():
    return cuts_dir() / "index.json"


def _result_path():
    return cuts_dir() / "tuning.json"


def _read_index():
    try:
        index = json.loads(_index_path().read_text())
        if isinstance(index, dict):
            index.setdefault("reports", {})
            index.setdefault("choices", {})
            return index
    except (OSError, ValueError):
        pass
    return {"reports": {}, "choices": {}}


def _private_dir(folder):
    """folder, made owner-only like data/reports: cuts are bits of the same audio."""
    for d in (cuts_dir(), folder):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(d, 0o700)


def _write_json(path, data):
    _private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(data, indent=1) + "\n")
    os.replace(tmp, path)


def _read_wav(path):
    with wave.open(str(path)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.int16)


def _write_wav(path, samples):
    _private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.tmp")  # whole or not there: the trainer may be reading
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f, wave.open(f, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
        w.writeframes(samples.astype("<i2").tobytes())
    os.replace(tmp, path)


# Cutting

def _word(text):
    """A Whisper word as plain lower case ("Benji's," -> "benji")."""
    words = re.sub(r"[^a-z ]+", " ", text.lower().replace("'", " ")).split()
    return words[0] if words else ""


def _offset(report, duration, t):
    """Where time t is in the report's audio, which ends when the report was saved."""
    return duration - (report["t"] - t)


def _by_voice(report):
    ctx = report.get("context") or {}
    return bool(ctx.get("prompt")) or (report.get("note") or "").startswith("Said to ")


def _heard(words, start, end):
    return " ".join(w for s, e, w in words if e > start and s < end).strip()


def _false_wake(report, duration, words):
    """The cut of a false_wake report: ([cut], None) or ([], why not)."""
    ctx = report.get("context") or {}
    wakes = [w for w in ctx.get("wakes") or []
             if report["t"] - w.get("t", 0) <= reports.RECENT_SECONDS]
    if _by_voice(report) and wakes:
        said = " ".join(_word(w) for w in (ctx.get("prompt") or "").split())
        if _WAKE_START.match(said):
            wakes = wakes[:-1]  # "Hey Benji, false wake": that wake was the report's own
    wakes = [w for w in wakes if not w.get("ignored")]
    if not wakes:
        return [], (f"No wake word fired in the {reports.RECENT_SECONDS // 60} minutes before "
                    "this report.")
    wake_ = wakes[-1]
    at = _offset(report, duration, wake_["t"])
    if at < FALSE_MIN_BEFORE:
        ago = report["t"] - wake_["t"]
        return [], (f"The wake was {ago:.0f} s before the report, and only the last "
                    f"{duration:.0f} s of audio were kept.")
    start, end = max(0.0, at - FALSE_BEFORE), min(duration, at + FALSE_AFTER)
    heard = _heard(words, start, end)
    flag = None
    if {_word(w) for w in heard.split()} & (_BENJI | {"jarvis"}):
        flag = (f'Whisper heard "{heard}" here. If that was you calling Benji, it isn\'t a '
                "false wake: listen before using it.")
    return [{"role": "negative", "label": "not_wake", "start": round(start, 2),
             "end": round(end, 2), "phrase": wake_.get("phrase"),
             "score": wake_.get("score"), "source": wake_.get("source"), "heard": heard,
             "flag": flag}], None


def _missed_wake(report, duration, words):
    """The cuts of a missed_wake report: ([cut, ...], None) or ([], why not)."""
    ctx = report.get("context") or {}
    cutoff = duration
    if _by_voice(report):
        # The wake that worked (and the "missed wake" after it) is left out of the timeline,
        # which is in whole seconds: it ends up to a second before WAKE_LEAD_SECONDS before
        # that wake, so up to 2.5 s before it, and the word that worked starts after that.
        scores = ctx.get("wake_scores") or []
        if not scores:
            return [], "There's no wake score timeline to tell when the wake that worked was."
        cutoff = min(duration, _offset(report, duration, scores[-1]["t"] + 1))
    fired = [_offset(report, duration, w["t"]) for w in ctx.get("wakes") or []]
    cuts, jarvis = [], False
    for i, (start, end, text) in enumerate(words):
        word = _word(text)
        jarvis = jarvis or (word == "jarvis" and start < cutoff)
        if word not in _BENJI or start >= cutoff:
            continue
        if any(end - 0.3 <= at <= end + HEARD_WITHIN for at in fired):
            continue  # a wake fired on this one
        label, first = "benji", start
        if i and _word(words[i - 1][2]) in _HEY and start - words[i - 1][1] <= HEY_GAP:
            label, first = "hey_benji", words[i - 1][0]
        cut_start = max(0.0, first - ATTEMPT_BEFORE)
        cut_end = min(duration, end + ATTEMPT_AFTER)
        cuts.append({"role": "positive", "label": label, "start": round(cut_start, 2),
                     "end": round(cut_end, 2), "phrase": label, "score": None, "source": None,
                     "heard": _heard(words, first, end), "flag": None})
    if cuts:
        return cuts, None
    if jarvis:
        return [], ('Whisper heard "Hey Jarvis", the wake word then, so there\'s nothing in it '
                    "for the Benji models.")
    return [], "Whisper didn't hear \"Benji\" before the wake that worked."


def plan(report, duration, words):
    """What to cut from a report with duration s of audio, given what Whisper heard in it
    (words: [(start, end, text)]): ([cut, ...], None), or ([], why it can't be cut)."""
    if report["kind"] == "false_wake":
        return _false_wake(report, duration, words)
    return _missed_wake(report, duration, words)


_whisper = None


def _transcribe(samples):
    """[(start, end, word)] of what Whisper hears in int16 samples. No hotwords: told to expect
    "Benji", it hears it in anything."""
    global _whisper
    if _whisper is None:
        from faster_whisper import WhisperModel
        _whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8",
                                cpu_threads=WHISPER_THREADS)
    segments, _ = _whisper.transcribe(samples.astype(np.float32) / 32768, language="en",
                                      beam_size=1, vad_filter=True,
                                      condition_on_previous_text=False, word_timestamps=True)
    return [(round(w.start, 2), round(w.end, 2), w.word.strip())
            for s in segments for w in (s.words or [])]


def _remove_cuts(cut_ids):
    for cut_id in cut_ids:
        for label in LABELS:
            for suffix in (".wav", ".json"):
                (cuts_dir() / label / f"{cut_id}{suffix}").unlink(missing_ok=True)


def _wake_reports():
    return [r for r in reports.listing() if r["kind"] in KINDS]


def _cut_one(report, entry, progress):
    """Cut report (Whisper first, unless entry, its index entry, has its words already): its
    new index entry."""
    rid = report["id"]
    path = reports.audio_path(rid)
    if path is None:
        cuts_, problem, words = [], "This report has no audio.", None
    else:
        samples = _read_wav(path)
        duration = len(samples) / RATE
        words = entry.get("words")
        if words is None:
            progress(f"Listening to the {report['kind'].replace('_', ' ')} report from "
                     f"{time.strftime('%b %-d, %H:%M', time.localtime(report['t']))}")
            words = [list(w) for w in _transcribe(samples)]
        cuts_, problem = plan(report, duration, [tuple(w) for w in words])
    with _lock:
        choices = _read_index()["choices"]
        _remove_cuts(entry.get("cuts", []))
        ids = []
        for n, cut in enumerate(cuts_, 1):
            cut_id = f"{rid}-cut{n}"
            meta = {"id": cut_id, "report": rid, "kind": report["kind"], "t": report["t"],
                    **cut, "use": choices.get(cut_id, cut["flag"] is None)}
            folder = cuts_dir() / cut["label"]
            _write_wav(folder / f"{cut_id}.wav",
                       samples[int(cut["start"] * RATE):int(cut["end"] * RATE)])
            _write_json(folder / f"{cut_id}.json", meta)
            ids.append(cut_id)
    return {"version": CUT_VERSION, "cuts": ids, "problem": problem, "words": words}


def sync(progress=lambda text: None):
    """Cut every wake report not cut yet (or cut by older rules), and drop the cuts of deleted
    reports. Returns how many were cut."""
    wanted = {r["id"]: r for r in _wake_reports()}
    with _lock:
        index = _read_index()
        for rid in [rid for rid in index["reports"] if rid not in wanted]:
            _remove_cuts(index["reports"].pop(rid).get("cuts", []))
        _write_json(_index_path(), index)
    todo = [r for rid, r in wanted.items()
            if (index["reports"].get(rid) or {}).get("version") != CUT_VERSION]
    for report in sorted(todo, key=lambda r: r["t"]):
        entry = index["reports"].get(report["id"]) or {}
        try:
            entry = _cut_one(report, entry, progress)
        except Exception as e:
            log.exception("couldn't cut report %s", report["id"])
            entry = {"version": CUT_VERSION, "cuts": [], "problem": f"Couldn't cut it: {e}",
                     "words": None}
        with _lock:
            fresh = _read_index()  # the owner may have toggled a cut meanwhile
            fresh["reports"][report["id"]] = entry
            _write_json(_index_path(), fresh)
    return len(todo)


def cut_path(cut_id):
    """A cut's WAV, or None."""
    if not _CUT_ID.fullmatch(cut_id):
        return None
    for label in LABELS:
        path = cuts_dir() / label / f"{cut_id}.wav"
        if path.is_file():
            return path
    return None


def _cut_meta(path):
    try:
        meta = json.loads(path.with_suffix(".json").read_text())
        return meta if isinstance(meta, dict) else None
    except (OSError, ValueError):
        return None


def cuts():
    """Every cut, oldest report first."""
    found = []
    for label in LABELS:
        folder = cuts_dir() / label
        for wav in sorted(folder.glob("*.wav")) if folder.is_dir() else []:
            meta = _cut_meta(wav)
            if meta and _CUT_ID.fullmatch(wav.stem):
                found.append(meta)
    return sorted(found, key=lambda c: (c["t"], c["id"]))


def problems():
    """{report id: why it couldn't be cut}."""
    return {rid: e["problem"] for rid, e in _read_index()["reports"].items() if e.get("problem")}


def set_use(cut_id, use):
    """Use a cut for thresholds and training, or don't. The cut, or None if there's none."""
    if not isinstance(use, bool):
        raise wake.Problem(400, '"use" must be true or false.')
    path = cut_path(cut_id)
    if path is None:
        return None
    with _lock:
        meta = _cut_meta(path)
        if meta is None:
            return None
        meta["use"] = use
        _write_json(path.with_suffix(".json"), meta)
        index = _read_index()
        index["choices"][cut_id] = use
        _write_json(_index_path(), index)
    return meta


# Scoring

def _model_files():
    return {p: wake.MODELS / f"{p}.onnx" for p in wake.DEFAULT_THRESHOLDS}


def _stamp(path):
    try:
        st = path.stat()
        return [str(path), st.st_mtime_ns, st.st_size]
    except OSError:
        return [str(path), None]


def signature():
    """Changes whenever a clip, cut, toggle, wake report or model does."""
    files = [_stamp(p) for p in _model_files().values()]
    for root in (wake.clips_dir(), cuts_dir()):
        for label in LABELS:
            folder = root / label
            if folder.is_dir():
                files += [_stamp(p) for p in sorted(folder.iterdir())
                          if p.suffix in (".wav", ".json") and not p.name.startswith(".")]
    try:
        report_ids = sorted(p.name for p in (reports.DATA / "reports").iterdir())
    except OSError:
        report_ids = []
    return json.dumps([files, report_ids])


class Scorer:
    """The installed Benji models, scoring a clip as the voice loop would hear it."""

    def __init__(self):
        from openwakeword.model import Model
        files = _model_files()
        missing = [p for p, path in files.items() if not path.is_file()]
        if missing:
            raise FileNotFoundError(f"no {', '.join(missing)} model installed")
        self._model = Model(wakeword_models=[str(p) for p in files.values()],
                            inference_framework="onnx")

    def __call__(self, samples):
        """{phrase: highest score} for int16 samples."""
        state = np.random.get_state()  # reset() fills its buffers with random noise
        np.random.seed(0)
        self._model.reset()
        np.random.set_state(state)
        rng = np.random.default_rng(0)
        quiet = lambda s: rng.normal(0, QUIET_NOISE, int(s * RATE)).astype(np.int16)
        x = np.concatenate([quiet(SCORE_BEFORE), samples, quiet(SCORE_AFTER)])
        best = {}
        for i in range(0, len(x) - events.BLOCK + 1, events.BLOCK):
            for name, score in self._model.predict(x[i:i + events.BLOCK]).items():
                best[name] = max(best.get(name, 0.0), float(score))
        return {name: round(score, 4) for name, score in best.items()}


def samples():
    """Everything thresholds are chosen from: {"source": clip or cut, "id", "label", "role",
    "use", "path"}, every clip and cut (cuts the owner has turned off have "use" false)."""
    out = []
    for phrase, clips in wake.clips().items():
        for clip in clips:
            out.append({"source": "clip", "id": clip["id"], "label": phrase, "use": True,
                        "role": "negative" if phrase == "not_wake" else "positive",
                        "path": wake.clip_path(phrase, clip["id"])})
    for cut in cuts():
        if path := cut_path(cut["id"]):
            out.append({"source": "cut", "id": cut["id"], "label": cut["label"],
                        "role": cut["role"], "use": bool(cut.get("use")), "path": path})
    return out


def _wakes(scores, t_hey, t_bare):
    """Which of scores ((n, 2): hey_benji, benji) wake it at these thresholds."""
    return (scores[:, 0] >= t_hey) | (scores[:, 1] >= max(t_bare, t_hey))


def choose(positives, negatives):
    """The (hey_benji, benji) thresholds that best separate positives from negatives ((n, 2)
    score arrays), by the cost above."""
    grid = np.round(np.arange(FLOORS["hey_benji"], CEILING + STEP / 2, STEP), 2)
    n = len(grid)
    cost = np.full((n, n), np.nan)
    for i, t_hey in enumerate(grid):
        for j, t_bare in enumerate(grid):
            if t_bare < max(t_hey, FLOORS["benji"]) - 1e-9:
                continue
            missed = 1 - _wakes(positives, t_hey, t_bare).mean() if len(positives) else 0.0
            woke = _wakes(negatives, t_hey, t_bare).mean() if len(negatives) else 0.0
            cost[i, j] = missed + FALSE_WAKE_COST * woke
    best = None
    for i in range(n):
        for j in range(n):
            if np.isnan(cost[i, j]):
                continue
            near = cost[max(0, i - SMOOTH):i + SMOOTH + 1, max(0, j - SMOOTH):j + SMOOTH + 1]
            key = (round(cost[i, j], 9), round(float(np.nanmean(near)), 9), -i, -j)
            if best is None or key < best[0]:
                best = (key, float(grid[i]), float(grid[j]))
    return best[1], best[2]


def _array(items):
    return np.array([[s["scores"].get("hey_benji", 0.0), s["scores"].get("benji", 0.0)]
                     for s in items]).reshape(-1, 2)


def suggest(scored):
    """({"hey_benji", "benji"} thresholds, None), or (None, why not) without enough to go on.
    scored: the samples() in use, with "scores"."""
    positives = {p: sum(s["label"] == p for s in scored) for p in ("hey_benji", "benji")}
    negatives = sum(s["role"] == "negative" for s in scored)
    if min(positives.values()) < MIN_POSITIVES or negatives < MIN_NEGATIVES:
        return None, (f"Not enough to go on yet: it needs at least {MIN_POSITIVES} recordings "
                      f"of each phrase and {MIN_NEGATIVES} false wakes or not-the-wake-word "
                      "clips.")
    hey, bare = choose(_array([s for s in scored if s["role"] == "positive"]),
                       _array([s for s in scored if s["role"] == "negative"]))
    return {"hey_benji": hey, "benji": bare}, None


def result(scored, limits, suggested, note):
    """What the Improve page shows: the thresholds now and suggested, with the counts behind
    them. scored: the samples() in use, with "scores"; limits: wake.thresholds()."""
    now = (limits["hey_benji"]["effective"], limits["benji"]["effective"])
    then = suggested and (suggested["hey_benji"], suggested["benji"])
    out = {"cost": FALSE_WAKE_COST, "floors": FLOORS, "suggested": suggested, "note": note,
           "phrases": {}}
    for label in LABELS:
        items = [s for s in scored if s["label"] == label]
        scores = _array(items)
        entry = {"clips": sum(s["source"] == "clip" for s in items),
                 "cuts": sum(s["source"] == "cut" for s in items),
                 "woke_now": int(_wakes(scores, *now).sum()),
                 "woke_suggested": int(_wakes(scores, *then).sum()) if then else None}
        if label in limits:
            entry.update(current=limits[label]["value"], effective=limits[label]["effective"],
                         pinned=limits[label]["pinned"])
        out["phrases"][label] = entry
    return out


class Tuning:
    """The cutting and scoring, one run at a time in a thread when the owner asks for it, and
    its latest result (kept on disk)."""

    KEPT = ("source", "id", "label", "role", "scores")  # what's saved of each scored sample

    def __init__(self):
        self.running = False
        self.step = None
        self.error = None
        self.finished = None
        self._items = None  # the samples() in use, scored, from the latest run
        self._suggested = (None, None)
        self.scores = {}  # cut id -> scores, from the latest run
        self._signature = None
        self._cache = {}  # (model stamps, file stamp) -> scores
        self._lock = threading.Lock()
        self._load()

    def _load(self):
        """The latest result a run saved, if any."""
        try:
            saved = json.loads(_result_path().read_text())
            items, suggested = saved["items"], saved["suggested"]
            if not isinstance(items, (list, type(None))) or not isinstance(suggested, list):
                raise ValueError("not a saved result")
            self._items = None if items is None else [{k: i[k] for k in self.KEPT} for i in items]
            self._suggested = (suggested[0], suggested[1])
            self.scores = dict(saved.get("scores") or {})
            self._signature = saved.get("signature")
            self.finished = saved.get("finished")
            self.error = saved.get("error")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, IndexError) as e:
            log.warning("%s isn't usable (%s): the thresholds need working out again",
                        _result_path(), e)

    def _save(self):
        try:
            with _lock:
                _write_json(_result_path(), {
                    "items": [{k: i[k] for k in self.KEPT} for i in self._items or []]
                    if self._items is not None else None,
                    "suggested": list(self._suggested), "scores": self.scores,
                    "signature": self._signature, "finished": self.finished,
                    "error": self.error})
        except (OSError, TypeError, ValueError):
            log.exception("couldn't save the wake tuning result")

    def refresh(self):
        """Start a run (unless one is already going), as the owner asked; True either way."""
        sig = signature()
        with self._lock:
            if self.running:
                return True
            self.running, self.step, self.error = True, "Starting", None
        threading.Thread(target=self._run, args=(sig,), name="wake-tuning", daemon=True).start()
        return True

    def stale(self):
        """Whether the clips, cuts, reports or models have changed since the latest run."""
        return self.finished is not None and signature() != self._signature

    def _progress(self, text):
        self.step = text

    def _run(self, sig):
        try:
            if sync(self._progress):
                self._release_whisper()
                sig = signature()
            items = samples()
            models = tuple(tuple(_stamp(p)) for p in _model_files().values())
            scorer = None
            for n, item in enumerate(items):
                key = (models, tuple(_stamp(item["path"])))
                if key not in self._cache:
                    if scorer is None:
                        self.step = "Loading the wake word models"
                        scorer = Scorer()
                    self.step = f"Scoring {n + 1} of {len(items)} recordings"
                    self._cache[key] = scorer(_read_wav(item["path"]))
                item["scores"] = self._cache[key]
            live = {(models, tuple(_stamp(i["path"]))) for i in items}
            self._cache = {k: v for k, v in self._cache.items() if k in live}
            self._items = [i for i in items if i["use"]]
            self._suggested = suggest(self._items)
            self.scores = {i["id"]: i["scores"] for i in items if i["source"] == "cut"}
        except Exception as e:
            log.exception("working out the wake thresholds failed")
            self.error = str(e) or type(e).__name__
        finally:
            self._signature, self.finished = sig, time.time()
            if self._items is not None or self.error:
                self._save()
            self.running, self.step = False, None
            scorer = None
            memtrim.trim()  # the wake word models just used, and any Whisper sync loaded

    @staticmethod
    def _release_whisper():
        global _whisper
        _whisper = None  # about 0.5 GB, and new reports are rare
        memtrim.trim()  # else glibc keeps it: the panel stayed at 1.3 GB

    def result(self):
        if self._items is None:
            return None
        return result(self._items, wake.thresholds(), *self._suggested)

    def state(self):
        """What GET /api/wake/tuning answers."""
        found = cuts()
        for cut in found:
            cut["scores"] = self.scores.get(cut["id"])
        return {"running": self.running, "step": self.step, "error": self.error,
                "finished": self.finished, "stale": not self.running and self.stale(),
                "result": self.result(), "cuts": found, "problems": problems()}

    def apply(self):
        """Write the suggested thresholds to thresholds.json, as the Wake word page's slider
        does. Returns wake.thresholds()."""
        suggested = self._suggested[0]
        if self.running or not suggested:
            raise wake.Problem(409, "There are no suggested thresholds to apply yet.")
        limits = None
        for phrase in ("hey_benji", "benji"):
            limits = wake.set_threshold(phrase, suggested[phrase])
        return limits
