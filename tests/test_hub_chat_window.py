"""benji/hub/chat_window.py: what a Benji window gives its Claude Code, for the app's chats, over a
fake `claude -p`. Temp folders only: no real accounts, logs or ~/.claude."""

import asyncio
import base64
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

from benji.hub import chat, chat_window

# A stand-in for Claude Code: the handshake (with a slash command), then per prompt:
#   "tool NAME {json}"  calls the window's MCP tool NAME and replies with what it answered
#   "list tools"        replies with the window server's tool names
#   "use window tool"   asks permission for mcp__window__say (the hub allows it by itself)
#   anything else       replies "Hello there, sir."
# Its argv and BENJI_WINDOW, and every line it gets, go to $FAKE_LOG.
FAKE = textwrap.dedent('''
    import json, os, sys, threading, time
    log = open(os.environ["FAKE_LOG"], "a", buffering=1)
    log.write(json.dumps({"argv": sys.argv[1:], "window": os.environ.get("BENJI_WINDOW")}) + "\\n")
    lock = threading.Lock()
    answers = {}
    n = [0]
    def out(obj):
        with lock:
            sys.stdout.write(json.dumps(obj) + "\\n"); sys.stdout.flush()
    def wait(rid):
        while rid not in answers:
            time.sleep(0.01)
        return answers.pop(rid)
    def reply(text, mid):
        out({"type": "assistant", "message": {"id": mid, "model": "claude-fake-1", "content": [{"type": "text", "text": text}]},
             "parent_tool_use_id": None})
        out({"type": "result", "subtype": "success", "is_error": False, "result": "ok"})
    def mcp(method, params, rid):
        out({"type": "control_request", "request_id": rid, "request": {"subtype": "mcp_message", "server_name": "window",
             "message": {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}}})
        return wait(rid)["mcp_response"]
    def turn(content):
        n[0] += 1
        mid = "msg_%d" % n[0]
        text = content if isinstance(content, str) else " ".join(b.get("text", "") for b in content if b.get("type") == "text")
        text = text.split("</benji-elsewhere>")[-1].strip()
        if text.startswith("tool "):
            _, name, args = text.split(" ", 2)
            answer = mcp("tools/call", {"name": name, "arguments": json.loads(args)}, "mcp%d" % n[0])
            reply(answer["result"]["content"][0]["text"], mid)
        elif text == "list tools":
            answer = mcp("tools/list", {}, "mcp%d" % n[0])
            reply(" ".join(t["name"] for t in answer["result"]["tools"]), mid)
        elif text == "use window tool":
            rid = "perm%d" % n[0]
            out({"type": "control_request", "request_id": rid, "request": {"subtype": "can_use_tool",
                 "tool_name": "mcp__window__say", "input": {"kind": "done", "line": "All done"}}})
            reply("window tool: " + wait(rid).get("behavior", "?"), mid)
        else:
            reply("Hello there, sir.", mid)
    for line in sys.stdin:
        msg = json.loads(line)
        log.write(line)
        if msg["type"] == "control_request":
            sub = msg["request"]["subtype"]
            info = {"commands": [{"name": "compact", "description": "Compact the conversation", "argumentHint": "<what to keep>"}],
                    "models": []} if sub == "initialize" else {}
            out({"type": "control_response", "response": {"subtype": "success", "request_id": msg["request_id"], "response": info}})
        elif msg["type"] == "control_response":
            answers[msg["response"]["request_id"]] = msg["response"]["response"]
        elif msg["type"] == "user":
            out({"type": "user", "uuid": msg.get("uuid"), "isReplay": True, "message": msg["message"], "parent_tool_use_id": None})
            threading.Thread(target=turn, args=(msg["message"]["content"],), daemon=True).start()
''')

# A stand-in for `claude -p QUESTION ...` (/btw): prints the question and the flags it was given.
BTW = 'import json, sys; print("btw:" + json.dumps(sys.argv[1:]))'

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


def record(kind, **fields):
    return json.dumps({"type": kind, **fields}) + "\n"


class WindowExtrasTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.projects = self.dir / "projects" / "-home-nate"
        self.projects.mkdir(parents=True)
        (self.dir / "sessions").mkdir()
        fake = self.dir / "fake_claude.py"
        fake.write_text(FAKE)
        (self.dir / "btw.py").write_text(BTW)
        self.log = self.dir / "fake.log"
        self.exchanges = self.dir / "exchanges.jsonl"
        self.turns = self.dir / "turns.jsonl"
        w = chat.window()
        for patcher in (mock.patch.object(w.sessions, "INDEX", str(self.dir / "index.json")),
                        mock.patch.object(w.sessions, "FINISHED", str(self.dir / "finished.json")),
                        mock.patch.object(w.sessions, "OLD_FINISHED", str(self.dir / "old-finished.json")),
                        mock.patch.object(w.archive, "TURNS_LOG", str(self.turns)),
                        mock.patch.object(w.spoken, "DIR", str(self.dir / "say")),
                        mock.patch.object(chat, "WINDOW_SETTINGS", self.dir / "window.json"),
                        mock.patch.dict(os.environ, {"FAKE_LOG": str(self.log)})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.runner = chat.HydeRunner(command=[sys.executable, str(fake)], permission_mode="auto")
        self.service = chat.ChatService(
            projects=self.dir / "projects", synced=self.dir / "synced", live_dir=self.dir / "sessions",
            store=self.dir / "chat.json", runners={"hyde": self.runner}, publish=mock.Mock(),
            settings=self.dir / "chat-settings.json",
            mirrors={"store": self.dir / "mirror", "local_only": self.dir / "local-only.json",
                     "turns_log": self.dir / "mirror-turns.jsonl"},
            window_extras={"muted": self.dir / "muted", "uploads": self.dir / "uploads",
                           "exchanges": self.exchanges, "log_turns": True})
        app = web.Application()
        chat.routes(app, self.service)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def asyncTearDown(self):
        await self.service.close_all()

    # helpers

    async def ok(self, response):
        self.assertLess(response.status, 300, await response.text())
        return await response.json()

    async def new(self):
        response = await self.client.post("/api/v2/chat/conversations", json={"folder": str(self.dir)})
        return (await self.ok(response))["id"]

    async def until(self, check, timeout=10):
        async with asyncio.timeout(timeout):
            while not check():
                await asyncio.sleep(0.01)

    async def turn(self, cid, text, **more):
        """Sends text and waits for the reply; returns the newest assistant message's text."""
        conv = self.service.get(cid)
        before = len([m for m in conv.transcript.messages if m["role"] == "assistant"])
        await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/messages", json={"text": text, **more}))
        await self.until(lambda: len([m for m in conv.transcript.messages if m["role"] == "assistant"]) > before
                         and conv.status == "idle")
        return [m for m in conv.transcript.messages if m["role"] == "assistant"][-1]["text"]

    def sent(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def prompts(self):
        return [m["message"]["content"] for m in self.sent() if m.get("type") == "user"]

    def saved(self, cid, prompt="fix the alarm"):
        path = self.projects / f"{cid}.jsonl"
        path.write_text(
            record("user", uuid="u1", timestamp="2026-12-22T20:41:00Z", cwd=str(self.dir),
                   message={"role": "user", "content": prompt})
            + record("assistant", uuid="a1", timestamp="2026-12-22T20:41:05Z",
                     message={"id": "msg_a", "content": [{"type": "text", "text": "Fixed, sir."}]}))
        return path

    # the window's MCP server

    async def test_claude_code_gets_the_window_server_persona_lines_and_benji_window(self):
        cid = await self.new()
        names = await self.turn(cid, "list tools")
        self.assertEqual(set(names.split()), {"find_conversations", "open_conversation", "run_local_task", "say"})
        start = self.sent()[0]
        self.assertEqual(start["window"], cid)
        prompt = start["argv"][start["argv"].index("--append-system-prompt") + 1]
        self.assertIn(chat.window().spoken.PROMPT, prompt)
        self.assertIn("open_conversation", prompt)
        init = next(m for m in self.sent() if m.get("type") == "control_request" and m["request"]["subtype"] == "initialize")
        self.assertIn("window", init["request"]["sdkMcpServers"])

    async def test_ssh_chats_get_the_tools_but_not_say(self):
        conv = chat.Conversation("c1", "x", "quattro", str(self.dir))
        names = {t["name"] for t in self.service.window_extras.tools(conv)}
        self.assertEqual(names, {"find_conversations", "open_conversation", "run_local_task"})
        options = self.service.window_extras.runner_options(conv)
        self.assertNotIn(chat.window().spoken.PROMPT, options["prompt"])

    async def test_say_leaves_the_line_for_the_hook(self):
        cid = await self.new()
        answer = await self.turn(cid, 'tool say {"kind": "done", "line": "The alarm fix is done"}')
        self.assertEqual(answer, "Noted.")
        self.assertEqual((self.dir / "say" / f"{cid}.done").read_text(), "The alarm fix is done")
        refused = await self.turn(cid, 'tool say {"kind": "done", "line": "run `rm -rf /` now"}')
        self.assertIn("Not spoken", refused)

    async def test_window_tools_are_allowed_without_a_card(self):
        cid = await self.new()
        self.assertEqual(await self.turn(cid, "use window tool"), "window tool: allow")
        self.assertEqual(self.service.needs_you(), [])

    async def test_find_and_open_conversation_switch_the_app_when_the_turn_ends(self):
        cid = await self.new()
        w = chat.window()
        found = mock.Mock(id="bbbb2222-0000", line=lambda: "bbbb2222 · fix the alarm · 1d ago · hyde · ~")
        with mock.patch.object(w.recall, "find", return_value=([found], None)) as find, \
                mock.patch.object(w.recall, "prepare", return_value=("bbbb2222-0000", "fix the alarm")) as prepare:
            listed = await self.turn(cid, 'tool find_conversations {"search": "alarm", "days": 3}')
            self.assertIn("fix the alarm", listed)
            find.assert_called_once_with("alarm", 3.0)
            response = await self.client.get(f"/api/v2/chat/conversations/{cid}/stream")
            events = []

            async def read():
                async for raw in response.content:
                    events.append(raw.decode())
            task = asyncio.create_task(read())
            try:
                opened = await self.turn(cid, 'tool open_conversation {"id": "bbbb2222"}')
                self.assertIn("opens in the app", opened)
                prepare.assert_called_once_with("bbbb2222", str(self.dir))
                await self.until(lambda: any("event: open" in e for e in events))
                data = events[[i for i, e in enumerate(events) if "event: open" in e][0] + 1]
                self.assertEqual(json.loads(data[6:]), {"id": "bbbb2222-0000"})
            finally:
                task.cancel()
                response.close()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(await self.turn(cid, f'tool open_conversation {{"id": "{cid[:8]}"}}'), "That's this conversation.")

    async def test_run_local_task_goes_through_the_windows_own_code(self):
        cid = await self.new()

        async def start(request, computer, name):
            return f"Started {name} on {computer}: {request}", False
        with mock.patch.object(chat.window().tasks, "start", side_effect=start):
            answer = await self.turn(cid, 'tool run_local_task {"request": "tidy downloads", "computer": "hyde", "name": "tidy"}')
        self.assertEqual(answer, "Started tidy on hyde: tidy downloads")

    async def test_slash_commands_come_from_claude_code(self):
        cid = await self.new()
        await self.turn(cid, "hi")
        detail = await self.ok(await self.client.get(f"/api/v2/chat/conversations/{cid}"))
        self.assertEqual(detail["commands"], [{"name": "compact", "description": "Compact the conversation",
                                               "hint": "<what to keep>"}])

    # with the prompt, and after the turn

    async def test_what_was_said_elsewhere_goes_with_the_next_prompt_only(self):
        self.exchanges.write_text(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "channel": "voice",
                                              "heard": "set an alarm for 7", "reply": "Done, 7 am."}) + "\n")
        cid = await self.new()
        await self.turn(cid, "hi")
        await self.turn(cid, "again")
        first, second = self.prompts()
        self.assertTrue(first.startswith("<benji-elsewhere>"))
        self.assertIn("set an alarm for 7", first)
        self.assertTrue(first.endswith("\n\nhi"))
        self.assertEqual(second, "again")
        users = [m["text"] for m in self.service.get(cid).transcript.messages if m["role"] == "user"]
        self.assertEqual(users, ["hi", "again"])

    async def test_each_turn_is_logged_for_benjis_other_channels(self):
        self.saved("aaaa-1111")
        await self.turn("aaaa-1111", "hi")
        logged = [json.loads(line) for line in self.turns.read_text().splitlines()]
        self.assertEqual([(e["session"], e["heard"], e["reply"]) for e in logged], [("aaaa-1111", "fix the alarm", "Fixed, sir.")])

    async def test_no_real_logs_for_a_service_over_other_folders(self):
        extras = chat_window.WindowExtras(self.service)
        self.assertIsNone(extras.exchanges)
        self.assertFalse(extras.log_turns)
        self.assertEqual(extras.elsewhere(chat.Conversation("c", "x", "hyde", str(self.dir))), "")

    # attachments

    async def test_images_go_as_image_blocks_and_files_as_mentions(self):
        cid = await self.new()
        await self.turn(cid, "what is this", attachments=[
            {"name": "shot.png", "data": base64.b64encode(PNG).decode()},
            {"name": "notes.txt", "data": base64.b64encode(b"hello").decode()}])
        content = self.prompts()[0]
        self.assertEqual(content[1]["type"], "image")
        self.assertEqual(content[1]["source"]["media_type"], "image/png")
        uploaded = list((self.dir / "uploads" / cid).iterdir())
        self.assertEqual(len(uploaded), 1)
        self.assertEqual(uploaded[0].read_bytes(), b"hello")
        self.assertTrue(uploaded[0].name.endswith("-notes.txt"))
        self.assertIn("[Image #1]", content[0]["text"])
        self.assertIn("@uploads/", content[0]["text"])
        shown = [m["text"] for m in self.service.get(cid).transcript.messages if m["role"] == "user"][0]
        self.assertTrue(shown.startswith("what is this\n\n[Image #1] @uploads/"))

    async def test_an_image_alone_can_be_sent(self):
        cid = await self.new()
        await self.turn(cid, "", attachments=[{"name": "a.png", "data": base64.b64encode(PNG).decode()}])
        self.assertEqual(self.prompts()[0][0]["text"], "[Image #1]")

    async def test_bad_or_misplaced_attachments_are_refused(self):
        cid = await self.new()
        response = await self.client.post(f"/api/v2/chat/conversations/{cid}/messages",
                                          json={"text": "x", "attachments": [{"name": "a.png", "data": "%%%"}]})
        self.assertEqual(response.status, 400)
        conv = chat.Conversation("c2", "x", "quattro", str(self.dir))
        with self.assertRaises(chat.ChatError):
            self.service.window_extras.content(conv, "x", [{"name": "a.txt", "data": base64.b64encode(b"hi").decode()}])
        content, shown = self.service.window_extras.content(conv, "x", [{"name": "a.png", "data": base64.b64encode(PNG).decode()}])
        self.assertEqual(shown, "x\n\n[Image #1]")

    # the window's commands

    async def test_mute_rename_and_finished(self):
        path = self.saved("aaaa-1111")
        mute = await self.ok(await self.client.post("/api/v2/chat/conversations/aaaa-1111/mute", json={"muted": True}))
        self.assertTrue(mute["muted"])
        self.assertTrue((self.dir / "muted" / "aaaa-1111").exists())
        detail = await self.ok(await self.client.get("/api/v2/chat/conversations/aaaa-1111"))
        self.assertTrue(detail["muted"])
        await self.ok(await self.client.post("/api/v2/chat/conversations/aaaa-1111/mute", json={"muted": False}))
        self.assertFalse((self.dir / "muted" / "aaaa-1111").exists())

        renamed = await self.ok(await self.client.post("/api/v2/chat/conversations/aaaa-1111/rename", json={"title": "  Alarm   fix "}))
        self.assertEqual(renamed["title"], "Alarm fix")
        last = json.loads(path.read_text().splitlines()[-1])
        self.assertEqual(last, {"type": "custom-title", "customTitle": "Alarm fix", "sessionId": "aaaa-1111"})
        rows = await self.ok(await self.client.get("/api/v2/chat/conversations"))
        self.assertEqual(rows[0]["title"], "Alarm fix")
        self.assertNotIn("finished", rows[0])

        await self.ok(await self.client.post("/api/v2/chat/conversations/aaaa-1111/finished", json={"finished": True}))
        rows = await self.ok(await self.client.get("/api/v2/chat/conversations"))
        self.assertTrue(rows[0]["finished"])
        self.assertEqual(json.loads((self.dir / "finished.json").read_text()), ["aaaa-1111"])

    async def test_permission_mode_switches_a_running_session_in_place(self):
        cid = await self.new()
        await self.turn(cid, "hi")
        pid = self.service.get(cid).session.pid
        result = await self.ok(await self.client.post(f"/api/v2/chat/conversations/{cid}/settings", json={"mode": "plan"}))
        self.assertEqual(result["choices"]["mode"], "plan")
        self.assertIn("plan", result["choices"]["modes"])
        asked = [m["request"] for m in self.sent() if m.get("type") == "control_request"]
        self.assertIn({"subtype": "set_permission_mode", "mode": "plan"}, asked)
        self.assertEqual(self.service.get(cid).session.pid, pid)  # not restarted
        detail = await self.ok(await self.client.get(f"/api/v2/chat/conversations/{cid}"))
        self.assertEqual(detail["mode"], "plan")
        bad = await self.client.post(f"/api/v2/chat/conversations/{cid}/settings", json={"mode": "yolo"})
        self.assertEqual(bad.status, 400)

    async def test_btw_asks_an_unsaved_fork_with_no_tools(self):
        self.saved("aaaa-1111")
        conv = self.service.get("aaaa-1111")
        answer = await self.service.window_extras.btw(conv, "what was the fix?",
                                                      command=[sys.executable, str(self.dir / "btw.py")])
        argv = json.loads(answer.removeprefix("btw:"))
        self.assertEqual(argv[:3], ["-p", "what was the fix?", "--no-session-persistence"])
        for flag in (["--tools", ""], ["--resume", "aaaa-1111"], ["--fork-session"], ["--strict-mcp-config"]):
            self.assertTrue(any(argv[i:i + len(flag)] == flag for i in range(len(argv))), flag)
        self.assertEqual(len(self.service.get("aaaa-1111").transcript.messages), 2)  # nothing added
        with self.assertRaises(chat.ChatError):
            await self.service.window_extras.btw(conv, "  ")

    async def test_question_cards_closed_without_answers_refuse(self):
        tool_input = {"questions": [{"question": "Which?", "options": [{"label": "Red"}, {"label": "Blue"}], "multiSelect": True}]}
        self.assertEqual(chat_window.questions(tool_input)[0]["options"], [{"label": "Red", "description": ""},
                                                                          {"label": "Blue", "description": ""}])
        self.assertEqual(chat_window.question_response(tool_input, None)["behavior"], "deny")
        self.assertEqual(chat_window.question_response(tool_input, {"Other?": "x"})["behavior"], "deny")
        allowed = chat_window.question_response(tool_input, {"Which?": "Red, Blue"})
        self.assertEqual(allowed["updatedInput"]["answers"], {"Which?": "Red, Blue"})
        self.assertIsNone(chat_window.questions({"questions": [{"question": " "}]}))

    # chats the app runs on its own device (the Rust engine calls these)

    async def test_an_app_run_chat_uses_the_window_tools_through_the_hub(self):
        cid = "0f0e0d0c-1111-2222-3333-444455556666"
        rpc = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}
        r = await self.ok(await self.client.post(f"/api/v2/chat/window/{cid}/mcp", json={"device": "laptop", "message": rpc}))
        self.assertEqual({t["name"] for t in r["reply"]["result"]["tools"]},
                         {"find_conversations", "open_conversation", "run_local_task"})  # no say off hyde
        found = mock.Mock(id="bbbb2222-0000", title="fix the alarm")
        with mock.patch.object(chat.window().archive, "locate", return_value=found) as locate:
            call = {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                    "params": {"name": "open_conversation", "arguments": {"id": "bbbb"}}}
            r = await self.ok(await self.client.post(f"/api/v2/chat/window/{cid}/mcp", json={"device": "laptop", "message": call}))
        locate.assert_called_once_with("bbbb")
        self.assertEqual(r["open"], "bbbb2222-0000")
        self.assertFalse(r["reply"]["result"]["isError"])
        bad = await self.client.post("/api/v2/chat/window/nope/mcp", json={"device": "laptop", "message": rpc})
        self.assertEqual(bad.status, 400)

    async def test_an_app_run_chat_gets_the_elsewhere_note(self):
        self.exchanges.write_text(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "channel": "discord",
                                              "heard": "what's on today", "reply": "Two lectures."}) + "\n")
        cid = "0f0e0d0c-1111-2222-3333-444455556666"
        first = await self.ok(await self.client.get(f"/api/v2/chat/window/{cid}/elsewhere?device=laptop"))
        self.assertIn("in Discord", first["note"])
        again = await self.ok(await self.client.get(f"/api/v2/chat/window/{cid}/elsewhere?device=laptop"))
        self.assertEqual(again["note"], "")

    async def test_copies_log_each_finished_turn_once(self):
        cid = "0f0e0d0c-1111-2222-3333-444455556666"
        base = {"device": "laptop", "epoch": "e1", "title": "resume", "folder": "C:\\Users\\n", "status": "running"}
        await self.ok(await self.client.put(f"/api/v2/chat/mirror/{cid}", json={**base, "v": 1, "messages": [
            {"id": "u1", "role": "user", "text": "tidy my resume", "t": 1798000000}]}))
        idle = {**base, "v": 2, "from_v": 1, "status": "idle", "messages": [
            {"id": "a1", "role": "assistant", "text": "Done, sir.", "t": 1798000005}]}
        await self.ok(await self.client.post(f"/api/v2/chat/mirror/{cid}", json=idle))
        await self.ok(await self.client.post(f"/api/v2/chat/mirror/{cid}", json={**idle, "v": 3, "from_v": 2, "messages": []}))
        logged = [json.loads(line) for line in self.turns.read_text().splitlines()]
        self.assertEqual([(e["computer"], e["session"], e["heard"], e["reply"]) for e in logged],
                         [("laptop", cid, "tidy my resume", "Done, sir.")])

    async def test_before_an_app_run_turn_the_stop_at_and_the_note_come_in_one_call(self):
        from benji.hub import plans, stop_at
        cid = "0f0e0d0c-1111-2222-3333-444455556666"
        self.exchanges.write_text(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "channel": "voice",
                                              "heard": "lights off", "reply": "Done."}) + "\n")
        accounts = mock.Mock(LABELS={"nate": "Nate"}, owner=lambda uuid: {"uuid-nate": "nate"}.get(uuid))
        hit = {"kind": "five_hour", "used": 96, "limit": 95, "resets": None}
        with mock.patch.object(stop_at, "wrapper", return_value=(None, None, accounts)), \
                mock.patch.object(stop_at, "load", return_value=object()), \
                mock.patch.object(plans, "current", return_value=[{"account": "nate"}]), \
                mock.patch.object(stop_at, "reached", return_value=hit) as reached:
            held = await self.ok(await self.client.get(f"/api/v2/chat/window/{cid}/turn?device=laptop&account=uuid-nate"))
            self.assertIn("Nate's plan is at 96%", held["held"])
            self.assertEqual(held["note"], "")
            reached.return_value = None
            free = await self.ok(await self.client.get(f"/api/v2/chat/window/{cid}/turn?device=laptop&account=uuid-nate"))
            self.assertIsNone(free["held"])
            self.assertIn("lights off", free["note"])
            reached.return_value = hit
            unknown = await self.ok(await self.client.get(f"/api/v2/chat/window/{cid}/turn?device=laptop&account=someone-else"))
            self.assertIsNone(unknown["held"])  # a login hyde doesn't know: it goes ahead


if __name__ == "__main__":
    unittest.main()
