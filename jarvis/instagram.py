"""Instagram DMs as notifications in #jarvis: who sent it and the whole message, so the owner
doesn't need the Instagram app (its own notifications leave the text out).

mautrix-instagram (deploy/mautrix-instagram.service) holds one live connection to Instagram,
like the web client, and puts each chat in a room on the local Matrix homeserver
(deploy/continuwuity.service, 127.0.0.1 only). This module is a Matrix client on that server,
logged in as the owner's account there (data/matrix.json): it long-polls /sync and posts each
new message someone else sent, with "[photo]", "[reel]" and so on for media. Posts go to
Discord only, never spoken, so private messages aren't read out at home (and do not disturb,
which only silences spoken alerts, has nothing to hold back). docs/instagram.md has the setup.

Read-only: it never sends anything into a chat's room, nor read receipts or typing, since the
bridge would pass those on to Instagram (a read receipt would mark the chat seen). The only
things it sends are joins of rooms the bridge invites it to, and, from the commands below,
messages to the bridge bot in its own room (login, status), which stay on this laptop.

Run:  python -m jarvis.instagram login FILE   log the bridge in with cookies copied from
                                              instagram.com (a "copy as cURL", or JSON)
      python -m jarvis.instagram status       is the bridge logged in and connected?
      python -m jarvis.instagram watch        print new DMs here instead of posting them
"""

import json
import logging
import re
import sys
import threading
import time
import uuid
from datetime import datetime
from urllib.parse import quote, urlparse

import requests

from jarvis import config, notify

log = logging.getLogger(__name__)

LOGIN_FILE = config.ROOT / "data" / "matrix.json"  # homeserver, user_id, access_token, password
STATE_FILE = config.ROOT / "data" / "instagram.json"  # the /sync position, so nothing repeats
BOT = "instagrambot"  # the bridge bot's localpart (bridge config: appservice.bot.username)
GHOST = re.compile(r"@instagram_[^:]+:")  # the bridge's users for Instagram accounts
BRIDGE_TYPES = ("m.bridge", "uk.half-shot.bridge")
MAX_AGE = 12 * 60 * 60  # seconds: older messages (a long gap, a re-login) aren't posted
SYNC_TIMEOUT = 30  # seconds the server holds each /sync open waiting for something new
DOWN_NOTICE_AFTER = 10 * 60  # seconds without the homeserver before saying so, once
ICON = "📸"
MEDIA = {"m.image": "photo", "m.video": "video", "m.audio": "audio", "m.file": "file",
         "m.location": "location"}
SHARED = (("/reel/", "reel"), ("/reels/", "reel"), ("/p/", "post"), ("/stories/", "story"),
          ("/tv/", "video"))

FILTER = json.dumps({
    "presence": {"not_types": ["*"]},
    "account_data": {"not_types": ["*"]},
    "room": {"timeline": {"limit": 100, "types": ["m.room.message", "m.sticker", "m.room.name",
                                                  "m.room.member", *BRIDGE_TYPES]},
             "state": {"lazy_load_members": True,
                       "types": ["m.room.name", "m.room.member", *BRIDGE_TYPES]},
             "ephemeral": {"not_types": ["*"]},
             "account_data": {"not_types": ["*"]}},
}, separators=(",", ":"))


# --- what a message says -------------------------------------------------------------------

def _shared_kind(url):
    path = urlparse(url or "").path
    return next((kind for prefix, kind in SHARED if prefix in path), "link")


def _strip_reply_fallback(body):
    """Older clients quote the message replied to as "> " lines first; drop them."""
    lines = body.split("\n")
    if lines and lines[0].startswith("> "):
        while lines and lines[0].startswith(">"):
            lines.pop(0)
        if lines and not lines[0].strip():
            lines.pop(0)
    return "\n".join(lines)


