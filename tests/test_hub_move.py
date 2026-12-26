"""benji/hub/move.py: /move, carrying a conversation to another device."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from benji.hub import chat, move
from tests.test_hub_chat import FAKE

BASE = "/api/v2/chat"


class FakeRemote(chat.HydeRunner):
    """quattro, as the hub's ssh runner sees it, but run here: the fake Claude Code in the folder."""

    def __init__(self, command):
        super().__init__(command=command, permission_mode="auto")
        self.device, self.host, self.why = "quattro", "quattro", None

    def reachable(self):
        return self.why


class Pure(unittest.TestCase):
    def test_names(self):
        for name, device in [("hyde", "hyde"), ("Quattro", "quattro"), ("the laptop", "laptop"),
                             ("nates-laptop", "laptop"), ("Nate's laptop", "laptop"), ("mac", "mac-vm"),
                             ("the Mac VM", "mac-vm"), ("surface", "quattro"), ("toaster", None), ("", None)]:
            self.assertEqual(move.resolve(name), device, name)

    def test_folders(self):
        self.assertEqual(move.relative("/home/nate/benji/hub"), "benji/hub")
        self.assertEqual(move.relative("C:\\Users\\nqrma\\Documents\\x"), "Documents/x")
        self.assertEqual(move.relative("C:\\Users\\nqrma"), "")
        self.assertEqual(move.relative("/srv/data"), "")
        self.assertEqual(move.relative("/home/nate/../etc"), "")
        self.assertEqual(move.slug("/home/nate/benji-v2"), "-home-nate-benji-v2")
        self.assertEqual(move.slug("C:\\Users\\nqrma"), "C--Users-nqrma")

    def test_cwd_is_rewritten_and_the_rest_left_alone(self):
        lines = [json.dumps({"type": "user", "cwd": "C:\\Users\\nqrma", "message": {"content": "héllo"}},
                            ensure_ascii=False, separators=(",", ":")),
                 "not json", json.dumps({"type": "summary"})]
        out = move.rewrite_cwd("\n".join(lines).encode() + b"\n", "/home/nate").decode().split("\n")
        self.assertEqual(json.loads(out[0])["cwd"], "/home/nate")
        self.assertIn("héllo", out[0])
        self.assertEqual(out[1:], ["not json", lines[2], ""])


class MoveTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.projects = self.dir / "projects"
        self.hyde_home = self.dir / "hyde"
        self.quattro_home = self.dir / "quattro"
        for d in (self.projects, self.dir / "synced", self.dir / "sessions", self.hyde_home / "work",
                  self.quattro_home / "work"):
            d.mkdir(parents=True)
        fake = self.dir / "fake_claude.py"
        fake.write_text(FAKE)
        self.log = self.dir / "fake.log"
        w = chat.window()
        for patcher in [*(mock.patch.object(w.sessions, n, str(self.dir / n.lower()))
                          for n in ("INDEX", "MANAGERS", "OLD_MANAGERS", "FINISHED", "OLD_FINISHED")),
                        mock.patch.object(chat, "WINDOW_SETTINGS", self.dir / "window.json"),
                        mock.patch.dict(os.environ, {"FAKE_LOG": str(self.log)})]:
            patcher.start()
            self.addCleanup(patcher.stop)
        command = [sys.executable, str(fake)]
        self.quattro = FakeRemote(command)
        self.told = []
        self.service = chat.ChatService(
            projects=self.projects, synced=self.dir / "synced", live_dir=self.dir / "sessions",
            store=self.dir / "chat.json", settings=self.dir / "settings.json", publish=lambda: None,
            runners={"hyde": chat.HydeRunner(command=command, permission_mode="auto"), "quattro": self.quattro},
            mirrors={"store": self.dir / "mirror", "local_only": self.dir / "local-only.json",
                     "turns_log": self.dir / "turns.jsonl", "claim_wait": 1.0},
            window_extras={"muted": self.dir / "muted", "uploads": self.dir / "uploads",
                           "exchanges": self.dir / "exchanges", "log_turns": False},
            managers={"store": self.dir / "managers.json"})
        app = web.Application()
        chat.routes(app, self.service)
        self.mover = self.service.mover
        self.mover.ssh = lambda host: ["env", f"HOME={self.quattro_home}", "sh", "-c"]
        self.mover.home = self.hyde_home
        self.mover.tell = self.told.append
        self.mover.tell_after = 0
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.addAsyncCleanup(self.service.close_all)

    # helpers

    async def call(self, method, path, body=None, status=200):
        r = await self.client.request(method, BASE + path, json=body)
        data = await r.json()
        self.assertEqual(r.status, status, data)
        return data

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

    async def until(self, check, timeout=10):
        async with asyncio.timeout(timeout):
            while not check():
                await asyncio.sleep(0.01)

    def moves(self, events):
        return [d for e, d in events if e == "move"]

    def argvs(self):
        return [json.loads(l)["argv"] for l in self.log.read_text().splitlines() if '"argv"' in l]

    async def talked(self):
        """A conversation on hyde, in ~/work, that has had a turn, and its saved file."""
        c = await self.call("POST", "/conversations", {"folder": str(self.hyde_home / "work")}, 201)
        events, _ = await self.listen(f"/conversations/{c['id']}/stream")
        await self.call("POST", f"/conversations/{c['id']}/messages", {"text": "hello"}, 202)
        await self.until(lambda: any(e == "status" and d["status"] == "idle" for e, d in events[1:]))
        folder = str(self.hyde_home / "work")
        path = self.projects / move.slug(folder) / f"{c['id']}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "user", "cwd": folder, "uuid": "u1", "message": {"role": "user", "content": "hello"}}) + "\n")
        return c["id"], events, path

    async def done(self, events):
        await self.until(lambda: self.moves(events) and self.moves(events)[-1]["state"] != "running", 15)
        return self.moves(events)[-1]

    # asking

    async def test_unknown_same_and_unrunnable_devices(self):
        cid, _, _ = await self.talked()
        why = await self.call("POST", f"/conversations/{cid}/move", {"device": "toaster"}, 400)
        self.assertIn("hyde, quattro, laptop or mac-vm", why["error"])
        same = await self.call("POST", f"/conversations/{cid}/move", {"device": "hyde"})
        self.assertFalse(same["moved"])
        self.assertIn("already on hyde", same["note"])
        self.assertIn("Mac VM", (await self.call("POST", f"/conversations/{cid}/move", {"device": "mac"}, 409))["error"])
        self.assertIn("isn't open on laptop", (await self.call("POST", f"/conversations/{cid}/move", {"device": "the laptop"}, 409))["error"])
        self.quattro.why = "quattro isn't answering (asleep or off Tailscale)."
        self.assertIn("asleep", (await self.call("POST", f"/conversations/{cid}/move", {"device": "quattro"}, 503))["error"])

    # hyde <-> quattro

    async def test_hyde_to_quattro_copies_resumes_and_says_so(self):
        cid, events, path = await self.talked()
        got = await self.call("POST", f"/conversations/{cid}/move", {"device": "quattro"}, 202)
        self.assertEqual(got["job"]["to"], "quattro")
        later = await self.call("GET", f"/moves/{got['job']['id']}?wait=10&stage=wait")  # back as it moves on
        self.assertTrue(later["stage"] != "wait" or later["state"] != "running", later)
        job = await self.done(events)
        self.assertEqual(job["state"], "done", job)
        self.assertEqual([m["stage"] for m in self.moves(events)][-1], "ready")
        self.assertLessEqual({"wait", "save", "copy", "start"}, {m["stage"] for m in self.moves(events)})
        there = self.quattro_home / ".claude/projects" / move.slug(str(self.quattro_home / "work")) / f"{cid}.jsonl"
        self.assertEqual(json.loads(there.read_text())["cwd"], str(self.quattro_home / "work"))
        argv = self.argvs()[-1]
        self.assertEqual(argv[argv.index("--resume") + 1], cid)
        listed = next(c for c in await self.call("GET", "/conversations") if c["id"] == cid)
        self.assertEqual((listed["device"], listed["folder"]), ("quattro", str(self.quattro_home / "work")))
        detail = await self.call("GET", f"/conversations/{cid}")
        self.assertIn("Started on quattro", detail["messages"][-1]["text"])
        self.assertTrue(any(e == "reload" for e, _ in events))
        self.assertEqual(len(self.told), 1)
        # and it carries on there
        await self.call("POST", f"/conversations/{cid}/messages", {"text": "and again"}, 202)
        # a restarted hub still knows where it runs
        self.service.conversations.clear()
        self.assertEqual((await self.call("GET", f"/conversations/{cid}"))["device"], "quattro")

    async def test_nothing_to_copy_moves_at_once(self):
        c = await self.call("POST", "/conversations", {"folder": str(self.hyde_home / "work")}, 201)
        got = await self.call("POST", f"/conversations/{c['id']}/move", {"device": "quattro"})
        self.assertTrue(got["instant"])
        self.assertEqual(got["conversation"]["device"], "quattro")
        self.assertEqual(self.service.store[c["id"]]["device"], "quattro")

    async def test_the_same_file_there_moves_at_once(self):
        self.quattro_home = self.hyde_home  # one home, so the folder (and the file) is the same on both
        cid, events, path = await self.talked()
        there = self.hyde_home / ".claude/projects" / path.parent.name / path.name
        there.parent.mkdir(parents=True)
        there.write_bytes(path.read_bytes())
        got = await self.call("POST", f"/conversations/{cid}/move", {"device": "quattro"})
        self.assertTrue(got["instant"])
        self.assertEqual(self.moves(events), [])

    async def test_it_waits_for_the_reply_and_nothing_else_starts_meanwhile(self):
        cid, events, _ = await self.talked()
        await self.call("POST", f"/conversations/{cid}/messages", {"text": "slow"}, 202)
        await self.until(lambda: self.service.conversations[cid].busy)
        await self.call("POST", f"/conversations/{cid}/move", {"device": "quattro"}, 202)
        await self.until(lambda: self.moves(events) and self.moves(events)[-1]["stage"] == "wait")
        why = await self.call("POST", f"/conversations/{cid}/messages", {"text": "x"}, 409)
        self.assertIn("moving to quattro", why["error"])
        await self.call("POST", f"/conversations/{cid}/stop", {})
        self.assertEqual((await self.done(events))["state"], "done")

    async def test_a_failure_leaves_it_where_it_was(self):
        cid, events, _ = await self.talked()
        self.mover.ssh = lambda host: ["sh", "-c", "echo 'no space left' >&2; exit 1", "sh"]
        await self.call("POST", f"/conversations/{cid}/move", {"device": "quattro"}, 202)
        job = await self.done(events)
        self.assertEqual(job["state"], "failed")
        self.assertIn("no space left", job["error"])
        self.assertEqual(self.service.store[cid]["device"], "hyde")
        detail = await self.call("GET", f"/conversations/{cid}")
        self.assertEqual(detail["device"], "hyde")
        self.assertIn("still on hyde", detail["messages"][-1]["text"])
        await self.call("POST", f"/conversations/{cid}/messages", {"text": "still here?"}, 202)
        self.assertEqual((await self.call("GET", f"/conversations/{cid}/move"))["job"]["state"], "failed")

    async def test_claude_code_not_starting_puts_it_back(self):
        cid, events, _ = await self.talked()
        self.quattro.command = ["false"]
        await self.call("POST", f"/conversations/{cid}/move", {"device": "quattro"}, 202)
        job = await self.done(events)
        self.assertEqual((job["state"], job["stage"]), ("failed", "start"))
        self.assertEqual(self.service.conversations[cid].device, "hyde")
        self.assertEqual(self.service.store[cid]["device"], "hyde")

    # the laptop, through the hub

    async def laptop(self, script):
        """An app on the laptop: claims each command and does `script(command)`."""
        events, _ = await self.listen("/mirror/commands/stream?device=laptop")
        seen = []

        async def loop():
            while True:
                for e, d in list(events):
                    if e == "command" and d not in seen:
                        seen.append(d)
                        await self.client.post(f"{BASE}/mirror/commands/{d['command']}", json={})
                        asyncio.create_task(script(d))
                await asyncio.sleep(0.01)
        task = asyncio.create_task(loop())
        self.addCleanup(task.cancel)
        return seen

    async def test_into_the_laptop_app(self):
        cid, events, path = await self.talked()
        got = {}

        async def adopt(c):
            r = await self.client.get(f"{BASE}/moves/{c['job']}/transcript")
            got["file"], got["command"] = await r.read(), c
            await self.call("POST", f"/moves/{c['job']}/stage", {"stage": "start"})
            await self.call("POST", f"/moves/{c['job']}/stage", {"stage": "ready", "folder": "C:\\Users\\nqrma\\work"})
        await self.laptop(adopt)
        await self.call("POST", f"/conversations/{cid}/move", {"device": "laptop"}, 202)
        job = await self.done(events)
        self.assertEqual(job["state"], "done", job)
        c = got["command"]
        self.assertEqual((c["type"], c["rel"], c["transcript"], c["from"]), ("move_in", "work", True, "hyde"))
        self.assertEqual(got["file"], path.read_bytes())
        self.assertNotIn(cid, self.service.store)
        detail = await self.call("GET", f"/conversations/{cid}")
        self.assertEqual((detail["device"], detail.get("mirror")), ("laptop", True))
        self.assertEqual(detail["messages"][0]["text"], "hello")
        # the app's own copy takes over from here
        await self.call("PUT", f"/mirror/{cid}", {"device": "laptop", "epoch": "e1", "v": 3, "title": "hello",
                                                  "folder": "C:\\Users\\nqrma\\work", "status": "idle", "messages": []})

    async def test_out_of_the_laptop_app(self):
        cid = "11111111-2222-4333-8444-555555555555"
        await self.call("PUT", f"/mirror/{cid}", {
            "device": "laptop", "epoch": "e1", "v": 2, "title": "tidy the resume", "folder": "C:\\Users\\nqrma\\work",
            "status": "idle", "messages": [{"id": "u1", "role": "user", "text": "tidy the resume", "t": 1}]})
        record = json.dumps({"type": "user", "cwd": "C:\\Users\\nqrma\\work", "uuid": "u1",
                             "message": {"role": "user", "content": "tidy the resume " + "x" * 100}}) + "\n"

        async def hand_over(c):
            await self.call("POST", f"/moves/{c['job']}/stage", {"stage": "save"})
            half = len(record) // 2
            await self.call("POST", f"/moves/{c['job']}/transcript", {"part": 0, "text": record[:half]})
            await self.call("POST", f"/moves/{c['job']}/transcript", {"part": 1, "text": record[half:], "last": True,
                                                                      "folder": "C:\\Users\\nqrma\\work", "exists": True})
        seen = await self.laptop(hand_over)
        events, _ = await self.listen(f"/conversations/{cid}/stream")
        got = await self.call("POST", f"/conversations/{cid}/move", {"device": "hyde"}, 202)
        waited = await self.call("GET", f"/moves/{got['job']['id']}?wait=10")
        self.assertEqual(waited["state"], "done", waited)
        self.assertEqual(seen[0]["type"], "move_out")
        path = self.projects / move.slug(str(self.hyde_home / "work")) / f"{cid}.jsonl"
        self.assertEqual(json.loads(path.read_text())["cwd"], str(self.hyde_home / "work"))
        self.assertNotIn(cid, self.service.mirrors.meta)
        self.assertEqual(self.service.store[cid]["device"], "hyde")
        argv = self.argvs()[-1]
        self.assertEqual(argv[argv.index("--resume") + 1], cid)
        detail = await self.call("GET", f"/conversations/{cid}")
        self.assertEqual(detail["device"], "hyde")
        self.assertIn("Started on hyde", detail["messages"][-1]["text"])
        # the laptop app's copy can't take it back
        await self.call("PUT", f"/mirror/{cid}", {"device": "laptop", "epoch": "e2", "v": 1, "messages": []}, 409)

    async def test_any_device_with_the_app_open_can_take_it(self):
        cid, events, _ = await self.talked()
        await self.listen("/mirror/commands/stream?device=garage-pc")
        self.assertEqual(move.resolve("garage-pc"), None)
        r = await self.client.post(f"{BASE}/conversations/{cid}/move", json={"device": "Garage PC"})
        self.assertNotEqual(r.status, 400, await r.text())

    async def test_the_app_can_say_it_failed(self):
        cid, events, _ = await self.talked()

        async def refuse(c):
            await self.call("POST", f"/moves/{c['job']}/stage", {"error": "Claude Code isn't installed on laptop."})
        await self.laptop(refuse)
        await self.call("POST", f"/conversations/{cid}/move", {"device": "laptop"}, 202)
        job = await self.done(events)
        self.assertEqual(job["state"], "failed")
        self.assertIn("isn't installed", job["error"])
        self.assertEqual(self.service.store[cid]["device"], "hyde")
        await self.call("POST", f"/conversations/{cid}/messages", {"text": "here?"}, 202)


if __name__ == "__main__":
    unittest.main()
