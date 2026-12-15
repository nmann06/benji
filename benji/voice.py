"""Voice front end: wake word -> chime -> record -> transcribe -> Claude -> speak -> follow-up.

Started by benji.main. Each turn logs where its time went (benji.latency).
"""

import difflib
import json
import logging
import queue
import random
import re
import threading
import time
import wave
from datetime import datetime

import numpy as np
import psutil
import sounddevice as sd

from benji import (alarms, audio, config, events, extras, eyesight, latency, llm,
                    local_task, mandarin, notify, project, routines, stt, tools, tts)
from benji.tools import dnd, kasa, spotify, tracker
from benji.tools.clock import TZ
from benji.wakeword import WakeWord

log = logging.getLogger("benji.voice")

_speaker = threading.Lock()  # timer alerts speak from another thread; one voice at a time


def _tone(freqs, seconds=0.09, rate=48000):
    t = np.arange(int(seconds * rate)) / rate
    fade = np.minimum(1, np.minimum(t, t[::-1]) / 0.01)  # 10 ms fades so it doesn't click
    return np.concatenate([0.25 * np.sin(2 * np.pi * f * t) * fade for f in freqs]).astype(np.float32)


CHIME = _tone([660, 990])  # rising: listening
END_CHIME = _tone([990, 660])  # falling: follow-up window closed


def play(samples, rate=48000):
    with _speaker:
        sd.play(samples, rate, device=config.OUTPUT_DEVICE)
        sd.wait()


_alert_until = 0.0  # perf_counter time until which a wake is Benji hearing its own alert
# Alerts from other threads, said by the voice loop between conversations so "stop" works
# on them: only the voice loop can read the mic.
_alerts = queue.Queue()


def say(text, answer=False, drop_in_dnd=False):
    """Speak an alert (timer, reminder, Claude Code finished) from another thread. answer: it's
    a reply to something the owner asked (the terminal's `benji -a`), so do not disturb
    doesn't hold it back. drop_in_dnd: under do not disturb it's dropped, not posted in Discord
    (eyesight mode's reminder). Once the voice loop is running it's queued for _speak_alerts;
    before that, it's spoken here, with no listening for stop."""
    global _alert_until
    if dnd.active() and not answer:
        if not drop_in_dnd:
            _post_quietly(text)
        return
    if _wake is not None:
        _alerts.put(text)
        return
    with _speaker:
        _alert_until = float("inf")
        spotify.duck(True, remote=False)  # music on the owner's phone or laptop plays on
        try:
            return tts.speak(text)
        finally:
            spotify.duck(False)
            _alert_until = time.perf_counter() + 1.0  # the mic's audio lags the speaker a little


# Ways of asking Benji to repeat itself, answered locally with the last reply word for word.
# The whole utterance must be one of these (after dropping fillers), so "what did you say about
# the weather" still goes to Claude.
_FILLER = r"(?:hey |ok |okay |sorry |um |uh |jarvis |benji |please |can you |could you |would you |" \
          r"just |a |)*"
_REPEAT = re.compile(_FILLER + r"(?:"
                     r"(?:say|repeat) (?:that|it|this|what you said|yourself|the last (?:thing|part))"
                     r"(?: again| one more time| for me)?|"
                     r"repeat|again|one more time|come again|pardon(?: me)?|what|sorry|"
                     r"what (?:was that|did you (?:just )?say)|"
                     r"i (?:didn t|did not|couldn t|could not) (?:catch|hear|get) (?:that|it|you)"
                     r")" + r"(?: please| jarvis| benji)*")


def _words(text):
    return " ".join(re.sub(r"[^a-z ]+", " ", text.lower().replace("'", " ")).split())


def is_repeat_request(text):
    return bool(_REPEAT.fullmatch(_words(text)))


# Picking up a reply that was cut off with "stop". Like repeat requests, the whole utterance
# must match, so "continue the story" still goes to Claude.
_CONTINUE = re.compile(_FILLER + r"(?:continue|keep going|go on|carry on|resume|"
                       r"finish (?:that|what you were saying)|where were you)"
                       r"(?: talking| speaking| where you left off| from there)?"
                       r"(?: please| jarvis| benji)*")


def is_continue_request(text):
    return bool(_CONTINUE.fullmatch(_words(text)))


# Asking just the time or the date: answered here from the clock. Claude would look the time up
# with a tool even though every request tells it (two round trips, about 1.5 s). Like repeat
# requests, the whole utterance must match, so "what time is my class" still goes to Claude.
_TIME = re.compile(_FILLER + r"(?:what time is it|what s the time|what is the time|"
                   r"do you know what time it is|(?:tell me )?(?:the )?time|time check)"
                   r"(?: now| right now)?(?: please| jarvis| benji| sir)*")
_DATE = re.compile(_FILLER + r"(?:what s the date|what is the date|what s today s date|"
                   r"what is today s date|what day is it)"
                   r"(?: today)?(?: please| jarvis| benji| sir)*")
# "Hey Benji, uptime": how long hyde and Benji itself have been running.
_UPTIME = re.compile(_FILLER + r"(?:(?:(?:what s|what is|tell me) (?:the |your )?)?up ?times?|"
                     r"how long (?:have you|has hyde|has the computer) been (?:up|running|on)"
                     r"(?: for)?)(?: please| jarvis| benji| sir)*")
_UNITS = ["", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
          "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
          "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty"]
_ORDINAL = {"one": "first", "two": "second", "three": "third", "five": "fifth", "eight": "eighth",
            "nine": "ninth", "twelve": "twelfth", "twenty": "twentieth", "thirty": "thirtieth"}


