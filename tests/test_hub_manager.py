"""benji/hub/manager.py: /manager in the app's chats, over a fake `claude -p` that calls the
manager server's tools the way Claude Code does (mcp_message control requests)."""

import asyncio
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from benji.hub import chat, manager

# Answers the handshake (logging what it was asked), then each prompt:
#   "spawn"        starts two threads with start_thread, then replies
#   "turn on"      calls manager_mode, then replies
#   "list"         replies with list_threads' text
#   "ask"          (a thread) asks permission for a Bash command first
#   "slow"         streams a little and waits to be interrupted
#   anything else  replies "hi from <BENJI_THREAD or coordinator>: <first words>"
FAKE = textwrap.dedent('''
    import json, os, sys, threading, time
    log = open(os.environ["FAKE_LOG"], "a", buffering=1)
    log.write(json.dumps({"argv": sys.argv[1:], "thread": os.environ.get("BENJI_THREAD")}) + "\\n")
    lock = threading.Lock()
    def out(obj):
        with lock:
            sys.stdout.write(json.dumps(obj) + "\\n"); sys.stdout.flush()
    answers = {}
    interrupted = threading.Event()
    n = [0]
    who = os.environ.get("BENJI_THREAD") or "coordinator"
    def say(text, mid):
        out({"type": "stream_event", "event": {"type": "message_start", "message": {"id": mid, "model": "claude-fake-1"}}})
        out({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
        out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}})
        out({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
        out({"type": "assistant", "message": {"id": mid, "model": "claude-fake-1", "content": [{"type": "text", "text": text}]}, "parent_tool_use_id": None})
    def result(text):
        out({"type": "result", "subtype": "success", "is_error": False, "result": text})
    def wait(rid):
        while rid not in answers:
            time.sleep(0.01)
        return answers.pop(rid)
    def tool(name, args):
        n[0] += 1
        rid = "mcp%d" % n[0]
        out({"type": "assistant", "message": {"id": "msg_tool%d" % n[0], "content": [{"type": "tool_use", "id": "toolu_m%d" % n[0], "name": "mcp__manager__" + name, "input": args}]}, "parent_tool_use_id": None})
        out({"type": "control_request", "request_id": rid, "request": {"subtype": "mcp_message", "server_name": "manager",
             "message": {"jsonrpc": "2.0", "id": n[0], "method": "tools/call", "params": {"name": name, "arguments": args}}}})
        reply = wait(rid)["mcp_response"]
        log.write(json.dumps({"tool": name, "reply": reply}) + "\\n")
        return reply["result"]["content"][0]["text"]
    def turn(text):
        n[0] += 1
        mid = "msg_%s_%d" % (who.replace(":", "_"), n[0])
        if text.startswith("spawn"):
            tool("start_thread", {"title": "First one", "prompt": "say hi one", "model": "haiku", "effort": "low"})
            tool("start_thread", {"title": "Second one", "prompt": "say hi two"})
            say("Two threads running.", mid); result("Two threads running.")
        elif text.startswith("turn on"):
            tool("manager_mode", {"reason": "big job"})
            say("Turning manager mode on.", mid); result("Turning manager mode on.")
        elif text.startswith("list"):
            listed = tool("list_threads", {})
            say(listed, mid); result(listed)
        elif text.startswith("ask"):
            rid = "perm%d" % n[0]
            out({"type": "assistant", "message": {"id": "msg_t" + rid, "content": [{"type": "tool_use", "id": "toolu_" + rid, "name": "Bash", "input": {"command": "rm -rf build"}}]}, "parent_tool_use_id": None})
            out({"type": "control_request", "request_id": rid, "request": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "rm -rf build"}, "tool_use_id": "toolu_" + rid}})
            answer = wait(rid)
            text = "allowed" if answer.get("behavior") == "allow" else "refused"
            say(text, mid); result(text)
        elif text.startswith("slow"):
            out({"type": "stream_event", "event": {"type": "message_start", "message": {"id": mid}}})
            interrupted.wait(10); interrupted.clear()
            out({"type": "result", "subtype": "error_during_execution", "is_error": True})
        else:
            words = "hi from %s: %s" % (who, " ".join(text.split()[:3]))
            say(words, mid); result(words)
    for line in sys.stdin:
        msg = json.loads(line)
        if msg["type"] == "control_request":
            sub = msg["request"]["subtype"]
            log.write(json.dumps({"control": sub, "request": msg["request"], "thread": os.environ.get("BENJI_THREAD")}) + "\\n")
            if sub == "interrupt":
                interrupted.set()
            out({"type": "control_response", "response": {"subtype": "success", "request_id": msg["request_id"],
                 "response": {"commands": [], "models": []} if sub == "initialize" else {}}})
        elif msg["type"] == "control_response":
            answers[msg["response"]["request_id"]] = msg["response"].get("response") or {}
        elif msg["type"] == "user":
            content = msg["message"]["content"]
            text = content if isinstance(content, str) else " ".join(b.get("text", "") for b in content if isinstance(b, dict))
            out({"type": "user", "uuid": msg.get("uuid"), "isReplay": True, "message": msg["message"], "parent_tool_use_id": None})
            threading.Thread(target=turn, args=(text,), daemon=True).start()
''')


