"""Alarms, handled entirely here: no Claude. Requests are matched with regexes, alarms are kept
in data/alarms.json (so they survive a restart), and a ringing alarm is a looping sound that
gets louder for up to RING_SECONDS until the owner says stop (voice), or writes it (Discord).

Claude never sees an alarm request, so it can't say one is set when it isn't. Anything about
alarms that isn't understood gets a fixed local reply rather than going to Claude.

Try the parser: python -m benji.alarms "set an alarm for 7:30 tomorrow with birds"
Hear the sounds:  python -m benji.alarms --play birds
"""

import json
import logging
import random
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta

import numpy as np

from benji import config, notify
from benji.tools.clock import TZ

log = logging.getLogger(__name__)

PATH = config.ROOT / "data" / "alarms.json"
RATE = 48000
RING_SECONDS = config.ALARM_RING_MINUTES * 60  # rings this long at most, then gives up
RAMP_SECONDS = config.ALARM_RAMP_MINUTES * 60  # quietest to full volume over this long
START_GAIN = config.ALARM_START_VOLUME / 100  # how loud it starts, of full
HUSH_GAIN = 0.15  # while listening to what the owner says after "Hey Benji"
SNOOZE_MINUTES = config.ALARM_SNOOZE_MINUTES


# --- Sounds -------------------------------------------------------------------------------
# Each is one loop, synthesized here (no sound files). All have gaps, so the owner can be
# heard between beeps.

def _t(seconds):
    return np.arange(int(seconds * RATE)) / RATE


def _silence(seconds):
    return np.zeros(int(seconds * RATE))


