"""The global stop-at (~/benji-v2/API.md): one /stopat, set from the app or from any Benji window,
that every Benji follows: the windows and their threads on hyde, the laptop and quattro, and the
chats the hub runs for the app.

The value is hyde's ~/.claude/benji-window.json "stop_at", in the exact format the window's
stopat.StopAt reads and writes (~/benji-wrapper/benji_code/stopat.py), so a window's /stopat and
the app show and change the same thing. Windows on hyde take it on at their next usage reading
(about a minute). Other computers get it through ~/benji-wrapper/benji_code/stopat_sync.py:

- quattro: the hub sends it over ssh whenever hyde's value differs from what quattro last got,
  and tries again every RETRY seconds while quattro is asleep. A Benji window there also takes it
  from hyde when it opens and every two minutes after.
- the laptop: hyde can't ssh in, so a Benji window there takes it from hyde when it opens and
  every two minutes after, and sends hyde its own /stopat changes.
Each of those is noted in ~/.claude/benji-stopat-pulls.json, which is how devices() knows.

App chats: gate() is called before a hub-run chat (hyde, or quattro over ssh) starts a turn. If
that device's account is past a threshold, the turn doesn't start, unless /switch is on and the
other account is saved, not spent and under its own thresholds, in which case hyde moves to it
first, as a window does at a /stopat stop.

    python -m benji.hub.stop_at          prints the GET body
"""

import asyncio
import base64
import json
import logging
import subprocess
import sys
import time
from pathlib import Path

from aiohttp import web

from benji import settings
from benji.panel.server import Fail, _body

log = logging.getLogger("benji.hub")

HOME = Path.home()
WRAPPER = HOME / "benji-wrapper"
WINDOW_SETTINGS = HOME / ".claude" / "benji-window.json"
PULLS = HOME / ".claude" / "benji-stopat-pulls.json"
SYNC_STORE = settings.ROOT / "data" / "hub" / "stop-at-sync.json"  # what the hub last sent each device
PUSH_TO = {"quattro": "quattro"}  # device -> ssh host the hub sends the value to
COMPUTERS = {"nates-laptop": "laptop"}  # computer names (stopat_sync.computer()) -> device names
CHECK_EVERY = 30   # seconds between looks at whether a device needs the value
RETRY = 300        # seconds between tries at a device that didn't answer
ACCOUNT_CACHE = 600
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
SSH_TIMEOUT = 20

_accounts_on = {}  # device -> (when read, account or None)


def wrapper():
    """The window's stopat, stopat_sync and accounts modules (~/benji-wrapper)."""
    if not (WRAPPER / "benji_code" / "stopat.py").exists():
        raise Fail(503, f"The Benji window isn't installed here ({WRAPPER} is missing).")
    if str(WRAPPER) not in sys.path:
        sys.path.append(str(WRAPPER))
    from benji_code import accounts, stopat, stopat_sync
    return stopat, stopat_sync, accounts


def saved(path=None):
    """The stop_at value as saved on hyde (None: all defaults)."""
    _, sync, _ = wrapper()
    return sync.read(str(path or WINDOW_SETTINGS)).get("stop_at")


def load(path=None):
    stopat, _, _ = wrapper()
    return stopat.StopAt(saved(path))


# Reading -------------------------------------------------------------------------------------

def reached(stop, row, now=None):
    """{"kind","limit","used","resets"} of the first threshold an account's plans row is at or
    past, or None. A window whose reset has passed since the reading counts as 0%."""
    now = time.time() if now is None else now
    if not row:
        return None
    for kind, field in (("five_hour", "five_hour"), ("seven_day", "weekly")):
        limit = stop.threshold(kind, now)
        if limit is None:
            continue
        used, resets = row.get(field), row.get(f"{field}_resets")
        if resets is not None and resets <= now:
            used = 0
        if limit == 0 or (isinstance(used, (int, float)) and used >= limit):
            return {"kind": kind, "limit": limit, "used": round(used or 0, 1),
                    "resets": int(resets) if resets and resets > now else None}
    return None


