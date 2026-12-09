"""Health: whether everything Benji depends on is up, on the panel's Health page and in #benji.

scan() runs every check at once (about 15 s at most) and saves the results in data/health.json:
- Benji itself: the services (benji, the panel, soloist, OneDrive sync, the timers), and
  Benji's own heartbeat (beat(), written by the proactive loop every minute): that its
  background loop is turning over, Discord is connected and the voice loop is running;
- every set-up integration's own read-only test (benji/integrations.py, the Setup page's Test
  button), the gitignored private/'s included;
- this machine: Tailscale, disk space, and the Setup page's machine checks;
- other devices on Tailscale, for information only (a laptop that's off isn't a fault);
- the gitignored private/'s own checks (benji/extras.py health_checks()).

Each result is ok, down, off (not set up, or switched off on purpose: not a fault) or info.
Benji's proactive loop scans every EVERY seconds (check()) and posts in #benji when something
has been down two scans in a row, and again when it's back. The panel can scan at any time.

Benji can't tell anyone it's down itself, so the panel's own process watches it (watch()): every
EVERY seconds it looks at just the Benji service, the background loop's heartbeat and the
Discord bot (SELF), and posts "Benji is down" (two looks in a row) and "Benji is back" through
a one-off Discord sender. Benji's own loop leaves those three to it.

Run one by hand: python -m benji.health
"""

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from benji import config, extras

log = logging.getLogger(__name__)

RESULTS = config.ROOT / "data" / "health.json"
HEARTBEAT = config.ROOT / "data" / "heartbeat.json"
WATCH_STATE = config.ROOT / "data" / "health-watch.json"  # the panel's watch(): down looks in a row, told
SELF = ("benji.service", "heartbeat", "discord-bot")  # what Benji can't post about itself: watch() does
EVERY = 10 * 60  # seconds between Benji's own scans
DOWN_SCANS = 2  # a check down this many scans in a row is posted in #benji
STALE_BEAT = 10 * 60  # seconds: an older heartbeat means Benji's background loop is stuck
# (a turn of it is a minute plus its checks, which can take a few minutes between them)
MIN_FREE_GB = 5
CHECK_SECONDS = 25  # a check slower than this counts as down

# (unit, name, system unit?, what it's for). Only enabled ones are checked; one that's disabled
# shows as off.
UNITS = [
    ("benji.service", "Benji", False, "voice, Discord and everything Benji does"),
    ("benji-panel.service", "Benji Panel", False, "this panel"),
    ("soloist.service", "Spotify speaker", False, "Spotify playing on hyde"),
    ("onedrive.service", "OneDrive sync", False, "the OneDrive folder on hyde"),
    ("hc-sync.timer", "HelloChinese sync", False, "nightly Chinese vocab export"),
    ("job-funnel-scan.timer", "Job funnel scan", False, "finding new job postings"),
    ("job-funnel-drafts.timer", "Job funnel drafts", False, "job email drafts"),
    ("tailscaled.service", "Tailscale", True, "reaching hyde from your other devices"),
    ("nightly-reboot.timer", "Nightly restart", True, "hyde's 3-5am restart"),
]
GROUPS = ["Benji", "Services", "Connections", "This machine", "Devices"]

_scanning = threading.Lock()


def result(id, group, name, status, detail, fix=""):
    return {"id": id, "group": group, "name": name, "status": status, "detail": detail, "fix": fix}


def _run(cmd, timeout=10):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


# Benji's heartbeat ----------------------------------------------------------------------------

def beat():
    """Benji's proactive loop, every turn: it's alive, and what's connected."""
    from benji import discord_bot, notify
    state = {"t": time.time(), "pid": os.getpid(), "discord": discord_bot.connected(),
             "voice": notify.available("voice")}
    try:
        HEARTBEAT.parent.mkdir(exist_ok=True)
        tmp = HEARTBEAT.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(HEARTBEAT)
    except OSError:
        log.warning("couldn't write the heartbeat")


