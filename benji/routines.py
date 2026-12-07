"""Goodnight and good morning.

"Hey Benji, goodnight" (or "I'm going to bed"): the lights go off, Benji says goodnight and
when the alarm is, then do not disturb goes on, until the good morning routine. If an OnQ
assignment or quiz is due later tonight (before 4 am) and isn't handed in, the first goodnight
does none of that: the lights stay on and Benji says what's still to hand in. Said again,
goodnight goes ahead.

Good morning: when the owner turns off a morning alarm (4 am to noon; not a snooze, nor one
that rang out), once a day, or whenever they say "good morning": do not disturb goes off, the
lights come on one by one, and Benji says good morning and the time, then reads out the
morning briefing. That's the one proactive put together before the alarm and posted in
#benji (data/briefing.json), so nothing is looked up twice; if there isn't one yet, it's put
together (and posted) now. Then how a delayed project that ran overnight went, if one did.

The voice loop (benji/voice.py) runs them; in Discord, "goodnight" and "good morning" do the
same without the talking. Goodnight also lets tonight's auto todos run (benji/auto_todo.py).
"""

import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timedelta

from benji import alarms, auto_todo, proactive, project
from benji.tools import dnd, kasa, tracker
from benji.tools.clock import TZ

log = logging.getLogger(__name__)

BRIEFING_WAIT = 90  # seconds to wait for a briefing still being put together
HOMEWORK_WAIT = 8  # seconds goodnight waits for OnQ before going ahead without it
ALARM_AHEAD = timedelta(hours=18)  # goodnight mentions an alarm set within this long

pending = threading.Event()  # a morning alarm was just turned off: the voice loop says good morning
_last_alarm_morning = None  # the day a turned-off alarm last started good morning
_held_for = set()  # OnQ items a goodnight has already been held for: the next one goes ahead


def alarm_stopped(alarm):
    """alarms.on_stop: the owner turned an alarm off. A morning one starts good morning, once
    a day. One set for before the up-by time ticks that goal in the habit tracker."""
    global _last_alarm_morning
    tracker.alarm_turned_off(alarm)  # in the background
    now = datetime.now(TZ)
    if proactive.MORNING_FROM <= now.hour < proactive.BRIEFING_LATEST_HOUR \
            and _last_alarm_morning != now.date():
        _last_alarm_morning = now.date()
        log.info("alarm %d turned off in the morning: good morning", alarm["id"])
        pending.set()


# A bare goodnight or good morning: the whole message must match, so "good morning, what's the
# weather" still goes to Claude.
_FILLER = r"(?:hey |ok |okay |jarvis |benji |well |)*"
_END = r"(?: jarvis| benji| sir| then| everyone| all)*"
_MORNING = re.compile(_FILLER + r"(?:good ?morning|morning)" + _END)
# Goodnight is often said twice, around a thanks or the wake word, or with the lights (which it
# turns off anyway): "Thank you. Night Jarvis", "Good night Hey Jarvis, good night", "Lights
# off, goodnight". "late" and "to" are a misheard "hey" ("late, goodnight"). Anything else in
# it ("text Sam goodnight", "what time did I say goodnight") still goes to Claude.
_NIGHT_SAID = (r"(?:good ?night|good ?nite|g ?night|nite|night night|nighty night|night|"
               r"(?:i m |im |i am )?(?:going|off|heading) to (?:bed|sleep)|"
               r"time (?:for|to go to) bed|bedtime)")
_LIGHTS = (r"(?:(?:turn|switch) off (?:the |all the |all |my )?lights?|"
           r"(?:(?:turn|switch) )?(?:the |all the |all |my )?lights? off)")
_NIGHT_LEAD = (r"(?:hey|hi|ok|okay|yo|jarvis|benji|well|so|right|alright|all right|oh|um|uh|"
               r"and|thank you|thanks|cheers|to|late|it s late|" + _LIGHTS + ")")
_NIGHT_TAIL = (r"(?:(?:hey |hi |ok |okay )?(?:jarvis|benji)|sir|then|everyone|all|and|"
               r"thank you|thanks|" + _LIGHTS + ")")
_NIGHT_ONCE = rf"(?:{_NIGHT_LEAD} )*{_NIGHT_SAID}(?: {_NIGHT_TAIL})*"
_NIGHT = re.compile(rf"{_NIGHT_ONCE}(?: {_NIGHT_ONCE})*")


def request(text):
    """"night" or "morning" if text is a bare goodnight or good morning, else None."""
    words = " ".join(re.sub(r"[^a-z ]+", " ", text.lower().replace("'", " ")).split())
    if _NIGHT.fullmatch(words):
        return "night"
    if _MORNING.fullmatch(words):
        return "morning"
    return None


def _first_event_note(now, channel):
    """For goodnight: the first event of the morning ahead (today, if it's before MORNING_FROM)
    when there's no alarm for it, or the heads-up if the alarm is too late for it. "" if there's
    nothing to say, or the calendar didn't answer."""
    day = now.date() + (timedelta() if now.hour < proactive.MORNING_FROM else timedelta(days=1))
    event = alarms.first_event(day)
    if event is None:
        return ""
    alarm = alarms.morning_alarm(day)
    if alarm is None:
        when = "tomorrow" if day > now.date() else "today"
        return (f" Your first event {when} is {alarms.event_name(event, channel)}, "
                f"at {alarms._clock(event['start'], channel)}.")
    if alarms.too_late(alarm["at"], event):
        return f" {alarms.heads_up(alarm['at'], event, channel)}"
    return ""


