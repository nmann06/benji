"""Voice hooks for the Benji Panel (docs/panel-api.md): what the voice loop is doing, kept and
published from inside the Benji process.

The voice loop calls the small functions below as things happen: voice state, every mic block
(kept for 30 s in memory, overwritten continuously), wake word scores, what stop detection
decided. Each wake word that fires is also saved to disk with the audio around it (WAKE_AUDIO).
A Unix socket (SOCKET, owner only) serves them to the panel, a separate process. One
JSON request line per connection:

    {"cmd": "subscribe"}              a status line, then state, level and muted lines as they come
    {"cmd": "status"}                 one status line
    {"cmd": "snapshot"}               a line with the context and "samples", then that many int16s
    {"cmd": "mute", "muted": true}    one status line
    {"cmd": "record", "on": true}     a recording line: a wake word clip starts (no wakes till off)
    {"cmd": "record", "on": false}    a recording line with "samples" and "peaks", then the int16s

Nothing here may ever break the voice loop. Every hook catches its own exceptions (logged, at
most once a minute each). The audio path takes no locks and never touches a socket: a message
goes on each client's bounded queue, the oldest dropping out if the client has fallen behind, and
the client's own thread sends it.

Doesn't import benji.config, audio or sounddevice, so the panel can use SOCKET while .env is broken.
"""

import json
import logging
import os
import socket
import threading
import time
import wave
from collections import deque
from datetime import datetime
from functools import wraps
from pathlib import Path

import numpy as np

log = logging.getLogger("benji.events")

SOCKET = Path(__file__).resolve().parent.parent / "data" / "voice-events.sock"
SAMPLE_RATE = 16000  # audio.SAMPLE_RATE and BLOCK; audio imports this module
BLOCK = 1280
BUFFER_SECONDS = 30
BUFFER_BLOCKS = BUFFER_SECONDS * SAMPLE_RATE // BLOCK

# Every wake word that fires is kept on disk: the mic from WAKE_AUDIO_BEFORE s before it to
# WAKE_AUDIO_AFTER s after (saved once that has passed, from the ring above), as <stem>.wav, with
# <stem>.json (score, phrase, whether it was ignored, what Benji heard). The oldest go once the
# folder is over WAKE_AUDIO_MAX_MB (1 GB: about 1600 wakes).
WAKE_AUDIO = SOCKET.parent / "wake-audio"
WAKE_AUDIO_BEFORE = 10
WAKE_AUDIO_AFTER = 10
WAKE_AUDIO_MAX_BYTES = int(os.getenv("WAKE_AUDIO_MAX_MB", "1024")) * 1024 * 1024
HEARD_WITHIN = 30  # a transcript this long after a wake is what was said after it

MAX_CONNECTIONS = 8
SEND_TIMEOUT = 2.0  # a client that takes longer than this to accept data is dropped
POLL_SECONDS = 0.05  # how often a client's thread looks at its queue
PING_SECONDS = 5.0
CLIENT_QUEUE = 256  # messages (about 20 s of levels)

_ring = deque(maxlen=BUFFER_BLOCKS)  # the mic's last 30 s, one array per block
# (time, score, threshold, phrase) per block fed to the models: the phrase closest to firing
_scores = deque(maxlen=BUFFER_BLOCKS)
_wakes = deque(maxlen=20)  # wake words that fired
_stops = deque(maxlen=50)  # what stop detection decided
_states = deque(maxlen=50)  # state changes

_state = "idle"
_before_speaking = None
_muted = False
_threshold = None  # the threshold of the phrase closest to firing in the latest block
_thresholds = None  # every wake phrase's threshold, {phrase: threshold}
_score = 0.0  # the latest wake score (of that phrase)
_phrase = None  # and that phrase
_whisper = None  # what Whisper heard in the stop check under way
_alarm_ringing = None  # callable set by start()
_started = None  # when start() ran; None: hooks not running, mic_block just hands blocks back