def _plan(stop, now):
    plan = stop.plan
    if plan is None or plan.over(now):
        return None
    span = plan.current(now)
    then = next((s["use"] for s in plan.steps if span[1] is not None
                 and (s["until"] is None or s["until"] > span[1])), None) if span else None
    return {"use": span[2] if span else None, "until": int(span[1]) if span and span[1] else None,
            "then": then, "weekly": plan.weekly, "summary": plan.short(now)}


def _read_json(path):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def devices(value, now=None, pulls=None, store=None):
    """Which devices have value: hyde holds it; quattro gets it from the hub (or a window there),
    the laptop from a window there."""
    _, sync, _ = wrapper()
    now = time.time() if now is None else now
    seen = {COMPUTERS.get(k, k): v for k, v in _read_json(pulls or PULLS).items() if isinstance(v, dict)}
    sent = _read_json(store or SYNC_STORE)
    out = [{"name": "hyde", "state": "source", "at": None, "note": "holds the stop-at; windows here follow it within a minute"}]
    for name in ("laptop", "quattro"):
        got, push = seen.get(name) or {}, sent.get(name) or {}
        have = [r for r in (got, push if push.get("ok") else {}) if r and sync.same(r.get("stop_at"), value)]
        if have:
            at = max(r.get("at") or 0 for r in have)
            out.append({"name": name, "state": "synced", "at": at or None, "note": "has it"})
            continue
        if name in PUSH_TO:
            why = push.get("why") or "sending it now"
            note = f"waiting: {why}; tried again every {RETRY // 60} minutes"
        else:
            note = ("gets it when a Benji window opens there (checks every 2 minutes while one is open)"
                    if not got else "has an older one; takes this at its next check (every 2 minutes while a window is open)")
        out.append({"name": name, "state": "waiting", "at": got.get("at") or push.get("at"), "note": note})
    return out


def view(path=None, plans_rows=None, now=None, auto_switch=None, pulls=None, store=None):
    """The GET body (API.md)."""
    stopat, _, accounts = wrapper()
    now = time.time() if now is None else now
    raw = saved(path)
    stop = stopat.StopAt(raw)
    stop.expire(now)
    if plans_rows is None:
        from benji.hub import plans
        plans_rows = plans.current()
    if auto_switch is None:
        auto_switch = bool(wrapper()[1].read(str(path or WINDOW_SETTINGS)).get("auto_switch"))
    rows = []
    for row in plans_rows:
        rows.append({"account": row.get("account"), "label": row.get("label"), "signed_in": bool(row.get("signed_in")),
                     "stopped": reached(stop, row, now)})
    signed = next((r for r in rows if r["signed_in"]), None)
    return {
        "five_hour": stop.limits["five_hour"], "seven_day": stop.limits["seven_day"],
        "defaults": dict(stopat.DEFAULTS),
        "once": {"percent": stop.once["percent"], "until": int(stop.once["until"]) if stop.once.get("until") else None}
                if stop.once else None,
        "now": {k: stop.threshold(k, now) for k in stopat.KINDS},
        "plan": _plan(stop, now),
        "describe": stop.describe(now),
        "auto_switch": auto_switch,
        "accounts": rows,
        "held": bool(signed and signed["stopped"]),
        "devices": devices(raw, now, pulls, store),
        "saved": raw,
    }


# Changing ------------------------------------------------------------------------------------

def _limit(name, value, defaults):
    if value == "default":
        return defaults[name]
    if value is None or value is False:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 100:
        raise Fail(400, f"{name} must be a % from 1 to 100, null for off, or \"default\".")
    return int(value) if value == int(value) else value


