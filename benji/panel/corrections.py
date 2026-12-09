"""What the owner actually said on a misheard report (the Improve page), and what's made of it.

A correction is the owner's words for one voice turn in a report's context. Each one is kept
  - in the report (report["corrections"]), to show on the page;
  - in data/stt-fixes.json, which outlives the report. From all of them, derive() works out
    the fix-ups and hotwords benji.stt_fixes applies to every voice turn from then on;
  - with the report's audio, in data/stt-dataset/ for fine-tuning Whisper later
    (tools/finetune_whisper.py): that turn cut out of the 30 s, with the owner's words as its
    transcript. metadata.jsonl there is the Hugging Face "audiofolder" shape (file_name, text).

Finding the turn in the audio: the 30 s end when the report was saved (report["t"]). A turn's
recording ended when the voice loop went to "thinking" (the context's states, to the
millisecond), and was audio_s long (data/latency.jsonl). That's only roughly where it is (mic
blocks can go missing), so Whisper (small, on the CPU) transcribes the 30 s with word times,
and the run of words most like what was heard, or what the owner said, near there is cut out.
That leaves out Benji's own voice before and after.
"""

import json
import os
import re
import threading
import time
import wave
from collections import Counter
from datetime import datetime
from difflib import SequenceMatcher
from functools import cache
from pathlib import Path

import numpy as np

from benji import memtrim, stt_fixes
from benji.panel import reports

SAMPLE_RATE = 16000
MAX_SAID = 500
WORTH_TRYING = 300  # clips: about when a fine-tune is worth a try
MAX_HOTWORDS = 12
MAX_HOTWORD_CHARS = 150  # all of them: they go in front of every transcription
THINKING_WITHIN = 3.0  # a turn's "time" (speech end, to the second) to its "thinking" state
DRIFT = 2.0  # seconds a turn can be from where the clock puts it in the audio
ALIGN_MODEL = "small.en"  # finds the turn's words in the audio, with their times
MATCH_AT_LEAST = 0.6  # how like what was heard (0-1) the words found must be
OFF_PER_SECOND = 0.03  # less alike for each second away from where the clock puts the turn
SHORT_PER_WORD = 0.1  # and for each word fewer than the text
PAD_BEFORE, PAD_AFTER = 0.2, 0.3  # seconds of room around the words
CLIP_EDGE = 0.5  # seconds: a first word this near the start of the 30 s may have begun before

DICTIONARY = Path("/usr/share/dict/words")
WAKE_WORDS = {"benji", "benjy", "benjie", "jarvis", "hey"}
# What Whisper writes for noise and mumbles: never a whole fix-up, or every time it hears noise
# it would act on what the owner once meant.
STOCK = {"thank you", "thanks for watching", "thank you for watching", "thank you so much",
         "you", "bye", "bye bye", "oh", "okay", "um", "uh", "hmm", "so"}

_WORD = re.compile(r"[A-Za-z0-9']+")
_lock = threading.Lock()  # one change to the files at a time


class Unusable(Exception):
    """Why a turn can't go into the dataset (in plain words)."""


def _fixes_file():
    return reports.DATA / stt_fixes.FILE.name


def _dataset():
    return reports.DATA / "stt-dataset"


# Fix-ups and hotwords

@cache
def _dictionary():
    """Ordinary English words (lower case only, so not names), or an empty set if there's no
    word list, which makes every word ordinary: then nothing but whole fix-ups is made."""
    try:
        return frozenset(w for w in DICTIONARY.read_text(errors="replace").split()
                         if w.islower())
    except OSError:
        return frozenset()


def _ordinary(word):
    """An English word, a number or the wake word: one that can be in an ordinary sentence."""
    word = word.lower().strip("'")
    known = _dictionary()
    return (not known or word.isdigit() or word in WAKE_WORDS or word in known
            or word.split("'")[0] in known)


