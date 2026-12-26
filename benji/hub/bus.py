"""The hub's current State and the streams listening to it.

publish(name, data) sets a section and pushes it to every open /api/v2/stream, only if it
changed. It can be called from any thread (the pollers read in worker threads; chat.py may
publish from wherever it likes); the pushing itself happens on the server's event loop.
"""

import asyncio
import json
import logging
import threading
import time

log = logging.getLogger("benji.hub")

HOME_TZ = "America/Toronto"
SECTIONS = ("now", "needs_you", "plans", "calendar", "running", "finished", "devices", "log",
            "service")
QUEUE_SIZE = 200  # a stream further behind than this gets the whole State again

RESYNC = object()  # in a subscriber's queue: send the whole State, the queue overflowed


def defaults():
    """The State before anything has been read: every field present (API.md)."""
    return {"now": {"place": "Kingston", "tz": HOME_TZ, "home_tz": HOME_TZ, "weather": None,
                    "where_note": None, "offsets": {}},
            "needs_you": [], "plans": [], "calendar": [], "running": [], "finished": [],
            "devices": [], "log": [],
            "service": {"benji": "down", "panel": "down", "hub_version": ""}}


_lock = threading.Lock()
_state = defaults()
_shown = {name: json.dumps(value, sort_keys=True) for name, value in _state.items()}
_subscribers = set()
_loop = None
_refresher = None  # the server's: read a section again now


def bind(loop):
    """The event loop streams are served on (the server calls this at startup)."""
    global _loop
    _loop = loop


def set_refresher(fn):
    """fn(name) reads that section again soon; the server sets it (runs on the event loop)."""
    global _refresher
    _refresher = fn


def refresh(name):
    """Ask the hub to read a section again now, rather than at its next poll (chat.py calls
    this when its permission requests change). Any thread."""
    loop, fn = _loop, _refresher
    if loop is None or fn is None or loop.is_closed():
        return
    loop.call_soon_threadsafe(fn, name)


def snapshot():
    """The whole State, as /api/v2/state gives it."""
    with _lock:
        return {"generated": int(time.time()), **json.loads(json.dumps(_state))}


def get(name):
    with _lock:
        return json.loads(json.dumps(_state.get(name)))


def publish(name, data):
    """Set a section and push it to the streams if it changed. True if it was news. Names that
    aren't State sections (chat's, say) are pushed every time and not kept."""
    text = json.dumps(data, sort_keys=True)
    with _lock:
        if name in SECTIONS:
            if _shown.get(name) == text:
                return False
            _shown[name] = text
            _state[name] = json.loads(text)
    message = {"name": name, "data": json.loads(text)}
    loop = _loop
    if loop is None or loop.is_closed():
        return True
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        _deliver(message)
    else:
        loop.call_soon_threadsafe(_deliver, message)
    return True


def _deliver(message):
    for queue in list(_subscribers):
        try:
            queue.put_nowait(message)
        except asyncio.QueueFull:
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(RESYNC)


def subscribe():
    """A queue of {"name", "data"} section messages (or RESYNC, or None at shutdown)."""
    queue = asyncio.Queue(QUEUE_SIZE)
    _subscribers.add(queue)
    return queue


def unsubscribe(queue):
    _subscribers.discard(queue)


def close():
    """Ends every stream (the server is shutting down)."""
    for queue in list(_subscribers):
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait(None)


def reset():
    """Back to the defaults, with no streams (tests)."""
    global _state, _shown
    with _lock:
        _state = defaults()
        _shown = {name: json.dumps(value, sort_keys=True) for name, value in _state.items()}
    _subscribers.clear()
    set_refresher(None)
