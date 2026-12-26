"""What the now, calendar, needs_you, log, service and plans sections are read from:

- now: the running Benji's owner_location and get_weather tools, over its MCP port on this
  machine (as quattro's feed, benji.display, asks them), so the hub never asks the phone itself;
  if Benji can't be reached, benji.whereabouts here (what the owner said, else Kingston).
- calendar: Apple Calendar through benji.tools.icloud_calendar.events (get_events' source).
- needs_you: the laptop's questions and windows stopped at a prompt (hub.tasks), overdue cards
  on the Trello todo board (benji.tools.trello.open_cards, as proactive's reminders read them)
  and checks that are down in Benji's last health scan (benji.health.latest).
- log: data/exchanges.jsonl (benji.learn), data/sent.jsonl (benji.notify), the Benji window's
  turns (~/.claude/benji-window-turns.jsonl, llm.WINDOW_TURNS) and the task logs: the same
  sources as search_history.
- service: systemctl --user for benji.service and benji-panel.service.
- plans: benji.hub.plans.current() once that module exists; until then the plan sampler's
  data/claude-plan/*.jsonl, told apart by account from the weekly reset time.
"""

import importlib
import json
import logging
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from benji import config, display, health, learn, notify, whereabouts
from benji.hub import bus, tasks
from benji.hub.poller import Kept, complain, recovered
from benji.panel import reports
from benji.tools import trello
from benji.tools.clock import TZ, zone

log = logging.getLogger("benji.hub")

HUB_VERSION = "1.0"
WINDOW_TURNS = Path.home() / ".claude" / "benji-window-turns.jsonl"  # llm.WINDOW_TURNS
PLAN_DIR = config.ROOT / "data" / "claude-plan"
LOG_ITEMS = 30
LOG_TAIL = 96 * 1024  # bytes read from the end of each log
HEALTH_FRESH = 2 * 3600  # seconds: an older health scan isn't shown
SIGNED_IN_FRESH = 40 * 60  # seconds: the newest plan sample's account counts as signed in this long
PLAN_DAYS = 14  # days of samples read for the account that isn't signed in
WEEK = 7 * 86400
# Accounts told apart by when their weekly window resets, local time (hour of the week).
ACCOUNTS = [("nate", "Nate", 3, 2 * 60),   # Thursday 02:00
            ("mom", "Mom", 1, 23 * 60)]    # Tuesday 23:00
RESET_SLACK = 120  # minutes either side of an account's reset time that still count as it
VIA = {"voice", "discord", "text", "email", "terminal", "claude", "window"}

# Nothing here asks the phone where it is (that takes a minute): the running Benji does that.
whereabouts._started = True


def _clip(text, limit=200):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rsplit(" ", 1)[0] + "…"


# now ---------------------------------------------------------------------------------------

def _where_from_benji():
    return display._benji("owner_location")


def _weather_from_benji():
    return display._benji("get_weather", place="", days=1)


_where = Kept("owner location (Benji's MCP)", _where_from_benji, 60)
_weather = Kept("weather (Benji's MCP)", _weather_from_benji, 900, retry=120)
_last_place = {"place": None}


def weather_line(reading):
    """"−4 °C clear sky" from get_weather's answer, or None."""
    m = re.match(r"\s*(.*?),\s*(-?[\d.]+)\s*°C", (reading or {}).get("now") or "")
    if not m:
        return None
    degrees = round(float(m[2]))
    sign = "−" if degrees < 0 else ""
    return f"{sign}{abs(degrees)} °C {m[1].strip()}".strip()


def where_note(where):
    source = where.get("source")
    if source == "phone":
        return "from your phone's location"
    if source == "owner":
        return "you said so"
    if source == "calendar":
        return f"from your calendar: {where['trip']}" if where.get("trip") else "from your calendar"
    return None


def now():
    where = _where.get()
    if not where:  # Benji can't be reached: what the owner said, else home
        where = whereabouts.current()
    place = (where.get("place") or "").split(",")[0].strip() or "away (place not said)"
    if _last_place["place"] not in (None, place):
        _weather.expire()  # somewhere else now
    _last_place["place"] = place
    tz = where.get("tz") or bus.HOME_TZ
    return {"place": place, "tz": tz, "home_tz": bus.HOME_TZ,
            "weather": weather_line(_weather.get()), "where_note": where_note(where),
            "offsets": offsets(tz, bus.HOME_TZ)}


def offsets(*zones):
    """Each zone's UTC offset now, in seconds, from hyde's tzdata. The app formats times with
    these rather than its own copy: WebKitGTK's bundled ICU predates British Columbia's move to
    permanent UTC-7 (1 Nov 2026), so it put Vancouver an hour off."""
    out = {}
    for name in zones:
        try:
            out[name] = int(datetime.now(ZoneInfo(name)).utcoffset().total_seconds())
        except Exception:  # an unknown zone: the app falls back to its own
            pass
    return out