def _fade(x, seconds=0.005):
    n = min(int(seconds * RATE), len(x) // 2)
    ramp = np.linspace(0, 1, n)
    x[:n] *= ramp
    x[len(x) - n:] *= ramp[::-1]
    return x


def _beep(freq, seconds):
    t = _t(seconds)
    # A few odd harmonics: buzzier than a sine, like an alarm clock, but not a harsh square.
    x = sum(np.sin(2 * np.pi * freq * k * t) / k for k in (1, 3, 5))
    return _fade(x)


def _bell(freq, seconds, decay):
    t = _t(seconds)
    partials = [(1, 1.0), (2.0, 0.5), (2.76, 0.35), (5.4, 0.15)]
    x = sum(a * np.sin(2 * np.pi * freq * p * t) * np.exp(-t * p / decay) for p, a in partials)
    return _fade(x, 0.002)


def _mix(notes, length):
    """notes: (start seconds, samples). Sums them into one buffer length seconds long."""
    out = _silence(length)
    for start, x in notes:
        i = int(start * RATE)
        x = x[:len(out) - i]
        out[i:i + len(x)] += x
    return out


def _classic():
    beep = np.concatenate([_beep(880, 0.12), _silence(0.08)])
    return np.concatenate([beep] * 4 + [_silence(0.7)])


def _digital():
    beep = np.concatenate([_beep(1500, 0.06), _silence(0.05)])
    return np.concatenate([beep] * 3 + [_silence(0.5)])


def _chimes():
    notes = [1047, 1319, 1568, 2093]  # C6 E6 G6 C7
    return _mix([(i * 0.35, _bell(f, 2.0, 0.8)) for i, f in enumerate(notes)], 3.2)


def _marimba():
    melody = [784, 659, 523, 659, 784, 1047, 784, 659]  # G5 E5 C5 E5 G5 C6 G5 E5
    t = _t(0.4)
    note = lambda f: _fade((np.sin(2 * np.pi * f * t) + 0.25 * np.sin(2 * np.pi * 4 * f * t))
                           * np.exp(-t / 0.12), 0.002)
    return _mix([(i * 0.22, note(f)) for i, f in enumerate(melody)], 2.9)


def _birds():
    rng = np.random.default_rng(7)  # the same birdsong every time

    def chirp(low, high, seconds):
        t = _t(seconds)
        freq = low + (high - low) * (t / seconds) ** 0.6
        x = np.sin(2 * np.pi * np.cumsum(freq) / RATE) * np.sin(np.pi * t / seconds) ** 2
        return x * (1 + 0.3 * np.sin(2 * np.pi * 60 * t))  # a little warble

    notes, start = [], 0.0
    for _ in range(3):  # three phrases of a few quick chirps
        for _ in range(rng.integers(3, 6)):
            notes.append((start, chirp(rng.uniform(2600, 3200), rng.uniform(4000, 4800),
                                       rng.uniform(0.05, 0.09))))
            start += rng.uniform(0.09, 0.14)
        start += rng.uniform(0.4, 0.7)
    return _mix(notes, start + 0.5)


SOUNDS = {"classic": _classic, "digital": _digital, "chimes": _chimes, "marimba": _marimba,
          "birds": _birds}
# What the owner might call each one.
_SOUND_NAMES = {"classic": "classic", "beep": "classic", "beeps": "classic", "beeping": "classic",
                "normal": "classic", "digital": "digital", "watch": "digital",
                "chime": "chimes", "chimes": "chimes", "bell": "chimes", "bells": "chimes",
                "marimba": "marimba", "xylophone": "marimba", "melody": "marimba",
                "bird": "birds", "birds": "birds", "birdsong": "birds", "chirping": "birds",
                "random": "random", "surprise": "random"}
_cache = {}


def sound(name):
    """One loop of the named sound, float32 with peak 0.9."""
    if name not in _cache:
        x = SOUNDS[name]()
        _cache[name] = (0.9 * x / np.abs(x).max()).astype(np.float32)
    return _cache[name]


# --- Storage ------------------------------------------------------------------------------

_lock = threading.RLock()


def _load():
    try:
        data = json.loads(PATH.read_text())
    except (OSError, ValueError):
        data = {}
    data.setdefault("alarms", [])
    data.setdefault("sound", config.ALARM_SOUND)
    return data


def _save(data):
    PATH.parent.mkdir(exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(PATH)


def alarms():
    """Set alarms, soonest first: dicts with "at" (aware datetime), "sound", "id", "made" (text:
    when it was set; missing on old ones), and for a snoozed one "set_for" (text: when the alarm
    it came from was set for)."""
    with _lock:
        out = [dict(a, at=datetime.fromisoformat(a["at"])) for a in _load()["alarms"]]
    return sorted(out, key=lambda a: a["at"])


def add(at, sound_name=None, set_for=None):
    with _lock:
        data = _load()
        alarm = {"id": max((a["id"] for a in data["alarms"]), default=0) + 1,
                 "at": at.isoformat(timespec="seconds"), "sound": sound_name or data["sound"],
                 "made": datetime.now(TZ).isoformat(timespec="seconds")}  # when it was set
        if set_for:  # a snooze: the habit tracker's up-by goal goes by the first alarm's time
            alarm["set_for"] = set_for
        data["alarms"].append(alarm)
        _save(data)
    _wake.set()
    log.info("alarm %d set for %s (%s)", alarm["id"], alarm["at"], alarm["sound"])
    return dict(alarm, at=at)  # as alarms() gives them: "at" a datetime, not the saved text


def remove(ids):
    with _lock:
        data = _load()
        data["alarms"] = [a for a in data["alarms"] if a["id"] not in ids]
        _save(data)
    log.info("alarms removed: %s", sorted(ids))


def default_sound():
    with _lock:
        return _load()["sound"]


def set_default_sound(name):
    with _lock:
        data = _load()
        data["sound"] = name
        _save(data)


# --- Ringing ------------------------------------------------------------------------------

_ringing = None  # while an alarm rings: {"alarm", "stop" Event, "hush" Event, "proc"}
_wake = threading.Event()  # the scheduler looks again now (an alarm was added)
on_ring = []  # functions called (from the alarm thread) when an alarm starts ringing
# Functions called with the alarm (from the alarm thread) when the owner turns it off; not when
# it's snoozed or rings out. Called before ringing() turns False.
on_stop = []


def ringing():
    return _ringing is not None


def hush(on):
    """Turn a ringing alarm right down while the owner talks to Benji, and back up."""
    r = _ringing
    if r:
        (r["hush"].set if on else r["hush"].clear)()


def stop():
    """Turn off the ringing alarm. Returns whether one was ringing."""
    r = _ringing
    if not r:
        return False
    r["stop"].set()
    r["stopped_by_owner"] = True
    if r.get("proc"):
        r["proc"].kill()  # don't wait for the buffered audio to play out
    log.info("alarm %d turned off", r["alarm"]["id"])
    return True


def snooze():
    """Turn off the ringing alarm and set it again SNOOZE_MINUTES from now."""
    r = _ringing
    if not r:
        return None
    r["snoozed"] = True
    if not stop():
        return None
    first = r["alarm"].get("set_for") or r["alarm"]["at"].isoformat(timespec="seconds")
    return add(datetime.now(TZ) + timedelta(minutes=SNOOZE_MINUTES), r["alarm"]["sound"], first)


def _paplay():
    return subprocess.Popen(["paplay", "--raw", "--format=s16le", f"--rate={RATE}",
                             "--channels=1", "--latency-msec=150", "--volume=65536",
                             "--client-name=Benji alarm", "--stream-name=Alarm"],
                            stdin=subprocess.PIPE)


def _pactl(*args):
    return subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=5).stdout


def _make_audible():
    """Unmute the speaker and raise it to at least ALARM_MIN_VOLUME. Returns how to put it
    back afterwards."""
    sink = "@DEFAULT_SINK@"
    try:
        muted = "yes" in _pactl("get-sink-mute", sink)
        volume = int(re.search(r"(\d+)%", _pactl("get-sink-volume", sink)).group(1))
    except (OSError, AttributeError, subprocess.SubprocessError) as e:
        log.warning("couldn't read the speaker volume: %s", e)
        return lambda: None
    if muted:
        _pactl("set-sink-mute", sink, "0")
    if volume < config.ALARM_MIN_VOLUME:
        _pactl("set-sink-volume", sink, f"{config.ALARM_MIN_VOLUME}%")

    def restore():
        if volume < config.ALARM_MIN_VOLUME:
            _pactl("set-sink-volume", sink, f"{volume}%")
        if muted:
            _pactl("set-sink-mute", sink, "1")
    return restore


def _gain(t):
    """Volume (of full) t seconds into ringing: rising evenly in decibels, which sounds like a
    steady climb, from START_GAIN to full at RAMP_SECONDS."""
    return START_GAIN ** (1 - np.minimum(t / RAMP_SECONDS, 1))


def ring(alarm):
    """Play alarm's sound, louder and louder, until stop() or RING_SECONDS. Blocks."""
    global _ringing
    from benji.tools import spotify
    name = alarm["sound"]
    if name not in SOUNDS:
        name = random.choice(list(SOUNDS))
    loop = sound(name)
    r = {"alarm": alarm, "stop": threading.Event(), "hush": threading.Event()}
    restore = _make_audible()
    spotify.duck(True)
    _ringing = r
    log.info("alarm %d ringing (%s)", alarm["id"], name)
    for fn in on_ring:
        fn()
    chunk = RATE // 10  # 0.1 s at a time, so hushing takes effect quickly
    written, pos = 0, 0
    try:
        while not r["stop"].is_set() and written < RING_SECONDS * RATE:
            if r.get("proc") is None or r["proc"].poll() is not None:
                r["proc"] = _paplay()  # first time, or paplay died (PipeWire restarted)
            idx = (pos + np.arange(chunk)) % len(loop)
            gain = _gain((written + np.arange(chunk)) / RATE)
            if r["hush"].is_set():
                gain = np.minimum(gain, HUSH_GAIN)
            samples = (loop[idx] * gain * 32767).astype(np.int16)
            try:
                r["proc"].stdin.write(samples.tobytes())  # blocks: paplay paces it
            except (BrokenPipeError, ValueError):
                if r["stop"].is_set():
                    break
                time.sleep(0.5)
                continue
            pos, written = (pos + chunk) % len(loop), written + chunk
    finally:
        if r.get("proc"):
            r["proc"].kill()
            r["proc"].wait()
        if r.get("stopped_by_owner") and not r.get("snoozed"):
            for fn in on_stop:
                try:
                    fn(alarm)
                except Exception:
                    log.exception("alarm %d: an on_stop function failed", alarm["id"])
        _ringing = None
        spotify.duck(False)
        restore()
    if not r.get("stopped_by_owner"):
        log.info("alarm %d rang %d minutes unanswered", alarm["id"], RING_SECONDS // 60)
        notify.post(f"Your {_written(alarm['at'], datetime.now(TZ))} alarm rang for "
                    f"{RING_SECONDS // 60} minutes and nobody turned it off.")


def preview(name, seconds=4.0):
    """A few seconds of a sound at a comfortable volume, to choose one."""
    loop = sound(name)
    n = int(seconds * RATE)
    samples = (np.resize(loop, n) * 0.5 * 32767).astype(np.int16)
    subprocess.run(["paplay", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1",
                    "--client-name=Benji alarm", "--stream-name=Alarm preview"],
                   input=samples.tobytes(), timeout=seconds + 10)


_previews = []  # sound names to play once the reply announcing them has been said/sent


def after_reply():
    """Play any sound preview the last reply promised."""
    while _previews:
        preview(_previews.pop(0))


def _scheduler():
    while True:
        now = datetime.now(TZ)
        due = [a for a in alarms() if a["at"] <= now]
        for alarm in due:
            remove({alarm["id"]})
            late = (now - alarm["at"]).total_seconds()
            if late > RING_SECONDS:  # Benji wasn't running at the time
                notify.post(f"I missed your {_written(alarm['at'], now)} alarm: I wasn't "
                            "running then.")
                continue
            try:
                ring(alarm)
            except Exception:
                log.exception("alarm %d failed to ring", alarm["id"])
                notify.post("Your alarm failed to ring. Sorry, sir.")
        if due:
            continue  # more may have come due while that one rang
        _wake.wait(timeout=1.0)
        _wake.clear()


def start():
    threading.Thread(target=_scheduler, name="alarms", daemon=True).start()
    if (n := len(alarms())):
        log.info("%d alarm(s) set; next at %s", n, alarms()[0]["at"])


# --- Understanding requests ---------------------------------------------------------------

_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50}
_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def normalize(text):
    """Lowercase words with numbers as digits: "Set an alarm for seven-thirty A.M." ->
    "set an alarm for 7 30 am"; "7.30" -> "7:30"."""
    s = text.lower().replace("’", "'")
    s = re.sub(r"\b([ap])\.?\s?m\b\.?", r" \1m", s)
    s = re.sub(r"(\d)\.(\d\d)\b", r"\1:\2", s)
    s = re.sub(r"(\d)(am|pm)\b", r"\1 \2", s)
    s = re.sub(r"o'?\s?clock", " ", s)
    s = s.replace("'", "")
    s = re.sub(r"[^a-z0-9: ]+", " ", s)
    words, out, i = s.split(), [], 0
    while i < len(words):
        w = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if w in _TENS:
            n = _TENS[w]
            if 0 < _UNITS.get(nxt, 0) < 10:
                n, i = n + _UNITS[nxt], i + 1
            out.append(str(n))
        elif w in _UNITS:
            out.append(str(_UNITS[w]))
        elif w in ("oh", "o") and out and out[-1].isdigit() and 0 < _UNITS.get(nxt, 0) < 10:
            out.append(f"0{_UNITS[nxt]}")
            i += 1
        else:
            out.append(w)
        i += 1
    return " ".join(out)


_DURATIONS = (r"((?:(?:an?|half an?|\d+(?::\d+)?) (?:and a half )?"
              r"(?:hours?|hrs?|minutes?|mins?)(?: and a half)?(?: and)? ?)+)")
_RELATIVE = re.compile(rf"\b(?:in|for) {_DURATIONS}|\b{_DURATIONS}from now\b")
_ONE_DURATION = re.compile(r"(?:an?|half an?|\d+) (?:and a half )?(?:hours?|hrs?|minutes?|mins?)"
                           r"(?: and a half)?")
_TIME = re.compile(r"(?<![\d:])(?:(?P<compact>\d{3,4})|(?P<h>\d{1,2})(?::(?P<m>\d\d)| (?P<m2>\d\d)"
                   r"(?! (?:minutes?|mins?|hours?|hrs?)\b))?)(?: (?P<ap>am|pm))?(?![\d:])")
_PAST = re.compile(r"\b(half|quarter|\d{1,2}) (?:minutes? )?(past|after|to|before) (\d{1,2})\b")


def _minutes_in(text):
    """The minutes in "an hour and a half" or "10 minutes", or None if there are none."""
    minutes = 0.0
    for num, half1, unit, half2 in re.findall(
            r"(an?|half an?|\d+)(?: (and a half))? (hours?|hrs?|minutes?|mins?)( and a half)?",
            text):
        k = 0.5 if num.startswith("half") else 1 if num in ("a", "an") else int(num)
        k += 0.5 if half1 or half2 else 0
        minutes += k * (60 if unit.startswith("h") else 1)
    return minutes or None


def _relative(n):
    m = _RELATIVE.search(n)
    return _minutes_in(m.group(1) or m.group(2)) if m else None


def _clock_time(n):
    """(hour, minute, "am"/"pm"/None) of the time in n, or None. A time after "at" or "for" is
    preferred ("the one at 7": 7, not 1)."""
    if re.search(r"\bnoon\b|\bmidday\b", n):
        return 12, 0, "pm"
    if re.search(r"\bmidnight\b", n):
        return 0, 0, None
    ap = "am" if re.search(r"\bmorning\b", n) else (
        "pm" if re.search(r"\b(?:afternoon|evening|tonight|night)\b", n) else None)
    if m := _PAST.search(n):
        amount = {"half": 30, "quarter": 15}.get(m[1]) or int(m[1])
        h = int(m[3])
        if m[2] in ("to", "before"):
            h, minute = (h - 1) % 24, 60 - amount
        else:
            minute = amount
        return (h, minute, ap) if 0 <= h < 24 and 0 <= minute < 60 else None
    candidates = [t for t in _TIME.finditer(n)]
    after = [t for t in candidates if re.search(r"\b(?:at|for|to|by)\s*$", n[:t.start()])]
    for t in after + candidates:
        if t["compact"]:
            h, minute = divmod(int(t["compact"]), 100)
        else:
            h, minute = int(t["h"]), int(t["m"] or t["m2"] or 0)
        when = t["ap"] or ap
        if when and not 1 <= h <= 12:
            continue
        if 0 <= h < 24 and 0 <= minute < 60:
            return h, minute, when
    return None


def parse_time(text, now=None):
    """When the alarm in text should go off, or None if it names no time."""
    now = now or datetime.now(TZ)
    n = normalize(text)
    if (minutes := _relative(n)) is not None:
        return (now + timedelta(minutes=minutes)).replace(microsecond=0)
    if (found := _clock_time(n)) is None:
        return None
    h, minute, ap = found
    if ap:
        hours = [h % 12 + (12 if ap == "pm" else 0)]
    elif h == 0 or h > 12:
        hours = [h]
    else:
        hours = [h % 12, h % 12 + 12]  # 7 could be 7 am or 7 pm: whichever comes first
    day = None
    if re.search(r"\btomorrow\b", n):
        day = now.date() + timedelta(days=1)
    elif m := re.search(r"\b(" + "|".join(_DAYS) + r")\b", n):
        ahead = (_DAYS.index(m[1]) - now.weekday()) % 7
        day = now.date() + timedelta(days=ahead)
    times = []
    for hour in hours:
        if day is None:
            at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            times.append(at if at > now else at + timedelta(days=1))
        else:
            at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)
            if at <= now:
                at += timedelta(days=7)  # "Saturday" on a Saturday afternoon: next week
            times.append(at)
    if day is not None and len(times) == 2:
        return times[0]  # "tomorrow at 7": for an alarm, the morning
    return min(times)


