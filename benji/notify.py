"""Routes messages Benji starts on its own (timer alerts, reminders) to voice or Discord."""

import collections
import contextvars
import itertools
import json
import logging
import threading
import time

from benji import config

log = logging.getLogger(__name__)

# The channel of the conversation currently being handled; llm.Brain sets it during ask(),
# so a tool like set_timer knows where to send its alert later.
channel = contextvars.ContextVar("channel", default="voice")
# The conversation (an llm.Brain) whose turn is running, if any: what its own tools post
# (records of events added and the like) isn't shown back to it as something sent unprompted.
source = contextvars.ContextVar("source", default=None)

_sinks = {}  # channel name -> function(text)

# What Benji sent on its own lately (reminders, alerts, records), so each conversation can be
# told about them (llm.Brain) and "why did you send that?" or "say that again" makes sense.
# Also in SENT_FILE, so a restart (the nightly reboot) doesn't forget them; tests point it
# elsewhere (tests/__init__.py).
SENT_FILE = config.ROOT / "data" / "sent.jsonl"
SENT_KEEP = 50
SENT_FILE_MAX = 1000  # lines; then it's cut back to SENT_KEEP
_sent = None  # deque of {"n", "at" (epoch), "where", "text", "source"}, read from SENT_FILE first
_sent_n = itertools.count(1)
_sent_lock = threading.Lock()


def _load_sent():
    """Fill _sent from SENT_FILE's end, once. Call with _sent_lock held."""
    global _sent
    if _sent is not None:
        return
    _sent = collections.deque(maxlen=SENT_KEEP)
    try:
        lines = SENT_FILE.read_text().splitlines()[-SENT_KEEP:]
    except OSError:
        lines = []
    for line in lines:
        try:
            _sent.append({**json.loads(line), "n": next(_sent_n), "source": None})
        except ValueError:
            continue


def _log_sent(where, text):
    entry = {"at": time.time(), "where": where, "text": text}
    with _sent_lock:
        _load_sent()
        _sent.append({**entry, "n": next(_sent_n), "source": source.get()})
        try:
            SENT_FILE.parent.mkdir(exist_ok=True)
            SENT_FILE.touch(mode=0o600)  # quotes email subjects and the like: owner only
            with open(SENT_FILE, "a") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            lines = SENT_FILE.read_text().splitlines()
            if len(lines) > SENT_FILE_MAX:
                SENT_FILE.write_text("\n".join(lines[-SENT_KEEP:]) + "\n")
        except OSError as e:
            log.warning("couldn't save what was sent: %s", e)


def sent_since(n):
    """What was sent unprompted after number n (0 for all that's kept), oldest first."""
    with _sent_lock:
        _load_sent()
        return [e for e in _sent if e["n"] > n]


def register(name, send):
    _sinks[name] = send


def available(name):
    return name in _sinks


def send(name, text):
    """Deliver text on channel name, or on any available channel if that one isn't running."""
    sink = _sinks.get(name) or next(iter(_sinks.values()), None)
    if sink is None:
        log.warning("no channel to deliver: %s", text)
        return
    log.info("alert via %s: %s", name if name in _sinks else "fallback", text)
    from benji.tools import dnd  # here: benji.tools imports this module

    used = name if name in _sinks else next(iter(_sinks))
    if not used.startswith("voice"):
        _log_sent("posted in Discord", text)
    # Not an answer to the terminal's `benji -a` (its own conversation has it), nor anything
    # under do not disturb: voice posts that instead (logged by post) or drops it.
    elif name != "voice-answer" and not dnd.active():
        _log_sent("said aloud", text)
    try:
        sink(text)
    except Exception:
        log.exception("failed to deliver on %s: %s", name, text)


def record(text):
    """A written heads-up of something Benji did (e.g. added an event): Discord only, never
    spoken, since the spoken reply already covers it."""
    post(text)


def post(text, channel=None):
    """Post in Discord only (records, reminders, the morning briefing); never spoken, so
    nothing talks out loud at night. With a channel name, in that channel of the server
    (#benji if it has none)."""
    sink = _sinks.get("discord")
    if channel and "discord-channel" in _sinks:
        sink = lambda text: _sinks["discord-channel"](channel, text)  # noqa: E731
    log.info("post%s: %s", "" if sink else " (discord not running)", text)
    if sink:
        _log_sent(f"posted in #{channel or 'benji'}", text)
        try:
            sink(text)
        except Exception:
            log.exception("failed to post: %s", text)
