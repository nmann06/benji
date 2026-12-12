"""Eyesight mode (the 20-20-20 rule): every EYESIGHT_MINUTES, from when it was turned on, Benji
says "Eyesight." as a reminder to look at something far away. Handled here, never by Claude:
"eyesight", "eyesight mode" and "20 20 20" (alone, or with turn on / start / enable) turn it on,
"eyesight off", "stop eyesight" and the like turn it off, and a bare phrase toggles. Matched in
the voice loop and the Discord bot like the alarm requests.

The reminder goes out through voice.say, so it waits for a conversation in progress, "stop" cuts
it off and no follow-up window opens. It is never posted to Discord. Do not disturb turns the
mode off, and a reminder that falls while an alarm rings is skipped, not queued. The state is
kept in data/eyesight.json, so a restart carries on with the same rhythm.
"""

import json
import logging
import os
import re
import threading
import time

from benji import alarms, config, notify
from benji.tools import dnd

log = logging.getLogger(__name__)

STATE = config.ROOT / "data" / "eyesight.json"
MESSAGE = "Eyesight."
SINK = "voice-eyesight"  # voice.say that drops the reminder under do not disturb, never posts it
GRACE = 60  # seconds: a reminder missed by longer (Benji was off) is skipped, not said late
_lock = threading.Lock()
_changed = threading.Event()  # the scheduler looks again now


def interval():
    """Seconds between reminders."""
    return max(config.EYESIGHT_MINUTES, 1) * 60


def _load():
    try:
        state = json.loads(STATE.read_text())
        return {"on": bool(state["on"]), "start": float(state["start"]),
                "last": float(state.get("last") or 0)}
    except (OSError, ValueError, KeyError, TypeError):
        return {"on": False, "start": 0.0, "last": 0.0}


def _save(state):
    STATE.parent.mkdir(exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, STATE)


def active():
    return _load()["on"]


def set_mode(on, now=None):
    """Turn it on (counting from now) or off. Returns whether the state changed."""
    now = time.time() if now is None else now
    with _lock:
        state = _load()
        if state["on"] == bool(on):
            return False
        _save({"on": bool(on), "start": now, "last": 0.0})
    log.info("eyesight mode %s", "on" if on else "off")
    _changed.set()
    return True


def tick(now=None):
    """Say the reminder if one is due: once per interval since it was turned on, never while do
    not disturb is on (that turns the mode off) or an alarm rings. Returns whether it was said."""
    now = time.time() if now is None else now
    with _lock:
        state = _load()
        if not state["on"]:
            return False
        if dnd.active():
            _save({**state, "on": False})
            log.info("eyesight mode off: do not disturb is on")
            return False
        due = state["start"] + (now - state["start"]) // interval() * interval()
        if due <= state["start"] or due <= state["last"]:
            return False
        _save({**state, "last": due})  # kept, so a restart doesn't say it twice
    if now - due > GRACE:
        log.info("eyesight: reminder missed by %d s, skipped", now - due)
        return False
    if alarms.ringing():
        log.info("eyesight: an alarm is ringing, reminder skipped")
        return False
    if not notify.available(SINK):  # voice is off: nothing to say it with, and Discord is no place
        log.info("eyesight: no voice, reminder skipped")
        return False
    log.info("eyesight: reminder")
    notify.send(SINK, MESSAGE)
    return True


def _scheduler():
    while True:
        try:
            tick()
        except Exception:
            log.exception("eyesight reminder failed")
        _changed.wait(timeout=1.0)
        _changed.clear()


def start():
    threading.Thread(target=_scheduler, name="eyesight", daemon=True).start()
    if active():
        log.info("eyesight mode on, every %d minutes", config.EYESIGHT_MINUTES)


# --- Understanding requests ---------------------------------------------------------------

_FILLER = r"(?:hey |hi |ok |okay |jarvis |benji |please |can you |could you |would you |just |)*"
_END = r"(?: please| jarvis| benji| sir| now)*"
# Whisper hears "eyesight" as "Eye sight", "I sight", "eye site"; and "20 20 20" as "2020 20",
# "twenty twenty twenty", "20-20-20".
# "Benji, eyesight" came out as "Benji, I say it." (2026-12-11).
_EYE = r"(?:eyes? ?sights?|i ?sights?|eye ?sites?|i ?sites?|(?:i|eye|eyes) ?(?:say|sigh|cite|site) ?it)"
_TTT = r"(?:20|twenty) ?(?:20|twenty) ?(?:20|twenty)"
_NOUN = rf"(?:the )?(?:{_EYE}|{_TTT})(?: mode)?"
_ON = re.compile(_FILLER + rf"(?:(?:(?:turn|switch|put) )?on |(?:start|enable|activate|begin|turn|"
                 rf"switch) )(?:the )?{_NOUN}(?: on)?{_END}|{_FILLER}{_NOUN} on{_END}")
_OFF = re.compile(_FILLER + rf"(?:(?:turn off|switch off|stop|disable|end|cancel|deactivate|"
                  rf"kill|quit) {_NOUN}|(?:turn|switch) {_NOUN} off|{_NOUN} off){_END}")
_TOGGLE = re.compile(_FILLER + _NOUN + _END)
_STATUS = re.compile(_FILLER + rf"(?:(?:is|are) {_NOUN}(?: on| off| running| active| enabled|"
                     rf" turned on| turned off| working)?|{_NOUN} status)(?: right now| now)?{_END}")


def _words(text):
    s = text.lower().replace("'", " ").replace("’", " ")
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", s).split())


def request(text):
    """"on", "off", "toggle" or "status" if text is a bare eyesight request, else None. The
    whole message must match, so "my eyesight is bad" still goes to Claude."""
    words = _words(text)
    for kind, regex in (("off", _OFF), ("on", _ON), ("status", _STATUS), ("toggle", _TOGGLE)):
        if regex.fullmatch(words):
            return kind
    return None


def _every(channel):
    minutes = max(config.EYESIGHT_MINUTES, 1)
    return "every minute" if minutes == 1 else f"every {alarms._count(minutes, channel)} minutes"


def local_reply(text, channel="voice", now=None):
    """The reply to an eyesight request, having done it; None if text isn't one."""
    kind = request(text)
    if kind is None:
        return None
    if kind == "status":
        return f"Eyesight mode is on, {_every(channel)}, sir." if active() else \
            "Eyesight mode is off, sir."
    on = active()
    if kind == "toggle":
        kind = "off" if on else "on"
    if kind == "off":
        set_mode(False, now)
        return "Eyesight mode off."
    if dnd.active():
        return "Do not disturb is on, sir, so eyesight mode stays off."
    set_mode(True, now)
    return f"Eyesight mode on, {_every(channel)}, sir."