def _when_words(at, now):
    from benji.voice import clock_words
    days = (at.date() - now.date()).days
    if days == 0:
        day = "tonight" if at.hour >= 17 else "today"
    elif days == 1:
        day = "tomorrow"
    elif days < 7:
        day = f"on {at:%A}"
    else:
        day = f"on {at:%B} {at.day}"
    return f"{clock_words(at)} {day}"


def _written(at, now):
    days = (at.date() - now.date()).days
    day = "today" if days == 0 else "tomorrow" if days == 1 else f"{at:%a %b} {at.day}"
    return f"{at:%-I:%M %p} {day}"


def _say(at, now, channel):
    return _when_words(at, now) if channel == "voice" else _written(at, now)


def _count(n, channel):
    from benji.voice import _number
    return _number(n) if channel == "voice" and n < 60 else str(n)


# --- The first event of the day -----------------------------------------------------------
# A morning alarm should be BEFORE_FIRST_EVENT minutes or more before the day's first event
# that isn't a class. The calendar is a nicety: if it doesn't answer quickly, nothing is said.

BEFORE_FIRST_EVENT = config.ALARM_BEFORE_FIRST_EVENT  # minutes
CALENDAR_TIMEOUT = 6  # seconds to wait for the calendar before giving up on the warning (the
# first call after a restart took over 4 s)
_SECTION = re.compile(r"\b([A-Z]{3,4} \d{3}[A-Z]?) \d{3}\b")  # "ELEC 353 003" -> "ELEC 353"


