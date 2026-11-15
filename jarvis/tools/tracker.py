"""The owner's habit tracker, a Google Sheet (TRACKER_SHEET_ID) with three tabs:

- Goals: the daily goals (with which ones Jarvis ticks by itself), the weekly goals with a
  target count, and the settings (target accuracy, up-by and bed-by times, phone screen time
  limit). Editing it changes the goals from the next week's block on.
- Tracker: one block per week (Sunday to Saturday), the current week at the top. A block has
  a checkbox per goal per day (daily goals, then weekly goals under their own heading, whose
  count is the days ticked), each day's score (daily goals only, coloured like the calendars
  further on; each block has its own colour rule, which moves with it), the phone screen
  time per day, and the week's accuracy against its target. To the right, a calendar per
  month (this month on top), a cell per day showing its number, coloured by its score from
  red through yellow to green at the target, with the score in the cell's note when hovered
  over (notes are written by Jarvis: after its own ticks, and by check every minute for
  ticks made by hand). Everything else is a formula, so ticks made in the sheet by hand
  count too.
- Monthly: each month's accuracy (the average of the weeks whose Sunday is in it) against
  the target, also formulas.

Week accuracy = the average over all goals, each weighing the same: a daily goal scores the
days it was done / 7, a weekly goal scores min(r, 1) + max(r - 1, 0) / 2 with r = count /
target (2 of 3 = 66.7%, 4 of 3 = 116.7%), so a week can go over 100%.

Jarvis ticks goals when the owner says what they did (tick_habits), answers "how am I doing"
(habit_status), and ticks some by itself: the goodnight goal when goodnight is said before the
bed-by time, the wake goal when a morning alarm set before the up-by time is turned off, and
the screen time goal from set_screen_time. The proactive loop (check) puts in a new week's
block once Sunday has begun, and a new month's calendar and Monthly row on the 1st. Weeks go in
only in the block columns and calendars only in theirs, so neither moves the other. Blocks and
calendars are found by their dates, never by where they are, and the calendars look each day's
score up by date.

Set up the tabs once (safe to run again): python -m jarvis.tools.tracker setup
Then: python -m jarvis.tools.tracker [status|week|month|notes]
"""

import calendar
import difflib
import json
import logging
import re
import threading
from datetime import date, datetime, time, timedelta

from googleapiclient.discovery import build

from jarvis import config, google_auth
from jarvis.tools import tool
from jarvis.tools.clock import TZ

log = logging.getLogger(__name__)

TRACKER, GOALS, MONTHLY = "Tracker", "Goals", "Monthly"  # tab names
DAY_STARTS = 4  # before 4 am it's still the evening before (a 1 am "I read" counts for yesterday)
EVENING_FROM = 18  # a goodnight from 6 pm on can tick the bed-by goal
MORNING_FROM, MORNING_UNTIL = 4, 12  # a morning alarm goes off in these hours
DEFAULTS = {"target": 0.8, "up_by": time(8, 45), "bed_by": time(0, 30), "screen_hours": 2.0}

# Labels in column A that mark a block's rows; Jarvis finds blocks and rows by them.
TITLE, HEADER, WEEKLY_HEADER = "Week of", "Daily goals", "Weekly goals"
DAY_ROW, SCREEN_ROW, ACCURACY_ROW = "Day score", "Phone screen time (h)", "Week accuracy"
# Columns of a block (0-based): goal names, Sun..Sat, then done (a daily goal's share of days,
# a weekly goal's count), a weekly goal's target and score. Then hidden ones Jarvis keeps notes
# in: which daily goal it ticks by itself, and the week's Sunday on the accuracy row (META, for
# the Monthly formulas); the days' dates on the day score row (DATES..+6, for the calendars).
NAME, SUN, DONE, TARGET, SCORE = 0, 1, 8, 9, 10
COUNT = DONE
META, DATES = 11, 12
WIDTH = DATES + 7  # a block's columns, A to S; new weeks shift only these down
CAL = WIDTH + 1  # the calendars' Sun..Sat columns, U to AA (T is a gap)
CAL_TARGET = (1, CAL + 6)  # AA1: the target the heatmap colours go by (from Goals)
# The Goals tab's columns: daily goal + who ticks it; weekly goal + target; setting + value.
G_DAILY, G_ROLE, G_WEEKLY, G_TARGET, G_SETTING, G_VALUE = 0, 1, 3, 4, 6, 7
ROLES = {"bed": "goodnight", "wake": "morning alarm", "screen": "screen time"}  # key -> Goals text
SETTINGS = [("Target accuracy", "target"), ("Up by", "up_by"), ("Bed by", "bed_by"),
            ("Phone screen time limit (hours)", "screen_hours")]
FUTURE, NO_DAY = "–", "n/a"  # calendar days still to come, and ones no week block has

_lock = threading.RLock()  # one change to the sheet at a time (tools, routines, proactive)

DARK, LIGHT, GRID = {"red": 0.12, "green": 0.31, "blue": 0.47}, \
    {"red": 0.85, "green": 0.89, "blue": 0.95}, {"red": 0.8, "green": 0.8, "blue": 0.8}
GREEN, RED = {"red": 0.72, "green": 0.88, "blue": 0.73}, {"red": 0.96, "green": 0.73, "blue": 0.71}
TICKED, TODAY = {"red": 0.89, "green": 0.95, "blue": 0.88}, {"red": 1, "green": 0.9, "blue": 0.6}
WHITE, GREY = {"red": 1, "green": 1, "blue": 1}, {"red": 0.4, "green": 0.4, "blue": 0.4}
SUBHEAD, PAST = {"red": 0.93, "green": 0.95, "blue": 0.98}, {"red": 0.93, "green": 0.93, "blue": 0.93}
HEAT = ({"red": 0.9, "green": 0.49, "blue": 0.45}, {"red": 1, "green": 0.85, "blue": 0.4},
        {"red": 0.42, "green": 0.75, "blue": 0.47})  # 0, half the target, the target


# --- Dates and scores ----------------------------------------------------------------------

def week_start(day):
    """The Sunday a week starts on."""
    return day - timedelta(days=(day.weekday() + 1) % 7)


def today(now=None):
    """The day a tick counts for by default: before DAY_STARTS it's still yesterday."""
    now = now or datetime.now(TZ)
    return (now - timedelta(hours=DAY_STARTS)).date()


def title(sunday):
    saturday = sunday + timedelta(days=6)
    if sunday.year != saturday.year:
        return f"{TITLE} Sun {sunday:%b} {sunday.day}, {sunday.year} – Sat {saturday:%b} " \
               f"{saturday.day}, {saturday.year}"
    return f"{TITLE} Sun {sunday:%b} {sunday.day} – Sat {saturday:%b} {saturday.day}, {sunday.year}"


def weekly_score(count, target):
    """min(r, 1) + max(r - 1, 0) / 2, r = count / target: the part over 100% counts half."""
    r = count / target
    return min(r, 1) + max(r - 1, 0) / 2


def _serial(day):
    return (day - date(1899, 12, 30)).days  # how Sheets stores dates