def _heartbeat_checks(now=None):
    now = now or time.time()
    try:
        beat_ = json.loads(HEARTBEAT.read_text())
    except (OSError, ValueError):
        beat_ = None
    if beat_ is None:
        return [result("heartbeat", "Benji", "Background loop", "down",
                       "Benji hasn't written a heartbeat yet.",
                       "Restart Benji (Home page). If it keeps happening, look at the Logs page.")]
    age = now - beat_.get("t", 0)
    alive = age <= STALE_BEAT
    out = [result("heartbeat", "Benji", "Background loop", "ok" if alive else "down",
                  f"Last turned over {_ago(age)} ago." if alive else
                  f"Stuck: it last turned over {_ago(age)} ago, so reminders, intake and email "
                  "checks aren't running.", "Restart Benji (Home page) and check the Logs page.")]
    if not alive:
        return out  # what it says about Discord and voice is out of date
    if config.DISCORD_TOKEN:
        out.append(result("discord-bot", "Benji", "Discord bot", "ok" if beat_.get("discord") else "down",
                          "Connected." if beat_.get("discord") else "Not connected to Discord.",
                          "Check the Discord integration's Test on the Setup page, then restart Benji."))
    else:
        out.append(result("discord-bot", "Benji", "Discord bot", "off", "No Discord bot token is set."))
    if config.VOICE_ENABLED:
        out.append(result("voice", "Benji", "Voice", "ok" if beat_.get("voice") else "down",
                          "Listening for the wake word." if beat_.get("voice") else
                          "The voice loop isn't running.",
                          "Check the microphone and speaker under This machine, then restart Benji."))
    else:
        out.append(result("voice", "Benji", "Voice", "off", "Voice is switched off in Settings."))
    return out


def _ago(seconds):
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 90 * 60:
        return f"{seconds // 60} min"
    if seconds < 48 * 3600:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} days"


# Services --------------------------------------------------------------------------------------

def _unit(unit, name, system, purpose):
    scope = [] if system else ["--user"]
    enabled = _run(["systemctl", *scope, "is-enabled", unit], 5)
    if enabled is None:
        return result(unit, "Services", name, "down", "systemd didn't answer.")
    state = enabled.stdout.strip()
    if state in ("", "not-found") or enabled.returncode == 4 or "No such file" in enabled.stderr:
        return result(unit, "Services", name, "off", f"Not installed ({purpose}).")
    if state not in ("enabled", "static", "alias", "indirect", "generated"):
        return result(unit, "Services", name, "off", f"Switched off ({state}): {purpose}.")
    active = (_run(["systemctl", *scope, "is-active", unit], 5) or enabled).stdout.strip()
    command = f"systemctl {'' if system else '--user '}restart {unit}"
    if active == "active":
        return result(unit, "Services", name, "ok",
                      f"{'Scheduled' if unit.endswith('.timer') else 'Running'}: {purpose}.")
    return result(unit, "Services", name, "down", f"It's {active or 'not running'}: {purpose}.",
                  f"Restart it with `{command}`{' (needs sudo)' if system else ''}, then look at "
                  f"`journalctl {'' if system else '--user '}-u {unit}` if it stops again.")


# Connections (the Setup page's integration tests) ----------------------------------------------

def _integration(spec, configured):
    from benji import integrations
    if not configured and spec["id"] == "onedrive" and config.ONEDRIVE_FOLDER.is_dir():
        return result("int-onedrive", "Connections", spec["name"], "ok",
                      f"Not set up, so Benji uses the synced folder {config.ONEDRIVE_FOLDER} instead.")
    if not configured:
        return result(f"int-{spec['id']}", "Connections", spec["name"], "off", "Not set up.")
    r = integrations.test(spec["id"])
    return result(f"int-{spec['id']}", "Connections", spec["name"], "ok" if r["ok"] else "down",
                  r["message"], "" if r["ok"] else "Open the Setup page and use its Test and Sign in buttons.")


# This machine ------------------------------------------------------------------------------------

def _tailscale():
    r = _run(["tailscale", "status", "--json"], 8)
    if r is None or r.returncode:
        return None, [result("tailscale", "This machine", "Tailscale", "down",
                             "Tailscale isn't answering, so your other devices can't reach hyde.",
                             "Run `sudo systemctl restart tailscaled`, then `tailscale up`.")]
    try:
        status = json.loads(r.stdout)
    except ValueError:
        return None, [result("tailscale", "This machine", "Tailscale", "down", "Tailscale's status is unreadable.")]
    state = status.get("BackendState")
    out = [result("tailscale", "This machine", "Tailscale", "ok" if state == "Running" else "down",
                  "Connected." if state == "Running" else f"Tailscale is {state}.",
                  "Run `tailscale up` (it may ask you to sign in again).")]
    return status, out