def derive(corrections, removed=()):
    """(fix-ups, hotwords) from every correction, newest last, less the removed ones
    ("whole:<heard>", "phrase:<heard>", "hotword:<word>").

    Only words Whisper got wrong count (a replacement): words cut off or left out are no
    mishearing. A whole fix-up needs two words or more, or one that isn't English, so a lone
    "stop" can never become something else. A phrase fix-up, which applies anywhere in a
    sentence, needs a word in what was heard that isn't English. Hotwords are the corrected
    words (with a word beside them, if only one) Whisper got wrong twice or more, and names
    (not in the dictionary) it got wrong once.
    """
    removed = set(removed)
    whole, phrase, spans, shown, names = {}, {}, Counter(), {}, {}
    for c in sorted(corrections, key=lambda c: c.get("t", 0)):
        heard = stt_fixes.words(stt_fixes.split_wake(c.get("heard") or "")[1])
        said_text = stt_fixes.split_wake(c.get("said") or "")[1].strip()
        said_words = _WORD.findall(said_text)
        said = [w.lower() for w in said_words]
        if not heard or not said or heard == said:
            continue
        changes = [op for op in SequenceMatcher(None, heard, said, autojunk=False).get_opcodes()
                   if op[0] == "replace"]
        if not changes:
            continue
        key = " ".join(heard)
        if (len(heard) > 1 or not _ordinary(heard[0])) and key not in STOCK:
            whole[key] = (said_text, whole.get(key, (None, 0))[1] + 1)
        for _, i1, i2, j1, j2 in changes:
            wrong, right = heard[i1:i2], " ".join(said_words[j1:j2])
            if len(wrong) <= 4 and not all(map(_ordinary, wrong)):
                key = " ".join(wrong)
                phrase[key] = (right, phrase.get(key, (None, 0))[1] + 1)
            if j2 - j1 == 1 and len(said) > 1:  # "wake" means little alone: "false wake"
                j1, j2 = (j1 - 1, j2) if j1 else (j1, j2 + 1)
            if j2 - j1 <= 3:
                span = " ".join(said_words[j1:j2])
                spans[span.lower()] += 1
                shown[span.lower()] = span
            names.update((w.lower(), w) for w in said_words[j1:j2] if not _ordinary(w))
    fixes = [{"kind": kind, "heard": heard, "said": said, "count": count}
             for kind, rules in (("whole", whole), ("phrase", phrase))
             for heard, (said, count) in sorted(rules.items())
             if f"{kind}:{heard}" not in removed]
    hotwords, seen = [], set()
    for word in [shown[w] for w, n in spans.most_common() if n >= 2] + list(names.values()):
        low = word.lower()
        if (low in seen or low in WAKE_WORDS or f"hotword:{low}" in removed
                or len(hotwords) >= MAX_HOTWORDS
                or sum(map(len, hotwords)) + len(word) > MAX_HOTWORD_CHARS):
            continue
        seen.add(low)
        hotwords.append(word)
    return fixes, hotwords


def _load_fixes():
    try:
        data = json.loads(_fixes_file().read_text())
    except (OSError, ValueError):
        data = {}
    return {"corrections": data.get("corrections") or [], "removed": data.get("removed") or []}


def _save_fixes(data):
    """Write the corrections and removals with what they make now; benji.stt_fixes picks the
    file up at the next turn."""
    data["fixes"], data["hotwords"] = derive(data["corrections"], data["removed"])
    _write_json(_fixes_file(), data)
    return data


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def remove_rule(kind, text):
    """Stop applying a fix-up (kind whole or phrase, text what's heard) or a hotword (kind
    hotword). ValueError if there's no such one in effect."""
    with _lock:
        data = _load_fixes()
        fixes, hotwords = derive(data["corrections"], data["removed"])
        if kind == "hotword":
            found = any(w.lower() == text.lower() for w in hotwords)
            key = f"hotword:{text.lower()}"
        else:
            found = any(f["kind"] == kind and f["heard"] == text for f in fixes)
            key = f"{kind}:{text}"
        if not found:
            raise ValueError("That isn't one of the fix-ups in effect.")
        data["removed"].append(key)
        _save_fixes(data)
    return summary()


# The dataset

def _manifest():
    return _dataset() / "metadata.jsonl"


def _rows():
    try:
        lines = _manifest().read_text().splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def _write_rows(rows):
    path = _manifest()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    os.replace(tmp, path)


def _clip_name(report_id, index):
    return f"clips/{report_id}-{index}.wav"


def _drop_clip(report_id, index):
    name = _clip_name(report_id, index)
    rows = _rows()
    if any(r.get("file_name") == name for r in rows):
        _write_rows([r for r in rows if r.get("file_name") != name])
    (_dataset() / name).unlink(missing_ok=True)