def _from_serial(n):
    return date(1899, 12, 30) + timedelta(days=int(n))


def _time(value, default):
    """A time from the Goals tab: a fraction of a day (8:45 AM = 0.364...) or text like 8:45."""
    if isinstance(value, (int, float)) and 0 <= value < 1:
        minutes = round(value * 24 * 60)
        return time(minutes // 60 % 24, minutes % 60)
    m = re.match(r"\s*(\d{1,2})(?::(\d\d))?\s*([ap])?", str(value).lower())
    if not m:
        return default
    hour, minute = int(m.group(1)) % 12 if m.group(3) else int(m.group(1)), int(m.group(2) or 0)
    if m.group(3) == "p":
        hour += 12
    return time(hour % 24, minute) if minute < 60 else default


def bed_deadline(evening, bed_by):
    """When bed-by is on the night that starts on day evening (00:30 is the next day)."""
    return datetime.combine(evening + timedelta(days=bed_by.hour < 12), bed_by, TZ)


def night_of(at):
    """The day whose evening at is in: a goodnight at 00:15 Sunday is Saturday's."""
    return (at - timedelta(hours=12)).date()


# --- The sheet -----------------------------------------------------------------------------

def _sheets():
    if not config.TRACKER_SHEET_ID:
        raise RuntimeError("No habit tracker sheet set (TRACKER_SHEET_ID in .env)")
    # New client per call; see gmail._gmail.
    return build("sheets", "v4", credentials=google_auth.credentials(),
                 cache_discovery=False).spreadsheets()


def _tab(name):
    return "'" + name.replace("'", "''") + "'"


def _col(col):
    """0-based column -> its letters (27 -> AB)."""
    letters, col = "", col + 1
    while col:
        col, rem = divmod(col - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _a1(row, col):
    """1-based row, 0-based column -> B7."""
    return f"{_col(col)}{row}"


def _grid(tab):
    """A tab's values as shown (formulas worked out), rows and cells as the API gives them:
    trailing empty ones left off."""
    return _sheets().values().get(spreadsheetId=config.TRACKER_SHEET_ID, range=_tab(tab),
                                  valueRenderOption="UNFORMATTED_VALUE").execute().get("values", [])


def _write(tab, cells):
    """cells: {(row, col): value}, row 1-based, col 0-based."""
    if cells:
        _sheets().values().batchUpdate(spreadsheetId=config.TRACKER_SHEET_ID, body={
            "valueInputOption": "USER_ENTERED",
            "data": [{"range": f"{_tab(tab)}!{_a1(r, c)}", "values": [[v]]}
                     for (r, c), v in cells.items()]}).execute()


def _tab_ids():
    meta = _sheets().get(spreadsheetId=config.TRACKER_SHEET_ID,
                         fields="sheets.properties(sheetId,title)").execute()
    return {s["properties"]["title"]: s["properties"]["sheetId"] for s in meta["sheets"]}


def _batch(requests):
    if requests:
        _sheets().batchUpdate(spreadsheetId=config.TRACKER_SHEET_ID,
                              body={"requests": requests}).execute()


def _at(grid, row, col):
    """grid's cell at 1-based row, 0-based col, "" if it's off the end."""
    try:
        return grid[row - 1][col]
    except IndexError:
        return ""


# --- The Goals tab -------------------------------------------------------------------------

def _role(text):
    text = str(text).lower()
    if "night" in text or "bed" in text:
        return "bed"
    if "alarm" in text or "wake" in text:
        return "wake"
    return "screen" if "screen" in text else ""


def parse_goals(grid):
    """The Goals tab -> {"daily": [(name, role)], "weekly": [(name, target)], and the
    settings}. Blank rows are skipped, so goals can be added anywhere in a column."""
    goals = {"daily": [], "weekly": [], **DEFAULTS}
    for n in range(2, len(grid) + 1):
        if name := str(_at(grid, n, G_DAILY)).strip():
            goals["daily"].append((name, _role(_at(grid, n, G_ROLE))))
        target = _at(grid, n, G_TARGET)
        if (name := str(_at(grid, n, G_WEEKLY)).strip()) and isinstance(target, (int, float)) \
                and target > 0:
            goals["weekly"].append((name, target))
        label, value = str(_at(grid, n, G_SETTING)).lower(), _at(grid, n, G_VALUE)
        if value == "":
            continue
        if "target" in label and isinstance(value, (int, float)):
            goals["target"] = value / 100 if value > 1.5 else value  # 80 or 80%
        elif "up" in label or "wake" in label:
            goals["up_by"] = _time(value, DEFAULTS["up_by"])
        elif "bed" in label:
            goals["bed_by"] = _time(value, DEFAULTS["bed_by"])
        elif "screen" in label and isinstance(value, (int, float)):
            goals["screen_hours"] = float(value)
    return goals


def goals():
    return parse_goals(_grid(GOALS))


# --- Blocks --------------------------------------------------------------------------------

def blocks(grid):
    """The week blocks in the Tracker tab, wherever they are: dicts with "sunday", "header"
    (its row), "daily" ([{"name", "row", "role"}]) and "weekly" ([{"name", "row"}]), and the
    "day", "screen" and "accuracy" rows (None if missing). Rows are 1-based."""
    found = []
    for n in range(1, len(grid) + 1):
        if _at(grid, n, NAME) != HEADER or not isinstance(_at(grid, n, SUN), (int, float)):
            continue
        block = {"sunday": _from_serial(_at(grid, n, SUN)), "header": n, "daily": [],
                 "weekly": [], "day": None, "screen": None, "accuracy": None}
        section = "daily"
        for m in range(n + 1, len(grid) + 1):
            label = str(_at(grid, m, NAME)).strip()
            if label == HEADER or label.startswith(TITLE):
                break  # the next block: this one's bottom rows were deleted
            if label == WEEKLY_HEADER:
                section = "weekly"
            elif label == DAY_ROW:
                block["day"], section = m, None
            elif label == SCREEN_ROW:
                block["screen"] = m
            elif label == ACCURACY_ROW:
                block["accuracy"] = m
                break
            elif label and section == "daily":
                block["daily"].append({"name": label, "row": m, "role": str(_at(grid, m, META))})
            elif label and section == "weekly":
                block["weekly"].append({"name": label, "row": m})
        found.append(block)
    return found


def _block(grid, day):
    sunday = week_start(day)
    return next((b for b in blocks(grid) if b["sunday"] == sunday), None)


def block_values(sunday, goals, first):
    """The cells of a new block whose title is on row first: a list of rows of values
    (formulas as text, checkboxes as False), WIDTH wide."""
    daily, weekly = goals["daily"], goals["weekly"]
    top = first + 2  # the first daily goal's row
    last = top + max(len(daily), 1) - 1
    w_top = last + 2  # the first weekly goal's, under their heading
    w_last = w_top + len(weekly) - 1
    dates = [_serial(sunday + timedelta(days=d)) for d in range(7)]
    blank = lambda: [""] * WIDTH  # noqa: E731
    rows = [blank(), blank()]
    rows[0][NAME] = title(sunday)
    rows[1][NAME:DONE + 1] = [HEADER, *dates, "Done"]
    for i in range(max(len(daily), 1)):
        row, n = blank(), top + i
        if i < len(daily):
            name, role = daily[i]
            row[NAME:DONE + 1] = [name, *[False] * 7, f"=COUNTIF({_a1(n, SUN)}:{_a1(n, SUN + 6)},TRUE)/7"]
            row[META] = role
        rows.append(row)
    rows.append(blank())
    rows[-1][NAME:SCORE + 1] = [WEEKLY_HEADER, *dates, "Count", "Target", "Score"]
    for i, (name, target) in enumerate(weekly):
        row, n = blank(), w_top + i
        count, goal = _a1(n, COUNT), _a1(n, TARGET)
        row[NAME:SCORE + 1] = [name, *[False] * 7,
                               f"=COUNTIF({_a1(n, SUN)}:{_a1(n, SUN + 6)},TRUE)", target,
                               f"=IF({goal}>0,MIN({count}/{goal},1)+MAX({count}/{goal}-1,0)/2,\"\")"]
        rows.append(row)
    day, screen, accuracy = blank(), blank(), blank()
    day[NAME] = DAY_ROW
    names = f"$A${top}:$A${last}"
    for d in range(7):
        column = f"{_a1(top, SUN + d)}:{_a1(last, SUN + d)}"
        day[SUN + d] = f"=IFERROR(COUNTIF({column},TRUE)/COUNTA({names}),\"\")"
    day[DATES:DATES + 7] = dates
    screen[NAME] = SCREEN_ROW
    sums, counts = [f"SUM({_a1(top, DONE)}:{_a1(last, DONE)})"], [f"COUNT({_a1(top, DONE)}:{_a1(last, DONE)})"]
    if weekly:
        scores = f"{_a1(w_top, SCORE)}:{_a1(w_last, SCORE)}"
        sums.append(f"SUM({scores})")
        counts.append(f"COUNT({scores})")
    accuracy[NAME:SUN + 3] = [ACCURACY_ROW,
                              f"=IFERROR(({'+'.join(sums)})/({'+'.join(counts)}),\"\")",
                              "Target", goals["target"]]
    accuracy[META] = _serial(sunday)
    return rows + [day, screen, accuracy, blank()]  # a blank row between weeks


def _value(v):
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, (int, float)):
        return {"numberValue": v}
    if isinstance(v, str) and v.startswith("="):
        return {"formulaValue": v}
    return {"stringValue": str(v)}


def _range(tab_id, row0, row1, col0=0, col1=WIDTH):
    """0-based, end exclusive, as the API wants."""
    return {"sheetId": tab_id, "startRowIndex": row0, "endRowIndex": row1,
            "startColumnIndex": col0, "endColumnIndex": col1}


def _fmt(rng, **fmt):
    return {"repeatCell": {"range": rng, "cell": {"userEnteredFormat": fmt},
                           "fields": ",".join(f"userEnteredFormat.{f}" for f in fmt)}}


def _number(pattern, kind="NUMBER"):
    return {"type": kind, "pattern": pattern}


def _border(color=GRID, style="SOLID"):
    return {"style": style, "color": color}


def _gradient(rng):
    """A conditional format rule colouring rng's numbers red at 0, yellow at half the target
    and green from the target (AA1) up; text (an empty score) stays as it is."""
    target = f"${_col(CAL_TARGET[1])}${CAL_TARGET[0]}"
    points = [{"type": "NUMBER", "value": v, "color": c}
              for v, c in zip(("0", f"={target}/2", f"={target}"), HEAT)]
    return {"ranges": [rng], "gradientRule": dict(zip(("minpoint", "midpoint", "maxpoint"), points))}


def day_score_rules(tab_id, grid):
    """Requests adding a block's day score heatmap (its own rule: a column-wide one would
    colour dates, hours and accuracies too) for every block in grid."""
    return [{"addConditionalFormatRule": {"index": 0, "rule": _gradient(
        _range(tab_id, b["day"] - 1, b["day"], SUN, SUN + 7))}} for b in blocks(grid) if b["day"]]


def _box(rng, inner=True):
    sides = {s: _border() for s in ("top", "bottom", "left", "right")}
    if inner:
        sides.update(innerHorizontal=_border(), innerVertical=_border())
    return {"updateBorders": {"range": rng, **sides}}


def _insert(tab_id, row0, height, col0, col1, values):
    """Requests that make room for height rows at row0 (0-based) in columns col0..col1 only,
    pushing what's there down, and fill them with values: the rows to the side don't move.
    The sheet grows by height rows first, so nothing falls off the bottom."""
    rng = _range(tab_id, row0, row0 + height, col0, col1)
    return [
        {"appendDimension": {"sheetId": tab_id, "dimension": "ROWS", "length": height}},
        {"insertRange": {"range": rng, "shiftDimension": "ROWS"}},
        {"unmergeCells": {"range": rng}},
        {"repeatCell": {"range": rng, "cell": {}, "fields": "userEnteredFormat,dataValidation"}},
        {"updateCells": {"range": rng, "fields": "userEnteredValue",
                         "rows": [{"values": [{"userEnteredValue": _value(v)} if v != "" else {}
                                              for v in row]} for row in values]}},
    ]


def block_requests(tab_id, sunday, goals, first):
    """batchUpdate requests that put a new block in, title on row first (1-based), the blocks
    below moving down (the calendars beside them stay put): values, formats, checkboxes,
    borders. One request list, so a block goes in whole or not at all."""
    values = block_values(sunday, goals, first)
    r0 = first - 1  # 0-based row of the title
    at = {row[NAME]: r0 + i for i, row in enumerate(values) if row[NAME]}
    daily0, daily1 = r0 + 2, at[WEEKLY_HEADER]  # daily goal rows (end exclusive)
    weekly0, weekly1 = at[WEEKLY_HEADER] + 1, at[DAY_ROW]
    day0 = at[DAY_ROW]
    rng = lambda a, b, c0=0, c1=DONE + 1: _range(tab_id, a, b, c0, c1)  # noqa: E731
    centre = {"horizontalAlignment": "CENTER"}
    return [
        *_insert(tab_id, r0, len(values), 0, WIDTH, values),
        {"mergeCells": {"range": rng(r0, r0 + 1, 0, SCORE + 1), "mergeType": "MERGE_ALL"}},
        _fmt(rng(r0, r0 + 1, 0, SCORE + 1), backgroundColor=DARK,
             textFormat={"bold": True, "fontSize": 12, "foregroundColor": WHITE},
             verticalAlignment="MIDDLE", padding={"left": 6, "top": 4, "bottom": 4}),
        # the two headings: dates over the checkboxes
        _fmt(rng(r0 + 1, r0 + 2), backgroundColor=LIGHT, textFormat={"bold": True}, **centre),
        _fmt(rng(daily1, daily1 + 1, 0, SCORE + 1), backgroundColor=SUBHEAD,
             textFormat={"bold": True}, **centre),
        *[_fmt(rng(r, r + 1, NAME, NAME + 1), horizontalAlignment="LEFT") for r in (r0 + 1, daily1)],
        *[_fmt(rng(r, r + 1, SUN, SUN + 7), numberFormat=_number("ddd mmm d", "DATE"))
          for r in (r0 + 1, daily1)],
        _fmt(rng(daily0, weekly1, SUN, SCORE + 1), **centre),
        _fmt(rng(daily0, daily1, DONE, DONE + 1), numberFormat=_number("0%"),
             textFormat={"foregroundColor": GREY}),
        _fmt(rng(weekly0, weekly1, SCORE, SCORE + 1), numberFormat=_number("0.0%")),
        {"setDataValidation": {"range": rng(daily0, daily1, SUN, SUN + 7),
                               "rule": {"condition": {"type": "BOOLEAN"}}}},
        {"setDataValidation": {"range": rng(weekly0, weekly1, SUN, SUN + 7),
                               "rule": {"condition": {"type": "BOOLEAN"}}}},
        # day score (daily goals only), screen time, accuracy
        _fmt(rng(day0, day0 + 1), textFormat={"bold": True}, numberFormat=_number("0%"), **centre),
        _fmt(rng(day0 + 1, day0 + 2), numberFormat=_number("0.0"), **centre,
             textFormat={"italic": True, "foregroundColor": GREY}),
        *[_fmt(rng(r, r + 1, NAME, NAME + 1), horizontalAlignment="LEFT") for r in (day0, day0 + 1)],
        _fmt(rng(day0 + 2, day0 + 3, 0, 1), textFormat={"bold": True, "fontSize": 11}),
        _fmt(rng(day0 + 2, day0 + 3, SUN, SUN + 1), numberFormat=_number("0.0%"),
             textFormat={"bold": True, "fontSize": 11}, **centre),
        _fmt(rng(day0 + 2, day0 + 3, SUN + 1, SUN + 2), horizontalAlignment="RIGHT",
             textFormat={"foregroundColor": GREY}),
        _fmt(rng(day0 + 2, day0 + 3, SUN + 2, SUN + 3), numberFormat=_number("0%"),
             textFormat={"foregroundColor": GREY}, **centre),
        _box(rng(r0 + 1, daily1)),
        _box(rng(daily1, weekly1, 0, SCORE + 1)),
        _box(rng(day0, day0 + 2)),
        {"updateBorders": {"range": rng(day0, day0 + 1), "top": _border(GREY, "SOLID_MEDIUM")}},
        # the day scores' heatmap; older blocks' rules move down with their rows
        {"addConditionalFormatRule": {"index": 0, "rule": _gradient(rng(day0, day0 + 1, SUN, SUN + 7))}},
    ]


# --- Month calendars -----------------------------------------------------------------------

def calendars(grid):
    """The month calendars beside the blocks: [{"month": its 1st, "row": its title row}]."""
    found = []
    for n in range(1, len(grid) + 1):
        if _at(grid, n + 1, CAL) != "Sun":
            continue
        try:
            found.append({"month": datetime.strptime(str(_at(grid, n, CAL)), "%B %Y").date(),
                          "row": n})
        except ValueError:
            pass
    return found


def _weeks(month):
    """The month's weeks, Sunday first: lists of 7 dates (days of the months around it too)."""
    return calendar.Calendar(firstweekday=6).monthdatescalendar(month.year, month.month)


def calendar_values(month):
    """A month's calendar, CAL..CAL+6 wide: its name, the weekdays, a row per week with a cell
    per day of the month, and a blank row. A day's value is its score, looked up by date in
    the day score rows' hidden dates: – for days still to come, n/a for days no block has
    (both text, so the colour scale leaves them alone). Its number format shows the day
    number whatever the value (day_format); the score itself is in its note (refresh_notes)."""
    rows = [[f"{month:%B %Y}"] + [""] * 6, ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]]
    days, dates = f"${_col(SUN)}:${_col(SUN + 6)}", f"${_col(DATES)}:${_col(DATES + 6)}"
    for week in _weeks(month):
        row = [""] * 7
        for i, d in enumerate(week):
            if d.month == month.month:
                when = f"DATE({d.year},{d.month},{d.day})"
                row[i] = (f'=IF({when}>TODAY(),"{FUTURE}",IF(COUNTIF({dates},{when})=0,"{NO_DAY}",'
                          f"SUMIFS({days},{dates},{when})))")
        rows.append(row)
    return rows + [[""] * 7]


