"""The hub's HTTP server (~/benji-v2/API.md): the State, its stream, approvals, tasks and the
panel link, on port 8770 at 127.0.0.1 and hyde's Tailscale address only. Auth, errors and
listening follow benji/panel/server.py, whose helpers it uses."""

import asyncio
import hmac
import json
import logging
import os
import socket
import sys
import time
from datetime import datetime
from urllib.parse import quote

from aiohttp import web

from benji import settings
from benji.hub import bus, device_map, devices, logins, panel_proxy, poller, sections, stop_at, tasks
from benji.panel import server as panel

log = logging.getLogger("benji.hub")

PORT = 8770
LOCALHOST = "127.0.0.1"
TOKEN_FILE = settings.ROOT / "data" / "hub" / "token"
PING_SECONDS = 15
FIRST_NOW_SECONDS = 8  # at startup, how long the calendar waits to know the owner's time zone
PANEL_ADDRESS = "100.71.163.55"  # the panel's Tailscale address, if Tailscale can't say

TOKEN = web.AppKey("token", str)
POLLERS = web.AppKey("pollers", dict)
EXECUTOR = web.AppKey("executor", object)
RUNNING = web.AppKey("running", list)

OPEN = {"/api/v2/ping"}  # no token needed
CORS = {"Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Headers": "Authorization, Content-Type",
        "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
        "Access-Control-Max-Age": "600"}


Fail = panel.Fail
_error = panel._error


def load_token(path=None):
    """The hub's token, made at first start (owner only): data/hub/token."""
    path = path or TOKEN_FILE
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return panel.load_token(path)


def _authorized(request):
    token = request.app[TOKEN].encode()
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer ") and hmac.compare_digest(header[7:].encode(), token):
        return True
    # Browsers can't set headers on EventSource, WebSocket or <audio>: the token comes in the URL.
    if (request.path.endswith("/stream") or request.headers.get("Upgrade", "").lower() == "websocket"
            or panel_proxy.url_token_ok(request.path)):
        return hmac.compare_digest(request.query.get("token", "").encode(), token)
    return False


@web.middleware
async def guard(request, handler):
    """CORS preflights, the token, JSON POST bodies, and every failure as {"error": ...}."""
    try:
        if request.method == "OPTIONS":
            headers = dict(CORS)
            if request.headers.get("Access-Control-Request-Private-Network") == "true":
                headers["Access-Control-Allow-Private-Network"] = "true"
            return web.Response(status=204, headers=headers)
        if request.path.startswith("/api/") and request.path not in OPEN and not _authorized(request):
            return _error(401, "Not signed in: this needs the hub's token.")
        if (request.method in ("POST", "PUT", "PATCH") and request.content_length
                and request.content_type != "application/json"):
            return _error(415, "Send this as application/json.")
        return await handler(request)
    except Fail as e:
        return _error(e.status, e.message)
    except tasks.Refused as e:
        return _error(e.status, str(e))
    except web.HTTPException as e:
        if e.status < 400:
            raise
        reason = {404: "Nothing here: see API.md for the hub's endpoints.",
                  405: "That method isn't allowed here."}.get(e.status, e.reason)
        return _error(e.status, reason)
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    except Exception:
        log.exception("%s %s failed", request.method, request.path)
        return _error(500, "Something went wrong in the hub: see its log (journalctl --user -u benji-hub).")


async def _cors_headers(request, response):
    for key in ("Access-Control-Allow-Origin",):
        response.headers.setdefault(key, CORS[key])


# Endpoints ---------------------------------------------------------------------------------

APP_PAGE = settings.ROOT.parent / "benji-v2" / "dist" / "index.html"


async def app_page(request):
    """The app itself, for a browser on any tailnet device: the v2 UI's single-file build. It
    holds no secrets (the token comes in ?token= once and is kept by the browser); read on every
    request, so a new build shows on the next reload."""
    if not APP_PAGE.exists():
        raise Fail(404, "The app isn't built on hyde: run npm run build in ~/benji-v2.")
    return web.FileResponse(APP_PAGE, headers={"Cache-Control": "no-cache"})


async def ping(request):
    return web.json_response({"ok": True, "host": socket.gethostname(), "time": int(time.time())})


async def state(request):
    return web.json_response(bus.snapshot())


def _event(kind, data):
    return f"event: {kind}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


async def stream(request):
    queue = bus.subscribe()
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream",
                                           "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    try:
        await response.prepare(request)
        await response.write(_event("state", bus.snapshot()))
        while True:
            try:
                message = await asyncio.wait_for(queue.get(), PING_SECONDS)
            except asyncio.TimeoutError:
                await response.write(_event("ping", {"t": int(time.time())}))
                continue
            if message is None:  # shutting down
                break
            if message is bus.RESYNC:
                await response.write(_event("state", bus.snapshot()))
            else:
                await response.write(_event("section", message))
    except (ConnectionResetError, ConnectionError):
        pass
    finally:
        bus.unsubscribe(queue)
    return response


async def approve(request):
    body = await panel._body(request)
    if not isinstance(body.get("allow"), bool):
        raise Fail(400, '"allow" must be true or false.')
    which = request.match_info["id"]
    chat = sys.modules.get("benji.hub.chat")  # a chat conversation's permission request
    if chat is not None and hasattr(chat, "answer") and await chat.answer(which, body["allow"]):
        _poke(request.app, "needs_you", delay=0)
        return web.json_response({"ok": True})
    asked = {e["session_id"]: e for e in await asyncio.to_thread(tasks.asking)}
    if which not in asked:
        raise Fail(404, "There's no permission request waiting with that id: it may have been "
                        "answered or have timed out.")
    # The laptop's link takes one answer, its owner's, in the dialog on its own screen
    # (benji_code/laptop_link.py start_local_task); nothing on hyde can answer it yet.
    raise Fail(501, "This can't be answered from the hub yet: the laptop asks in its own dialog, "
                    "so answer it there (Allow or Don't allow).")


