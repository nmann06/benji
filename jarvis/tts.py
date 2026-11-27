"""Text-to-speech with Piper. Run: python -m jarvis.tts "Some text" """

import logging
import math
import queue
import sys
import threading
import time

import numpy as np
import sounddevice as sd
from piper import PiperVoice, SynthesisConfig

from jarvis import config, events, mandarin

log = logging.getLogger(__name__)

_voice = None
_zh_voice, _zh_failed = None, 0.0  # the Mandarin voice, and when it last failed to load
_zh_lock = threading.Lock()
ZH_TAIL = 0.5  # seconds of quiet after a reply that ends in Mandarin
THINKING_AFTER = 0.5  # seconds of silence while waiting before the thinking sound starts
# Mixed speech: how much quiet is left at each end of a Mandarin run and next to it, and the
# pause between a run and the English round it.
EDGE_KEEP = 0.015
JOIN_GAP = 0.04
# The usual loudness (RMS of the speaking parts, 0 to 1) of the English voice at volume 1, which
# Mandarin is matched to when a sentence has no English before it to match.
ENGLISH_RMS = 0.2


def get_voice():
    # Loading the model takes a moment, so do it once and reuse it.
    global _voice
    if _voice is None:
        _voice = PiperVoice.load(str(config.PIPER_VOICE))
        if config.PIPER_VOICE_ZH.exists():  # in the background: English never waits for it
            threading.Thread(target=get_zh_voice, name="tts-mandarin", daemon=True).start()
    return _voice


def get_zh_voice():
    """The Mandarin voice, loaded on first use (get_voice starts that in the background), or
    None if it's missing or won't load; English carries on without it."""
    global _zh_voice, _zh_failed
    with _zh_lock:
        if _zh_voice is None and time.monotonic() - _zh_failed > 300:
            try:
                voice = PiperVoice.load(str(config.PIPER_VOICE_ZH))
                voice._chinese_phonemizer = mandarin.Phonemizer()  # g2pW, with tone sandhi
                list(voice.synthesize("你好", syn_config=SynthesisConfig()))  # warm up
                _zh_voice = voice
            except Exception as e:
                _zh_failed = time.monotonic()
                log.warning("Mandarin voice unavailable (%s): Chinese is left out of speech", e)
        return _zh_voice