def day_format(day):
    """A number format that shows only the day number, for a number (any sign) or text."""
    return _number(";".join([f'"{day.day}"'] * 4))


def calendar_requests(tab_id, month, first):
    """Put month's calendar in with its title on row first (1-based), older calendars moving
    down and the blocks beside them staying put."""
    values = calendar_values(month)
    r0, end = first - 1, first - 1 + len(values) - 1  # end: the blank row after it
    rng = lambda a, b: _range(tab_id, a, b, CAL, CAL + 7)  # noqa: E731
    formats = [{"values": [{"userEnteredFormat": {"numberFormat": day_format(d)}}
                           if d.month == month.month else {} for d in week]}
               for week in _weeks(month)]
    return [
        *_insert(tab_id, r0, len(values), CAL, CAL + 7, values),
        {"mergeCells": {"range": rng(r0, r0 + 1), "mergeType": "MERGE_ALL"}},
        _fmt(rng(r0, r0 + 1), backgroundColor=DARK, horizontalAlignment="CENTER",
             textFormat={"bold": True, "fontSize": 11, "foregroundColor": WHITE}),
        _fmt(rng(r0 + 1, r0 + 2), backgroundColor=LIGHT, horizontalAlignment="CENTER",
             textFormat={"bold": True, "fontSize": 9}),
        _fmt(rng(r0 + 2, end), horizontalAlignment="CENTER", verticalAlignment="MIDDLE"),
        {"updateCells": {"range": rng(r0 + 2, end), "rows": formats,
                         "fields": "userEnteredFormat.numberFormat"}},
        _box(rng(r0 + 1, end)),
    ]


