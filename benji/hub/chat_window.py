"""What a Benji window gives its Claude Code, for the app's chats (benji/hub/chat.py).

A Benji window (~/benji-wrapper/benji_code) is more than Claude Code with a persona: it hosts its
own MCP server (mcp__window__*), adds what the owner said to Benji elsewhere to the next prompt,
logs each turn for Benji's other channels, can be muted, renamed and marked finished, answers
Claude's questions, takes images and files, and has /btw. This module does the same for a chat
the hub runs, reusing the window's own modules wherever they don't need its screen:

* The window's MCP server, for hyde and ssh chats alike (the tools run here on hyde):
  `say` (spoken.py: the line Benji says when the turn ends or needs the owner; hyde's
  claude-hook.py says it, so hyde chats only), `find_conversations` / `open_conversation`
  (recall.py, archive.py: the app switches to it when the turn ends, with an `open` event on the
  stream) and `run_local_task` (tasks.py). Each chat's Claude Code runs with BENJI_WINDOW set to
  its id, which is what the hook goes by for chosen lines and for /mute.
* elsewhere.py's <benji-elsewhere> note, sent ahead of the next prompt (the transcript and
  archive.py leave it out).
* archive.note_turn after each turn on hyde, so Benji's voice, Discord, texts and email know
  what was said in the app; an ssh chat's file is copied into ~/.claude/benji-synced/<device>/
  after each turn, as a window there would sync it.
* mute (the hook's flag file), rename (a custom-title record, as /rename writes), finished
  (sessions.set_finished, the window's /finished list), /btw (a fork of the session with no
  tools that isn't saved), attachments (images as image blocks, like attach.py; other files
  saved here and @-mentioned, which Claude Code reads itself).

Manager mode, the usage plan's tools and the window's private extras aren't here: see
~/benji-v2/docs/chat-parity.md for why, and what stands in for them.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shlex
import time
import uuid
from pathlib import Path

from aiohttp import web

from benji.hub import chat as chat_module

SERVER = "window"  # the window's own MCP server: tools are mcp__window__<name>
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp")
MUTED = RUNTIME / "benji-claude" / "muted"  # claude-hook.py: a file named for BENJI_WINDOW mutes "done"
UPLOADS = Path.home() / "benji" / "data" / "hub" / "uploads"  # files sent from the app, by conversation
MAX_UPLOAD = 20 * 1024 * 1024
MAX_ATTACHMENTS = 10
BTW_TIMEOUT = 180
# The same words as the window's /btw (benji_code/app.py BTW_PROMPT).
BTW_PROMPT = """The user has asked a side question with /btw while the main conversation carries \
on. Answer it directly and briefly from what is already in the conversation. You have no tools \
for this reply, and neither the question nor your answer will be kept in the conversation."""
SAFE = re.compile(r"[^\w-]")
FILE_NAME = re.compile(r"[^\w.+-]+")

TOOLS_NOTE = """The app's chat has the Benji window's own tools: find_conversations and \
open_conversation (the app switches to it when your turn ends) and run_local_task. Questions you ask \
with AskUserQuestion appear as cards the owner answers in the app."""


def window():
    return chat_module.window()


def _hyde_chat(conv):
    return conv.device == chat_module.HERE


def questions(tool_input):
    """AskUserQuestion's questions as the app's card shows them, or None if there are none it can
    show: [{"question", "header", "multi", "options": [{"label", "description"}]}]."""
    out = []
    for q in (tool_input or {}).get("questions") or []:
        if not isinstance(q, dict) or not str(q.get("question") or "").strip():
            continue
        options = [{"label": str(o.get("label") or ""), "description": str(o.get("description") or "")}
                   for o in q.get("options") or [] if isinstance(o, dict) and o.get("label")]
        out.append({"question": str(q["question"]), "header": str(q.get("header") or ""),
                    "multi": bool(q.get("multiSelect")), "options": options})
    return out or None


def question_response(tool_input, answers):
    """The can_use_tool answer for an AskUserQuestion card, as the window's dialog gives it: the
    questions with the owner's answers (an option's label, labels joined with ", ", or their own
    words), or a refusal if they closed it."""
    asked = [q["question"] for q in questions(tool_input) or []]
    given = {str(k): " ".join(str(v).split()) for k, v in (answers or {}).items()
             if str(k) in asked and str(v).strip()}
    if not given:
        return {"behavior": "deny", "message": "The user declined to answer the questions.", "interrupt": True}
    return {"behavior": "allow", "updatedInput": {**tool_input, "answers": given}}


class WindowExtras:
    def __init__(self, service, *, muted=None, uploads=None, exchanges=None, log_turns=None):
        self.service = service
        self.muted_dir = Path(muted or MUTED)
        self.uploads = Path(uploads or UPLOADS)
        # Benji's own logs are only read and written for hyde's real conversations, never for a
        # service over other folders (the tests'): what was said elsewhere, and archive.note_turn.
        real = Path(service.projects) == chat_module.CLAUDE_DIR / "projects"
        self.exchanges = exchanges or (None if not real else window().elsewhere.EXCHANGES)
        self.log_turns = real if log_turns is None else log_turns
        self.trackers = {}          # conversation id -> elsewhere.Tracker
        self.logged = set()         # (conversation id, prompt time) of copies' turns logged already
        self.commands = []          # Claude Code's own slash commands, from the last session started

    # starting a session

    def runner_options(self, conv):
        """What the runner adds to the Claude Code it starts for conv: the window's MCP server,
        BENJI_WINDOW, and the system prompt lines that go with them."""
        w = window()
        prompt = [TOOLS_NOTE]
        if _hyde_chat(conv):
            prompt.append(w.spoken.PROMPT)
        return {"sdk_mcp_servers": [SERVER], "on_mcp": lambda server, message: self.handle(conv, server, message),
                "env": {"BENJI_WINDOW": SAFE.sub("", conv.id)}, "prompt": "\n\n".join(prompt)}

    def started(self, session):
        """A session started: keep Claude Code's list of slash commands for the app's / menu."""
        info = getattr(getattr(session, "engine", None), "info", None) or {}
        commands = [{"name": c.get("name"), "description": c.get("description") or "",
                     "hint": c.get("argumentHint") or ""}
                    for c in info.get("commands") or [] if isinstance(c, dict) and c.get("name")]
        if commands:
            self.commands = commands

    # the window's MCP server

    def tools(self, conv):
        w = window()
        found = list(w.recall.TOOLS) + list(w.tasks.TOOLS)
        if _hyde_chat(conv):
            found.append(w.spoken.TOOL)
        return found

    async def handle(self, conv, server_name, message):
        """A JSON-RPC message to the window's server from conv's Claude Code."""
        method, message_id = message.get("method"), message.get("id")
        if message_id is None:
            return {"jsonrpc": "2.0", "id": None, "result": {}}
        if server_name != SERVER:
            return {"jsonrpc": "2.0", "id": message_id, "error": {"code": -32601, "message": f"No server {server_name}"}}
        if method == "initialize":
            version = (message.get("params") or {}).get("protocolVersion") or "2025-06-18"
            result = {"protocolVersion": version, "capabilities": {"tools": {}},
                      "serverInfo": {"name": SERVER, "version": "1.0"}}
        elif method == "tools/list":
            result = {"tools": self.tools(conv)}
        elif method == "tools/call":
            params = message.get("params") or {}
            text, failed = await self.call(conv, params.get("name"), params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": failed}
        elif method == "ping":
            result = {}
        else:
            return {"jsonrpc": "2.0", "id": message_id, "error": {"code": -32601, "message": f"No method {method}"}}
        return {"jsonrpc": "2.0", "id": message_id, "result": result}

    async def call(self, conv, name, args):
        """(text, is_error) for one of the window's tools."""
        w = window()
        if name == "say" and _hyde_chat(conv):
            return w.spoken.say(conv.id, args.get("kind"), args.get("line"))
        if name == "find_conversations":
            try:
                days = float(args.get("days") or 0)
            except (TypeError, ValueError):
                days = 0
            found, note = await asyncio.to_thread(w.recall.find, str(args.get("search") or ""), days)
            lines = [c.line() for c in found if c.id != conv.id]
            text = "\n".join(lines) if lines else "No conversations found."
            return (text + "\n\n" + note if note else text), False
        if name == "open_conversation":
            wanted = str(args.get("id") or "").strip()
            if wanted and conv.id.startswith(wanted):
                return "That's this conversation.", True
            try:
                if _hyde_chat(conv):  # copied into hyde's projects first if it's another computer's, to resume here
                    found, title = await asyncio.to_thread(w.recall.prepare, wanted, conv.folder)
                else:  # the app on that device opens it from hyde's copy
                    hit = await asyncio.to_thread(w.archive.locate, wanted)
                    found, title = hit.id, hit.title
            except (LookupError, RuntimeError, OSError) as e:
                return str(e.args[0] if e.args else e), True
            conv.pull_up = found
            self.service.listing = (0.0, [])
            return f"\"{title}\" opens in the app when this turn ends. End your turn now with one short line to the owner.", False
        if name == "run_local_task":
            return await w.tasks.start(args.get("request"), args.get("computer") or "hyde", args.get("name") or "")
        return f"No tool {name}", True

    # what goes with a prompt

    def elsewhere(self, conv):
        """The <benji-elsewhere> note for conv's next prompt, or "" (elsewhere.py). Benji's log is on
        hyde, where the hub is, so every hub chat gets it, whichever device runs it."""
        if not self.exchanges:
            return ""
        tracker = self.trackers.get(conv.id)
        if tracker is None:
            tracker = self.trackers[conv.id] = window().elsewhere.Tracker(str(self.exchanges))
        try:
            return tracker.note()
        except OSError:
            return ""

    def content(self, conv, text, attachments):
        """(what Claude Code is sent, the prompt as shown): text alone, or text with images and
        files. An image goes as an image block, named [Image #n] in the text as Claude Code names
        one; another file is saved here (hyde chats only) and @-mentioned."""
        attachments = [a for a in attachments or [] if isinstance(a, dict)]
        if len(attachments) > MAX_ATTACHMENTS:
            raise chat_module.ChatError(f"Send at most {MAX_ATTACHMENTS} attachments at once.", 400)
        attach = window().attach
        images, mentions = [], []
        for a in attachments:
            name = FILE_NAME.sub("-", os.path.basename(str(a.get("name") or "file"))).strip("-.") or "file"
            try:
                data = base64.b64decode(str(a.get("data") or ""), validate=True)
            except ValueError:
                raise chat_module.ChatError(f"{name} didn't arrive whole; attach it again.", 400) from None
            if len(data) > MAX_UPLOAD:
                raise chat_module.ChatError(f"{name} is over {MAX_UPLOAD // 1024 // 1024} MB.", 400)
            block = attach.image_block(data)
            if block is not None:
                images.append(block)
                continue
            if not _hyde_chat(conv):
                raise chat_module.ChatError(f"Files other than images go to chats on hyde only; {name} wasn't sent.", 400)
            folder = self.uploads / SAFE.sub("", conv.id)
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = folder / f"{uuid.uuid4().hex[:6]}-{name}"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            mentions.append(attach.mention(str(path), conv.folder))
        shown = text
        refs = " ".join(f"[Image #{n}]" for n in range(1, len(images) + 1))
        extra = " ".join(x for x in (refs, " ".join(mentions)) if x)
        if extra:
            shown = f"{text}\n\n{extra}" if text else extra
        if not images:
            return shown, shown
        return [{"type": "text", "text": shown}, *images], shown

    def with_note(self, conv, content):
        """content with the <benji-elsewhere> note ahead of its text, if there's one."""
        note = self.elsewhere(conv)
        if not note:
            return content
        if isinstance(content, str):
            return f"{note}\n\n{content}"
        return [{"type": "text", "text": note}, *content]

    # after a turn

    async def turn_done(self, conv):
        """A turn ended: log it for Benji's other channels, copy an ssh chat's file to hyde, and
        switch the app to a conversation Claude pulled up."""
        if _hyde_chat(conv) and conv.path is None:
            conv.path, _ = self.service.find_file(conv.id)
        if _hyde_chat(conv) and conv.path and self.log_turns:
            await asyncio.to_thread(window().archive.note_turn, conv.path, None, conv.id)
        elif not _hyde_chat(conv):
            await self.fetch_remote(conv)
        if getattr(conv, "pull_up", None):
            target, conv.pull_up = conv.pull_up, None
            self.service._send(conv, "open", {"id": target})

    def copied(self, conv):
        """A copy of a chat another device's app runs (mirror.py) came back idle: log its last
        exchange for Benji's other channels, as archive.note_turn does for a window's turn."""
        if not self.log_turns or conv.transcript is None:
            return False
        messages = conv.transcript.snapshot()
        asked = next((i for i in range(len(messages) - 1, -1, -1) if messages[i]["role"] == "user"), None)
        if asked is None:
            return False
        reply = "\n".join(m["text"] for m in messages[asked + 1:] if m["role"] == "assistant" and m["text"].strip())
        if not reply.strip():
            return False
        heard = window().archive.BUDGET.sub("\n\n", messages[asked]["text"]).strip()
        at = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(messages[asked].get("t") or time.time())) + "Z"
        key = (conv.id, at)
        if key in self.logged:
            return False
        self.logged.add(key)
        entry = {"time": at, "computer": conv.device, "session": conv.id, "heard": heard[:600], "reply": reply[:1200]}
        path = window().archive.TURNS_LOG
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            return False
        return True

    async def fetch_remote(self, conv):
        """Copies an ssh chat's saved file from its device into benji-synced/<device>/, so it's
        listed and read here after the hub restarts (a window there would sync it the same way)."""
        runner = self.service.runners.get(conv.device)
        host = getattr(runner, "host", None)
        if not host or getattr(runner, "command", None):
            return
        folder = window().sessions.project_dir(conv.folder)
        remote = f"cat ~/.claude/projects/{shlex.quote(os.path.basename(folder))}/{shlex.quote(conv.id)}.jsonl"
        try:
            proc = await asyncio.create_subprocess_exec(
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", host, remote,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            data, _ = await asyncio.wait_for(proc.communicate(), 60)
        except (OSError, asyncio.TimeoutError):
            return
        if proc.returncode or not data:
            return
        target = self.service.synced / conv.device / f"{conv.id}.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        conv.path, conv.offset = str(target), len(data)

    # the window's commands

    def muted(self, cid):
        return (self.muted_dir / SAFE.sub("", cid)).exists()

    def set_muted(self, cid, on):
        """/mute: Benji doesn't say this chat is finished (what needs the owner is still said)."""
        path = self.muted_dir / SAFE.sub("", cid)
        if on:
            self.muted_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.touch()
        else:
            path.unlink(missing_ok=True)

    def finished(self):
        try:
            return window().sessions.finished_sessions()
        except OSError:
            return set()

    def set_finished(self, cid, on):
        window().sessions.set_finished(cid, bool(on))
        self.service.listing = (0.0, [])

    def rename(self, conv, title):
        """/rename: a custom-title record in its file (as Claude Code's /rename writes), so the
        Benji window and plain Claude Code show the name too; kept in the hub's store until the
        conversation has a file."""
        title = " ".join(str(title or "").split())[:80]
        if not title:
            raise chat_module.ChatError("Give it a name.", 400)
        if conv.path is None:
            conv.path, _ = self.service.find_file(conv.id)
        if conv.path and _hyde_chat(conv):
            window().sessions.add_title(conv.path, conv.id, title, custom=True)
        if conv.id in self.service.store:
            self.service.store[conv.id]["title"] = title
            self.service._save_store()
        conv.title = title
        self.service.listing = (0.0, [])
        self.service.push_status(conv)
        return title

    async def btw(self, conv, question, command=None):
        """/btw: a side question answered in an unsaved fork of the conversation with no tools, so it
        never joins the conversation or holds up a turn in progress. hyde chats only."""
        question = (question or "").strip()
        if not question:
            raise chat_module.ChatError("Ask something after /btw.", 400)
        if not _hyde_chat(conv):
            raise chat_module.ChatError("/btw works in chats on hyde only so far.", 409)
        w = window()
        chosen = self.service.settings.get(conv.id, {})
        argv = w.engine.claude_command(command or getattr(self.service.runners.get(conv.device), "command", None))
        argv += ["-p", question, "--no-session-persistence", "--tools", "", "--strict-mcp-config",
                 "--append-system-prompt", w.persona.PERSONA + "\n\n" + BTW_PROMPT]
        if conv.path or self.service.find_file(conv.id)[0]:
            argv += ["--resume", conv.id, "--fork-session"]
        for flag in ("model", "effort"):
            if chosen.get(flag):
                argv += [f"--{flag}", chosen[flag]]
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=conv.folder if os.path.isdir(conv.folder) else str(Path.home()),
            env=w.engine.clean_environment(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), BTW_TIMEOUT)
        except asyncio.TimeoutError:
            raise chat_module.ChatError("Claude Code took too long to answer.", 504) from None
        finally:
            if proc.returncode is None:
                await w.engine.reap(proc)
        text = out.decode(errors="replace").strip()
        if proc.returncode and not text:
            raise chat_module.ChatError(err.decode(errors="replace").strip()[-300:] or f"exit code {proc.returncode}", 502)
        return text or "(No answer)"

    # what the app shows

    def detail(self, conv):
        return {"muted": self.muted(conv.id), "finished": conv.id in self.finished(),
                "commands": self.commands}