def first_event(day):
    """The first event on day (a date) the owner has to be at, or None. Lectures and tutorials
    (Classes other than labs), all-day events and due-work entries ("Lab report due") don't
    count; tests do. None too if the calendar fails or takes over CALENDAR_TIMEOUT seconds."""
    from concurrent.futures import ThreadPoolExecutor
    from benji import proactive
    from benji.tools import icloud_calendar
    start = datetime(day.year, day.month, day.day, tzinfo=TZ)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        found = pool.submit(icloud_calendar.events, start, start + timedelta(days=1)
                            ).result(timeout=CALENDAR_TIMEOUT)
    except Exception as e:  # includes the timeout
        log.warning("first event of %s: no calendar (%s)", day, repr(e))
        return None
    finally:
        pool.shutdown(wait=False)  # a lookup still going carries on without us
    counted = [e for e in found
               if isinstance(e["start"], datetime) and e["start"].date() == day
               and (e["calendar"] != "Classes" or proactive.is_lab(e))
               and not _due_marker(e)]
    return min(counted, key=lambda e: e["start"], default=None)


def _due_marker(event):
    """A due-work entry ("Lab report due", or one with no length), not something to be at; a
    "Project meeting" with a length still counts."""
    from benji import proactive
    return proactive.deadline_kind(event) == "work" and (
        re.search(r"\bdue\b", event["title"], re.I) is not None
        or not event["end"] or event["end"] <= event["start"])


def morning_alarm(day):
    """The earliest alarm on day (a date) that is meant to wake the owner (4 am to noon), or
    None."""
    from benji import proactive
    return next((a for a in alarms() if a["at"].date() == day
                 and proactive.MORNING_FROM <= a["at"].hour < proactive.BRIEFING_LATEST_HOUR), None)


def too_late(alarm_at, event):
    return event["start"] - alarm_at < timedelta(minutes=BEFORE_FIRST_EVENT)


def _clock(at, channel):
    from benji.voice import clock_words
    return clock_words(at) if channel == "voice" else f"{at:%-I:%M %p}"


def event_name(event, channel):
    """"ELEC 353 lab" (spoken: "ELEC three fifty three lab"): the course without its section,
    and a lab from the Classes calendar called a lab."""
    from benji import proactive
    name = _SECTION.sub(r"\1", event["title"])
    if proactive.is_lab(event) and not re.search(r"\blab\b", name, re.I):
        name += " lab"
    return course_words(name) if channel == "voice" else name


