"""Logins and API keys (GET /api/v2/logins, ~/benji-v2/API.md): which of the sign-ins Benji and
its devices depend on are fine, about to run out, or already dead, before something breaks.

Every row says when its access token next renews itself (if it does), the hard "sign in again
by" date after which only a person can fix it, when it last refreshed, and the exact command or
page that fixes it. Whether it works right now comes from Benji's own health scan
(data/health.json, benji.health, every 10 minutes): nothing here runs an integration's test.

Sources, read only. Token values are never returned, logged or written anywhere: only expiry
fields and file times (and, for Google, a short hash of the refresh token, to tell how long the
same one has lasted):
- Claude Code logins: hyde's live ~/.claude/.credentials.json for the signed-in account and the
  saved ~/.claude/benji-accounts/<name>.json for the other (benji.plan_usage's rules);
  refreshTokenExpiresAt is the hard limit. quattro's and the laptop's over ssh, printing only
  the expiry fields there, at most every SSH_EVERY seconds; the last answer is kept.
- Google (.google_token.json), Spotify (data/spotify-token.json), Kasa, OneDrive's client
  (~/.config/onedrive/refresh_token: its time is the last refresh), Earshot's Spotify accounts.
- OnQ and Smith Learning: the Microsoft "stay signed in" cookie (ESTSAUTHPERSISTENT) in the
  sign-in browser's profile, which is when Microsoft asks for a full sign-in again.
- Trello's token and the GitHub token in ~/.git-credentials: their expiry, asked of Trello and
  GitHub at most every NET_EVERY seconds.
- Tailscale's node key expiry for every device (tailscale status --json).
- Anything else in the health scan's Connections (the private extras' included), as no expiry.

A heads-up goes to #benji through the running Benji (benji.tell's socket, so Benji's own
conversations see it) HEADS_UP_DAYS before a hard expiry and again on the day, once per
credential per expiry date; what was told is kept in data/logins.json.

    python -m benji.hub.logins          prints the rows (no secrets) after one network check
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web

from benji import config, plan_usage

log = logging.getLogger("benji.hub")

ROOT = config.ROOT            # ~/benji (tests point these at temporary folders)
HOME = Path.home()
WARN_DAYS = 7                 # a hard expiry this close counts as expiring soon
HEADS_UP_DAYS = 3             # #benji is told this many days before a hard expiry, and on the day
NET_EVERY = 6 * 3600          # seconds between asking Trello and GitHub
NET_RETRY = 30 * 60           # after a failed ask
SSH_EVERY = 3 * 3600          # seconds between reading quattro's and the laptop's Claude login
SSH_RETRY = 20 * 60           # after one wasn't reachable
TAILSCALE_EVERY = 10 * 60
LOOP_EVERY = 10 * 60          # the hub's background check: network reads, then heads-ups
LOOP_FIRST = 60               # seconds after the hub starts before the first one
HEALTH_FRESH = 2 * 3600       # an older health scan says nothing about working now
GOOGLE_TESTING_DAYS = 7       # an OAuth app left in Testing mode: refresh tokens last this long
MICROSOFT_IDLE_DAYS = 90      # a Microsoft refresh token not used for this long lapses
TOLD_KEEP_DAYS = 30           # what was told about an expiry is forgotten this long after it
HOME_TZ = "America/Toronto"
GROUPS = ["Claude logins", "APIs", "School sites", "Devices", "Other sign-ins"]
STATUSES = ("ok", "expiring", "expired", "down", "unknown")

_lock = threading.Lock()
_tailscale = {"at": 0.0, "status": None}


def state_file():
    return ROOT / "data" / "logins.json"


# Small helpers ---------------------------------------------------------------------------------

def _json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _mtime(path):
    try:
        return int(Path(path).stat().st_mtime)
    except OSError:
        return None


def _secs(value):
    """Unix seconds from ms or s numbers, ISO text, or None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        return int(value / 1000) if value > 1e11 else int(value)
    if isinstance(value, str) and value.strip():
        text = value.strip().replace(" UTC", "+00:00").replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    return None


def _env():
    from benji import settings
    try:
        path = ROOT / ".env"
        if path == settings.ENV:
            return settings.env_values()
        values = {}
        for line in path.read_text().splitlines():
            m = settings._LINE.match(line)
            if m:
                values[m[1]] = settings._unquote(m[2])
        return values
    except (OSError, AttributeError):
        return {}


def _health():
    """{check id: result} from Benji's last health scan, if it's recent."""
    saved = _json(ROOT / "data" / "health.json") or {}
    if not isinstance(saved.get("t"), (int, float)) or time.time() - saved["t"] > HEALTH_FRESH:
        return {}
    return {r["id"]: r for r in saved.get("results") or [] if isinstance(r, dict) and "id" in r}