# HTTP -------------------------------------------------------------------------------------------

def routes(app, handler):
    app.router.add_post("/api/v2/chat/conversations/{id}/rename", handler(_rename))
    app.router.add_post("/api/v2/chat/conversations/{id}/finished", handler(_finished))
    app.router.add_post("/api/v2/chat/conversations/{id}/mute", handler(_mute))
    app.router.add_post("/api/v2/chat/conversations/{id}/btw", handler(_btw))
    # for chats the app runs on its own device (~/benji-v2/src-tauri/src/chat/)
    app.router.add_post("/api/v2/chat/window/{id}/mcp", handler(_mcp))
    app.router.add_get("/api/v2/chat/window/{id}/elsewhere", handler(_elsewhere))
    app.router.add_get("/api/v2/chat/window/{id}/turn", handler(_turn))


def _own(chat, cid):
    conv = chat.get(cid)
    if conv.mirror is not None:
        raise chat_module.ChatError(f"This chat runs in the Benji app on {conv.device}; change it there.", 409)
    return conv


async def _rename(request, chat):
    body = await chat_module._body(request)
    conv = _own(chat, request.match_info["id"])
    return web.json_response({"ok": True, "title": chat.window_extras.rename(conv, body.get("title"))})


async def _finished(request, chat):
    body = await chat_module._body(request)
    conv = chat.get(request.match_info["id"])
    on = bool(body.get("finished", True))
    await asyncio.to_thread(chat.window_extras.set_finished, conv.id, on)
    return web.json_response({"ok": True, "finished": on})


