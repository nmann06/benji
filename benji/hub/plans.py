"""The `plans` section of the hub's State (~/benji-v2/API.md): how full each saved Claude account's
5-hour and weekly windows are, Nate's and Mom's, whichever is signed in.

current() is cheap: it reads the newest data/claude-plan row for each account (benji.plan_usage
says how rows are told apart) and, when an account's newest row is old enough, starts a background
read so the next call has fresh numbers. The Panel's sampler already reads the signed-in account
every 10 minutes through Claude Code; here only the other account is read every SAMPLE_SECONDS,
plus the signed-in one if the Panel's readings have stopped.

Reads never refresh a token or write a credentials file (benji.plan_usage.read_account): the
account that isn't signed in is read only while its saved access token is still valid, about 8
hours after it was last signed in. After that its last reading is shown, with read_at saying when.

    python -m benji.hub.plans            prints current() as JSON after one read of each account
"""

import json
import threading
import time
from datetime import date, timedelta
from pathlib import Path

from benji import plan_usage

SAMPLE_SECONDS = 10 * 60  # the other account, read every this often while its token is valid
PANEL_GRACE = 25 * 60     # the signed-in account is read here only if the Panel's newest is older
LOOK_BACK_DAYS = 21       # how far back to look for an account's last reading
FIELDS = ("five_hour", "five_hour_resets", "weekly", "weekly_resets")

_lock = threading.Lock()
_thread = None
_tried = {}   # account -> when a read was last started (so a failing one isn't retried every call)
_errors = {}  # account -> why the last read failed (for the log; never contains a token)
_files = {}   # path -> (mtime_ns, size, [rows])


def _rows(path):
    try:
        st = path.stat()
    except OSError:
        _files.pop(path, None)
        return []
    known = _files.get(path)
    if known and known[:2] == (st.st_mtime_ns, st.st_size):
        return known[2]
    rows = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("t"), (int, float)):
            rows.append(row)
    _files[path] = (st.st_mtime_ns, st.st_size, rows)
    return rows


def _reset_hours(rows):
    """RESET_HOURS, corrected by the newest row each account has its name on (in case a plan's
    week moves)."""
    hours = dict(plan_usage.RESET_HOURS)
    seen = set()
    for row in reversed(rows):
        name = row.get("account")
        if name in hours and name not in seen and isinstance(row.get("weekly_resets"), (int, float)):
            hours[name] = plan_usage._hour_of_week(row["weekly_resets"])
            seen.add(name)
    return hours


def latest(folder=None, today=None):
    """{account: its newest data/claude-plan row}, looking back LOOK_BACK_DAYS."""
    folder = Path(folder or plan_usage.DATA)
    today = today or date.today()
    days = [today - timedelta(days=i) for i in range(LOOK_BACK_DAYS)]
    found = {}
    for day in days:
        rows = _rows(folder / f"{day.isoformat()}.jsonl")
        if not rows:
            continue
        hours = _reset_hours(rows)  # older days' rows have no names: the defaults do for them
        for row in reversed(rows):
            name = plan_usage.account_of(row, hours)
            if name and name not in found:
                found[name] = row
        if len(found) == len(plan_usage.ACCOUNTS):
            break
    return found


def _due(name, newest, signed, now):
    if now - _tried.get(name, 0) < SAMPLE_SECONDS:
        return False
    age = now - newest["t"] if newest else float("inf")
    return age >= (PANEL_GRACE if signed else SAMPLE_SECONDS)


def sample(now=None, folder=None):
    """Read each saved account that's due and append its row. Returns {account: row or error}."""
    now = time.time() if now is None else now
    newest = latest(folder)
    live = plan_usage.signed_in()
    out = {}
    for name in plan_usage.saved_accounts():
        if not _due(name, newest.get(name), name == live, now):
            continue
        _tried[name] = now
        token, signed = plan_usage.token_for(name, now)
        if token is None:
            out[name] = _errors[name] = "no valid access token (not refreshed here)"
            continue
        try:
            usage = plan_usage.fetch(token)
        except RuntimeError as e:
            out[name] = _errors[name] = str(e)
            continue
        row = plan_usage.row(usage, name, signed, now=time.time())
        plan_usage.append(row, folder)
        _errors.pop(name, None)
        out[name] = row
    return out


def _sample_in_background():
    global _thread
    with _lock:
        if _thread and _thread.is_alive():
            return
        _thread = threading.Thread(target=_run_sample, name="benji-plans", daemon=True)
        _thread.start()


def _run_sample():
    try:
        sample()
    except Exception as e:  # a background read must never take the hub down
        _errors["*"] = f"{type(e).__name__}: {e}"


def entry(name, row, signed):
    """One `plans` item (API.md)."""
    row = row or {}
    return {"account": name, "label": plan_usage.LABELS[name], "signed_in": signed,
            "read_at": int(row["t"]) if isinstance(row.get("t"), (int, float)) else None,
            **{k: row.get(k) if isinstance(row.get(k), (int, float)) else None for k in FIELDS}}


def current(now=None, folder=None, background=True):
    """The `plans` section: one item per saved account, Nate's first."""
    now = time.time() if now is None else now
    newest = latest(folder)
    live = plan_usage.signed_in()
    names = plan_usage.saved_accounts()
    if live and live not in names:
        names = [n for n in plan_usage.ACCOUNTS if n in names or n == live]
    if background and any(_due(n, newest.get(n), n == live, now) for n in names):
        _sample_in_background()
    return [entry(n, newest.get(n), n == live) for n in names]


if __name__ == "__main__":
    for name, result in sample().items():
        print(f"{name}: {'read' if isinstance(result, dict) else result}")
    print(json.dumps(current(background=False), indent=2))