def change(body, path=None, now=None):
    """Applies a PUT body to hyde's stop_at, keeping what it doesn't name (and the usage plan).
    Returns the new saved value."""
    stopat, sync, _ = wrapper()
    allowed = {"five_hour", "seven_day", "once", "clear"}
    unknown = set(body) - allowed
    if unknown or not body:
        raise Fail(400, "Send any of five_hour, seven_day, once or clear.")
    path = str(path or WINDOW_SETTINGS)
    stop = stopat.StopAt(sync.read(path).get("stop_at"))
    if body.get("clear"):
        stop.limits = dict(stopat.DEFAULTS)
        stop.once = None
    for kind in ("five_hour", "seven_day"):
        if kind in body:
            stop.limits[kind] = _limit(kind, body[kind], stopat.DEFAULTS)
    if "once" in body:
        once = body["once"]
        if once is None:
            stop.once = None
        else:
            percent = _limit("once", once, {"once": 100})
            if percent is None:
                stop.once = None
            else:
                stop.once = {"percent": percent, "until": None}  # a window fills in its 5-hour window's end
    stop.expire(time.time() if now is None else now)
    value = stop.to_settings()
    sync.write(path, stop_at=value)
    return value


# Other devices -------------------------------------------------------------------------------

def push(device, value, host=None, store=None):
    """Sends value to device over ssh (stopat_sync.py on stdin, so the device's own copy can be
    old). Notes how it went in SYNC_STORE and returns that."""
    _, sync, _ = wrapper()
    host = host or PUSH_TO[device]
    source = Path(sync.__file__).read_text()
    data = base64.b64encode(json.dumps({"stop_at": value}).encode()).decode()
    record = {"stop_at": value, "at": int(time.time()), "ok": False, "why": None}
    try:
        r = subprocess.run(SSH + [host, f"python3 -I - put hyde --from-hub {data}"], input=source,
                           capture_output=True, text=True, timeout=SSH_TIMEOUT)
        answer = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
        if answer.get("ok"):
            record["ok"] = True
        elif answer.get("kept"):
            record["why"] = f"{device} has a change of its own its window hasn't sent yet"
        elif r.returncode == 255:
            record["why"] = f"{device} isn't answering (asleep or off Tailscale)"
        else:
            record["why"] = answer.get("error") or (r.stderr.strip()[-200:] or f"exit {r.returncode}")
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        record["why"] = f"{device} isn't answering ({type(e).__name__})"
    store = Path(store or SYNC_STORE)
    sent = _read_json(store)
    sent[device] = record
    store.parent.mkdir(parents=True, exist_ok=True)
    tmp = store.with_name(f".{store.name}.tmp")
    tmp.write_text(json.dumps(sent, indent=2))
    tmp.replace(store)
    return record


def due(device, value, now=None, store=None):
    """Whether device should be sent value now: it hasn't got it, and wasn't just tried with it."""
    _, sync, _ = wrapper()
    now = time.time() if now is None else now
    last = _read_json(store or SYNC_STORE).get(device) or {}
    if not sync.same(last.get("stop_at"), value) or not last:
        return True
    return not last.get("ok") and now - (last.get("at") or 0) >= RETRY


def push_due(path=None, store=None):
    """Sends hyde's value to every device that needs it (blocking; run it in a thread)."""
    value = saved(path)
    return {d: push(d, value, store=store) for d in PUSH_TO if due(d, value, store=store)}


async def keep_in_sync(app):
    """While the hub runs: devices get hyde's value whenever it changes (from the app or a
    window), and an asleep one is tried again every RETRY."""
    wake = app[WAKE]
    while True:
        try:
            await asyncio.to_thread(push_due)
        except Exception:  # noqa: BLE001: syncing must never take the hub down
            log.exception("stop-at sync")
        try:
            await asyncio.wait_for(wake.wait(), CHECK_EVERY)
        except asyncio.TimeoutError:
            pass
        wake.clear()


# App chats -----------------------------------------------------------------------------------

def account_on(device):
    """The saved account ('nate', 'mom') a device's Claude Code is signed in with, or None."""
    _, _, accounts = wrapper()
    if device == "hyde":
        return accounts.current()
    host = PUSH_TO.get(device)
    if host is None:
        return None
    when, name = _accounts_on.get(device, (0, None))
    if time.monotonic() - when < ACCOUNT_CACHE and when:
        return name
    script = ("import json,os\ntry:\n d=json.load(open(os.path.expanduser('~/.claude.json')))\n"
              "except Exception:\n d={}\nprint((d.get('oauthAccount') or {}).get('accountUuid') or '')")
    try:  # the accountUuid only (~/.claude.json); never the credentials file
        r = subprocess.run(SSH + [host, "python3 -I -"], input=script, capture_output=True, text=True, timeout=10)
        name = accounts.owner(r.stdout.strip()) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        name = None
    _accounts_on[device] = (time.monotonic(), name)
    return name


