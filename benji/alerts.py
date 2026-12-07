"""A local socket other programs use to have Benji say something, e.g. the Claude Code hook
(deploy/claude-hook.py) when a Claude session finishes or needs you.

Send one line of JSON, {"text": "..."}: it's spoken, or posted in Discord if voice is off.
Or {"ask": "...", "aloud": false}: a question for Benji, from the `benji` terminal command
(deploy/ask.py); the reply comes back as one line of JSON, {"reply": "..."}, and with aloud
it's also spoken, in do not disturb too (it's an answer; a {"text"} alert isn't). Only this
user can connect (the socket is mode 600, in the user's runtime directory).
"""

import json
import logging
import os
import queue
import socket
import threading

from benji import config, llm, local_task, notify
from benji.tools import tracker

log = logging.getLogger(__name__)

_queue = queue.Queue()  # (channel, text), spoken one after another, in the order they came
_brains = {}  # the terminal's conversations: written replies, and ones to be spoken (-a)
_brains_lock = threading.Lock()


def _speak():
    while True:
        notify.send(*_queue.get())


def _serve(server):
    while True:
        conn, _ = server.accept()
        try:
            conn.settimeout(2)
            msg = json.loads(conn.makefile().readline())
        except Exception as e:
            log.warning("bad alert on %s: %s", config.ALERT_SOCKET, e)
            conn.close()
            continue
        if "ask" in msg:  # takes seconds: answered on its own thread, so alerts aren't held up
            threading.Thread(target=_answer, args=(conn, msg["ask"], bool(msg.get("aloud"))),
                             name="terminal", daemon=True).start()
            continue
        conn.close()
        if msg.get("text", "").strip():
            say(msg["text"].strip())


def _answer(conn, question, aloud):
    with conn:
        try:
            with _brains_lock:  # one question at a time per conversation
                brain = _brains.get(aloud) or _brains.setdefault(
                    aloud, llm.Brain("terminal", style="voice" if aloud else None))
                log.info("terminal%s: %s", " (aloud)" if aloud else "", question)
                if (request := local_task.direct_request(question)) is not None:
                    reply = local_task.described(local_task.start(request, source="terminal"))
                    brain.remember(question, reply)
                elif (reply := tracker.local_reply(question)) is not None:  # "I made my bed"
                    brain.remember(question, reply)
                else:
                    reply = brain.ask(question)
            if aloud and reply:
                say(reply, limit=None, answer=True)
        except Exception as e:
            log.exception("terminal question failed")
            reply = f"Sorry, something went wrong: {type(e).__name__}: {e}"
        try:
            conn.settimeout(10)
            conn.sendall((json.dumps({"reply": reply or ""}) + "\n").encode())
        except OSError:
            pass  # the terminal gave up waiting


def say(text, limit=300, answer=False):
    """Speak text after anything already queued (posted in Discord if voice is off, or if do
    not disturb is on, unless it's the answer to something the owner asked)."""
    _queue.put(("voice-answer" if answer else "voice", text[:limit]))


def start():
    path = config.ALERT_SOCKET
    if os.path.exists(path):
        os.unlink(path)  # left over from the last run
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        server.bind(str(path))
    finally:
        os.umask(old)
    server.listen()
    threading.Thread(target=_serve, args=(server,), name="alerts", daemon=True).start()
    threading.Thread(target=_speak, name="alerts-speak", daemon=True).start()
    log.info("alerts socket: %s", path)
