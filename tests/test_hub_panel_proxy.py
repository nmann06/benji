"""benji/hub/panel_proxy.py: the Panel's API through the hub, against a stand-in Panel."""

import asyncio
import json
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from benji.hub import bus, server

TOKEN = "hub-token-123"
PANEL_TOKEN = "panel-token-456"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def run(coro):
    return asyncio.run(coro)


def fake_panel(seen):
    """A Panel that checks its own token and records what reached it."""

    @web.middleware
    async def guard(request, handler):
        if request.headers.get("Authorization") != f"Bearer {PANEL_TOKEN}":
            return web.json_response({"error": "Not signed in: this needs the panel's token."}, status=401)
        if request.method == "POST" and request.content_type != "application/json":
            return web.json_response({"error": "Send this as application/json."}, status=415)
        return await handler(request)

    async def status(request):
        seen.append(("GET", request.path_qs, None, dict(request.headers)))
        return web.json_response({"service": "active", "hooks_live": True})

    async def settings(request):
        body = await request.text()
        seen.append((request.method, request.path_qs, body, dict(request.headers)))
        if request.method == "POST":
            data = json.loads(body)
            if data.get("key") == "NOPE":
                return web.json_response({"error": "There's no setting called NOPE."}, status=400)
            return web.json_response({"message": "Saved.", "restart": True})
        return web.json_response({"settings": [], "categories": []})

    async def scan(request):
        seen.append(("POST", request.path_qs, await request.text(), dict(request.headers)))
        return web.json_response({"saved": None, "scanning": True, "every": 600})

    async def delete(request):
        seen.append(("DELETE", request.path_qs, None, dict(request.headers)))
        return web.json_response({"message": "Deleted."})

    async def big(request):
        return web.json_response({"reports": [{"id": str(i), "note": "x" * 50} for i in range(400)]})

    async def audio(request):
        return web.Response(body=b"RIFF" + b"\0" * 2000, headers={"Content-Type": "audio/wav"})

    async def events(request):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(b'data: {"type": "hooks", "live": true}\n\n')
        await response.write(b'data: {"type": "state", "state": "idle"}\n\n')
        return response

    async def login(request):
        seen.append(("GET", request.path_qs, None, {}))
        return web.Response(text="login page")

    app = web.Application(middlewares=[guard])
    app.router.add_get("/api/status", status)
    app.router.add_route("*", "/api/settings", settings)
    app.router.add_post("/api/health/scan", scan)
    app.router.add_delete("/api/reports/{id}", delete)
    app.router.add_get("/api/reports", big)
    app.router.add_get("/api/voice/{id}/audio", audio)
    app.router.add_get("/api/events", events)
    app.router.add_get("/login", login)
    return app