def _number(n):
    return _UNITS[n] if n < 20 else _TENS[n // 10] + (f" {_UNITS[n % 10]}" if n % 10 else "")


def _ordinal(n):
    words = _number(n).split()
    last = words[-1]
    words[-1] = _ORDINAL.get(last) or (last[:-1] + "ieth" if last.endswith("y") else last + "th")
    return " ".join(words)


def clock_words(t):
    """The time the way the owner wants it said: "ten oh five", "twelve thirty", "nine
    o'clock"; never "half past", "quarter to" or "noon"."""
    hour = _number(t.hour % 12 or 12)
    if t.minute == 0:
        return f"{hour} o'clock"
    return f"{hour} {'oh ' if t.minute < 10 else ''}{_number(t.minute)}"


def duration_words(seconds):
    """A running time in its largest whole unit: "twenty three minutes", "an hour",
    "twelve hours", "three days"."""
    if seconds < 30:
        return "under a minute"
    if (minutes := round(seconds / 60)) < 60:
        return "a minute" if minutes == 1 else f"{_number(minutes)} minutes"
    if (hours := round(seconds / 3600)) < 48:
        return "an hour" if hours == 1 else f"{_number(hours)} hours"
    days = round(seconds / 86400)
    return f"{_number(days) if days < 60 else days} days"


def uptime_answer():
    now = time.time()
    hyde = duration_words(now - psutil.boot_time())
    me = duration_words(now - psutil.Process().create_time())
    return f"{hyde[0].upper()}{hyde[1:]} for Hyde and {me} for me, sir."


def local_answer(text):
    """The reply to a bare time, date or uptime question, or None for anything else."""
    words, now = _words(text), datetime.now(TZ)
    if _TIME.fullmatch(words):
        part = ("in the morning" if 5 <= now.hour < 12 else "in the afternoon" if 12 <= now.hour < 17
                else "in the evening" if 17 <= now.hour < 22 else "at night")
        return f"It's {clock_words(now)} {part}."
    if _DATE.fullmatch(words):
        return f"It's {now:%A}, {now:%B} the {_ordinal(now.day)}."
    if _UPTIME.fullmatch(words):
        return uptime_answer()
    return None


# Leaving project mode. Like repeat requests, the whole utterance must match.
_END_PROJECT = re.compile(_FILLER + r"(?:end|close|exit|leave|quit|stop|finish|that s it for)"
                          r" (?:the |this )?project(?: mode)?(?: please| jarvis| benji)*")


# Only the wake word ("Hey Benji?", "Benji"): often said in the follow-up window by someone
# who thinks Benji has stopped listening. Treated as a wake: the chime, then listening, with
# no trip to Claude for a "Yes, sir?".
# Benji's names as Whisper writes them; Jarvis, its old name, is still answered.
_NAMES = {"benji", "jarvis"}
_WAKE_ONLY = re.compile(r"(?:(?:hey|hi|ok|okay|yo) )?(?:benji|jarvis)(?: (?:benji|jarvis))*")
WOKEN = "woken"  # handle()'s answer for it
# "Hey Benji" while Benji talks stops it, like "stop", then "Sir?" and listening, with no
# wake word needed. _speak's stopped and handle()'s answer when that happened.
BARGED_IN = "barged in"
_wake = None  # run()'s WakeWord, listening while Benji talks too


def is_wake_only(text):
    return bool(_WAKE_ONLY.fullmatch(_words(text)))


# "Hey Benji, never mind": nothing is said and the conversation ends (the end chime, as when
# nothing is said after the wake word). Like repeat requests, the whole utterance must match,
# so "never mind the weather, what time is it" and "cancel my alarm" are handled as usual.
_CANCEL_FILLER = r"(?:hey |hi |ok |okay |oh |ah |actually |sorry |um |uh |er |wait |oops |" \
                 r"jarvis |benji |sir |no |)*"
_CANCEL_END = r"(?: then| now| for now| please| sorry| sir| jarvis| benji| thanks| thank you)*"
_CANCEL = re.compile(_CANCEL_FILLER + r"(?:never ?mind|cancel(?: that| it| this)?|"
                     r"forget (?:about )?(?:it|that)|stop|don t worry(?: about it)?|"
                     r"(?:it )?doesn t matter|(?:it s )?not important|i changed my mind)"
                     + _CANCEL_END)
# These too, unless they answer a question Benji just asked ("Shall I send it?" "No.").
_DECLINE = re.compile(_CANCEL_FILLER + r"(?:no|nope|nothing|not now)" + _CANCEL_END)
# A bare thanks ends the conversation the same way, with nothing said back (the owner asked).
# "No thanks" isn't one: it can answer a question, so it's a decline.
_THANKS = re.compile(_CANCEL_FILLER.replace("no |", "") + r"(?:(?:perfect|great|cool|awesome|nice|lovely|good|"
                     r"brilliant|got it|alright|all right|that s (?:all|it|great|perfect)) )*"
                     r"(?:thank you|thanks|thank ya|ta|cheers)"
                     r"(?: so much| very much| a lot| a bunch| mate| buddy| bud| man)?" + _CANCEL_END)


# "Benji, stop" with nothing to stop (no reply or alarm going): a cancel, but answered "Okay."
# so the owner knows it was heard. "to" is a misheard "hey" ("To Benji, stop."); repeats and a
# "dude" or "please" count too ("Stop, dude. Stop.").
_STOP_TAIL = r"(?: it| talking| that| now| please| dude| man| mate| bro| sir| jarvis| benji| thanks| thank you)*"
_STOP_ONLY = re.compile(_CANCEL_FILLER.replace("(?:", "(?:to |", 1) + r"stop" + _STOP_TAIL
                        + r"(?: stop" + _STOP_TAIL + r")*")
STOPPED = "Okay."


def is_stop(text):
    return bool(_STOP_ONLY.fullmatch(_words(text)))


def is_cancel(text, answering=False, thanks=True):
    """Whether text is only "never mind" or the like. answering: it answers Benji's question,
    so a bare "no" or "nothing" is the answer, not a cancel. thanks: a bare "thank you" counts
    (not when it's what a text should say)."""
    words = _words(text)
    return bool(_CANCEL.fullmatch(words) or (not answering and _DECLINE.fullmatch(words))
                or (thanks and _THANKS.fullmatch(words)))


# The Improve page's report buttons, said aloud: "Hey Benji, false wake" saves the same report
# (benji.panel.reports), says "Noted." and ends the conversation. Several can be said at once
# ("You misheard me and false wake"). Like never mind, the whole utterance must be reports, so
# "that's wrong, it's Tuesday" still goes to Claude.
_REPORT_START = r"(?:(?:report|log|record|note)(?: a| an| the| that)? )?"
# Whisper often mishears "false wake" ("Ghostwake", "Felswake", "False wave") and "missed wake"
# ("Mr. Wake"); those are matched too, since only the whole utterance counts.
_REPORTS = {
    "false_wake": r"false (?:wake|wake up|wakeup|wake word|start|trigger|positive|alarm)|"
                  r"(?:false|falls|fals|fells|fels|fault|faults|ghost|frost) ?"
                  r"(?:wake|wakes|wave|waves|wink|wade|weight|awake)|"
                  r"(?:i|we) (?:didn t|did not|never) say (?:hey )?(?:benji|jarvis)|"
                  r"(?:nobody|no one) said (?:hey )?(?:benji|jarvis)|"
                  r"(?:i|we) (?:didn t|did not) (?:call|wake|want) you|"
                  r"nobody (?:called|woke) you|"
                  r"you woke (?:up )?(?:by yourself|on your own|for no reason)",
    "missed_wake": r"missed (?:wake|wake up|wake word)|(?:mist|miss|mr|mister) ?(?:wake|wave)|"
                   r"you missed (?:my|the) (?:wake|wake word|"
                   r"hey benji|hey jarvis)|you didn t (?:wake|wake up|hear me) the first time|"
                   r"i had to (?:say it|call you) twice",
    "misheard": r"(?:you )?miss? ?heard(?: me| that| it)?|miss? ?hearing|you heard (?:me|that) wrong|"
                r"that s not what i said|that isn t what i said|i didn t say that",
    "missed_stop": r"missed (?:the )?stop|you missed (?:my|the) stop|you didn t stop|"
                   r"you did not stop|why didn t you stop|i said stop|i told you to stop",
    "stopped_unprompted": r"(?:i|we) (?:didn t|did not|never) say stop|"
                          r"(?:nobody|no one) said stop|"
                          r"why did you stop|you stopped (?:by yourself|on your own|for no reason)|"
                          r"stopped unprompted",
    "wrong_answer": r"wrong answer|(?:that was|that s) (?:the |a )?wrong answer|bad answer|"
                    r"you got (?:that|it) wrong",
}
# One report within an utterance of several, after the one before it ("... and false wake").
_REPORT_JOIN = r"(?:(?:and|also|plus|then|and also|and then|oh and) )?"
_REPORT_PIECES = {kind: re.compile(r" ?" + _REPORT_JOIN + _CANCEL_FILLER + _REPORT_START
                                   + rf"(?:{phrases})(?= |$)")
                  for kind, phrases in _REPORTS.items()}
_REPORT_END = re.compile(_CANCEL_END)
# missed_wake: the wake that started this conversation and the score that led up to it aren't
# the miss, so they're left out of the report. Scores climb for about this long before a wake.
WAKE_LEAD_SECONDS = 1.5
_woke_at = 0.0  # when the wake word (or "Hey Benji" over Benji) last started listening


def report_requests(text):
    """The report kinds text asks for, in order ("you misheard me and false wake": ["misheard",
    "false_wake"]), or [] unless it's all reports."""
    words, at, kinds = _words(text), 0, []
    while at < len(words):
        found = [(match.end(), kind) for kind, regex in _REPORT_PIECES.items()
                 if (match := regex.match(words, at))]
        if not found:
            break
        at, kind = max(found)  # the longest: "i didn t say stop" over "i didn t say"
        if kind not in kinds:
            kinds.append(kind)
    return kinds if kinds and _REPORT_END.fullmatch(words, at) else []


# Close to a report's name but too far off to be sure of ("False week."): Benji asks "Do you
# mean false wake?" and a yes saves the report. Again only the whole utterance counts.
_REPORTS_MAYBE = {
    "false_wake": r"(?:false|falls|fall s|fall|fals|fells|fels|fault|faults|ghost|frost|foss|"
                  r"force|phil s) ?(?:wake|wakes|week|weeks|weak|wick|wig|walk|woke|work|wait|way|wage|"
                  r"quake|lake|make|rake|bake|break|brake|breaks|weg)",  # "False break" 2026-12-11
    # "Missed week", "Miss Wick" (2026-12-02, twice in a row)
    # "Miss Wink" (2026-12-12)
    "missed_wake": r"(?:missed|mist|miss|missus|mr|mister|myst) ?(?:week|weeks|weak|weight|wick|wig|walk|"
                   r"woke|work|wait|wade|wage|quake|lake|wakes|wink|winks|wing|weg|break|brake)",
}
# "I said Miss Wick": said again after Benji didn't follow.
_REPORT_MAYBE_RES = {kind: re.compile(_CANCEL_FILLER + r"(?:i said )?" + _REPORT_START + rf"(?:{phrases})" + _CANCEL_END)
                     for kind, phrases in _REPORTS_MAYBE.items()}
REPORT_NAMES = {"false_wake": "false wake", "missed_wake": "missed wake"}
CONFIRM_SECONDS = 30  # how long "Do you mean false wake?" waits for its yes


def report_maybe(text):
    """The report kind text sounds like but doesn't clearly ask for ("false week":
    "false_wake"), or None."""
    words = _words(text)
    return next((kind for kind, regex in _REPORT_MAYBE_RES.items() if regex.fullmatch(words)),
                None)


def save_report(kind, text):
    """Save a report as the panel's button does, with what Benji heard as its note."""
    from benji.panel import reports
    before = _woke_at - WAKE_LEAD_SECONDS if kind == "missed_wake" else None
    report = reports.create(kind, f'Said to Benji: "{text}"', events.snapshot(before), text)
    log.info("report %s saved by voice", report["id"])
    return report


# "Hey Benji, ..." or "Benji, ..." in the follow-up window is plainly meant for Benji, so
# Claude isn't asked to judge whether it was (and can't wrongly decide it wasn't).
_ADDRESSED = re.compile(r"\s*(?:(?:hey|hi|ok|okay|yo)\s+(?:benji|jarvis)\b|(?:benji|jarvis)\s*[,.!?])", re.I)

# Said before a tool call, these sound like Claude working the request out aloud rather than
# saying what it's doing ("I need tomorrow's date, so I'll check your calendar first.").
_THINKING_ALOUD = re.compile(r"\b(?:i need|i'll need|i will need|need to (?:know|check|find|work)|"
                             r"so i'll|so i will|so let me|in order to|to answer (?:that|this)|"
                             r"to work (?:that|it|this) out|to find out|i should|i don't have|"
                             r"i do not have|first,? i)\b", re.I)
PREAMBLE_WORDS = 15  # longer than this before a tool call is too long to say anyway


class _Sentences:
    """Claude's reply as it streams in, handed out one whole sentence at a time so speech can
    start before Claude has finished. Iterating blocks until close()."""

    def __init__(self):
        self._queue, self._buffer, self.spoken = queue.Queue(), "", []
        self._said = set()  # the sentences said so far, as _put compares them
        self.done = threading.Event()  # set once Claude has finished and spoken is complete
        self._held = False  # said "One moment." already this reply
        self.tools = []  # names of the tools Claude called

    def add(self, text):
        self._buffer += text
        *done, self._buffer = re.split(r"(?<=[.!?])\s+|(?<=[。！？])|\n+", self._buffer)
        for sentence in done:
            self._put(sentence)

    def tool(self, name):
        """Claude has started calling a tool: what it said just before ("Checking your
        calendar.") is spoken while the tool runs. Haiku sometimes thinks out loud there
        instead ("I need tomorrow's date, so I'll check your calendar first."), so that, or
        anything over PREAMBLE_WORDS words, becomes "One moment." (only once a reply)."""
        self.tools.append(name)
        preamble, self._buffer = self._buffer.strip(), ""
        if (_THINKING_ALOUD.search(preamble.replace("\u2019", "'"))
                or len(preamble.split()) > PREAMBLE_WORDS):
            log.info("before %s, said 'One moment.' instead of: %s", name, preamble)
            preamble, self._held = "" if self._held else "One moment.", True
        self._put(preamble)

    def close(self):
        self._put(self._buffer)
        self._queue.put(None)
        self.done.set()

    def _put(self, sentence):
        sentence = sentence.strip()
        # Haiku sometimes says its answer before a tool call and again after it ("The Mac's
        # screen is open on your laptop, sir." twice): a sentence already said is said once.
        same = " ".join(re.sub(r"[^\w]+", " ", sentence.lower()).split())
        if same and same in self._said:
            log.info("not saying %r again", sentence)
            return
        self._said.add(same)
        # A follow-up that wasn't meant for Benji comes back as IGNORE: never say it.
        if sentence and sentence.rstrip(".").upper() != llm.IGNORE:
            self.spoken.append(sentence)
            self._queue.put(sentence)

    def __iter__(self):
        while (sentence := self._queue.get()) is not None:
            yield sentence


# Said while Benji is talking (or thinking), these cut it off. Vosk listens with only these
# phrases plus [unk] (anything else). One counts wherever it comes in what Vosk heard: Benji's
# echo runs on into the owner's words ("it yes sir be quiet"), so the whole of it rarely is a
# stop phrase. Echo of Benji saying "stop by the office" is caught below. "Shut up" isn't
# one (the owner asked); "thank you" and "thanks" are (the owner asked). Only "thank you" is
# in the grammar: each word added gives Vosk somewhere else to put a real "stop" (with
# "thanks" as well, one of 18 saved real stops was missed; with "thanks a lot", "cheers" and
# the like, two). Vosk hears "thanks" as "thank sir", "thank benji" or "thank jarvis", so a
# lone "thank" counts too (_STOP_MATCH).
STOP_PHRASES = ["stop", "cancel", "stop it", "stop talking", "be quiet", "quiet",
                "enough", "that's enough", "never mind", "forget it", "benji stop", "benji cancel",
                "jarvis stop", "jarvis cancel", "okay stop", "stop stop", "thank you"]
_THANKS_STOPS = ["thank you", "thank"]
_STOP_MATCH = STOP_PHRASES + ["thank"]
# Not stops, but in the grammar so Vosk has somewhere else to put them: with only the stop
# phrases to choose from, an echoed "yes sir" came out as "stop".
_DECOYS = ["sir", "yes sir", "no sir", "of course sir", "certainly sir", "please"]
_vosk = None
# Whisper checks the stop phrase where Vosk heard it, with this much either side, for echo.
# Any more and Benji's echo drowns out the owner's "stop": with louder speakers, a 1.5 s
# window heard only "raise the volume or is there something"; the stop itself was "Stop!".
ECHO_CHECK_PAD = 0.1
# Any of these in Whisper's words means the owner did say stop (not "it" from "stop it").
_STOP_WORDS = {"stop", "cancel", "quiet", "enough", "forget", "nevermind"}
# And these for a thanks Vosk heard (only then: Whisper makes "Thank you." out of echo, and
# that mustn't count for a "stop").
_THANKS_WORDS = {"thank", "thanks"}
# The words that make a stop phrase one ("stop" in "stop it", not "it"). Benji saying one,
# or a longer word starting with it, is echo: "Cancelled your alarm." came out as "cancel"
# and Whisper heard "Cancel"; "Stopped, sir." as "stop".
_STOP_KEYS = _STOP_WORDS | _THANKS_WORDS | {"never", "mind"}
# Benji's words that its echo turned into a stop word: "so start the" came out as "stop"
# (Whisper heard "stop them"), "standing", "is tough" and "it stays" as "stop", "overcast" and
# "two cards" as "cancel". While Benji says one, Whisper hearing the stop word isn't enough:
# it must be loud too (said over "starts at four", a quiet "stop" may need saying again).
# A thanks always needs it loud: Whisper makes "Thank you." out of quiet echo and noise
# (Vosk's "it thanks" from echo at loudness 950, a saved clip).
_SOUNDS_LIKE_STOP = re.compile(r"start\w*|stand\w*|stay\w*|stuff|\w*tough|overcast|forecast|"
                               r"cards?|council\w*|counsel\w*")
# Loud enough to be the owner, not echo: the loudest 50 ms of the stop phrase (RMS, 16-bit).
# Echo of Benji's voice that wasn't its own words peaked at 2600 in the saved clips; the
# owner's stops Whisper couldn't make out ("Okay, stop", "Hey Benji... stop") at 4600 and
# up. Louder echo (5200 once, mid-reply) came with Whisper hearing Benji's own words.
LOUD_STOP = 3500


def _stop_recognizer(phrases=None):
    global _vosk
    import vosk
    if _vosk is None:
        vosk.SetLogLevel(-1)
        _vosk = vosk.Model(str(config.VOSK_MODEL))
    phrases = phrases or STOP_PHRASES + _DECOYS
    rec = vosk.KaldiRecognizer(_vosk, audio.SAMPLE_RATE, json.dumps(phrases + ["[unk]"]))
    rec.SetWords(True)  # word times, so Whisper can check just the stop phrase
    return rec


def _stop_in(text, phrases=_STOP_MATCH):
    """The stop phrase in what Vosk heard, or None."""
    words = text.split()
    for phrase in sorted(phrases, key=len, reverse=True):
        p = phrase.split()
        if any(words[i:i + len(p)] == p for i in range(len(words) - len(p) + 1)):
            return phrase
    return None


def _stop_clip(heard, rec_start, result, phrase, pad=ECHO_CHECK_PAD):
    """The audio of phrase in heard, from a Vosk result with word times (relative to
    rec_start, the samples heard before that recognizer started), with pad seconds either
    side."""
    words, p = result.get("result", []), phrase.split()
    audio_heard = np.concatenate(heard)
    for i in range(len(words) - len(p) + 1):
        if [w["word"] for w in words[i:i + len(p)]] == p:
            start = rec_start + int((words[i]["start"] - pad) * audio.SAMPLE_RATE)
            end = rec_start + int((words[i + len(p) - 1]["end"] + pad)
                                  * audio.SAMPLE_RATE)
            return audio_heard[max(start, 0):end]
    return audio_heard[rec_start:]  # no word times: all this recognizer heard


def _word_list(text):
    return re.sub(r"[^a-z' ]+", " ", text.lower()).split()


_NUMBER_WORDS = {"zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
                 "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
                 "seventeen", "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty",
                 "hundred", "thousand", "first", "second", "third", "fifth", "percent"}


def _numbers(text):
    """Whisper writes numbers as digits ("two thirty" -> "2.30"), which _word_list drops."""
    return re.findall(r"\d+(?:[.:,]\d+)*", text)


def _own_stop(phrase, saying):
    """Whether Benji is saying the stop word of phrase itself (saying: what it's saying now),
    as the word or the start of a longer one ("cancel" in "Cancelled")."""
    said = _word_list(saying)
    return any(s.startswith(w) for w in phrase.split() if w in _STOP_KEYS for s in said)


def _loudness(clip):
    """The RMS of the loudest 50 ms of clip (16-bit samples)."""
    n = audio.SAMPLE_RATE // 20
    frames = clip[:len(clip) // n * n].astype(np.float64).reshape(-1, n)
    return float(np.sqrt((frames ** 2).mean(axis=1)).max()) if len(frames) else 0.0


def _is_echo(clip, reply, phrase="stop", loudness=0.0, sounds_like=False, mandarin_playing=False):
    """Whether a stop Vosk heard (clip, just the stop phrase) wasn't the owner but Benji's own
    voice getting past the canceller, or the room. Whisper hears words far better: it must
    hear a stop word there, or the stop must be louder than echo gets (loudness, LOUD_STOP)
    and not mostly words from reply. sounds_like: Benji is saying a word whose echo sounds
    like a stop word, so even Whisper's stop word needs it loud. mandarin_playing: Benji is
    saying Chinese, whose echo English Whisper writes as any English words at all ("Benji"
    too), so they can't be matched to the reply: only a stop word, or "Benji" that Vosk heard
    as well, counts."""
    text = stt.transcribe(clip.astype(np.float32) / 32768)
    events.whisper_heard(text)
    words = _word_list(text)
    loud = loudness >= LOUD_STOP
    if (_STOP_WORDS | (_THANKS_WORDS if phrase in _THANKS_STOPS else set())) & set(words):
        if sounds_like and not loud:
            log.info("heard a stop, Whisper too (%r), but I was saying something like it and it "
                     "was quiet (%.0f): ignored", text, loudness)
            return True
        return False
    # The owner's "Benji, stop": Benji doesn't say its own name. Whisper (with "Benji" as a
    # hotword) also makes it up out of echo, so Vosk must have heard it too, or it's loud.
    name = _NAMES & set(words)
    if (name and not name & set(_word_list(reply))
            and (_NAMES & set(phrase.split()) or (loud and not mandarin_playing))):
        return False
    if mandarin_playing:
        log.info("heard a stop, but Whisper heard %r while I was speaking Mandarin: ignored", text)
        return True
    if not loud:
        log.info("heard a stop, but Whisper heard %r and it was quiet (%.0f): ignored", text,
                 loudness)
        return True
    reply_words = set(_word_list(reply))
    echoed = [w for w in words if w in reply_words]
    # Echoed "tomorrow at two thirty" came out as "2.30": a number counts as echo when the
    # reply has numbers in it, as digits or spoken.
    numbers = _numbers(text)
    words += numbers
    if _numbers(reply) or reply_words & _NUMBER_WORDS:
        echoed += numbers
    # Half will do: "Thampon" echoed came out as "the stamp".
    if words and len(echoed) * 2 >= len(words):
        log.info("heard a stop, but Whisper heard %r, my own words: ignored", " ".join(words))
        return True
    return False


def _listen_for_stop(mic, stop, done, saying, reply, wake=None):
    """While Benji talks, listen on the (echo-cancelled) mic for "stop" or "cancel" and set
    stop when heard. saying() is what Benji is saying now, reply() the whole reply so far.
    With wake (a WakeWord), "Hey Benji" sets stop too, with stop.woken. Runs until done is
    set."""
    rec, heard, rec_start = _stop_recognizer(), [], 0  # rec_start: samples heard before rec
    if wake is not None:
        wake.reset()
    try:
        while not done.is_set():
            block = mic.read(timeout=0.1)
            if block is None:
                continue
            heard.append(block)
            if wake is not None and (score := wake.heard(block)) is not None:
                # Benji's own "Benji" can get past the canceller, so not if it's said it.
                if _NAMES & set(_word_list(reply())) or mic.captured < _alert_until:
                    log.info("wake (%s, score %.2f) while talking, but I said 'Benji' myself: "
                             "ignored", wake.phrase, score)
                    events.stop_event("wake_own_name", score=score, wake_phrase=wake.phrase)
                else:
                    log.info("wake (%s, score %.2f) while talking: stopping to listen",
                             wake.phrase, score)
                    events.stop_event("wake_stopped", score=score, wake_phrase=wake.phrase)
                    stop.woken = True
                    stop.set()
                    return
            # Act on the partial result too: Vosk only finishes an utterance after a pause,
            # which may not come while Benji is still talking.
            if rec.AcceptWaveform(block.tobytes()):
                result = json.loads(rec.Result())
            else:
                result = {"text": json.loads(rec.PartialResult())["partial"]}
                if _stop_in(result["text"]):
                    # A partial "stop" is usually echo or noise that Vosk drops once it decodes
                    # the whole utterance, so make it decide now (this also starts a new one).
                    result = json.loads(rec.FinalResult())
            text = result["text"]
            if phrase := _stop_in(text):
                # The canceller lets some echo through, mostly as a reply starts, so Benji
                # saying "stop by the office" could otherwise stop itself. Only the stop
                # phrase's stop word counts here: not the "sir" of an echoed "yes sir", nor the
                # "it" of "stop it".
                now = saying()
                if _own_stop(phrase, now):
                    log.info("heard %r, but I just said it myself: ignored", text)
                    events.stop_event("own_words", text, phrase)
                    rec, rec_start = _stop_recognizer(), sum(map(len, heard))
                    continue
                loudness = _loudness(_stop_clip(heard, rec_start, result, phrase, pad=0))
                sounds_like = (phrase in _THANKS_STOPS
                               or any(map(_SOUNDS_LIKE_STOP.fullmatch, _word_list(now))))
                if _is_echo(_stop_clip(heard, rec_start, result, phrase), reply(), phrase,
                            loudness, sounds_like, mandarin.has_han(now)):
                    events.stop_event("echo", text, phrase)
                    rec, rec_start = _stop_recognizer(), sum(map(len, heard))
                    continue
                log.info("heard %r (loudness %.0f): stopping", text, loudness)
                events.stop_event("stopped", text, phrase)
                stop.heard = text
                stop.set()
                return
            if text and text != getattr(rec, "_logged", None):
                rec._logged = text
                log.info("heard %r while talking (not a stop)", text)
                events.stop_event("not_a_stop", text)
    finally:
        if wake is not None:
            wake.reset()  # Benji's voice mustn't count towards the next "Hey Benji"
        if config.SAVE_STOP_AUDIO and heard:
            path = config.ROOT / "data" / f"stop-listen-{time.strftime('%H%M%S')}.wav"
            path.parent.mkdir(exist_ok=True)
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(audio.SAMPLE_RATE)
                w.writeframes(np.concatenate(heard).tobytes())


# Every now and then a task gets "Say please." and waits for it (the owner asked). Never a
# stop or a cancel.
SAY_PLEASE = "Say please."
PLEASE_NOTE = (f"If this asks you to do something (send, draft, add, save, move, start or work on "
               f"something; not just answer a question), don't do it yet and don't call any tool: "
               f"reply with exactly \"{SAY_PLEASE}\" and nothing else. Otherwise answer as usual.")
# The "Say please." exchange is kept out of Claude's history (Claude copied it, unasked), so
# after the please the request is asked again, with whatever else came with the please.
_PLEASE_FILLER = {"please", "pretty", "okay", "ok", "fine", "benji", "jarvis", "hey", "sir", "now"}
# Only requests that start like a task get PLEASE_NOTE: with it, Haiku answered "What's the
# weather?" with "Say please." too.
_TASK = re.compile(r"^(?:(?:hey |ok |okay )?(?:jarvis|benji)[,.]? )?(?:(?:can|could|would|will) you |go |and |"
                   r"now |i want you to |i need you to )?(?:text|send|message|email|draft|write|"
                   r"reply|forward|add|make|create|start|build|fix|set up|schedule|book|put|save|"
                   r"move|finish|remind|delete|work on|research|look into|plan|tell (?!me\b))\b",
                   re.I)
PLEASE_ASKS = 3  # "Say please." at most this many times for one request, then let it go
_awaiting_please = None  # {"asks": n, "request": text} after "Say please."


def _said_please(text):
    return "please" in _word_list(text)


def _please_roll(text):
    """Whether to make the owner say please this time: never if they already did, or in do
    not disturb (it's Benji's own joke, not an answer)."""
    if _said_please(text) or dnd.active():
        return False
    return _please_tests_left() > 0 or random.random() < config.SAY_PLEASE_RATE


def _please_tests_path():
    return config.ROOT / "data" / "say-please-tests"


def _please_tests_left():
    try:
        return config.SAY_PLEASE_TESTS - int(_please_tests_path().read_text())
    except (OSError, ValueError):
        return config.SAY_PLEASE_TESTS


def _asked_please(request):
    """Benji has just said "Say please.": wait for it, and count a test run."""
    global _awaiting_please
    _awaiting_please = {"asks": 1, "request": request}
    if (left := _please_tests_left()) > 0:
        path = _please_tests_path()
        path.parent.mkdir(exist_ok=True)
        path.write_text(str(config.SAY_PLEASE_TESTS - left + 1))
    log.info("said %r after a task; waiting for please", SAY_PLEASE)


# "Text Sam" with no message: Benji asks what it should say, and the answer is the message.
# Left to Claude, a third of the time it took the answer ("This is funny") for a comment, or
# said it had drafted it without doing so. Asked as one request, it drafts it every time.
_TEXT_WHO = re.compile(r"^(?:(?:hey |ok |okay )?(?:jarvis|benji)[,.]? )?(?:can you |could you |please )?"
                       r"(?:text|message|send a text to|send a message to)\s+([\w' ]{1,30}?)[.!?]?$",
                       re.I)
_NEVER_MIND = re.compile(r"\b(?:never ?mind|cancel|forget it|don't|do not|stop)\b", re.I)
_texting = None  # the contact asked "What should it say?" for
_confirming = None  # (kind, what was said, when) after "Do you mean false wake?"


def _contact_only(text):
    """The contact's name if text is just "Text <contact>", else None."""
    if not (m := _TEXT_WHO.match(text.strip())) or len(m[1].split()) > 3:
        return None
    return extras.contact_name(m[1])  # None: not a contact (or several), so Claude sorts it out


_unfinished = None  # (texts, index of the sentence cut off) after "stop", for "continue"


def _post_quietly(text):
    """Do not disturb: what would have been said goes to Discord instead."""
    if text and text.strip():
        notify.post(f"\U0001f515 {text.strip()}")


def _speak(mic, texts, thinking=False, timing=None, stop=None):
    """Speak texts (a list, or _Sentences still streaming in), stopping if the owner says stop.
    thinking plays the thinking sound while waiting on texts; timing is a latency.Turn. Returns
    (time speech started or None, whether it was stopped: BARGED_IN if by "Hey Benji"). When
    stopped, remembers where, so "continue" can resume."""
    global _unfinished
    stop, done = stop or threading.Event(), threading.Event()
    # What's playing and the one before (its end may still be coming out of the speaker), not
    # the last sentences Claude wrote: it can be several ahead of the speaker.
    played = []
    saying = lambda: " ".join(played[-2:])
    reply = ((lambda: " ".join(texts.spoken)) if isinstance(texts, _Sentences)
             else (lambda: " ".join(texts)))
    # Not over a ringing alarm: there "Hey Benji" is _alarm_mode's.
    wake = None if alarms.ringing() else _wake
    listener = threading.Thread(target=_listen_for_stop,
                                args=(mic, stop, done, saying, reply, wake),
                                name="stop", daemon=True)
    listener.start()
    try:
        first = tts.speak_all(texts, stop=stop, thinking=thinking, played=played, timing=timing)
        if stopped := stop.is_set():
            _unfinished = (texts, max(len(played) - 1, 0))
        return first, BARGED_IN if stopped and getattr(stop, "woken", False) else stopped
    finally:
        done.set()
        listener.join()


_last_reply = None


def _continue(mic, timing):
    """Say the rest of a reply that was cut off, from the start of the sentence it stopped in."""
    global _last_reply, _unfinished
    texts, start = _unfinished
    _unfinished = None
    if isinstance(texts, _Sentences):
        texts.done.wait(timeout=60)  # Claude may have still been writing when it was stopped
        texts = texts.spoken
    rest = texts[start:]
    log.info("continuing: %s", " ".join(rest))
    with _speaker:
        _, stopped = _speak(mic, rest, timing=timing)
    if stopped:  # _speak remembered the new place within rest; make it within the whole reply
        _unfinished = (texts, start + _unfinished[1])
        mic.clear()
        return BARGED_IN if stopped == BARGED_IN else False
    _last_reply = " ".join(texts)
    mic.clear()
    return True


def _answered(stopped):
    """handle()'s answer once a reply is said: True, False if stopped, BARGED_IN if "Hey
    Benji" stopped it."""
    return BARGED_IN if stopped == BARGED_IN else not stopped


def _report(mic, turn, kinds, text):
    """Save a report of each of kinds (text: what was said), say "Noted." and end the
    conversation."""
    failed = []
    for kind in kinds:
        try:
            save_report(kind, text)
        except Exception:
            log.exception("couldn't save a %s report", kind)
            failed.append(kind)
    if not failed:
        reply = "Noted." if len(kinds) == 1 else "Both noted." if len(kinds) == 2 else "All noted."
    elif len(failed) == len(kinds):
        reply = "I couldn't save that report, sir." if len(kinds) == 1 else "I couldn't save those reports, sir."
    else:
        reply = f"I couldn't save the {' or '.join(kind.replace('_', ' ') for kind in failed)} report, sir."
    with _speaker:
        _speak(mic, [reply], timing=turn)
    mic.clear()
    turn.reply, turn.outcome = reply, f"reported {', '.join(kinds)}"
    return False  # the end chime, as for never mind


def handle(mic, brain, utterance, follow_up=False):
    """Transcribe, ask Claude, speak. Returns False if there was nothing to answer."""
    turn = latency.Turn(utterance, follow_up)
    events.set_state("thinking")
    try:
        return _answer(mic, brain, utterance, follow_up, turn)
    finally:
        turn.finish()  # logs where the time went
        events.set_state("idle")


def _answer(mic, brain, utterance, follow_up, turn):
    global _last_reply, _unfinished, _awaiting_please, _texting, _confirming
    text, started, finished = utterance.transcribe()  # usually done during the pause already
    turn.transcribed(text, started, finished)
    events.heard(text)
    if not text:
        log.info("heard nothing intelligible (%.1fs of audio)", utterance.seconds)
        turn.outcome = "nothing heard"
        return False
    log.info("you: %s", text)
    text = spotify.fix_playlists(extras.fix_transcript(text))
    if is_wake_only(text):
        log.info("just the wake word: listening again")
        turn.outcome = "woken again"
        return WOKEN
    # "Local task, sir?" (offer_local_task): a yes starts it, anything else drops it and is
    # handled as usual. Heard here rather than by Claude, as with "What should it say, sir?".
    dropped = None  # an offer answered with neither yes nor no: Claude is told (dropped_note)
    if (offered := local_task.take_offer("voice")) is not None:
        yes, extra = local_task.answer(text)
        if yes:
            return _local_task(mic, brain, turn, text, local_task.offered_request(offered, extra),
                               offered["name"])
        log.info("local task not wanted: %r", text)
        dropped = offered
        if is_cancel(text):  # "No.": nothing more to say (as an answer it would go to Claude)
            turn.outcome = "cancelled"
            return False
    # "Do you mean false wake?" (report_maybe): a yes saves the report, a no ends it, anything
    # else is handled as usual.
    if _confirming is not None:
        (kind, said, asked), _confirming = _confirming, None
        if time.monotonic() - asked <= CONFIRM_SECONDS:
            if local_task.answer(text)[0]:
                return _report(mic, turn, [kind], said)
            if is_cancel(text):
                log.info("not a %s report: %r", kind, text)
                turn.outcome = "cancelled"
                return False
    if (request := local_task.direct_request(text)) is not None:  # "local task: ..."
        return _local_task(mic, brain, turn, text, request)
    # Not while an alarm rings, where "cancel" turns it off (benji.alarms).
    answering = follow_up and not _texting and _last_reply and "?" in _last_reply
    if not alarms.ringing() and is_stop(text):
        log.info("stop with nothing to stop: okay")
        _texting = _awaiting_please = None
        alarms.drop_pending("voice")
        with _speaker:
            _speak(mic, [STOPPED], timing=turn)
        mic.clear()
        turn.reply, turn.outcome = STOPPED, "cancelled"
        return False  # the end chime, as for never mind
    if not alarms.ringing() and is_cancel(text, answering, thanks=not _texting):
        log.info("never mind: nothing to do")
        _texting = _awaiting_please = None
        alarms.drop_pending("voice")  # "Which one?" asked about cancelling alarms
        turn.outcome = "cancelled"
        return False
    if not alarms.ringing() and (kinds := report_requests(text)):
        _texting = _awaiting_please = None
        return _report(mic, turn, kinds, text)
    if not alarms.ringing() and (kind := report_maybe(text)) is not None:
        log.info("%r sounds like %s: asking", text, kind)
        _texting = _awaiting_please = None
        reply = f"Do you mean {REPORT_NAMES[kind]}?"
        with _speaker:
            _, stopped = _speak(mic, [reply], timing=turn)
        mic.clear()
        if stopped == BARGED_IN:
            turn.outcome = "stopped"
            return BARGED_IN
        _confirming, _last_reply = (kind, text, time.monotonic()), reply
        turn.reply, turn.outcome = reply, f"asked about {kind}"
        return True
    note = None  # for Claude, this turn only
    if _texting:
        to, _texting = _texting, None
        if not _NEVER_MIND.search(text):
            text, follow_up = f'Text {to}: "{text}"', False
    elif (to := _contact_only(text)) is not None:
        log.info("text to %s: asking what it should say (local)", to)
        reply = "What should it say, sir?"
        with _speaker:
            _, stopped = _speak(mic, [reply], timing=turn)
        mic.clear()
        if stopped == BARGED_IN:
            turn.outcome = "stopped"
            return BARGED_IN
        _texting, _last_reply = to, reply
        turn.reply, turn.outcome = reply, "asked for the message"
        return True
    if _awaiting_please:
        waiting, _awaiting_please = _awaiting_please, None
        if _said_please(text):
            log.info("heard please: going ahead with the task")
            extra = set(_word_list(text)) - _PLEASE_FILLER
            text = waiting["request"] + (f" ({text})" if extra else "")
            note, follow_up = "", False  # "": no PLEASE_NOTE this time
        elif follow_up and waiting["asks"] < PLEASE_ASKS:
            with _speaker:  # no please yet: keep waiting
                _, stopped = _speak(mic, [SAY_PLEASE], timing=turn)
            mic.clear()
            if stopped == BARGED_IN:
                turn.outcome = "stopped"
                return BARGED_IN
            _awaiting_please = dict(waiting, asks=waiting["asks"] + 1)
            turn.outcome = "still waiting for please"
            return True
        # else: woken for something new (or asked enough times): the request is dropped
    # Eyesight mode (benji.eyesight): on, off or its status, never by Claude.
    if (reply := eyesight.local_reply(text, "voice")) is not None:
        log.info("eyesight (local): %s", reply)
        with _speaker:
            _, stopped = _speak(mic, [reply], timing=turn)
        mic.clear()
        _last_reply = turn.reply = reply
        brain.remember(text, reply)
        turn.outcome = "stopped" if stopped else "eyesight (local)"
        return _answered(stopped)
    # Alarms never go to Claude (benji.alarms): set, listed and cancelled here, even in the
    # follow-up window, since only Benji is asked about alarms.
    if (reply := alarms.local_reply(text, "voice")) is not None:
        log.info("alarm (local): %s", reply)
        with _speaker:
            _, stopped = _speak(mic, [reply], timing=turn)
            if not stopped:
                alarms.after_reply()  # a sound preview, if asked for
        mic.clear()
        _last_reply = turn.reply = reply
        brain.remember(text, reply)
        turn.outcome = "stopped" if stopped else "alarm (local)"
        return _answered(stopped)
    if follow_up and _ADDRESSED.match(text):
        follow_up = False  # "Benji, ..." is meant for Benji
    if follow_up and _last_reply and "?" in _last_reply:
        # Benji just asked something ("Who should it say? Tell me the message and I'll draft
        # it."; the question isn't always last), so this is the answer, however
        # much it sounds like talk to someone else: Claude ignored "This is sick as fuck" here.
        follow_up = False
    if _last_reply and is_repeat_request(text):
        log.info("repeating last reply (local, no Claude)")
        with _speaker:
            _, stopped = _speak(mic, [_last_reply], timing=turn)
        mic.clear()
        turn.reply, turn.outcome = _last_reply, "stopped" if stopped else "repeated"
        return _answered(stopped)
    if _unfinished and is_continue_request(text):
        done = _continue(mic, turn)
        turn.outcome = "continued" if done is True else "stopped"
        return done
    _unfinished = None  # a new request: whatever was cut off before is dropped
    # Goodnight and good morning (benji.routines). Goodnight in the follow-up window too: said
    # straight after a reply it's said to Benji, and Claude only said goodnight back ("Goodnight"
    # after "Go ahead, sir."). Good morning not there, where it may be said to someone else.
    routine = routines.request(text)
    if routine == "night" or (routine == "morning" and not follow_up):
        if routine == "night":
            done = _goodnight(mic, turn)
            brain.remember(text, turn.reply or "Goodnight, sir.")
            return done
        turn.outcome = "good morning"
        if alarms.ringing():  # "Hey Benji, good morning" over the alarm: off, then good morning
            alarms.stop()
            routines.pending.set()  # the voice loop runs it once the alarm has stopped
            brain.remember(text, "(The alarm was turned off; the good morning routine follows.)")
            return False
        said = _good_morning(mic)
        brain.remember(text, _last_reply or "Good morning, sir.")
        return BARGED_IN if said == BARGED_IN else False
    # Not in the follow-up window, where it may be someone else asking: Claude judges that.
    # Lights on or off is the same request whoever says it, and "I made my bed" is true
    # whoever it's said to (tracker.local_reply: ticked, "Checked.").
    if (on := dnd.request(text)) is not None:
        reply = dnd.set_dnd(on)
    elif (action := kasa.all_lights_request(text)
          or (None if follow_up else kasa.misheard_lights_request(text))) is not None:
        reply = kasa.switch_all(action)
    else:
        reply = tracker.local_reply(text) or (None if follow_up else local_answer(text))
    if reply is not None:
        log.info("answering locally: %s", reply)
        with _speaker:
            _, stopped = _speak(mic, [reply], timing=turn)
        mic.clear()
        _last_reply = turn.reply = reply
        turn.outcome = "stopped" if stopped else "answered locally"
        brain.remember(text, reply)  # logged too, for learning mode and the other channels
        return _answered(stopped)
    # With a project open, Claude still hears everything first: it passes on what's about the
    # project's work (project_message) and answers the rest itself.
    p = project.voice_project()
    if p is not None and _END_PROJECT.fullmatch(_words(text)):
        return _end_project(mic, p, turn)
    sentences, result = _Sentences(), {}
    if note is None and _TASK.match(text) and _please_roll(text):
        note = PLEASE_NOTE
    # A delayed project that ran while the owner was away (in Discord only): mentioned once.
    overnight = None if follow_up or note == PLEASE_NOTE else project.news()
    if overnight:
        overnight = ("The owner hasn't heard this yet; tell them in a short sentence, then "
                     "answer: " + " ".join(overnight))
    context = "\n\n".join(c for c in (project.context(p) if p else None, note, overnight,
                                       dropped and local_task.dropped_note(dropped)) if c) or None

    def think():
        try:
            result["reply"] = brain.ask(text, follow_up=follow_up, on_text=sentences.add,
                                        timing=turn, on_tool=sentences.tool, context=context)
        except Exception as e:
            result["error"] = e
        finally:
            sentences.close()

    thinker = threading.Thread(target=think, name="claude", daemon=True)
    with _speaker:
        thinker.start()
        # Speaks while Claude is still writing, with the thinking sound while it waits.
        stop = threading.Event()
        _, stopped = _speak(mic, sentences, thinking=config.THINKING_SOUND, timing=turn,
                            stop=stop)
        if stopped:
            # "Stop" or "cancel": Claude may still be writing, but nobody wants the rest.
            turn.outcome = "stopped"
            mic.clear()
            return _answered(stopped)
        thinker.join()
        if "error" in result:
            raise result["error"]
        reply = result["reply"]
        if reply is None and not sentences.spoken:
            log.info("not meant for me, back to idle")
            turn.outcome = "ignored"
            return False
        if not sentences.spoken:  # a reply that wasn't streamed, e.g. after a refusal
            _, stopped = _speak(mic, [reply], timing=turn)
            if stopped:
                mic.clear()
                turn.outcome = "stopped"
                return _answered(stopped)
    _last_reply = turn.reply = " ".join(sentences.spoken) or reply
    turn.outcome = "answered"
    if note == PLEASE_NOTE and _last_reply.strip().lower() == SAY_PLEASE.lower():
        brain.forget_last()
        _asked_please(text)
        turn.outcome = "said say please"
    log.info("benji: %s", _last_reply)
    mic.clear()  # drop Benji's own voice picked up by the mic
    if "project_message" in sentences.tools or "start_project" in sentences.tools:
        turn.outcome = "to project"
        return False  # no follow-up window, so the project's answer is said as soon as it comes
    return True


def _end_project(mic, p, turn):
    """ "End project": stop what's running and go back to plain Benji."""
    global _last_reply
    project.end_voice()
    reply = f"Closed the {p.name} project. Back to normal, sir."
    with _speaker:
        _speak(mic, [reply], timing=turn)
    _last_reply = turn.reply = reply
    turn.outcome = "ended project"
    log.info("benji (project %s): %s", p.slug, reply)
    mic.clear()
    return False


def _local_task(mic, brain, turn, heard, request, name=""):
    """Open a local task's window (benji.local_task) while saying so. No follow-up window:
    it works on its own, and says when it's finished."""
    global _last_reply
    result = {}

    def start():
        try:
            result["started"] = local_task.start(request, name, source="voice")
        except Exception as e:
            log.exception("couldn't start a local task")
            result["error"] = e

    starter = threading.Thread(target=start, name="local-task", daemon=True)
    starter.start()
    said = [local_task.STARTED]
    with _speaker:
        _, stopped = _speak(mic, list(said), timing=turn)
        starter.join()
        more = ("I couldn't start it, sir." if "error" in result else
                local_task.described(result["started"], spoken=True)
                if result["started"]["where"] == "tmux" else None)
        if more and stopped != BARGED_IN:
            said.append(more)
            _, stopped = _speak(mic, [more], timing=turn)
    mic.clear()
    _last_reply = turn.reply = " ".join(said)
    brain.remember(heard, _last_reply)  # so Claude knows it's running
    turn.outcome = "local task" if "started" in result else "local task failed"
    log.info("benji (local task): %s", _last_reply)
    return BARGED_IN if stopped == BARGED_IN else False


def _goodnight(mic, turn):
    """Lights off, "Goodnight, sir" and when the alarm is, then do not disturb on. No
    follow-up window. The first goodnight with OnQ work due tonight that isn't handed in
    only says so (routines.homework_hold)."""
    global _last_reply
    if (held := routines.homework_hold("voice")) is not None:
        log.info("goodnight held for homework: %s", held)
        with _speaker:
            _speak(mic, [held], timing=turn)
        mic.clear()
        _last_reply = turn.reply = held
        turn.outcome = "goodnight held"
        return False
    reply = routines.goodnight("voice")
    log.info("goodnight (local): %s", reply)
    with _speaker:
        _speak(mic, [reply], timing=turn)
    dnd.set_dnd(True)
    mic.clear()
    _last_reply = turn.reply = reply
    turn.outcome = "goodnight"
    return False


def _good_morning(mic):
    """The good morning routine (benji.routines): do not disturb off, lights on, good
    morning and the briefing. "Stop" cuts the talking short. Returns BARGED_IN if "Hey
    Benji" did."""
    said, stopped = [], False

    def speak(texts):
        global _last_reply
        nonlocal stopped
        if stopped or not texts:
            return not stopped
        with _speaker:
            _, stopped = _speak(mic, texts)
        said.extend(texts)
        _last_reply = " ".join(said)
        mic.clear()
        return not stopped

    spotify.duck(True)
    try:
        routines.good_morning(speak)
    finally:
        spotify.duck(False)
        mic.clear()
    return stopped


def _speak_updates(mic):
    """Say what a project has queued to say, between conversations. Returns BARGED_IN if
    "Hey Benji" stopped it."""
    global _last_reply
    lines = []
    while not project.speech.empty():
        lines.append(project.speech.get_nowait())
    log.info("project says: %s", " ".join(lines))
    with _speaker:
        _, stopped = _speak(mic, lines)
    _last_reply = " ".join(lines)
    mic.clear()
    return stopped


def _speak_alerts(mic):
    """Say the alerts say() queued (reminders, timers), between conversations, stopping if the
    owner says stop. Returns BARGED_IN if "Hey Benji" stopped it."""
    global _last_reply, _alert_until
    lines = []
    while not _alerts.empty():
        lines.append(_alerts.get_nowait())
    log.info("alert: %s", " ".join(lines))
    spotify.duck(True, remote=False)  # music on the owner's phone or laptop plays on
    try:
        with _speaker:
            _, stopped = _speak(mic, lines)
    finally:
        spotify.duck(False)
        _alert_until = time.perf_counter() + 1.0  # the mic's audio lags the speaker a little
    if stopped:
        log.info("alert stopped")
    _last_reply = " ".join(lines)
    mic.clear()
    return stopped


# While an alarm rings, any of these (no wake word needed) turns it off, or snoozes it.
ALARM_OFF_PHRASES = ["stop", "stop it", "stop the alarm", "alarm off", "turn it off",
                     "turn off the alarm", "turn the alarm off", "off", "i'm up", "i'm awake",
                     "okay i'm up", "alright i'm up", "enough", "shut up", "be quiet", "quiet",
                     "cancel", "dismiss", "snooze", "benji stop", "benji snooze",
                     "benji turn it off", "jarvis stop", "jarvis snooze",
                     "jarvis turn it off"]
_ALARM_DECOYS = ["okay", "alright", "benji", "jarvis", "sir", "please"]
# Whisper must hear one of these (or near enough: "Stop." over the beeps came out as "sop")
# where Vosk heard the phrase: Vosk, choosing only between these phrases, could turn a beep
# into "off". A second Vosk hit within this long counts anyway, in case Whisper can't make the
# owner out over the alarm.
_ALARM_OFF_WORDS = {"stop", "off", "up", "awake", "enough", "shut", "quiet", "cancel",
                    "dismiss", "snooze"}
ALARM_RECHECK_SECONDS = 20
ALARM_CHECK_PAD = 0.3


def _alarm_mode(mic, wake, brain):
    """An alarm is ringing: listen for "stop" or "snooze" (Vosk, confirmed by Whisper), and for
    "Hey Benji, ..." as usual. Returns once the alarm is off."""
    phrases = ALARM_OFF_PHRASES + _ALARM_DECOYS
    rec, heard, unconfirmed = _stop_recognizer(phrases), [], 0.0
    max_blocks = int(30 * audio.SAMPLE_RATE / audio.BLOCK)
    mic.clear()
    log.info("alarm ringing: listening for stop")
    while alarms.ringing():
        block = mic.read(timeout=0.1)
        if block is None:
            continue
        heard.append(block)
        if wake.heard(block) is not None:
            _alarm_request(mic, wake, brain)
            rec, heard = _stop_recognizer(phrases), []
            continue
        if rec.AcceptWaveform(block.tobytes()):
            result = json.loads(rec.Result())
        else:
            result = {"text": json.loads(rec.PartialResult())["partial"]}
            if _stop_in(result["text"], ALARM_OFF_PHRASES):
                result = json.loads(rec.FinalResult())
        phrase = _stop_in(result["text"], ALARM_OFF_PHRASES)
        if phrase is None:
            if len(heard) > max_blocks:  # keep only the current stretch of audio
                rec, heard = _stop_recognizer(phrases), []
            continue
        clip = _stop_clip(heard, 0, result, phrase, pad=ALARM_CHECK_PAD)
        words = set(_word_list(stt.transcribe(clip.astype(np.float32) / 32768)))
        again = time.monotonic() - unconfirmed < ALARM_RECHECK_SECONDS
        rec, heard = _stop_recognizer(phrases), []
        said = any(difflib.get_close_matches(w, _ALARM_OFF_WORDS, n=1, cutoff=0.75)
                   for w in words)
        if not (said or again):
            log.info("alarm: Vosk heard %r, Whisper heard %r: not sure yet", phrase,
                     " ".join(sorted(words)))
            unconfirmed = time.monotonic()
            continue
        log.info("alarm: heard %r (Whisper: %r)", phrase, " ".join(sorted(words)))
        reply = alarms.local_reply("snooze" if "snooze" in phrase else "stop", "voice")
        if reply:
            with _speaker:
                tts.speak_all([reply])
    mic.clear()


def _alarm_request(mic, wake, brain):
    """ "Hey Benji, ..." while the alarm rings: the alarm is turned right down while the owner
    talks and Benji answers. "Turn it off" is answered locally (benji.alarms); anything else
    goes on as usual, and the alarm comes back up afterwards."""
    alarms.hush(True)
    try:
        play(CHIME)
        utterance = audio.record_utterance(mic, stt.transcribe, preroll=wake.preroll)
        if utterance is not None:
            handle(mic, brain, utterance)
    finally:
        alarms.hush(False)
        mic.clear()


def _sir(mic):
    """ "Hey Benji" stopped Benji talking: "Sir?", then the request (no wake word needed), or
    None if nothing is said. Spoken without _speak, so "Sir?" can't stop itself."""
    with _speaker:
        tts.speak_all(["Sir?"])
    mic.clear()  # Benji's "Sir?" and the rest of the owner's "Hey Benji"
    return audio.record_utterance(mic, stt.transcribe)


def _converse(mic, brain, utterance):
    """Answer utterance, then follow-ups without the wake word until nothing more is said,
    then the end chime."""
    global _woke_at
    if utterance is None:
        log.info("no request after the wake word")
    follow_up = False
    # Follow-up window: after a reply, listen again without needing the wake word.
    # Claude decides whether what it hears there was meant for Benji.
    while utterance is not None:
        answered = handle(mic, brain, utterance, follow_up)
        if answered == WOKEN:  # just "Hey Benji" again: chime and listen, as for a wake
            _woke_at = time.time()
            play(CHIME)
            utterance, follow_up = audio.record_utterance(mic, stt.transcribe), False
            continue
        if answered == BARGED_IN:  # "Hey Benji" over the reply: "Sir?" and listen
            _woke_at = time.time()
            utterance, follow_up = _sir(mic), False
            continue
        if not answered:
            break
        utterance = audio.record_utterance(mic, stt.transcribe,
                                           wait_seconds=config.FOLLOW_UP_SECONDS)
        follow_up = True
    play(END_CHIME)
    spotify.duck(False)
    mic.clear()


def _barged_in(mic, brain):
    """ "Hey Benji" over something said between conversations: a conversation, from "Sir?"."""
    global _woke_at
    _woke_at = time.time()
    spotify.duck(True)
    threading.Thread(target=brain.prewarm, name="prewarm", daemon=True).start()
    _converse(mic, brain, _sir(mic))


def run():
    global _wake, _woke_at
    wake, brain = WakeWord(), llm.Brain("voice")
    _wake = wake
    tools.warm_up()
    stt.warm_up()
    tts.get_voice()
    _stop_recognizer()
    notify.register("voice", say)
    notify.register("voice-answer", lambda text: say(text, answer=True))  # alerts.say(answer=True)
    notify.register(eyesight.SINK, lambda text: say(text, drop_in_dnd=True))  # never to Discord
    alarms.on_stop.append(routines.alarm_stopped)  # a morning alarm turned off: good morning
    spotify.duck(False)  # music left turned down by a crash comes back up
    # Silent listeners (private/, benji/extras.py) need no wake word: they hear every block.
    silent = extras.listeners()
    events.start(alarms.ringing)
    with audio.Mic() as mic:
        log.info("ready, listening for %s%s", wake.describe(),
                 f" and {len(silent)} silent listener(s)" if silent else "")
        while True:
            events.set_state("idle")
            for listener in silent:
                listener.reset()  # the mic was read elsewhere since: what came before doesn't count
            score = wake.wait(mic, interrupt=lambda: (alarms.ringing()
                                                      or routines.pending.is_set()
                                                      or not _alerts.empty()
                                                      or not project.speech.empty()),
                              # A list, not a generator: every listener must hear every block.
                              # None of them while the Wake word page records a clip.
                              also=silent and (lambda block: not events.recording() and any(
                                  [listener.heard(block) for listener in silent])))
            if score is None and alarms.ringing():
                _alarm_mode(mic, wake, brain)
                continue  # a morning alarm turned off: good morning, next time round
            if score is None and routines.pending.is_set():
                said = _good_morning(mic)
                brain.remember("(The morning alarm was turned off.)", _last_reply or "Good morning, sir.")
                if said == BARGED_IN:
                    _barged_in(mic, brain)
                continue
            if score is None and (fired := next((s for s in silent if s.fired), None)):
                if mic.captured < _alert_until:
                    log.info("%s during an alert: ignored", fired.name)
                else:
                    try:
                        stopped = fired.handle(mic)
                    except Exception:
                        log.exception("%s failed", fired.name)
                        stopped = None
                    mic.clear()
                    if stopped == BARGED_IN:
                        _barged_in(mic, brain)
                continue
            if score is None and not _alerts.empty():
                if _speak_alerts(mic) == BARGED_IN:
                    _barged_in(mic, brain)
                continue
            if score is None:  # a project has something to say
                if _speak_updates(mic) == BARGED_IN:
                    _barged_in(mic, brain)
                continue
            if mic.captured < _alert_until:
                # An alert can name the project "benji" (or "jarvis"); don't wake on it.
                log.info("wake (%s, score %.2f) during an alert: ignored", wake.phrase, score)
                events.wake_ignored("during an alert")
                continue
            log.info("wake (%s, score %.2f)", wake.phrase, score)
            _woke_at = time.time()
            events.set_state("listening")
            spotify.duck(True)  # music on Benji's speaker turned down until the end chime
            # While the owner talks, get Claude's cache ready for the conversation so far.
            threading.Thread(target=brain.prewarm, name="prewarm", daemon=True).start()
            play(CHIME)
            _converse(mic, brain,
                      audio.record_utterance(mic, stt.transcribe, preroll=wake.preroll))

