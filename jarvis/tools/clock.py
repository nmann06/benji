from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jarvis.tools import tool

TZ = ZoneInfo("America/Toronto")

# Zones this machine's time zone data gets wrong. British Columbia stopped changing its clocks:
# it stayed on UTC-7 from 8 March 2026, so Vancouver is 2 hours behind Kingston in winter and
# 3 in summer. Ubuntu's tzdata (2025b) still puts it back on UTC-8 for the winter.
_FIXED = {name: timezone(timedelta(hours=-7), "MST")
          for name in ("America/Vancouver", "Canada/Pacific")}


def zone(name):
    """The time zone for an IANA name (America/Vancouver), with the fixes above."""
    if name in _FIXED:
        return _FIXED[name]
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown time zone {name!r}: use an IANA name such as "
                         "America/Vancouver") from None


@tool("Current local date and time (America/Toronto).")
def get_time_and_date():
    return datetime.now(TZ).strftime("%A %d %B %Y, %I:%M %p")


@tool("Current date and time somewhere else, and how many hours ahead of or behind Kingston it "
      "is. Use it rather than working out time differences yourself.",
      time_zone={"type": "string", "description": "IANA name, e.g. America/Vancouver"})
def get_time_in(time_zone, now=None):
    here = (now or datetime.now(TZ)).astimezone(TZ)
    there = here.astimezone(zone(time_zone.strip()))
    hours = (there.utcoffset() - here.utcoffset()) / timedelta(hours=1)
    gap = (f"{abs(hours):g} hour{'' if abs(hours) == 1 else 's'} "
           f"{'ahead of' if hours > 0 else 'behind'} Kingston" if hours else "the same as Kingston")
    return f"{there:%A %d %B %Y, %I:%M %p} in {time_zone.strip()}: {gap}."
