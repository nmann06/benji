"""Copies of the chats that run in the Benji app on other devices (and in the app here on hyde).

The app runs a chat's Claude Code itself, on the device it's on (~/benji-v2/src-tauri/src/chat/),
and copies the conversation here as it goes, so the owner's other devices can follow it. Nothing
runs here for these: `chat.ChatService` lists and streams the copies next to its own conversations,
and what another device does to one (a message, stop, an approval, a model) is passed to the app
that runs it, if that app is connected.

* Copies: PUT starts one (or starts it again), POST adds what changed, DELETE is /local. Each is
  kept in data/hub/mirror/<id>.json. `epoch` names one run of the app and `v` how far its copy
  has got; a POST that doesn't carry on from there gets a 409, and the app sends the copy whole.
* Commands: the app keeps GET .../mirror/commands/stream?device=NAME open. A command goes down it
  and the app must claim it within CLAIM_WAIT before doing it, so one sent to a sleeping laptop is
  refused now rather than run whenever it wakes up.
* Local-only: ids in ~/.claude/benji-local-only.json are never listed, copied or taken here.
  archive.py (~/benji-wrapper) leaves them out too, since the Benji window copies whole folders.
"""

import asyncio
import json
import os
import re
import time
import uuid
from pathlib import Path

from aiohttp import web

from benji.hub import chat as chat_module

CLAUDE_DIR = Path.home() / ".claude"
STORE = Path.home() / "benji" / "data" / "hub" / "mirror"
LOCAL_ONLY = CLAUDE_DIR / "benji-local-only.json"
TURNS_LOG = CLAUDE_DIR / "benji-window-turns.jsonl"  # archive.py's note of each window turn

CLAIM_WAIT = 6.0   # seconds the device has to take a command
SAVE_EVERY = 2.0   # while a reply streams, its file is written at most this often
PING = 15
ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
DEVICE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
FIELDS = ("title", "folder", "created", "started", "updated", "status", "model", "mode", "tokens",
          "files", "error", "approvals", "choices", "manager")


