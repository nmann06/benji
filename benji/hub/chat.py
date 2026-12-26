"""Chat for Benji v2: talking to Benji (Claude Code sessions) from the app.

`routes(app)` adds the /api/v2/chat/... routes of ~/benji-v2/API.md to the hub's aiohttp app
(the hub's middleware does auth and CORS). A conversation is a Claude Code session: the app's
own, made here, and every saved one on hyde (the Benji window's, plain Claude Code's, and the
copies other computers' windows sync to hyde), listed newest first.

A turn runs Claude Code the way a Benji window does (~/benji-wrapper/benji_code): the window's own
`Engine` (`claude -p` with stream-json both ways), its persona appended to the system prompt, the
same permission mode (auto unless $BENJI_MODE says otherwise) and the same account, MCP connectors,
hooks and memory, because it's the same `claude` with the same ~/.claude. The process stays up
between turns, so the next message starts at once, and stops after IDLE_STOP of quiet; the next
message after that resumes the session (`--resume <id>`). What it streams back becomes Messages
(user, assistant text, tool steps with a one-line summary) sent over SSE as they change; each
carries `v`, a per-conversation counter, so the app keeps whichever copy of a message is newer.

Permission prompts (`can_use_tool`) become approvals: the conversation's status turns "waiting",
the approval shows in its stream and in the hub's needs_you (see needs_you(), answer() and
API.md), and nobody answering within APPROVAL_WAIT counts as a no.

Runners, and other devices
--------------------------
Where a conversation runs is its `device`, and a `Runner` per device starts its sessions. Only
`HydeRunner` exists now: a Claude Code subprocess here. Tasks are meant to run on the device
where the files are, so a laptop or quattro runner would be another Runner class with the same
`open()`, returning a session with the same five calls (send, interrupt, respond, close,
running). The simplest one runs the same Engine with its command swapped for `ssh <device>
claude` (Engine takes `command=`): stream-json goes over ssh's stdin and stdout unchanged, and
--resume finds the session in that device's ~/.claude. The window already syncs that device's
conversation files to hyde (~/.claude/benji-synced/<computer>/), which is how they're listed and
read here. ChatService.runners maps device names to runners; a conversation on a device with no
runner can be read but not sent to, and says so.

By default the app runs a new chat itself, on the device it's on, and only copies it here:
hub/mirror.py keeps those copies, and this module lists and streams them with the rest. A
Conversation with `mirror` set is one of them: nothing runs here for it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web

from benji.hub import chat_window, manager, mirror

HOME = Path.home()
WRAPPER = HOME / "benji-wrapper"
CLAUDE_DIR = HOME / ".claude"
STORE = HOME / "benji" / "data" / "hub" / "chat.json"  # the app's own conversations: folder, device
SETTINGS = HOME / "benji" / "data" / "hub" / "chat-settings.json"  # each conversation's model and effort
MODELS = ("opus", "sonnet", "haiku", "fable")  # Claude Code's aliases for the latest of each
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODES = ("default", "acceptEdits", "plan", "auto")  # the window's shift+tab modes
# Devices hyde can run chats on over ssh (each a Host in ~/.ssh/config, from `benji-join NAME`).
# The laptop isn't here: hyde can't ssh to it. The app on the laptop runs its own chats.
REMOTE = {"quattro": "quattro"}
NOT_YET = {"laptop": "Start it in the Benji app on the laptop; you can carry it on from here."}
WINDOW_SETTINGS = CLAUDE_DIR / "benji-window.json"  # the window's /default-usage effort, if set
HERE = "hyde"

APPROVAL_WAIT = 600     # seconds a permission request waits for an answer before it's a no
IDLE_STOP = 20 * 60     # seconds a quiet Claude Code process is kept for the next message
LIST_LIMIT = 80         # conversations listed
LIST_CACHE = 2.0        # seconds a listing is reused
FLUSH = 0.04            # streamed text goes out at most this often per conversation
TAIL_EVERY = 1.0        # seconds between looks at a conversation another window is running
RESULT_CHARS = 600      # of a tool's output kept with its step

APP_NOTE = """## The Benji app
This conversation is in the chat of the Benji app (Benji v2), on the owner's desktop or laptop, \
not in a terminal window. Replies are rendered as markdown. Tool steps are shown collapsed with \
a one-line summary, and permission prompts appear as approval cards."""

REJECTED = ("The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if "
            "it was a file edit, the new_string was NOT written to the file). STOP what you are "
            "doing and wait for the user to tell you how to proceed.")
NO_QUESTIONS = ("The owner is in the Benji app's chat, which can't show this question dialog yet. "
                "Ask the question in plain text in your reply instead, and wait for their answer.")
TIMED_OUT = ("Nobody answered this permission request in the Benji app within ten minutes, so it was "
             "refused. Stop and say what you were about to do, so the owner can allow it next time.")
PERMISSION_TITLES = {"Bash": "Run", "Edit": "Edit", "MultiEdit": "Edit", "Write": "Write",
                     "NotebookEdit": "Edit", "WebFetch": "Fetch", "WebSearch": "Search the web for"}
