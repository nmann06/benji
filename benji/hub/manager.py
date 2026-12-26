"""Manager mode (/manager) for the Benji app's chats: one conversation coordinates, worker
"threads" do the work, each a Claude Code session of its own running at the same time.

The same mode as the Benji window's (~/benji-wrapper/benji_code/manager.py), with the same tools
and messages (benji_code/manager_tools.py), for a chat the hub runs:

* `/manager` in the app (POST .../manager {"on": true}) turns a conversation into a coordinator.
  Its Claude Code starts again (at once if it's idle, else when its turn ends) with an MCP server
  hosted here, "manager", whose tools are start_thread, message_thread, list_threads, read_thread
  and stop_thread. Outside manager mode the same server has one tool, manager_mode, for Benji to
  turn it on when the owner asks for it (its prompt says to offer it in a line, not to just do it).
* A thread runs on the conversation's own device, with its runner (hyde here, quattro over ssh),
  in the same folder. What it streams becomes Messages like a chat's (chat.Transcript), sent on
  the coordinator's stream as `thread_message` events; its state goes out as `threads`.
* When a turn its coordinator asked for ends, the coordinator gets a <thread-update> message, as
  a message in its conversation (the app draws it as one line).
* A thread's permission requests are the coordinator's approvals, saying which thread asked.
* Threads are kept in data/hub/manager.json with their session ids, so after a restart they're
  listed as they ended and a message resumes them.

A chat the app runs on its own device (a mirror, hub/mirror.py) has its threads there
(src-tauri/src/chat/manager.rs): its copy brings their state here, and what's asked of them is
passed on as commands.

Unlike the window there are no manager threads of threads, budgets or /keepitgoin here.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path

from aiohttp import web

from benji.hub import chat as chat_module

STORE = Path.home() / "benji" / "data" / "hub" / "manager.json"
THREAD_LIMIT = 8      # threads working at once in one conversation (the window's default)
THREAD_IDLE = 10 * 60  # seconds a finished thread's Claude Code is kept for a follow-up
REPLY_CHARS = 2000    # of a thread's last reply in its summary (read_thread and GET have it all)
WORDS = {"starting": "starting", "running": "working", "waiting": "needs you", "done": "finished",
         "error": "failed", "stopped": "stopped"}

MANAGER_PROMPT = """# Project manager mode
This chat in the Benji app is in project manager mode (/manager). You are the coordinator: you \
plan the work and hand it to worker Benjis, each a full Claude Code session of its own in this \
folder, on this same computer, with the same tools and permission mode as you. The owner \
watches the workers ("threads") in a panel beside this chat and can open one, message it or \
stop it.

Your tools for it, from the app's "manager" MCP server:
- mcp__manager__start_thread(title, prompt, model?, effort?): start a worker on a task. The \
title is 2 to 6 words for the owner's list. The worker sees nothing of this conversation, so \
the prompt must carry everything it needs: the goal, the files and facts you know of, \
constraints, and what to report back. It returns at once and the worker carries on by itself.
- mcp__manager__message_thread(thread, message, model?, effort?): a follow-up to a worker; it \
waits behind the work in progress. With a model or effort, the worker switches to it first (only \
between its turns).
- mcp__manager__list_threads(): every thread and what it's doing.
- mcp__manager__read_thread(thread): a thread's latest reply in full.
- mcp__manager__stop_thread(thread): interrupt a worker.

How to work:
- Pick each worker's model and effort for its task rather than leaving them all on yours: haiku \
at low effort for lookups, searches and mechanical edits; sonnet at medium for routine code and \
tests; opus at high for hard debugging, design and subtle changes; xhigh or max only when the task \
really needs the deepest reasoning (they're slow and use much more of the owner's plan).
- Split the request into tasks that can run at the same time without getting in each \
other's way: give each worker its own files or area, and start dependent steps only once \
what they depend on is done. Something that takes a few tool calls you can do yourself.
- After starting threads, end your turn with a short note of what's running. Don't poll or \
wait: when a worker finishes its turn, the app sends you a <thread-update> message with its \
final reply. Those messages come from the app, not the owner.
- As updates come in, check the work where it matters (read the changes, run the tests), \
send follow-ups or start new threads as needed, and when it's all done give the owner a \
concise summary of what was done.
- A worker that needs permission asks the owner itself (the approval says which thread); you \
don't need to pass it on."""

