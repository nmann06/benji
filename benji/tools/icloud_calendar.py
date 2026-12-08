"""Apple Calendar via iCloud CalDAV: read events, add new ones, change them, and delete them
(a delete waits for the owner's yes on a later turn, like a text message)."""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import caldav

from benji import config, notify
from benji import tools
from benji.tools import tool
from benji.tools.clock import TZ

_calendars = None  # {display name: caldav.Calendar}
_lock = threading.Lock()  # voice and Discord may both ask at once
_pending = None  # the delete waiting for the owner's yes


def _get_calendars():
    global _calendars
    if not (config.ICLOUD_USER and config.ICLOUD_APP_PASSWORD):
        raise RuntimeError("Apple Calendar isn't set up (ICLOUD_USER / ICLOUD_APP_PASSWORD in .env)")
    if _calendars is None:
        client = caldav.DAVClient("https://caldav.icloud.com", username=config.ICLOUD_USER,
                                  password=config.ICLOUD_APP_PASSWORD, features="icloud",
                                  timeout=20)
        _no_http3(client)
        _calendars = {c.get_display_name(): c for c in client.principal().calendars()
                      if _has_events(c)}
    return _calendars


def _no_http3(client):
    # iCloud advertises HTTP/3, but it fails, so after a few idle minutes the first query
    # tried it, gave up and reconnected: 1.4 s instead of 0.45 s (measured).
    try:
        import niquests
    except ImportError:
        return  # caldav is on plain requests, which never tries HTTP/3
    if isinstance(client.session, niquests.Session):
        client.session.close()
        client.session = niquests.Session(disable_http3=True)


def connect():
    with _lock:
        _get_calendars()


def _has_events(cal):
    # iCloud also lists Reminders lists as calendars; keep only ones that hold events.
    try:
        return "VEVENT" in cal.get_supported_components()
    except Exception:
        return True


def _local(value):
    """CalDAV values are dates (all-day) or datetimes, possibly UTC or naive."""
    if isinstance(value, datetime):
        return value.astimezone(TZ) if value.tzinfo else value.replace(tzinfo=TZ)
    return value


def _describe(start, end, title, location=""):
    if isinstance(start, datetime):
        when = f"{start:%a %b %d, %I:%M %p}".replace(" 0", " ") + f" to {end:%I:%M %p}".replace(" 0", " ")
    else:
        when = f"{start:%a %b %d} (all day)"
    return f"{title}, {when}" + (f", at {location}" if location else "")


def events(start, end):
    """Events overlapping [start, end) on every calendar, oldest first, as dicts with the
    start and end (datetimes, or dates for all-day events), title, calendar, location and uid."""
    def search(item):
        name, cal = item
        found = []
        for ev in cal.search(start=start, end=end, event=True, expand=True):
            c = ev.icalendar_component
            s = _local(c.decoded("dtstart"))
            found.append({"start": s, "end": _local(c.decoded("dtend")) if "dtend" in c else s,
                          "title": str(c.get("summary", "(no title)")), "calendar": name,
                          "location": str(c.get("location", "")) or None,
                          "uid": str(c.get("uid", ""))})
        return found

    with _lock:
        # One request per calendar; asking them all at once is several times faster.
        with ThreadPoolExecutor(max_workers=8) as pool:
            found = [e for part in pool.map(search, _get_calendars().items()) for e in part]
    sort_key = lambda e: (e["start"] if isinstance(e["start"], datetime)
                          else datetime.combine(e["start"], datetime.min.time(), TZ))
    return sorted(found, key=sort_key)


@tool("List calendar events from the owner's Apple Calendar, oldest first.",
      start_date={"type": "string", "description": "First day, YYYY-MM-DD (local time)"},
      days={"type": "integer", "minimum": 1, "maximum": 31, "description": "How many days to cover"})
def get_events(start_date, days):
    start = datetime.combine(date.fromisoformat(start_date), datetime.min.time(), TZ)
    found = events(start, start + timedelta(days=days))
    return [{"id": event_id(e), "title": e["title"], "calendar": e["calendar"],
             "when": _describe(e["start"], e["end"], "").removeprefix(", "),
             "location": e["location"]} | ({"lab": True} if _is_lab(e) else {})
            for e in found] or "No events."


def event_id(e):
    """What change_event and delete_event take: the event's uid and this occurrence's start
    (a repeating event's occurrences share the uid)."""
    return f"{e['uid']}|{e['start'].isoformat()}"


def _is_lab(e):
    # Labs aren't named as such in the Classes calendar: any ELEC class 3 hours long is one.
    return (e["calendar"] == "Classes" and e["title"].startswith("ELEC")
            and isinstance(e["start"], datetime) and e["end"] - e["start"] >= timedelta(hours=3))


@tool("Add an event to the owner's Apple Calendar. "
      "Calendars: Benji (default), Home, Work, Classes, Midterms, Queen's, Ultimate, Family.",
      title={"type": "string"},
      start={"type": "string", "description": "Local start, YYYY-MM-DDTHH:MM, or YYYY-MM-DD for all day"},
      duration_minutes={"type": "integer", "minimum": 1,
                        "description": "Length; 60 if not said. Ignored for all-day events"},
      location={"type": "string", "description": "Where, or empty"},
      calendar={"type": "string", "description": "Which calendar; empty for the default"})