FILE_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
QUIET_TOOLS = {"TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "ToolSearch", "TodoWrite"}
COMPUTERS = {"nates-laptop": "laptop"}  # synced folders' names -> device names


class ChatError(Exception):
    """A request that can't be done; the message is said to the owner as it is."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# The Benji window's modules -------------------------------------------------------------------

_window = None


def window():
    """engine, persona, sessions, tools and archive from the Benji window (~/benji-wrapper), the
    same code a window runs Claude Code with. Appended to sys.path, so nothing here is shadowed."""
    global _window
    if _window is None:
        if not (WRAPPER / "benji_code" / "engine.py").exists():
            raise ChatError(f"The Benji window isn't installed here ({WRAPPER} is missing)", 503)
        if str(WRAPPER) not in sys.path:
            sys.path.append(str(WRAPPER))
        from benji_code import accounts, archive, attach, elsewhere, engine, persona, recall, sessions, spoken, tasks, tools
        _window = SimpleNamespace(accounts=accounts, archive=archive, engine=engine, persona=persona,
                                  sessions=sessions, tools=tools, attach=attach, elsewhere=elsewhere,
                                  recall=recall, spoken=spoken, tasks=tasks)
    return _window


def device_of(computer):
    """The device name for a computer's synced folder: nates-laptop -> laptop."""
    return COMPUTERS.get(computer) or ("laptop" if "laptop" in computer else computer)


def clean_title(text, limit=80):
    text = window().archive.BUDGET.sub(" ", text or "")
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def iso_time(stamp):
    if isinstance(stamp, (int, float)):
        return float(stamp)
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return time.time()


def content_text(content):
    """Plain text of a tool result's content (a string, or a list of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def tool_summary(name, tool_input, cwd):
    """One line for a tool step: "Bash git status", "Read benji/hub/chat.py"."""
    label, arg = window().tools.title(name, tool_input or {}, cwd)
    return f"{label} {arg}".strip() if arg else label


# Messages -------------------------------------------------------------------------------------

class Transcript:
    """A conversation's Messages, built from its saved records (history) or from what Claude Code
    streams (live), which give the same ids: a prompt's uuid, a tool call's id, and
    "<API message id>:<n>" for the nth text block of one of Claude's messages.

    Every change bumps `v`; changed messages carry it, and `changed` collects their ids until
    taken."""

    def __init__(self, cwd):
        self.cwd = cwd
        self.messages = []
        self.by_id = {}
        self.v = 0
        self.changed = []
        self.text_count = {}   # API message id -> text blocks seen
        self.waiting = {}      # API message id -> streamed text message ids not yet confirmed
        self.blocks = {}       # (API message id, block index) -> message id, while streaming
        self.current = None    # the API message being streamed
        self.files = []        # files edited or written, in order
        self.usage = {}        # API message id -> (context tokens, output tokens)
        self.model = None

    # building blocks

    def put(self, mid, role, text, t, tool=None):
        self.v += 1
        msg = self.by_id.get(mid)
        if msg is None:
            msg = {"id": mid, "role": role, "text": text, "t": t}
            self.messages.append(msg)
            self.by_id[mid] = msg
        else:
            msg["text"] = text
        if tool is not None:
            msg["tool"] = tool
        msg["v"] = self.v
        if mid not in self.changed:
            self.changed.append(mid)
        return msg

    def take_changed(self):
        changed, self.changed = self.changed, []
        return [self.by_id[m] for m in changed if m in self.by_id]

    def text_id(self, api_id):
        n = self.text_count.get(api_id, 0)
        self.text_count[api_id] = n + 1
        return f"{api_id}:{n}"

    def tool_use(self, block, t):
        name = block.get("name") or "?"
        tool_input = block.get("input") or {}
        old = self.by_id.get(block.get("id"))
        status = (old or {}).get("tool", {}).get("status", "running")
        self.put(block.get("id"), "tool", (old or {}).get("text", ""), t,
                 {"name": name, "summary": tool_summary(name, tool_input, self.cwd), "status": status,
                  "quiet": name in QUIET_TOOLS})
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if name in FILE_TOOLS and path and path not in self.files:
            self.files.append(path)

    def tool_result(self, block, t):
        msg = self.by_id.get(block.get("tool_use_id"))
        if msg is None or msg.get("role") != "tool":
            return
        text = content_text(block.get("content")).strip()
        if len(text) > RESULT_CHARS:
            text = text[:RESULT_CHARS].rstrip() + "\n…"
        tool = dict(msg["tool"], status="error" if block.get("is_error") else "done")
        self.put(msg["id"], "tool", text, msg["t"], tool)

    def user(self, message, t, mid):
        """A user record: the owner's prompt, or tool results."""
        content = (message or {}).get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    self.tool_result(block, t)
        text = window().archive.prompt_text(message)
        if text and mid:
            self.put(mid, "user", text, t)

    def assistant(self, message, t, live=False):
        api_id = message.get("id") or uuid.uuid4().hex
        if message.get("model") and message["model"] != "<synthetic>":
            self.model = message["model"]
        usage = message.get("usage") or {}
        if usage:
            context = sum(usage.get(k) or 0 for k in
                          ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            self.usage[api_id] = (context, usage.get("output_tokens") or 0)
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                queue = self.waiting.get(api_id) if live else None
                mid = queue.pop(0) if queue else None
                if mid is None:
                    if not block.get("text", "").strip():
                        continue
                    mid = self.text_id(api_id)
                self.put(mid, "assistant", block.get("text", ""), self.by_id.get(mid, {}).get("t", t))
            elif kind in ("tool_use", "server_tool_use", "mcp_tool_use"):
                self.tool_use(block, t)

    def tokens(self):
        if not self.usage:
            return None
        values = list(self.usage.values())
        return {"context": values[-1][0], "out": sum(v[1] for v in values)}

    # saved records

    def record(self, record):
        if record.get("isSidechain") or record.get("isMeta") or record.get("isCompactSummary"):
            return
        kind = record.get("type")
        t = iso_time(record.get("timestamp"))
        if kind == "user":
            self.user(record.get("message"), t, record.get("uuid"))
        elif kind == "assistant":
            self.assistant(record.get("message") or {}, t)

    def read(self, f):
        """The records in an open file from where it is; returns how far it read (whole lines)."""
        offset = f.tell()
        for line in f:
            if not line.endswith(b"\n"):
                break  # half written: next time
            offset += len(line)
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                self.record(record)
        return offset

    # what Claude Code streams

    def event(self, msg):
        """One stream-json message from Claude Code."""
        kind = msg.get("type")
        if msg.get("parent_tool_use_id"):
            return  # a subagent's own steps: shown as its tool call
        now = time.time()
        if kind == "stream_event":
            event = msg.get("event") or {}
            etype = event.get("type")
            if etype == "message_start":
                message = event.get("message") or {}
                self.current = message.get("id")
                if message.get("model"):
                    self.model = message["model"]
            elif etype == "content_block_start" and self.current:
                block = event.get("content_block") or {}
                if block.get("type") == "text":
                    mid = self.text_id(self.current)
                    self.waiting.setdefault(self.current, []).append(mid)
                    self.blocks[(self.current, event.get("index"))] = mid
                    self.put(mid, "assistant", block.get("text", ""), now)
                elif block.get("type") in ("tool_use", "server_tool_use", "mcp_tool_use"):
                    self.tool_use(block, now)
            elif etype == "content_block_delta":
                mid = self.blocks.get((self.current, event.get("index")))
                delta = event.get("delta") or {}
                if mid and delta.get("type") == "text_delta" and mid in self.by_id:
                    self.put(mid, "assistant", self.by_id[mid]["text"] + delta.get("text", ""), self.by_id[mid]["t"])
            elif etype == "content_block_stop":
                self.blocks.pop((self.current, event.get("index")), None)
        elif kind == "assistant":
            self.assistant(msg.get("message") or {}, now, live=True)
        elif kind == "user":
            self.user(msg.get("message"), now, msg.get("uuid"))
        elif kind == "system" and msg.get("subtype") == "init":
            self.model = msg.get("model") or self.model

    def snapshot(self):
        return [dict(m) for m in self.messages]


# Runners --------------------------------------------------------------------------------------

class Runner:
    """Starts Claude Code sessions on one device. open() returns a session with:
    `await send(text, message_uuid)`, `await interrupt()`, `await respond(request_id, response)`,
    `await close()`, and `running` (bool); it calls `await on_event(msg)` for each stream-json
    message (ending with {"type": "_exit"}) and `on_permission(request_id, request)` for each
    permission request."""

    device = "?"

    async def open(self, session_id, folder, resume, on_event, on_permission, model=None, effort=None,
                   extras=None, mode=None):
        raise NotImplementedError


class EngineSession:
    """A session over the window's Engine: one `claude -p` process."""

    def __init__(self, engine):
        self.engine = engine

    @property
    def running(self):
        return self.engine.running

    @property
    def pid(self):
        return self.engine.proc.pid if self.engine.proc else None

    async def send(self, text, message_uuid=None):
        await self.engine.send(text, message_uuid)

    async def interrupt(self):
        await self.engine.interrupt()

    async def respond(self, request_id, response):
        await self.engine.respond(request_id, response)

    async def set_mode(self, mode):
        await self.engine.request("set_permission_mode", mode=mode)

    async def close(self):
        await self.engine.stop()


class HydeRunner(Runner):
    """Claude Code here on hyde, started the way a Benji window starts it."""

    device = HERE

    def __init__(self, command=None, permission_mode=None, log_dir=None):
        self.command = command  # tests swap in a fake Claude Code
        self.permission_mode = permission_mode
        self.log_dir = log_dir

    def mode(self):
        w = window()
        return self.permission_mode or w.engine.names.env("MODE", "auto")

    def effort(self):
        try:
            return json.loads(WINDOW_SETTINGS.read_text()).get("default_effort")
        except (OSError, ValueError, AttributeError):
            return None

    async def open(self, session_id, folder, resume, on_event, on_permission, model=None, effort=None,
                   extras=None, mode=None):
        w = window()
        mode = mode or self.mode()
        extra = extras or {}  # chat_window.WindowExtras.runner_options: the window's MCP server and its prompt
        engine = w.engine.Engine(
            folder, on_event, on_permission, model=model,
            effort=effort or self.effort(), permission_mode=mode if mode != "default" else None,
            resume=session_id if resume else None, session_id=None if resume else session_id,
            append_system_prompt=w.persona.PERSONA + "\n\n" + APP_NOTE + (f"\n\n{extra['prompt']}" if extra.get("prompt") else ""),
            sdk_mcp_servers=extra.get("sdk_mcp_servers", ()), on_mcp=extra.get("on_mcp"),
            env={"BENJI_APP_CHAT": session_id, **extra.get("env", {})}, command=self.command,
            log_path=str(Path(self.log_dir) / f"{session_id}.log") if self.log_dir else None)
        session = EngineSession(engine)
        try:
            await engine.start()
        except (w.engine.EngineError, OSError) as e:
            tail = "\n".join(list(engine.stderr)[-4:])
            await engine.stop()
            raise ChatError(f"Claude Code didn't start on hyde: {e}" + (f"\n{tail}" if tail else ""), 502) from None
        return session


class SshRunner(HydeRunner):
    """Claude Code on another device, over ssh from hyde: the same Engine and stream-json, with
    `claude` swapped for `ssh HOST 'cd FOLDER && exec claude ...'`. The session, its transcript and
    its login are that device's own (its ~/.claude); Benji's persona comes from here."""

    def __init__(self, device, host, command=None):
        super().__init__(command=command)
        self.device, self.host = device, host
        self.checked = (0.0, None)  # (when, None if reachable else why not)

    def reachable(self):
        """None if ssh gets in (cached 30 s), else a sentence saying why not."""
        when, why = self.checked
        if time.monotonic() - when < 30:
            return why
        import subprocess
        try:
            r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", self.host,
                                "test -x \"$HOME/.local/bin/claude\" && echo ok"],
                               capture_output=True, text=True, timeout=8)
            if "ok" in r.stdout:
                why = None
            elif r.returncode == 255:
                why = f"{self.device} isn't answering (asleep or off Tailscale)."
            else:
                why = f"Claude Code isn't installed on {self.device}."
        except (OSError, subprocess.TimeoutExpired):
            why = f"{self.device} isn't answering (asleep or off Tailscale)."
        self.checked = (time.monotonic(), why)
        return why

    async def open(self, session_id, folder, resume, on_event, on_permission, model=None, effort=None,
                   extras=None, mode=None):
        why = await asyncio.to_thread(self.reachable)
        if why:
            raise ChatError(why, 503)
        w = window()
        host = self.host

        class RemoteEngine(w.engine.Engine):
            def argv(inner):
                args = super().argv()[1:]  # everything after `claude`
                remote = f"cd {shlex.quote(folder)} && exec \"$HOME/.local/bin/claude\" " + " ".join(shlex.quote(a) for a in args)
                return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", host, remote]

        mode = mode or self.mode()
        extra = extras or {}
        engine = RemoteEngine(
            str(HOME), on_event, on_permission, model=model, effort=effort or self.effort(),
            permission_mode=mode if mode != "default" else None,
            resume=session_id if resume else None, session_id=None if resume else session_id,
            append_system_prompt=w.persona.PERSONA + "\n\n" + APP_NOTE + f"\n\nThis conversation runs on {self.device}, not hyde."
            + (f"\n\n{extra['prompt']}" if extra.get("prompt") else ""),
            sdk_mcp_servers=extra.get("sdk_mcp_servers", ()), on_mcp=extra.get("on_mcp"),
            command=self.command)
        session = EngineSession(engine)
        try:
            await engine.start()
        except (w.engine.EngineError, OSError) as e:
            tail = "\n".join(list(engine.stderr)[-4:])
            await engine.stop()
            self.checked = (0.0, None)
            raise ChatError(f"Claude Code didn't start on {self.device}: {e}" + (f"\n{tail}" if tail else ""), 502) from None
        return session