def course_words(name):
    """Course numbers the way they're said: "ELEC 353" -> "ELEC three fifty three", 301 ->
    "three oh one"."""
    from benji.voice import _number

    def spoken(m):
        rest = int(m[1][1:])
        tail = "hundred" if not rest else f"oh {_number(rest)}" if rest < 10 else _number(rest)
        return f"{_number(int(m[1][0]))} {tail}"
    return re.sub(r"\b(\d{3})\b", spoken, name)


def heads_up(alarm_at, event, channel):
    """The warning that an alarm at alarm_at is too close to (or after) the start of event."""
    n = BEFORE_FIRST_EVENT
    span = "half an hour" if n == 30 else "an hour" if n == 60 else f"{_count(n, channel)} minutes"
    then = ("so that's after it starts" if alarm_at >= event["start"]
            else f"so that's less than {span} before it")
    return (f"Heads up, sir: your {event_name(event, channel)} starts at "
            f"{_clock(event['start'], channel)}, {then}.")


def alarm_warning(alarm, now, channel):
    """What to add to the reply to setting alarm (a dict from add), or "": the heads-up if it is
    the day's first morning alarm and too close to the day's first event. The owner is already up
    for an alarm under an hour away, so those aren't checked."""
    morning = morning_alarm(alarm["at"].date())
    if morning is None or morning["id"] != alarm["id"] or alarm["at"] - now < timedelta(minutes=60):
        return ""
    event = first_event(alarm["at"].date())
    if event and too_late(alarm["at"], event):
        return f" {heads_up(alarm['at'], event, channel)}"
    return ""


def _sound_in(n):
    for word in n.split():
        if word in _SOUND_NAMES:
            return _SOUND_NAMES[word]
    return None


def _sound_list():
    return "classic, digital, chimes, marimba and birds"


# A request to text or email someone may well mention an alarm ("tell Hyde my alarm didn't go
# off"): that's for Claude.
_MESSAGE = re.compile(r"^(?:(?:hey |ok |okay )?(?:jarvis|benji) )?(?:can you |could you |would you |please )?"
                      r"(?:text|message|send|email|draft|reply|forward|tell|write|note|save)\b")
_CANCEL = re.compile(r"\b(?:cancel|delete|remove|clear|turn off|switch off|disable|get rid of|"
                     r"kill|unset|dont need|do not need)\b")
_QUESTION = re.compile(r"^(?:(?:hey |ok |okay )?(?:jarvis|benji) )?(?:whats?|which|whens?|is|are|do|did|"
                       r"have|any|list|show|check|tell me|how many|read)\b")
_SET = re.compile(r"\b(?:set|make|create|add|put|new|start|wake me|get me up)\b")
_SOUND_WORDS = re.compile(r"\b(?:sounds?|tones?|ringtones?|noises?)\b")
_OFF = re.compile(r"\b(?:stop|off|cancel|enough|dismiss|awake|up|quiet|shut|silence|done)\b")

_CHANGE_VERB = re.compile(r"\b(?:change|move|push|switch|shift|reschedule|rearrange|update|adjust|"
                          r"alter|modify|bump|delay|postpone|pull|bring|replace|swap|instead|"
                          r"make (?:my|the) (?:\S+ )?alarm|(?:make|set|put) (?:it|that|this)|wake me(?= (?:.* )?(?:earlier|later)\b))\b")
_ASSIGN = re.compile(r"\b(?:set|make|change|move|put|switch|reschedule|push|create|add|new|use|"
                     r"wake me|get me up)\b")
_ASSIGN_IT = re.compile(r"\b(?:set|make|change|move|reschedule|push|put) (?:it|that|this|one|"
                        r"a new|another|an alarm|the alarm|my alarm)\b")
_ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3,
             "4th": 3, "fifth": 4, "5th": 4, "earliest": 0, "soonest": 0, "last": -1,
             "latest": -1, "final": -1}
_EARLIER = re.compile(r"\b(?:earlier|sooner)\b")

# An alarm is only replaced or removed when that's plainly the command. A change word somewhere
# in the sentence isn't one ("set an alarm for 5 for my shift"): when in doubt, nothing changes.
_POLITE = (r"^(?:(?:hey|ok|okay|jarvis|benji|please|actually|so|and|also|um|uh|can you|could you|"
           r"would you|will you|can i|could i) )*")
_VERBS = (r"(?:change|move|push|switch|shift|reschedule|rearrange|update|adjust|alter|modify|bump|"
          r"delay|postpone|pull|bring|replace|swap)")
_WHICH = (r"(?:my|the|that|this|of|time|first|1st|second|2nd|third|3rd|fourth|4th|last|next|earliest|"
          r"latest|soonest|final|other|current|existing|old|morning|afternoon|evening|today|todays|"
          r"tomorrow|tomorrows|wake up|back|up|forward|\d[\d:]*|am|pm|half|quarter|past|to)")
_CHANGE_COMMAND = re.compile(
    rf"\b{_VERBS} (?:{_WHICH} )*(?:alarms?|it|that|this|one|wake up|wake me)\b"
    rf"|{_POLITE}{_VERBS} (?:back |up )?(?:to|for|from|by|\d)"
    rf"|\bmake (?:it|that|this|(?:{_WHICH} )+alarm)\b"
    r"|\b(?:set|put) (?:it|that|this)\b|\binstead\b"
    r"|\bwake me\b.*\b(?:earlier|later)\b"
    r"|\balarms?\b.{0,30}\b(?:changed|moved|pushed|rescheduled|earlier|later)\b")
# "Change it to 9, I have a meeting at 10": the reason's time isn't the alarm's.
_REASON = re.compile(r" (?:because|cause|since|as i|so i|i have|ive got|i got|i need|theres|my (?:class|meeting|lab) is)\b.*")
# "Set an alarm for 7 to move my car" only ever adds one ("instead" aside).
_PLAIN_SET = re.compile(
    _POLITE + r"(?:(?:set|add|create|make|put|start|i need|i want|give me) (?:me )?"
    r"(?:an?|another|a new|new|a second|a third) (?:\S+ ){0,3}?alarm\b|(?:wake me|get me up)\b|another alarm\b)")
