"""benji/hub/mirror.py: copies of the chats the Benji app runs on its own device."""

import asyncio
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from benji.hub import chat

CID = "11111111-2222-4333-8444-555555555555"
BASE = "/api/v2/chat"


def message(mid, text, role="assistant", **more):
    return {"id": mid, "role": role, "text": text, "t": 1798000000, **more}


class MirrorTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for d in ("projects/-home-nate", "synced/nates-laptop", "sessions"):
            (self.dir / d).mkdir(parents=True)
        w = chat.window()
        for name in ("INDEX", "MANAGERS", "OLD_MANAGERS", "FINISHED", "OLD_FINISHED"):
            patcher = mock.patch.object(w.sessions, name, str(self.dir / name.lower()))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.published = mock.Mock()
        await self.serve()

    async def serve(self):
        self.service = chat.ChatService(
            projects=self.dir / "projects", synced=self.dir / "synced", live_dir=self.dir / "sessions",
            store=self.dir / "chat.json", runners={}, publish=self.published, settings=self.dir / "settings.json",
            mirrors={"store": self.dir / "mirror", "local_only": self.dir / "local-only.json",
                     "turns_log": self.dir / "turns.jsonl", "claim_wait": 0.3})
        app = web.Application()
        chat.routes(app, self.service)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def call(self, method, path, body=None, status=200):
        response = await self.client.request(method, BASE + path, json=body)
        data = await response.json()
        self.assertEqual(response.status, status, data)
        return data

    async def put(self, status=200, cid=CID, **more):
        return await self.call("PUT", f"/mirror/{cid}", {
            "device": "laptop", "epoch": "e1", "v": 2, "title": "tidy the resume", "folder": "C:\\Users\\n",
            "updated": 1798000005, "status": "idle", "model": "claude-x", "mode": "auto",
            "tokens": {"context": 100, "out": 7}, "files": [], "approvals": [],
            "messages": [message("u1", "tidy the resume", "user"), message("a1", "Done.")], **more}, status)

    async def listen(self, path):
        events = []
        response = await self.client.get(BASE + path)

        async def read():
            event = None
            async for raw in response.content:
                line = raw.decode().rstrip("\n")
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    events.append((event, json.loads(line[6:])))
        task = asyncio.create_task(read())

        async def stop():
            task.cancel()
            response.close()
            await asyncio.gather(task, return_exceptions=True)
        self.addAsyncCleanup(stop)
        await self.until(lambda: events)
        return events, stop

    async def until(self, check):
        async with asyncio.timeout(5):
            while not check():
                await asyncio.sleep(0.01)

    async def app(self, error=None):
        """An app on the laptop that claims what it's sent."""
        taken = []
        events, stop = await self.listen("/mirror/commands/stream?device=laptop")

        async def claim():
            while True:
                for event, data in list(events):
                    if event == "command" and data not in taken:
                        taken.append(data)
                        await self.client.post(f"{BASE}/mirror/commands/{data['command']}", json={"error": error})
                await asyncio.sleep(0.01)
        task = asyncio.create_task(claim())
        self.addCleanup(task.cancel)
        return taken, stop

    async def test_a_copy_is_listed_read_and_survives_a_restart(self):
        await self.put()
        await self.serve()
        rows = await self.call("GET", "/conversations")
        self.assertEqual([{k: v for k, v in r.items() if k != "finished"} for r in rows], [{"id": CID, "title": "tidy the resume", "device": "laptop", "folder": "C:\\Users\\n",
                                 "updated": 1798000005, "status": "idle", "mirror": True, "online": False}])
        got = await self.call("GET", f"/conversations/{CID}")
        self.assertEqual([m["text"] for m in got["messages"]], ["tidy the resume", "Done."])
        self.assertEqual((got["model"], got["mode"], got["tokens"]["out"]), ("claude-x", "auto", 7))
        self.assertEqual((self.dir / "mirror" / f"{CID}.json").stat().st_mode & 0o777, 0o600)

    async def test_changes_stream_to_whoever_is_watching(self):
        await self.put()
        events, _ = await self.listen(f"/conversations/{CID}/stream")
        await self.app()
        await self.call("POST", f"/mirror/{CID}", {"epoch": "e1", "from_v": 2, "v": 4, "status": "running",
                                                   "messages": [message("a1", "Done, sir."), message("a2", "More")]})
        await self.until(lambda: any(e == "message" and d["id"] == "a2" for e, d in events))
        self.assertIn("Done, sir.", [d["text"] for e, d in events if e == "message"])
        self.assertIn("running", [d["status"] for e, d in events if e == "status"])
        await self.put(epoch="e2")  # the app started again
        await self.until(lambda: any(e == "reload" for e, _ in events))

    async def test_a_change_that_does_not_carry_on_asks_for_the_whole(self):
        await self.call("POST", f"/mirror/{CID}", {"epoch": "e1", "from_v": 0, "v": 1}, 409)
        await self.put()
        await self.call("POST", f"/mirror/{CID}", {"epoch": "e1", "from_v": 3, "v": 4}, 409)
        await self.call("POST", f"/mirror/{CID}", {"epoch": "e2", "from_v": 2, "v": 4}, 409)
        await self.call("PUT", "/mirror/not-an-id", {"device": "laptop"}, 400)

    async def test_the_copy_wins_over_the_windows_file(self):
        path = self.dir / "synced/nates-laptop" / f"{CID}.jsonl"
        path.write_text(json.dumps({"type": "user", "uuid": "u1", "timestamp": "2026-12-22T20:41:00Z",
                                    "message": {"role": "user", "content": "old words"}}) + "\n")
        await self.put()
        rows = await self.call("GET", "/conversations")
        self.assertEqual([r["title"] for r in rows], ["tidy the resume"])

    async def test_local_removes_every_copy_and_takes_no_more(self):
        path = self.dir / "synced/nates-laptop" / f"{CID}.jsonl"
        own = self.dir / "projects/-home-nate" / f"{CID}.jsonl"
        for p in (path, own):
            p.write_text(json.dumps({"type": "user", "uuid": "u1", "timestamp": "2026-12-22T20:41:00Z",
                                     "message": {"role": "user", "content": "private words"}}) + "\n")
        (self.dir / "turns.jsonl").write_text(json.dumps({"session": CID, "heard": "private words"}) + "\n"
                                              + json.dumps({"session": "other", "heard": "kept"}) + "\n")
        await self.call("GET", "/conversations")  # the session index has read it
        await self.put()
        events, _ = await self.listen(f"/conversations/{CID}/stream")
        self.assertEqual(await self.call("DELETE", f"/mirror/{CID}"), {"ok": True, "removed": True})
        await self.until(lambda: any(e == "gone" for e, _ in events))
        self.assertFalse(path.exists())
        self.assertTrue(own.exists())  # the conversation itself, when it ran on hyde
        self.assertFalse((self.dir / "mirror" / f"{CID}.json").exists())
        self.assertNotIn("private", (self.dir / "turns.jsonl").read_text())
        self.assertIn("kept", (self.dir / "turns.jsonl").read_text())
        self.assertNotIn(str(path), (self.dir / "index").read_text())
        self.assertEqual(await self.call("GET", "/conversations"), [])
        await self.call("GET", f"/conversations/{CID}", status=410)
        await self.put(status=410)
        await self.call("POST", f"/mirror/{CID}", {"epoch": "e1", "from_v": 2, "v": 3}, 410)
        self.assertEqual(await self.call("DELETE", f"/mirror/{CID}"), {"ok": True, "removed": False})

    async def test_messages_go_to_the_device_that_runs_it(self):
        await self.put()
        why = await self.call("POST", f"/conversations/{CID}/messages", {"text": "and the letter"}, 503)
        self.assertIn("isn't open there", why["error"])
        taken, stop = await self.app()
        self.assertTrue((await self.call("GET", "/conversations"))[0]["online"])
        mid = str(uuid.uuid4())
        await self.call("POST", f"/conversations/{CID}/messages", {"text": "and the letter", "id": mid}, 202)
        await self.call("POST", f"/conversations/{CID}/stop", {})
        await self.call("POST", f"/conversations/{CID}/settings", {"model": "sonnet"})
        self.assertEqual([(c["type"], c["id"]) for c in taken], [("send", CID), ("stop", CID), ("settings", CID)])
        self.assertEqual((taken[0]["text"], taken[0]["mid"], taken[2]["model"]), ("and the letter", mid, "sonnet"))
        await stop()
        await self.until(lambda: not self.service.mirrors.online("laptop"))
        await self.call("POST", f"/conversations/{CID}/messages", {"text": "x"}, 503)

    async def test_a_command_nobody_claims_is_refused_and_cannot_be_claimed_later(self):
        await self.put()
        events, _ = await self.listen("/mirror/commands/stream?device=laptop")
        why = await self.call("POST", f"/conversations/{CID}/messages", {"text": "x"}, 503)
        self.assertIn("isn't answering", why["error"])
        command = next(d for e, d in events if e == "command")
        await self.call("POST", f"/mirror/commands/{command['command']}", {}, 410)

    async def test_the_app_can_say_why_not(self):
        await self.put()
        await self.app(error="It isn't on the laptop any more.")
        why = await self.call("POST", f"/conversations/{CID}/messages", {"text": "x"}, 409)
        self.assertEqual(why["error"], "It isn't on the laptop any more.")

    async def test_approvals_show_here_and_are_answered_there(self):
        await self.put()
        taken, stop = await self.app()
        ask = {"id": "chat-1", "kind": "approval", "title": "Run “rm”?", "detail": "", "expires": 1798000600,
               "actions": ["allow", "deny"]}
        await self.call("POST", f"/mirror/{CID}", {"epoch": "e1", "from_v": 2, "v": 3, "status": "waiting",
                                                   "approvals": [ask]})
        self.published.assert_called()
        self.assertEqual(self.service.needs_you(), [ask])
        await self.call("POST", "/approvals/chat-1", {"allow": True})
        self.assertEqual((taken[0]["type"], taken[0]["approval"], taken[0]["allow"]), ("answer", "chat-1", True))
        await stop()
        await self.until(lambda: not self.service.needs_you())  # nobody there to answer it to
        await self.app()
        self.assertEqual(self.service.needs_you(), [ask])
        await self.put(epoch="e2")
        self.assertEqual((self.service.needs_you(), self.service.approvals), ([], {}))

    async def test_the_persona_leaves_the_place_open(self):
        prompt = (await self.call("GET", "/persona"))["prompt"]
        self.assertIn("running as Claude Code {where}.", prompt)
        self.assertIn("The Benji app", prompt)
        self.assertIn("find_conversations", prompt)  # the window's tools, which the app passes on (chat_window.py)
        self.assertNotIn("mcp__window__say", prompt)
        self.assertIn("mcp__window__say", (await self.call("GET", "/persona?device=hyde"))["prompt"])

    async def test_attachments_and_question_answers_go_to_the_device_too(self):
        await self.put()
        taken, stop = await self.app()
        await self.call("POST", f"/conversations/{CID}/messages",
                        {"text": "", "attachments": [{"name": "a.png", "data": "iVBORw0K", "extra": "dropped"}]}, 202)
        self.assertEqual(taken[0]["attachments"], [{"name": "a.png", "data": "iVBORw0K"}])
        card = {"id": "chat-2", "kind": "question", "title": "Benji has a question", "detail": "", "expires": 1798000600,
                "actions": ["answer"], "questions": [{"question": "Which?", "header": "", "multi": False, "options": []}]}
        await self.call("POST", f"/mirror/{CID}", {"epoch": "e1", "from_v": 2, "v": 3, "status": "waiting",
                                                   "approvals": [card]})
        await self.call("POST", "/approvals/chat-2", {"answers": {"Which?": "That one"}})
        self.assertEqual((taken[1]["type"], taken[1]["approval"], taken[1]["answers"]),
                         ("answer", "chat-2", {"Which?": "That one"}))
        await stop()


if __name__ == "__main__":
    unittest.main()