def default_runners():
    runners = {HERE: HydeRunner()}
    for device, host in REMOTE.items():
        runners[device] = SshRunner(device, host)
    return runners


# Conversations --------------------------------------------------------------------------------

class Conversation:
    def __init__(self, cid, title, device, folder, path=None, updated=None):
        self.id = cid
        self.title = title
        self.device = device
        self.folder = folder
        self.path = path              # its saved file, once there is one
        self.updated = updated or time.time()
        self.started = None
        self.transcript = None
        self.offset = 0               # of its file read into the transcript
        self.session = None
        self.opening = None           # the task starting a session
        self.busy = False
        self.error = None
        self.approvals = {}           # approval id -> {"request_id", "item"}
        self.subscribers = set()
        self.flush_handle = None
        self.idle_handle = None
        self.tail_task = None
        self.elsewhere = None         # "running"/"idle" while a window or Claude Code has it open
        self.restart_after = False    # model or effort changed mid-turn: restart once it ends
        self.mirror = None            # a copy of a chat the app runs on its own device: hub/mirror.py
        self.mirror_online = lambda: False  # whether that app is connected
        self.limit_hit = None         # the turn hit the plan's usage limit: its rate_limit_info

    @property
    def status(self):
        if self.mirror is not None:
            return self.mirror.get("status") or "idle" if self.mirror_online() else "idle"
        if self.approvals:
            return "waiting"
        if self.busy or (self.elsewhere == "running" and not self.session):
            return "running"
        return "idle"

    def summary(self):
        return {"id": self.id, "title": self.title, "device": self.device, "folder": self.folder,
                "updated": int(self.updated), "status": self.status}