# A wake word clip being recorded for the Wake word page: the blocks so far (None: not
# recording), the highest score of each phrase while it was, and until when (monotonic) wakes
# are held off. That outlasts the recording a little, since the model fires late.
RECORD_MAX_SECONDS = 15
RECORD_GRACE_SECONDS = 1.0
_recording = None
_record_peaks = {}
_record_until = 0.0

_wake_timers = set()  # wake clips waiting for their WAKE_AUDIO_AFTER seconds

_clients = ()  # one deque per subscriber; replaced, never changed, so the audio path needn't lock
_lock = threading.Lock()  # connection threads only, never the audio path
_connections = 0
_server = None

_complained = {}


def _complain(name):
    now = time.monotonic()
    if now - _complained.get(name, -3600.0) >= 60:
        _complained[name] = now
        log.exception("voice hook %s failed (the voice loop carries on)", name)


def _safe(hook):
    @wraps(hook)
    def safe(*args, **kwargs):
        try:
            return hook(*args, **kwargs)
        except Exception:
            _complain(hook.__name__)
    return safe


def _publish(message):
    for client in _clients:
        client.append(message)


def _set(state):
    global _state
    _state = state
    t = time.time()
    _states.append({"state": state, "t": t})
    _publish({"type": "state", "state": state, "t": t})


@_safe
def set_state(state):
    """idle, listening or thinking (speaking is speaking())."""
    if state != _state:
        _set(state)


@_safe
def speaking(on):
    """Sound started or finished (benji.tts). An alert can talk over any state, so afterwards
    it goes back to the state before."""
    global _before_speaking
    if on and _state != "speaking":
        _before_speaking = _state
        _set("speaking")
    elif not on and _state == "speaking":
        _set(_before_speaking or "idle")


def _keep_listening():
    """Alarms are heard through mute: if it can't be told whether one is ringing, listen."""
    try:
        return bool(_alarm_ringing and _alarm_ringing())
    except Exception:
        _complain("alarm check")
        return True


def mic_block(block):
    """Every block the mic captures, from the audio callback, so it must be quick. Returns the
    block to use: the same one, or silence while muted (no alarm ringing)."""
    original = block
    try:
        if _started is None:
            return block
        if _muted and not _keep_listening():
            block = np.zeros_like(block)
        _ring.append(block)
        recording = _recording
        if recording is not None and len(recording) < RECORD_MAX_SECONDS * SAMPLE_RATE // BLOCK:
            recording.append(block)
        if _clients:
            x = block.astype(np.float32) / 32768
            _publish({"type": "level", "rms": round(float(np.sqrt(np.mean(x * x))), 4),
                      "peak": round(float(np.abs(x).max()), 4),
                      "wake_score": round(_score, 4), "wake_phrase": _phrase, "t": time.time()})
        return block
    except Exception:
        _complain("mic_block")
        return original


@_safe
def wake_score(score, threshold, phrase=None, scores=None):
    """The models' scores for one block: score and threshold of the phrase closest to firing
    (benji.wakeword's names: hey_benji, benji, hey_jarvis), and scores, {phrase: score}."""
    global _score, _threshold, _phrase
    _score, _threshold, _phrase = float(score), float(threshold), phrase
    _scores.append((time.time(), _score, _threshold, phrase))
    if _recording is not None:
        for name, s in (scores or {phrase: score}).items():
            _record_peaks[name] = max(float(s), _record_peaks.get(name, 0.0))


@_safe
def set_thresholds(thresholds):
    """Every wake phrase's threshold, as benji.wakeword has them now."""
    global _thresholds
    _thresholds = {k: float(v) for k, v in thresholds.items()}


@_safe
def wake_fired(score, phrase=None, threshold=None, source="model"):
    """A wake word fired: phrase, with score against threshold. source: model, or vosk (the
    stand-in for a Benji model that isn't installed; its score is just 1)."""
    wake = {"t": time.time(), "score": float(score), "ignored": None, "phrase": phrase,
            "threshold": None if threshold is None else float(threshold), "source": source}
    _wakes.append(wake)
    if _started is not None and WAKE_AUDIO_MAX_BYTES > 0:
        timer = threading.Timer(WAKE_AUDIO_AFTER, _save_wake_audio, args=(wake,))
        timer.daemon = True
        timer.name = "wake-audio"
        _wake_timers.add(timer)
        timer.start()


