"""The owner's Claude plan on the Usage page: how full its 5-hour and weekly windows are over time,
and how much of it each computer's Claude Code used.

PlanSampler (a task in the panel process) asks Claude Code for the plan's usage every
SAMPLE_SECONDS (`python -m benji.plan_usage --json`, in a child process since it needs
benji.config, which the panel doesn't load; no prompt is sent, so it uses none of the plan) and appends
{"t", "five_hour", "five_hour_resets", "weekly", "weekly_resets"} (percent, epoch) to
data/claude-plan/YYYY-MM-DD.jsonl.

Claude Code only reports the plan's use for the whole account, so each computer's share is
counted from its saved conversations instead: hyde's own (~/.claude/projects, every Claude Code
here: windows, /manager threads, project mode, scripts) and each other computer's Benji windows,
synced into ~/.claude/benji-synced/<computer>/ (conversation sync; other Claude Code on those
computers and claude.ai aren't seen). Each reply's tokens are priced at API rates (the Benji
window's stats.py) and turned into % of a 5-hour window at the window's learned rate (API
dollars per 1%, benji-window.json "budget_rate"), which is an estimate.
"""

import asyncio
import glob
import json
import logging
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from benji import token_log
from benji.panel import reports

log = logging.getLogger("benji.panel.claude_usage")

SAMPLE_SECONDS = 10 * 60
READ_TIMEOUT = 120  # seconds for benji.plan_usage (its own limit is 60)
ROOT = Path(__file__).resolve().parents[2]
CLAUDE_DIR = Path.home() / ".claude"
HERE = "hyde"
WINDOW_SETTINGS = CLAUDE_DIR / "benji-window.json"
DEFAULT_RATE = 21.0 / 100.0  # API dollars per 1% of a 5-hour window (benji_code/budget.RATE)
MAX_POINTS = 340  # the plan chart's buckets at most


def _dir():
    return reports.DATA / "claude-plan"


# The plan's own figures, sampled

def sample_row(usage, now=None):
    """A history row from plan_usage --json's output (resets in epoch seconds)."""
    five, week = usage.get("five_hour") or {}, usage.get("weekly") or {}
    return {"t": round(now or time.time(), 1), "five_hour": five.get("percent"),
            "five_hour_resets": five.get("resets"), "weekly": week.get("percent"),
            "weekly_resets": week.get("resets")}


def read_plan():
    """plan_usage --json's answer; raises RuntimeError."""
    try:
        done = subprocess.run([sys.executable, "-m", "benji.plan_usage", "--json"], cwd=ROOT,
                              capture_output=True, text=True, timeout=READ_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"couldn't run benji.plan_usage: {e}") from None
    if done.returncode:
        raise RuntimeError((done.stderr.strip().splitlines() or ["benji.plan_usage failed"])[-1])
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise RuntimeError("benji.plan_usage didn't answer in JSON") from None


def _append(row):
    path = _dir() / f"{date.fromtimestamp(row['t']).isoformat()}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(row) + "\n")


def samples(since):
    out = []
    day = date.fromtimestamp(since)
    while day <= date.today():
        try:
            lines = (_dir() / f"{day.isoformat()}.jsonl").read_text().splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("t"), (int, float)) and row["t"] >= since:
                out.append(row)
        day += timedelta(days=1)
    return out


class PlanSampler:
    def __init__(self):
        self.latest = None
        self.error = None

    def take(self):
        try:
            row = sample_row(read_plan())
        except RuntimeError as e:
            self.error = str(e)
            log.warning("couldn't read the plan's usage: %s", e)
            return None
        self.latest, self.error = row, None
        _append(row)
        return row

    async def run(self):
        while True:
            await asyncio.to_thread(self.take)
            await asyncio.sleep(SAMPLE_SECONDS)