class ChatService:
    def __init__(self, *, projects=None, synced=None, live_dir=None, store=None, runners=None,
                 approval_wait=APPROVAL_WAIT, idle_stop=IDLE_STOP, publish=None, settings=None,
                 mirrors=None, window_extras=None, managers=None):
        self.projects = Path(projects or CLAUDE_DIR / "projects")
        self.synced = Path(synced or CLAUDE_DIR / "benji-synced")
        self.live_dir = Path(live_dir or CLAUDE_DIR / "sessions")
        self.store_path = Path(store or STORE)
        self.runners = runners if runners is not None else default_runners()
        self.approval_wait = approval_wait
        self.idle_stop = idle_stop
        self.publish = publish  # called with no arguments when needs_you() changes
        self.conversations = {}
        self.approvals = {}       # approval id -> Conversation
        self.listing = (0.0, [])
        self.store = self._load_store()
        self.settings_path = Path(settings or SETTINGS)
        try:
            self.settings = json.loads(self.settings_path.read_text())
        except (OSError, ValueError):
            self.settings = {}
        self.mirrors = mirror.Mirrors(self, **(mirrors or {}))
        self.window_extras = chat_window.WindowExtras(self, **(window_extras or {}))
        self.managers = manager.Managers(self, **(managers or {}))  # /manager: threads (hub/manager.py)

    # the app's own conversations, kept across restarts

    def _load_store(self):
        try:
            data = json.loads(self.store_path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_store(self):
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.store_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.store, indent=1))
        os.replace(tmp, self.store_path)

    # finding saved conversations

    def _files(self):
        """(path, device) of every saved conversation: hyde's own, then other computers' copies."""
        found = []
        for folder in _listdir(self.projects):
            found += [(str(p), HERE) for p in _jsonl(self.projects / folder)]
        for name in _listdir(self.synced):
            if name != HERE:
                found += [(str(p), device_of(name)) for p in _jsonl(self.synced / name)]
        return found

    def find_file(self, cid):
        for folder in _listdir(self.projects):
            path = self.projects / folder / f"{cid}.jsonl"
            if path.exists():
                return str(path), HERE
        for name in _listdir(self.synced):
            path = self.synced / name / f"{cid}.jsonl"
            if path.exists():
                return str(path), device_of(name)
        return None, None

    def live_sessions(self):
        """{session id: "running"|"idle"} of Claude Codes running on hyde that aren't ours (a
        Benji window, plain Claude Code), from the files Claude Code keeps in ~/.claude/sessions."""
        ours = {c.session.pid for c in self.conversations.values()
                if c.session is not None and getattr(c.session, "pid", None)}
        live = {}
        for name in _listdir(self.live_dir):
            if not name.endswith(".json"):
                continue
            try:
                data = json.loads((self.live_dir / name).read_text())
                pid, sid = int(data["pid"]), data["sessionId"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if pid in ours or not os.path.exists(f"/proc/{pid}"):
                continue
            live[sid] = "idle" if data.get("status", "idle") == "idle" else "running"
        return live

    def list(self):
        now = time.monotonic()
        if now - self.listing[0] < LIST_CACHE:
            rows = self.listing[1]
        else:
            rows = self._list()
            self.listing = (now, rows)
        finished = self.window_extras.finished()  # the window's /finished
        return [dict(r, finished=True) if r["id"] in finished else dict(r) for r in rows]

    def _list(self):
        w = window()
        files = self._files()
        devices = dict(files)
        found = {}
        for s in w.sessions._sessions([p for p, _ in files], LIST_LIMIT):
            device = devices.get(s.path, HERE)
            if s.id in found and found[s.id]["updated"] >= s.modified:
                continue
            found[s.id] = {"id": s.id, "title": clean_title(s.title) or "Untitled", "device": device,
                           "folder": s.cwd or str(HOME), "updated": s.modified, "status": "idle"}
        for cid, saved in self.store.items():  # new ones, with nothing said yet
            if cid not in found:
                found[cid] = {"id": cid, "title": saved.get("title") or "New conversation",
                              "device": saved.get("device", HERE), "folder": saved.get("folder", str(HOME)),
                              "updated": saved.get("created", 0), "status": "idle"}
            elif saved.get("device"):  # where it runs now, wherever a copy of its file is (hub/move.py)
                found[cid].update(device=saved["device"], folder=saved.get("folder") or found[cid]["folder"])
        for tid in self.managers.thread_ids():  # /manager threads show in their coordinator, not here
            found.pop(tid, None)
        for cid in self.mirrors.meta:  # over any other copy of the same conversation
            found[cid] = self.mirrors.row(cid)
        for cid in self.mirrors.local_only():
            found.pop(cid, None)
        live = self.live_sessions()
        for cid, row in found.items():
            conv = self.conversations.get(cid)
            if row.get("mirror"):
                continue
            if conv is not None:
                conv.elsewhere = live.get(cid)
                row.update(title=conv.title if conv.title != "New conversation" else row["title"],
                           updated=max(row["updated"], conv.updated), status=conv.status)
            elif cid in live:
                row["status"] = live[cid]
            row["updated"] = int(row["updated"])
        rows = sorted(found.values(), key=lambda r: r["updated"], reverse=True)
        return rows[:LIST_LIMIT]

    def get(self, cid):
        """The Conversation, with its transcript read; raises ChatError(404), or 410 if it's local-only."""
        self.mirrors._refuse_local(cid)
        if cid in self.mirrors.meta:
            return self.mirrors.open(cid)
        conv = self.conversations.get(cid)
        if conv is None:
            path, device = self.find_file(cid)
            saved = self.store.get(cid)
            if path is None and saved is None:
                raise ChatError("There's no conversation with that id on hyde.", 404)
            title, folder = "New conversation", (saved or {}).get("folder", str(HOME))
            if path:
                w = window()
                try:
                    stitle, _, _, _, cwd = w.sessions.summarize(path)
                    title, folder = clean_title(stitle) or title, cwd or folder
                except OSError:
                    pass
            if saved and saved.get("device"):  # where it runs now, wherever a copy of its file is (hub/move.py)
                device, folder = saved["device"], saved.get("folder") or folder
            conv = Conversation(cid, title, device or (saved or {}).get("device", HERE), folder, path,
                                os.path.getmtime(path) if path else (saved or {}).get("created"))
            self.conversations[cid] = conv
        if conv.transcript is None:
            conv.transcript = Transcript(conv.folder)
            self._read_more(conv)
        conv.elsewhere = self.live_sessions().get(cid)
        return conv

    def _read_more(self, conv):
        """Reads what's been added to its file since last time; returns the changed Messages."""
        if conv.path is None:
            conv.path, _ = self.find_file(conv.id)
            if conv.path is None:
                return []
        try:
            with open(conv.path, "rb") as f:
                if os.fstat(f.fileno()).st_size < conv.offset:
                    conv.transcript, conv.offset = Transcript(conv.folder), 0
                f.seek(conv.offset)
                conv.offset = conv.transcript.read(f)
            conv.updated = os.path.getmtime(conv.path)
        except OSError:
            return []
        return conv.transcript.take_changed()

    def detail(self, conv):
        t = conv.transcript
        copy = {"mirror": True, "online": self.mirrors.online(conv.device)} if conv.mirror is not None else {}
        return {**copy, "id": conv.id, "title": conv.title, "device": conv.device, "folder": conv.folder,
                "status": conv.status, "started": conv.started, "updated": int(conv.updated),
                "model": t.model, "mode": self.mode_for(conv), "tokens": self.tokens_of(conv),
                "files": list(t.files), "approvals": self.approvals_of(conv),
                "elsewhere": conv.elsewhere is not None, "error": conv.error,
                "choices": self.choices(conv), **self.window_extras.detail(conv),
                "manager": self.managers.state(conv), "v": t.v, "messages": t.snapshot()}

    def tokens_of(self, conv):
        if conv.mirror is not None:
            return conv.mirror.get("tokens")
        return conv.transcript.tokens() if conv.transcript else None

    def approvals_of(self, conv):
        """What it's waiting to be allowed. A copy's can only be answered while its app is there."""
        if conv.mirror is not None and not self.mirrors.online(conv.device):
            return []
        return [a["item"] for a in conv.approvals.values()]

    def mode_for(self, conv):
        if conv.mirror is not None:
            return conv.mirror.get("mode")
        runner = self.runners.get(conv.device)
        chosen = self.settings.get(conv.id, {}).get("mode")
        return chosen or (runner.mode() if isinstance(runner, HydeRunner) else None)

    def create(self, folder=None, device=None):
        device = device or HERE
        if device not in self.runners:
            raise ChatError(f"Chats can't run on {device} yet; only on {', '.join(self.runners)}.", 400)
        folder = os.path.expanduser(folder or str(HOME))
        if device == HERE and not os.path.isdir(folder):
            raise ChatError(f"There's no folder {folder} on {device}.", 400)
        runner = self.runners[device]
        if isinstance(runner, SshRunner):
            why = runner.reachable()
            if why:
                raise ChatError(why, 503)
        cid = str(uuid.uuid4())
        self.store[cid] = {"folder": folder, "device": device, "created": int(time.time())}
        self._save_store()
        conv = Conversation(cid, "New conversation", device, folder)
        conv.transcript = Transcript(folder)
        self.conversations[cid] = conv
        self.listing = (0.0, [])
        return conv

    # running turns

    def _check_runnable(self, conv):
        if conv.device not in self.runners:
            raise ChatError(f"That conversation ran on {conv.device}, and the app can only run chats on "
                            f"{', '.join(self.runners)} so far. Carry on in the Benji window there.", 409)
        if conv.session is None and conv.elsewhere is not None:
            raise ChatError("That conversation is open in a Benji window or Claude Code on hyde. Send it "
                            "there, or close that one and carry on here.", 409)

    async def ensure_session(self, conv):
        _check_moving(conv)
        conv.elsewhere = self.live_sessions().get(conv.id)
        self._check_runnable(conv)
        if conv.session is not None and conv.session.running:
            return conv.session
        if conv.opening is None:
            conv.opening = asyncio.ensure_future(self._open(conv))
        try:
            return await asyncio.shield(conv.opening)
        finally:
            if conv.opening is not None and conv.opening.done():
                conv.opening = None

    async def _open(self, conv):
        runner = self.runners[conv.device]
        resume = (conv.path is not None or self.find_file(conv.id)[0] is not None
                  or bool(self.store.get(conv.id, {}).get("started")))
        chosen = self.settings.get(conv.id, {})
        session = await runner.open(conv.id, conv.folder, resume,
                                    lambda msg: self.on_event(conv, msg),
                                    lambda rid, req: self.on_permission(conv, rid, req),
                                    model=chosen.get("model"), effort=chosen.get("effort"),
                                    extras=self.managers.runner_options(conv, self.window_extras.runner_options(conv)),
                                    mode=chosen.get("mode"))
        conv.session = session
        self.window_extras.started(session)
        conv.started = conv.started or int(time.time())
        if conv.id in self.store and not self.store[conv.id].get("started"):
            self.store[conv.id]["started"] = True  # the device has its transcript now: resume it next time
            self._save_store()
        conv.error = None
        if conv.tail_task:
            conv.tail_task.cancel()
            conv.tail_task = None
        self._schedule_idle(conv)
        return session

    # model, effort and account

    def choices(self, conv):
        """What the app shows in its pickers: this conversation's model and effort (None is Claude
        Code's own default; default_effort is the Benji window's /default-usage), and hyde's
        Claude account."""
        if conv.mirror is not None:
            return conv.mirror.get("choices")
        chosen = self.settings.get(conv.id, {})
        runner = self.runners.get(conv.device)
        return {"model": chosen.get("model"), "effort": chosen.get("effort"),
                "default_effort": runner.effort() if isinstance(runner, HydeRunner) else None,
                "models": list(MODELS), "efforts": list(EFFORTS), "pending": conv.restart_after,
                "mode": chosen.get("mode"), "modes": list(MODES)}

    async def configure(self, cid, model=..., effort=..., mode=...):
        """Sets a conversation's model and/or effort (None for the default). Claude Code takes them
        when it starts, so an idle process is closed now and the next message resumes the session
        with them; mid-turn, that happens when the turn ends."""
        conv = self.get(cid)
        if conv.mirror is not None:
            await self.mirrors.command(conv, "settings", **{k: v for k, v in (("model", model), ("effort", effort),
                                                                              ("mode", mode)) if v is not ...})
            return conv
        chosen = dict(self.settings.get(cid, {}))
        if model is not ...:
            if model not in (None, *MODELS):
                raise ChatError(f"Pick one of: {', '.join(MODELS)}, or the default.", 400)
            chosen["model"] = model
        if effort is not ...:
            if effort not in (None, *EFFORTS):
                raise ChatError(f"Pick one of: {', '.join(EFFORTS)}, or the default.", 400)
            chosen["effort"] = effort
        if mode is not ...:
            if mode not in (None, *MODES):
                raise ChatError(f"Pick one of: {', '.join(MODES)}, or the default.", 400)
            chosen["mode"] = mode
        chosen = {k: v for k, v in chosen.items() if v is not None}
        if chosen:
            self.settings[cid] = chosen
        else:
            self.settings.pop(cid, None)
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.settings, indent=1))
        os.replace(tmp, self.settings_path)
        live_mode = mode is not ... and model is ... and effort is ...  # Claude Code switches mode as it runs
        if conv.session is not None and conv.session.running and live_mode:
            runner = self.runners.get(conv.device)
            try:
                await conv.session.set_mode(mode or (runner.mode() if isinstance(runner, HydeRunner) else "default"))
            except Exception:  # noqa: BLE001: an older Claude Code: it takes it at the next start
                live_mode = False
        if conv.session is not None and conv.session.running and not live_mode:
            if conv.busy:
                conv.restart_after = True
            else:
                await self._close(conv)
        self.push_status(conv)
        return conv

    def accounts(self):
        a = window().accounts
        spent = {}
        for n in a.ACCOUNTS:
            until = a.spent_until(n)
            spent[n] = int(until) if until > time.time() else None
        return {"current": a.current(), "auto_switch": self.auto_switch(),
                "accounts": [{"name": n, "label": a.LABELS[n], "saved": bool(a.saved(n)), "spent_until": spent[n]}
                             for n in a.ACCOUNTS]}

    async def switch_account(self, name):
        """Switches hyde's Claude login, like the window's /account: everything that starts from
        now uses it. The app's idle Claude Code processes are closed so their next message starts
        on the new login; ones mid-turn finish on the old one."""
        a = window().accounts
        if name not in a.ACCOUNTS:
            raise ChatError(f"There's no account {name!r}: pick {' or '.join(a.ACCOUNTS)}.", 400)
        result = await asyncio.to_thread(a.switch, name)
        if result == "login":
            raise ChatError(f"{a.LABELS[name]}'s login isn't saved on hyde yet. Run /account {name} once in a "
                            "Benji window and sign in there.", 409)
        if result == "unsupported":
            raise ChatError("hyde isn't signed in to Claude Code, so there's no login to switch.", 409)
        if result == "switched":
            for conv in list(self.conversations.values()):
                if conv.session is not None and conv.session.running and not conv.busy:
                    await self._close(conv)
            try:
                from benji.hub import bus
                bus.refresh("plans")
            except Exception:  # noqa: BLE001: the plans panel catches up at its next poll
                pass
        return {"result": result, **self.accounts()}

    def auto_switch(self):
        """The Benji window's /switch setting: move to the other account at a usage limit."""
        try:
            return bool(json.loads(WINDOW_SETTINGS.read_text()).get("auto_switch"))
        except (OSError, ValueError, AttributeError):
            return False

    def set_auto_switch(self, on):
        """Sets /switch for the app and every Benji window started from now (the window's own
        settings file, written whole)."""
        path = Path(os.path.realpath(WINDOW_SETTINGS))
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        saved["auto_switch"] = bool(on)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(saved, indent=2))
        os.replace(tmp, path)

    async def switch_spent(self, info):
        """/switch when a chat on hyde hits its plan's limit: marks that account spent and moves
        hyde to the other one, unless it's spent too. (switched, what to tell the owner)."""
        a = window().accounts
        old = a.current()
        target = a.other(old)
        resets = info.get("resetsAt") or time.time() + 5 * 3600
        when = datetime.fromtimestamp(float(resets)).strftime("%H:%M")
        try:
            a.mark_spent(old, resets)
            spent = target is not None and a.spent_until(target) > time.time()
            ready = target is not None and (a.saved(target) or a.current() == target)
        except OSError:
            spent, ready = True, False
        if not ready or spent:
            other = a.LABELS.get(target, "the other") if target else "the other"
            return False, (f"{a.LABELS.get(old, 'This')} plan is spent until {when}, and {other} plan "
                           + ("is spent too." if spent else "isn't saved on hyde.") + " Waiting for a reset.")
        try:
            await self.switch_account(target)
        except ChatError as e:
            return False, str(e)
        return True, (f"_{a.LABELS.get(old, 'That')} plan is spent until {when}, so I've switched hyde to "
                      f"{a.LABELS[target]}'s and I'm carrying on._")

    async def _switch_and_retry(self, conv, info):
        """/switch for a chat the hub runs: switch plans and send the message again there."""
        last = next((m for m in reversed(conv.transcript.snapshot()) if m.get("role") == "user"), None)
        switched, note = await self.switch_spent(info)
        if not switched:
            conv.error = note
            self.push_status(conv)
            return
        if conv.session is not None and conv.session.running:
            await self._close(conv)
        conv.transcript.put(str(uuid.uuid4()), "assistant", note, time.time())
        self.flush(conv, now=True)
        if last and last.get("text"):
            conv.busy, conv.error = True, None
            self.push_status(conv)
            try:
                session = await self.ensure_session(conv)
                await session.send(last["text"], str(uuid.uuid4()))
            except Exception as e:  # noqa: BLE001
                conv.busy = False
                conv.error = f"Switched plans, but couldn't carry on: {e}"
                self.push_status(conv)

    def devices(self):
        """Where a new chat can run: each device with a runner, and whether it can right now."""
        out = []
        for name, runner in self.runners.items():
            why = runner.reachable() if isinstance(runner, SshRunner) else None
            out.append({"name": name, "available": why is None, "why": why})
        for name, why in NOT_YET.items():
            if name not in self.runners:
                out.append({"name": name, "available": False, "why": why})
        return out

    async def warm(self, cid):
        conv = self.get(cid)
        if conv.mirror is not None:
            return conv  # its own app starts it
        await self.ensure_session(conv)
        return conv

    async def send(self, cid, text, mid=None, attachments=None):
        """Starts a turn; mid is the app's own id for the message (a uuid), so it can show it at once.
        attachments: [{"name", "data": base64}] (chat_window.WindowExtras.content)."""
        text = (text or "").strip()
        if not text and not attachments:
            raise ChatError("There's nothing to send.", 400)
        conv = self.get(cid)
        _check_moving(conv)
        if conv.mirror is not None:  # the app there runs it, and its copy brings the message back here
            mid = str(mid) if mirror.ID.fullmatch(str(mid)) else str(uuid.uuid4())
            sent = [{"name": str(a.get("name") or ""), "data": str(a.get("data") or "")}
                    for a in attachments or [] if isinstance(a, dict)]  # the app there reads them (window.rs)
            await self.mirrors.command(conv, "send", text=text, mid=mid, **({"attachments": sent} if sent else {}))
            return mid
        conv.elsewhere = self.live_sessions().get(conv.id)
        self._check_runnable(conv)
        await self._check_stop_at(conv)
        try:
            mid = str(uuid.UUID(str(mid)))
        except ValueError:
            mid = None
        if mid is None or mid in conv.transcript.by_id:
            mid = str(uuid.uuid4())
        content, shown = self.window_extras.content(conv, text, attachments)
        conv.transcript.put(mid, "user", shown, time.time())  # shown at once, before Claude Code is up
        if conv.title == "New conversation":
            conv.title = clean_title(shown, 60)
            if cid in self.store:
                self.store[cid]["title"] = conv.title
                self._save_store()
        conv.busy, conv.error, conv.updated = True, None, time.time()
        self.listing = (0.0, [])
        self.flush(conv, now=True)
        self.push_status(conv)
        try:
            session = await self.ensure_session(conv)
            await session.send(self.window_extras.with_note(conv, content), mid)
        except Exception as e:
            conv.busy = False
            conv.error = str(e) if isinstance(e, ChatError) else f"Couldn't reach Claude Code: {e}"
            self.push_status(conv)
            raise
        self._cancel_idle(conv)
        return mid

    async def _check_stop_at(self, conv):
        """The global stop-at (stop_at.py): a turn doesn't start past it, unless /switch moves hyde
        to the other plan first (noted in the conversation)."""
        from benji.hub import stop_at
        try:
            note = await stop_at.gate(self, conv)
        except ChatError:
            raise
        except Exception:  # noqa: BLE001: a broken check mustn't stop every chat
            import logging
            logging.getLogger("benji.hub").exception("stop-at check")
            return
        if note:
            conv.transcript.put(str(uuid.uuid4()), "assistant", note, time.time())

    async def stop(self, cid):
        conv = self.get(cid)
        if conv.mirror is not None:
            await self.mirrors.command(conv, "stop")
            return
        for aid in list(conv.approvals):
            await self._answer(conv, aid, False, interrupt=True)
        if conv.session is None or not conv.session.running:
            conv.busy = False
            self.push_status(conv)
            return
        try:
            await conv.session.interrupt()
        except Exception:
            await self._close(conv)
        conv.busy = False
        self.push_status(conv)

    async def on_event(self, conv, msg):
        kind = msg.get("type")
        if kind == "_exit":
            exited = conv.session
            conv.session = None
            if conv.busy:
                tail = (msg.get("stderr") or "").strip().splitlines()[-3:]
                conv.error = "Claude Code stopped partway." + (f" {' '.join(tail)}" if tail else "")
            conv.busy = False
            self._drop_approvals(conv)
            self._reread_offset(conv)
            if exited is not None:
                self.push_status(conv)
            if conv.subscribers:
                self._start_tail(conv)
            return
        if kind == "control_cancel_request":
            rid = msg.get("request_id")
            for aid, a in list(conv.approvals.items()):
                if a["request_id"] == rid:
                    self._remove_approval(conv, aid)
            self.push_status(conv)
            return
        if kind == "result":
            conv.busy = False
            if conv.limit_hit is not None:
                info, conv.limit_hit = conv.limit_hit, None
                if self.auto_switch():
                    asyncio.ensure_future(self._switch_and_retry(conv, info))
            if conv.restart_after:  # a new model or effort waits for the turn to end
                conv.restart_after = False
                asyncio.ensure_future(self._close(conv))
            if msg.get("is_error") and msg.get("subtype") != "error_during_execution":
                conv.error = clean_title(str(msg.get("result") or msg.get("subtype") or "The turn failed."), 300)
            conv.updated = time.time()
            self.listing = (0.0, [])
            self.flush(conv, now=True)
            self.push_status(conv)
            self._schedule_idle(conv)
            asyncio.ensure_future(self.window_extras.turn_done(conv))
            self.managers.turn_ended(conv)
            return
        if kind == "system" and msg.get("subtype") == "status" and msg.get("permissionMode"):
            return
        if kind == "assistant" and conv.device == HERE:
            try:
                info = window().engine.usage_limit(msg)
            except ChatError:
                info = None
            if info is not None:
                conv.limit_hit = info
        conv.transcript.event(msg)
        self.flush(conv)

    # permission requests

    def on_permission(self, conv, request_id, request, session=None):
        """session: the Claude Code that asked, if it isn't conv's own (a /manager thread's)."""
        name = request.get("tool_name") or "?"
        tool_input = request.get("input") or {}
        if name.startswith((f"mcp__{chat_window.SERVER}__", "mcp__manager__")):  # the window's own tools, as a window allows them
            asyncio.ensure_future(self._respond(conv, request_id, {"behavior": "allow", "updatedInput": tool_input}, session))
            return
        questions = chat_window.questions(tool_input) if name == "AskUserQuestion" else None
        if name == "AskUserQuestion" and not questions:
            asyncio.ensure_future(self._respond(conv, request_id, {"behavior": "deny", "message": NO_QUESTIONS}, session))
            return
        aid = "chat-" + uuid.uuid4().hex[:12]
        summary = tool_summary(name, tool_input, conv.folder)
        if name == "ExitPlanMode":
            title = f"Go ahead with the plan in “{conv.title}”?"
            body = tool_input.get("plan") or ""
        else:
            verb = PERMISSION_TITLES.get(name)
            arg = summary.split(" ", 1)[1] if verb and " " in summary else summary
            title = f"{verb} “{clean_title(arg, 90)}”?" if verb else f"Allow {clean_title(summary, 90)}?"
            body = tool_input.get("command") or tool_input.get("url") or tool_input.get("file_path") or ""
        reason = request.get("decision_reason") if isinstance(request.get("decision_reason"), str) else ""
        detail = f"Asked by “{conv.title}” on {conv.device}."
        if request.get("description") and request["description"] != name:
            detail += f" {request['description']}"
        if reason:
            detail += f" {reason}"
        item = {"id": aid, "kind": "approval", "title": title, "detail": detail,
                "expires": int(time.time() + self.approval_wait), "actions": ["allow", "deny"],
                "conversation": conv.id, "device": conv.device, "tool": name,
                "body": clean_title(body, 2000) if body else "", "tool_use_id": request.get("tool_use_id")}
        if questions:  # answered in the app with a card (chat_window.questions), like the window's dialog
            item.update(kind="question", title=f"Benji has a question in “{clean_title(conv.title, 60)}”",
                        detail=f"Asked on {conv.device}.", actions=["answer"], body="", questions=questions)
        timer = asyncio.get_running_loop().call_later(
            self.approval_wait, lambda: asyncio.ensure_future(self._expire(conv, aid)))
        conv.approvals[aid] = {"request_id": request_id, "item": item, "input": tool_input, "timer": timer,
                               "session": session}
        self.approvals[aid] = conv
        self.push_status(conv)
        self._needs_you_changed()

    async def _respond(self, conv, request_id, response, session=None):
        session = session or conv.session
        if session is not None and session.running:
            try:
                await session.respond(request_id, response)
            except Exception:
                pass

    async def _expire(self, conv, aid):
        a = conv.approvals.get(aid)
        if a is not None:
            self._remove_approval(conv, aid)
            await self._respond(conv, a["request_id"], {"behavior": "deny", "message": TIMED_OUT, "interrupt": True},
                                a.get("session"))
            self.push_status(conv)

    async def answer(self, aid, allow, answers=None):
        """Answers a waiting permission request; False if it isn't one of chat's (or is gone).
        answers ({question: answer}) answers an AskUserQuestion card."""
        conv = self.approvals.get(aid)
        if conv is None or aid not in conv.approvals:
            return False
        if conv.mirror is not None:
            await self.mirrors.command(conv, "answer", approval=aid, allow=bool(allow),
                                       **({"answers": answers} if answers is not None else {}))
            return True
        await self._answer(conv, aid, allow, answers=answers)
        return True

    async def _answer(self, conv, aid, allow, interrupt=True, answers=None):
        a = conv.approvals.get(aid)
        if a is None:
            return
        self._remove_approval(conv, aid)
        response = ({"behavior": "allow", "updatedInput": a["input"]} if allow
                    else {"behavior": "deny", "message": REJECTED, "interrupt": interrupt})
        if a["item"].get("kind") == "question":
            response = chat_window.question_response(a["input"], answers if allow else None)
        await self._respond(conv, a["request_id"], response, a.get("session"))
        self.push_status(conv)

    def _remove_approval(self, conv, aid):
        a = conv.approvals.pop(aid, None)
        self.approvals.pop(aid, None)
        if a is not None:
            if a["timer"] is not None:
                a["timer"].cancel()
            self._needs_you_changed()

    def _drop_approvals(self, conv):
        for aid, a in list(conv.approvals.items()):
            if a.get("session") is not None and a["session"].running:
                continue  # a /manager thread's, which is still waiting for it
            self._remove_approval(conv, aid)

    def needs_you(self):
        """Waiting permission requests, oldest first, as needs_you items (API.md)."""
        items = [a for c in self.conversations.values() for a in self.approvals_of(c)]
        return sorted(items, key=lambda i: i.get("expires") or 0)

    def _needs_you_changed(self):
        if self.publish is not None:
            try:
                self.publish()
            except Exception:
                pass

    # quiet processes, and conversations run elsewhere

    def _schedule_idle(self, conv):
        self._cancel_idle(conv)
        loop = asyncio.get_running_loop()
        conv.idle_handle = loop.call_later(self.idle_stop, lambda: asyncio.ensure_future(self._idle(conv)))

    def _cancel_idle(self, conv):
        if conv.idle_handle is not None:
            conv.idle_handle.cancel()
            conv.idle_handle = None

    async def _idle(self, conv):
        if conv.busy or conv.approvals:
            self._schedule_idle(conv)
            return
        await self._close(conv)

    async def _close(self, conv):
        session, conv.session = conv.session, None
        self._cancel_idle(conv)
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass
        self._reread_offset(conv)

    def _reread_offset(self, conv):
        """After our own run, its file holds what was streamed: tailing goes on from its end."""
        if conv.path is None:
            conv.path, _ = self.find_file(conv.id)
        if conv.path:
            try:
                conv.offset = os.path.getsize(conv.path)
                conv.updated = os.path.getmtime(conv.path)
            except OSError:
                pass

    def _start_tail(self, conv):
        if conv.tail_task is None and conv.session is None and conv.mirror is None:
            conv.tail_task = asyncio.ensure_future(self._tail(conv))

    async def _tail(self, conv):
        """While the app watches a conversation that isn't ours to run, pick up what its window
        writes to its file."""
        try:
            while conv.subscribers and conv.session is None:
                before = conv.elsewhere
                conv.elsewhere = self.live_sessions().get(conv.id)
                changed = self._read_more(conv)
                for m in changed:
                    self._send(conv, "message", m)
                if changed or before != conv.elsewhere:
                    self.push_status(conv)
                await asyncio.sleep(TAIL_EVERY)
        except asyncio.CancelledError:
            pass
        finally:
            conv.tail_task = None

    # streaming to the app

    def flush(self, conv, now=False):
        if now:
            if conv.flush_handle is not None:
                conv.flush_handle.cancel()
                conv.flush_handle = None
            for m in conv.transcript.take_changed():
                self._send(conv, "message", dict(m))
        elif conv.flush_handle is None:
            def go():
                conv.flush_handle = None
                self.flush(conv, now=True)
            conv.flush_handle = asyncio.get_running_loop().call_later(FLUSH, go)

    def status_of(self, conv):
        copy = {"online": self.mirrors.online(conv.device)} if conv.mirror is not None else {}
        return {**copy, "id": conv.id, "status": conv.status, "title": conv.title,
                "approvals": self.approvals_of(conv),
                "error": conv.error, "elsewhere": conv.elsewhere is not None,
                "model": conv.transcript.model if conv.transcript else None,
                "tokens": self.tokens_of(conv),
                "files": list(conv.transcript.files) if conv.transcript else [],
                "choices": self.choices(conv), "muted": self.window_extras.muted(conv.id),
                "manager": self.managers.state(conv)}

    def push_status(self, conv):
        self._send(conv, "status", self.status_of(conv))

    def _send(self, conv, event, data):
        for q in list(conv.subscribers):
            q.put_nowait((event, data))

    async def close_all(self):
        self.mirrors.save_all()
        await self.managers.close_all()
        for conv in list(self.conversations.values()):
            if conv.tail_task:
                conv.tail_task.cancel()
            self._drop_approvals(conv)
            await self._close(conv)


