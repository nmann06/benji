"""Mandarin in Jarvis's replies: telling it apart from English, pinyin, and sandhi.

Speech (jarvis.tts) hands the characters to a Mandarin Piper voice, so they must be clean:
only characters, no pinyin after them (clean). Typed channels get the opposite, pinyin with
tone marks beside the characters (annotate), since the owner can't read characters.

The pronunciation comes from g2pW (through Piper's own phonemizer, run on onnxruntime with no
torch), loaded from models/g2pW so it works offline. g2pW gives each character's dictionary
tone; spoken Mandarin changes some of them (sandhi), which sandhi() applies.
"""

import logging
import re
import threading
import unicodedata

from jarvis import config

log = logging.getLogger(__name__)

HAN = "㐀-䶿一-鿿豈-﫿"
_ZH_UNIT = rf"(?:[{HAN}]|(?<=[{HAN}])\d+|\d+(?=[{HAN}]))"
_ZH_PUNCT = "，。、！？：；,.!?…—"
# Characters, with the punctuation between them (a pause) but not the punctuation round them.
_ZH_RUN = re.compile(rf"{_ZH_UNIT}(?:[ \t]*[{_ZH_PUNCT}]?[ \t]*{_ZH_UNIT})*")
_HAN = re.compile(f"[{HAN}]")
_QUOTES = "\"'“”‘’「」『』《》〈〉«»"
# What is left on the English side of a join with Mandarin once the characters are gone.
_JOIN = rf"\s{_QUOTES}()（）\[\]【】:;,，、：；\-—…"
_EDGE_START = re.compile(rf"^[{_JOIN}.!?。！？]+")
_EDGE_END = re.compile(rf"[{_JOIN}]+$")


def has_han(text):
    return bool(_HAN.search(text))


# --- Pinyin the model wrote anyway ----------------------------------------------------------------

_INITIAL = r"(?:zh|ch|sh|[bpmfdtnlgkhjqxrzcsyw])"
_FINAL = (r"(?:iang|iong|uang|ueng|ang|eng|ong|ian|iao|uai|uan|van|ing|ia|ie|iu|ua|uo|ui|un|"
          r"ve|vn|ai|ei|ao|ou|an|en|in|er|a|o|e|i|u|v)")
_SYLLABLE = rf"(?:{_INITIAL}?{_FINAL})"
_PINYIN = re.compile(rf"{_SYLLABLE}(?:['’\-\s]*{_SYLLABLE})*")
_TONED = re.compile(r"[āēīōūǖáéíóúǘǎěǐǒǔǚàèìòùǜ]")
_ENGLISH_STARTS = {"like", "this", "that", "the", "a", "an", "as", "is", "in"}


def _plain(token):
    """A pinyin token (tone marks or a tone digit) as bare lowercase letters, ü as v."""
    token = token.lower().replace("u:", "v")
    for mark in "ǖǘǚǜü":
        token = token.replace(mark, "v")
    return re.sub(r"[\u0300-\u036f1-5]", "", unicodedata.normalize("NFD", token))


def is_pinyin(text, toned=False):
    """Whether text is nothing but pinyin syllables (toned: and has a tone mark or digit)."""
    text = text.strip()
    if not text or text.split()[0].lower() in _ENGLISH_STARTS:
        return False
    if toned and not (_TONED.search(text) or re.search(r"[a-z][1-5]\b", text)):
        return False
    return bool(_PINYIN.fullmatch(_plain(text)))


_TOKEN = re.compile(r"\s*[\"“'‘]?([A-Za-zāēīōūǖáéíóúǘǎěǐǒǔǚàèìòùǜü:]+[1-5]?)")
_SEP = r"[\s,;:，、—\-]*"
_AFTER_HAN = rf"(?<=[{HAN}])"
_HEADS = [  # where pinyin may start, after characters; whether it must be marked; what must follow
    (re.compile(rf"{_AFTER_HAN}\s*[(（\[]\s*(?:pinyin:?)?", re.I), False, re.compile(r"\s*[)）\]]")),
    (re.compile(rf"{_AFTER_HAN}{_SEP}(?:(?:which|that)\s+is\s+|and\s+|is\s+|it(?:'s|\s+is)\s+)?"
                rf"(?:(?:pronounced|pronounce|said|spelled|spelt|romani[sz]ed|written)(?:\s+(?:as|like))?|"
                rf"(?:in\s+)?pinyin(?:\s+is)?)\s*[:,]?", re.I), False,
     re.compile(r"[\"”'’]?(?:,?\s+in\s+pinyin)?(?=[\s.,;:!?]|$)", re.I)),
    (re.compile(rf"{_AFTER_HAN}{_SEP}"), True, re.compile(r"[\"”'’]?(?:,?\s+in\s+pinyin)?(?=[\s.,;:!?]|$)", re.I)),
]
_QUOTE_CHARS = f"[{re.escape(_QUOTES)}]"
_QUOTE_ROUND_HAN = re.compile(rf"{_QUOTE_CHARS}+(?=[{HAN}])|(?<=[{HAN}]){_QUOTE_CHARS}+")