def _devices(status):
    """Other devices on Tailscale: online or not, for information."""
    out = []
    for peer in (status or {}).get("Peer", {}).values():
        name = peer.get("HostName") or ""
        if not name or name == "funnel-ingress-node":
            continue
        online = bool(peer.get("Online"))
        out.append(result(f"device-{name.lower()}", "Devices", name, "info",
                          "Online." if online else "Offline (that's fine if it's off or asleep).")
                   | {"online": online})
    return out


def _disk():
    out = []
    for path, name in (("/", "Disk space"),):
        free = shutil.disk_usage(path).free / 1e9
        out.append(result("disk", "This machine", name, "ok" if free >= MIN_FREE_GB else "down",
                          f"{free:.0f} GB free.", "Free up space: old models, ~/Downloads, data/ recordings."))
    return out


def _machine():
    from benji import integrations
    out = []
    for c in integrations.checks():
        if c["id"] == "service":
            continue  # Services has it
        out.append(result(f"check-{c['id']}", "This machine", c["name"], "ok" if c["ok"] else "down",
                          c["detail"], c.get("fix") or ""))
    return out


# The scan -------------------------------------------------------------------------------------

def _guarded(fn, *args, fallback=None):
    """fn(*args) as a list of results; a check that fails or hangs is down, never lost. A hung
    one is left running in its own thread rather than holding up the scan."""
    got = {}

    def run():
        try:
            r = fn(*args)
            got["r"] = [{**fallback, **x} for x in (r if isinstance(r, list) else [r])]
        except Exception as e:
            got["e"] = e

    worker = threading.Thread(target=run, name=f"health {fallback['id']}", daemon=True)
    worker.start()
    worker.join(CHECK_SECONDS)
    if "r" in got:
        return got["r"]
    e = got.get("e")
    log.warning("health check %s %s", fallback["id"], f"failed: {e!r}" if e else "hung")
    why = f"failed ({type(e).__name__})" if e else f"didn't answer within {CHECK_SECONDS} s"
    return [{**fallback, "status": "down", "detail": f"The check itself {why}.",
             "fix": "Scan again; if it keeps happening, look at the Logs page."}]


def scanning():
    """Whether this process is scanning right now."""
    return _scanning.locked()


def scan():
    """Run every check at once; save and return {"t", "took", "results"}. Asked while a scan is
    already running here, it waits for that one and returns its results."""
    from benji import integrations, settings
    if not _scanning.acquire(blocking=False):
        with _scanning:
            pass
        return latest() or scan()
    try:
        started = time.time()
        values = settings.env_values()
        jobs = [(_heartbeat_checks, (), result("heartbeat", "Benji", "Background loop", "down", ""))]
        jobs += [(_unit, u, result(u[0], "Services", u[1], "down", "")) for u in UNITS]
        for spec in integrations.INTEGRATIONS:
            configured = bool(spec["configured"](values))
            jobs.append((_integration, (spec, configured),
                         result(f"int-{spec['id']}", "Connections", spec["name"], "down", "")))
        jobs.append((_disk, (), result("disk", "This machine", "Disk space", "down", "")))
        jobs.append((_machine, (), result("machine", "This machine", "Machine checks", "down", "")))
        for name, fn in extras.health_checks():
            jobs.append((fn, (), result(name, "Benji", name, "down", "")))
        with ThreadPoolExecutor(max_workers=len(jobs) + 1) as pool:
            tailscale = pool.submit(_tailscale)
            futures = [pool.submit(_guarded, fn, *args, fallback=fallback) for fn, args, fallback in jobs]
            results = [r for f in futures for r in f.result()]
            try:
                status, ts = tailscale.result(timeout=CHECK_SECONDS)
            except Exception:
                status, ts = None, [result("tailscale", "This machine", "Tailscale", "down", "The check failed.")]
        results += ts + _devices(status)
        order = {g: i for i, g in enumerate(GROUPS)}
        results.sort(key=lambda r: order.get(r["group"], len(GROUPS)))
        saved = {"t": time.time(), "took": round(time.time() - started, 1), "results": results}
        RESULTS.parent.mkdir(exist_ok=True)
        tmp = RESULTS.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(saved, ensure_ascii=False))
        tmp.replace(RESULTS)
        return saved
    finally:
        _scanning.release()