def _logged(turn):
    """The turn's row in data/latency.jsonl (reports before audio_s was in their turns)."""
    try:
        with open(reports.DATA / "latency.jsonl") as f:
            for line in f:
                if turn.get("time", "-") in line:
                    row = json.loads(line)
                    if row.get("time") == turn["time"] and row.get("heard") == turn.get("heard"):
                        return row
    except (OSError, ValueError):
        pass
    return None


def _read_audio(report_id):
    path = reports.audio_path(report_id)
    if path is None:
        raise Unusable("this report has no audio")
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")


def expected(report, turn, length):
    """(first, last second) where turn's recording should be in the report's audio, length
    samples long, by the clock. Unusable if it can't be in there.

    Only roughly: the 30 s are the mic's last blocks, and if any went missing after the turn
    (it happens), the turn is later in them than the clock says. So cut() looks for the words."""
    try:
        spoke = datetime.fromisoformat(turn["time"]).timestamp()
    except (KeyError, TypeError, ValueError):
        raise Unusable("the turn has no time") from None
    seconds = turn.get("audio_s") or (_logged(turn) or {}).get("audio_s")
    if not seconds:
        raise Unusable("how long that turn's recording was isn't known")
    states = (report.get("context") or {}).get("states") or []
    thinking = [s["t"] for s in states if s.get("state") == "thinking"
                and spoke <= s.get("t", 0) <= spoke + THINKING_WITHIN]
    audio_start = report["t"] - length / SAMPLE_RATE
    end = (thinking[0] if thinking else spoke + 1.3) - audio_start
    if end + DRIFT <= 0 or end - seconds - DRIFT >= length / SAMPLE_RATE:
        raise Unusable("that turn isn't in the report's 30 s of audio")
    return end - seconds, end


def _timed_words(samples):
    """[(word, start, end)] Whisper hears in int16 samples, on the CPU, so it needn't share the
    GPU with Benji (a few seconds for 30 s). Loaded each time, so the panel doesn't keep it."""
    from faster_whisper import WhisperModel
    model = WhisperModel(ALIGN_MODEL, device="cpu", compute_type="int8", cpu_threads=4)
    try:
        segments, _ = model.transcribe(samples.astype(np.float32) / 32768, language="en",
                                       beam_size=1, word_timestamps=True, vad_filter=True,
                                       condition_on_previous_text=False)
        return [(w.word, w.start, w.end) for s in segments for w in s.words or ()]
    finally:
        del model
        memtrim.trim()  # else glibc keeps the model's memory after it's gone


def find(timed, texts, around):
    """(first, last index) of the run of timed words most like one of texts (what was heard,
    what the owner said), nearest around (first, last second) on a tie, or None if nothing is
    close enough."""
    targets = [" ".join(stt_fixes.words(t)) for t in texts if stt_fixes.words(t)]
    spoken = [" ".join(stt_fixes.words(w)) for w, _, _ in timed]
    most = max((len(t.split()) for t in targets), default=0) + 3
    best, found = MATCH_AT_LEAST, None
    for i in range(len(timed)):
        for j in range(i, min(i + most, len(timed))):
            run = " ".join(w for w in spoken[i:j + 1] if w)
            # Fewer words than were said loses some: "false" alone isn't "false wake".
            like = max(SequenceMatcher(None, run, t, autojunk=False).ratio()
                       - SHORT_PER_WORD * max(0, len(t.split()) - len(run.split()))
                       for t in targets)
            off = max(0.0, around[0] - timed[i][1]) + max(0.0, timed[j][2] - around[1])
            score = like - OFF_PER_SECOND * min(off, DRIFT * 2)
            if score > best:
                best, found = score, (i, j)
    return found