def _calendar_cells(cal):
    """{date: (row, col)} of a found calendar's days (rows 1-based, cols 0-based)."""
    return {d: (cal["row"] + 2 + w, CAL + i) for w, week in enumerate(_weeks(cal["month"]))
            for i, d in enumerate(week) if d.month == cal["month"].month}


def day_note(day, block, grid):
    """The hover note for a calendar day: "Sun Nov 15: 64% (7/11)" from the block's daily
    goals, or "" when no block has the day."""
    if block is None or not block["daily"]:
        return ""
    column = SUN + (day - block["sunday"]).days
    done = sum(_at(grid, g["row"], column) is True for g in block["daily"])
    total = len(block["daily"])
    return f"{day:%a %b} {day.day}: {done / total:.0%} ({done}/{total})"


def _notes(tab, row0, row1, col0, col1):
    """The notes in a range (1-based rows, end inclusive; 0-based cols, end exclusive):
    {(row, col): note}, empty ones left out."""
    got = _sheets().get(spreadsheetId=config.TRACKER_SHEET_ID,
                        ranges=[f"{_tab(tab)}!{_a1(row0, col0)}:{_a1(row1, col1 - 1)}"],
                        fields="sheets.data.rowData.values.note").execute()
    data = (got["sheets"][0].get("data") or [{}])[0]
    return {(row0 + r, col0 + c): cell["note"]
            for r, row in enumerate(data.get("rowData", []))
            for c, cell in enumerate(row.get("values", [])) if cell.get("note")}


