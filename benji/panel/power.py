"""hyde's electricity use (the Power page): a sampler in the panel process and the history it keeps.

There is no meter on the wall, so the draw is built from what the laptop can measure itself:
- the processor's package power (amdgpu's PPT sensor: the CPU cores and built-in graphics),
- the RTX 3060's own power reading (nvidia-smi; 0 when the card is powered off),
- the rest of the laptop (RAM, SSD, Wi-Fi, fans, board) as an estimate, plus the screen when it's on,
- the battery's charge rate while it charges.
The sum, divided by the power adapter's efficiency, is what comes out of the wall. On battery the
wall gives nothing, but the battery's own discharge reading is a real measurement of the whole
laptop, so the rest-of-laptop estimate is recalibrated from it.

Every SAMPLE_SECONDS a reading is taken; each minute's average is appended to
data/power/YYYY-MM-DD.jsonl as {"t", "n", "ac", "cpu", "gpu", "rest", "chg", "wall"} (watts; n
is how many samples it averages). Costs are worked out when asked for, from the prices in
data/power/config.json, by Ontario's time-of-use periods.
"""

import asyncio
import json
import logging
import os
import subprocess
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from benji.panel import reports

log = logging.getLogger("benji.panel.power")

SAMPLE_SECONDS = 10
CPU_POLLS = 5  # the processor's sensor jumps about, so it's averaged over each sample
RECENT_HOURS = 24
RECENT_BUCKET_SECONDS = 15 * 60
HWMON = Path("/sys/class/hwmon")
POWER_SUPPLY = Path("/sys/class/power_supply")
PCI = Path("/sys/bus/pci/devices")
DRM = Path("/sys/class/drm")
NVIDIA = "0x10de"
CALIBRATE_RANGE = (1.0, 60.0)  # a rest-of-laptop figure outside this is a bad reading
CALIBRATE_WEIGHT = 0.1  # how far each minute on battery moves the estimate

# Ontario RPP time-of-use, cents per kWh, from 2026-11-01 (oeb.ca). Editable on the Power page.
DEFAULTS = {"prices": {"off": 9.1, "mid": 14.6, "on": 18.9}, "base_w": 6.0, "screen_w": 4.0,
            "efficiency": 0.88, "base_source": "default", "base_measured_at": None}
LIMITS = {"off": (0, 200), "mid": (0, 200), "on": (0, 200), "base_w": (0, 100),
          "screen_w": (0, 50), "efficiency": (0.5, 1.0)}


def _dir():
    return reports.DATA / "power"


# Prices

def period(t):
    """off, mid or on: Ontario's time-of-use period at t (local time). Weekends are off-peak
    (statutory holidays are too, but they aren't known here and count as weekdays)."""
    at = datetime.fromtimestamp(t)
    if at.weekday() >= 5 or at.hour < 7 or at.hour >= 19:
        return "off"
    peak_middle = 11 <= at.hour < 17
    winter = at.month >= 11 or at.month <= 4
    return ("mid" if peak_middle else "on") if winter else ("on" if peak_middle else "mid")


def load_config():
    try:
        saved = json.loads((_dir() / "config.json").read_text())
    except (OSError, ValueError):
        saved = {}
    config = {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}
    config["prices"] = {**DEFAULTS["prices"], **(saved.get("prices") or {})}
    return config


def _save_config(config):
    _dir().mkdir(parents=True, exist_ok=True)
    path = _dir() / "config.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(config, indent=1))
    os.replace(tmp, path)


def set_config(changes):
    """Apply {"off", "mid", "on", "base_w", "screen_w", "efficiency"} (numbers, any subset).
    Raises ValueError with a plain message."""
    config = load_config()
    for key, value in changes.items():
        if key not in LIMITS:
            raise ValueError(f"There's no power setting called {key}.")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} must be a number.")
        low, high = LIMITS[key]
        if not low <= value <= high:
            raise ValueError(f"{key} must be from {low} to {high}.")
        if key in config["prices"]:
            config["prices"][key] = float(value)
        else:
            config[key] = float(value)
            if key == "base_w":
                config["base_source"] = "set"
    _save_config(config)
    return config


# Sensors

def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None


def processor_watts():
    """The processor package's power from amdgpu's PPT sensor, or None."""
    for hwmon in sorted(HWMON.glob("hwmon*")):
        if _read(hwmon / "name") == "amdgpu" and _read(hwmon / "power1_label") == "PPT":
            raw = _read(hwmon / "power1_input") or _read(hwmon / "power1_average")
            if raw and raw.isdigit():
                return int(raw) / 1e6
    return None


def gpu_asleep():
    """True when the NVIDIA card is runtime-suspended (asking nvidia-smi would wake it)."""
    states = [_read(d / "power" / "runtime_status") for d in PCI.glob("*")
              if _read(d / "vendor") == NVIDIA and (_read(d / "class") or "").startswith("0x03")]
    return bool(states) and all(s == "suspended" for s in states)


