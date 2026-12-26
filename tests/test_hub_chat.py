"""benji/hub/chat.py: conversations as Claude Code sessions, over a fake `claude -p`."""

import asyncio
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from benji.hub import chat

# A stand-in for `claude -p --input-format stream-json --output-format stream-json`: answers the
# handshake, then each prompt with streamed text. "ask ..." asks permission for a Bash command
# first, "question" asks an AskUserQuestion, "slow" streams a little and waits to be interrupted.
# Every line it gets, and its argv, go to $FAKE_LOG.
FAKE = textwrap.dedent('''
    import json, os, sys, threading, time
    log = open(os.environ["FAKE_LOG"], "a", buffering=1)
    log.write(json.dumps({"argv": sys.argv[1:]}) + "\\n")
    lock = threading.Lock()
    def out(obj):
        with lock:
            sys.stdout.write(json.dumps(obj) + "\\n"); sys.stdout.flush()
    answers = {}
    interrupted = threading.Event()
    n = [0]
    def stream_text(text, mid):
        out({"type": "stream_event", "event": {"type": "message_start", "message": {"id": mid, "model": "claude-fake-1"}}})
        out({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
        for word in text.split(" "):
            out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": word + " "}}})
            time.sleep(0.06)
        out({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
        out({"type": "assistant", "message": {"id": mid, "model": "claude-fake-1", "content": [{"type": "text", "text": text}],
             "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 7}}, "parent_tool_use_id": None})
    def result():
        out({"type": "result", "subtype": "success", "is_error": False, "result": "ok"})
    def ask(tool, tool_input, rid, tool_id):
        out({"type": "assistant", "message": {"id": "msg_t" + rid, "content": [{"type": "tool_use", "id": tool_id, "name": tool, "input": tool_input}]}, "parent_tool_use_id": None})
        out({"type": "control_request", "request_id": rid, "request": {"subtype": "can_use_tool", "tool_name": tool, "input": tool_input, "tool_use_id": tool_id}})
        while rid not in answers:
            time.sleep(0.01)
        return answers[rid]
    def turn(text):
        n[0] += 1
        mid = "msg_%d" % n[0]
        if text.startswith("ask"):
            answer = ask("Bash", {"command": "rm -rf build", "description": "Clean the build"}, "perm%d" % n[0], "toolu_%d" % n[0])
            allowed = answer.get("behavior") == "allow"
            out({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_%d" % n[0],
                 "content": "removed" if allowed else answer.get("message", ""), "is_error": not allowed}]}, "parent_tool_use_id": None})
            stream_text("Done, sir." if allowed else "Understood, I left it.", mid)
        elif text.startswith("question"):
            answer = ask("AskUserQuestion", {"questions": [{"question": "Which?"}]}, "q%d" % n[0], "toolu_q%d" % n[0])
            stream_text("Asked in text: " + answer.get("behavior", "?"), mid)
        elif text.startswith("slow"):
            out({"type": "stream_event", "event": {"type": "message_start", "message": {"id": mid}}})
            out({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
            out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Working on"}}})
            interrupted.wait(10)
            interrupted.clear()
            out({"type": "result", "subtype": "error_during_execution", "is_error": True})
            return
        else:
            stream_text("Hello there, sir.", mid)
        result()
    for line in sys.stdin:
        msg = json.loads(line)
        log.write(line)
        if msg["type"] == "control_request":
            sub = msg["request"]["subtype"]
            if sub == "interrupt":
                interrupted.set()
            out({"type": "control_response", "response": {"subtype": "success", "request_id": msg["request_id"],
                 "response": {"commands": [], "models": []} if sub == "initialize" else {}}})
        elif msg["type"] == "control_response":
            answers[msg["response"]["request_id"]] = msg["response"]["response"]
        elif msg["type"] == "user":
            out({"type": "user", "uuid": msg.get("uuid"), "isReplay": True, "message": msg["message"], "parent_tool_use_id": None})
            threading.Thread(target=turn, args=(msg["message"]["content"],), daemon=True).start()
''')


def record(kind, **fields):
    return json.dumps({"type": kind, **fields}) + "\n"


class ChatTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.projects = self.dir / "projects"
        self.synced = self.dir / "synced"
        self.live = self.dir / "sessions"
        for d in (self.projects / "-home-nate", self.synced / "nates-laptop", self.live):
            d.mkdir(parents=True)
        fake = self.dir / "fake_claude.py"
        fake.write_text(FAKE)
        self.log = self.dir / "fake.log"
        w = chat.window()
        for patcher in (mock.patch.object(w.sessions, "INDEX", str(self.dir / "index.json")),
                        mock.patch.object(w.sessions, "MANAGERS", str(self.dir / "managers")),
                        mock.patch.object(w.sessions, "OLD_MANAGERS", str(self.dir / "old-managers")),
                        mock.patch.object(w.sessions, "FINISHED", str(self.dir / "finished.json")),
                        mock.patch.object(w.sessions, "OLD_FINISHED", str(self.dir / "old-finished.json")),
                        mock.patch.object(chat, "WINDOW_SETTINGS", self.dir / "window.json"),
                        mock.patch.dict(os.environ, {"FAKE_LOG": str(self.log)})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.published = mock.Mock()
        self.runner = chat.HydeRunner(command=[sys.executable, str(fake)], permission_mode="auto")
        self.service = chat.ChatService(projects=self.projects, synced=self.synced, live_dir=self.live,
                                        store=self.dir / "chat.json", runners={"hyde": self.runner},
                                        publish=self.published, settings=self.dir / "chat-settings.json",
                                        mirrors={"store": self.dir / "mirror",
                                                 "local_only": self.dir / "local-only.json",
                                                 "turns_log": self.dir / "turns.jsonl"})
        app = web.Application()
        chat.routes(app, self.service)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    # helpers

    async def ok(self, response, status=None):
        self.assertLess(response.status, 300, await response.text())
        if status:
            self.assertEqual(response.status, status)
        return await response.json()

    async def failed(self, response, status):
        self.assertEqual(response.status, status, await response.text())
        body = await response.json()
        self.assertTrue(body["error"])
        return body["error"]

    async def new(self, folder=None):
        return await self.ok(await self.client.post("/api/v2/chat/conversations",
                                                    json={"folder": folder or str(self.dir)}), 201)

    async def listen(self, cid):
        """Starts reading the conversation's SSE stream; returns (events list, task)."""
        events = []
        response = await self.client.get(f"/api/v2/chat/conversations/{cid}/stream")
        self.assertEqual(response.headers["Content-Type"], "text/event-stream")

        async def read():
            event = None
            async for raw in response.content:
                line = raw.decode().rstrip("\n")
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    events.append((event, json.loads(line[6:])))
        task = asyncio.create_task(read())
        self.addAsyncCleanup(self._stop_reading, task, response)
        await self.until(lambda: events)
        return events, task

    async def _stop_reading(self, task, response):
        task.cancel()
        response.close()
        await asyncio.gather(task, return_exceptions=True)

    async def until(self, check, timeout=10):
        async with asyncio.timeout(timeout):
            while not check():
                await asyncio.sleep(0.01)

    def statuses(self, events):
        return [d["status"] for e, d in events if e == "status"]

    def latest(self, events):
        """Each message's newest copy, by v, in first-seen order."""
        out = {}
        for e, d in events:
            if e == "message" and (d["id"] not in out or d["v"] >= out[d["id"]]["v"]):
                out[d["id"]] = d
        return list(out.values())

    def sent(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    # listing and reading

    def save(self, folder, cid, lines):
        path = folder / f"{cid}.jsonl"
        path.write_text("".join(lines))
        return path

    def window_conversation(self, folder, cid, prompt="fix the alarm"):
        return self.save(folder, cid, [
            record("user", uuid="u1", timestamp="2026-12-22T20:41:00Z", cwd="/home/nate",
                   message={"role": "user", "content": f"<benji-elsewhere>voice: hi</benji-elsewhere>\n{prompt}"}),
            record("assistant", uuid="a1", timestamp="2026-12-22T20:41:05Z",
                   message={"id": "msg_a", "model": "claude-opus-5-5", "content": [
                       {"type": "text", "text": "Looking."},
                       {"type": "tool_use", "id": "toolu_a", "name": "Bash", "input": {"command": "pytest -q"}}],
                       "usage": {"input_tokens": 5, "cache_read_input_tokens": 1000, "output_tokens": 20}}),
            record("user", uuid="r1", timestamp="2026-12-22T20:41:09Z", message={"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_a", "content": "3 passed"}]}),
            record("assistant", uuid="a2", timestamp="2026-12-22T20:41:10Z",
                   message={"id": "msg_b", "model": "claude-opus-5-5", "content": [
                       {"type": "tool_use", "id": "toolu_b", "name": "Edit",
                        "input": {"file_path": "/home/nate/benji/benji/alarms.py", "old_string": "a", "new_string": "b"}},
                       {"type": "text", "text": "**Fixed**, sir."}]}),
        ])

    async def test_lists_window_conversations_and_laptop_copies_newest_first(self):
        hyde = self.window_conversation(self.projects / "-home-nate", "aaaa-1111")
        laptop = self.window_conversation(self.synced / "nates-laptop", "bbbb-2222", "tidy the resume")
        self.save(self.projects / "-home-nate", "empty", [record("summary", summary="x")])
        os.utime(hyde, (1797990000, 1797990000))
        os.utime(laptop, (1797995000, 1797995000))
        rows = await self.ok(await self.client.get("/api/v2/chat/conversations"))
        self.assertEqual([r["id"] for r in rows], ["bbbb-2222", "aaaa-1111"])
        self.assertEqual(rows[0]["device"], "laptop")
        self.assertEqual(rows[1], {"id": "aaaa-1111", "title": "fix the alarm", "device": "hyde",
                                   "folder": "/home/nate", "updated": 1797990000, "status": "idle"})

    async def test_reads_a_saved_conversation_as_messages(self):
        self.window_conversation(self.projects / "-home-nate", "aaaa-1111")
        got = await self.ok(await self.client.get("/api/v2/chat/conversations/aaaa-1111"))
        self.assertEqual(got["title"], "fix the alarm")
        roles = [(m["role"], m["id"]) for m in got["messages"]]
        self.assertEqual(roles, [("user", "u1"), ("assistant", "msg_a:0"), ("tool", "toolu_a"),
                                 ("tool", "toolu_b"), ("assistant", "msg_b:0")])
        user, _, bash, edit, last = got["messages"]
        self.assertEqual(user["text"], "fix the alarm")  # the note of what was said elsewhere is left out
        self.assertEqual(bash["tool"]["summary"], "Bash pytest -q")
        self.assertEqual(bash["tool"]["status"], "done")
        self.assertEqual(bash["text"], "3 passed")
        self.assertEqual(edit["tool"]["status"], "running")  # no result saved
        self.assertEqual(last["text"], "**Fixed**, sir.")
        self.assertEqual(got["files"], ["/home/nate/benji/benji/alarms.py"])
        self.assertEqual(got["tokens"], {"context": 1005, "out": 20})
        self.assertEqual(got["model"], "claude-opus-5-5")
        self.assertEqual(got["mode"], "auto")

    async def test_unknown_conversation_is_a_json_404(self):
        await self.failed(await self.client.get("/api/v2/chat/conversations/nope"), 404)

    # turns

    async def test_new_conversation_streams_a_turn_and_keeps_the_process(self):
        conv = await self.new()
        self.assertEqual(conv["title"], "New conversation")
        self.assertIn(conv["id"], [r["id"] for r in await self.ok(await self.client.get("/api/v2/chat/conversations"))])
        events, _ = await self.listen(conv["id"])
        sent = await self.ok(await self.client.post(f"/api/v2/chat/conversations/{conv['id']}/messages",
                                                    json={"text": "say hi in three words"}), 202)
        await self.until(lambda: self.statuses(events)[-1:] == ["idle"] and len(self.statuses(events)) > 2)
        first = next(d for e, d in events if e == "message")
        self.assertEqual((first["id"], first["role"], first["text"]), (sent["id"], "user", "say hi in three words"))
        texts = [d["text"] for e, d in events if e == "message" and d["role"] == "assistant"]
        self.assertGreater(len(texts), 1)  # streamed in pieces
        self.assertEqual(texts[-1], "Hello there, sir.")
        self.assertEqual([m["role"] for m in self.latest(events)], ["user", "assistant"])
        self.assertIn("running", self.statuses(events))
        argv = self.sent()[0]["argv"]
        self.assertIn("--session-id", argv)
        self.assertEqual(argv[argv.index("--session-id") + 1], conv["id"])
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "auto")
        self.assertNotIn("--dangerously-skip-permissions", argv)
        prompt = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn("you go by Benji", prompt)
        self.assertIn("Benji app", prompt)
        # the second message goes to the same process, and the title came from the first
        pid = self.service.conversations[conv["id"]].session.pid
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{conv['id']}/messages", json={"text": "again"}))
        await self.until(lambda: [m["text"] for m in self.latest(events)][-1:] == ["Hello there, sir."]
                         and len(self.latest(events)) == 4 and self.statuses(events)[-1] == "idle")
        self.assertEqual(self.service.conversations[conv["id"]].session.pid, pid)
        got = await self.ok(await self.client.get(f"/api/v2/chat/conversations/{conv['id']}"))
        self.assertEqual(got["title"], "say hi in three words")
        self.assertEqual([m["text"] for m in got["messages"]], ["say hi in three words", "Hello there, sir.",
                                                               "again", "Hello there, sir."])
        self.assertEqual(got["tokens"], {"context": 100, "out": 14})

    async def test_model_and_effort_restart_an_idle_process_with_them(self):
        conv = await self.new()
        events, _ = await self.listen(conv["id"])
        url = f"/api/v2/chat/conversations/{conv['id']}"
        await self.ok(await self.client.post(f"{url}/messages", json={"text": "hi"}), 202)
        await self.until(lambda: self.statuses(events)[-1:] == ["idle"] and len(self.statuses(events)) > 2)
        self.assertNotIn("--model", self.sent()[0]["argv"])
        got = await self.ok(await self.client.post(f"{url}/settings", json={"model": "sonnet", "effort": "low"}))
        self.assertEqual((got["choices"]["model"], got["choices"]["effort"]), ("sonnet", "low"))
        await self.until(lambda: self.service.conversations[conv["id"]].session is None)  # closed for the change
        await self.ok(await self.client.post(f"{url}/messages", json={"text": "again"}), 202)
        await self.until(lambda: len([l for l in self.sent() if "argv" in l]) == 2 and self.statuses(events)[-1] == "idle")
        argv = [l for l in self.sent() if "argv" in l][1]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        # (--resume vs --session-id follows the saved transcript, which the fake doesn't write;
        # test_resumes_after_the_process_has_gone covers that)
        # back to the defaults, and nonsense is refused
        got = await self.ok(await self.client.post(f"{url}/settings", json={"model": None}))
        self.assertIsNone(got["choices"]["model"])
        r = await self.client.post(f"{url}/settings", json={"effort": "ludicrous"})
        self.assertEqual(r.status, 400)
        self.assertIn("error", await r.json())

    async def test_devices_say_which_can_take_a_chat(self):
        remote = chat.SshRunner("quattro", "quattro")
        remote.checked = (time.monotonic(), "quattro isn't answering (asleep or off Tailscale).")
        self.service.runners["quattro"] = remote
        got = {d["name"]: d for d in await self.ok(await self.client.get("/api/v2/chat/devices"))}
        self.assertTrue(got["hyde"]["available"])
        self.assertFalse(got["quattro"]["available"])
        self.assertIn("asleep", got["quattro"]["why"])
        self.assertFalse(got["laptop"]["available"])
        r = await self.client.post("/api/v2/chat/conversations", json={"device": "quattro"})
        self.assertEqual(r.status, 503)
        self.assertIn("asleep", (await r.json())["error"])

    def fake_accounts(self, spent_mom=0.0):
        marked, switched = {}, []
        fake = SimpleNamespace(
            ACCOUNTS=("nate", "mom"), LABELS={"nate": "Nate", "mom": "Mom"},
            current=lambda: "nate", other=lambda n: {"nate": "mom", "mom": "nate"}.get(n),
            saved=lambda n: True, spent_until=lambda n: spent_mom if n == "mom" else 0.0,
            mark_spent=lambda n, until: marked.__setitem__(n, until))
        return fake, marked, switched

    async def test_a_usage_limit_switches_plans_and_carries_on(self):
        conv = self.service.create(str(self.dir))
        conv.transcript.put("u-1", "user", "finish the report", 1.0)
        fake, marked, switched = self.fake_accounts()
        sent = []

        async def switch(name):
            switched.append(name)
            return {"result": "switched"}

        class Session:
            running = True
            async def send(self, text, mid=None):
                sent.append(text)

        async def ensure(c):
            return Session()

        with mock.patch.object(chat, "window", return_value=SimpleNamespace(accounts=fake)), \
             mock.patch.object(self.service, "switch_account", switch), \
             mock.patch.object(self.service, "ensure_session", ensure):
            await self.service._switch_and_retry(conv, {"resetsAt": 1798009200})
        self.assertEqual(marked, {"nate": 1798009200})
        self.assertEqual(switched, ["mom"])
        self.assertEqual(sent, ["finish the report"])
        self.assertIn("switched hyde to Mom's", conv.transcript.snapshot()[-1]["text"])

    async def test_no_switch_when_the_other_plan_is_spent_too(self):
        conv = self.service.create(str(self.dir))
        conv.transcript.put("u-1", "user", "hi", 1.0)
        fake, marked, switched = self.fake_accounts(spent_mom=time.time() + 3600)
        switch = mock.AsyncMock()
        with mock.patch.object(chat, "window", return_value=SimpleNamespace(accounts=fake)), \
             mock.patch.object(self.service, "switch_account", switch):
            await self.service._switch_and_retry(conv, {"resetsAt": 1798009200})
        switch.assert_not_called()
        self.assertIn("spent too", conv.error)

    async def test_resumes_after_the_process_has_gone(self):
        self.window_conversation(self.projects / "-home-nate", "aaaa-1111")
        events, _ = await self.listen("aaaa-1111")
        conv = self.service.conversations["aaaa-1111"]
        conv.folder = str(self.dir)
        await self.ok(await self.client.post("/api/v2/chat/conversations/aaaa-1111/messages", json={"text": "hi"}))
        await self.until(lambda: self.statuses(events)[-1:] == ["idle"] and len(self.statuses(events)) > 2)
        argv = self.sent()[0]["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], "aaaa-1111")
        self.assertNotIn("--session-id", argv)
        self.assertEqual(len(self.latest(events)), 2)  # the old messages aren't sent again

    async def test_stop_interrupts_the_turn(self):
        conv = await self.new()
        events, _ = await self.listen(conv["id"])
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{conv['id']}/messages", json={"text": "slow"}))
        await self.until(lambda: any(d.get("text") == "Working on" for e, d in events if e == "message"))
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{conv['id']}/stop"))
        await self.until(lambda: self.statuses(events)[-1:] == ["idle"])
        self.assertTrue(any(m.get("request", {}).get("subtype") == "interrupt" for m in self.sent()))
        self.assertIsNone(self.service.conversations[conv["id"]].error)

    # permission

    async def test_permission_request_waits_for_an_answer(self):
        conv = await self.new()
        events, _ = await self.listen(conv["id"])
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{conv['id']}/messages", json={"text": "ask"}))
        await self.until(lambda: "waiting" in self.statuses(events))
        status = next(d for e, d in events if e == "status" and d["status"] == "waiting")
        approval = status["approvals"][0]
        self.assertEqual(approval["kind"], "approval")
        self.assertEqual(approval["title"], "Run “rm -rf build”?")
        self.assertEqual(approval["actions"], ["allow", "deny"])
        self.assertEqual(approval["conversation"], conv["id"])
        self.assertEqual(chat.needs_you(), [approval])
        self.published.assert_called()
        rows = await self.ok(await self.client.get("/api/v2/chat/conversations"))
        self.assertEqual(next(r for r in rows if r["id"] == conv["id"])["status"], "waiting")
        self.assertTrue(await chat.answer(approval["id"], True))
        await self.until(lambda: self.statuses(events)[-1:] == ["idle"])
        tool = next(m for m in self.latest(events) if m["role"] == "tool")
        self.assertEqual((tool["tool"]["status"], tool["text"]), ("done", "removed"))
        self.assertEqual(self.latest(events)[-1]["text"], "Done, sir.")
        self.assertEqual(self.service.needs_you(), [])
        self.assertFalse(await chat.answer(approval["id"], True))  # answered already

    async def test_permission_denied_over_http(self):
        conv = await self.new()
        events, _ = await self.listen(conv["id"])
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{conv['id']}/messages", json={"text": "ask"}))
        await self.until(lambda: "waiting" in self.statuses(events))
        aid = self.service.needs_you()[0]["id"]
        await self.ok(await self.client.post(f"/api/v2/chat/approvals/{aid}", json={"allow": False}))
        await self.until(lambda: self.statuses(events)[-1:] == ["idle"])
        answer = next(m for m in self.sent() if m.get("type") == "control_response")["response"]["response"]
        self.assertEqual(answer["behavior"], "deny")
        self.assertTrue(answer["interrupt"])
        await self.failed(await self.client.post(f"/api/v2/chat/approvals/{aid}", json={"allow": True}), 404)

    async def test_unanswered_permission_is_refused_in_time(self):
        self.service.approval_wait = 0.2
        conv = await self.new()
        events, _ = await self.listen(conv["id"])
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{conv['id']}/messages", json={"text": "ask"}))
        await self.until(lambda: self.statuses(events)[-1:] == ["idle"] and "waiting" in self.statuses(events))
        answer = next(m for m in self.sent() if m.get("type") == "control_response")["response"]["response"]
        self.assertEqual(answer["behavior"], "deny")
        self.assertIn("ten minutes", answer["message"])

    async def test_questions_are_answered_with_a_card(self):
        conv = await self.new()
        events, _ = await self.listen(conv["id"])
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{conv['id']}/messages", json={"text": "question"}))
        await self.until(lambda: "waiting" in self.statuses(events))
        card = [d for e, d in events if e == "status" and d["approvals"]][-1]["approvals"][0]
        self.assertEqual(card["kind"], "question")
        self.assertEqual(card["questions"], [{"question": "Which?", "header": "", "multi": False, "options": []}])
        await self.ok(await self.client.post(f"/api/v2/chat/approvals/{card['id']}", json={"answers": {"Which?": "the red one"}}))
        await self.until(lambda: self.latest(events)[-1]["text"].strip() == "Asked in text: allow")
        answer = [m for m in self.sent() if m.get("type") == "control_response"][-1]["response"]["response"]
        self.assertEqual(answer["updatedInput"]["answers"], {"Which?": "the red one"})

    # where it can run

    async def test_laptop_conversation_is_read_only_for_now(self):
        self.window_conversation(self.synced / "nates-laptop", "bbbb-2222")
        error = await self.failed(await self.client.post("/api/v2/chat/conversations/bbbb-2222/messages",
                                                         json={"text": "hi"}), 409)
        self.assertIn("laptop", error)
        self.assertFalse(self.log.exists())

    async def test_conversation_open_in_a_window_is_not_taken_over(self):
        self.window_conversation(self.projects / "-home-nate", "aaaa-1111")
        (self.live / "123.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "aaaa-1111", "status": "busy"}))
        rows = await self.ok(await self.client.get("/api/v2/chat/conversations"))
        self.assertEqual(rows[0]["status"], "running")
        error = await self.failed(await self.client.post("/api/v2/chat/conversations/aaaa-1111/messages",
                                                         json={"text": "hi"}), 409)
        self.assertIn("window", error)

    async def test_follows_a_conversation_another_window_is_writing(self):
        path = self.window_conversation(self.projects / "-home-nate", "aaaa-1111")
        events, _ = await self.listen("aaaa-1111")
        with open(path, "a") as f:
            f.write(record("user", uuid="u2", timestamp="2026-12-22T20:50:00Z",
                           message={"role": "user", "content": "and the snooze"}))
        await self.until(lambda: any(d.get("id") == "u2" for e, d in events if e == "message"))

    async def test_new_conversation_needs_a_real_folder_and_device(self):
        await self.failed(await self.client.post("/api/v2/chat/conversations", json={"folder": "/nope/x"}), 400)
        await self.failed(await self.client.post("/api/v2/chat/conversations", json={"device": "quattro"}), 400)
        await self.failed(await self.client.post(f"/api/v2/chat/conversations/{(await self.new())['id']}/messages",
                                                 json={"text": "  "}), 400)


if __name__ == "__main__":
    unittest.main()