def _write(path, data):
    """JSON, written whole, readable by the owner only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, path)


class Mirrors:
    def __init__(self, service, store=None, local_only=None, turns_log=None, claim_wait=CLAIM_WAIT):
        self.service = service
        self.dir = Path(store or STORE)
        self.local_only_path = Path(local_only or LOCAL_ONLY)
        self.turns_log = Path(turns_log or TURNS_LOG)
        self.claim_wait = claim_wait
        self.meta = {}      # id -> its FIELDS, device, epoch and v (messages are in the conversation)
        self.inboxes = {}   # device -> [queue], the newest last
        self.waiting = {}   # command id -> future, until the app claims it
        self.saving = {}    # id -> timer of a delayed save
        for path in sorted(self.dir.glob("*.json")) if self.dir.is_dir() else []:
            try:
                data = json.loads(path.read_text())
                data.pop("messages", None)
                self.meta[data["id"]] = data
            except (OSError, ValueError, KeyError, TypeError):
                continue

    # local-only conversations

    def local_only(self):
        try:
            ids = json.loads(self.local_only_path.read_text())
            return set(ids) if isinstance(ids, list) else set()
        except (OSError, ValueError, TypeError):
            return set()

    def _refuse_local(self, cid):
        if cid in self.local_only():
            raise chat_module.ChatError("That conversation is local-only: it stays on the device it runs on, "
                                        "and hyde has no copy.", 410)

    # copies

    def online(self, device):
        return bool(self.inboxes.get(device))

    def row(self, cid):
        """Its line in the conversation list."""
        m = self.meta[cid]
        online = self.online(m["device"])
        return {"id": cid, "title": m.get("title") or "New conversation", "device": m["device"],
                "folder": m.get("folder") or "", "updated": int(m.get("updated") or 0),
                "status": m.get("status") or "idle" if online else "idle", "mirror": True, "online": online}

    def open(self, cid):
        """The service's Conversation for a copy, read from its file the first time."""
        conv = self.service.conversations.get(cid)
        if conv is None or conv.mirror is None:
            conv = self._conversation(cid)
            try:
                messages = json.loads((self.dir / f"{cid}.json").read_text()).get("messages") or []
            except (OSError, ValueError, AttributeError):
                messages = []
            self._put(conv, messages)
            conv.transcript.take_changed()
        return conv

    def _conversation(self, cid):
        m = self.meta[cid]
        conv = chat_module.Conversation(cid, m.get("title") or "New conversation", m["device"], m.get("folder") or "")
        conv.transcript = chat_module.Transcript(conv.folder)
        conv.mirror = m
        conv.mirror_online = lambda: self.online(conv.device)
        self.service.conversations[cid] = conv
        self._show(conv)
        return conv

    def _show(self, conv):
        """Its details from the copy, where the service looks for them."""
        m = conv.mirror
        conv.title, conv.device, conv.folder = m.get("title") or conv.title, m["device"], m.get("folder") or conv.folder
        conv.updated, conv.started, conv.error = m.get("updated") or conv.updated, m.get("started"), m.get("error")
        conv.transcript.model, conv.transcript.files = m.get("model"), list(m.get("files") or [])
        for aid in list(conv.approvals):
            self.service.approvals.pop(aid, None)
        conv.approvals = {a["id"]: {"request_id": None, "item": a, "input": {}, "timer": None}
                          for a in m.get("approvals") or [] if isinstance(a, dict) and a.get("id")}
        for aid in conv.approvals:
            self.service.approvals[aid] = conv

    @staticmethod
    def _put(conv, messages):
        for m in messages:
            if not isinstance(m, dict) or not m.get("id") or m.get("role") not in ("user", "assistant", "tool"):
                continue
            conv.transcript.put(str(m["id"]), m["role"], str(m.get("text") or ""), m.get("t") or time.time(),
                                m.get("tool") if isinstance(m.get("tool"), dict) else None)

    def take(self, cid, body, whole):
        """A PUT (whole) or POST from the app that runs it."""
        if not ID.fullmatch(cid):
            raise chat_module.ChatError("That isn't a conversation id.", 400)
        self._refuse_local(cid)
        if cid in self.service.store:
            raise chat_module.ChatError("That conversation runs on hyde, so there's nothing to copy.", 409)
        m = self.meta.get(cid)
        epoch, v = str(body.get("epoch") or ""), int(body.get("v") or 0)
        if whole:
            device = str(body.get("device") or "")
            if not DEVICE.fullmatch(device):
                raise chat_module.ChatError("Say which device it runs on.", 400)
            before = self.service.conversations.get(cid)
            asked = set(before.approvals) if before is not None else set()
            for aid in asked:
                self.service.approvals.pop(aid, None)
            m = self.meta[cid] = {"id": cid, "device": device, "epoch": epoch, "v": 0}
            conv = self._conversation(cid)
            if before is not None:  # whoever is watching keeps watching, and reads it again
                conv.subscribers = before.subscribers
                conv.transcript.v = before.transcript.v if before.transcript else 0
                if before.tail_task:
                    before.tail_task.cancel()
        elif m is None or m.get("epoch") != epoch or int(body.get("from_v") or 0) > m.get("v", 0):
            raise chat_module.ChatError("Send that conversation whole: hyde's copy doesn't reach that far.", 409)
        else:
            conv = self.open(cid)
            asked = set(conv.approvals)
        m.update({k: body[k] for k in FIELDS if k in body})
        m["v"] = max(m.get("v", 0), v)
        self._show(conv)
        self._put(conv, body.get("messages") or [])
        if whole:
            conv.transcript.take_changed()
            self.service._send(conv, "reload", {"id": cid})
        else:
            self.service.flush(conv, now=True)
        self.service.push_status(conv)
        self.service.listing = (0.0, [])
        if asked != set(conv.approvals):
            self.service._needs_you_changed()
        self._save_soon(cid, now=whole or m.get("status") == "idle")
        if not whole and m.get("status") == "idle":  # a turn ended there: Benji's other channels hear of it
            self.service.window_extras.copied(conv)
        return {"ok": True, "v": m["v"]}

    def _save_soon(self, cid, now=False):
        timer = self.saving.pop(cid, None) if now else self.saving.get(cid)
        if now:
            if timer:
                timer.cancel()
            self._save(cid)
        elif timer is None:
            self.saving[cid] = asyncio.get_running_loop().call_later(SAVE_EVERY, self._save_soon, cid, True)

    def _save(self, cid):
        conv = self.service.conversations.get(cid)
        if cid in self.meta and conv is not None and conv.transcript is not None:
            messages = [{k: v for k, v in m.items() if k != "v"} for m in conv.transcript.snapshot()]
            _write(self.dir / f"{cid}.json", {**self.meta[cid], "messages": messages})

    def save_all(self):
        for cid in list(self.saving):
            self._save_soon(cid, now=True)

    # /local

    def forget(self, cid):
        """/local: deletes every copy hyde has of it, and takes no more. The copies are this
        module's and the Benji window's (benji-synced/, with its lines in the turns log and the
        session index); a file in ~/.claude/projects is the conversation itself, and stays."""
        if not ID.fullmatch(cid):
            raise chat_module.ChatError("That isn't a conversation id.", 400)
        if cid in self.service.store:
            raise chat_module.ChatError("That conversation runs on hyde, so it can't be local to another device.", 409)
        hidden = self.local_only()
        if cid not in hidden:
            _write(self.local_only_path, sorted(hidden | {cid}))
        removed = self.meta.pop(cid, None) is not None
        timer = self.saving.pop(cid, None)
        if timer:
            timer.cancel()
        (self.dir / f"{cid}.json").unlink(missing_ok=True)
        conv = self.service.conversations.pop(cid, None)
        if conv is not None:
            for aid in list(conv.approvals):
                self.service.approvals.pop(aid, None)
            if conv.tail_task:
                conv.tail_task.cancel()
            self.service._send(conv, "gone", {"id": cid})
            if conv.approvals:
                conv.approvals = {}
                self.service._needs_you_changed()
        self.service.settings.pop(cid, None)
        removed = self._forget_window_copy(cid) or removed
        self.service.listing = (0.0, [])
        return {"ok": True, "removed": removed}

    def _forget_window_copy(self, cid):
        paths = [p for p in self.service.synced.glob(f"*/{cid}.jsonl")]
        for path in paths:
            path.unlink(missing_ok=True)
        if paths:
            sessions = chat_module.window().sessions
            with sessions._summaries_lock:
                if any([sessions._summaries.pop(str(p), None) is not None for p in paths]):
                    sessions._index["dirty"] = True
            sessions.save_index()
        try:
            lines = self.turns_log.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        except OSError:
            return bool(paths)
        keep = [line for line in lines if cid not in line]
        if len(keep) != len(lines):
            tmp = self.turns_log.with_name(self.turns_log.name + ".hub.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.writelines(keep)
            os.replace(tmp, self.turns_log)
        return bool(paths)

    # passing things on to the device that runs it

    async def command(self, conv, kind, **fields):
        """Hands something to the app that runs a conversation; returns once the app has taken it.
        Raises ChatError when it isn't connected, doesn't answer or won't do it."""
        device = conv.device
        if not self.online(device):
            raise chat_module.ChatError(f"This chat runs on {device}, and the Benji app isn't open there, so it can "
                                        f"only be read for now. Open the app on {device} and send it again.", 503)
        command_id = uuid.uuid4().hex
        claimed = self.waiting[command_id] = asyncio.get_running_loop().create_future()
        self.inboxes[device][-1].put_nowait({"command": command_id, "type": kind, "id": conv.id, **fields})
        try:
            why = await asyncio.wait_for(claimed, self.claim_wait)
        except asyncio.TimeoutError:
            raise chat_module.ChatError(f"{device} isn't answering (asleep, perhaps), so nothing was sent.", 503) from None
        finally:
            self.waiting.pop(command_id, None)
        if why:
            raise chat_module.ChatError(why, 409)

    def claim(self, command_id, error):
        claimed = self.waiting.get(command_id)
        if claimed is None or claimed.done():
            raise chat_module.ChatError("Too late: hyde has given up on that one.", 410)
        claimed.set_result(error)

    def _presence(self, device):
        """A device's app came or went: its conversations can be sent to, or only read."""
        self.service.listing = (0.0, [])
        asked = False
        for conv in self.service.conversations.values():
            if conv.mirror is not None and conv.device == device:
                self.service.push_status(conv)
                asked = asked or bool(conv.approvals)
        if asked:
            self.service._needs_you_changed()

    async def listen(self, request):
        device = request.query.get("device", "")
        if not DEVICE.fullmatch(device):
            raise chat_module.ChatError("Say which device this is.", 400)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                               "X-Accel-Buffering": "no"})
        await response.prepare(request)
        queue = asyncio.Queue()
        self.inboxes.setdefault(device, []).append(queue)
        self._presence(device)

        async def write(event, data):
            await response.write(f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode())

        try:
            await write("ready", {"device": device})
            while True:
                try:
                    command = await asyncio.wait_for(queue.get(), PING)
                except asyncio.TimeoutError:
                    await write("ping", {"t": int(time.time())})
                    continue
                await write("command", command)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self.inboxes[device].remove(queue)
            self._presence(device)
        return response