async def start_task(request):
    body = await panel._body(request)
    request_text = body.get("request")
    if not isinstance(request_text, str) or not request_text.strip():
        raise Fail(400, '"request" must be the task, as text.')
    computer = body.get("computer", "hyde")
    name = body.get("name") or ""
    if not isinstance(computer, str) or not isinstance(name, str):
        raise Fail(400, '"computer" and "name" must be text.')
    started = await asyncio.to_thread(tasks.start, request_text, computer, name)
    _poke(request.app, "running", "needs_you", "log")
    return web.json_response(started, status=202 if started.get("waiting") else 200)


async def panel_link(request):
    token = await asyncio.to_thread(panel.load_token)
    address = await panel.tailscale_ip() or PANEL_ADDRESS
    return web.json_response({"url": f"http://{address}:{panel.port()}/login?token={quote(token)}"})


# Polling -----------------------------------------------------------------------------------

def _day_start():
    tz = sections._owner_tz()
    return datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _finished():
    return tasks.finished(_day_start(), [r["id"] for r in bus.get("running") or []])


def pollers():
    """Each section with how often it's read (seconds)."""
    return {s.name: s for s in [
        poller.Section("now", sections.now, 60),
        poller.Section("running", tasks.running, 3),
        poller.Section("needs_you", sections.needs_you, 5),
        poller.Section("devices", devices.devices, 15),
        poller.Section("service", sections.service, 15),
        poller.Section("log", sections.log_items, 10),
        poller.Section("finished", _finished, 30),
        poller.Section("plans", sections.plans, 60),
        poller.Section("calendar", sections.calendar, 300, timeout=90),
    ]}


def _poke(app, *names, delay=0.5):
    """Read these sections again soon (something just changed them)."""
    async def again():
        await asyncio.sleep(delay)
        for name in names:
            section = app[POLLERS].get(name)
            if section:
                await section.once(app[EXECUTOR])
    task = asyncio.create_task(again())
    app[RUNNING].append(task)
    task.add_done_callback(lambda t: t in app[RUNNING] and app[RUNNING].remove(t))


async def _start(app):
    bus.bind(asyncio.get_running_loop())
    app[EXECUTOR] = poller.executor()
    found = app[POLLERS] = pollers()
    bus.set_refresher(lambda name: _poke(app, name))

    async def run_all():
        try:  # the owner's time zone first: the calendar's days and "today" go by it
            await asyncio.wait_for(found["now"].once(app[EXECUTOR]), FIRST_NOW_SECONDS)
        except asyncio.TimeoutError:
            pass
        for section in found.values():
            app[RUNNING].append(asyncio.create_task(section.run(app[EXECUTOR])))
    app[RUNNING].append(asyncio.create_task(run_all()))


async def _shutdown(app):
    bus.close()


async def _cleanup(app):
    for task in list(app[RUNNING]):
        task.cancel()
    await asyncio.gather(*app[RUNNING], return_exceptions=True)
    executor = app.get(EXECUTOR)
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


def _optional(app):
    """The other parts' modules, when they're there: chat's routes; plans is read by sections."""
    try:
        from benji.hub import chat
    except ImportError as e:
        log.info("chat isn't mounted (%s)", e)
        return
    except Exception:  # noqa: BLE001: a broken chat.py mustn't stop the hub
        log.exception("chat.py failed to load: not mounted")
        return
    try:
        chat.routes(app)
        log.info("chat mounted")
    except Exception:  # noqa: BLE001
        log.exception("chat.routes() failed: not mounted")


def create_app(token, poll=True):
    # 48 MB: chat attachments (images, files) come base64 in the message body (chat_window.MAX_UPLOAD)
    app = web.Application(middlewares=[guard], client_max_size=48 * 1024 * 1024)
    app[TOKEN], app[RUNNING], app[POLLERS] = token, [], {}
    app.on_response_prepare.append(_cors_headers)
    if poll:
        app.on_startup.append(_start)
    app.on_shutdown.append(_shutdown)
    app.on_cleanup.append(_cleanup)
    r = app.router
    r.add_get("/", app_page)
    r.add_get("/api/v2/ping", ping)
    r.add_get("/api/v2/state", state)
    r.add_get("/api/v2/stream", stream)
    r.add_post("/api/v2/approvals/{id}", approve)
    r.add_post("/api/v2/tasks", start_task)
    r.add_get("/api/v2/panel", panel_link)
    device_map.routes(app)
    panel_proxy.routes(app)
    stop_at.routes(app, sync=poll)
    logins.routes(app, poll=poll)
    _optional(app)
    return app


def port():
    try:
        return int(os.getenv("HUB_PORT") or PORT)
    except ValueError:
        return PORT


async def _listen_on_tailscale(runner, at):
    """Listen on the Tailscale address once there is one (Tailscale may start after the hub)."""
    while True:
        address = await panel.tailscale_ip()
        if address:
            try:
                await web.TCPSite(runner, address, at).start()
                log.info("listening on %s:%d", address, at)
                return
            except OSError as e:
                log.warning("couldn't listen on %s:%d: %s", address, at, e)
        await asyncio.sleep(panel.TAILSCALE_RETRY_SECONDS)


async def serve():
    runner = web.AppRunner(create_app(load_token()), access_log=None, shutdown_timeout=2.0)
    await runner.setup()
    at = port()
    try:
        await web.TCPSite(runner, LOCALHOST, at).start()
        log.info("listening on %s:%d", LOCALHOST, at)
        await _listen_on_tailscale(runner, at)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