def describe(event):
    """The text to show for one message event, or None for events that aren't a new message
    (edits, which the bridge also uses to fill in a shared reel after the fact)."""
    content = event.get("content") or {}
    if event.get("type") == "m.sticker":
        return "[sticker]"
    if (content.get("m.relates_to") or {}).get("rel_type") == "m.replace" or "m.new_content" in content:
        return None
    kind = content.get("msgtype")
    body = (content.get("body") or "").strip()
    if (content.get("m.relates_to") or {}).get("m.in_reply_to"):
        body = _strip_reply_fallback(body).strip()
    if content.get("external_url"):  # a shared reel, post or story: body is its caption and link
        return f"[{_shared_kind(content['external_url'])}]" + (f" {body}" if body else "")
    if kind in ("m.text", None):
        return body or None
    if kind == "m.emote":
        return f"* {body}"
    if kind == "m.notice":  # the bridge's stand-in, e.g. "This photo can only be viewed once..."
        return f"_{body}_" if body else None
    info = content.get("info") or {}
    if kind == "m.audio" and ("org.matrix.msc3245.voice" in content or "voice" in content):
        label = "voice message"
    elif info.get("fi.mau.gif") or content.get("fi.mau.loop"):
        label = "GIF"
    else:
        label = MEDIA.get(kind, kind.removeprefix("m."))
    # A caption, if any, is the body when there's a separate filename
    caption = body if content.get("filename") and body != content["filename"] else ""
    return f"[{label}]" + (f" {caption}" if caption else "")


def incoming(event, me, now=None):
    """Whether event is a message someone else sent on Instagram, recent enough to post."""
    sender = event.get("sender", "")
    if sender == me or not GHOST.match(sender):
        return False  # the owner's own (double puppeted), or the bridge bot
    if "fi.mau.double_puppet_source" in (event.get("content") or {}):
        return False
    now = time.time() if now is None else now
    return now - event.get("origin_server_ts", 0) / 1000 <= MAX_AGE


def compose(messages):
    """Discord posts for [(chat name, sender name, text)], in order: back-to-back messages
    from the same person in the same chat share a post. Group chats name the chat too."""
    posts, last = [], None
    for chat, sender, text in messages:
        if last == (chat, sender):
            posts[-1] += "\n" + text
            continue
        where = f" in **{chat}**" if chat and chat != sender else ""
        posts.append(f"{ICON} **{sender}**{where}: {text}")
        last = (chat, sender)
    return posts


def bridge_notice(event, me):
    """The bridge's notice about its Instagram connection (logged out, blocked, reconnected),
    as a post, or None. Those carry the bridge state; replies to commands don't."""
    content = event.get("content") or {}
    state = content.get("fi.mau.bridge_state")
    if event.get("sender") == me or not isinstance(state, dict):
        return None
    what = state.get("state_event", "")
    if what == "CONNECTED":
        return "✅ Instagram is connected again: DM notifications are back."
    detail = (state.get("message") or state.get("error") or content.get("body") or "").strip()
    return ("⚠️ Instagram bridge: " + (f"{what}: {detail}" if detail else what)
            + "\nDM notifications may have stopped; docs/instagram.md says what to do.")


# --- rooms ---------------------------------------------------------------------------------

class Room:
    def __init__(self):
        self.portal = False  # a bridged Instagram chat (not the bridge bot's own room)
        self.name = ""
        self.names = {}  # user ID -> display name

    def update(self, ev):
        kind, content = ev.get("type"), ev.get("content") or {}
        if kind in BRIDGE_TYPES:
            self.portal = self.portal or (content.get("protocol") or {}).get("id") == "instagram"
        elif kind == "m.room.name":
            self.name = content.get("name") or ""
        elif kind == "m.room.member" and ev.get("state_key"):
            if content.get("displayname"):
                self.names[ev["state_key"]] = content["displayname"]

    def sender_name(self, user):
        return self.names.get(user) or user.split(":")[0].lstrip("@")


def read_sync(sync, rooms, me, now=None):
    """From one /sync response: (posts, rooms the bridge invited the owner to). rooms (room
    ID -> Room) is updated with the state seen."""
    joined = (sync.get("rooms") or {}).get("join") or {}
    for room_id, data in joined.items():
        room = rooms.setdefault(room_id, Room())
        for ev in (data.get("state") or {}).get("events", []):
            room.update(ev)
    messages, notices = [], []
    for room_id, data in joined.items():
        room = rooms[room_id]
        for ev in (data.get("timeline") or {}).get("events", []):
            if "state_key" in ev:
                room.update(ev)
                continue
            if notice := bridge_notice(ev, me):
                notices.append(notice)
            elif room.portal and incoming(ev, me, now) and (text := describe(ev)):
                messages.append((ev.get("origin_server_ts", 0), room.name, room.sender_name(ev["sender"]), text))
    messages.sort(key=lambda m: m[0])
    invites = [room_id for room_id, data in ((sync.get("rooms") or {}).get("invite") or {}).items()
               if _invited_by_bridge(data, me)]
    return notices + compose([m[1:] for m in messages]), invites


