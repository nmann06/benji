"""benji/hub/server.py and bus.py: auth, CORS, the State, its stream, approvals (no polling)."""

import asyncio
import json
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from benji.hub import bus, sections, server, tasks

TOKEN = "test-token-123"


def run(coro):
    return asyncio.run(coro)


async def client():
    c = TestClient(TestServer(server.create_app(TOKEN, poll=False)))
    await c.start_server()
    bus.bind(asyncio.get_running_loop())
    return c


class HubServer(unittest.TestCase):
    def setUp(self):
        bus.reset()

    def tearDown(self):
        bus.reset()

    def test_ping_needs_no_token_and_allows_any_origin(self):
        async def go():
            c = await client()
            try:
                r = await c.get("/api/v2/ping")
                self.assertEqual(r.status, 200)
                self.assertTrue((await r.json())["ok"])
                self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), "*")
            finally:
                await c.close()
        run(go())

    def test_the_app_page_is_served_without_a_token(self):
        async def go():
            c = await client()
            try:
                r = await c.get("/")
                if server.APP_PAGE.exists():
                    self.assertEqual(r.status, 200)
                    self.assertIn("text/html", r.headers.get("Content-Type", ""))
                else:
                    self.assertEqual(r.status, 404)
            finally:
                await c.close()
        run(go())

    def test_state_needs_the_token(self):
        async def go():
            c = await client()
            try:
                r = await c.get("/api/v2/state")
                self.assertEqual(r.status, 401)
                self.assertIn("error", await r.json())
                r = await c.get("/api/v2/state", headers={"Authorization": "Bearer wrong"})
                self.assertEqual(r.status, 401)
                # the URL token is only for streams, where browsers can't set headers
                r = await c.get(f"/api/v2/state?token={TOKEN}")
                self.assertEqual(r.status, 401)
                r = await c.get("/api/v2/state", headers={"Authorization": f"Bearer {TOKEN}"})
                self.assertEqual(r.status, 200)
                body = await r.json()
                for name in bus.SECTIONS:
                    self.assertIn(name, body)
                self.assertIn("generated", body)
            finally:
                await c.close()
        run(go())

    def test_preflight_is_answered_without_a_token(self):
        async def go():
            c = await client()
            try:
                r = await c.options("/api/v2/state", headers={"Origin": "tauri://localhost",
                                                              "Access-Control-Request-Method": "GET"})
                self.assertEqual(r.status, 204)
                self.assertIn("Authorization", r.headers.get("Access-Control-Allow-Headers", ""))
            finally:
                await c.close()
        run(go())

    def test_stream_sends_state_then_changed_sections_only(self):
        async def go():
            c = await client()
            try:
                r = await c.get(f"/api/v2/stream?token={TOKEN}")
                self.assertEqual(r.status, 200)

                async def event():
                    kind = data = None
                    while True:
                        line = (await r.content.readline()).decode().rstrip("\n")
                        if line.startswith("event: "):
                            kind = line[7:]
                        elif line.startswith("data: "):
                            data = json.loads(line[6:])
                        elif line == "" and kind:
                            return kind, data

                kind, data = await asyncio.wait_for(event(), 5)
                self.assertEqual(kind, "state")
                self.assertIn("devices", data)
                devices = [{"name": "hyde", "up": True}]
                self.assertTrue(bus.publish("devices", devices))
                self.assertFalse(bus.publish("devices", devices))  # no change, no push
                bus.publish("log", [{"t": 1, "via": "window", "text": "hi"}])
                kind, data = await asyncio.wait_for(event(), 5)
                self.assertEqual((kind, data["name"], data["data"]), ("section", "devices", devices))
                kind, data = await asyncio.wait_for(event(), 5)
                self.assertEqual(data["name"], "log")
                r.close()
            finally:
                await c.close()
        run(go())

    def test_approvals_check_the_body_and_say_when_nothing_waits(self):
        async def go():
            c = await client()
            auth = {"Authorization": f"Bearer {TOKEN}"}
            try:
                r = await c.post("/api/v2/approvals/x", json={"allow": "yes"}, headers=auth)
                self.assertEqual(r.status, 400)
                with mock.patch.object(tasks, "asking", return_value=[]):
                    r = await c.post("/api/v2/approvals/nope", json={"allow": True}, headers=auth)
                self.assertEqual(r.status, 404)
                self.assertIn("error", await r.json())
            finally:
                await c.close()
        run(go())

    def test_tasks_refuse_a_bad_request(self):
        async def go():
            c = await client()
            auth = {"Authorization": f"Bearer {TOKEN}"}
            try:
                r = await c.post("/api/v2/tasks", json={"request": "", "computer": "hyde"}, headers=auth)
                self.assertGreaterEqual(r.status, 400)
                self.assertIn("error", await r.json())
            finally:
                await c.close()
        run(go())


class Offsets(unittest.TestCase):
    def test_offsets_come_from_hydes_tzdata_and_skip_unknown_zones(self):
        got = sections.offsets("America/Toronto", "Not/AZone")
        self.assertEqual(set(got), {"America/Toronto"})
        self.assertIn(got["America/Toronto"], (-18000, -14400))  # EST or EDT

    def test_default_state_has_every_field(self):
        state = bus.defaults()
        self.assertLessEqual(set(bus.SECTIONS), set(state))
        self.assertIn("offsets", state["now"])


if __name__ == "__main__":
    unittest.main()