# HTTP -------------------------------------------------------------------------------------------

def routes(app, handler):
    app.router.add_get("/api/v2/chat/persona", handler(_persona))
    app.router.add_get("/api/v2/chat/mirror/commands/stream", handler(_commands))
    app.router.add_post("/api/v2/chat/mirror/commands/{command}", handler(_claim))
    app.router.add_put("/api/v2/chat/mirror/{id}", handler(_replace))
    app.router.add_post("/api/v2/chat/mirror/{id}", handler(_add))
    app.router.add_delete("/api/v2/chat/mirror/{id}", handler(_forget))


async def _persona(request, chat):
    """Benji's persona for a chat an app runs itself, "{where}" standing for the device, with what its
    window tools need said (chat_window.py; ?device=hyde adds the say tool's line)."""
    w = chat_module.window()
    notes = [chat_module.APP_NOTE, chat_module.chat_window.TOOLS_NOTE]
    if request.query.get("device") == chat_module.HERE:
        notes.append(w.spoken.PROMPT)
    return web.json_response({"prompt": "\n\n".join([w.persona.PERSONA.replace(w.persona.WHERE, "{where}"), *notes])})


async def _commands(request, chat):
    return await chat.mirrors.listen(request)


async def _claim(request, chat):
    body = await chat_module._body(request)
    chat.mirrors.claim(request.match_info["command"], body.get("error"))
    return web.json_response({"ok": True})


async def _replace(request, chat):
    return web.json_response(chat.mirrors.take(request.match_info["id"], await chat_module._body(request), True))


async def _add(request, chat):
    return web.json_response(chat.mirrors.take(request.match_info["id"], await chat_module._body(request), False))


async def _forget(request, chat):
    return web.json_response(chat.mirrors.forget(request.match_info["id"]))