def _pinyin_end(text, pos, toned, after):
    """Where the pinyin words starting at pos end (None if there are none, or after, what
    must come next, isn't there). toned: at least one has a tone mark."""
    words, end = [], None
    while (m := _TOKEN.match(text, pos)) and is_pinyin(m[1]):
        words.append(m[1])
        end = pos = m.end()
    if end is None or (toned and not is_pinyin(" ".join(words), toned=True)):
        return None
    return a.end() if (a := after.match(text, end)) else None


def clean(text):
    """text ready to be spoken: no pinyin or "pronounced ..." after the characters, and no
    quotes round them. Only pinyin that sits right after characters goes, so English words
    that happen to look like pinyin stay."""
    if not has_han(text):
        return text
    for head, toned, after in _HEADS:
        out, pos = [], 0
        for m in head.finditer(text):
            if m.start() >= pos and (end := _pinyin_end(text, m.end(), toned, after)):
                out.append(text[pos:m.start()])
                pos = end
        text = "".join(out) + text[pos:]
    return _QUOTE_ROUND_HAN.sub("", text)


def split(text):
    """text as [(is_mandarin, run)]: English and Mandarin runs in order, with what's left of
    the punctuation and quotes at the joins removed. Mandarin runs keep the punctuation inside
    them (it is a pause) but not at their ends."""
    text = clean(text)
    runs, pos = [], 0
    for m in _ZH_RUN.finditer(text):
        runs += [(False, text[pos:m.start()]), (True, m[0])]
        pos = m.end()
    runs.append((False, text[pos:]))
    if len(runs) == 1:
        return [(False, text)] if text.strip() else []
    out = []
    for i, (zh, run) in enumerate(runs):
        if not zh:
            if i > 0:  # after Mandarin
                run = _EDGE_START.sub("", run)
            if i < len(runs) - 1:  # before Mandarin
                run = _EDGE_END.sub("", run)
            if not re.search(r"\w", run):
                continue
        out.append((zh, (run if zh else re.sub(r"[\"“”「」『』《》]", "", run)).strip()))
    return out


# --- Pronunciation ---------------------------------------------------------------------------------

_lock = threading.Lock()
_phonemizer = None


def phonemizer():
    """Piper's Chinese phonemizer (g2pW), loaded once from models/g2pW with the BERT
    tokenizer next to it, so nothing is fetched at run time."""
    global _phonemizer
    with _lock:
        if _phonemizer is None:
            from piper.g2pw_onnx import G2PWOnnxConverter
            from piper.phonemize_chinese import ChinesePhonemizer
            from unicode_rbnf import RbnfEngine
            d = config.G2PW_DIR
            p = ChinesePhonemizer.__new__(ChinesePhonemizer)  # __init__ would download g2pW
            p.g2p = G2PWOnnxConverter(d, style="pinyin", model_source=str(d / "bert-base-chinese"),
                                      enable_non_tradional_chinese=True)
            p.number_engine = RbnfEngine.for_language("zh")
            _phonemizer = p
        return _phonemizer


def _syllables(text):
    """[(character, syllable or None)] for one sentence: syllables like "lin2", None for
    punctuation."""
    from piper.phonemize_chinese import _normalize_g2pw_syllable
    p = phonemizer()
    text = p._numbers_to_words(re.sub('[“”"]', "", text))
    return [(c, _normalize_g2pw_syllable(s) if s else None)
            for s, c in zip(p.g2p(text)[0], text)]


def _tone(syl):
    return int(syl[-1]) if syl and syl[-1] in "12345" else 0


_NUMERAL_AFTER = "二三四五六七八九十零〇"
_NOT_SANDHI_BEFORE = "月号日"
_NOT_SANDHI_AFTER = "第十星期周拜零万"