def load_state():
    with _lock:
        data = _json(state_file())
    return data if isinstance(data, dict) else {}


def _update_state(fn):
    """fn(state) changes the saved state in place, under the lock; written atomically, owner only."""
    with _lock:
        data = _json(state_file())
        data = data if isinstance(data, dict) else {}
        fn(data)
        path = state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".logins-")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=1)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except OSError:
            Path(tmp).unlink(missing_ok=True)
            raise
        return data


def row(id, name, group, device, *, detail="", renews=None, auto=False, sign_in_by=None,
        estimated=False, last_refreshed=None, fix="", health=None, ended=False, known=True,
        checked=None, now=None):
    """One row of /api/v2/logins, its status worked out from its dates and the health check."""
    now = time.time() if now is None else now
    status = judge(sign_in_by, (health or {}).get("status"), now, ended=ended, known=known)
    if status == "down" and health and health.get("detail"):
        detail = health["detail"]  # what's wrong now matters more than how it usually works
    if status == "down" and health and health.get("fix") and not fix:
        fix = health["fix"]
    return {"id": id, "name": name, "group": group, "device": device, "status": status,
            "detail": detail, "renews": renews, "auto": bool(auto), "sign_in_by": sign_in_by,
            "estimated": bool(estimated), "last_refreshed": last_refreshed, "fix": fix,
            "checked": checked}


def judge(sign_in_by, health_status, now, ended=False, known=True):
    """expired > down > expiring > unknown > ok."""
    if ended or (sign_in_by is not None and sign_in_by <= now):
        return "expired"
    if health_status == "down":
        return "down"
    if sign_in_by is not None and sign_in_by - now <= WARN_DAYS * 86400:
        return "expiring"
    if not known:
        return "unknown"
    return "ok"


# Claude Code ---------------------------------------------------------------------------------

def _oauth(data):
    oauth = (data or {}).get("claudeAiOauth")
    return oauth if isinstance(oauth, dict) else {}


def _claude_row(id, name, device, oauth, *, signed_in, now, last_refreshed, fix, health=None,
                checked=None, known=True, detail=""):
    access = _secs(oauth.get("expiresAt"))
    hard = _secs(oauth.get("refreshTokenExpiresAt"))
    ended = bool(oauth.get("loginEnded"))
    if not oauth:
        pass  # never read: the note says why
    elif ended:
        detail = (f"This login ended ({str(oauth['loginEnded']).replace('_', ' ')}) and can't be "
                  "renewed: it needs a full sign-in. " + detail).strip()
    elif signed_in:
        detail = ("Claude Code renews the access token by itself about every 8 hours, up to the "
                  "sign-in-again date. " + detail).strip()
    else:
        detail = ("Saved, not signed in: it isn't renewed while saved, and it renews when you "
                  "switch to it, up to the sign-in-again date. " + detail).strip()
    return row(id, name, "Claude logins", device, detail=detail,
               renews=access if signed_in else None, auto=signed_in, sign_in_by=hard,
               last_refreshed=last_refreshed, fix=fix, health=health, ended=ended,
               known=known and bool(oauth), checked=checked, now=now)


def _label_for(uuid):
    if not uuid:
        return None
    for name in plan_usage.ACCOUNTS:
        slot = plan_usage._read_json(plan_usage.slot_path(name)) or {}
        if plan_usage._slot_uuid(slot) == uuid:
            return plan_usage.LABELS[name]
    return None


def claude_hyde(now, health):
    out = []
    live_path = plan_usage.credentials_path()
    live = _oauth(plan_usage._read_json(live_path))
    live_uuid = plan_usage._live_uuid()
    signed = plan_usage.signed_in()
    if live:
        who = plan_usage.LABELS.get(signed) or "unsaved account"
        out.append(_claude_row(
            f"claude-hyde-{signed or 'live'}", f"Claude Code: {who}", "hyde", live,
            signed_in=True, now=now, last_refreshed=_mtime(live_path), health=health.get("int-claude_code"),
            fix="In a terminal on hyde: `claude auth login` (with the right claude.ai account open in "
                "the browser), then reopen the Benji windows."))
    for name in plan_usage.saved_accounts():
        if name == signed:
            continue  # the live file is this account's real login; its saved copy is stale
        path = plan_usage.slot_path(name)
        slot = plan_usage._read_json(path) or {}
        if live_uuid and plan_usage._slot_uuid(slot) == live_uuid:
            continue
        other = next((n for n in plan_usage.ACCOUNTS if n != name), name)
        label = plan_usage.LABELS[name]
        out.append(_claude_row(
            f"claude-hyde-{name}", f"Claude Code: {label} (saved)", "hyde",
            _oauth(slot.get("credentials")), signed_in=False, now=now, last_refreshed=_mtime(path),
            fix=f"`/account {name}` in a Benji window (if it says the login ended, sign in with "
                f"{label}'s claude.ai account in the browser), then `/account {other}` to switch back."))
    return out


