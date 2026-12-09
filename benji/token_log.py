"""Benji's own Claude API use (the Usage page): every request's tokens, kept by day.

record() is called after each Messages API request Benji makes (llm.py's conversations and
cache warm-ups, and the background jobs: proactive, intake, syllabus scan, ...). Each request is
one line in data/tokens/YYYY-MM-DD.jsonl:
    {"t": epoch, "src": who asked, "model", "in", "out", "cr": cache reads,
     "cw": cache writes (all), "cw1h": the part of cw kept for an hour}
Rows from backfill() (Benji's log before this existed) have "src": "log"; the log only says how
much was read from the cache, so the rest of the prompt counts as 1-hour cache writes, which is
what llm.py's requests do with it.

Costs are worked out when asked for, at API prices, from the Benji window's price table
(~/benji-wrapper/benji_code/stats.py, loaded by path like tools/conversations.py loads archive.py).

    python -m benji.token_log --backfill     fill in the days before the first recorded one
"""

import importlib.util
import json
import logging
import re
import subprocess
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path

log = logging.getLogger("benji.token_log")

DIR = Path(__file__).resolve().parent.parent / "data" / "tokens"  # not benji.config: the panel reads this
PRICES_FILE = Path.home() / "benji-wrapper" / "benji_code" / "stats.py"
KINDS = ("in", "out", "cr", "cw", "cw1h")

# The Usage page's groups, in a fixed order (each keeps its colour): src -> group.
# Six at most (the panel has six series colours): a cache warm-up counts with its channel.
GROUPS = [("voice", "Voice"), ("discord", "Discord"), ("texts", "Texts and email"),
          ("sessions", "Claude sessions"), ("background", "Background jobs")]
CHANNEL_GROUP = {"voice": "voice", "discord": "discord", "text": "texts", "email": "texts",
                 "claude": "sessions", "terminal": "sessions"}

_lock = threading.Lock()
_stats = None


def _dir():
    return DIR


def group_of(src):
    if src.startswith("warmup:"):
        src = src[len("warmup:"):]
    if src == "log":
        return "log"
    return CHANNEL_GROUP.get(src, "background")


def _row(t, src, model, usage):
    def get(name):
        return (usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)) or 0

    created = usage.get("cache_creation") if isinstance(usage, dict) else getattr(usage, "cache_creation", None)
    long = (created.get("ephemeral_1h_input_tokens") if isinstance(created, dict)
            else getattr(created, "ephemeral_1h_input_tokens", None)) or 0
    written = get("cache_creation_input_tokens")
    return {"t": round(t, 1), "src": src, "model": model, "in": get("input_tokens"),
            "out": get("output_tokens"), "cr": get("cache_read_input_tokens"), "cw": written,
            "cw1h": min(long, written)}


def _append(rows, day):
    path = _dir() / f"{day}.jsonl"
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)


def record(src, response=None, *, model=None, usage=None):
    """Note one request's tokens: a Messages API response (or its model and usage). src says
    who asked: a conversation's channel ("voice", "discord", ...), "warmup:<channel>", or a
    background job's name. Never raises: losing a row mustn't break a reply."""
    try:
        model = model or getattr(response, "model", None) or "?"
        usage = usage if usage is not None else getattr(response, "usage", None)
        if usage is None:
            return
        now = time.time()
        _append([_row(now, src, model, usage)], date.fromtimestamp(now).isoformat())
    except Exception:
        log.warning("couldn't record token use", exc_info=True)


# Reading it back

def prices():
    """The Benji window's stats module (PRICES, price_of, cost_of), or None if it isn't there."""
    global _stats
    if _stats is None:
        try:
            spec = importlib.util.spec_from_file_location("benji_window_stats", PRICES_FILE)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _stats = module
        except (OSError, ImportError, AttributeError) as e:
            log.warning("no price table (%s): costs left out", e)
            return None
    return _stats


def cost(row, stats=None):
    """API dollars for one row, or None if its model has no price."""
    stats = stats or prices()
    price = stats and stats.price_of(row.get("model"))
    if not price:
        return None
    return stats.cost_of(price, {"input": row["in"], "output": row["out"], "cache_read": row["cr"],
                                 "cache_write": row["cw"], "cache_write_1h": row["cw1h"]})


def rows(day):
    try:
        lines = (_dir() / f"{day}.jsonl").read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and all(isinstance(row.get(k), (int, float)) for k in KINDS):
            out.append(row)
    return out