def _yi_bu(items):
    """The tone changes of 不 and 一, which dictionaries and textbooks write too: bú shì, yí
    gè, yì qǐ. items: [[character, syllable or None]], changed in place."""
    for i, (c, s) in enumerate(items):
        if c not in "不一" or not s:
            continue
        nxt = items[i + 1] if i + 1 < len(items) and items[i + 1][1] else None
        prev = items[i - 1] if i > 0 and items[i - 1][1] else None
        base = s[:-1]
        if c == "不" and _tone(s) == 4 and nxt and _tone(nxt[1]) == 4:
            items[i][1] = base + "2"
        elif c == "一" and base == "yi":
            if not nxt or nxt[0] in _NOT_SANDHI_BEFORE + _NUMERAL_AFTER or (prev and prev[0] in _NOT_SANDHI_AFTER):
                items[i][1] = base + "1"  # 一月, 一二三, 第一, 统一
            elif prev and prev[0] == nxt[0]:  # 看一看
                items[i][1] = base + "5"
            else:
                items[i][1] = base + ("2" if _tone(nxt[1]) in (4, 5) else "4")


def _third(items):
    """Third tone sandhi: in a run of third tones every one but the last is spoken as second
    tone (nǐ hǎo is said ní hǎo). Writing keeps the third tone."""
    run = []
    for item in items + [[None, None]]:
        if item[1] and _tone(item[1]) == 3:
            run.append(item)
            continue
        for early in run[:-1]:
            early[1] = early[1][:-1] + "2"
        run = []


def sandhi(items, third=True):
    _yi_bu(items)
    if third:
        _third(items)
    return items


def phonemes(text):
    """text (Chinese) as Piper phoneme lists, one per sentence, with spoken tones."""
    from sentence_stream import stream_to_sentences
    from piper.phonemize_chinese import PHONEME_TO_ID, _split_initial_final_tone
    p = phonemizer()  # noqa: F841 (loads it before the sentences are split)
    out = []
    for sentence in stream_to_sentences([re.sub('[“”"]', "", text)]):
        items = sandhi([list(i) for i in _syllables(sentence)])
        sent = []
        for char, syl in items:
            if syl is None:
                if char in PHONEME_TO_ID:
                    sent.append(char)
                continue
            ini, fin, tone = _split_initial_final_tone(syl)
            if not fin:
                sent.append(syl)
                continue
            sent += [ini or "Ø", fin, tone]
        out.append(sent)
    return out


class Phonemizer:
    """Stands in for Piper's ChinesePhonemizer so PiperVoice.synthesize uses sandhi."""

    @staticmethod
    def phonemize(text):
        return phonemes(text)


# --- Pinyin for reading ----------------------------------------------------------------------------

_MARKS = {"a": "āáǎàa", "e": "ēéěèe", "i": "īíǐìi", "o": "ōóǒòo", "u": "ūúǔùu", "v": "ǖǘǚǜü"}


def _marked(syl):
    """"lin2" as "lín": the tone mark goes on a or e, else the o of ou, else the last vowel."""
    base, tone = syl[:-1].replace("u:", "v"), _tone(syl)
    if not tone:
        return base.replace("v", "ü")
    if "a" in base:
        at = base.index("a")
    elif "e" in base:
        at = base.index("e")
    elif "ou" in base:
        at = base.index("o")
    else:
        at = max(base.rfind(v) for v in "aeiouv")
    if at < 0:
        return base
    return base[:at] + _MARKS[base[at]][tone - 1] + base[at + 1:].replace("v", "ü")


def pinyin(text):
    """Pinyin with tone marks for the Mandarin in text, one string per run of characters:
    "邻居" gives "línjū". Runs longer than two characters are written a syllable at a time."""
    out = []
    for zh, run in split(text):
        if not zh:
            continue
        words = []
        for sentence in re.split(r"(?<=[，。、！？：；,.!?])", run):
            items = sandhi([list(i) for i in _syllables(sentence)], third=False)
            syls = [_marked(s) for _, s in items if s]
            if syls:
                words.append("".join(syls) if len(syls) <= 2 else " ".join(syls))
        out.append(" ".join(words))
    return out


def annotate(text):
    """text for a typed channel, with pinyin in brackets after each run of characters that
    doesn't already have some."""
    if not has_han(text):
        return text
    try:
        out, pos = [], 0
        for m in _ZH_RUN.finditer(text):
            tail = text[m.end():m.end() + 60]
            out.append(text[pos:m.end()])
            pos = m.end()
            bracketed = re.match(r"\s*[(（\[]([^)）\]]*)[)）\]]", tail)
            token = re.match(r"[\s,，:：\-—]*([^\s.,;!?]+)", tail)
            if (bracketed and is_pinyin(bracketed[1])) or (token and is_pinyin(token[1], toned=True)):
                continue  # it has some already
            if (py := pinyin(m[0])):
                out.append(f" ({py[0]})")
        out.append(text[pos:])
        return "".join(out)
    except Exception:
        log.exception("adding pinyin failed")
        return text