# Over ssh: print only the expiry fields there, never a token.
QUATTRO_SCRIPT = r"""
import json, os
p = os.path.expanduser("~/.claude/.credentials.json")
try:
    c = json.load(open(p)).get("claudeAiOauth") or {}
    print(json.dumps({k: c.get(k) for k in ("expiresAt", "refreshTokenExpiresAt", "loginEnded",
                                            "accountUuid")} | {"mtime": int(os.path.getmtime(p))}))
except FileNotFoundError:
    print(json.dumps({"missing": True}))
"""
LAPTOP_SCRIPT = (
    "$p = Join-Path $env:USERPROFILE '.claude\\.credentials.json'; "
    "if (Test-Path $p) { $c = (Get-Content -Raw $p | ConvertFrom-Json).claudeAiOauth; "
    "[pscustomobject]@{expiresAt=$c.expiresAt; refreshTokenExpiresAt=$c.refreshTokenExpiresAt; "
    "loginEnded=$c.loginEnded; accountUuid=$c.accountUuid; "
    "mtime=([DateTimeOffset](Get-Item $p).LastWriteTimeUtc).ToUnixTimeSeconds()} | ConvertTo-Json -Compress } "
    "else { '{\"missing\":true}' }")
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6"]
FIELDS = ("expiresAt", "refreshTokenExpiresAt", "loginEnded", "accountUuid", "mtime", "missing")