# After "cancel X and": words that give the new alarm, not some other errand with a time in it.
_NEW_ALARM = re.compile(
    r"\balarms?\b|\bwake me\b|\bget me up\b|\b(?:set|make|change|move|put|switch|reschedule|push|"
    r"create|add|use) (?:(?:it|that|this|one|a|an|new|another|for|to|at|back) )*"
    r"(?:\d|half\b|quarter\b|noon\b|midnight\b|it\b|one\b)|^(?:a )?new one\b")
_NEGATED = re.compile(
    r"\b(?:dont|do not|never|wont|will not|shouldnt|should not|mustnt|must not|cant|cannot|not|didnt|"
    r"did not|no need to|dont need to|do not need to|dont want (?:you )?to|do not want (?:you )?to|"
    r"dont want you|instead of|rather than|without|avoid) (?:you )?(?:to )?(?:ever |accidentally |go and )?"
    r"(?:change|chang|move|mov|push|switch|shift|reschedul|rearrang|updat|adjust|alter|modify|bump|"
    r"delay|postpone|pull|bring|replac|swap|cancel|delet|remov|clear|turn|turning|disable|get rid|"
    r"getting rid|kill|unset|touch|set|setting|make|making|stop|mess)(?:e|ing|ling|ping)?\b"
    r"|\b(?:keep|keeping|leave|leaving) (?:(?:my|the|that|this|all|both|first|last|current|\d[\d:]*|am|pm) )*"
    r"(?:alarms?|it)\b(?! (?:\w+ )?(?:off|on chimes)\b)")
_MUSING = re.compile(
    r"^(?:(?:hey|ok|okay|jarvis|benji|so|and|um|uh) )*(?:should|shall|would it|what|whats|why|how|when|whens|"
    r"which|who|is|are|was|did|does|do i|do you think|have you|has)\b"
    r"|\b(?:should i|shall i|i might|i may|might want to|maybe i|i could|what if|if i|thinking (?:of|about)|"
    r"wondering (?:if|whether)|do you think|i forgot to|i was going to|i already)\b")
_OTHER = (r"(?:timers?|reminders?|meetings?|events?|class|classes|lab|appointments?|interviews?|lights?|"
          r"lamps?|music|spotify|card|task|shift|car|laundry|email|lecture|exam|calendar|speakers?)")
_OTHER_OBJECT = re.compile(
    rf"\b(?:{_VERBS}|cancel|delete|remove|clear|set|start|stop|add|create|put|book|schedule|"
    r"turn on|turn off|switch on|switch off) "
    r"(?:(?!(?:alarms?|it|that|one|for|before|after|because|as|so|and|then|but|to|at|since) )\S+ ){0,4}?"
    rf"{_OTHER}\b|\bremind me\b|\b(?:set|start) (?:an? )?\S* ?timer\b")
_NOT_A_TIME = re.compile(r"\b(?:volume|louder|quieter|brightness|percent)\b")


def _left_alone(n, now, channel):
    """The reply, having changed nothing, to words about alarms that mustn't change one: told
    not to, only wondering, or with another job mixed in. None if n may go ahead."""
    if _NEGATED.search(n):
        return f"I've left your alarms as they are, sir. {_list(now, channel)}"
    changing = (_CANCEL.search(n) or _CHANGE_VERB.search(n)
                or re.search(r"\b(?:stop|moving|moved|changing|changed|cancell?ing|cancell?ed)\b", n))
    if not changing or _SOUND_WORDS.search(n):
        return None
    if _MUSING.search(n):
        return f"{_list(now, channel)} I haven't changed anything, sir."
    if _OTHER_OBJECT.search(n) and not _PLAIN_SET.search(n):
        return "That sounds like more than the alarm, sir, so I've left it as it is. One thing at a time, please."
    if _NOT_A_TIME.search(n):
        return "I can't change an alarm's volume, sir, only its time or sound."
    return None

# channel -> ("time", sound), ("cancel", None) or ("move", {"sel", "to", "shift"}): what the last
# reply asked for
_pending = {}


def drop_pending(channel="voice"):
    """Forget what the last reply asked for: the owner said never mind."""
    _pending.pop(channel, None)


def local_reply(text, channel="voice", now=None):
    """The reply to an alarm request, having done it; None if text isn't about alarms."""
    now = now or datetime.now(TZ)
    n = normalize(text)
    if ringing():
        if re.search(r"\bsnooze\b", n):
            again = snooze()
            return (f"Snoozing for {_count(SNOOZE_MINUTES, channel)} minutes, sir." if again
                    else "It's already off, sir.")
        if _OFF.search(n):
            return "Alarm off, sir." if stop() else None
    pending = _pending.pop(channel, None)
    about = re.search(r"\balarms?\b|\bwake me\b|\bsnooze\b", n)
    if not about and not pending:
        return None
    if about and _MESSAGE.match(n):
        return None
    if about and (reply := _left_alone(n, now, channel)):
        return reply
    if pending and _NEGATED.search(n):
        return "I've left your alarms as they are, sir."
    # "the first alarm" answers a question about which one, though it says "alarm"
    answers = pending and (not about or (pending[0] in ("cancel", "move") and not _CANCEL.search(n)
                                         and not _SET.search(n) and not _CHANGE_VERB.search(n)
                                         and not _QUESTION.match(n)))
    if answers:
        kind, extra = pending
        if kind == "time" and (at := parse_time(text, now)):
            return _set(at, extra or _sound_in(n), now, channel)
        if kind == "cancel":
            return _cancel(n, now, channel, answering=True)
        if kind == "move" and extra["to"] is None and extra["shift"] is None:  # asked the time
            at = parse_time(text, now)
            return _change(extra["sel"], now, channel, to=at) if at else None
        if kind == "move":  # asked which one
            return _change(n, now, channel, to=extra["to"], shift=extra["shift"], answering=True)
        return None  # moved on to something else
    if re.search(r"\bsnooze\b", n):
        return "Nothing's ringing, sir."
    if (change := _parse_change(n)) is not None:
        if "reply" in change:
            return change["reply"]
        if change.get("ask"):
            _pending[channel] = ("move", {"sel": change["sel"], "to": None, "shift": None})
            return "What time should I change it to, sir?"
        to = change.get("to")
        return _change(change["sel"], now, channel, to=parse_time(to, now) if to else None,
                       shift=change.get("shift"),
                       sound_name=_sound_in(to) if to and re.search(r"\bwith\b", to) else None)
    if _CANCEL.search(n) or (re.search(r"\bstop\b", n) and not _SOUND_WORDS.search(n)):
        return _cancel(n, now, channel)
    if _SOUND_WORDS.search(n) or (_sound_in(n) and not _clock_time(n) and not _relative(n)):
        if reply := _sounds(n, channel):
            return reply
    if _QUESTION.match(n):
        return _list(now, channel)
    if at := parse_time(text, now):
        return _set(at, _sound_in(n), now, channel)
    if _SET.search(n):
        _pending[channel] = ("time", _sound_in(n))
        return "For what time, sir?"
    return ("I can set, list or cancel alarms, sir. Say, for example, set an alarm for "
            "seven thirty." if channel == "voice" else
            "I can set, list or cancel alarms: e.g. `set an alarm for 7:30 tomorrow with birds`, "
            "`what alarms do I have`, `cancel my 7:30 alarm`, `alarm sounds`.")