async def _mute(request, chat):
    body = await chat_module._body(request)
    conv = _own(chat, request.match_info["id"])
    on = bool(body.get("muted", True))
    chat.window_extras.set_muted(conv.id, on)
    chat.push_status(conv)
    return web.json_response({"ok": True, "muted": on})


async def _btw(request, chat):
    body = await chat_module._body(request)
    conv = _own(chat, request.match_info["id"])
    started = time.monotonic()
    answer = await chat.window_extras.btw(conv, body.get("question"))
    return web.json_response({"ok": True, "answer": answer, "took": round(time.monotonic() - started, 1)})


def _device_chat(chat, cid, device, folder=""):
    """The Conversation for a chat an app runs on its own device: hyde's copy, or a stand-in until
    the first copy arrives."""
    if not chat_module.mirror.ID.fullmatch(cid):
        raise chat_module.ChatError("That isn't a conversation id.", 400)
    chat.mirrors._refuse_local(cid)
    if cid in chat.mirrors.meta:
        return chat.mirrors.open(cid)
    device = str(device or "")
    if not chat_module.mirror.DEVICE.fullmatch(device):
        raise chat_module.ChatError("Say which device runs it.", 400)
    return chat_module.Conversation(cid, "", device, str(folder or ""))


async def _mcp(request, chat):
    """One JSON-RPC message to the window's MCP server from a chat an app runs itself: the app's
    engine hosts the server name and passes each message here. `open` comes back with the id of a
    conversation open_conversation picked, for the app to switch to when the turn ends."""
    body = await chat_module._body(request)
    conv = _device_chat(chat, request.match_info["id"], body.get("device"), body.get("folder"))
    conv.pull_up = None
    message = body.get("message") if isinstance(body.get("message"), dict) else {}
    reply = await chat.window_extras.handle(conv, SERVER, message)
    return web.json_response({"reply": reply, "open": conv.pull_up})