def refresh_notes(months=(), now=None):
    """Bring the calendar days' hover notes up to date: this month's (and last month's in
    the first week of a month, for a week that started in it), and months' (their 1sts).
    Days still to come get none. Only notes that changed are written; returns how many."""
    day = today(now)
    wanted = {day.replace(day=1), *months}
    if day.day <= 7:
        wanted.add((day.replace(day=1) - timedelta(days=1)).replace(day=1))
    with _lock:
        grid = _grid(TRACKER)
        found = blocks(grid)
        by_week = {b["sunday"]: b for b in found}
        requests, tab_id = [], None
        for cal in calendars(grid):
            if cal["month"] not in wanted:
                continue
            cells = _calendar_cells(cal)
            rows = [r for r, _ in cells.values()]
            have = _notes(TRACKER, min(rows), max(rows), CAL, CAL + 7)
            for d, (r, c) in cells.items():
                note = day_note(d, by_week.get(week_start(d)), grid) if d <= day else ""
                if note != have.get((r, c), ""):
                    tab_id = tab_id if tab_id is not None else _tab_ids()[TRACKER]
                    requests.append({"updateCells": {
                        "range": _range(tab_id, r - 1, r, c, c + 1), "fields": "note",
                        "rows": [{"values": [{"note": note} if note else {}]}]}})
        _batch(requests)
    return len(requests)


def _notes_later(*days):
    """refresh_notes in the background, for the months of days too (a tick for last month)."""
    _quietly("notes", lambda: refresh_notes({d.replace(day=1) for d in days}))


def month_requests(tab_id, month, row):
    """Put a Monthly row in for month (its 1st) at row (1-based), rows below moving down."""
    r0, a, meta = row - 1, f"$A{row}", f"{_tab(TRACKER)}!${_col(META)}:${_col(META)}"
    within = (f"{_tab(TRACKER)}!$A:$A,\"{ACCURACY_ROW}\","
              f"{meta},\">=\"&{a},{meta},\"<\"&EDATE({a},1)")
    values = [_serial(month),
              f"=IFERROR(AVERAGEIFS({_tab(TRACKER)}!$B:$B,{within}),\"\")",
              f"=IFERROR(AVERAGEIFS({_tab(TRACKER)}!$D:$D,{within}),\"\")",
              f"=IF(B{row}=\"\",\"\",IF(B{row}>=C{row},\"Yes\",\"No\"))"]
    rng = _range(tab_id, r0, row, 0, 4)
    return [
        {"insertDimension": {"range": {"sheetId": tab_id, "dimension": "ROWS",
                                       "startIndex": r0, "endIndex": row},
                             "inheritFromBefore": False}},
        {"repeatCell": {"range": rng, "cell": {}, "fields": "userEnteredFormat"}},
        {"updateCells": {"range": rng, "fields": "userEnteredValue",
                         "rows": [{"values": [{"userEnteredValue": _value(v)} for v in values]}]}},
        _fmt(_range(tab_id, r0, row, 0, 1), numberFormat=_number("mmmm yyyy", "DATE"),
             horizontalAlignment="LEFT"),
        _fmt(_range(tab_id, r0, row, 1, 2), numberFormat=_number("0.0%"), horizontalAlignment="CENTER"),
        _fmt(_range(tab_id, r0, row, 2, 3), numberFormat=_number("0%"), horizontalAlignment="CENTER"),
        _fmt(_range(tab_id, r0, row, 3, 4), horizontalAlignment="CENTER"),
        _box(rng, inner=False),
    ]


# --- Rollovers -----------------------------------------------------------------------------

def ensure_week(day=None):
    """Put in the block for day's week (default: this one) at the top of the Tracker tab if
    there isn't one, built from the Goals tab. Returns whether it put one in. Does nothing for
    a week older than the top block (that one would go in the wrong place), so it's safe to
    call any time, as often as wanted."""
    sunday = week_start(day or today())
    with _lock:
        found = blocks(_grid(TRACKER))
        if any(b["sunday"] == sunday for b in found):
            return False
        if found and min(found, key=lambda b: b["header"])["sunday"] > sunday:
            log.warning("tracker: no block for the week of %s, but it's older than the top one",
                        sunday)
            return False
        _batch(block_requests(_tab_ids()[TRACKER], sunday, goals(), 2))  # under the banner row
        log.info("tracker: put in the week of %s", sunday)
        return True


def ensure_month(day=None):
    """Put in day's month (default: this one) if it's missing and newer than what's there: a
    calendar at the top of the calendars, and a row at the top of the Monthly tab. Returns
    whether anything went in. Safe to call any time."""
    month = (day or today()).replace(day=1)
    added = False
    with _lock:
        ids = _tab_ids()
        found = [c["month"] for c in calendars(_grid(TRACKER))]
        if month not in found and (not found or month > max(found)):
            _batch(calendar_requests(ids[TRACKER], month, 2))
            log.info("tracker: put in the calendar for %s", f"{month:%B %Y}")
            added = True
        if MONTHLY in ids:
            months = [_from_serial(r[0]) for r in _grid(MONTHLY)[1:]
                      if r and isinstance(r[0], (int, float))]
            if month not in months and (not months or month > max(months)):
                _batch(month_requests(ids[MONTHLY], month, 2))
                added = True
    return added


def check(state, now):
    """proactive: once a new week has begun (Sunday, from midnight) its block goes in, and once
    a new month has (the 1st) its calendar and Monthly row: looked for once a week and once a
    month (state), and again after a failure, also when Jarvis was off at midnight. Every time,
    the calendar's hover notes are brought up to date, so ticks made by hand show up there."""
    if not config.TRACKER_SHEET_ID:
        return
    week, month = week_start(now.date()).isoformat(), now.date().replace(day=1).isoformat()
    if state.get("tracker_month") != month:
        ensure_month(now.date())
        state["tracker_month"] = month
    if state.get("tracker_week") != week:
        ensure_week(now.date())
        state["tracker_week"] = week
    refresh_notes(now=now)


# --- Ticking -------------------------------------------------------------------------------

def _norm(text):
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text).lower()).split())


def match(asked, names):
    """The goal name asked means, or None: the same words, the only goal the words are part of
    (or that's part of them), or a close spelling."""
    want, normed = _norm(asked), {_norm(n): n for n in names}
    if want in normed:
        return normed[want]
    padded = f" {want} "
    inside = [n for k, n in normed.items() if padded in f" {k} " or f" {k} " in padded]
    if len(inside) == 1:
        return inside[0]
    close = difflib.get_close_matches(want, list(normed), n=2, cutoff=0.75)
    return normed[close[0]] if len(close) == 1 else None