AUTO_PROMPT = """# Project manager mode
The Benji app's chat has a project manager mode (/manager): you become a coordinator that hands \
tasks to worker Benjis running at the same time, each a full Claude Code session of its own, \
shown in a threads panel beside the chat. It's off now. Don't turn it on by yourself. When a task \
would go clearly faster in parallel (a big job with several parts that can be done at the same \
time without getting in each other's way), offer it in one line, such as "This splits well; \
shall I run it in manager mode?", and carry on with the task yourself unless the owner says yes. \
Don't offer it for questions, conversation, small changes or work whose steps depend on each \
other. Only when the owner asks for manager mode or parallel threads, or says yes to your offer, \
call mcp__manager__manager_mode before starting the work, then end your turn at once with one \
short line: the app restarts you as the coordinator with the tools for threads, and sends you a \
message to carry on with the task."""

AUTO_CONTINUE = ("<manager-mode>The app has turned project manager mode on, as you asked. You're the "
                 "coordinator now: carry on with the owner's last request, handing the work to threads. "
                 "This message comes from the app, not the owner.</manager-mode>")
OWNER_CONTINUE = ("<manager-mode>The owner turned project manager mode on with /manager. You're the "
                  "coordinator now, with the tools for threads. This message comes from the app.</manager-mode>")


def tools():
    """benji_code/manager_tools.py, the window's (chat.window() puts it on sys.path)."""
    chat_module.window()
    from benji_code import manager_tools
    return manager_tools