# calendar ----------------------------------------------------------------------------------

def _owner_tz():
    try:
        return zone((bus.get("now") or {}).get("tz") or bus.HOME_TZ)
    except ValueError:
        return TZ


def _stamp(value, tz):
    if isinstance(value, datetime):
        return int(value.timestamp())
    return int(datetime.combine(value, datetime.min.time(), tz).timestamp())


def calendar(now_dt=None, events=None):
    from benji.tools import icloud_calendar as cal
    tz = _owner_tz()
    now_dt = now_dt or datetime.now(tz)
    start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    found = (events or cal.events)(start, start + timedelta(days=8))
    out = [{"id": cal.event_id(e), "start": _stamp(e["start"], tz), "end": _stamp(e["end"], tz),
            "all_day": not isinstance(e["start"], datetime), "title": e["title"],
            "where": e.get("location") or ""} for e in found]
    return sorted(out, key=lambda e: (e["start"], not e["all_day"], e["title"]))


# needs_you ---------------------------------------------------------------------------------

def _overdue_items():
    now = datetime.now(TZ)
    cards = sorted((c for c in trello.open_cards() if c["due"] and c["due"] < now),
                   key=lambda c: c["due"])
    return [{"id": f"todo-{c['id']}", "kind": "overdue", "title": c["name"],
             "detail": f"Overdue since {c['due'].day} {c['due']:%b}" + (
                 f", on {c['list']}" if c.get("list") else ""),
             "expires": None, "actions": []} for c in cards]


def _health_items():
    saved = health.latest()
    if not saved or time.time() - (saved.get("t") or 0) > HEALTH_FRESH:
        return []
    return [{"id": f"health-{r['id']}", "kind": "alert", "title": f"{r['name']} is down",
             "detail": reports.mask(r.get("detail") or "") + (
                 f" To fix: {reports.mask(r['fix'])}" if r.get("fix") else ""),
             "expires": None, "actions": []}
            for r in saved.get("results", []) if r.get("status") == "down"]


_overdue = Kept("overdue todos (Trello)", _overdue_items, 300, default=[], retry=120)
_health = Kept("health scan", _health_items, 60, default=[])


def _chat_items():
    """Chat conversations' waiting permission requests (benji.hub.chat), if chat is mounted."""
    chat = sys.modules.get("benji.hub.chat")
    if chat is None or not hasattr(chat, "needs_you"):
        return []
    try:
        items = chat.needs_you()
        recovered("chat.needs_you()")
        return list(items or [])
    except Exception as e:  # noqa: BLE001: the other items still show
        complain("chat.needs_you()", e)
        return []


def needs_you():
    """Permission requests first (the laptop's, then chat's), then windows waiting at a prompt,
    overdue todos and health alerts."""
    return (tasks.approvals() + _chat_items() + tasks.waiting_windows() + _overdue.get()
            + _health.get())


# log ---------------------------------------------------------------------------------------

class Tail:
    """A log's last lines as parsed records, read again only when the file has changed."""

    def __init__(self, path, tail=LOG_TAIL):
        self.path, self.tail = Path(path), tail
        self.key, self.records = None, []

    def read(self):
        try:
            st = self.path.stat()
        except OSError:
            self.key, self.records = None, []
            return []
        key = (st.st_mtime, st.st_size)
        if key != self.key:
            with open(self.path, "rb") as f:
                f.seek(max(0, st.st_size - self.tail))
                lines = f.read().decode("utf-8", errors="replace").splitlines()
            lines = lines[1:] if st.st_size > self.tail else lines
            records = []
            for line in lines:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
            self.key, self.records = key, records
        return self.records


_tails = {"exchanges": Tail(learn.EXCHANGES), "sent": Tail(notify.SENT_FILE),
          "window": Tail(WINDOW_TURNS)}


def _plain(text):
    return tasks._MARKS.sub(lambda m: m.group(1) or "", str(text or ""))


def _said(heard, reply):
    reply = _clip(_plain(reply), 200)
    if heard:
        return _clip(f"“{_clip(_plain(heard), 70)}” → {reply}", 200)
    return reply


def _time(text):
    return datetime.fromisoformat(text).timestamp()