@_safe
def heard(text):
    """What the voice loop transcribed (empty: nothing intelligible): goes with the latest wake,
    if it's recent and hasn't got one yet, in its saved clip."""
    if _wakes and "heard" not in _wakes[-1] and time.time() - _wakes[-1]["t"] <= HEARD_WITHIN:
        _wakes[-1]["heard"] = text


def _save_wake_audio(wake):
    """In its timer thread: the clip around wake, then the oldest clips over the limit."""
    try:
        _wake_timers.discard(threading.current_thread())
        if _started is None:
            return
        keep = int((WAKE_AUDIO_BEFORE + WAKE_AUDIO_AFTER) * SAMPLE_RATE // BLOCK)
        blocks = _copy(_ring)[-keep:]
        if not blocks:
            return
        samples = np.concatenate(blocks)
        WAKE_AUDIO.mkdir(parents=True, exist_ok=True, mode=0o700)
        stem = f"{datetime.fromtimestamp(wake['t']):%Y%m%d-%H%M%S}-{wake['phrase'] or 'wake'}"
        for n in range(1, 100):
            name = stem if n == 1 else f"{stem}-{n}"
            try:
                fd = os.open(WAKE_AUDIO / f"{name}.wav", os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                             0o600)
                break
            except FileExistsError:
                continue
        else:
            return
        with os.fdopen(fd, "wb") as f, wave.open(f, "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(SAMPLE_RATE)
            w.writeframes(samples.astype("<i2").tobytes())
        seconds = len(samples) / SAMPLE_RATE
        meta = {**wake, "clip_seconds": round(seconds, 2),
                "wake_at_seconds": round(max(seconds - WAKE_AUDIO_AFTER, 0.0), 2)}
        fd = os.open(WAKE_AUDIO / f"{name}.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        prune_wake_audio()
    except Exception:
        _complain("wake audio")


def prune_wake_audio(limit=None):
    """Delete the oldest wake clips (each .wav with its .json) till the folder fits limit."""
    limit = WAKE_AUDIO_MAX_BYTES if limit is None else limit
    clips = {}
    for path in WAKE_AUDIO.glob("*"):
        if path.suffix in (".wav", ".json"):
            try:
                st = path.stat()
            except OSError:
                continue
            entry = clips.setdefault(path.stem, [0.0, 0, []])
            entry[0] = max(entry[0], st.st_mtime)
            entry[1] += st.st_size
            entry[2].append(path)
    total = sum(entry[1] for entry in clips.values())
    for _, size, paths in sorted(clips.values(), key=lambda e: e[0]):
        if total <= limit:
            break
        for path in paths:
            path.unlink(missing_ok=True)
        total -= size


def recording():
    """A wake word clip is being recorded (or just was): nothing it hears may wake Benji."""
    return time.monotonic() < _record_until


def record_start():
    global _recording, _record_peaks, _record_until
    _record_peaks = {}
    _recording = []
    _record_until = time.monotonic() + RECORD_MAX_SECONDS + RECORD_GRACE_SECONDS
    log.info("recording a wake word clip for the panel")


def record_stop():
    """(int16 samples recorded, {phrase: highest score while recording})."""
    global _recording, _record_until
    blocks, _recording = _recording, None
    _record_until = time.monotonic() + RECORD_GRACE_SECONDS
    samples = np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.int16)
    return samples, {k: round(v, 4) for k, v in _record_peaks.items()}


@_safe
def wake_ignored(why):
    """The wake word just fired, but the voice loop didn't act on it."""
    if _wakes:
        _wakes[-1]["ignored"] = why


@_safe
def whisper_heard(text):
    """What Whisper heard while checking a stop for echo: goes with the next stop_event."""
    global _whisper
    _whisper = text


@_safe
def stop_event(decision, vosk=None, phrase=None, score=None, wake_phrase=None):
    """What stop detection decided while Benji talked. decision: stopped, echo (Whisper heard
    Benji's own words), own_words (the stop phrase was in what Benji was saying), not_a_stop,
    wake_stopped ("Hey Benji" stopped it) or wake_own_name (ignored: Benji had said "Benji").
    wake_phrase: for those two, the wake phrase that fired."""
    global _whisper
    whisper, _whisper = _whisper, None
    _stops.append({"t": time.time(), "decision": decision, "vosk": vosk, "phrase": phrase,
                   "whisper": whisper, "wake_score": None if score is None else float(score),
                   "wake_phrase": wake_phrase})
    if decision == "wake_own_name" and _wakes:
        _wakes[-1]["ignored"] = "Benji had just said its own name"


def _copy(items):
    """A list of a deque another thread may be appending to."""
    for _ in range(5):
        try:
            return list(items)
        except RuntimeError:  # changed during the copy
            time.sleep(0.001)
    return []


def status():
    return {"type": "status", "state": _state, "muted": _muted, "started": _started,
            "threshold": _threshold, "thresholds": _thresholds, "recording": recording(),
            "pid": os.getpid(), "t": time.time()}


def audio():
    """The mic's last 30 s as int16 samples."""
    blocks = _copy(_ring)
    return np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.int16)


def context(samples=None):
    """Recent evidence, for a report: wake scores, wakes, stop decisions, state changes."""
    now = time.time()
    scores = [_score_row(row) for row in _copy(_scores) if now - row[0] <= BUFFER_SECONDS]
    per_second = {}  # the score closest to firing in each second, so it stays small
    for row in scores:
        if row["t"] not in per_second or _nearer(row, per_second[row["t"]]):
            per_second[row["t"]] = row
    peak = max(scores, key=_closeness, default=None)
    samples = audio() if samples is None else samples
    return {"t": now, "state": _state, "muted": _muted,
            "threshold": _threshold if peak is None else peak["threshold"],
            "thresholds": _thresholds, "started": _started,
            "peak_wake_score": None if peak is None else peak["score"],
            "peak_wake_phrase": None if peak is None else peak["phrase"],
            "wake_scores": [per_second[t] for t in sorted(per_second)],
            "wakes": _copy(_wakes),
            "stop_events": _copy(_stops)[-20:],
            "states": _copy(_states)[-20:],
            "mic_peak": round(int(np.abs(samples.astype(np.int32)).max()) / 32768, 4) if len(samples)
            else None}


def _score_row(row):
    t, score, threshold, phrase = (*row, None, None)[:4]  # tests may add (t, score)
    return {"t": int(t), "score": round(score, 4), "threshold": threshold, "phrase": phrase}


def _closeness(row):
    return row["score"] / row["threshold"] if row["threshold"] else row["score"]


def _nearer(row, other):
    return _closeness(row) > _closeness(other)


def snapshot(before=None):
    """(context, little-endian int16 PCM bytes), what the snapshot command sends the panel, for
    a report made inside Benji; None while the hooks aren't running. before: a time; wakes and
    wake scores from then on are left out."""
    if _started is None:
        return None
    samples = audio()
    ctx = context(samples)
    if before is not None:
        ctx["wakes"] = [w for w in ctx["wakes"] if w["t"] < before]
        ctx["wake_scores"] = [s for s in ctx["wake_scores"] if s["t"] < int(before)]
        peak = max(ctx["wake_scores"], key=_closeness, default=None)
        ctx["peak_wake_score"] = None if peak is None else peak["score"]
        ctx["peak_wake_phrase"] = None if peak is None else peak["phrase"]
        if peak is not None and peak["threshold"] is not None:
            ctx["threshold"] = peak["threshold"]
    return ctx, samples.astype("<i2").tobytes()


def set_muted(on):
    global _muted
    _muted = bool(on)
    log.info("mic %s from the panel", "muted" if _muted else "unmuted")
    _publish({"type": "muted", "muted": _muted, "t": time.time()})


def _send(conn, message):
    conn.sendall(json.dumps(message).encode() + b"\n")


def _stream(conn):
    """A subscriber: its queue is filled by _publish and sent from this thread."""
    global _clients
    client = deque(maxlen=CLIENT_QUEUE)
    with _lock:
        _clients = (*_clients, client)
    try:
        _send(conn, status())
        last = time.monotonic()
        while _server is not None:
            lines = []
            while client:
                lines.append(json.dumps(client.popleft()).encode() + b"\n")
            if not lines and time.monotonic() - last >= PING_SECONDS:
                lines.append(b'{"type": "ping"}\n')  # finds out when the client has gone
            if lines:
                conn.sendall(b"".join(lines))
                last = time.monotonic()
            time.sleep(POLL_SECONDS)
    finally:
        with _lock:
            _clients = tuple(c for c in _clients if c is not client)


def _request(conn):
    data = b""
    while b"\n" not in data:
        more = conn.recv(4096)
        if not more or len(data) > 4096:
            raise ValueError("no request line")
        data += more
    return json.loads(data.split(b"\n", 1)[0])


def _connection(conn):
    global _connections
    try:
        with conn:
            conn.settimeout(SEND_TIMEOUT)
            request = _request(conn)
            cmd = request.get("cmd")
            if cmd == "subscribe":
                _stream(conn)
            elif cmd == "status":
                _send(conn, status())
            elif cmd == "mute":
                set_muted(request.get("muted"))
                _send(conn, status())
            elif cmd == "record" and request.get("on"):
                record_start()
                _send(conn, {"type": "recording", "on": True})
            elif cmd == "record":
                samples, peaks = record_stop()
                _send(conn, {"type": "recording", "on": False, "samples": len(samples),
                             "rate": SAMPLE_RATE, "peaks": peaks})
                conn.sendall(samples.astype("<i2").tobytes())
            elif cmd == "snapshot":
                samples = audio()
                _send(conn, {"type": "snapshot", "samples": len(samples), "rate": SAMPLE_RATE,
                             "context": context(samples)})
                conn.sendall(samples.astype("<i2").tobytes())
            else:
                _send(conn, {"error": f"unknown command {cmd!r}"})
    except (OSError, ValueError, AttributeError) as e:
        log.debug("panel connection ended: %s", e)
    except Exception:
        log.exception("panel connection failed")
    finally:
        with _lock:
            _connections -= 1


def _serve(server):
    global _connections
    while True:
        try:
            conn, _ = server.accept()
        except OSError:
            if _server is not server:
                return
            time.sleep(0.5)
            continue
        with _lock:
            full = _connections >= MAX_CONNECTIONS
            if not full:
                _connections += 1
        if full:
            conn.close()
            continue
        threading.Thread(target=_connection, args=(conn,), name="events-client",
                         daemon=True).start()


@_safe
def start(alarm_ringing=None, path=None):
    """Start the hooks and the socket, once. alarm_ringing() says when mute must not apply."""
    global _alarm_ringing, _started, _server
    if _started is not None:
        return
    _alarm_ringing, _started = alarm_ringing, time.time()
    path = Path(path or SOCKET)
    path.parent.mkdir(exist_ok=True)
    # Bound under another name and moved into place, so it's never there without its mode and a
    # socket left by a crash doesn't matter.
    tmp = path.with_name(f"{path.name}.{os.getpid()}")
    tmp.unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(tmp))
    os.chmod(tmp, 0o600)
    server.listen(MAX_CONNECTIONS)
    os.replace(tmp, path)
    _server = server
    threading.Thread(target=_serve, args=(server,), name="events", daemon=True).start()
    log.info("voice hooks live on %s", path)


def stop():
    """Back to how it was before start() (tests: the running Benji just exits)."""
    global _alarm_ringing, _started, _server, _state, _before_speaking, _muted, _threshold, _score
    global _whisper, _phrase, _thresholds, _recording, _record_peaks, _record_until
    server, _server = _server, None
    if server is not None:
        server.close()
    for timer in list(_wake_timers):
        timer.cancel()
    _wake_timers.clear()
    _alarm_ringing = _started = _before_speaking = _threshold = _whisper = None
    _phrase = _thresholds = _recording = None
    _state, _muted, _score, _record_peaks, _record_until = "idle", False, 0.0, {}, 0.0
    for items in (_ring, _scores, _wakes, _stops, _states):
        items.clear()