def add_event(title, start, duration_minutes, location, calendar, record=True):
    if "T" in start:
        begin = datetime.fromisoformat(start).replace(tzinfo=TZ)
        finish = begin + timedelta(minutes=duration_minutes)
    else:
        begin = date.fromisoformat(start)
        finish = begin + timedelta(days=1)
    with _lock:
        cals = _get_calendars()
        # Match loosely ("queens" -> "Queen’s"); unknown or empty names go to the default.
        key = lambda n: "".join(ch for ch in n.lower() if ch.isalnum())
        by_key = {key(n): n for n in cals}
        # "Benji" is the calendar called Jarvis until it's renamed in iCloud.
        find = lambda n: by_key.get(key(n)) or (by_key.get("jarvis") if key(n) == "benji" else None)
        name = find(calendar) or find(config.ICLOUD_CALENDAR) or next(iter(cals))
        cal = cals[name]
        fields = {"dtstart": begin, "dtend": finish, "summary": title}
        if location:
            fields["location"] = location
        cal.add_event(**fields)
    summary = _describe(begin, finish, title, location)
    if record:  # intake posts its own summary instead
        notify.record(f"📅 Added to {name}: {summary}")
    return f"Added to {name}: {summary}"


def _parse_start(text):
    """A start as the tools take it: YYYY-MM-DDTHH:MM (local) or YYYY-MM-DD (all day)."""
    if "T" in text:
        return datetime.fromisoformat(text).replace(tzinfo=TZ)
    return date.fromisoformat(text)


def _occurrence(event_id):
    """(calendar name, the occurrence as a caldav object) for an id from get_events."""
    uid, _, when = event_id.rpartition("|")
    if not uid:
        raise ValueError("That isn't an event id: get it from get_events.")
    start = datetime.fromisoformat(when) if "T" in when else date.fromisoformat(when)
    if isinstance(start, datetime):
        start = _local(start)
        window = (start - timedelta(minutes=1), start + timedelta(minutes=1))
    else:
        day = datetime.combine(start, datetime.min.time(), TZ)
        window = (day, day + timedelta(days=1))

    def search(item):
        name, cal = item
        for ev in cal.search(start=window[0], end=window[1], event=True, expand=True):
            c = ev.icalendar_component
            if str(c.get("uid", "")) == uid and _local(c.decoded("dtstart")) == start:
                return name, ev
        return None

    with _lock, ThreadPoolExecutor(max_workers=8) as pool:
        found = [f for f in pool.map(search, _get_calendars().items()) if f]
    if not found:
        raise LookupError("No such event any more: look it up again with get_events.")
    return found[0]


def _summary(c):
    start = _local(c.decoded("dtstart"))
    end = _local(c.decoded("dtend")) if "dtend" in c else start
    return _describe(start, end, str(c.get("summary", "(no title)")), str(c.get("location", "")))


def _series(ev):
    """The whole event an occurrence is from (every component), loaded from its URL: iCloud
    refuses searches by uid."""
    whole = caldav.Event(client=ev.client, url=ev.url, parent=ev.parent)
    with _lock:
        whole.load()
    return whole


def _drop_override(series, recurrence):
    """Remove a repeating event's changed copy of one occurrence, if it has one."""
    inst = series.icalendar_instance
    for sub in list(inst.subcomponents):
        if sub.name == "VEVENT" and "recurrence-id" in sub \
                and _local(sub.decoded("recurrence-id")) == _local(recurrence):
            inst.subcomponents.remove(sub)


def _shift_occurrences(series, delta):
    """After a repeating event's start moved by delta: move its changed occurrences' ids and
    its skipped dates with it, so they still match an occurrence."""
    if not delta or isinstance(delta, int):
        return
    for sub in series.icalendar_instance.walk("VEVENT"):
        if "recurrence-id" in sub:
            moved = _local(sub.decoded("recurrence-id")) + delta
            sub.pop("recurrence-id")
            sub.add("recurrence-id", moved)
        elif "exdate" in sub:
            lists = sub["exdate"] if isinstance(sub["exdate"], list) else [sub["exdate"]]
            dates = [_local(d.dt) + delta for x in lists for d in x.dts]
            sub.pop("exdate")
            for d in dates:
                sub.add("exdate", d)


def _master(series):
    return next(c for c in series.icalendar_instance.walk("VEVENT") if "recurrence-id" not in c)


@tool("Change an event on the owner's Apple Calendar: its title, time, length or place. Do it "
      "straight away when asked, then say what it is now. Find the event with get_events first.",
      event_id={"type": "string", "description": "The event's id from get_events"},
      title={"type": "string", "description": "New title, or empty to keep it"},
      start={"type": "string", "description": "New local start, YYYY-MM-DDTHH:MM, or YYYY-MM-DD "
                                              "for all day; empty to keep it"},
      duration_minutes={"type": "integer", "minimum": 0,
                        "description": "New length; 0 keeps it (moving an event keeps its length)"},
      location={"type": "string", "description": "New place, \"-\" to clear it, or empty to keep it"},
      whole_series={"type": "boolean",
                    "description": "For a repeating event: true changes every occurrence, false "
                                   "only this one. Only true when the owner said so."})