def _invited_by_bridge(data, me):
    for ev in (data.get("invite_state") or {}).get("events", []):
        if ev.get("type") == "m.room.member" and ev.get("state_key") == me:
            sender = ev.get("sender", "")
            return bool(GHOST.match(sender)) or sender.startswith(f"@{BOT}:")
    return False


# --- talking to the homeserver -------------------------------------------------------------

class Matrix:
    def __init__(self):
        self.login = json.loads(LOGIN_FILE.read_text())
        self.me = self.login["user_id"]
        self.bot = f"@{BOT}:{self.me.split(':', 1)[1]}"
        self.http = requests.Session()

    def call(self, method, path, body=None, params=None, timeout=20):
        url = self.login["homeserver"] + "/_matrix/client/v3" + path
        for attempt in (1, 2):
            r = self.http.request(method, url, json=body, params=params, timeout=timeout,
                                  headers={"Authorization": "Bearer " + self.login["access_token"]})
            if r.status_code == 401 and attempt == 1 and self.login.get("password"):
                self._log_in_again()
                continue
            r.raise_for_status()
            return r.json()

    def _log_in_again(self):
        log.info("instagram: matrix token rejected, logging in again")
        r = self.http.post(self.login["homeserver"] + "/_matrix/client/v3/login", timeout=20, json={
            "type": "m.login.password", "identifier": {"type": "m.id.user", "user": self.me},
            "password": self.login["password"], "device_id": self.login.get("device_id")})
        r.raise_for_status()
        self.login["access_token"] = r.json()["access_token"]
        LOGIN_FILE.write_text(json.dumps(self.login, indent=1))

    def sync(self, since, timeout=SYNC_TIMEOUT):
        params = {"filter": FILTER, "timeout": timeout * 1000, "set_presence": "offline"}
        if since:
            params["since"] = since
        return self.call("GET", "/sync", params=params, timeout=timeout + 30)

    def room_state(self, room_id):
        room = Room()
        for ev in self.call("GET", f"/rooms/{quote(room_id)}/state"):
            room.update(ev)
        return room

    def join(self, room_id):
        self.call("POST", f"/join/{quote(room_id)}", {})


# --- the listener --------------------------------------------------------------------------

def _load_since():
    try:
        return json.loads(STATE_FILE.read_text()).get("since")
    except (OSError, ValueError):
        return None


def _save_since(since):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"since": since}))
    tmp.replace(STATE_FILE)


def listen(post, keep_position=True):
    """Post each new DM with post(text), forever. Starts from where it left off (or, the first
    time, from now: nothing already there is posted)."""
    matrix, rooms = Matrix(), {}
    since = _load_since() if keep_position else None
    if since is None:
        since = matrix.sync(None, timeout=0)["next_batch"]  # start from now
        if keep_position:
            _save_since(since)
    log.info("instagram: listening as %s", matrix.me)
    failing_since, told = None, False
    while True:
        try:
            sync = matrix.sync(since)
        except (requests.RequestException, ValueError) as e:
            if failing_since is None:
                failing_since = time.monotonic()
                log.warning("instagram: can't reach the homeserver: %s", e)
            if not told and time.monotonic() - failing_since > DOWN_NOTICE_AFTER:
                post(f"⚠️ Instagram DM notifications are down: the local Matrix server isn't "
                     f"answering ({type(e).__name__}). systemctl --user status continuwuity")
                told = True
            time.sleep(15)
            continue
        if failing_since is not None:
            log.info("instagram: homeserver is back")
            if told:
                post("✅ Instagram DM notifications are back.")
            failing_since, told = None, False
        joined = (sync.get("rooms") or {}).get("join") or {}
        for room_id in [r for r in joined if r not in rooms]:
            try:
                rooms[room_id] = matrix.room_state(room_id)  # lazy loading only sends some state
            except requests.RequestException:
                log.warning("instagram: no state for %s", room_id)
        posts, invites = read_sync(sync, rooms, matrix.me)
        for room_id in invites:
            try:
                matrix.join(room_id)
                log.info("instagram: joined %s", room_id)
            except requests.RequestException as e:
                log.warning("instagram: couldn't join %s: %s", room_id, e)
        for text in posts:
            post(text)
        since = sync["next_batch"]
        if keep_position:
            _save_since(since)