async def until(check, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError("timed out waiting")


class ManagerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for d in ("projects/-home-nate", "synced", "sessions"):
            (self.dir / d).mkdir(parents=True)
        fake = self.dir / "fake_claude.py"
        fake.write_text(FAKE)
        self.log = self.dir / "fake.log"
        w = chat.window()
        for patcher in (mock.patch.object(w.sessions, "INDEX", str(self.dir / "index.json")),
                        mock.patch.object(w.sessions, "FINISHED", str(self.dir / "finished.json")),
                        mock.patch.object(chat, "WINDOW_SETTINGS", self.dir / "window.json"),
                        mock.patch.dict(os.environ, {"FAKE_LOG": str(self.log)})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.runner = chat.HydeRunner(command=[sys.executable, str(fake)], permission_mode="auto")
        self.service = self.make_service()
        app = web.Application()
        chat.routes(app, self.service)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def make_service(self):
        return chat.ChatService(projects=self.dir / "projects", synced=self.dir / "synced",
                                live_dir=self.dir / "sessions", store=self.dir / "chat.json",
                                runners={"hyde": self.runner}, publish=mock.Mock(),
                                settings=self.dir / "chat-settings.json",
                                mirrors={"store": self.dir / "mirror", "local_only": self.dir / "local-only.json",
                                         "turns_log": self.dir / "turns.jsonl"},
                                window_extras={"muted": self.dir / "muted", "uploads": self.dir / "uploads",
                                               "log_turns": False},
                                managers={"store": self.dir / "manager.json"})

    async def ok(self, response):
        self.assertLess(response.status, 300, await response.text())
        return await response.json()

    def logged(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    async def new_conversation(self):
        return (await self.ok(await self.client.post("/api/v2/chat/conversations", json={"folder": str(self.dir)})))["id"]

    def conv(self, cid):
        return self.service.get(cid)

    def user_texts(self, cid):
        return [m["text"] for m in self.conv(cid).transcript.snapshot() if m["role"] == "user"]

    # tests

    async def test_off_by_default_with_manager_mode_tool_and_offer_prompt(self):
        cid = await self.new_conversation()
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/messages", json={"text": "hello"}))
        await until(lambda: self.conv(cid).status == "idle" and len(self.conv(cid).transcript.messages) >= 2)
        detail = await self.ok(await self.client.get(f"/api/v2/chat/conversations/{cid}"))
        self.assertEqual(detail["manager"], {"on": False, "threads": []})
        init = next(e for e in self.logged() if e.get("control") == "initialize")
        self.assertIn("manager", init["request"]["sdkMcpServers"])
        argv = next(e["argv"] for e in self.logged() if "argv" in e)
        prompt = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn("Don't turn it on by yourself", prompt)
        listed = await self.service.managers.of(self.conv(cid)).mcp_options({})["on_mcp"](
            "manager", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual([t["name"] for t in listed["result"]["tools"]], ["manager_mode"])

    async def test_threads_run_and_report_to_the_coordinator(self):
        cid = await self.new_conversation()
        state = await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/manager", json={"on": True}))
        self.assertTrue(state["on"])
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/messages", json={"text": "spawn two"}))
        # both threads finish, and the coordinator hears of each in a <thread-update>
        await until(lambda: sum(t.startswith("<thread-update") for t in self.user_texts(cid)) == 2)
        await until(lambda: self.conv(cid).status == "idle")
        threads = (await self.ok(await self.client.get(f"/api/v2/chat/conversations/{cid}/threads")))["threads"]
        self.assertEqual([(t["number"], t["title"], t["status"]) for t in threads],
                         [(1, "First one", "done"), (2, "Second one", "done")])
        self.assertEqual((threads[0]["model"], threads[0]["effort"]), ("haiku", "low"))
        self.assertTrue(threads[0]["reply"].startswith(f"hi from {cid}:1"))
        update = next(t for t in self.user_texts(cid) if 'thread="1"' in t)
        self.assertIn('title="First one" status="done"', update)
        self.assertIn("hi from", update)
        # a thread's own messages
        one = await self.ok(await self.client.get(f"/api/v2/chat/conversations/{cid}/threads/1"))
        self.assertEqual([m["role"] for m in one["messages"]], ["user", "assistant"])
        self.assertEqual(one["messages"][0]["text"], "say hi one")
        # the coordinator ran with the thread tools and its prompt; threads with the worker prompt
        logged = self.logged()
        coordinator = [e for e in logged if "argv" in e and not e["thread"]]
        prompt = coordinator[-1]["argv"][coordinator[-1]["argv"].index("--append-system-prompt") + 1]
        self.assertIn("You are the coordinator", prompt)
        worker = next(e for e in logged if "argv" in e and e["thread"] == f"{cid}:1")
        self.assertIn("--model", worker["argv"])
        self.assertIn("haiku", worker["argv"])
        self.assertIn('("First one")', worker["argv"][worker["argv"].index("--append-system-prompt") + 1])
        # list_threads through the tool
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/messages", json={"text": "list"}))
        await until(lambda: any("1. First one: finished" in m["text"] for m in self.conv(cid).transcript.snapshot()
                                if m["role"] == "assistant"))
        # saved, and listed again after a restart as they ended
        saved = json.loads((self.dir / "manager.json").read_text())[cid]
        self.assertTrue(saved["on"])
        self.assertEqual(len(saved["threads"]), 2)
        again = manager.Managers(self.service, store=self.dir / "manager.json")
        self.assertEqual([t["status"] for t in again.of(self.conv(cid)).state()["threads"]], ["done", "done"])

    async def test_owner_messages_a_thread_without_telling_the_coordinator(self):
        cid = await self.new_conversation()
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/manager", json={"on": True}))
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/messages", json={"text": "spawn"}))
        await until(lambda: sum(t.startswith("<thread-update") for t in self.user_texts(cid)) == 2)
        await until(lambda: self.conv(cid).status == "idle")
        r = await self.client.post(f"/api/v2/chat/conversations/{cid}/threads/2/messages", json={"text": "again please"})
        self.assertEqual(r.status, 202)
        thread = self.service.managers.of(self.conv(cid)).thread(2)
        await until(lambda: thread.status == "done" and "again" in thread.reply)
        await asyncio.sleep(0.2)
        self.assertEqual(sum(t.startswith("<thread-update") for t in self.user_texts(cid)), 2)
        r = await self.client.post(f"/api/v2/chat/conversations/{cid}/threads/9/messages", json={"text": "x"})
        self.assertEqual(r.status, 404)

    async def test_thread_permission_is_the_coordinators_approval(self):
        cid = await self.new_conversation()
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/manager", json={"on": True}))
        c = self.service.managers.of(self.conv(cid))
        await c.start_thread("Cleaner", "ask to clean")
        conv = self.conv(cid)
        await until(lambda: conv.approvals)
        item = next(iter(conv.approvals.values()))["item"]
        self.assertEqual(item["thread"], 1)
        self.assertTrue(item["title"].startswith("Thread 1: "))
        self.assertIn("thread 1 (Cleaner)", item["detail"])
        self.assertEqual(c.state()["threads"][0]["status"], "waiting")
        await self.ok(await self.client.post(f"/api/v2/chat/approvals/{item['id']}", json={"allow": True}))
        await until(lambda: c.thread(1).status == "done")
        self.assertEqual(c.thread(1).reply, "allowed")

    async def test_stop_and_turning_off(self):
        cid = await self.new_conversation()
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/manager", json={"on": True}))
        c = self.service.managers.of(self.conv(cid))
        await c.start_thread("Slowpoke", "slow work")
        await until(lambda: c.thread(1).status == "running" and c.thread(1).session is not None)
        stopped = await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/threads/1/stop", json={}))
        self.assertTrue(stopped["stopped"])
        await until(lambda: c.thread(1).status == "stopped")
        state = await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/manager", json={"on": False}))
        self.assertFalse(state["on"])
        self.assertIn("Project manager mode off", self.conv(cid).transcript.snapshot()[-1]["text"])
        text, failed = await c.call("start_thread", {"title": "x", "prompt": "y"})
        self.assertTrue(failed)

    async def test_benji_turns_it_on_itself_and_carries_on(self):
        cid = await self.new_conversation()
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/messages", json={"text": "turn on please"}))
        c = self.service.managers.of(self.conv(cid))
        await until(lambda: c.on)
        await until(lambda: any(t.startswith("<manager-mode>") for t in self.user_texts(cid)))
        await until(lambda: self.conv(cid).status == "idle")
        notes = [m["text"] for m in self.conv(cid).transcript.snapshot() if "Project manager mode on" in m["text"]]
        self.assertEqual(notes, ["_Project manager mode on: big job._"])
        inits = [e for e in self.logged() if e.get("control") == "initialize" and not e["thread"]]
        self.assertEqual(len(inits), 2)  # started again as the coordinator

    async def test_message_after_toggle_starts_with_task(self):
        cid = await self.new_conversation()
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/manager",
                                             json={"on": True, "text": "spawn now"}))
        await until(lambda: sum(t.startswith("<thread-update") for t in self.user_texts(cid)) == 2)

    async def test_threads_are_not_listed_as_conversations(self):
        cid = await self.new_conversation()
        c = self.service.managers.of(self.conv(cid))
        c.on = True
        await c.start_thread("Hidden", "say hi")
        await until(lambda: c.thread(1).status == "done")
        path = self.dir / "projects" / "-home-nate" / f"{c.thread(1).session_id}.jsonl"
        path.write_text(json.dumps({"type": "user", "uuid": "u1", "timestamp": "2026-12-25T10:00:00Z", "cwd": str(self.dir),
                                    "sessionId": c.thread(1).session_id,
                                    "message": {"role": "user", "content": "say hi"}}) + "\n")
        self.service.listing = (0.0, [])
        ids = [r["id"] for r in self.service.list()]
        self.assertNotIn(c.thread(1).session_id, ids)


if __name__ == "__main__":
    unittest.main()