def _soon(at, now, channel):
    """What a spoken reply adds for an alarm less than an hour away."""
    if at - now >= timedelta(minutes=60) or channel != "voice":
        return ""
    minutes = max(1, round((at - now).total_seconds() / 60))
    return f". That's in {_count(minutes, channel)} minute{'s' if minutes != 1 else ''}"


def _set(at, sound_name, now, channel, intro="Alarm set for "):
    if sound_name and sound_name not in SOUNDS and sound_name != "random":
        sound_name = None
    for a in alarms():
        if a["at"] == at:
            return f"You already have an alarm at {_say(at, now, channel)}, sir."
    alarm = add(at, sound_name)
    reply = f"{intro}{_say(at, now, channel)}"
    if sound_name:
        reply += f", with {alarm['sound']}"
    return reply + _soon(at, now, channel) + "." + alarm_warning(alarm, now, channel)


def _has_time(text):
    return _clock_time(text) is not None or _relative(text) is not None


def _protect(n):
    """Keep the "to" of "quarter to nine" from being taken for "move it to"."""
    return re.sub(r"(?<![\d:])\b(half|quarter|\d{1,2}) ((?:minutes? )?)to\b", r"\1 \2_to_", n)


def _parse_change(n):
    """A request to change an alarm, as {"sel": words saying which, "to": words saying when} or
    {"sel", "shift": minutes}; {"sel", "ask": True} when it names no time; {"reply"} for a
    reply as is; None if n isn't one. "cancel X and set Y" and "set Y and cancel X" count."""
    if _SOUND_WORDS.search(n):
        return None
    # "set a new one" is not "set a new 1 o'clock"
    n = re.sub(r"\b(new|another|a|the|that|this|which|other|set|make|put|add|create) 1\b"
               r"(?! ?(?:am|pm|alarm|\d|:))", r"\1 one", n)
    if cancel := _CANCEL.search(n):
        after = n[cancel.end():]
        split = re.search(r"\b(?:and|then|but)\b", after)
        first, second = (after[:split.start()], after[split.end():]) if split else (after, "")
        if _ASSIGN.search(second) and _NEW_ALARM.search(second) and _has_time(second):
            return {"sel": first, "to": second}
        if _ASSIGN_IT.search(second):  # "cancel it and make it banana": nothing is touched
            return {"sel": first, "ask": True}
        before = re.sub(r"\b(?:and|then|but|also)\s*$", "", n[:cancel.start()].strip())
        if (_ASSIGN.search(before) and _NEW_ALARM.search(before) and _has_time(before)
                and not _ASSIGN.search(after)):
            return {"sel": after, "to": before}
        return None
    if not _CHANGE_VERB.search(n) or not _CHANGE_COMMAND.search(n):
        return None
    if _PLAIN_SET.search(n) and not re.search(r"\binstead\b", n) and (
            _clock_time(n) is not None or not re.search(r"\b(?:earlier|sooner|later)\b", n)):
        return None
    n = _protect(n)
    if (m := re.search(r"\bfrom (.+?) to (.+)", n)) and _has_time(m[2]):
        return {"sel": m[1], "to": m[2].replace("_to_", "to")}
    if (m := re.search(r"\binstead of (.+)", n)) and _has_time(n[:m.start()]):
        return {"sel": m[1], "to": n[:m.start()].replace("_to_", "to")}
    if (minutes := _minutes_in(n)) and not _relative(n):  # "push my alarm back ten minutes"
        sel = _ONE_DURATION.sub(" ", n)
        if _EARLIER.search(n):
            sign = -1
        elif re.search(r"\blater\b", n):
            sign = 1
        elif re.search(r"\b(?:bring|pull|up)\b", n):
            sign = -1
        elif re.search(r"\b(?:back|push|delay|postpone|forward|ahead)\b", n):
            sign = 1
        else:
            return {"reply": "Earlier or later, sir? For example, push my alarm back ten minutes."}
        return {"sel": sel, "shift": sign * minutes}
    tos = list(re.finditer(r"\b(?:to|into)\b", n))
    marker = (tos[-1] if tos else re.search(r"\b(?:for|at)\b", n)
              or re.search(r"\b(?:make|set|put) (?:it|that|this|my alarm|the alarm)\b", n))
    sel, to = (n[:marker.start()], n[marker.end():]) if marker else ("", n)
    to = to.replace("_to_", "to")
    if _has_time(reasonless := _REASON.sub("", to)):
        to = reasonless
    if _has_time(to):
        return {"sel": sel.replace("_to_", "to"), "to": to}
    if (re.search(r"\b(?:change|move|reschedule|push|shift)\b", n) and not _QUESTION.match(n)
            and not _sound_in(n)):
        return {"sel": n.replace("_to_", "to"), "ask": True}
    return None