def log_items(now=None):
    items = []
    for r in _tails["exchanges"].read():
        try:
            via = r["channel"] if r.get("channel") in VIA else "window"
            items.append({"t": int(_time(r["time"])), "via": via,
                          "text": _said(r.get("heard"), r.get("said") or r.get("reply"))})
        except (KeyError, ValueError, TypeError):
            continue
    for r in _tails["window"].read():
        try:
            items.append({"t": int(_time(r["time"])), "via": "window",
                          "text": _said(r.get("heard"), r.get("reply"))})
        except (KeyError, ValueError, TypeError):
            continue
    last_sent = {}
    for r in _tails["sent"].read():
        try:
            t, text = float(r["at"]), _clip(_plain(r["text"]))
        except (KeyError, ValueError, TypeError):
            continue
        if text in last_sent and t - last_sent[text] < 10:
            continue  # said aloud and posted in #benji: one thing
        last_sent[text] = t
        items.append({"t": int(t), "via": "sent", "text": text})
    for entry in tasks.hyde_tasks(now):
        items.append({"t": int(entry["t"]), "via": "task",
                      "text": f"Started local task “{entry.get('name') or 'task'}” on hyde"})
    for entry in tasks.laptop_tasks(now):
        items.append({"t": int(entry["t"]), "via": "task",
                      "text": f"Started local task “{entry.get('name') or 'task'}” on the laptop"})
    for done in bus.get("finished") or []:
        items.append({"t": done["finished"], "via": "task",
                      "text": f"Finished “{done['name']}” on {done['device']}"})
    items += tasks.events()
    items = [i for i in items if i["text"]]
    items.sort(key=lambda i: -i["t"])
    return items[:LOG_ITEMS]


# service -----------------------------------------------------------------------------------

def _git_version():
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=config.ROOT, timeout=5,
                           capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


_VERSION = None


def version():
    global _VERSION
    if _VERSION is None:
        commit = _git_version()
        _VERSION = HUB_VERSION + (f" ({commit})" if commit else "")
    return _VERSION


def service():
    r = subprocess.run(["systemctl", "--user", "is-active", "benji.service", "benji-panel.service"],
                       capture_output=True, text=True, timeout=10)
    states = r.stdout.split()
    if len(states) != 2:
        raise RuntimeError(f"systemctl said {r.stdout.strip()!r}")
    return {"benji": "up" if states[0] == "active" else "down",
            "panel": "up" if states[1] == "active" else "down", "hub_version": version()}


# plans -------------------------------------------------------------------------------------

def account_of(weekly_resets, tz=TZ):
    """"nate" or "mom" from a weekly reset time (epoch), or None if it's neither's."""
    if not weekly_resets:
        return None
    when = datetime.fromtimestamp(weekly_resets, tz)
    minute = when.weekday() * 1440 + when.hour * 60 + when.minute + when.second / 60
    best = None
    for account, _, day, at in ACCOUNTS:
        gap = abs(minute - (day * 1440 + at)) % (7 * 1440)
        gap = min(gap, 7 * 1440 - gap)
        if gap <= RESET_SLACK and (best is None or gap < best[0]):
            best = (gap, account)
    return best[1] if best else None


def _samples(days=PLAN_DAYS, folder=None):
    folder = folder or PLAN_DIR
    try:
        files = sorted(folder.glob("*.jsonl"))[-days:]
    except OSError:
        return []
    out = []
    for path in files:
        try:
            lines = path.read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
                float(row["t"])
            except (ValueError, KeyError, TypeError):
                continue
            out.append(row)
    return out


def plans_from_samples(now=None, rows=None):
    now = now or time.time()
    rows = _samples() if rows is None else rows
    latest = {}
    newest = None
    for row in rows:
        account = account_of(row.get("weekly_resets"))
        if newest is None or row["t"] > newest["t"]:
            newest = {**row, "account": account}
        if account and (account not in latest or row["t"] > latest[account]["t"]):
            latest[account] = row
    signed_in = newest["account"] if newest and now - newest["t"] <= SIGNED_IN_FRESH else None
    out = []
    for account, label, _, _ in ACCOUNTS:
        row = latest.get(account)
        item = {"account": account, "label": label, "signed_in": account == signed_in,
                "read_at": int(row["t"]) if row else None, "five_hour": 0.0,
                "five_hour_resets": None, "weekly": 0.0, "weekly_resets": None}
        if row:
            five, five_at = row.get("five_hour"), row.get("five_hour_resets")
            if five is not None and five_at and five_at > now:
                item["five_hour"], item["five_hour_resets"] = float(five), int(five_at)
            weekly, weekly_at = row.get("weekly"), row.get("weekly_resets")
            if weekly_at:
                if weekly_at > now:
                    item["weekly"] = float(weekly or 0.0)
                else:  # a new week since that reading
                    weekly_at += WEEK * (int((now - weekly_at) // WEEK) + 1)
                item["weekly_resets"] = int(weekly_at)
        out.append(item)
    return out


def _plans_module():
    try:
        return importlib.import_module("benji.hub.plans")
    except ImportError:
        return None
    except Exception as e:  # noqa: BLE001: a broken plans.py mustn't stop the section
        complain("benji.hub.plans import", e)
        return None


def plans():
    module = _plans_module()
    if module is not None and hasattr(module, "current"):
        try:
            value = module.current()
            recovered("plans.current()")
            return value
        except Exception as e:  # noqa: BLE001: fall back to the samples
            complain("plans.current()", e)
    return plans_from_samples()