class PanelProxy(unittest.TestCase):
    def setUp(self):
        bus.reset()

    def tearDown(self):
        bus.reset()

    async def clients(self, seen, panel_up=True):
        """(hub client, panel server or None). The hub is pointed at the stand-in Panel."""
        panel = None
        if panel_up:
            panel = TestServer(fake_panel(seen))
            await panel.start_server()
            base = str(panel.make_url("")).rstrip("/")
        else:
            base = "http://127.0.0.1:9"  # nothing listens there
        app = server.create_app(TOKEN, poll=False)
        from benji.hub import panel_proxy
        app[panel_proxy.BASE] = base
        app[panel_proxy.TOKEN] = lambda: PANEL_TOKEN
        hub = TestClient(TestServer(app))
        await hub.start_server()
        bus.bind(asyncio.get_running_loop())
        return hub, panel

    async def close(self, hub, panel):
        await hub.close()
        if panel:
            await panel.close()

    def test_needs_the_hub_token_and_sends_the_panels_own(self):
        async def go():
            seen = []
            hub, panel = await self.clients(seen)
            try:
                r = await hub.get("/api/v2/panel/status")
                self.assertEqual(r.status, 401)
                r = await hub.get(f"/api/v2/panel/status?token={TOKEN}")
                self.assertEqual(r.status, 401)  # URL tokens only for events and audio
                self.assertEqual(seen, [])
                r = await hub.get("/api/v2/panel/status", headers=AUTH)
                self.assertEqual(r.status, 200)
                self.assertEqual((await r.json())["service"], "active")
                self.assertEqual(seen[0][3]["Authorization"], f"Bearer {PANEL_TOKEN}")
                self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), "*")
            finally:
                await self.close(hub, panel)
        run(go())

    def test_writes_pass_through_with_body_query_and_errors(self):
        async def go():
            seen = []
            hub, panel = await self.clients(seen)
            try:
                r = await hub.post("/api/v2/panel/settings?x=1", headers=AUTH,
                                   json={"key": "WAKE", "value": "0.5"})
                self.assertEqual(r.status, 200)
                self.assertEqual(await r.json(), {"message": "Saved.", "restart": True})
                method, path, body, _ = seen[-1]
                self.assertEqual((method, path), ("POST", "/api/settings?x=1"))
                self.assertEqual(json.loads(body), {"key": "WAKE", "value": "0.5"})
                # the Panel's own refusal comes back as it was
                r = await hub.post("/api/v2/panel/settings", headers=AUTH, json={"key": "NOPE", "value": ""})
                self.assertEqual(r.status, 400)
                self.assertEqual(await r.json(), {"error": "There's no setting called NOPE."})
                r = await hub.delete("/api/v2/panel/reports/abc", headers=AUTH)
                self.assertEqual(r.status, 200)
                self.assertEqual(seen[-1][:2], ("DELETE", "/api/reports/abc"))
            finally:
                await self.close(hub, panel)
        run(go())

    def test_an_empty_post_reaches_the_panel_as_json(self):
        async def go():
            seen = []
            hub, panel = await self.clients(seen)
            try:
                r = await hub.post("/api/v2/panel/health/scan", headers=AUTH)
                self.assertEqual(r.status, 200)
                self.assertTrue((await r.json())["scanning"])
                self.assertEqual(seen[-1][2], "{}")
            finally:
                await self.close(hub, panel)
        run(go())

    def test_only_the_panels_api_is_reachable(self):
        async def go():
            seen = []
            hub, panel = await self.clients(seen)
            try:
                for path in ("/api/v2/panel/../login", "/api/v2/panel/a//b", "/api/v2/panel/%2e%2e/login"):
                    r = await hub.get(path, headers=AUTH)
                    self.assertIn(r.status, (404,), path)
                    self.assertIn("error", await r.json())
                r = await hub.get("/api/v2/panel/nothing-here", headers=AUTH)
                self.assertEqual(r.status, 404)  # the stand-in's 404 for /api/nothing-here
                self.assertFalse(any("login" in s[1] for s in seen))
            finally:
                await self.close(hub, panel)
        run(go())

    def test_large_json_is_gzipped_for_the_network(self):
        async def go():
            seen = []
            hub, panel = await self.clients(seen)
            try:
                r = await hub.get("/api/v2/panel/reports", headers={**AUTH, "Accept-Encoding": "gzip"})
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
                self.assertEqual(len((await r.json())["reports"]), 400)
            finally:
                await self.close(hub, panel)
        run(go())

    def test_audio_and_events_stream_and_take_a_url_token(self):
        async def go():
            seen = []
            hub, panel = await self.clients(seen)
            try:
                r = await hub.get(f"/api/v2/panel/voice/x1/audio?token={TOKEN}")
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers["Content-Type"], "audio/wav")
                self.assertEqual(len(await r.read()), 2004)
                r = await hub.get("/api/v2/panel/voice/x1/audio?token=wrong")
                self.assertEqual(r.status, 401)
                r = await hub.get(f"/api/v2/panel/events?token={TOKEN}")
                self.assertEqual(r.status, 200)
                self.assertIn("text/event-stream", r.headers["Content-Type"])
                text = (await r.read()).decode()
                self.assertIn('"hooks"', text)
                self.assertIn('"idle"', text)
            finally:
                await self.close(hub, panel)
        run(go())

    def test_a_panel_that_is_down_says_so(self):
        async def go():
            hub, panel = await self.clients([], panel_up=False)
            try:
                r = await hub.get("/api/v2/panel/status", headers=AUTH)
                self.assertEqual(r.status, 502)
                self.assertIn("benji-panel", (await r.json())["error"])
            finally:
                await self.close(hub, panel)
        run(go())

    def test_the_browser_login_link_is_still_there(self):
        from benji.hub import panel_proxy
        self.assertTrue(panel_proxy.url_token_ok("/api/v2/panel/events"))
        self.assertTrue(panel_proxy.url_token_ok("/api/v2/panel/wake/cuts/a/audio"))
        self.assertFalse(panel_proxy.url_token_ok("/api/v2/panel/settings"))
        self.assertFalse(panel_proxy.url_token_ok("/api/v2/state"))
        routes = {(r.method, r.resource.canonical) for r in server.create_app(TOKEN, poll=False).router.routes()}
        self.assertIn(("GET", "/api/v2/panel"), routes)


if __name__ == "__main__":
    unittest.main()