def clip(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


class Thread:
    """One worker: its Claude Code session (on the coordinator's device) and what it said."""

    def __init__(self, coordinator, number, title, model=None, effort=None, session_id=None):
        self.coordinator = coordinator
        self.number, self.title, self.model, self.effort = number, title, model, effort
        self.session_id = session_id or str(uuid.uuid4())
        self.status = "starting"   # starting, running, done, error, stopped
        self.activity = ""         # what it's doing now: "Thinking", "Bash npm test"
        self.reply = ""            # the final reply of its last turn
        self.started = time.time()
        self.ended = None
        self.ran = False           # its device has its transcript: resume it next time
        self.session = None
        self.opening = None
        self.transcript = None
        self.waiting = set()       # message ids sent that it hasn't taken in yet
        self.for_coordinator = False  # the coordinator asked for this turn: it hears how it ended
        self.interrupting = False
        self.idle_handle = None
        self.closing = False

    @property
    def conv(self):
        return self.coordinator.conv

    @property
    def busy(self):
        return self.status in ("starting", "running")

    def setup(self):
        return "/".join(x for x in (self.model, self.effort) if x)

    def look(self):
        """Its status for the app: one with a permission request waiting is "waiting"."""
        if self.busy and any(a.get("thread") == self.number for a in self.coordinator.approvals()):
            return "waiting"
        return self.status

    def summary(self):
        return {"number": self.number, "title": self.title, "status": self.look(), "step": self.activity,
                "model": self.model, "effort": self.effort, "started": int(self.started),
                "ended": int(self.ended) if self.ended else None, "reply": clip(self.reply, REPLY_CHARS),
                "session": self.session_id}

    def saved_state(self):
        return {"number": self.number, "title": self.title, "model": self.model, "effort": self.effort,
                "session": self.session_id, "status": self.status, "reply": self.reply, "ran": self.ran,
                "started": self.started, "ended": self.ended}

    def describe(self):
        """Its line in list_threads."""
        since = int((self.ended or time.time()) - self.started)
        took = f"{since // 60}m {since % 60}s" if since >= 60 else f"{since}s"
        line = f"{self.number}. {self.title}: {WORDS.get(self.look(), self.status)} ({took})"
        if self.status == "running" and self.activity:
            line += f", {self.activity}"
        return line + (f" [{self.setup()}]" if self.setup() else "")

    def load(self):
        """Its messages, read from its saved file the first time (a thread from before a restart)."""
        if self.transcript is None:
            self.transcript = chat_module.Transcript(self.conv.folder)
            path, _ = self.coordinator.service.find_file(self.session_id)
            if path:
                try:
                    with open(path, "rb") as f:
                        self.transcript.read(f)
                except OSError:
                    pass
            self.transcript.take_changed()
        return self.transcript

    # its Claude Code

    async def ensure_session(self):
        if self.session is not None and self.session.running:
            return self.session
        if self.opening is None:
            self.opening = asyncio.ensure_future(self._open())
        try:
            return await asyncio.shield(self.opening)
        finally:
            if self.opening is not None and self.opening.done():
                self.opening = None

    async def _open(self):
        service, conv = self.coordinator.service, self.conv
        runner = service.runners.get(conv.device)
        if runner is None:
            raise chat_module.ChatError(f"Threads can't run on {conv.device} from hyde.", 409)
        chosen = service.settings.get(conv.id, {})
        prompt = tools().WORKER_PROMPT.format(title=self.title)
        self.session = await runner.open(
            self.session_id, conv.folder, self.ran, self.on_event,
            lambda rid, req: self.coordinator.on_permission(self, rid, req),
            model=self.model or chosen.get("model"), effort=self.effort or chosen.get("effort"),
            extras={"prompt": prompt, "env": {"BENJI_THREAD": f"{conv.id}:{self.number}"}})
        if not self.ran:
            self.ran = True
            self.coordinator.save()
        return self.session

    async def send(self, text, from_coordinator=False):
        """A message for it: from its coordinator (which then hears how the turn ended) or the owner."""
        self.load()
        self._cancel_idle()
        mid = str(uuid.uuid4())
        self.waiting.add(mid)
        self.transcript.put(mid, "user", text, time.time())
        if not self.busy or self.status == "starting":
            self.status, self.interrupting, self.ended = "running", False, None
            self.started = time.time()
            self.for_coordinator = from_coordinator
        else:
            self.for_coordinator = self.for_coordinator or from_coordinator
        self.changed(messages=True)
        try:
            session = await self.ensure_session()
            await session.send(text, mid)
        except Exception as e:  # noqa: BLE001: said in the thread, and to whoever sent it
            self.waiting.discard(mid)
            await self.fail(str(e) if isinstance(e, chat_module.ChatError) else f"Couldn't start Claude Code: {e}")
            raise

    async def stop(self):
        if not self.busy or self.session is None or not self.session.running:
            return False
        self.interrupting = True
        for aid, a in list(self.conv.approvals.items()):
            if a["item"].get("thread") == self.number:
                await self.coordinator.service._answer(self.conv, aid, False, interrupt=True)
        try:
            await self.session.interrupt()
        except Exception:  # noqa: BLE001
            await self.close()
            self.status, self.ended = "stopped", time.time()
            self.changed()
        return True

    async def close(self):
        self._cancel_idle()
        session, self.session = self.session, None
        if session is not None:
            try:
                await session.close()
            except Exception:  # noqa: BLE001
                pass

    async def fail(self, text):
        self.status, self.ended, self.activity = "error", time.time(), ""
        self.reply = text
        self.transcript.put(str(uuid.uuid4()), "assistant", f"_{text}_", time.time())
        self.changed(messages=True)
        self.coordinator.save()
        if self.for_coordinator:
            self.for_coordinator = False
            self.coordinator.report(self)

    def _schedule_idle(self):
        self._cancel_idle()
        self.idle_handle = asyncio.get_running_loop().call_later(
            self.coordinator.managers.thread_idle, lambda: asyncio.ensure_future(self._idle()))

    def _cancel_idle(self):
        if self.idle_handle is not None:
            self.idle_handle.cancel()
            self.idle_handle = None

    async def _idle(self):
        if not self.busy:
            await self.close()

    async def on_event(self, msg):
        """What its Claude Code streams."""
        kind = msg.get("type")
        t = self.load()
        if kind == "_exit":
            exited, self.session = self.session, None
            if exited is not None and self.busy and not self.closing:
                tail = " ".join((msg.get("stderr") or "").strip().splitlines()[-3:])
                await self.fail("Claude Code stopped partway." + (f" {tail}" if tail else ""))
            return
        if kind == "control_cancel_request":
            rid = msg.get("request_id")
            for aid, a in list(self.conv.approvals.items()):
                if a.get("session") is self.session and a["request_id"] == rid:
                    self.coordinator.service._remove_approval(self.conv, aid)
            self.coordinator.service.push_status(self.conv)
            return
        if kind == "user" and msg.get("uuid") in self.waiting and not msg.get("parent_tool_use_id"):
            self.waiting.discard(msg.get("uuid"))  # taken in; it's in the transcript already
            return
        if kind == "result":
            await self.on_result(msg)
            return
        if kind == "stream_event" and not msg.get("parent_tool_use_id"):
            event = msg.get("event") or {}
            if event.get("type") == "content_block_start":
                block = (event.get("content_block") or {}).get("type")
                step = {"thinking": "Thinking", "redacted_thinking": "Thinking", "text": "Responding"}.get(block)
                if step and step != self.activity:
                    self.activity = step
                    self.changed()
        if kind == "assistant" and not msg.get("parent_tool_use_id"):
            for block in (msg.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") in ("tool_use", "server_tool_use", "mcp_tool_use"):
                    self.activity = clip(chat_module.tool_summary(block.get("name") or "?", block.get("input") or {},
                                                                  self.conv.folder), 80)
                    self.changed()
        t.event(msg)
        self.flush()

    async def on_result(self, msg):
        if self.waiting:  # a follow-up comes next, as a turn of its own
            return
        self.ended, self.activity = time.time(), ""
        self.reply = msg.get("result") if isinstance(msg.get("result"), str) else ""
        if self.interrupting:
            self.status = "stopped"
        elif msg.get("is_error"):
            self.status = "error"
            errors = [e for e in (msg.get("errors") or []) if isinstance(e, str)]
            self.reply = self.reply or "; ".join(errors) or str(msg.get("subtype") or "error").replace("_", " ")
        else:
            self.status = "done"
        self.interrupting = False
        self.flush()
        self.changed()
        self.coordinator.save()
        self._schedule_idle()
        if self.for_coordinator:
            self.for_coordinator = False
            self.coordinator.report(self)

    # telling the app

    def flush(self):
        service = self.coordinator.service
        for m in self.transcript.take_changed() if self.transcript else []:
            service._send(self.conv, "thread_message", {"thread": self.number, "message": dict(m)})

    def changed(self, messages=False):
        if messages:
            self.flush()
        self.coordinator.changed()


class Coordinator:
    """A conversation's manager mode: on or off, and its threads."""

    def __init__(self, managers, conv, saved=None):
        self.managers, self.service, self.conv = managers, managers.service, conv
        saved = saved or {}
        self.on = bool(saved.get("on"))
        self.threads = []
        self.auto_reason = None       # Benji asked for manager mode this turn: why
        self.continue_with = None     # sent once its Claude Code is up again as the coordinator
        self.pushing = None
        for state in saved.get("threads") or []:
            try:
                thread = Thread(self, int(state["number"]), str(state.get("title") or "Thread"),
                                state.get("model") or None, state.get("effort") or None, str(state["session"]))
            except (KeyError, TypeError, ValueError):
                continue
            thread.status = state.get("status") if state.get("status") in ("done", "error", "stopped") else "stopped"
            thread.reply, thread.ran = str(state.get("reply") or ""), bool(state.get("ran"))
            thread.started = float(state.get("started") or time.time())
            thread.ended = float(state.get("ended") or thread.started)
            self.threads.append(thread)

    def thread(self, number):
        try:
            number = int(number)
        except (TypeError, ValueError):
            return None
        return next((t for t in self.threads if t.number == number), None)

    def approvals(self):
        return [a["item"] for a in self.conv.approvals.values()]

    def state(self):
        return {"on": self.on, "threads": [t.summary() for t in self.threads]}

    def save(self):
        self.managers.save()

    def changed(self):
        """Its threads' state for whoever is watching, at most every 100 ms."""
        if self.pushing is None:
            def go():
                self.pushing = None
                self.service._send(self.conv, "threads", {"id": self.conv.id, **self.state()})
            self.pushing = asyncio.get_running_loop().call_later(0.1, go)

    # the tools

    def mcp_options(self, extras):
        """The runner's extras for the coordinator's Claude Code, with the manager server added."""
        t = tools()
        extras = dict(extras or {})
        inner = extras.get("on_mcp")

        async def on_mcp(server, message):
            if server == t.SERVER:
                listed = (lambda: t.without_manager_flag(t.TOOLS)) if self.on else (lambda: t.AUTO_TOOLS)
                return await t.serve(t.SERVER, server, message, listed, self.call)
            if inner is not None:
                return await inner(server, message)
            return {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32601, "message": f"No server {server}"}}

        extras["sdk_mcp_servers"] = list(extras.get("sdk_mcp_servers") or ()) + [t.SERVER]
        extras["on_mcp"] = on_mcp
        prompt = MANAGER_PROMPT if self.on else AUTO_PROMPT
        extras["prompt"] = (extras["prompt"] + "\n\n" + prompt) if extras.get("prompt") else prompt
        return extras

    async def call(self, name, args):
        """(text, failed) for one of the manager server's tools."""
        t = tools()
        if name == "manager_mode":
            if self.on:
                return "Project manager mode is already on.", True
            self.auto_reason = clip(" ".join(str(args.get("reason") or "").split()), 120)
            return ("Project manager mode turns on when this turn ends. End your turn now with one short line to "
                    "the owner; the app then restarts you as the coordinator and sends you a message to carry on "
                    "with the task."), False
        if not self.on:
            return f"No tool {name}: project manager mode is off.", True
        if name == "start_thread":
            problem = t.check_setup(args)
            if problem:
                return problem, True
            return await self.start_thread(" ".join(str(args.get("title") or "").split()), str(args.get("prompt") or ""),
                                           args.get("model") or None, args.get("effort") or None)
        if name == "list_threads":
            return "\n".join(th.describe() for th in self.threads) or "No threads yet.", False
        thread = self.thread(args.get("thread"))
        if thread is None:
            return f"There's no thread {args.get('thread')}; list_threads shows them.", True
        if name == "read_thread":
            return f"{thread.describe()}\n\nIts latest reply:\n{thread.reply or '(it has not replied yet)'}", False
        if name == "message_thread":
            if not str(args.get("message") or "").strip():
                return "The message is empty.", True
            problem = t.check_setup(args)
            if problem:
                return problem, True
            switched = await self.switch(thread, args.get("model") or None, args.get("effort") or None)
            if switched.startswith("Thread"):
                return switched, True
            try:
                await thread.send(str(args["message"]), from_coordinator=True)
            except Exception as e:  # noqa: BLE001
                return f"{switched}Couldn't message thread {thread.number}: {e}", True
            return f"{switched}Sent to thread {thread.number}. A <thread-update> comes when it finishes.", False
        if name == "stop_thread":
            if await thread.stop():
                return f"Stopping thread {thread.number}.", False
            return f"Thread {thread.number} isn't working on anything.", False
        return f"No tool {name}", True

    async def switch(self, thread, model, effort):
        """A new model or effort for a thread, which it takes when its Claude Code starts again."""
        if not model and not effort:
            return ""
        if thread.busy:
            return f"Thread {thread.number} is working; switch it once it has finished its turn."
        thread.model, thread.effort = model or thread.model, effort or thread.effort
        await thread.close()
        self.save()
        return f"Thread {thread.number} is on {thread.setup()} now. "

    async def start_thread(self, title, prompt, model=None, effort=None):
        if not title or not prompt.strip():
            return "A thread needs a title and a prompt.", True
        working = [t for t in self.threads if t.busy]
        if len(working) >= self.managers.thread_limit:
            return (f"{len(working)} threads are working already, the most at once; wait for a <thread-update> "
                    "before starting another."), True
        number = max((t.number for t in self.threads), default=0) + 1
        thread = Thread(self, number, clip(title, 60), model, effort)
        thread.transcript = chat_module.Transcript(self.conv.folder)
        self.threads.append(thread)
        self.save()
        self.changed()
        asyncio.ensure_future(self._first(thread, prompt))
        on = f", on {thread.setup()}" if thread.setup() else ""
        return f"Started thread {number} ({thread.title}{on}). A <thread-update> comes when it finishes its turn.", False

    async def _first(self, thread, prompt):
        try:
            await thread.send(prompt, from_coordinator=True)
        except Exception:  # noqa: BLE001: thread.fail has said why
            pass

    # thread news for the coordinator

    def report(self, thread):
        """Tell the coordinator how a turn it asked for ended."""
        if not self.on or thread.closing:
            return
        t = tools()
        text = t.update_text(thread.number, thread.title, thread.status, WORDS.get(thread.status, thread.status),
                             thread.reply or "(no reply)")
        asyncio.ensure_future(self.send_update(text))

    async def send_update(self, text):
        try:
            await self.service.send(self.conv.id, text)
        except Exception as e:  # noqa: BLE001: said in the conversation
            self.conv.error = f"A thread update couldn't be sent: {e}"
            self.service.push_status(self.conv)

    # permission requests from threads: approvals of the coordinator's

    def on_permission(self, thread, request_id, request):
        service, conv = self.service, self.conv
        before = set(conv.approvals)
        service.on_permission(conv, request_id, request, thread.session)
        for aid in set(conv.approvals) - before:
            a = conv.approvals[aid]
            a["session"] = thread.session
            a["item"]["thread"] = thread.number
            asked = f"Asked by “{conv.title}” on {conv.device}."
            rest = a["item"]["detail"].removeprefix(asked).strip()
            a["item"]["detail"] = f"Asked by thread {thread.number} ({thread.title}) of “{conv.title}” on {conv.device}. {rest}".strip()
            a["item"]["title"] = f"Thread {thread.number}: {a['item']['title']}"
        if set(conv.approvals) == before:  # answered at once (a question, or the window's own tools)
            return
        service.push_status(conv)
        self.changed()

    # turning it on and off

    async def set(self, on, reason=None):
        """Manager mode on or off. Claude Code takes the tools when it starts: an idle one is closed
        now and the next message starts it again; mid-turn, that happens when the turn ends."""
        on = bool(on)
        if on == self.on:
            return False
        self.on = on
        if not on:
            for thread in self.threads:
                thread.closing = True
                await thread.stop()
                await thread.close()
                thread.closing = False
        self.save()
        conv = self.conv
        if conv.session is not None and conv.session.running:
            if conv.busy:
                conv.restart_after = True
            else:
                await self.service._close(conv)
        note = (f"Project manager mode on" + (f": {reason}" if reason else "") + "." if on
                else "Project manager mode off; its threads are stopped.")
        conv.transcript.put(str(uuid.uuid4()), "assistant", f"_{note}_", time.time())
        self.service.flush(conv, now=True)
        self.service.push_status(conv)
        self.changed()
        return True

    async def turn_ended(self):
        """The coordinator's turn ended: if Benji asked for manager mode, turn it on and carry on."""
        if self.auto_reason is None:
            return
        reason, self.auto_reason = self.auto_reason, None
        if self.on:
            return
        await self.set(True, reason)
        await asyncio.sleep(0)  # let the restart (restart_after) close the old process first
        if self.conv.session is not None and self.conv.session.running:
            await self.service._close(self.conv)
        try:
            await self.service.send(self.conv.id, AUTO_CONTINUE)
        except Exception as e:  # noqa: BLE001
            self.conv.error = f"Manager mode is on, but Benji couldn't carry on: {e}"
            self.service.push_status(self.conv)

    async def close(self):
        for thread in self.threads:
            thread.closing = True
            await thread.close()


class Managers:
    """Every conversation's Coordinator, kept in STORE."""

    def __init__(self, service, *, store=None, thread_limit=THREAD_LIMIT, thread_idle=THREAD_IDLE):
        self.service = service
        self.path = Path(store or STORE)
        self.thread_limit, self.thread_idle = thread_limit, thread_idle
        self.coordinators = {}
        try:
            self.saved = json.loads(self.path.read_text())
            if not isinstance(self.saved, dict):
                self.saved = {}
        except (OSError, ValueError):
            self.saved = {}

    def of(self, conv):
        """conv's Coordinator (a hub conversation's; a mirror's threads are its app's)."""
        c = self.coordinators.get(conv.id)
        if c is None or c.conv is not conv:
            c = Coordinator(self, conv, self.saved.get(conv.id))
            old = self.coordinators.get(conv.id)
            if old is not None:  # the Conversation was made again: same threads
                c.threads, c.on = old.threads, old.on
                for t in c.threads:
                    t.coordinator = c
            self.coordinators[conv.id] = c
        return c

    def save(self):
        for cid, c in self.coordinators.items():
            if c.on or c.threads:
                self.saved[cid] = {"on": c.on, "threads": [t.saved_state() for t in c.threads]}
            else:
                self.saved.pop(cid, None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(self.saved, indent=1))
        os.replace(tmp, self.path)

    def thread_ids(self):
        """Session ids of every thread, which aren't conversations of their own in the list."""
        ids = {t.session_id for c in self.coordinators.values() for t in c.threads}
        for saved in self.saved.values():
            ids.update(str(t.get("session")) for t in saved.get("threads") or [] if isinstance(t, dict))
        for meta in self.service.mirrors.meta.values():  # an app's threads, from its copy
            state = meta.get("manager") if isinstance(meta.get("manager"), dict) else {}
            ids.update(str(t.get("session")) for t in state.get("threads") or [] if isinstance(t, dict))
        return ids

    # for chat.py

    def runner_options(self, conv, extras):
        return self.of(conv).mcp_options(extras)

    def state(self, conv):
        if conv.mirror is not None:
            return conv.mirror.get("manager") or {"on": False, "threads": []}
        if conv.id not in self.coordinators and conv.id not in self.saved:
            return {"on": False, "threads": []}
        return self.of(conv).state()

    def turn_ended(self, conv):
        c = self.coordinators.get(conv.id)
        if c is not None and c.auto_reason is not None:
            asyncio.ensure_future(c.turn_ended())

    async def close_all(self):
        self.save()
        for c in list(self.coordinators.values()):
            await c.close()

    # what the app asks

    async def set_on(self, cid, on, task=None):
        conv = self.service.get(cid)
        if conv.mirror is not None:
            await self.service.mirrors.command(conv, "manager", on=bool(on), **({"text": task} if task else {}))
            return self.state(conv)
        self.service._check_runnable(conv)
        c = self.of(conv)
        await c.set(on)
        if task:
            await self.service.send(cid, task)
        return c.state()

    def thread_detail(self, cid, number):
        conv = self.service.get(cid)
        if conv.mirror is not None:
            found = next((t for t in self.state(conv).get("threads") or [] if t.get("number") == number), None)
            if found is None:
                raise chat_module.ChatError(f"There's no thread {number} in that conversation.", 404)
            reply = [{"id": f"thread-{number}-reply", "role": "assistant", "text": found.get("reply") or "",
                      "t": found.get("ended") or found.get("started") or 0}] if found.get("reply") else []
            return {**found, "partial": True, "messages": reply}
        thread = self.of(conv).thread(number)
        if thread is None:
            raise chat_module.ChatError(f"There's no thread {number} in that conversation.", 404)
        return {**thread.summary(), "reply": thread.reply, "messages": thread.load().snapshot()}

    async def thread_send(self, cid, number, text):
        text = (text or "").strip()
        if not text:
            raise chat_module.ChatError("There's nothing to send.", 400)
        conv = self.service.get(cid)
        if conv.mirror is not None:
            await self.service.mirrors.command(conv, "thread_send", thread=number, text=text)
            return
        thread = self.of(conv).thread(number)
        if thread is None:
            raise chat_module.ChatError(f"There's no thread {number} in that conversation.", 404)
        await thread.send(text)

    async def thread_stop(self, cid, number):
        conv = self.service.get(cid)
        if conv.mirror is not None:
            await self.service.mirrors.command(conv, "thread_stop", thread=number)
            return True
        thread = self.of(conv).thread(number)
        if thread is None:
            raise chat_module.ChatError(f"There's no thread {number} in that conversation.", 404)
        return await thread.stop()


# HTTP -------------------------------------------------------------------------------------------

def routes(app, handler):
    app.router.add_post("/api/v2/chat/conversations/{id}/manager", handler(_manager))
    app.router.add_get("/api/v2/chat/conversations/{id}/threads", handler(_threads))
    app.router.add_get("/api/v2/chat/conversations/{id}/threads/{n}", handler(_thread))
    app.router.add_post("/api/v2/chat/conversations/{id}/threads/{n}/messages", handler(_thread_send))
    app.router.add_post("/api/v2/chat/conversations/{id}/threads/{n}/stop", handler(_thread_stop))


def _number(request):
    try:
        return int(request.match_info["n"])
    except ValueError:
        raise chat_module.ChatError("A thread is a number.", 400) from None


async def _manager(request, chat):
    body = await chat_module._body(request)
    if "on" not in body:
        raise chat_module.ChatError('Send "on": true or false.', 400)
    state = await chat.managers.set_on(request.match_info["id"], body["on"], str(body.get("text") or "").strip() or None)
    return web.json_response({"ok": True, **state})


async def _threads(request, chat):
    return web.json_response(chat.managers.state(chat.get(request.match_info["id"])))


async def _thread(request, chat):
    return web.json_response(chat.managers.thread_detail(request.match_info["id"], _number(request)))


async def _thread_send(request, chat):
    body = await chat_module._body(request)
    await chat.managers.thread_send(request.match_info["id"], _number(request), body.get("text"))
    return web.json_response({"ok": True}, status=202)


async def _thread_stop(request, chat):
    stopped = await chat.managers.thread_stop(request.match_info["id"], _number(request))
    return web.json_response({"ok": True, "stopped": stopped})