def _active_rms(audio):
    """RMS of the speaking parts of audio (float, -1 to 1): frames within 20 dB of the loudest."""
    n = 441
    frames = audio[:len(audio) // n * n].reshape(-1, n)
    if not len(frames):
        return 0.0
    power = (frames ** 2).mean(axis=1)
    return float(math.sqrt(power[power >= power.max() / 100].mean()))


def _trim(audio, rate, start=True, end=True):
    """audio (int16) without the near-silence at its ends, bar EDGE_KEEP, faded so it can't click."""
    mag = np.abs(audio.astype(np.int32))
    loud = np.flatnonzero(mag > max(mag.max() * 0.02, 1))
    if not len(loud):
        return audio
    keep = int(EDGE_KEEP * rate)
    a, b = (max(loud[0] - keep, 0) if start else 0), (loud[-1] + keep + 1 if end else len(audio))
    audio = audio[a:b].astype(np.float32)
    fade = min(int(0.005 * rate), len(audio) // 2)
    if fade:
        ramp = np.linspace(0, 1, fade, dtype=np.float32)
        if start:
            audio[:fade] *= ramp
        if end:
            audio[-fade:] *= ramp[::-1]
    return audio.astype(np.int16)


def _resample(audio, rate, to):
    if rate == to:
        return audio
    from scipy.signal import resample_poly
    g = math.gcd(rate, to)
    out = resample_poly(audio.astype(np.float32), to // g, rate // g)
    return np.clip(out, -32768, 32767).astype(np.int16)


def _audio(text, voice, syn):
    """The speech for text as int16 arrays at voice's sample rate, as each is ready. English
    only, that is exactly what Piper makes. With Mandarin in it, each run goes to its own
    voice, the Mandarin run is matched to the English in loudness, and the dead air at the
    joins is trimmed so it runs together."""
    rate = voice.config.sample_rate
    if not mandarin.has_han(text):
        for c in voice.synthesize(text, syn_config=syn):
            yield c.audio_int16_array
        return
    runs = mandarin.split(text)
    zh = get_zh_voice() if any(is_zh for is_zh, _ in runs) else None
    if zh is None:
        runs = [r for r in runs if not r[0]]
    zh_syn = SynthesisConfig(length_scale=config.TTS_ZH_LENGTH_SCALE * config.TTS_LENGTH_SCALE,
                             volume=config.TTS_VOLUME)
    reference, spoke = ENGLISH_RMS * config.TTS_VOLUME, False
    for i, (is_zh, run) in enumerate(runs):
        try:
            if is_zh:
                parts = [c.audio_int16_array for c in zh.synthesize(run, syn_config=zh_syn)]
            else:
                parts = [c.audio_int16_array for c in voice.synthesize(run, syn_config=syn)]
        except Exception:
            log.exception("couldn't speak %r", run)
            continue
        if not parts:
            continue
        audio = np.concatenate(parts)
        if is_zh:
            audio = _resample(_trim(audio, zh.config.sample_rate), zh.config.sample_rate, rate)
            if (now := _active_rms(audio / 32768)):
                gain = min(reference / now, 32000 / max(np.abs(audio.astype(np.int32)).max(), 1))
                audio = (audio * gain).astype(np.int16)
        else:
            reference = _active_rms(audio / 32768) or reference
            audio = _trim(audio, rate, start=i > 0 and runs[i - 1][0], end=i < len(runs) - 1 and runs[i + 1][0])
        if spoke and (is_zh or runs[i - 1][0]):
            audio = np.concatenate([np.zeros(int(JOIN_GAP * rate), dtype=np.int16), audio])
        spoke = True
        yield audio


def synthesize(text):
    """Return (int16 samples, sample_rate) for text."""
    voice = get_voice()
    syn = SynthesisConfig(length_scale=config.TTS_LENGTH_SCALE, volume=config.TTS_VOLUME)
    chunks = list(_audio(text, voice, syn))
    audio = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)
    return audio, voice.config.sample_rate


def speak(text):
    """Synthesize text and play it, blocking until done. Returns seconds until sound starts."""
    start = time.perf_counter()
    first = speak_all([text])
    return first - start if first else 0.0


def _thinking_sound(rate):
    """One loop of the thinking sound: a soft two-note blip every 1.2 seconds."""
    t = np.arange(int(0.07 * rate)) / rate
    fade = np.minimum(1, np.minimum(t, t[::-1]) / 0.015)  # gentle edges so it doesn't click

    def note(freq):
        return np.sin(2 * np.pi * freq * t) * fade

    blip = np.concatenate([note(520), np.zeros(int(0.05 * rate)), note(660)])
    loop = np.concatenate([blip, np.zeros(int(1.2 * rate) - len(blip))])
    return (loop * 0.06 * config.TTS_VOLUME * 32767).astype(np.int16)


def speak_all(texts, stop=None, thinking=False, played=None, timing=None):
    """Speak each piece of text as it arrives from texts (any iterable, e.g. sentences still
    being written by Claude), blocking until the last is played or the stop event is set.
    Piper works a sentence at a time, so one sentence plays while the next is synthesized.
    Chinese characters in a text are spoken by the Mandarin voice (see _audio).
    With thinking, a soft sound plays whenever it has been waiting on texts for a moment (Claude
    thinking, a tool running). If played is a list, each text is added to it as it starts
    playing. timing (a latency.Turn), if given, is told when the first text came in ("text"),
    its first audio was ready ("synth") and should reach the speaker ("sound"). Returns the
    perf_counter time speech started, or None if nothing was said."""
    voice = get_voice()
    syn = SynthesisConfig(length_scale=config.TTS_LENGTH_SCALE, volume=config.TTS_VOLUME)
    chunks = queue.Queue()

    def produce():
        text = ""
        try:
            for text in texts:
                if timing:
                    timing.mark("text")
                for audio in _audio(text, voice, syn):
                    if timing:
                        timing.mark("synth")
                    chunks.put((text, audio))
            # A Mandarin word last has none of Piper's trailing quiet, and the room hears it a
            # little after it's written: without this its end was picked up as the owner's reply.
            if mandarin.has_han(text) and (runs := mandarin.split(text)) and runs[-1][0]:
                chunks.put((text, np.zeros(int(ZH_TAIL * voice.config.sample_rate), dtype=np.int16)))
        finally:
            chunks.put(None)

    threading.Thread(target=produce, daemon=True).start()
    first = None
    slice_ = voice.config.sample_rate // 10  # write 100 ms at a time so stop is quick
    hum = _thinking_sound(voice.config.sample_rate) if thinking else None
    hum_at, quiet_since = 0, time.perf_counter()
    with sd.OutputStream(samplerate=voice.config.sample_rate, channels=1, dtype="int16",
                         device=config.OUTPUT_DEVICE) as out:
        while not (stop and stop.is_set()):
            try:
                chunk = chunks.get(timeout=0.1)
            except queue.Empty:
                if hum is not None and time.perf_counter() - quiet_since >= THINKING_AFTER:
                    piece = hum[hum_at:hum_at + slice_]
                    out.write(piece.reshape(-1, 1))
                    hum_at = (hum_at + len(piece)) % len(hum)
                continue
            if chunk is None:
                break
            text, chunk = chunk
            if played is not None and (not played or played[-1] is not text):
                played.append(text)
            hum_at = 0  # the next wait starts the sound from the top
            if first is None:
                first = time.perf_counter()
                events.speaking(True)
                if timing:  # the sound card's buffer holds it back by about out.latency
                    timing.mark("sound", first + out.latency)
            for i in range(0, len(chunk), slice_):
                if stop and stop.is_set():
                    out.abort()  # cut off now rather than playing what's buffered
                    break
                out.write(chunk[i:i + slice_].reshape(-1, 1))
            quiet_since = time.perf_counter()
    if first is not None:
        events.speaking(False)
    return first


if __name__ == "__main__":
    text = " ".join(sys.argv[1:]) or "Good evening. All systems are operational."
    t0 = time.perf_counter()
    get_voice()
    load = time.perf_counter() - t0
    audio, rate = synthesize(text)
    synth = time.perf_counter() - t0 - load
    duration = len(audio) / rate
    print(f"model load {load:.2f}s, synthesis {synth:.2f}s for {duration:.2f}s of audio "
          f"(real-time factor {synth / duration:.2f})")
    sd.play(audio, rate, device=config.OUTPUT_DEVICE)
    sd.wait()