async def gpu_watts():
    """The NVIDIA card's draw: 0 while it's asleep, None if it can't be read."""
    if gpu_asleep():
        return 0.0
    try:
        process = await asyncio.create_subprocess_exec(
            "nvidia-smi", "--query-gpu=power.draw", "--format=csv,noheader,nounits",
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(process.communicate(), 5)
    except (OSError, asyncio.TimeoutError):
        return None
    try:
        return sum(float(line) for line in out.decode().split())
    except ValueError:
        return None


def battery():
    """{"status", "percent", "watts", "ac"} from the first battery and mains supply."""
    info = {"status": None, "percent": None, "watts": None, "ac": True}
    for supply in sorted(POWER_SUPPLY.glob("*")):
        kind = _read(supply / "type")
        if kind == "Mains":
            info["ac"] = _read(supply / "online") == "1"
        elif kind == "Battery" and info["status"] is None:
            info["status"] = _read(supply / "status")
            percent = _read(supply / "capacity")
            info["percent"] = int(percent) if percent and percent.isdigit() else None
            power = _read(supply / "power_now")
            if power is None:  # some batteries give current and voltage instead
                current, volts = _read(supply / "current_now"), _read(supply / "voltage_now")
                if current and volts and current.lstrip("-").isdigit() and volts.isdigit():
                    power = str(abs(int(current)) * int(volts) // 1_000_000)
            info["watts"] = abs(int(power)) / 1e6 if power and power.lstrip("-").isdigit() else None
    return info


def screen_on():
    """The built-in screen is lit."""
    for panel in DRM.glob("card*-eDP-*"):
        if _read(panel / "status") == "connected" and _read(panel / "dpms") == "On":
            return True
    return False


def combine(cpu, gpu, bat, screen, config):
    """One reading from the sensor values: watts by part, the whole laptop and from the wall."""
    cpu, gpu = cpu or 0.0, gpu or 0.0
    rest = config["base_w"] + (config["screen_w"] if screen else 0.0)
    on_battery = not bat["ac"] and bat["status"] == "Discharging" and bat["watts"]
    if on_battery:
        system = bat["watts"]
        rest = max(0.0, system - cpu - gpu)
        charge, wall = 0.0, 0.0
    else:
        system = cpu + gpu + rest
        charge = (bat["watts"] or 0.0) if bat["status"] == "Charging" else 0.0
        wall = (system + charge) / config["efficiency"]
    return {"cpu": cpu, "gpu": gpu, "rest": rest, "chg": charge, "system": system, "wall": wall,
            "ac": not on_battery, "measured": bool(on_battery), "screen": screen}


async def reading(config=None, cpu=None):
    """A reading now; cpu is the processor's average over the sample, if it was polled."""
    config = config or load_config()
    cpu = processor_watts() if cpu is None else cpu
    bat, screen = battery(), screen_on()
    gpu = await gpu_watts()
    now = combine(cpu, gpu, bat, screen, config)
    now.update(t=time.time(), battery=bat, sensors={"cpu": cpu is not None, "gpu": gpu is not None})
    return now


# The sampler

class Sampler:
    """Takes a reading every SAMPLE_SECONDS and writes each minute's average."""

    FIELDS = ("cpu", "gpu", "rest", "chg", "wall")

    def __init__(self):
        self.latest = None
        self._minute = None
        self._samples = []

    async def run(self):
        while True:
            polls = []
            for _ in range(CPU_POLLS):
                if (watts := processor_watts()) is not None:
                    polls.append(watts)
                await asyncio.sleep(SAMPLE_SECONDS / CPU_POLLS)
            try:
                config = await asyncio.to_thread(load_config)
                cpu = sum(polls) / len(polls) if polls else None
                self.latest = await reading(config, cpu)
                await asyncio.to_thread(self.add, self.latest, config)
            except Exception:
                log.exception("power reading failed")

    def add(self, sample, config):
        minute = int(sample["t"] // 60 * 60)
        if self._minute is not None and minute != self._minute:
            self.flush(config)
        self._minute = minute
        self._samples.append(sample)

    def flush(self, config):
        samples, self._samples = self._samples, []
        if not samples:
            return
        n = len(samples)
        row = {"t": self._minute, "n": n, "ac": int(all(s["ac"] for s in samples))}
        row.update({k: round(sum(s[k] for s in samples) / n, 2) for k in self.FIELDS})
        _dir().mkdir(parents=True, exist_ok=True)
        day = datetime.fromtimestamp(self._minute).date().isoformat()
        with open(_dir() / f"{day}.jsonl", "a") as f:
            f.write(json.dumps(row) + "\n")
        if not row["ac"] and n >= 3:
            self._calibrate(samples, config)

    def _calibrate(self, samples, config):
        """A minute on battery measured the whole laptop: move the rest-of-laptop estimate
        towards what it showed (less the screen, which is counted on its own)."""
        if config.get("base_source") == "set":
            return  # the owner's own figure wins
        base = sum(s["rest"] - (config["screen_w"] if s["screen"] else 0.0)
                   for s in samples) / len(samples)
        if not CALIBRATE_RANGE[0] <= base <= CALIBRATE_RANGE[1]:
            return
        fresh = load_config()
        old = fresh["base_w"] if fresh["base_source"] == "measured" else base
        fresh["base_w"] = round(old + (base - old) * CALIBRATE_WEIGHT, 2)
        fresh["base_source"] = "measured"
        fresh["base_measured_at"] = int(samples[-1]["t"])
        _save_config(fresh)


# History

_cache = {}  # path -> (mtime, rows)


def _rows(day):
    path = _dir() / f"{day}.jsonl"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    cached = _cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    rows = []
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
            if all(isinstance(row.get(k), (int, float)) for k in ("t", "n", *Sampler.FIELDS)):
                rows.append(row)
        except ValueError:
            continue
    _cache[path] = (mtime, rows)
    return rows


def _seconds(row):
    return min(60, row["n"] * SAMPLE_SECONDS)


def _parts_wh(row):
    """The row's wall energy (Wh) split by part, the adapter's losses shared out in proportion."""
    seconds = _seconds(row)
    inside = row["cpu"] + row["gpu"] + row["rest"] + row["chg"]
    scale = row["wall"] / inside if inside and row["wall"] else 0.0
    return {k: row[k] * scale * seconds / 3600 for k in ("cpu", "gpu", "rest", "chg")}


def history(days, config=None, now=None):
    """Day by day for the last days days (oldest first), the last RECENT_HOURS in buckets, and
    the sum of the days."""
    config = config or load_config()
    prices = config["prices"]
    now = now or time.time()
    today = datetime.fromtimestamp(now).date()
    out_days = []
    total = {"wh": 0.0, "cost": 0.0, "seconds": 0}
    for i in range(days - 1, -1, -1):
        day = today - timedelta(days=i)
        rows = _rows(day.isoformat())
        parts = {"cpu": 0.0, "gpu": 0.0, "rest": 0.0, "chg": 0.0}
        cost = seconds = 0.0
        for row in rows:
            wh = row["wall"] * _seconds(row) / 3600
            cost += wh / 1000 * prices[period(row["t"])] / 100
            seconds += _seconds(row)
            for k, v in _parts_wh(row).items():
                parts[k] += v
        wh = sum(parts.values())
        start = datetime.combine(day, datetime.min.time()).timestamp()
        span = min(86400, max(1, now - start))
        out_days.append({"date": day.isoformat(), "kwh": round(wh / 1000, 4),
                         "cost": round(cost, 4), "coverage": round(min(1, seconds / span), 3),
                         "parts_kwh": {k: round(v / 1000, 4) for k, v in parts.items()}})
        total["wh"] += wh
        total["cost"] += cost
        total["seconds"] += seconds
    hours = total["seconds"] / 3600
    summary = {"kwh": round(total["wh"] / 1000, 3), "cost": round(total["cost"], 2),
               "hours": round(hours, 1),
               "avg_w": round(total["wh"] / hours, 1) if hours else None,
               "cost_per_month": round(total["cost"] / hours * 730, 2) if hours else None,
               "kwh_per_month": round(total["wh"] / hours * 730 / 1000, 1) if hours else None}
    return {"days": out_days, "recent": recent(now), "summary": summary}


def recent(now):
    """The last RECENT_HOURS as RECENT_BUCKET_SECONDS buckets of average watts (None: no data)."""
    end = int(now // RECENT_BUCKET_SECONDS * RECENT_BUCKET_SECONDS) + RECENT_BUCKET_SECONDS
    start = end - RECENT_HOURS * 3600
    buckets = {}
    for day in {datetime.fromtimestamp(start).date(), datetime.fromtimestamp(now).date()}:
        for row in _rows(day.isoformat()):
            if start <= row["t"] < end:
                b = buckets.setdefault(int((row["t"] - start) // RECENT_BUCKET_SECONDS), [])
                b.append(row)
    out = []
    for i in range(RECENT_HOURS * 3600 // RECENT_BUCKET_SECONDS):
        rows = buckets.get(i)
        point = {"t": start + i * RECENT_BUCKET_SECONDS}
        if rows:
            seconds = sum(_seconds(r) for r in rows)
            point.update({k: round(sum(r[k] * _seconds(r) for r in rows) / seconds, 1)
                          for k in ("wall", "cpu", "gpu")})
        out.append(point)
    return out