def _when(t):
    return time.strftime("%H:%M", time.localtime(t)) if t else None


def held_text(label, stop):
    kind = "5-hour" if stop["kind"] == "five_hour" else "weekly"
    text = (f"Stopped at the stop-at: {label}'s plan is at {stop['used']:g}% of its {kind} window, "
            f"past the {stop['limit']}% stop-at")
    if stop["limit"] == 0:
        text = f"Stopped by the usage plan: it allows none of {label}'s {kind} window just now"
    if stop.get("resets"):
        text += f", until it resets at {_when(stop['resets'])}"
    return text + ". Raise the stop-at on the dashboard (or /stopat in a window) to carry on now."


async def gate(service, conv, plans_rows=None, path=None):
    """Before a hub-run chat starts a turn: None if it may, or a note to show first if hyde
    switched accounts for it. Raises chat.ChatError (409) if the stop-at holds it."""
    from benji.hub import chat as chat_module
    device = conv.device
    if device != "hyde" and device not in PUSH_TO:
        return None
    runner = getattr(service, "runners", {}).get(device)
    if runner is None or getattr(runner, "command", None) is not None:
        return None  # not the real Claude Code (tests swap in a fake one): no plan to stop for
    try:
        stopat, _, accounts = wrapper()
    except Fail:
        return None
    account = await asyncio.to_thread(account_on, device)
    if account is None:
        return None
    if plans_rows is None:
        from benji.hub import plans
        plans_rows = await asyncio.to_thread(plans.current)
    rows = {r.get("account"): r for r in plans_rows}
    stop, now = load(path), time.time()
    hit = reached(stop, rows.get(account), now)
    if hit is None:
        return None
    label = accounts.LABELS.get(account, account)
    other = accounts.other(account)
    if device == "hyde" and service.auto_switch() and other and accounts.saved(other) \
            and accounts.spent_until(other) <= now and reached(stop, rows.get(other), now) is None:
        accounts.mark_spent(account, hit.get("resets") or now + 5 * 3600)
        try:
            await service.switch_account(other)
        except chat_module.ChatError as e:
            raise chat_module.ChatError(held_text(label, hit) + f" (/switch couldn't move to "
                                        f"{accounts.LABELS[other]}'s: {e})", 409) from None
        kind = "5-hour" if hit["kind"] == "five_hour" else "weekly"
        return (f"_{label}'s plan reached the {hit['limit']}% {kind} stop-at, so I've switched hyde to "
                f"{accounts.LABELS[other]}'s._")
    raise chat_module.ChatError(held_text(label, hit), 409)


# Routes --------------------------------------------------------------------------------------

WAKE = web.AppKey("stop_at_wake", asyncio.Event)
TASK = web.AppKey("stop_at_task", list)


async def get_stop_at(request):
    return web.json_response(await asyncio.to_thread(view))


async def put_stop_at(request):
    body = await _body(request)
    await asyncio.to_thread(change, body)
    wake = request.app.get(WAKE)
    if wake is not None:
        wake.set()  # quattro gets it now, not at the next look
    return web.json_response(await asyncio.to_thread(view))


def routes(app, sync=True):
    """GET/PUT /api/v2/stop-at; with sync, a background task sends the value to other devices."""
    app.router.add_get("/api/v2/stop-at", get_stop_at)
    app.router.add_put("/api/v2/stop-at", put_stop_at)
    if not sync:
        return
    app[WAKE], app[TASK] = asyncio.Event(), []

    async def start(app):
        app[TASK].append(asyncio.get_running_loop().create_task(keep_in_sync(app)))

    async def stop(app):
        for task in app[TASK]:
            task.cancel()

    app.on_startup.append(start)
    app.on_cleanup.append(stop)


if __name__ == "__main__":
    print(json.dumps(view(), indent=2))
