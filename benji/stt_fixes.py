"""The owner's corrections to speech-to-text, in effect straight away, with no retraining.

On the Improve page the owner types what they actually said on a misheard turn
(benji.panel.corrections). From all of those it works out fix-ups and hotwords and keeps them in
data/stt-fixes.json; this module applies them. Two kinds of fix-up, both conservative, so they
can't rewrite an ordinary sentence:
  whole   all that was heard (after "Hey Benji,") was exactly this: "missed week" -> "missed wake"
  phrase  a phrase with a word in it that isn't English, wherever it is: "ghostwake" -> "false wake"
Hotwords go to Whisper along with "Benji, Jarvis, eyesight, false wake, missed wake" (benji.stt), so it expects those words.

The file is read again when it changes (a stat per call), so Benji needs no restart. Imports
nothing else of Benji, as benji.extras, which applies apply() to every voice transcript.
"""

import json
import logging
import re
from pathlib import Path

log = logging.getLogger("benji.stt_fixes")

FILE = Path(__file__).resolve().parent.parent / "data" / "stt-fixes.json"

# "Hey Benji, " at the start: kept as heard, since only what follows is matched.
WAKE = re.compile(r"\s*(?:(?:hey|hi|ok|okay|yo)[\s,]+)?(?:benji|jarvis)\b[\s,.!?]*", re.I)
_WORD = re.compile(r"[A-Za-z0-9']+")

_cache = (None, None)  # ((the file, its mtime), its rules compiled)


def words(text):
    """text's words as they're matched: lower case, no punctuation."""
    return [w.lower() for w in _WORD.findall(text)]


def split_wake(text):
    """("Hey Benji, ", "the rest") of a transcript; ("", text) without the wake word."""
    m = WAKE.match(text)
    return (text[:m.end()], text[m.end():]) if m else ("", text)


def _phrase_re(heard):
    # Whole words, with any spaces or punctuation between them: "ghost, wake" is "ghost wake".
    return re.compile(r"(?<![\w'])" + r"[\s,.\-]+".join(map(re.escape, heard.split()))
                      + r"(?![\w'])", re.I)


def _rules():
    """{"whole": {heard: said}, "phrase": [(regex, said)], "hotwords": [...]}, from FILE."""
    global _cache
    try:
        stamp = (FILE, FILE.stat().st_mtime_ns)
    except OSError:
        stamp = (FILE, None)
    if stamp != _cache[0]:
        data = {}
        if stamp[1] is not None:
            try:
                data = json.loads(FILE.read_text())
            except (OSError, ValueError):
                log.warning("couldn't read %s: no speech-to-text fix-ups", FILE)
        fixes = data.get("fixes") or []
        _cache = (stamp, {
            "whole": {f["heard"]: f["said"] for f in fixes if f.get("kind") == "whole"},
            "phrase": [(_phrase_re(f["heard"]), f["said"]) for f in fixes
                       if f.get("kind") == "phrase" and f.get("heard")],
            "hotwords": [w for w in data.get("hotwords") or [] if isinstance(w, str)]})
    return _cache[1]


def apply(text):
    """text with the owner's fix-ups applied. Never raises: on any trouble, text as it was."""
    try:
        rules = _rules()
        head, rest = split_wake(text)
        said = rules["whole"].get(" ".join(words(rest)))
        fixed = head + said if said is not None else text
        if said is None:
            for regex, replacement in rules["phrase"]:
                fixed = regex.sub(lambda _, r=replacement: r, fixed)  # said literally, no \1
        if fixed != text:
            log.info("heard %r, taken as %r (a fix-up from the Improve page)", text, fixed)
        return fixed
    except Exception:
        log.exception("speech-to-text fix-ups failed")
        return text


def hotwords(base):
    """base (Whisper's usual hotwords) with the owner's added."""
    try:
        extra = _rules()["hotwords"]
    except Exception:
        log.exception("couldn't read the speech-to-text hotwords")
        return base
    return ", ".join([base, *extra]) if extra else base
