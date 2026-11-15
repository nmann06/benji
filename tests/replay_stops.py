"""Replay saved stop-listening clips through the stop detector and score it.

Usage: python -m tests.replay_stops [--old] [-v] [clip ...]

Each clip in tests/stop_clips.json (audio in data/stop-clips/, copied there from
data/stop-listen-*.wav, which are overwritten daily) was heard while Jarvis talked. expect is
"stop" (the owner said stop, after "after" seconds if given), "ignore" (echo, the room) or
"either". sentences are when each sentence of the reply started playing in the clip, so
saying() is what was playing at the time. The real Vosk and Whisper models are used, so run
it on hyde (Whisper on the GPU takes a minute or so).

--old replays the stop code in git HEAD instead (saying() then is the whole reply, as it was
for local replies), for a before/after comparison. -v shows what the detector logged.
"""

import importlib.util
import json
import logging
import subprocess
import sys
import threading
import wave
from pathlib import Path
from unittest import mock

import numpy as np

from jarvis import audio, config

CLIPS = Path(__file__).with_name("stop_clips.json")
AUDIO = config.ROOT / "data" / "stop-clips"


def _head_voice():
    """jarvis/voice.py as it is in git HEAD, as a module."""
    source = subprocess.run(["git", "show", "HEAD:jarvis/voice.py"], cwd=config.ROOT,
                            capture_output=True, text=True, check=True).stdout
    spec = importlib.util.spec_from_loader("jarvis._voice_head", loader=None)
    module = importlib.util.module_from_spec(spec)
    exec(compile(source, "HEAD:jarvis/voice.py", "exec"), module.__dict__)
    return module


def load(clip):
    with wave.open(str(AUDIO / f"{clip}.wav")) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


def replay(voice, entry, old=False):
    """Feed entry's clip to voice._listen_for_stop. Returns the time in the clip (seconds)
    the stop was set at, or None."""
    samples, sentences = load(entry["clip"]), entry["sentences"]
    blocks = [samples[i:i + audio.BLOCK] for i in range(0, len(samples), audio.BLOCK)]
    stop, done, at = threading.Event(), threading.Event(), [0]

    def read(timeout=None):
        if stop.is_set() or at[0] >= len(blocks):
            done.set()
            return None
        at[0] += 1
        mic.captured = at[0] * audio.BLOCK / audio.SAMPLE_RATE
        return blocks[at[0] - 1]

    def playing():
        return [text for start, text in sentences if start <= mic.captured]

    mic = mock.Mock(read=read, captured=0.0)
    reply = " ".join(text for _, text in sentences)
    saying = (lambda: reply) if old else (lambda: " ".join(playing()[-2:]))
    with mock.patch.object(voice.config, "SAVE_STOP_AUDIO", False):  # don't overwrite clips
        voice._listen_for_stop(mic, stop, done, saying, lambda: reply)
    return round(mic.captured, 2) if stop.is_set() else None


def score(entry, at):
    """ok, false (stopped on echo or the room) or missed."""
    if entry["expect"] == "either":
        return "ok"
    if entry["expect"] == "ignore":
        return "ok" if at is None else "false"
    if at is None:
        return "missed"
    return "ok" if at >= entry.get("after", 0) else "false"


def main(argv):
    old, verbose = "--old" in argv, "-v" in argv
    wanted = [a for a in argv if not a.startswith("-")]
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING,
                        format="    %(name)s: %(message)s")
    if old:
        voice = _head_voice()
    else:
        from jarvis import voice
    entries = [e for e in json.loads(CLIPS.read_text()) if not wanted or e["clip"] in wanted]
    results = {}
    for entry in entries:
        at = replay(voice, entry, old)
        results[entry["clip"]] = result = score(entry, at)
        print(f"{entry['clip']}  expect {entry['expect']:6s}  "
              f"{'stopped at %5.2fs' % at if at is not None else 'not stopped    '}  "
              f"{result.upper() if result != 'ok' else 'ok':6s}  {entry['cause']}", flush=True)
    real = [e for e in entries if e["expect"] == "stop"]
    echo = [e for e in entries if e["expect"] == "ignore"]
    print(f"\n{'HEAD' if old else 'working tree'}: "
          f"real stops kept {sum(results[e['clip']] == 'ok' for e in real)}/{len(real)}, "
          f"false stops avoided {sum(results[e['clip']] == 'ok' for e in echo)}/{len(echo)}, "
          f"{sum(e['expect'] == 'either' for e in entries)} unclear")
    return 0 if all(r == "ok" for r in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