def _check_moving(conv):
    """While /move carries it to another device (hub/move.py), nothing new starts on this one."""
    if getattr(conv, "moving", None):
        raise ChatError(f"It's moving to {conv.moving} right now. Send it again once it's there.", 409)


def _listdir(path):
    try:
        return os.listdir(path)
    except OSError:
        return []


def _jsonl(directory):
    return [directory / n for n in _listdir(directory) if n.endswith(".jsonl")]


# HTTP -----------------------------------------------------------------------------------------

SERVICE_KEY = web.AppKey("benji_chat", ChatService)
service: ChatService | None = None  # the hub's, once routes() has run


def _error(e):
    return web.json_response({"error": str(e)}, status=getattr(e, "status", 500))


async def _body(request):
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError):
        data = {}
    return data if isinstance(data, dict) else {}


def _hub_publish():
    """Tells the hub that needs_you changed, if it has a bus that can rebuild a section."""
    try:
        from benji.hub import bus
    except ImportError:
        return
    refresh = getattr(bus, "refresh", None)
    if callable(refresh):
        refresh("needs_you")


def routes(app, chat=None):
    """Adds /api/v2/chat/... to the hub's app. chat is a ChatService (tests make their own)."""
    global service
    chat = chat or ChatService(publish=_hub_publish)
    service = chat
    app[SERVICE_KEY] = chat

    def handler(fn):
        async def wrapped(request):
            try:
                return await fn(request, chat)
            except ChatError as e:
                return _error(e)
        return wrapped

    app.router.add_get("/api/v2/chat/conversations", handler(_list))
    app.router.add_post("/api/v2/chat/conversations", handler(_create))
    app.router.add_get("/api/v2/chat/conversations/{id}", handler(_get))
    app.router.add_post("/api/v2/chat/conversations/{id}/messages", handler(_send))
    app.router.add_post("/api/v2/chat/conversations/{id}/stop", handler(_stop))
    app.router.add_post("/api/v2/chat/conversations/{id}/warm", handler(_warm))
    app.router.add_get("/api/v2/chat/conversations/{id}/stream", handler(_stream))
    app.router.add_post("/api/v2/chat/approvals/{aid}", handler(_approve))
    app.router.add_post("/api/v2/chat/conversations/{id}/settings", handler(_settings))
    app.router.add_get("/api/v2/chat/accounts", handler(_accounts))
    app.router.add_post("/api/v2/chat/accounts", handler(_switch_account))
    app.router.add_get("/api/v2/chat/devices", handler(_devices))
    mirror.routes(app, handler)
    try:
        from benji.hub import move
        move.routes(app, handler, chat)
    except ImportError:
        pass
    chat_window.routes(app, handler)
    manager.routes(app, handler)

    async def cleanup(_app):
        await chat.close_all()
    app.on_cleanup.append(cleanup)
    return chat