def change_event(event_id, title, start, duration_minutes, location, whole_series):
    name, ev = _occurrence(event_id)
    c = ev.icalendar_component
    repeating = "recurrence-id" in c or "rrule" in c
    old_start = _local(c.decoded("dtstart"))
    old_end = _local(c.decoded("dtend")) if "dtend" in c else old_start
    new_start = _parse_start(start) if start else old_start
    if duration_minutes and isinstance(new_start, datetime):
        new_end = new_start + timedelta(minutes=duration_minutes)
    elif isinstance(new_start, datetime) == isinstance(old_start, datetime):
        new_end = new_start + (old_end - old_start)
    else:  # timed <-> all day
        new_end = (new_start + timedelta(hours=1) if isinstance(new_start, datetime)
                   else new_start + timedelta(days=1))

    def edit(comp, shift_from=None):
        if title:
            comp["summary"] = title
        if location == "-":
            comp.pop("location", None)
        elif location:
            comp["location"] = location
        if start or duration_minutes:
            s, e = new_start, new_end
            if shift_from is not None:  # the series: move its first occurrence by as much
                first = _local(comp.decoded("dtstart"))
                if isinstance(first, datetime) and isinstance(new_start, datetime):
                    s = first + (new_start - shift_from)
                    e = s + (new_end - new_start)
            for key, value in (("dtstart", s), ("dtend", e)):
                comp.pop(key, None)
                comp.add(key, value)
            comp.pop("duration", None)

    if repeating and whole_series:
        series = _series(ev)
        master = _master(series)
        recurrence = c.decoded("recurrence-id") if "recurrence-id" in c else c.decoded("dtstart")
        first = _local(master.decoded("dtstart"))
        edit(master, shift_from=_local(recurrence))
        _shift_occurrences(series, _local(master.decoded("dtstart")) - first)
        with _lock:
            series.save(only_this_recurrence=False)
        done = f"Changed every occurrence on {name}; the first is now {_summary(master)}"
    elif repeating:  # an override for this occurrence, in place of any it had
        series = _series(ev)
        if "recurrence-id" not in c:
            c.add("recurrence-id", old_start)
        c.pop("rrule", None)
        _drop_override(series, c.decoded("recurrence-id"))
        edit(c)
        series.icalendar_instance.add_component(c)
        with _lock:
            series.save(only_this_recurrence=False)
        done = f"Changed on {name}: {_summary(c)}"
    else:
        edit(c)
        with _lock:
            ev.save(only_this_recurrence=False)
        done = f"Changed on {name}: {_summary(c)}"
    notify.record(f"📅 {done}")
    return done


@tool("Delete an event from the owner's Apple Calendar. This only gets it ready: read the event "
      "back (title and time) and ask the owner to confirm, then call confirm_delete_event once "
      "they say yes. Find the event with get_events first.",
      event_id={"type": "string", "description": "The event's id from get_events"},
      whole_series={"type": "boolean",
                    "description": "For a repeating event: true deletes every occurrence, false "
                                   "only this one. Only true when the owner said so."})
def delete_event(event_id, whole_series):
    global _pending
    name, ev = _occurrence(event_id)
    c = ev.icalendar_component
    repeating = "recurrence-id" in c or "rrule" in c
    what = _summary(c) + (" (every occurrence)" if repeating and whole_series
                          else " (this occurrence only)" if repeating else "")
    _pending = {"id": event_id, "calendar": name, "whole": repeating and whole_series,
                "repeating": repeating, "what": what, "made": tools.turn}
    return (f"Not deleted yet: {what}, on {name}. Read it back and ask the owner to confirm "
            "before calling confirm_delete_event.")


@tool("Delete the event delete_event got ready, after the owner has heard it and said yes.")
def confirm_delete_event():
    global _pending
    pending = _pending
    if pending is None:
        return "Nothing is waiting to be deleted. Call delete_event first."
    # Through MCP (no asker) the Claude session asks its owner itself; turns aren't counted there.
    if tools.asker.get() is not None and pending["made"] >= tools.turn:
        return "Not deleted: the owner hasn't confirmed yet. Read the event back and wait for their yes."
    _pending = None
    name, ev = _occurrence(pending["id"])
    c = ev.icalendar_component
    if pending["whole"] or not pending["repeating"]:
        series = _series(ev)
        with _lock:
            series.delete()
    else:  # one occurrence: the series skips it
        series = _series(ev)
        recurrence = c.decoded("recurrence-id") if "recurrence-id" in c else c.decoded("dtstart")
        _drop_override(series, recurrence)
        _master(series).add("exdate", recurrence)
        with _lock:
            series.save(only_this_recurrence=False)
    notify.record(f"🗑️ Deleted from {name}: {pending['what']}")
    return f"Deleted from {name}: {pending['what']}."