def _day(day):
    if not day:
        return today()
    if isinstance(day, datetime):
        return day.date()
    return day if isinstance(day, date) else date.fromisoformat(str(day).strip())


def _block_for(day):
    """(grid, block) for day's week; this week's block is put in first if it's missing."""
    grid = _grid(TRACKER)
    block = _block(grid, day)
    if block is None and week_start(day) == week_start(today()):
        if ensure_week(day):
            grid = _grid(TRACKER)
            block = _block(grid, day)
    if block is None:
        raise LookupError(f"There's no week block in the tracker for {day:%a %b %d, %Y}.")
    return grid, block


def tick(names, day=None, done=True):
    """Tick (done=False: untick) goals by name for day (date or YYYY-MM-DD; default today, which
    before 4 am is yesterday): that day's box, for daily and weekly goals alike (a weekly
    goal's count is the days ticked). Raises ValueError, listing the goals, if a name matches
    none of them; nothing is changed then. Returns what was done."""
    day = _day(day)
    if day > today():
        raise ValueError("That day hasn't happened yet; goals can only be ticked for today or "
                         "earlier.")
    with _lock:
        grid, block = _block_for(day)
        by_name = {g["name"]: g for g in block["daily"] + block["weekly"]}
        picked, unknown = [], []
        for asked in names:
            name = match(asked, list(by_name))
            (picked.append(by_name[name]) if name else unknown.append(asked))
        if unknown or not picked:
            raise ValueError(
                f"No goal called {', '.join(map(repr, unknown)) or 'that'}. Daily goals: "
                + "; ".join(g["name"] for g in block["daily"]) + ". Weekly goals: "
                + "; ".join(g["name"] for g in block["weekly"]) + ".")
        column = SUN + (day - block["sunday"]).days
        weekly = {g["row"] for g in block["weekly"]}
        cells, said = {}, []
        for g in {g["row"]: g for g in picked}.values():  # two names for one goal: once
            cells[(g["row"], column)] = done
            line = ("ticked " if done else "unticked ") + g["name"]
            if g["row"] in weekly:
                count = sum(done if d == column else _at(grid, g["row"], d) is True
                            for d in range(SUN, SUN + 7))
                line += f" ({count} of {_at(grid, g['row'], TARGET):g} this week)"
            said.append(line)
        _write(TRACKER, cells)
    _notes_later(day)
    return f"{day:%a %b} {day.day}: " + "; ".join(said) + "."


def set_screen_time(day, minutes):
    """Record the owner's phone screen time for a day, for whatever reads it (an extra that
    runs nightly).

    day: a date (or YYYY-MM-DD text) - the day the screen time is for.
    minutes: total screen time that day in minutes (int or float), or None to clear it.

    Writes it in hours in the block's "Phone screen time (h)" row and ticks the screen time
    goal if it's under the limit on the Goals tab (unticks it if not; leaves it alone when
    cleared). Creates this week's block first if it's missing. Blocking (a few Sheets API
    calls): call it from a background thread. Raises LookupError if there's no block for that
    week, RuntimeError if TRACKER_SHEET_ID isn't set, and Google's errors as they come.
    Returns what it did, e.g. "Sat Nov 21: 1.6 h of screen time, under 2 h: ticked".
    """
    day = _day(day)
    with _lock:
        grid, block = _block_for(day)
        column = SUN + (day - block["sunday"]).days
        cells = {}
        if block["screen"]:
            cells[(block["screen"], column)] = "" if minutes is None else round(minutes / 60, 2)
        if minutes is None:
            _write(TRACKER, cells)
            return f"{day:%a %b} {day.day}: screen time cleared."
        limit = goals()["screen_hours"]
        under = minutes < limit * 60
        goal = next((g for g in block["daily"] if g["role"] == "screen"), None)
        if goal:
            cells[(goal["row"], column)] = under
        _write(TRACKER, cells)
    _notes_later(day)
    return (f"{day:%a %b} {day.day}: {minutes / 60:.1f} h of screen time, "
            f"{'under' if under else 'over'} {limit:g} h"
            + (f": {'ticked' if under else 'unticked'}" if goal else " (no screen time goal)"))


def _tick_role(role, day):
    """Tick the daily goal Jarvis ticks by itself for role (bed, wake) on day, if that week's
    block has one."""
    with _lock:
        grid, block = _block_for(day)
        goal = next((g for g in block["daily"] if g["role"] == role), None)
        if goal is None:
            log.info("tracker: no %s goal in the week of %s", role, block["sunday"])
            return
        _write(TRACKER, {(goal["row"], SUN + (day - block["sunday"]).days): True})
        log.info("tracker: ticked %s for %s", goal["name"], day)
    refresh_notes({day.replace(day=1)})  # already in the background


def bed_tick_day(at, bed_by):
    """The day a goodnight at at ticks the bed-by goal for, or None (too late, or not an
    evening)."""
    evening = night_of(at)
    start = datetime.combine(evening, time(EVENING_FROM), TZ)
    return evening if start <= at < bed_deadline(evening, bed_by) else None


def wake_tick_day(alarm, up_by):
    """The day turning off alarm ticks the up-by goal for, or None. It's the time the alarm
    was set for that counts (before a snooze: alarms keep it as "set_for")."""
    at = alarm["at"]
    if alarm.get("set_for"):
        at = datetime.fromisoformat(alarm["set_for"]) if isinstance(alarm["set_for"], str) \
            else alarm["set_for"]
    at = at.astimezone(TZ)
    if MORNING_FROM <= at.hour < MORNING_UNTIL and at.time() < up_by:
        return at.date()
    return None


def _quietly(name, fn):
    """Run fn in a background thread; errors logged, never raised. For the routines, which
    mustn't wait for the sheet or fail because of it."""
    if not config.TRACKER_SHEET_ID:
        return

    def run():
        try:
            fn()
        except Exception:
            log.exception("tracker: %s failed", name)
    threading.Thread(target=run, name=f"tracker-{name}", daemon=True).start()


def goodnight_said(at=None):
    """routines.goodnight: tick the bed-by goal if it's before the bed-by time. In the
    background."""
    at = at or datetime.now(TZ)

    def tick_bed():
        if (day := bed_tick_day(at, goals()["bed_by"])) is not None:
            _tick_role("bed", day)
    _quietly("bedtime", tick_bed)


def alarm_turned_off(alarm):
    """routines.alarm_stopped: tick the up-by goal if the alarm was set for before the up-by
    time. In the background."""
    def tick_wake():
        if (day := wake_tick_day(alarm, goals()["up_by"])) is not None:
            _tick_role("wake", day)
    _quietly("wake", tick_wake)


# --- Status --------------------------------------------------------------------------------

def _pct(v):
    return f"{v * 100:.0f}%" if isinstance(v, (int, float)) else "-"