def needs_you():
    """The hub's needs_you items from chat: waiting permission requests (API.md)."""
    return service.needs_you() if service is not None else []


async def answer(aid, allow):
    """For the hub's POST /api/v2/approvals/{id}: True if it was chat's approval."""
    try:
        return await service.answer(aid, bool(allow)) if service is not None else False
    except ChatError as e:  # it's asked by an app on another device, which can't be reached now
        from benji.panel.server import Fail
        raise Fail(e.status, str(e)) from None


async def _list(request, chat):
    return web.json_response(await asyncio.to_thread(chat.list))


async def _create(request, chat):
    body = await _body(request)
    conv = chat.create(body.get("folder"), body.get("device"))
    return web.json_response(conv.summary(), status=201)


async def _get(request, chat):
    conv = chat.get(request.match_info["id"])
    return web.json_response(chat.detail(conv))


async def _send(request, chat):
    body = await _body(request)
    mid = await chat.send(request.match_info["id"], body.get("text"), body.get("id"), body.get("attachments"))
    return web.json_response({"ok": True, "id": mid}, status=202)


async def _stop(request, chat):
    await chat.stop(request.match_info["id"])
    return web.json_response({"ok": True})


async def _warm(request, chat):
    conv = await chat.warm(request.match_info["id"])
    return web.json_response({"ok": True, "status": conv.status})