def latest():
    """The last scan's results, or None."""
    try:
        return json.loads(RESULTS.read_text())
    except (OSError, ValueError):
        return None


def summary(saved):
    """(how many are down, how many checked), not counting off and info."""
    counted = [r for r in saved["results"] if r["status"] in ("ok", "down")]
    return sum(r["status"] == "down" for r in counted), len(counted)


def check(state, now):
    """Benji's proactive loop: scan, and post in #benji what went down (DOWN_SCANS scans in a
    row) or came back."""
    from benji import notify
    saved = scan()
    track = state.setdefault("health", {})  # id -> {"down": scans in a row, "told": bool}
    seen = set()
    for r in saved["results"]:
        if r["status"] not in ("ok", "down") or r["id"] in SELF:
            continue  # the panel's watch() posts about SELF
        seen.add(r["id"])
        t = track.setdefault(r["id"], {"down": 0, "told": False})
        if r["status"] == "down":
            t["down"] += 1
            if t["down"] >= DOWN_SCANS and not t["told"]:
                t["told"] = True
                notify.post(f"⚠️ **{r['name']}** is down: {r['detail']}"
                            + (f"\nTo fix: {r['fix']}" if r.get("fix") else "")
                            + "\n(Panel → Health has everything.)")
        else:
            if t["told"]:
                notify.post(f"✅ **{r['name']}** is back: {r['detail']}")
            t["down"], t["told"] = 0, False
    for gone in set(track) - seen:
        del track[gone]


# The panel watching Benji ---------------------------------------------------------------------

def _self_checks():
    """The SELF checks: the Benji service, and what its heartbeat says."""
    unit = next(u for u in UNITS if u[0] == "benji.service")
    results = _guarded(_unit, *unit, fallback=result(unit[0], "Services", unit[1], "down", ""))
    results += _guarded(_heartbeat_checks, fallback=result("heartbeat", "Benji", "Background loop", "down", ""))
    return [r for r in results if r["id"] in SELF]


def _discord_ping(text):
    """Post text in #benji without the bot (Discord's HTTP API only, as tests/discord_ping.py)."""
    import asyncio
    from tests import discord_ping
    asyncio.run(discord_ping.main(text))


def watch(send=None):
    """The panel's process, every EVERY seconds: post in #benji when Benji itself has been down
    DOWN_SCANS looks in a row (once an outage), and when it's back. Where it got to is kept in
    WATCH_STATE, so a panel restart doesn't post it again. Returns the SELF results."""
    send = send or _discord_ping
    try:
        state = json.loads(WATCH_STATE.read_text())
    except (OSError, ValueError):
        state = {}
    down_scans, told = int(state.get("down", 0)), bool(state.get("told"))
    results = _self_checks()
    down = [r for r in results if r["status"] == "down"]
    text = None
    if down:
        down_scans += 1
        if down_scans >= DOWN_SCANS and not told:
            text = ("⚠️ **Benji is down**: " + " ".join(f"{r['name']}: {r['detail']}" for r in down)
                    + (f"\nTo fix: {down[0]['fix']}" if down[0].get("fix") else "")
                    + "\n(Panel → Health has everything.)")
    else:
        if told:
            text = "✅ **Benji is back**: " + " ".join(f"{r['name']}: {r['detail']}" for r in results)
        down_scans = 0
    if text:
        if not config.DISCORD_TOKEN:
            log.warning("no Discord token, so can't post: %s", text)
            told = bool(down)
        else:
            try:
                send(text)
                told = bool(down)
            except Exception:
                log.exception("couldn't post: %s", text)  # tried again at the next look
    state = {"down": down_scans, "told": told, "t": time.time()}
    try:
        WATCH_STATE.parent.mkdir(exist_ok=True)
        tmp = WATCH_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(WATCH_STATE)
    except OSError:
        log.warning("couldn't save %s", WATCH_STATE)
    return results


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    got = scan()
    for r in got["results"]:
        print(f"{r['status']:5} {r['group']:13} {r['name']}: {r['detail']}")
    down, total = summary(got)
    print(f"\n{down} of {total} down; took {got['took']} s")