def cut(report, turn, said):
    """The int16 samples of turn, from the report's audio: the words in it most like what was
    heard or said, near where the clock puts them. Unusable if they can't be found."""
    audio = _read_audio(report["id"])
    around = expected(report, turn, len(audio))
    timed = _timed_words(audio)
    found = find(timed, [turn.get("heard") or "", said], around)
    if found is None:
        raise Unusable("what was heard couldn't be found in the report's audio")
    i, j = found
    # A little room either side, but never into the words before or after (Benji's, often).
    start = timed[i][1] - PAD_BEFORE
    if i > 0:
        start = max(start, (timed[i - 1][2] + timed[i][1]) / 2)
    end = timed[j][2] + PAD_AFTER
    if j + 1 < len(timed):
        end = min(end, (timed[j][2] + timed[j + 1][1]) / 2)
    if i == 0 and around[0] < 0 and timed[0][1] < CLIP_EDGE:
        raise Unusable("that turn started before the report's 30 s of audio")
    return audio[max(0, round(start * SAMPLE_RATE)):round(end * SAMPLE_RATE)]


def _add_clip(report, index, turn, said):
    """Cut the turn out and put it in the dataset with said as its transcript: the dataset row."""
    samples = cut(report, turn, said)
    name = _clip_name(report["id"], index)
    path = _dataset() / name
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f, wave.open(f, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(SAMPLE_RATE)
        w.writeframes(samples.astype("<i2").tobytes())
    row = {"file_name": name, "text": said, "heard": turn.get("heard") or "",
           "seconds": round(len(samples) / SAMPLE_RATE, 2), "report": report["id"],
           "turn": index, "t": time.time()}
    _write_rows([r for r in _rows() if r.get("file_name") != name] + [row])
    return row


# Corrections on reports

def turns(report):
    """The voice turns a report can correct: those in its context, oldest first."""
    ctx = report.get("context") or {}
    found = ctx.get("turns") or []
    if not found and (ctx.get("last_turn") or {}).get("heard"):
        found = [ctx["last_turn"]]
    return found


def save(report_id, index, said):
    """Save said as what the owner actually said on a report's turn index: in the report, the
    fix-ups and (with audio) the dataset. The report, or None if there's no such report;
    ValueError for no text or no such turn."""
    said = reports.mask(" ".join(said.split()))[:MAX_SAID]
    if not said:
        raise ValueError("Type what you actually said.")
    with _lock:
        report = reports.load(report_id)
        if report is None:
            return None
        found = turns(report)
        if not 0 <= index < len(found):
            raise ValueError("There's no such turn in this report.")
        turn = found[index]
        entry = {"turn": index, "heard": turn.get("heard") or "", "said": said, "t": time.time()}
        try:
            row = _add_clip(report, index, turn, said)
            entry["clip_seconds"] = row["seconds"]
        except Unusable as e:
            _drop_clip(report_id, index)  # an earlier one for this turn, if any
            entry["clip_problem"] = str(e)
        report["corrections"] = sorted(
            [c for c in report.get("corrections") or [] if c.get("turn") != index] + [entry],
            key=lambda c: c["turn"])
        reports._write(reports._path(report_id), report)
        data = _load_fixes()
        data["corrections"] = [c for c in data["corrections"]
                               if (c.get("report"), c.get("turn")) != (report_id, index)]
        data["corrections"].append({"report": report_id, "turn": index, "heard": entry["heard"],
                                    "said": said, "t": entry["t"]})
        _save_fixes(data)
    return report


def clear(report_id, index):
    """Take back the correction of a report's turn index, everywhere. The report, or None if
    there's no such report; ValueError if that turn has none."""
    with _lock:
        report = reports.load(report_id)
        if report is None:
            return None
        kept = [c for c in report.get("corrections") or [] if c.get("turn") != index]
        if len(kept) == len(report.get("corrections") or []):
            raise ValueError("That turn has no correction.")
        report["corrections"] = kept
        reports._write(reports._path(report_id), report)
        _drop_clip(report_id, index)
        data = _load_fixes()
        data["corrections"] = [c for c in data["corrections"]
                               if (c.get("report"), c.get("turn")) != (report_id, index)]
        _save_fixes(data)
    return report


def summary():
    """For the Improve page: the fix-ups and hotwords in effect, and the dataset's size."""
    data = _load_fixes()
    fixes, hotwords = derive(data["corrections"], data["removed"])
    rows = _rows()
    return {"fixes": fixes, "hotwords": hotwords, "corrections": len(data["corrections"]),
            "dataset": {"clips": len(rows), "seconds": round(sum(r.get("seconds", 0)
                                                                 for r in rows), 1),
                        "folder": str(_dataset()), "worth_trying": WORTH_TRYING}}