async def _settings(request, chat):
    body = await _body(request)
    fields = {k: (body[k] or None) for k in ("model", "effort", "mode") if k in body}
    if not fields:
        raise ChatError('Send "model", "effort" and/or "mode".', 400)
    conv = await chat.configure(request.match_info["id"], **fields)
    return web.json_response({"ok": True, "choices": chat.choices(conv)})


async def _accounts(request, chat):
    return web.json_response(await asyncio.to_thread(chat.accounts))


async def _switch_account(request, chat):
    body = await _body(request)
    if isinstance(body.get("spent"), dict):  # a chat the app runs on hyde hit its plan's limit
        switched, note = await chat.switch_spent(body["spent"]) if chat.auto_switch() else (False, None)
        return web.json_response({"ok": True, "switched": switched, "note": note})
    if "auto_switch" in body:
        await asyncio.to_thread(chat.set_auto_switch, bool(body["auto_switch"]))
        if not body.get("name"):
            return web.json_response({"ok": True, **await asyncio.to_thread(chat.accounts)})
    return web.json_response({"ok": True, **await chat.switch_account(str(body.get("name") or ""))})


async def _devices(request, chat):
    return web.json_response(await asyncio.to_thread(chat.devices))


async def _approve(request, chat):
    body = await _body(request)
    answers = body.get("answers") if isinstance(body.get("answers"), dict) else None
    if not await chat.answer(request.match_info["aid"], bool(body.get("allow")) or answers is not None, answers):
        raise ChatError("That request isn't waiting any more.", 404)
    return web.json_response({"ok": True})


async def _stream(request, chat):
    conv = chat.get(request.match_info["id"])
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
    await response.prepare(request)
    queue = asyncio.Queue()
    conv.subscribers.add(queue)
    if conv.session is None:
        chat._start_tail(conv)

    async def write(event, data):
        await response.write(f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode())

    try:
        await write("status", chat.status_of(conv))
        while True:
            try:
                event, data = await asyncio.wait_for(queue.get(), 15)
            except asyncio.TimeoutError:
                await write("ping", {"t": int(time.time())})
                continue
            await write(event, data)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        conv.subscribers.discard(queue)
    return response