def history(days, today=None):
    """The last `days` days, oldest first: {"days": [{"date", "tokens", "cost", "by_group":
    {group: {"tokens", "cost", "requests"}}, "kinds": {kind: tokens}}], "groups": [[id, name]],
    "models": {model: {"tokens", "cost"}}, "summary": {...}, "priced": bool}."""
    today = today or date.today()
    stats = prices()
    out_days, models = [], {}
    names = dict(GROUPS) | {"log": "Earlier (from the log)"}
    seen_groups = set()
    for n in range(days - 1, -1, -1):
        day = today - timedelta(days=n)
        entry = {"date": day.isoformat(), "tokens": 0, "cost": 0.0, "requests": 0, "by_group": {},
                 "kinds": dict.fromkeys(("in", "out", "cr", "cw"), 0)}
        for row in rows(day.isoformat()):
            tokens = row["in"] + row["out"] + row["cr"] + row["cw"]
            dollars = cost(row, stats) or 0.0
            group = group_of(str(row.get("src") or ""))
            seen_groups.add(group)
            g = entry["by_group"].setdefault(group, {"tokens": 0, "cost": 0.0, "requests": 0})
            g["tokens"] += tokens
            g["cost"] += dollars
            g["requests"] += 1
            entry["tokens"] += tokens
            entry["cost"] += dollars
            entry["requests"] += 1
            for k in entry["kinds"]:
                entry["kinds"][k] += row[k]
            m = models.setdefault(row.get("model") or "?", {"tokens": 0, "cost": 0.0})
            m["tokens"] += tokens
            m["cost"] += dollars
        out_days.append(entry)
    order = [g for g, _ in GROUPS] + ["log"]
    total = sum(d["cost"] for d in out_days)
    recorded = [d for d in out_days if d["requests"]]
    tokens = sum(d["tokens"] for d in out_days)
    cached = sum(d["kinds"]["cr"] for d in out_days)
    # Per month: from the days since the first one with anything recorded.
    first = next((i for i, d in enumerate(out_days) if d["requests"]), None)
    span = len(out_days) - first if first is not None else 0
    return {"days": out_days, "priced": stats is not None,
            "groups": [[g, names[g]] for g in order if g in seen_groups],
            "models": models,
            "summary": {"cost": total, "tokens": tokens, "requests": sum(d["requests"] for d in out_days),
                        "cached_share": cached / tokens if tokens else None,
                        "cost_per_month": total / span * 30.4 if span >= 2 else None,
                        "active_days": len(recorded)}}


# Filling in the past from Benji's log

LINE = re.compile(r"(?:benji|jarvis)\.llm: (?:claude (?P<model>[\w.\-]+): (?P<total>\d+) in"
                  r"(?: \((?P<cached>\d+) from cache\))?, (?P<out>\d+) out"
                  r"|cache warmed in [\d.]+s: (?P<wcached>\d+) tokens already cached, (?P<added>\d+) added)")


WARMUP_MODEL = "claude-haiku-5-5"  # the warm-up log line doesn't name its model; Benji's has always been Haiku 5.5


def parse_log_line(t, text):
    """A backfill row from one journal line (epoch t, its message), or None."""
    m = LINE.search(text)
    if not m:
        return None
    if m["added"] is not None:
        return {"t": t, "src": "log", "model": WARMUP_MODEL, "in": 0, "out": 0,
                "cr": int(m["wcached"]), "cw": int(m["added"]), "cw1h": int(m["added"])}
    total, cached = int(m["total"]), int(m["cached"] or 0)
    written = max(total - cached, 0) if m["cached"] is not None else 0
    fresh = 0 if m["cached"] is not None else total  # before caching was logged: plain input
    return {"t": t, "src": "log", "model": m["model"], "in": fresh, "out": int(m["out"]),
            "cr": cached, "cw": written, "cw1h": written}


def backfill():
    """Rows from Benji's (and before the rename, Jarvis's) journal for everything before the first
    request record() wrote. Safe to run again: earlier backfilled rows are replaced. Returns how
    many it wrote."""
    _dir().mkdir(parents=True, exist_ok=True)
    until = time.time()
    with _lock:
        for path in sorted(_dir().glob("*.jsonl")):
            kept = [r for r in rows(path.stem) if r.get("src") != "log"]
            until = min([until] + [r["t"] for r in kept])
            path.write_text("".join(json.dumps(r) + "\n" for r in kept))
    out = subprocess.run(["journalctl", "--user", "-u", "benji", "-u", "jarvis", "--no-pager", "-q",
                          "-o", "json", "--output-fields=MESSAGE,__REALTIME_TIMESTAMP",
                          "-g", r"llm: (claude |cache warmed)"],
                         capture_output=True, text=True, check=False).stdout
    by_day = {}
    for line in out.splitlines():
        try:
            entry = json.loads(line)
            t = int(entry["__REALTIME_TIMESTAMP"]) / 1e6
            message = entry["MESSAGE"]
        except (ValueError, KeyError, TypeError):
            continue
        if t >= until or not isinstance(message, str):
            continue
        row = parse_log_line(round(t, 1), message)
        if row:
            by_day.setdefault(date.fromtimestamp(t).isoformat(), []).append(row)
    for day, found in by_day.items():
        _append(found, day)
    return sum(len(v) for v in by_day.values())


if __name__ == "__main__":
    if sys.argv[1:] == ["--backfill"]:
        print(f"wrote {backfill()} requests from the log")
    else:
        h = history(7)
        for d in h["days"]:
            print(d["date"], d["requests"], "requests", d["tokens"], "tokens", f"${d['cost']:.4f}")