def _run():
    while not notify.available("discord"):
        time.sleep(5)  # everything here is posted in Discord
    while True:
        try:
            listen(notify.post)
        except Exception:
            log.exception("instagram listener crashed; starting again in a minute")
            time.sleep(60)


def start():
    """Listen for DMs on a thread, if the bridge has been set up (data/matrix.json exists)."""
    if not LOGIN_FILE.exists():
        log.info("instagram: %s not found, no DM notifications (docs/instagram.md)", LOGIN_FILE.name)
        return
    threading.Thread(target=_run, name="instagram", daemon=True).start()


# --- commands: the bridge bot's room -------------------------------------------------------

def _bot_room(matrix):
    """The room with just the owner and the bridge bot (its management room), made if needed."""
    for room_id in matrix.call("GET", "/joined_rooms")["joined_rooms"]:
        members = matrix.call("GET", f"/rooms/{quote(room_id)}/joined_members")["joined"]
        if set(members) == {matrix.me, matrix.bot} and not matrix.room_state(room_id).portal:
            return room_id
    room_id = matrix.call("POST", "/createRoom", {"is_direct": True, "invite": [matrix.bot],
                                                  "preset": "trusted_private_chat"})["room_id"]
    for _ in range(20):
        if matrix.bot in matrix.call("GET", f"/rooms/{quote(room_id)}/joined_members")["joined"]:
            return room_id
        time.sleep(0.5)
    raise SystemExit("The bridge bot didn't join its room: is mautrix-instagram running? "
                     "systemctl --user status mautrix-instagram")


def _say_to_bot(matrix, room_id, text, wait=15, until=None):
    """Send text to the bridge bot; print and return its replies (until one matches until)."""
    since = matrix.sync(None, timeout=0)["next_batch"]
    sent = matrix.call("PUT", f"/rooms/{quote(room_id)}/send/m.room.message/{uuid.uuid4().hex}",
                       {"msgtype": "m.text", "body": text})["event_id"]
    replies, deadline = [], time.monotonic() + wait
    while time.monotonic() < deadline:
        sync = matrix.sync(since, timeout=5)
        since = sync["next_batch"]
        events = ((sync.get("rooms") or {}).get("join") or {}).get(room_id, {})
        for ev in (events.get("timeline") or {}).get("events", []):
            if ev.get("sender") == matrix.bot and ev.get("type") == "m.room.message":
                body = ev["content"].get("body", "")
                print(f"bridge: {body}\n")
                replies.append(body)
                if until is None or re.search(until, body, re.I):
                    return sent, replies
    return sent, replies


def login(path):
    cookies = (open(path).read() if path != "-" else sys.stdin.read()).strip()
    if not cookies:
        raise SystemExit("Nothing to send: the file is empty.")
    if not (cookies.startswith("curl ") or cookies.startswith("{")):
        raise SystemExit("That doesn't look like a copied cURL command or JSON cookies.")
    matrix = Matrix()
    room = _bot_room(matrix)
    _say_to_bot(matrix, room, "login instagram")
    sent, replies = _say_to_bot(matrix, room, cookies, wait=90,
                                until=r"success|logged in|fail|error|invalid|expired")
    # The cookies are a password: take them out of the room's history (this stays on hyde)
    try:
        matrix.call("PUT", f"/rooms/{quote(room)}/redact/{quote(sent)}/{uuid.uuid4().hex}", {})
    except requests.RequestException:
        print("(Couldn't remove the cookies from the bridge room's history.)")
    if not replies:
        print("No answer from the bridge in 90 seconds: journalctl --user -u mautrix-instagram -n 50")


def status():
    matrix = Matrix()
    room = _bot_room(matrix)
    _say_to_bot(matrix, room, "list-logins")


def watch():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    print("New Instagram DMs show up here (Ctrl+C to stop); nothing is posted.", flush=True)
    listen(lambda text: print(f"{datetime.now():%H:%M:%S} {text}", flush=True), keep_position=False)


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else ""
    if what == "login" and len(sys.argv) == 3:
        login(sys.argv[2])
    elif what == "status":
        status()
    elif what == "watch":
        try:
            watch()
        except KeyboardInterrupt:
            pass
    else:
        raise SystemExit("Run:" + __doc__.split("Run:", 1)[1].rstrip())