async def _elsewhere(request, chat):
    """The <benji-elsewhere> note for the next prompt of a chat an app runs itself ("" if none)."""
    conv = _device_chat(chat, request.match_info["id"], request.query.get("device"))
    return web.json_response({"note": chat.window_extras.elsewhere(conv)})


async def held_for(account_uuid):
    """The global stop-at's verdict (stop_at.py) for the account a device's Claude Code is signed in
    with, by its accountUuid: the sentence a held turn is refused with, or None if it may go ahead
    (and whenever that can't be told: an unknown login, no plan readings)."""
    from benji.hub import plans, stop_at
    try:
        _, _, accounts = stop_at.wrapper()
        account = accounts.owner(account_uuid) if account_uuid else None
        if account is None:
            return None
        rows = {r.get("account"): r for r in await asyncio.to_thread(plans.current)}
        hit = stop_at.reached(stop_at.load(), rows.get(account), time.time())
    except Exception:  # noqa: BLE001: a broken check mustn't stop every chat
        return None
    return stop_at.held_text(accounts.LABELS.get(account, account), hit) if hit else None


async def _turn(request, chat):
    """Before a turn of a chat an app runs itself (one call, so a turn waits on hyde once): `held`,
    the sentence to refuse it with if the global stop-at holds it, else null; and `note`, the
    <benji-elsewhere> note to put ahead of its prompt. ?account= is that device's accountUuid."""
    conv = _device_chat(chat, request.match_info["id"], request.query.get("device"))
    held = await held_for(request.query.get("account") or "")
    return web.json_response({"held": held, "note": "" if held else chat.window_extras.elsewhere(conv)})