def _select(set_, n, now, channel):
    """Which of the alarms in set_ the words n pick out: (alarms, "") or, if n doesn't say,
    (None, "") or, if it names one that isn't there, ([], the reply to say so)."""
    words = n.split()
    for i, w in enumerate(words):
        if w in _ORDINALS or (w == "next" and words[i + 1:i + 2] in (["alarm"], ["one"])):
            k = _ORDINALS.get(w, 0)
            if k >= len(set_):
                return [], f"There's no {w} alarm, sir. {_list(now, channel)}"
            return [set_[k]], ""
    if _clock_time(n) is None:
        return None, ""
    target = parse_time(n, now)
    found = [a for a in set_ if (a["at"].hour, a["at"].minute) == (target.hour, target.minute)]
    if not found:  # "the 7 alarm" may mean 7 pm as well as the 7 am it parsed as
        found = [a for a in set_ if a["at"].minute == target.minute
                 and a["at"].hour % 12 == target.hour % 12]
    if not found:
        return [], f"There's no alarm at that time, sir. {_list(now, channel)}"
    return found, ""


def _change(sel, now, channel, to=None, shift=None, sound_name=None, answering=False):
    """Replace the alarm sel picks out (the only one, if sel doesn't say) with one at to, or
    shift minutes later. Sets the new one before removing the old, and touches nothing if the
    time isn't usable. With no alarms, to is just set. None if answering and sel picks none."""
    set_ = alarms()
    if to is None and shift is None:
        return "I didn't catch a time, sir, so I've left your alarms as they are."
    if not set_:
        if to is None:
            return "You have no alarms to move, sir."
        return _set(to, sound_name, now, channel,
                    intro="You have no alarm to change, sir, so I've set one for ")
    if to is not None and re.search(r"\b(?:all|every|both|alarms)\b", sel):  # "cancel all and set 8"
        reply = _set(to, sound_name, now, channel)
        remove({a["id"] for a in set_ if a["at"] != to})
        return f"Cancelled your other alarms. {reply}"
    found, problem = _select(set_, sel, now, channel)
    if problem:
        return problem
    if found is None and len(set_) > 1:
        if answering:
            return None
        _pending[channel] = ("move", {"sel": "", "to": to, "shift": shift})
        goal = f" to {_say(to, now, channel)}" if to else ""
        return f"{_list(now, channel)} Which one should I change{goal}, sir?"
    old = (found or set_)[0]
    new_at = to if to is not None else old["at"] + timedelta(minutes=shift)
    if new_at <= now:
        return f"That would be in the past, sir, so your alarm stays at {_say(old['at'], now, channel)}."
    if new_at == old["at"]:
        return f"That alarm is already at {_say(new_at, now, channel)}, sir."
    if any(a["at"] == new_at for a in set_):
        return (f"You already have an alarm at {_say(new_at, now, channel)}, sir, so I haven't "
                "changed anything.")
    if sound_name and sound_name not in SOUNDS and sound_name != "random":
        sound_name = None
    with _lock:
        alarm = add(new_at, sound_name or old["sound"])
        remove({old["id"]})
    was = (_clock(old["at"], channel) if old["at"].date() == new_at.date()
           else _say(old["at"], now, channel))
    reply = f"Alarm moved from {was} to {_say(new_at, now, channel)}"
    if sound_name:
        reply += f", with {alarm['sound']}"
    return reply + _soon(new_at, now, channel) + "." + alarm_warning(alarm, now, channel)


def _cancel(n, now, channel, answering=False):
    set_ = alarms()
    if not set_:
        return "You have no alarms set, sir."
    if re.search(r"\b(?:all|every|both|alarms|everything)\b", n):
        remove({a["id"] for a in set_})
        if len(set_) == 1:
            return "Alarm cancelled."
        return ("Both alarms cancelled." if len(set_) == 2
                else f"All {_count(len(set_), channel)} alarms cancelled.")
    found, problem = _select(set_, n, now, channel)
    if problem:
        return problem
    if found is not None:
        remove({a["id"] for a in found})
        return f"Cancelled your {_say(found[0]['at'], now, channel)} alarm."
    if len(set_) == 1:
        remove({set_[0]["id"]})
        return f"Cancelled your {_say(set_[0]['at'], now, channel)} alarm."
    if answering:
        return None
    _pending[channel] = ("cancel", None)
    return f"{_list(now, channel)} Which one, or all of them?"


def _list(now, channel):
    set_ = alarms()
    if not set_:
        return "You have no alarms set, sir."
    times = [_say(a["at"], now, channel) for a in set_]
    if len(times) == 1:
        return f"You have one alarm, at {times[0]}."
    listed = ", ".join(times[:-1]) + f" and {times[-1]}"
    return f"You have {_count(len(times), channel)} alarms: {listed}."


def _sounds(n, channel):
    name = _sound_in(n)
    if name and re.search(r"\b(?:change|switch|make|use|default|set|always)\b", n):
        if name == "random":
            set_default_sound("random")
            return "Alarms will play a different sound each time, sir."
        set_default_sound(name)
        return f"Alarms will play {name} from now on, sir."
    if name and name != "random" and re.search(r"\b(?:play|test|preview|hear|try|sounds? like|"
                                                r"what does)\b", n):
        _previews.append(name)
        return f"This is {name}."
    if re.search(r"\b(?:what|which|list|options|available|have|choose|pick|are there)\b", n):
        return (f"The alarm sounds are {_sound_list()}. Yours is {default_sound()}.")
    return None


if __name__ == "__main__":
    import sys
    if sys.argv[1:2] == ["--play"]:
        for name in sys.argv[2:] or SOUNDS:
            print(name)
            preview(name)
    else:
        now = datetime.now(TZ)
        text = " ".join(sys.argv[1:])
        print("normalized:", normalize(text))
        print("time:", parse_time(text, now))
