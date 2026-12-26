"""The Panel's API through the hub, for the app's native Panel pages (API.md "The Panel pages").

`/api/v2/panel/<path>` is forwarded to the Panel's own `/api/<path>` on 127.0.0.1, with the
Panel's token added on hyde. Any method, the query string and the JSON body go through as they
are, and the Panel's status and `{"error"}` come back unchanged. Server-sent events and audio are
streamed, so the live log, the retrain output and the light keep working.

Why a proxy and not the Panel's functions imported into the hub: the Panel process holds live
state that must exist once. Its voice-hooks connection (the light, the mic level, mute), the
wake-word recorder, the retrain and sign-in jobs, the power and plan samplers, and the watcher
that posts in #benji when Benji is down. Imported here, they would run twice. Through the proxy
the app and the browser Panel see the same jobs and recordings.

`GET /api/v2/panel` (no path) is still the browser login URL, in server.py.
"""

import asyncio
import logging
import time

import aiohttp
from aiohttp import web

from benji.panel import server as panel

log = logging.getLogger("benji.hub.panel")

PREFIX = "/api/v2/panel/"
BASE = web.AppKey("panel_base", str)          # e.g. http://127.0.0.1:8767
TOKEN = web.AppKey("panel_token", object)     # () -> the Panel's token
SESSION = web.AppKey("panel_session", object)  # aiohttp.ClientSession, made at startup

TIMEOUT_SECONDS = 330  # longest ordinary call: working out wake thresholds, a health scan, a restart
CONNECT_SECONDS = 3
COMPRESS_OVER = 8192
TOKEN_SECONDS = 60  # the token file is read again after this, in case the Panel made a new one
# Request headers passed on to the Panel; everything else (the hub's token, cookies) stays here.
FORWARD_IN = ("Content-Type", "Accept", "Range", "Last-Event-ID")
# Response headers passed back.
FORWARD_OUT = ("Content-Type", "Content-Range", "Accept-Ranges", "Cache-Control", "Content-Disposition")
STREAMED = ("text/event-stream", "audio/", "application/octet-stream")
DOWN = ("The Panel on hyde isn't answering (benji-panel.service, port {port}), so this page can't "
        "load. It's usually back within a minute of a restart; if not, check its log with "
        "journalctl --user -u benji-panel.")
SLOW = "The Panel took too long to answer that. It may still finish: reload the page in a minute."


class _Token:
    """The Panel's token from its file, cached for a minute."""

    def __init__(self):
        self.value, self.read = None, 0.0

    def __call__(self):
        if self.value is None or time.monotonic() - self.read > TOKEN_SECONDS:
            self.value, self.read = panel.load_token(), time.monotonic()
        return self.value


def _bad_path(path):
    parts = path.split("/")
    return not path or path.startswith("/") or "\\" in path or any(p in ("", ".", "..") for p in parts)


async def proxy(request):
    path = request.match_info["path"]
    if _bad_path(path):
        raise panel.Fail(404, "Nothing at that Panel path.")
    app = request.app
    headers = {k: request.headers[k] for k in FORWARD_IN if k in request.headers}
    headers["Authorization"] = f"Bearer {await asyncio.to_thread(app[TOKEN])}"
    headers["Accept-Encoding"] = "identity"  # localhost: the hub compresses for the network itself
    body = await request.read() if request.can_read_body else None
    if request.method == "POST" and not body:  # the Panel wants a JSON body even when empty
        headers["Content-Type"], body = "application/json", b"{}"
    url = f"{app[BASE]}/api/{path}"
    if request.query_string:
        url += f"?{request.query_string}"
    session = app[SESSION]
    try:
        upstream = await asyncio.wait_for(
            session.request(request.method, url, headers=headers, data=body, allow_redirects=False),
            TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        raise panel.Fail(504, SLOW) from None
    except (aiohttp.ClientError, OSError) as e:
        log.info("panel %s %s: %s", request.method, path, e)
        raise panel.Fail(502, DOWN.format(port=app[BASE].rsplit(":", 1)[-1])) from None
    try:
        kind = upstream.headers.get("Content-Type", "")
        out = {k: upstream.headers[k] for k in FORWARD_OUT if k in upstream.headers}
        if kind.startswith(STREAMED):
            return await _stream(request, upstream, out)
        data = await asyncio.wait_for(upstream.read(), TIMEOUT_SECONDS)
        response = web.Response(status=upstream.status, body=data, headers=out)
        if (len(data) > COMPRESS_OVER and kind.startswith("application/json")
                and "gzip" in request.headers.get("Accept-Encoding", "")):
            response.enable_compression(web.ContentCoding.gzip)
        return response
    except asyncio.TimeoutError:
        raise panel.Fail(504, SLOW) from None
    finally:
        upstream.release()


async def _stream(request, upstream, headers):
    """Pass a stream through as it comes: SSE (the light, the log, a retrain) and audio."""
    if "text/event-stream" in headers.get("Content-Type", ""):
        headers["X-Accel-Buffering"] = "no"
    if upstream.content_length is not None:
        headers["Content-Length"] = str(upstream.content_length)
    response = web.StreamResponse(status=upstream.status, headers=headers)
    await response.prepare(request)
    try:
        async for chunk in upstream.content.iter_any():
            await response.write(chunk)
        await response.write_eof()
    except (ConnectionResetError, aiohttp.ClientError, asyncio.TimeoutError):
        pass  # the app went away, or the Panel did: either way the stream is over
    return response


async def _open(app):
    timeout = aiohttp.ClientTimeout(total=None, connect=CONNECT_SECONDS, sock_read=None)
    app[SESSION] = aiohttp.ClientSession(timeout=timeout, auto_decompress=False)


async def _close(app):
    session = app.get(SESSION)
    if session is not None:
        await session.close()


def routes(app, base=None, token=None):
    """Mount the proxy. `base` and `token` are for tests; by default the Panel on this machine."""
    app[BASE] = (base or f"http://{panel.LOCALHOST}:{panel.port()}").rstrip("/")
    app[TOKEN] = token or _Token()
    app.on_startup.append(_open)
    app.on_cleanup.append(_close)
    app.router.add_route("*", PREFIX + "{path:.+}", proxy)


def url_token_ok(path):
    """Panel paths a browser opens without headers (the light's events, audio), so the hub's
    token may come in ?token= there, as on /stream."""
    return path.startswith(PREFIX) and (path == PREFIX + "events" or path.endswith("/audio"))