def status(day=None):
    day = _day(day)
    grid, block = _block_for(day)
    sunday, now_day = block["sunday"], today()
    days = []
    for d in range(7):
        when = sunday + timedelta(days=d)
        score = _at(grid, block["day"], SUN + d) if block["day"] else ""
        entry = {"day": f"{when:%a %b} {when.day}", "score": _pct(score)}
        if block["screen"] and isinstance(screen := _at(grid, block["screen"], SUN + d), (int, float)):
            entry["screen_hours"] = screen
        days.append(entry)
    ticked = lambda g: sum(_at(grid, g["row"], SUN + d) is True for d in range(7))  # noqa: E731
    daily = {g["name"]: f"{ticked(g)} of 7 days" for g in block["daily"]}
    weekly = {g["name"]: f"{ticked(g)} of {_at(grid, g['row'], TARGET):g}"
                         f" ({_pct(_at(grid, g['row'], SCORE))})" for g in block["weekly"]}
    accuracy = _at(grid, block["accuracy"], SUN) if block["accuracy"] else ""
    target = _at(grid, block["accuracy"], SUN + 2) if block["accuracy"] else ""
    out = {"week": title(sunday), "accuracy": _pct(accuracy), "target": _pct(target),
           "on_target": isinstance(accuracy, (int, float)) and isinstance(target, (int, float))
           and accuracy >= target, "days": days, "daily_goals": daily, "weekly_goals": weekly}
    if sunday <= now_day <= sunday + timedelta(days=6):
        column = SUN + (now_day - sunday).days
        out["today"] = f"{now_day:%a %b} {now_day.day}"
        out["not_done_today"] = [g["name"] for g in block["daily"]
                                 if _at(grid, g["row"], column) is not True]
        out["days_so_far"] = (now_day - sunday).days + 1
        out["note"] = ("Daily goals score days done out of 7, so the week's accuracy only "
                       "reaches its final value on Saturday.")
    return out


# --- Tools ---------------------------------------------------------------------------------

@tool("Tick off goals in the owner's habit tracker when they say they did something (\"I went "
      "to the gym and did cardio\", \"took my supplements\"), or untick them to correct a "
      "mistake. Each goal has a box per day, daily goals (supplements, reading...) and weekly "
      "ones (gym, cardio, seeing friends...) alike: a weekly goal's count is the days ticked. "
      "Map what they said to the goal names; if a name doesn't match, the error lists the goals.",
      goals={"type": "array", "items": {"type": "string"},
             "description": "Goal names as in the tracker, e.g. [\"gym\", \"cardio\"]"},
      day={"type": "string", "description": "YYYY-MM-DD, or empty for today (before 4 am "
           "that's still yesterday)"},
      done={"type": "boolean", "description": "true to tick, false to untick"})
def tick_habits(goals, day, done):
    return tick(goals, day or None, done)


@tool("How the owner is doing on their habit tracker for a week: each day's score, each "
      "goal's days done (weekly goals against their target), and the week's accuracy against "
      "the target.",
      day={"type": "string", "description": "Any day in the week, YYYY-MM-DD, or empty for "
           "this week"})
def habit_status(day):
    return status(day or None)


@tool("Record the owner's phone screen time for a day in the habit tracker (in hours), which "
      "ticks the screen time goal if it's under the limit.",
      day={"type": "string", "description": "YYYY-MM-DD, or empty for today"},
      minutes={"type": "number", "description": "Total screen time that day, in minutes"})
def record_screen_time(day, minutes):
    return set_screen_time(day or None, minutes)


# --- One-time setup ------------------------------------------------------------------------

def _rules(tab_id, *specs):
    """Requests replacing the tab's conditional formats with specs: (range, formula, colour,
    bold) for a colour when formula holds, or (range,) for the red, yellow, green scale."""
    meta = _sheets().get(spreadsheetId=config.TRACKER_SHEET_ID,
                         fields="sheets(properties.sheetId,conditionalFormats)").execute()
    n = next((len(s.get("conditionalFormats", [])) for s in meta["sheets"]
              if s["properties"]["sheetId"] == tab_id), 0)
    out = [{"deleteConditionalFormatRule": {"sheetId": tab_id, "index": 0}} for _ in range(n)]
    for i, (rng, *spec) in enumerate(specs):
        if not spec:
            rule = _gradient(rng)
        else:
            formula, colour, bold = spec
            fmt = {"backgroundColor": colour, **({"textFormat": {"bold": True}} if bold else {})}
            rule = {"ranges": [rng], "booleanRule": {
                "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": formula}]},
                "format": fmt}}
        out.append({"addConditionalFormatRule": {"index": i, "rule": rule}})
    return out


