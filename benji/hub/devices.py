"""The devices section: hyde itself (/proc, /sys), the laptop and quattro (Tailscale's status and
a `tailscale ping`, the laptop's battery through the laptop link as the laptop_battery tool reads
it, quattro's dashboard through the display link), and the Mac VM (macos-vm.service, a user unit
on hyde)."""

import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from benji import display, laptop
from benji.hub.poller import Kept

PEERS = {"laptop": ("nates-laptop",), "quattro": ("quattro",)}  # device -> Tailscale host names
VM_UNIT = "macos-vm.service"
POWER = Path("/sys/class/power_supply")
BATTERY_EVERY = 120  # seconds between asking the laptop for its battery
PING_TIMEOUT = "2s"

_last_seen = {}  # device -> when it was last seen up by this hub


def run(args, timeout=6):
    """(exit code, output); (None, "") if it couldn't be run in time."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return r.returncode, r.stdout


def _duration(seconds):
    minutes = int(seconds // 60)
    days, hours, mins = minutes // 1440, minutes // 60 % 24, minutes % 60
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {mins} min"
    return f"{mins} min"


def _read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def hyde(now, power=POWER):
    battery = on_ac = None
    try:
        supplies = list(power.iterdir())
    except OSError:
        supplies = []
    for supply in supplies:
        kind = _read(supply / "type")
        if kind == "Battery" and battery is None and _read(supply / "capacity"):
            try:
                battery = int(_read(supply / "capacity"))
            except ValueError:
                pass
        elif kind == "Mains" and _read(supply / "online") is not None:
            on_ac = bool(on_ac) or _read(supply / "online") == "1"
    try:
        up = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        up = None
    parts = ["on AC" if on_ac else "on battery" if on_ac is False else None,
             f"up {_duration(up)}" if up is not None else None]
    return {"name": "hyde", "up": True, "last_seen": int(now), "note": " · ".join(p for p in parts if p),
            "battery": battery, "latency_ms": None}


def tailscale_peers():
    """Tailscale's peers by device name: {"laptop": peer, ...}. Raises if Tailscale can't say."""
    code, out = run(["tailscale", "status", "--json"])
    if code != 0:
        raise RuntimeError("tailscale status didn't answer")
    status = json.loads(out)
    found = {}
    for peer in (status.get("Peer") or {}).values():
        host = (peer.get("HostName") or "").lower()
        dns = (peer.get("DNSName") or "").lower()
        for device, names in PEERS.items():
            if host in names or any(dns.startswith(n + ".") for n in names):
                found[device] = peer
    return found


def ping(address):
    """Milliseconds for a Tailscale ping to address, or None if it didn't answer."""
    _, out = run(["tailscale", "ping", "-c", "1", "--timeout", PING_TIMEOUT, address], timeout=5)
    m = re.search(r"pong from .* in ([\d.]+)\s*ms", out or "")
    return round(float(m[1])) if m else None


def _seen(peer):
    try:
        t = datetime.fromisoformat(peer.get("LastSeen", "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    return int(t) if t > 0 else None


def _laptop_battery():
    if not laptop.links():
        return None
    reading = laptop.battery(wait=6)
    return reading if isinstance(reading, dict) else None


_battery = Kept("laptop battery", _laptop_battery, BATTERY_EVERY, retry=BATTERY_EVERY)


def _peer(device, peer, latency, now, extra):
    up = latency is not None
    if up:
        _last_seen[device] = now
    last = _last_seen.get(device) or (_seen(peer) if peer else None)
    item = {"name": device, "up": up, "last_seen": int(last) if last else None, "battery": None,
            "latency_ms": latency}
    item.update(extra(up))
    return item


def _laptop_extra(up):
    if not up:
        return {"note": "unreachable"}
    if not laptop.links():
        return {"note": "on Tailscale · Benji's laptop link isn't connected"}
    reading = _battery.get() or {}
    percent, plugged = reading.get("percent"), reading.get("plugged")
    parts = [f"battery {percent}%" if percent is not None else None,
             "charging" if plugged else "on battery" if plugged is False else None]
    return {"note": " · ".join(p for p in parts if p) or "connected", "battery": percent}


def _quattro_extra(up):
    if not up:
        return {"note": "unreachable"}
    shown = bool(laptop.links(display.DATA))
    return {"note": "showing the dashboard" if shown else "on Tailscale · dashboard not connected"}


def mac_vm(now):
    code, out = run(["systemctl", "--user", "show", VM_UNIT, "-p", "ActiveState",
                     "-p", "ActiveEnterTimestamp", "-p", "InactiveEnterTimestamp", "--timestamp=unix"])
    if code != 0:
        raise RuntimeError(f"systemctl couldn't say how {VM_UNIT} is")
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    def stamp(key):
        m = re.search(r"@(\d+)", props.get(key, ""))
        return int(m[1]) if m else None
    active = props.get("ActiveState") == "active"
    since = stamp("ActiveEnterTimestamp")
    note = (f"running · up {_duration(now - since)}" if active and since else "running") if active \
        else "off · starts when you open the vnc"
    return {"name": "mac-vm", "up": active, "last_seen": int(now) if active else stamp("InactiveEnterTimestamp"),
            "note": note, "battery": None, "latency_ms": None}


_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hub-ping")
_peers = Kept("tailscale status", tailscale_peers, 0, default={})
_vm = Kept("mac vm", lambda: mac_vm(time.time()), 0)


def devices(now=None):
    now = now or time.time()
    peers = _peers.get()
    addresses = {d: ((peers.get(d) or {}).get("TailscaleIPs") or [None])[0] for d in PEERS}
    pings = {d: _pool.submit(ping, a) for d, a in addresses.items() if a}
    latency = {d: f.result() for d, f in pings.items()}
    out = [hyde(now),
           _peer("laptop", peers.get("laptop"), latency.get("laptop"), now, _laptop_extra),
           _peer("quattro", peers.get("quattro"), latency.get("quattro"), now, _quattro_extra)]
    vm = _vm.get()
    if vm:
        out.append(vm)
    return out