def _ssh_json(args, stdin=None, timeout=20):
    try:
        r = subprocess.run(SSH + args, input=stdin, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("didn't answer over ssh") from None
    if r.returncode != 0:
        raise RuntimeError("isn't reachable over ssh" if r.returncode == 255 else "couldn't be read over ssh")
    for line in reversed(r.stdout.strip().splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            return {k: data.get(k) for k in FIELDS if k in data}
    raise RuntimeError("answered with something unreadable")


def read_quattro():
    return _ssh_json(["quattro", "python3", "-"], stdin=QUATTRO_SCRIPT)


def read_laptop():
    import base64
    encoded = base64.b64encode(LAPTOP_SCRIPT.encode("utf-16-le")).decode()
    return _ssh_json(["laptop", "powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded])


REMOTE = {"quattro": (read_quattro, "`ssh quattro`, then `~/.local/bin/claude auth login` there"),
          "laptop": (read_laptop, "In a terminal on the laptop: `claude auth login`")}


def claude_remote(now, state):
    out = []
    remote = state.get("remote") or {}
    for device, (_, fix) in REMOTE.items():
        seen = remote.get(device) or {}
        fields = seen.get("fields") or {}
        read_at = seen.get("read_at")
        tried = seen.get("at")
        if seen.get("error") and tried:
            when = datetime.fromtimestamp(tried, _tz()).strftime("%a %d %b %H:%M")
            note = f"{device} {seen['error']} (tried {when})"
            note += "; this is what it said when last read." if fields else "; never read yet."
        elif not tried:
            note = "Not read yet: the hub reads it every few hours."
        else:
            note = ""
        if fields.get("missing"):
            out.append(row(f"claude-{device}", "Claude Code", "Claude logins", device,
                           detail=f"Not signed in on {device}. {note}".strip(), known=False, fix=fix,
                           checked=read_at, now=now))
            continue
        who = _label_for(fields.get("accountUuid"))
        out.append(_claude_row(f"claude-{device}", f"Claude Code: {who}" if who else "Claude Code",
                               device, fields, signed_in=True, now=now,
                               last_refreshed=_secs(fields.get("mtime")), fix=fix, checked=read_at,
                               known=bool(fields), detail=note))
    return out


def refresh_remote(now=None, readers=None):
    """Read each device's Claude login over ssh if it's due. Returns {device: ok?}."""
    now = time.time() if now is None else now
    readers = readers or {d: fn for d, (fn, _) in REMOTE.items()}
    seen = (load_state().get("remote") or {})
    done = {}
    for device, read in readers.items():
        last = seen.get(device) or {}
        wait = SSH_RETRY if last.get("error") else SSH_EVERY
        if now - (last.get("at") or 0) < wait:
            continue
        try:
            fields = read()
            entry = {"at": now, "read_at": int(now), "fields": fields, "error": None}
            done[device] = True
        except Exception as e:  # noqa: BLE001: unreachable devices are normal
            entry = {**last, "at": now, "error": str(e) if isinstance(e, RuntimeError) else type(e).__name__}
            done[device] = False

        def put(s, device=device, entry=entry):
            s.setdefault("remote", {})[device] = entry
        _update_state(put)
    return done


# APIs and other services -----------------------------------------------------------------------

def _no_expiry(id, name, health_id, health, now, fix, detail="No expiry date: it lasts until it's revoked or replaced.",
               group="APIs", last_refreshed=None):
    h = health.get(health_id)
    return row(id, name, group, "hyde", detail=detail, fix=fix, health=h, known=h is not None,
               last_refreshed=last_refreshed, now=now)


def google(now, health, state):
    path = ROOT / ".google_token.json"
    data = _json(path)
    if not isinstance(data, dict):
        return []
    refresh = data.get("refresh_token") or ""
    since = None
    if refresh:
        fp = hashlib.sha256(refresh.encode()).hexdigest()[:12]
        known = state.get("google") or {}
        if known.get("fp") == fp:
            since = known.get("since")
        else:
            since = int(now)

            def put(s):
                s["google"] = {"fp": fp, "since": since}
            _update_state(put)
    h = health.get("int-google")
    detail = "The access token renews itself every hour from the refresh token."
    if since is not None:
        lasted = now - since
        day = datetime.fromtimestamp(since, _tz()).strftime("%d %b %Y")
        if lasted > GOOGLE_TESTING_DAYS * 86400 and (h or {}).get("status") == "ok":
            detail += (f" The same refresh token has worked since {day}, past Google's 7-day limit for "
                       "apps in Testing mode, so the app is published: it ends only if revoked or unused "
                       "for 6 months.")
        else:
            until = datetime.fromtimestamp(since + GOOGLE_TESTING_DAYS * 86400, _tz()).strftime("%a %d %b")
            detail += (f" Benji first saw this refresh token on {day}. Apps left in Testing mode get "
                       f"7-day refresh tokens, so if it still works after {until} the app is published "
                       "and it doesn't expire.")
    detail += " The job funnel uses this sign-in too."
    return [row("google", "Google (Gmail, Sheets, Drive)", "APIs", "hyde", detail=detail,
                renews=_secs(data.get("expiry")), auto=bool(refresh), last_refreshed=_mtime(path),
                fix="In a terminal on hyde: `cd ~/benji && .venv/bin/python -m benji.google_auth` "
                    "(or Panel → Setup → Google → Sign in).",
                health=h, known=h is not None, now=now)]


def spotify(now, health):
    out = []
    path = ROOT / "data" / "spotify-token.json"
    data = _json(path)
    if isinstance(data, dict):
        h = health.get("int-spotify")
        out.append(row("spotify", "Spotify (Benji)", "APIs", "hyde",
                       detail="Renews itself every hour; Spotify refresh tokens don't expire unless "
                              "access is removed.",
                       renews=_secs(data.get("expires_at")), auto=bool(data.get("refresh_token")),
                       last_refreshed=_mtime(path), health=h, known=h is not None,
                       fix="Panel → Setup → Spotify, and follow its sign-in steps.", now=now))
    tokens = HOME / "earshot" / "data" / "tokens"
    for i, p in enumerate(sorted(tokens.glob("account-*.json")) if tokens.is_dir() else []):
        data = _json(p) or {}
        expires = _secs(data.get("expires_at"))
        stale = expires is not None and now - expires > 6 * 3600  # its logger timer renews it
        out.append(row(f"earshot-{p.stem}", f"Spotify (Earshot, account {i + 1})", "APIs", "hyde",
                       detail="Earshot renews it when it logs plays." + (
                           " It hasn't renewed for over 6 hours: is earshot-poll.timer running?" if stale else ""),
                       renews=expires, auto=True, last_refreshed=_mtime(p), known=not stale,
                       fix="Reconnect the account at https://nathanielmann.ca/music.", now=now))
    return out


def kasa(now, health):
    path = ROOT / "data" / "kasa-token.json"
    if not path.exists():
        return []
    h = health.get("int-kasa")
    return [row("kasa", "Kasa smart switches", "APIs", "hyde",
                detail="No expiry date in the saved login; Benji renews it when it uses the lights.",
                last_refreshed=_mtime(path), health=h, known=h is not None,
                fix="In a terminal on hyde: `cd ~/benji && .venv/bin/python -m benji.tools.kasa login`.",
                now=now)]


def onedrive(now, health):
    path = HOME / ".config" / "onedrive" / "refresh_token"
    last = _mtime(path)
    if last is None:
        return []
    h = health.get("onedrive.service")
    return [row("onedrive", "OneDrive sync (hyde)", "APIs", "hyde",
                detail="The OneDrive client renews its sign-in as it syncs. The date is an estimate: "
                       "Microsoft drops a refresh token that goes unused for 90 days.",
                auto=True, sign_in_by=last + MICROSOFT_IDLE_DAYS * 86400, estimated=True,
                last_refreshed=last, health=h, known=h is not None,
                fix="In a terminal on hyde: `onedrive --reauth`, then `systemctl --user restart onedrive`.",
                now=now)]


def trello(now, health, state, env):
    if not (env.get("TRELLO_KEY") and env.get("TRELLO_TOKEN")):
        return []
    net = (state.get("net") or {}).get("trello") or {}
    h = health.get("int-trello")
    hard = _secs(net.get("expires"))
    if net.get("never"):
        detail = "Trello says this token never expires."
    elif hard:
        detail = "Trello gives this token an expiry date."
    elif net.get("error"):
        detail = f"Its expiry couldn't be checked: {net['error']}."
    else:
        detail = "Its expiry hasn't been checked yet."
    if net.get("refused"):
        h = {"status": "down", "detail": "Trello refused the token."}
    return [row("trello", "Trello", "APIs", "hyde", detail=detail, sign_in_by=hard, health=h,
                known=h is not None or bool(net.get("never") or hard), checked=net.get("at") and int(net["at"]),
                fix="Make a new token from https://trello.com/app-key (the Token link), put it in "
                    "~/benji/.env as TRELLO_TOKEN, then restart benji.service.", now=now)]


def github(now, state):
    if not _github_token():
        return []
    net = (state.get("net") or {}).get("github") or {}
    hard = _secs(net.get("expires"))
    if net.get("refused"):
        health = {"status": "down", "detail": "GitHub refused the token."}
    else:
        health = None
    if net.get("never"):
        detail = "GitHub says this token has no expiry date."
    elif hard:
        detail = "Used for git push to GitHub."
    elif net.get("error"):
        detail = f"Its expiry couldn't be checked: {net['error']}."
    else:
        detail = "Its expiry hasn't been checked yet."
    return [row("github", "GitHub token (git push)", "APIs", "hyde", detail=detail, sign_in_by=hard,
                health=health, known=bool(net.get("never") or hard),
                checked=net.get("at") and int(net["at"]),
                fix="Make a new token at https://github.com/settings/tokens and replace the one in "
                    "~/.git-credentials.", now=now)]


def _github_token():
    try:
        lines = (HOME / ".git-credentials").read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        m = re.match(r"https://[^:/@]*:([^@]+)@github\.com", line.strip())
        if m:
            return m[1]
    return None


def check_trello(env):
    import requests
    try:
        r = requests.get(f"https://api.trello.com/1/tokens/{env['TRELLO_TOKEN']}",
                         params={"key": env["TRELLO_KEY"], "fields": "dateExpires"}, timeout=15)
    except requests.RequestException as e:  # its text has the URL, so the token
        raise RuntimeError(f"Trello didn't answer ({type(e).__name__})") from None
    if r.status_code in (400, 401, 404):
        return {"refused": True}
    if r.status_code != 200:
        raise RuntimeError(f"Trello answered {r.status_code}")
    expires = r.json().get("dateExpires")
    return {"expires": _secs(expires), "never": expires is None}


def check_github():
    import requests
    token = _github_token()
    try:
        r = requests.get("https://api.github.com/user", timeout=15,
                         headers={"Authorization": f"token {token}", "Accept": "application/vnd.github+json"})
    except requests.RequestException as e:
        raise RuntimeError(f"GitHub didn't answer ({type(e).__name__})") from None
    if r.status_code == 401:
        return {"refused": True}
    if r.status_code != 200:
        raise RuntimeError(f"GitHub answered {r.status_code}")
    expires = r.headers.get("github-authentication-token-expiration")
    return {"expires": _secs(expires), "never": not expires}


def refresh_net(now=None, checks=None):
    """Ask Trello and GitHub for their tokens' expiry, if due. Returns {name: ok?}."""
    now = time.time() if now is None else now
    if checks is None:
        env = _env()
        checks = {}
        if env.get("TRELLO_KEY") and env.get("TRELLO_TOKEN"):
            checks["trello"] = lambda: check_trello(env)
        if _github_token():
            checks["github"] = check_github
    seen = load_state().get("net") or {}
    done = {}
    for name, check in checks.items():
        last = seen.get(name) or {}
        if now - (last.get("tried") or 0) < (NET_RETRY if last.get("error") else NET_EVERY):
            continue
        try:
            entry = {**check(), "at": now, "tried": now, "error": None}
            done[name] = True
        except Exception as e:  # noqa: BLE001
            entry = {**last, "tried": now, "error": str(e) if isinstance(e, RuntimeError) else type(e).__name__}
            done[name] = False

        def put(s, name=name, entry=entry):
            s.setdefault("net", {})[name] = entry
        _update_state(put)
    return done


# School sites ---------------------------------------------------------------------------------

CHROME_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)


def _chrome_time(value):
    if not value:
        return None
    return int((CHROME_EPOCH + timedelta(microseconds=value)).timestamp())


def microsoft_cookie(site):
    """(expiry, last updated) of the Microsoft 'stay signed in' cookie for a school site: from
    the sign-in browser's profile (read from a copy, so a running browser is never disturbed),
    else from the saved cookies. (None, None) if there isn't one."""
    db = ROOT / "data" / f"{site}-profile" / "Default" / "Cookies"
    if db.exists():
        folder = tempfile.mkdtemp(prefix="benji-cookies-")
        try:
            copy = Path(folder) / "Cookies"
            shutil.copy(db, copy)
            con = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
            try:
                got = con.execute(
                    "SELECT expires_utc, last_update_utc FROM cookies WHERE name = 'ESTSAUTHPERSISTENT' "
                    "AND host_key LIKE '%login.microsoftonline.com' ORDER BY expires_utc DESC LIMIT 1").fetchone()
            finally:
                con.close()
            if got and got[0]:
                return _chrome_time(got[0]), _chrome_time(got[1])
        except (OSError, sqlite3.Error):
            pass
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    cookies = _json(ROOT / "data" / f"{site}-cookies.json")
    path = ROOT / "data" / f"{site}-cookies.json"
    if isinstance(cookies, dict):
        cookies = cookies.get("cookies")
    best = None
    for c in cookies if isinstance(cookies, list) else []:
        if isinstance(c, dict) and c.get("name") == "ESTSAUTHPERSISTENT":
            exp = _secs(c.get("expires"))
            if exp and (best is None or exp > best):
                best = exp
    return (best, _mtime(path)) if best else (None, None)


def school(now, health, env):
    out = []
    sites = [("onq", "OnQ", "", False),
             ("smith", "Smith Learning", " smith", bool(env.get("SMITH_USER") and env.get("SMITH_PASSWORD")))]
    for site, name, arg, has_password in sites:
        if not ((ROOT / "data" / f"{site}-profile").exists() or (ROOT / "data" / f"{site}-cookies.json").exists()):
            continue
        hard, updated = microsoft_cookie(site)
        h = health.get(f"int-{site}")
        if has_password:
            detail = ("Benji signs in with the username and password in .env, so the Microsoft "
                      "cookie's date isn't a deadline.")
            hard_shown = None
        else:
            detail = (f"The {name} session itself lasts hours and Benji renews it from Microsoft's "
                      "'stay signed in' cookie; after that cookie's date Microsoft wants a full "
                      "sign-in with MFA. Each renewal can push the date back.")
            hard_shown = hard
        out.append(row(site, name, "School sites", "hyde", detail=detail, sign_in_by=hard_shown,
                       last_refreshed=updated, health=h, known=h is not None or hard is not None,
                       auto=True,
                       fix=f"In a terminal on hyde: `cd ~/benji && .venv/bin/python -m benji.tools.onq "
                           f"login{arg}` (a browser opens on hyde's screen; tick Stay signed in).",
                       now=now))
    return out


# Tailscale ----------------------------------------------------------------------------------------

DEVICE_NAMES = {"nates-laptop": "laptop"}


def tailscale_status(now=None):
    now = time.time() if now is None else now
    if _tailscale["status"] is not None and now - _tailscale["at"] < TAILSCALE_EVERY:
        return _tailscale["status"]
    try:
        r = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=8)
        status = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        status = None
    _tailscale.update(at=now, status=status)
    return status


def tailscale(now, status):
    if not status:
        return [row("tailscale", "Tailscale", "Devices", "hyde", known=False,
                    detail="Tailscale didn't answer, so the devices' key expiry is unknown.",
                    fix="Run `tailscale status` on hyde; `sudo systemctl restart tailscaled` if it's stuck.",
                    now=now)]
    out = []
    nodes = [status.get("Self") or {}] + list((status.get("Peer") or {}).values())
    for node in nodes:
        host = node.get("HostName") or ""
        if not host or host == "funnel-ingress-node":
            continue
        expiry = _secs(node.get("KeyExpiry"))
        if expiry is None and not node.get("Expired"):
            continue  # key expiry turned off: nothing to watch
        device = DEVICE_NAMES.get(host.lower(), host.lower())
        windows = (node.get("OS") or "").lower() == "windows"
        out.append(row(f"tailscale-{device}", "Tailscale key", "Devices", device,
                       detail=("Online." if node.get("Online") else "Offline now.")
                       + " After this date the device drops off the tailnet until it signs in again.",
                       sign_in_by=expiry, ended=bool(node.get("Expired")),
                       fix=(f"On {device}: Tailscale in the tray → Log in" if windows else
                            f"On {device}: `sudo tailscale up --force-reauth`")
                       + "; or turn off key expiry for it at https://login.tailscale.com/admin/machines.",
                       now=now))
    return out


# Everything else in the health scan's Connections ------------------------------------------------

KNOWN_HEALTH = {"int-anthropic", "int-discord", "int-icloud", "int-zoho", "int-mcp", "int-google",
                "int-spotify", "int-kasa", "int-trello", "int-onq", "int-smith", "int-onedrive",
                "int-claude_code"}


def plain_keys(now, health, env):
    out = []
    specs = [
        ("anthropic", "Anthropic API key (Benji)", "ANTHROPIC_API_KEY", "int-anthropic",
         "Make a new key at https://console.anthropic.com/settings/keys, put it in ~/benji/.env as "
         "ANTHROPIC_API_KEY, then restart benji.service."),
        ("discord", "Discord bot token", "DISCORD_TOKEN", "int-discord",
         "Discord developer portal → the bot → Reset Token; put it in ~/benji/.env as DISCORD_TOKEN, "
         "then restart benji.service."),
        ("icloud", "iCloud app password (calendar)", "ICLOUD_APP_PASSWORD", "int-icloud",
         "Make a new app-specific password at https://account.apple.com, put it in ~/benji/.env as "
         "ICLOUD_APP_PASSWORD, then restart benji.service."),
        ("zoho", "Zoho Mail app password", "ZOHO_APP_PASSWORD", "int-zoho",
         "Make a new app password in Zoho's account security settings, put it in ~/benji/.env as "
         "ZOHO_APP_PASSWORD, then restart benji.service."),
        ("mcp", "Benji's MCP token", "MCP_TOKEN", "int-mcp",
         "It's Benji's own: change MCP_TOKEN in ~/benji/.env and the connector URL together."),
    ]
    for id, name, key, health_id, fix in specs:
        if env.get(key):
            out.append(_no_expiry(id, name, health_id, health, now, fix))
    for id, r in health.items():
        if r.get("group") != "Connections" or id in KNOWN_HEALTH or r.get("status") not in ("ok", "down"):
            continue
        out.append(_no_expiry(f"health-{id}", r.get("name") or id, id, health, now,
                              r.get("fix") or "See Panel → Health.",
                              detail="No expiry date known; shown from Benji's health scan.",
                              group="Other sign-ins"))
    return out


# All of it ------------------------------------------------------------------------------------------

def _tz():
    try:
        from benji.hub import bus
        return ZoneInfo((bus.get("now") or {}).get("tz") or HOME_TZ)
    except Exception:  # noqa: BLE001
        return ZoneInfo(HOME_TZ)


def rows(now=None, status=None):
    """Every row, grouped (GROUPS order) and, inside a group, the worst first. Cheap: file reads,
    a cached tailscale status and the saved network answers."""
    now = time.time() if now is None else now
    health, state, env = _health(), load_state(), _env()
    parts = [lambda: claude_hyde(now, health), lambda: claude_remote(now, state),
             lambda: plain_keys(now, health, env), lambda: google(now, health, state),
             lambda: spotify(now, health), lambda: trello(now, health, state, env),
             lambda: github(now, state), lambda: kasa(now, health), lambda: onedrive(now, health),
             lambda: school(now, health, env),
             lambda: tailscale(now, status if status is not None else tailscale_status(now))]
    out = []
    for part in parts:
        try:
            out += part()
        except Exception:  # noqa: BLE001: one unreadable source mustn't hide the rest
            log.exception("logins: a source failed")
    rank = {s: i for i, s in enumerate(("expired", "down", "expiring", "unknown", "ok"))}
    group = {g: i for i, g in enumerate(GROUPS)}
    out.sort(key=lambda r: (group.get(r["group"], len(GROUPS)), rank[r["status"]],
                            r["sign_in_by"] or float("inf")))
    return out


def snapshot(now=None):
    now = time.time() if now is None else now
    return {"generated": int(now), "warn_days": WARN_DAYS, "rows": rows(now)}


# Heads-ups in #benji -----------------------------------------------------------------------------

def _when(t, tz):
    return datetime.fromtimestamp(t, tz).strftime("%a %d %b %H:%M")


def _stage(r, now, tz):
    hard = r.get("sign_in_by")
    if hard is None:
        return None
    left = hard - now
    if r["status"] == "expired" or left <= 0:
        return "day"
    if datetime.fromtimestamp(hard, tz).date() == datetime.fromtimestamp(now, tz).date():
        return "day"
    if left <= HEADS_UP_DAYS * 86400:
        return "soon"
    return None


def message(r, stage, now, tz):
    where = f" on {r['device']}"
    hard = r["sign_in_by"]
    fix = f"\nTo fix: {r['fix']}" if r.get("fix") else ""
    guess = " (estimated)" if r.get("estimated") else ""
    if stage == "soon":
        days = max(1, round((hard - now) / 86400))
        return (f"⏳ **{r['name']}**{where} needs signing in again by {_when(hard, tz)}{guess} "
                f"({days} day{'s' if days != 1 else ''}).{fix}\n(Benji app → Logins has the rest.)")
    if hard > now:
        return f"⚠️ **{r['name']}**{where} runs out today at {_when(hard, tz)[-5:]}{guess}.{fix}"
    return f"⚠️ **{r['name']}**{where} has run out: it needs signing in again.{fix}"


def post(text):
    """Post in #benji through the running Benji (benji.tell's socket). True if it was posted."""
    import socket
    from benji import events
    line = json.dumps({"cmd": "post", "task": "", "text": text}).encode() + b"\n"
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(15)
            s.connect(str(events.SOCKET))
            s.sendall(line)
            reply = json.loads(s.makefile().readline() or "{}")
    except (OSError, ValueError) as e:
        log.warning("logins: couldn't post a heads-up (%s)", type(e).__name__)
        return False
    if not reply.get("ok"):
        log.warning("logins: heads-up not posted: %s", reply.get("error"))
    return bool(reply.get("ok"))


def heads_up(found, now=None, send=None, tz=None):
    """Tell #benji about each hard expiry HEADS_UP_DAYS before and on the day, once each per
    credential per expiry date. Returns the messages posted."""
    now = time.time() if now is None else now
    send = send or post
    tz = tz or _tz()
    told = dict(load_state().get("told") or {})
    sent = []
    for r in found:
        stage = _stage(r, now, tz)
        if not stage:
            continue
        key = f"{r['id']}@{int(r['sign_in_by'])}"
        if stage in told.get(key, []):
            continue
        text = message(r, stage, now, tz)
        if not send(text):
            continue  # tried again next time
        told[key] = sorted(set(told.get(key, [])) | {stage, "soon"})  # the day covers "soon"
        sent.append(text)
    cutoff = now - TOLD_KEEP_DAYS * 86400
    kept = {k: v for k, v in told.items() if int(k.rsplit("@", 1)[1]) > cutoff}

    def put(s):
        s["told"] = kept
    if kept != (load_state().get("told") or {}):
        _update_state(put)
    return sent


def tick(now=None):
    """The background check: network reads that are due, then the heads-ups."""
    refresh_net(now)
    refresh_remote(now)
    return heads_up(rows(now), now)


# The hub's route and background loop -------------------------------------------------------------

LOOP = web.AppKey("logins_loop", object)


async def get_logins(request):
    return web.json_response(await asyncio.to_thread(snapshot))


async def _run(app):
    await asyncio.sleep(LOOP_FIRST)
    while True:
        try:
            await asyncio.to_thread(tick)
        except Exception:  # noqa: BLE001: the loop must keep going
            log.exception("logins: background check failed")
        await asyncio.sleep(LOOP_EVERY)


async def _start(app):
    app[LOOP] = asyncio.create_task(_run(app))


async def _stop(app):
    task = app.get(LOOP)
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def routes(app, poll=True):
    """GET /api/v2/logins, and (when the hub polls) the background check."""
    app.router.add_get("/api/v2/logins", get_logins)
    if poll:
        app.on_startup.append(_start)
        app.on_cleanup.append(_stop)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    refresh_net()
    refresh_remote()
    for r in rows():
        hard = datetime.fromtimestamp(r["sign_in_by"]).strftime("%Y-%m-%d %H:%M") if r["sign_in_by"] else "-"
        print(f"{r['status']:9} {r['group']:14} {r['device']:10} {r['name']:40} sign in by {hard}"
              f"{' (est.)' if r['estimated'] else ''}")