def setup():
    """Make the Tracker, Goals and Monthly tabs if they're missing (the first tab becomes
    Tracker if there's none), and lay them out: headings, widths, frozen rows, colour rules.
    Leaves the goals, blocks and calendars alone, so it's safe to run again."""
    ids = _tab_ids()
    requests = []
    if TRACKER not in ids:
        first = next(iter(ids.items()))
        requests.append({"updateSheetProperties": {
            "properties": {"sheetId": first[1], "title": TRACKER, "index": 0}, "fields": "title,index"}})
    for index, name in ((1, GOALS), (2, MONTHLY)):
        if name not in ids:
            requests.append({"addSheet": {"properties": {"title": name, "index": index}}})
    _batch(requests)
    created = {n for n in (TRACKER, GOALS, MONTHLY) if n not in ids}
    ids = _tab_ids()
    t, g, m = ids[TRACKER], ids[GOALS], ids[MONTHLY]

    def widths(tab_id, sizes, start=0):
        return [{"updateDimensionProperties": {
            "range": {"sheetId": tab_id, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
            "properties": {"pixelSize": px}, "fields": "pixelSize"}}
            for i, px in enumerate(sizes, start=start)]

    def frozen(tab_id, rows):
        return {"updateSheetProperties": {"properties": {
            "sheetId": tab_id, "gridProperties": {"frozenRowCount": rows}},
            "fields": "gridProperties.frozenRowCount"}}

    def columns(tab_id, c0, c1):
        return {"sheetId": tab_id, "startRowIndex": 1, "startColumnIndex": c0, "endColumnIndex": c1}

    cal = columns(t, CAL, CAL + 7)
    first_cal = _a1(2, CAL)
    meta = _sheets().get(spreadsheetId=config.TRACKER_SHEET_ID,
                         fields="sheets.properties(sheetId,gridProperties.columnCount)").execute()
    have = next(s["properties"]["gridProperties"]["columnCount"] for s in meta["sheets"]
                if s["properties"]["sheetId"] == t)
    if have < CAL + 7:  # room for the calendars
        _batch([{"appendDimension": {"sheetId": t, "dimension": "COLUMNS",
                                     "length": CAL + 7 - have}}])
    requests = [
        # Tracker: a banner row, the blocks, hidden note columns, then the calendars
        *widths(t, [200] + [78] * 7 + [60, 56, 64]),
        {"updateDimensionProperties": {
            "range": {"sheetId": t, "dimension": "COLUMNS", "startIndex": META, "endIndex": WIDTH},
            "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}},
        *widths(t, [28] + [46] * 7, start=WIDTH),
        frozen(t, 1),
        {"unmergeCells": {"range": _range(t, 0, 1, 0, CAL + 7)}},
        {"updateCells": {"range": _range(t, 0, 1, 0, CAL + 7), "fields": "userEnteredValue",
                         "rows": [{"values": [
                             {"userEnteredValue": {"stringValue": "Habit tracker"}},
                             {"userEnteredValue": {"stringValue":
                                 "This week on top, older weeks below. Goals and the target "
                                 "come from the Goals tab when a week begins."}},
                             *[{}] * (CAL - 2),
                             {"userEnteredValue": {"stringValue": "Day scores, green at"}},
                             *[{}] * 5,
                             {"userEnteredValue": {"formulaValue":
                                 f'=INDEX({_tab(GOALS)}!$H:$H,MATCH("Target accuracy",'
                                 f'{_tab(GOALS)}!$G:$G,0))'}}]}]}},
        {"mergeCells": {"range": _range(t, 0, 1, 1, SCORE + 1), "mergeType": "MERGE_ALL"}},
        {"mergeCells": {"range": _range(t, 0, 1, CAL, CAL + 6), "mergeType": "MERGE_ALL"}},
        _fmt(_range(t, 0, 1, 0, 1), textFormat={"bold": True, "fontSize": 14},
             verticalAlignment="MIDDLE"),
        _fmt(_range(t, 0, 1, 1, CAL + 6), textFormat={"italic": True, "foregroundColor": GREY},
             verticalAlignment="MIDDLE"),
        _fmt(_range(t, 0, 1, CAL, CAL + 6), horizontalAlignment="RIGHT"),
        _fmt(_range(t, 0, 1, CAL + 6, CAL + 7), numberFormat=_number("0%"), verticalAlignment="MIDDLE",
             horizontalAlignment="CENTER", textFormat={"bold": True}),
        {"updateDimensionProperties": {"range": {"sheetId": t, "dimension": "ROWS",
                                                 "startIndex": 0, "endIndex": 1},
                                       "properties": {"pixelSize": 36}, "fields": "pixelSize"}},
        *_rules(t,
                (columns(t, SUN, SUN + 1), f'=AND($A2="{ACCURACY_ROW}",ISNUMBER(B2),B2>=$D2)', GREEN, True),
                (columns(t, SUN, SUN + 1), f'=AND($A2="{ACCURACY_ROW}",ISNUMBER(B2),B2<$D2)', RED, True),
                (columns(t, SUN, SUN + 7), f'=AND(OR($A2="{HEADER}",$A2="{WEEKLY_HEADER}"),'
                                           f'ISNUMBER(B2),B2=TODAY())', TODAY, True),
                (columns(t, SUN, SUN + 7), "=AND(ISLOGICAL(B2),B2)", TICKED, False),
                # calendars: days to come grey, then the days red -> yellow -> green by
                # score (their values), green at the target in AA1
                (cal, f'={first_cal}="{FUTURE}"', PAST, False),
                (cal,)),
        *day_score_rules(t, _grid(TRACKER)),  # each block's own, re-added
        # Goals: three tables side by side
        *widths(g, [220, 140, 24, 180, 100, 24, 230, 90]),
        frozen(g, 1),
        _fmt(_range(g, 0, 1, 0, 8), textFormat={"bold": True}),
        *[_fmt(_range(g, 0, 1, c0, c1), backgroundColor=LIGHT) for c0, c1 in ((0, 2), (3, 5), (6, 8))],
        {"setDataValidation": {"range": _range(g, 1, 200, G_ROLE, G_ROLE + 1), "rule": {
            "condition": {"type": "ONE_OF_LIST",
                          "values": [{"userEnteredValue": v} for v in ROLES.values()]},
            "strict": False, "showCustomUi": True}}},
        _fmt(_range(g, 1, 200, G_ROLE, G_ROLE + 1), textFormat={"foregroundColor": GREY}),
        _fmt(_range(g, 1, 200, G_TARGET, G_TARGET + 1), horizontalAlignment="CENTER"),
        _fmt(_range(g, 1, 2, G_VALUE, G_VALUE + 1), numberFormat=_number("0%")),
        _fmt(_range(g, 2, 4, G_VALUE, G_VALUE + 1), numberFormat=_number("h:mm am/pm", "TIME")),
        _fmt(_range(g, 4, 5, G_VALUE, G_VALUE + 1), numberFormat=_number("0.0")),
        _fmt(_range(g, 1, 5, G_VALUE, G_VALUE + 1), horizontalAlignment="CENTER"),
        _fmt(_range(g, 6, 12, G_SETTING, G_SETTING + 1),
             textFormat={"italic": True, "foregroundColor": GREY}, wrapStrategy="OVERFLOW_CELL"),
        # Monthly
        *widths(m, [150, 90, 80, 70]),
        frozen(m, 1),
        _fmt(_range(m, 0, 1, 0, 4), textFormat={"bold": True}, backgroundColor=LIGHT,
             horizontalAlignment="CENTER"),
        *_rules(m,
                (columns(m, 1, 2), "=AND(ISNUMBER(B2),B2>=C2)", GREEN, False),
                (columns(m, 1, 2), "=AND(ISNUMBER(B2),B2<C2)", RED, False),
                (columns(m, 3, 4), '=D2="Yes"', GREEN, True),
                (columns(m, 3, 4), '=D2="No"', RED, True)),
    ]
    _batch(requests)
    if GOALS in created:
        notes = ["Changes here apply from the next week's block (Sunday at midnight); the "
                 "current week keeps the goals it started with.",
                 "\"Jarvis ticks it from\": goodnight = said before bed-by; morning alarm = an "
                 "alarm set for before up-by, turned off; screen time = under the limit."]
        cells = {(1, G_DAILY): "Daily goals", (1, G_ROLE): "Jarvis ticks it from",
                 (1, G_WEEKLY): "Weekly goals", (1, G_TARGET): "Target / week",
                 (1, G_SETTING): "Setting", (1, G_VALUE): "Value",
                 (7, G_SETTING): notes[0], (8, G_SETTING): notes[1]}
        for n, (label, key) in enumerate(SETTINGS, start=2):
            value = DEFAULTS[key]
            cells[(n, G_SETTING)] = label
            cells[(n, G_VALUE)] = value.strftime("%-I:%M %p") if isinstance(value, time) \
                else f"{value:.0%}" if key == "target" else value
        _write(GOALS, cells)
    if MONTHLY in created:
        _write(MONTHLY, {(1, 0): "Month", (1, 1): "Accuracy", (1, 2): "Target", (1, 3): "Met?"})
    return f"Set up; new tabs: {', '.join(sorted(created)) or 'none'}"


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    what = sys.argv[1] if len(sys.argv) > 1 else "status"
    if what == "setup":
        print(setup())
    elif what == "week":
        print("Put in." if ensure_week() else "This week's block is already there.")
    elif what == "month":
        print("Put in." if ensure_month() else "This month is already there.")
    elif what == "notes":
        print(f"{refresh_notes()} calendar notes changed.")
    else:
        print(json.dumps(status(sys.argv[2] if len(sys.argv) > 2 else None), indent=1))
