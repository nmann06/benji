import shutil
import subprocess
import time

import psutil

from benji.tools import tool


def _gpu():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=temperature.gpu,utilization.gpu,"
                              "memory.used,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5, check=True).stdout
        temp, util, used, total = (v.strip() for v in out.split(","))
        return f"{temp}°C, {util}% busy, {used} of {total} MB memory"
    except (OSError, subprocess.SubprocessError, ValueError):
        return "unavailable"


def battery():
    """hyde's battery, read now: "43%, on battery, about 51 minutes left" or "plugged in"."""
    try:
        bat = psutil.sensors_battery()
    except (OSError, AttributeError):
        bat = None
    if bat is None:
        return "unavailable"
    text = f"{round(bat.percent)}%, " + ("plugged in" if bat.power_plugged else "on battery")
    if not bat.power_plugged and isinstance(bat.secsleft, int) and bat.secsleft > 0:
        hours, minutes = divmod(bat.secsleft // 60, 60)
        text += f", about {f'{hours} h ' if hours else ''}{minutes} min left"
    return text


@tool("hyde's health, read live now (hyde is the owner's laptop at home that Benji runs on, "
      "not their Windows laptop): battery (percent, plugged in or not, time left), CPU "
      "temperature and load, GPU, memory, disk, uptime. Use it for \"hyde's battery\".")
def system_status():
    temps = psutil.sensors_temperatures()
    cpu = temps.get("k10temp") or temps.get("coretemp") or temps.get("acpitz") or []
    mem, disk = psutil.virtual_memory(), shutil.disk_usage("/")
    up = int(time.time() - psutil.boot_time())
    return {
        "battery": battery(),
        "cpu_temperature_c": round(max(t.current for t in cpu)) if cpu else None,
        "cpu_load_percent": psutil.cpu_percent(interval=0.5),
        "load_average_1m": round(psutil.getloadavg()[0], 2),
        "gpu": _gpu(),
        "memory": f"{mem.used / 2**30:.1f} of {mem.total / 2**30:.1f} GB used",
        "disk": f"{disk.free / 2**30:.0f} GB free of {disk.total / 2**30:.0f} GB",
        "uptime": f"{up // 86400} days {up % 86400 // 3600} hours {up % 3600 // 60} minutes",
        "benji_uptime": f"{int(time.time() - psutil.Process().create_time()) // 60} minutes",
    }


@tool("The owner's Windows laptop's battery, read live on the laptop now through the laptop "
      "link: percent, plugged in or not, time left. For \"my laptop's battery\" and the like; "
      "hyde's own battery is in system_status. Never give a battery level from an earlier "
      "alert or message instead of calling this.")
def laptop_battery():
    from benji import laptop
    try:
        reading = laptop.battery()
    except laptop.NotConnected as e:
        if str(e) == "never":
            return "The laptop link isn't set up, so the laptop's battery can't be read."
        return ("The laptop isn't connected right now (asleep, off, or off Tailscale), so its "
                "battery can't be read.")
    if reading is None:
        return "The laptop didn't answer in time, so its battery couldn't be read."
    if isinstance(reading, str):
        if "battery" in reading and "know how" in reading:
            reading = "its laptop link is out of date (run benji --update on the laptop)"
        return f"The laptop couldn't read its battery: {reading}."
    if reading.get("percent") is None:
        return "The laptop didn't report a battery level."
    text = f"{reading['percent']}%"
    if reading.get("plugged") is not None:
        text += ", plugged in" if reading["plugged"] else ", on battery"
    left = reading.get("secs_left")
    if left and not reading.get("plugged"):
        hours, minutes = divmod(left // 60, 60)
        text += f", about {f'{hours} h ' if hours else ''}{minutes} min left"
    return text + " (read just now)"