def _due_tonight(now):
    """OnQ assignments and quizzes due from now until 4 am that aren't handed in, each asked
    of OnQ again (a group member may have just submitted)."""
    day = now.date() + (timedelta() if now.hour < proactive.MORNING_FROM else timedelta(days=1))
    until = datetime.combine(day, datetime.min.time(), TZ).replace(hour=proactive.MORNING_FROM)
    work = [i for i in proactive.onq_items(now, until)
            if i["kind"] in proactive.ONQ_KINDS and not i["submitted"]]

    def handed_in(item):
        try:
            return proactive.onq.submitted(item)
        except Exception as e:  # can't tell: it's mentioned
            log.warning("goodnight: OnQ didn't say if %s is handed in: %s", item["title"], e)
            return None
    with ThreadPoolExecutor(max_workers=4) as pool:
        done = list(pool.map(handed_in, work))
    return [i for i, d in zip(work, done) if not d]


def homework_hold(channel):
    """What to say instead of goodnight when OnQ work due tonight isn't handed in, the first
    time goodnight is said for it; None to go ahead with goodnight. OnQ not answering within
    HOMEWORK_WAIT seconds, or failing, never holds goodnight up."""
    now = datetime.now(TZ)
    pool = ThreadPoolExecutor(max_workers=1)
    job = pool.submit(_due_tonight, now)
    pool.shutdown(wait=False)
    try:
        work = job.result(timeout=HOMEWORK_WAIT)
    except TimeoutError:
        log.warning("goodnight: OnQ took too long, going ahead")
        return None
    except Exception:
        log.exception("goodnight: no OnQ check")
        return None
    if all(i["id"] in _held_for for i in work):
        return None
    _held_for.update(i["id"] for i in work)
    things = [f"{proactive.work_name(i, channel)} "
              + ("closes" if i["kind"] == "quiz" else "is due")
              + f" at {alarms._clock(i['when'], channel)}" for i in work]
    if len(things) == 1:
        quiz = work[0]["kind"] == "quiz"
        said = (f"Before you go, sir: your {things[0]}, and "
                + ("you haven't done it yet." if quiz else "it isn't handed in yet."))
    else:
        said = (f"Before you go, sir: you've {len(things)} things still to hand in tonight. "
                + "; ".join(t[0].upper() + t[1:] for t in things) + ".")
    return said + " I've left the lights on. Say goodnight again if you're turning in anyway."


def goodnight(channel):
    """Turn the lights off; returns what to say: goodnight, when the alarm is, and any light
    that didn't answer. The caller turns do not disturb on once it's been said (with it on,
    the voice would only post it). Before the bed-by time, it ticks that goal in the habit
    tracker (in the background)."""
    tracker.goodnight_said()
    auto_todo.goodnight_said()  # tonight's auto todos may run
    lights = kasa.switch_all("off")
    now = datetime.now(TZ)
    reply = "Goodnight, sir."
    upcoming = [a for a in alarms.alarms() if a["at"] - now < ALARM_AHEAD]
    if upcoming:
        reply += f" Your alarm is set for {alarms._say(upcoming[0]['at'], now, channel)}."
    else:
        reply += " There's no alarm set for the morning."
    reply += _first_event_note(now, channel)
    if lights != "Lights off, sir.":  # switch_all's answer when every light went off
        reply += f" {lights}"
    return reply


SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def _sentences(text):
    return [s for s in SENTENCE_END.split(text.strip()) if s]


def good_morning(speak):
    """The morning routine, blocking until it's done. speak(texts) says a list of sentences
    and returns False if the owner said stop, which skips the rest. Never raises."""
    from benji.voice import clock_words  # voice imports this module

    pending.clear()
    try:
        if dnd.active():
            dnd.set_dnd(False)
        pool = ThreadPoolExecutor(max_workers=1)
        job = pool.submit(proactive.briefing)  # at once if it's ready, as it usually is
        pool.shutdown(wait=False)
        lights = {}
        switching = threading.Thread(target=kasa.lights_up, args=(lights,),
                                     name="morning-lights", daemon=True)
        switching.start()
        if speak([f"Good morning, sir. It's {clock_words(datetime.now(TZ))}."]) is False:
            return
        said = []
        switching.join(timeout=2)  # still going after that: say nothing about them
        if not switching.is_alive() and kasa.lights_up_line(lights):
            said.append(kasa.lights_up_line(lights))
        if not job.done():
            if speak(said + ["Your briefing is on its way."]) is False:
                return
            said = []
        try:
            said += _sentences(job.result(timeout=BRIEFING_WAIT)["spoken"])
        except TimeoutError:
            said.append("Your briefing is taking too long, I'm afraid; it'll be in Discord.")
        except Exception:
            log.exception("good morning: no briefing")
            said.append("I couldn't put the briefing together, I'm afraid.")
        said += project.news()  # a delayed project that ran overnight
        speak(said)
    except Exception:
        log.exception("good morning failed")


def written(routine):
    """Goodnight or good morning from Discord: the same, with a written reply."""
    if routine == "night":
        if (held := homework_hold("discord")) is not None:
            return held
        reply = goodnight("discord")
        dnd.set_dnd(True)
        return reply
    if dnd.active():
        dnd.set_dnd(False)
    lights = {}
    kasa.lights_up(lights)
    reply = "Good morning, sir."
    if line := kasa.lights_up_line(lights):
        reply += f" {line}"
    try:
        proactive.briefing()  # posted in #benji when it's put together, so it's there already
        return reply + " Your briefing is above."
    except Exception:
        log.exception("good morning: no briefing")
        return reply + " I couldn't put the briefing together, I'm afraid."


if __name__ == "__main__":
    import sys

    for line in sys.argv[1:] or ["goodnight", "hey benji good night", "good morning benji",
                                 "good morning what's the weather", "i'm going to bed"]:
        print(f"{line!r}: {request(line)}")