def plan_series(since, until, rows):
    """The sampled percentages in at most MAX_POINTS equal buckets from since to until (each
    bucket's highest reading, None where nothing was read): {"bucket", "starts", "five_hour",
    "weekly"}."""
    span = max(until - since, 1)
    bucket = max(3600, -(-span // MAX_POINTS // 3600) * 3600)  # whole hours
    n = int(-(-span // bucket))
    five, week = [None] * n, [None] * n
    for row in rows:
        i = int((row["t"] - since) // bucket)
        if not 0 <= i < n:
            continue
        for series, key in ((five, "five_hour"), (week, "weekly")):
            v = row.get(key)
            if isinstance(v, (int, float)):
                series[i] = v if series[i] is None else max(series[i], v)
    return {"bucket": bucket, "starts": [since + i * bucket for i in range(n)],
            "five_hour": five, "weekly": week}


# Each computer's Claude Code, from its saved conversations

class _Scanner:
    """Replies read from the conversation files, kept per file and read again only when a file
    changes: {path: (mtime, size, {message id: (epoch, model, tokens)})}."""

    def __init__(self):
        self.files = {}

    def file(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return {}
        known = self.files.get(path)
        if known and known[0] == st.st_mtime and known[1] == st.st_size:
            return known[2]
        replies = {}
        try:
            with open(path, errors="replace") as f:
                for line in f:
                    if '"usage"' not in line or '"assistant"' not in line:
                        continue
                    try:
                        record = json.loads(line)
                        t = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
                    message = record.get("message") or {}
                    usage, model, mid = message.get("usage"), message.get("model"), message.get("id")
                    if (record.get("type") != "assistant" or not isinstance(usage, dict) or not mid
                            or not model or model == "<synthetic>"):
                        continue
                    # every block of a reply repeats its usage; the last line has the final count
                    replies[mid] = (t, model, usage)
        except OSError:
            return {}
        self.files[path] = (st.st_mtime, st.st_size, replies)
        return replies

    def computer(self, paths, since):
        """{message id: (epoch, model, usage)} of one computer's replies since `since`; a reply in
        more than one file (a resumed or forked conversation) counts once."""
        out = {}
        for path in paths:
            try:
                if os.path.getmtime(path) < since:
                    continue
            except OSError:
                continue
            for mid, reply in self.file(path).items():
                if reply[0] >= since:
                    out[mid] = reply
        return out

    def keep_only(self, paths):
        """Forget files no longer there (or no longer looked at)."""
        for gone in self.files.keys() - set(paths):
            del self.files[gone]


_scanner = _Scanner()


def computers():
    """[(name, [conversation files])]: hyde first, then each synced computer."""
    found = [(HERE, glob.glob(str(CLAUDE_DIR / "projects" / "**" / "*.jsonl"), recursive=True))]
    synced = CLAUDE_DIR / "benji-synced"
    if synced.is_dir():
        for d in sorted(p for p in synced.iterdir() if p.is_dir() and p.name != HERE):
            found.append((d.name, glob.glob(str(d / "**" / "*.jsonl"), recursive=True)))
    return found


def rate():
    """API dollars per 1% of a 5-hour window: the Benji window's learned figure, else its default."""
    try:
        saved = json.loads(WINDOW_SETTINGS.read_text()).get("budget_rate") or {}
        dollars, percent = float(saved["dollars"]), float(saved["percent"])
        if dollars > 0 and percent > 0:
            return dollars / percent, "learned"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return DEFAULT_RATE, "default"


def by_computer(days, today=None):
    """Each computer's Claude Code use per day for the last `days` days: {"computers": [name],
    "days": [{"date", "cost": {name: dollars}, "tokens": {name: tokens}}], "rate", "rate_source",
    "unpriced": {model: tokens}, "week": {name: dollars} (the last 7 days)}."""
    today = today or date.today()
    first = today - timedelta(days=days - 1)
    since = datetime.combine(min(first, today - timedelta(days=6)), datetime.min.time()).timestamp()
    stats = token_log.prices()
    names, index = [], {}
    out_days = [{"date": (first + timedelta(days=i)).isoformat(), "cost": {}, "tokens": {}} for i in range(days)]
    week_start = datetime.combine(today - timedelta(days=6), datetime.min.time()).timestamp()
    week, unpriced = {}, {}
    found = computers()
    _scanner.keep_only([p for _, paths in found for p in paths])
    for name, paths in found:
        names.append(name)
        for t, model, usage in _scanner.computer(paths, since).values():
            parts = {"input": usage.get("input_tokens") or 0, "output": usage.get("output_tokens") or 0,
                     "cache_read": usage.get("cache_read_input_tokens") or 0,
                     "cache_write": usage.get("cache_creation_input_tokens") or 0}
            long = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
            parts["cache_write_1h"] = min(long, parts["cache_write"])
            tokens = parts["input"] + parts["output"] + parts["cache_read"] + parts["cache_write"]
            price = stats.price_of(model) if stats else None
            dollars = stats.cost_of(price, parts) if price else 0.0
            if not price:
                unpriced[model] = unpriced.get(model, 0) + tokens
            if t >= week_start:
                week[name] = week.get(name, 0.0) + dollars
            i = (date.fromtimestamp(t) - first).days
            if 0 <= i < days:
                d = out_days[i]
                d["cost"][name] = d["cost"].get(name, 0.0) + dollars
                d["tokens"][name] = d["tokens"].get(name, 0) + tokens
    per_percent, source = rate()
    return {"computers": names, "days": out_days, "rate": per_percent, "rate_source": source,
            "unpriced": unpriced, "week": week, "priced": stats is not None}


def history(days, sampler=None, now=None):
    """Everything the Usage page shows about the plan for the last `days` days."""
    now = now or time.time()
    since = datetime.combine(date.today() - timedelta(days=days - 1), datetime.min.time()).timestamp()
    rows = samples(since)
    latest = (sampler.latest if sampler else None) or (rows[-1] if rows else None)
    return {"now": latest, "error": sampler.error if sampler else None,
            "sample_seconds": SAMPLE_SECONDS, "plan": plan_series(since, now, rows),
            "computers": by_computer(days)}
