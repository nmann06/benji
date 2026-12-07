"""The owner's habit tracker, a Google Sheet (TRACKER_SHEET_ID) with three tabs:

- Goals: the daily goals (with which ones Benji ticks by itself), the weekly goals with a
  target count, and the settings (target accuracy, up-by and bed-by times, phone screen time
  limit). Editing it changes the goals from the next week's block on (weights: see below).
- Tracker: one block per week (Sunday to Saturday), the current week at the top. A block has
  a checkbox per goal per day (daily goals, then weekly goals under their own heading, whose
  count is the days ticked), each day's score (daily goals only, coloured like the calendars
  further on; each block has its own colour rule, which moves with it), the phone screen
  time per day, and the week's accuracy against its target. To the right, a calendar per
  month (this month on top), a cell per day showing its number, coloured by its score from
  red through yellow to green at the target, with the score in the cell's note when hovered
  over (notes are written by Benji: after its own ticks, and by check every minute for
  ticks made by hand). Everything else is a formula, so ticks made in the sheet by hand
  count too. A goal's weight (first column) can be changed by hand in a block, and the next
  weeks keep it: a new block takes each goal's weight from the newest earlier block with a goal
  of that name, and the Goals tab's only for goals new to the blocks.
- Monthly: each month's accuracy (the average of the weeks whose Sunday is in it) against
  the target, also formulas.

Week accuracy = the average over all goals, each weighing the same: a daily goal scores the
days it was done / 7, a weekly goal scores min(r, 1) + max(r - 1, 0) / 2 with r = count /
target (2 of 3 = 66.7%, 4 of 3 = 116.7%), so a week can go over 100%.

Benji ticks goals when the owner says what they did (tick_habits), answers "how am I doing"
(habit_status), and ticks some by itself: the goodnight goal when goodnight is said before the
bed-by time, the wake goal when a morning alarm set before the up-by time is turned off, and
the screen time goal from set_screen_time. The proactive loop (check) puts in a new week's
block once Sunday has begun, and a new month's calendar and Monthly row on the 1st. Weeks go in
only in the block columns and calendars only in theirs, so neither moves the other. Blocks and
calendars are found by their dates, never by where they are, and the calendars look each day's
score up by date.

Set up the tabs once (safe to run again): python -m benji.tools.tracker setup
Then: python -m benji.tools.tracker [status|week|month|notes]
"""

import calendar
import difflib
import json
import logging
import re
import threading
from datetime import date, datetime, time, timedelta

from googleapiclient.discovery import build

from benji import config, google_auth
from benji.tools import tool
from benji.tools.clock import TZ

log = logging.getLogger(__name__)

TRACKER, GOALS, MONTHLY = "Tracker", "Goals", "Monthly"  # tab names
DAY_STARTS = 4  # before 4 am it's still the evening before (a 1 am "I read" counts for yesterday)
EVENING_FROM = 18  # a goodnight from 6 pm on can tick the bed-by goal
MORNING_FROM, MORNING_UNTIL = 4, 12  # a morning alarm goes off in these hours
DEFAULTS = {"target": 0.8, "up_by": time(8, 45), "bed_by": time(0, 30), "screen_hours": 2.0}

# Labels in the name column that mark a block's rows; Benji finds blocks and rows by them
# (a block's title is in its first column, where its merged cell starts).
TITLE, HEADER, WEEKLY_HEADER = "Week of", "Daily goals", "Weekly goals"
DAY_ROW, SCREEN_ROW, ACCURACY_ROW = "Day score", "Phone screen time (h)", "Week accuracy"
# Columns of a block (0-based): each goal's weight, its name, Sun..Sat, then done (a daily
# goal's share of days, a weekly goal's count), a weekly goal's target and score. Then hidden
# ones Benji keeps notes in: which daily goal it ticks by itself, and the week's Sunday on the
# accuracy row (META, for the Monthly formulas); the days' dates on the day score row
# (DATES..+6, for the calendars).
WEIGHT, NAME, SUN, DONE, TARGET, SCORE = 0, 1, 2, 9, 10, 11
COUNT = DONE
META, DATES = 12, 13
WIDTH = DATES + 7  # a block's columns, A to T; new weeks shift only these down
CAL = WIDTH + 1  # the calendars' Sun..Sat columns, V to AB (U is a gap)
CAL_TARGET = (1, CAL + 6)  # AB1: the target the heatmap colours go by (from Goals)
# A goal's weight: 2 counts as normal, 1 as half, 3 as one and a half (weight / 2); blank = 2.
DEFAULT_WEIGHT = 2
# Numbered daily goals ("study lecture 1" ... "study lecture 5") are a series, and a daily goal
# "extra lectures" under them is a row of numbers: lectures done past the last one. Each adds
# half the series' average weight to its day's score (past 100%, like a weekly goal's excess).
SERIES, EXTRA = "series", "extra"  # their marks in the hidden META column
EXTRA_NAME = re.compile(r"extra ([a-z]+?)s?")  # "extra lectures" -> lecture
SERIES_NAME = r"(?:.* )?{word} (\d+)"  # "study lecture 3", for word = lecture
# A daily goal of weight 0 is a bonus: not part of what its day is out of, but ticking it adds
# its bonus (BONUS unless the Goals tab says) to the day's score, as a share of the whole day.
# A block keeps a bonus goal's amount in the goal's (hidden) DATES cell. Weekly goals of
# weight 0 just count for nothing: no bonus there.
BONUS = 0.05
# The Goals tab's columns: weight + daily goal + who ticks it + bonus; weight + weekly goal +
# target; setting + value.
G_DW, G_DAILY, G_ROLE, G_BONUS = 0, 1, 2, 3
G_WW, G_WEEKLY, G_TARGET, G_SETTING, G_VALUE = 5, 6, 7, 9, 10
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


def weight(value):
    """A goal's weight from its cell: any number from 0 up; blank (or anything else) is 2."""
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
    return value if ok else DEFAULT_WEIGHT


def bonus(goal_weight, value):
    """A daily goal's bonus: for one of weight 0, its Bonus cell (5% or 0.05 alike), or BONUS
    if that's blank; 0 for any other goal."""
    if goal_weight != 0:
        return 0
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
    return (value / 100 if value > 1 else value) if ok else BONUS


def parse_goals(grid):
    """The Goals tab -> {"daily": [(name, role, weight, bonus)], "weekly": [(name, target,
    weight)], and the settings}. Blank rows are skipped, so goals can be added anywhere in a
    column."""
    goals = {"daily": [], "weekly": [], **DEFAULTS}
    for n in range(2, len(grid) + 1):
        if name := str(_at(grid, n, G_DAILY)).strip():
            w = weight(_at(grid, n, G_DW))
            goals["daily"].append((name, _role(_at(grid, n, G_ROLE)), w,
                                   bonus(w, _at(grid, n, G_BONUS))))
        target = _at(grid, n, G_TARGET)
        if (name := str(_at(grid, n, G_WEEKLY)).strip()) and isinstance(target, (int, float)) \
                and target > 0:
            goals["weekly"].append((name, target, weight(_at(grid, n, G_WW))))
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
    (its row), "daily" ([{"name", "row", "role", "weight", "bonus"}]) and "weekly" ([{"name", "row",
    "weight"}]), "extra" (the extra lectures row: {"name", "row", "word"}, or None), and the
    "day", "screen" and "accuracy" rows (None if missing). Rows are 1-based."""
    found = []
    for n in range(1, len(grid) + 1):
        if _at(grid, n, NAME) != HEADER or not isinstance(_at(grid, n, SUN), (int, float)):
            continue
        block = {"sunday": _from_serial(_at(grid, n, SUN)), "header": n, "daily": [],
                 "weekly": [], "extra": None, "day": None, "screen": None, "accuracy": None}
        section = "daily"
        for m in range(n + 1, len(grid) + 1):
            label = str(_at(grid, m, NAME)).strip()
            if label == HEADER or str(_at(grid, m, 0)).startswith(TITLE):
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
            elif label and section == "daily" and _at(grid, m, META) == EXTRA:
                block["extra"] = {"name": label, "row": m,
                                  "word": EXTRA_NAME.fullmatch(_norm(label)).group(1)}
            elif label and section == "daily":
                extra = _at(grid, m, DATES)
                block["daily"].append({"name": label, "row": m, "role": str(_at(grid, m, META)),
                                       "weight": weight(_at(grid, m, WEIGHT)),
                                       "bonus": extra if isinstance(extra, (int, float))
                                       and not isinstance(extra, bool) else 0})
            elif label and section == "weekly":
                block["weekly"].append({"name": label, "row": m,
                                        "weight": weight(_at(grid, m, WEIGHT))})
        found.append(block)
    return found


def _block(grid, day):
    sunday = week_start(day)
    return next((b for b in blocks(grid) if b["sunday"] == sunday), None)


def _weights(top, last):
    """The weights of rows top..last as an array for SUMPRODUCT: a blank (or non-number) is 2,
    and the extra row (numbers, not a goal) 0."""
    rows, marks = (f"${_col(c)}${top}:${_col(c)}${last}" for c in (WEIGHT, META))
    return f'IF({marks}="{EXTRA}",0,IF(ISNUMBER({rows}),{rows},{DEFAULT_WEIGHT}))'


def _roles(daily):
    """What goes in each daily goal's hidden META cell: its role (bed, wake, screen), or
    series / extra for numbered goals and the extra row that follows them."""
    names = [_norm(goal[0]) for goal in daily]
    out = []
    for (name, role, *_), normed in zip(daily, names):
        extra = EXTRA_NAME.fullmatch(normed)
        if extra and any(re.fullmatch(SERIES_NAME.format(word=extra.group(1)), n) for n in names):
            out.append(EXTRA)
        elif role:
            out.append(role)
        else:
            words = {e.group(1) for n in names if (e := EXTRA_NAME.fullmatch(n))}
            out.append(SERIES if any(re.fullmatch(SERIES_NAME.format(word=w), normed)
                                     for w in words) else "")
    return out


def _bonuses(top, last):
    """Bonus goals' amounts (their hidden DATES cells) as an array, 0 for the other rows."""
    cells = f"${_col(DATES)}${top}:${_col(DATES)}${last}"
    return f"IF(ISNUMBER({cells}),{cells},0)"


def _per_extra(top, last):
    """What one extra lecture is worth: half the series' average weight."""
    w, marks = (f"${_col(c)}${top}:${_col(c)}${last}" for c in (WEIGHT, META))
    return (f'SUMPRODUCT(--({marks}="{SERIES}"),IF(ISNUMBER({w}),{w},{DEFAULT_WEIGHT}))'
            f'/COUNTIF({marks},"{SERIES}")/2')


def day_scores(first, top, last, extra, w_top, w_last):
    """The day score formulas, Sun..Sat, of a block whose title is on row first, daily goals
    on rows top..last (extra: the extra lectures row, or None) and weekly ones on rows
    w_top..w_last (w_last None: none). Out of the daily goals' weights; on top of the daily
    goals ticked come the extra lectures, ticked bonus goals (their share of the whole day)
    and ticked weekly goals (their weight each), so a day with everything done passes 100%.
    Blank until the day comes."""
    weights, bonuses = _weights(top, last), _bonuses(top, last)
    out = []
    for d in range(7):
        column = f"{_a1(top, SUN + d)}:{_a1(last, SUN + d)}"
        when = f"{_col(SUN + d)}${first + 1}"  # the day's date in the heading
        on_top = f"+N({_a1(extra, SUN + d)})*{_per_extra(top, last)}" if extra else ""
        on_top += f"+SUMPRODUCT({bonuses},--({column}=TRUE))*SUMPRODUCT({weights})"
        if w_last is not None:
            ticks = f"{_a1(w_top, SUN + d)}:{_a1(w_last, SUN + d)}"
            on_top += f"+SUMPRODUCT({_weights(w_top, w_last)},--({ticks}=TRUE))"
        out.append(f'=IF({when}>TODAY(),"",IFERROR((SUMPRODUCT({weights},--({column}=TRUE))'
                   f'{on_top})/SUMPRODUCT({weights}),""))')
    return out


def block_values(sunday, goals, first):
    """The cells of a new block whose title is on row first: a list of rows of values
    (formulas as text, checkboxes as False), WIDTH wide.

    Day score: see day_scores (ticks on top of the daily goals count, past 100%). Week
    accuracy = the weighted average of every goal's score: a daily goal's days done / 7, a
    weekly goal's min(r, 1) + max(r - 1, 0) / 2, plus the week's extra lectures' credit (each
    half the series' average weight, / 7 like a day of a daily goal) and each bonus goal's
    bonus x the daily goals' total weight x its days done / 7."""
    daily, weekly = goals["daily"], goals["weekly"]
    top = first + 2  # the first daily goal's row
    last = top + max(len(daily), 1) - 1
    w_top = last + 2  # the first weekly goal's, under their heading
    w_last = w_top + len(weekly) - 1
    dates = [_serial(sunday + timedelta(days=d)) for d in range(7)]
    blank = lambda: [""] * WIDTH  # noqa: E731
    rows = [blank(), blank()]
    rows[0][0] = title(sunday)  # where the merged title cell starts
    rows[1][WEIGHT:DONE + 1] = ["Weight", HEADER, *dates, "Done"]
    roles = _roles(daily)
    extra = next((top + i for i, r in enumerate(roles) if r == EXTRA), None)
    for i in range(max(len(daily), 1)):
        row, n = blank(), top + i
        if i < len(daily) and roles[i] == EXTRA:  # a number a day; its count this week
            row[NAME], row[DONE] = daily[i][0], f"=SUM({_a1(n, SUN)}:{_a1(n, SUN + 6)})"
        elif i < len(daily):
            name, _, w, extra_share = daily[i]
            row[WEIGHT:DONE + 1] = [w, name, *[False] * 7,
                                    f"=COUNTIF({_a1(n, SUN)}:{_a1(n, SUN + 6)},TRUE)/7"]
            if extra_share:
                row[DATES] = extra_share  # a bonus goal's amount
        if i < len(daily):
            row[META] = roles[i]
        rows.append(row)
    rows.append(blank())
    rows[-1][WEIGHT:SCORE + 1] = ["Weight", WEEKLY_HEADER, *dates, "Count", "Target", "Score"]
    for i, (name, target, w) in enumerate(weekly):
        row, n = blank(), w_top + i
        count, goal = _a1(n, COUNT), _a1(n, TARGET)
        row[WEIGHT:SCORE + 1] = [w, name, *[False] * 7,
                                 f"=COUNTIF({_a1(n, SUN)}:{_a1(n, SUN + 6)},TRUE)", target,
                                 f"=IF({goal}>0,MIN({count}/{goal},1)+MAX({count}/{goal}-1,0)/2,\"\")"]
        rows.append(row)
    day, screen, accuracy = blank(), blank(), blank()
    day[NAME] = DAY_ROW
    weights, bonuses = _weights(top, last), _bonuses(top, last)
    lectures = lambda count: f"+N({count})*{_per_extra(top, last)}"  # noqa: E731
    day[SUN:SUN + 7] = day_scores(first, top, last, extra, w_top, w_last if weekly else None)
    day[DATES:DATES + 7] = dates
    screen[NAME] = SCREEN_ROW
    done = f"{_a1(top, DONE)}:{_a1(last, DONE)}"
    sums, totals = [f"SUMPRODUCT({weights},{done})"], [f"SUMPRODUCT({weights})"]
    if extra:
        sums.append(lectures(_a1(extra, DONE))[1:] + "/7")
    sums.append(f"SUMPRODUCT({bonuses},{done})*SUMPRODUCT({weights})")  # days ticked / 7 each
    if weekly:
        w_weights, scores = _weights(w_top, w_last), f"{_a1(w_top, SCORE)}:{_a1(w_last, SCORE)}"
        sums.append(f"SUMPRODUCT({w_weights},{scores})")
        totals.append(f"SUMPRODUCT({w_weights})")
    accuracy[NAME:SUN + 3] = [ACCURACY_ROW,
                              f"=IFERROR(({'+'.join(sums)})/({'+'.join(totals)}),\"\")",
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
    and green from the target (AB1) up; text (an empty score) stays as it is."""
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
    extras = [r0 + i for i, row in enumerate(values) if row[META] == EXTRA]
    rng = lambda a, b, c0=0, c1=DONE + 1: _range(tab_id, a, b, c0, c1)  # noqa: E731
    centre = {"horizontalAlignment": "CENTER"}
    whole = lambda r: (f"=OR(ISBLANK({_a1(r + 1, SUN)}),AND(ISNUMBER({_a1(r + 1, SUN)}),"  # noqa: E731
                       f"{_a1(r + 1, SUN)}>=0,INT({_a1(r + 1, SUN)})={_a1(r + 1, SUN)}))")
    extra_rows = [request for r in extras for request in (  # numbers, not checkboxes
        {"setDataValidation": {"range": rng(r, r + 1, SUN, SUN + 7), "rule": {
            "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": whole(r)}]},
            "inputMessage": "Lectures done past the last one that day (blank = 0)",
            "strict": True}}},
        {"setDataValidation": {"range": rng(r, r + 1, WEIGHT, WEIGHT + 1)}},
        _fmt(rng(r, r + 1, SUN, DONE + 1), numberFormat=_number("0"),
             textFormat={"italic": True}))]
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
        # checkboxes (not on the extra row: setting them would write FALSE in its cells)
        *[{"setDataValidation": {"range": rng(a, b, SUN, SUN + 7),
                                 "rule": {"condition": {"type": "BOOLEAN"}}}}
          for a, b in zip([daily0] + [r + 1 for r in extras], extras + [daily1]) if a < b],
        {"setDataValidation": {"range": rng(weekly0, weekly1, SUN, SUN + 7),
                               "rule": {"condition": {"type": "BOOLEAN"}}}},
        # weights: narrow, centred, any number from 0 up
        *[_fmt(rng(a, b, WEIGHT, WEIGHT + 1), horizontalAlignment="CENTER",
               textFormat={"fontSize": 9, "foregroundColor": GREY})
          for a, b in ((daily0, daily1), (weekly0, weekly1))],
        *[{"setDataValidation": {"range": rng(a, b, WEIGHT, WEIGHT + 1), "rule": {
            "condition": {"type": "NUMBER_GREATER_THAN_EQ", "values": [{"userEnteredValue": "0"}]},
            "inputMessage": "Weight: 2 = normal, 1 = half, 3 = one and a half; blank = 2",
            "strict": True}}} for a, b in ((daily0, daily1), (weekly0, weekly1))],
        *extra_rows,
        # day score (daily goals only), screen time, accuracy
        _fmt(rng(day0, day0 + 1), textFormat={"bold": True}, numberFormat=_number("0%"), **centre),
        _fmt(rng(day0 + 1, day0 + 2), numberFormat=_number("0.0"), **centre,
             textFormat={"italic": True, "foregroundColor": GREY}),
        *[_fmt(rng(r, r + 1, NAME, NAME + 1), horizontalAlignment="LEFT") for r in (day0, day0 + 1)],
        _fmt(rng(day0 + 2, day0 + 3, NAME, NAME + 1), textFormat={"bold": True, "fontSize": 11}),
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
        # the day scores' heatmap (ensure_week then puts every block's back: tracker_rules)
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
    """The hover note for a calendar day: "Sun Nov 15: 82% (7 of 15 goals, +gym, +5% bonus)",
    the day's weighted score (as its day score row works it out: daily goals, with weekly ones
    ticked that day and bonuses on top), or "" when no block has the day."""
    if block is None or not block["daily"]:
        return ""
    column = SUN + (day - block["sunday"]).days
    ticked = [g for g in block["daily"] if _at(grid, g["row"], column) is True]
    total = sum(g["weight"] for g in block["daily"])
    extra = sum(g.get("bonus", 0) for g in ticked)  # bonus goals: on top, not counted in
    weekly = [g for g in block["weekly"] if g["weight"] and _at(grid, g["row"], column) is True]
    score = (sum(g["weight"] for g in ticked + weekly) + extra_credit(block, grid, column)) \
        / total + extra if total else 0
    goals = [g for g in block["daily"] if not g.get("bonus")]
    done = sum(1 for g in ticked if not g.get("bonus"))
    return (f"{day:%a %b} {day.day}: {score:.0%} ({done} of {len(goals)} goals"
            + "".join(f", +{g['name']}" for g in weekly)
            + (f", +{extra:.0%} bonus" if extra else "") + ")")


def extras(block, grid, column):
    """The extra lectures written in for a day (the block's extra row), 0 if none."""
    value = _at(grid, block["extra"]["row"], column) if block.get("extra") else ""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def extra_credit(block, grid, column):
    """What a day's extra lectures add to its day score's numerator: half the series' average
    weight each, as the day score formula has it."""
    series = [g["weight"] for g in block["daily"] if g["role"] == SERIES]
    return extras(block, grid, column) * sum(series) / len(series) / 2 if series else 0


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
    column = lambda c: f"{_tab(TRACKER)}!${_col(c)}:${_col(c)}"  # noqa: E731
    r0, a, meta = row - 1, f"$A{row}", column(META)
    within = (f"{column(NAME)},\"{ACCURACY_ROW}\","
              f"{meta},\">=\"&{a},{meta},\"<\"&EDATE({a},1)")
    values = [_serial(month),
              f"=IFERROR(AVERAGEIFS({column(SUN)},{within}),\"\")",  # the week accuracies
              f"=IFERROR(AVERAGEIFS({column(SUN + 2)},{within}),\"\")",  # and their targets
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

def carry_weights(goals, grid, sunday):
    """goals (from the Goals tab) with each goal's weight taken from the newest week block
    before sunday that has a goal of that name (same section, names compared by their words),
    so a weight changed by hand in a block stays for the weeks after it. A goal that's in no
    earlier block (new or renamed), or whose weight cell there is blank or not a number, keeps
    the Goals tab's weight. A goal that ends up weighing 0 is a bonus (the earlier block's
    amount, else the Goals tab's, else BONUS); any other has none."""
    earlier = sorted((b for b in blocks(grid) if b["sunday"] < sunday),
                     key=lambda b: b["sunday"], reverse=True)

    def found(section, name):
        for block in earlier:
            for goal in block[section]:
                if _norm(goal["name"]) == _norm(name):
                    cell = _at(grid, goal["row"], WEIGHT)
                    ok = isinstance(cell, (int, float)) and not isinstance(cell, bool) and cell >= 0
                    return (cell, goal.get("bonus", 0)) if ok else None
        return None

    daily = []
    for name, role, w, share in goals["daily"]:
        w, kept = found("daily", name) or (w, share)
        daily.append((name, role, w, (kept or share or BONUS) if w == 0 else 0))
    weekly = [(name, target, (found("weekly", name) or (w,))[0])
              for name, target, w in goals["weekly"]]
    return {**goals, "daily": daily, "weekly": weekly}


def ensure_week(day=None):
    """Put in the block for day's week (default: this one) at the top of the Tracker tab if
    there isn't one, built from the Goals tab, except that each goal's weight comes from the
    newest earlier block that has the goal (carry_weights). Returns whether it put one in.
    Does nothing for a week older than the top block (that one would go in the wrong place),
    so it's safe to call any time, as often as wanted."""
    sunday = week_start(day or today())
    with _lock:
        found = blocks(_grid(TRACKER))
        if any(b["sunday"] == sunday for b in found):
            return False
        if found and min(found, key=lambda b: b["header"])["sunday"] > sunday:
            log.warning("tracker: no block for the week of %s, but it's older than the top one",
                        sunday)
            return False
        tab_id = _tab_ids()[TRACKER]
        weighed = carry_weights(goals(), _grid(TRACKER), sunday)
        _batch(block_requests(tab_id, sunday, weighed, 2))  # under the banner row
        _batch(tracker_rules(tab_id, _grid(TRACKER)))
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
            _batch(tracker_rules(ids[TRACKER], _grid(TRACKER)))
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
    month (state), and again after a failure, also when Benji was off at midnight. Every time,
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


_COUNTS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
           "seven": 7, "eight": 8, "nine": 9, "ten": 10}
_HOW_MANY = re.compile(r"(?:.* )?(\d+|" + "|".join(_COUNTS) + r") (?:more |extra )?([a-z]+?)s?")


def _how_many(asked, block):
    """For "2 lectures" (or "studied two more lectures"): (2, the series' goals in order), when
    the block has a numbered series of that word; else None."""
    m = _HOW_MANY.fullmatch(_norm(asked))
    if not m:
        return None
    series = []
    for g in block["daily"] + block["weekly"]:
        if number := re.fullmatch(SERIES_NAME.format(word=m.group(2)), _norm(g["name"])):
            series.append((int(number.group(1)), g))
    n = int(m.group(1)) if m.group(1).isdigit() else _COUNTS[m.group(1)]
    return (n, [g for _, g in sorted(series, key=lambda x: x[0])]) if series else None


def _series_pick(n, rows, grid, column, done, taken=()):
    """The first n of a series not yet ticked that day (done), or the last n ticked (not),
    leaving out rows already taken."""
    if done:
        return [g for g in rows if _at(grid, g["row"], column) is not True and g["row"] not in taken][:n]
    return [g for g in rows if _at(grid, g["row"], column) is True and g["row"] not in taken][::-1][:n]


def tick(names, day=None, done=True):
    """Tick (done=False: untick) goals by name for day (date or YYYY-MM-DD; default today, which
    before 4 am is yesterday): that day's box, for daily and weekly goals alike (a weekly
    goal's count is the days ticked). A count of a series ("2 lectures") ticks that many of
    its goals not yet ticked that day, in order, and any more go in its extra row; unticking
    takes them off the extra row first, then the last ticked. Raises ValueError, listing the
    goals, if a name matches none of them; nothing is changed then. Returns what was done."""
    day = _day(day)
    if day > today():
        raise ValueError("That day hasn't happened yet; goals can only be ticked for today or "
                         "earlier.")
    with _lock:
        grid, block = _block_for(day)
        by_name = {g["name"]: g for g in block["daily"] + block["weekly"]}
        column = SUN + (day - block["sunday"]).days
        picked, unknown, counted = [], [], []
        for asked in names:
            if (many := _how_many(asked, block)) is not None:
                counted.append(many)
            elif name := match(asked, list(by_name)):
                picked.append(by_name[name])
            else:
                unknown.append(asked)
        if unknown or not (picked or counted):
            raise ValueError(
                f"No goal called {', '.join(map(repr, unknown)) or 'that'}. Daily goals: "
                + "; ".join(g["name"] for g in block["daily"]) + ". Weekly goals: "
                + "; ".join(g["name"] for g in block["weekly"]) + ".")
        weekly = {g["row"] for g in block["weekly"]}
        cells, said = {}, []
        have = extras(block, grid, column)
        extra, short = have, 0
        for n, rows in counted:
            if not done:  # off the extra row first
                off = min(n, extra) if block["extra"] else 0
                extra, n = extra - off, n - off
            take = _series_pick(n, rows, grid, column, done, [g["row"] for g in picked])
            picked += take
            if done and block["extra"]:  # past the last one: extras
                extra += n - len(take)
            else:
                short += n - len(take)
        for g in {g["row"]: g for g in picked}.values():  # two names for one goal: once
            cells[(g["row"], column)] = done
            line = ("ticked " if done else "unticked ") + g["name"]
            if g["row"] in weekly:
                count = sum(done if d == column else _at(grid, g["row"], d) is True
                            for d in range(SUN, SUN + 7))
                line += f" ({count} of {_at(grid, g['row'], TARGET):g} this week)"
            said.append(line)
        if extra != have:
            cells[(block["extra"]["row"], column)] = extra or ""
            said.append(f"{block['extra']['name']} now {extra:g}")
        if short:
            said.append(f"{short} more than there were to {'tick' if done else 'untick'}")
        _write(TRACKER, cells)
    _notes_later(day)
    return f"{day:%a %b} {day.day}: " + "; ".join(said) + "."


# "I washed my face", "made my bed and took my supplements": ticked without Claude (local_reply),
# answered just CHECKED. Only plain reports of today: anything else ("I didn't...", "yesterday",
# a count of lectures, a goal it can't tell for sure) goes to Claude as usual.
CHECKED = "Checked."
_REPORT_START = re.compile(r"(?:(?:hey|ok|okay|so|um|uh|well|benji|jarvis|sir) )*"
                           r"i (?:ve |have )?(?:(?:just|already|finally|also) )*(.+)")
_PARTS = re.compile(r" (?:and(?: also| then| i (?:ve |have )?(?:just |also )?)?|also|then|plus) ")
_NOT_TODAY = {"yesterday", "tomorrow", "last", "ago", "monday", "tuesday", "wednesday", "thursday",
              "friday", "saturday", "sunday", "week", "didn", "didnt", "not", "never", "will",
              "should", "need", "want", "going", "gonna", "forgot", "can", "cant", "t"}
_FILL = {"my", "the", "a", "an", "some", "to", "at", "for", "of", "sir", "benji", "today",
         "already", "just", "now", "this", "morning", "evening", "tonight"}
_PAST = {"made": "make", "took": "take", "went": "go", "did": "do", "wore": "wear", "put": "put",
         "drank": "drink", "had": "have", "read": "read", "ate": "eat", "saw": "see", "met": "meet",
         "ran": "run", "brushed": "brush", "flossed": "floss", "done": "do", "taken": "take",
         "worn": "wear", "seen": "see", "gone": "go"}
_NAMES_FOR = 600  # seconds the goal names are kept between reads of the sheet
_names = {"at": 0.0, "day": None, "names": []}


def _goal_names():
    """This week's goal names, read again every _NAMES_FOR seconds."""
    import time as clock
    day = today()
    if _names["day"] != day or clock.monotonic() - _names["at"] > _NAMES_FOR:
        _, block = _block_for(day)
        _names.update(at=clock.monotonic(), day=day,
                      names=[g["name"] for g in block["daily"] + block["weekly"]])
    return _names["names"]


def _verb_forms(word):
    """What a past-tense verb's goal name may start with: "washed" -> wash, washe."""
    if word in _PAST:
        return [_PAST[word]]
    if word.endswith("ied"):
        return [word[:-3] + "y"]
    if word.endswith("ed"):
        return [word[:-2], word[:-1]] + ([word[:-3]] if word[-3:-2] == word[-4:-3] else [])
    return []


def _pieces(text):
    """Words and numbers apart: "20min" -> 20, min; "2L" -> 2, l."""
    return re.findall(r"\d+|[a-z]+", text.lower())


def _like(word, words):
    """Whether word is one of words, a close spelling of one ("mmy"), or one longer
    ("minutes" for min)."""
    return any(word == w or (len(w) >= 3 and not w.isdigit() and word.startswith(w))
               or (not word.isdigit() and difflib.SequenceMatcher(None, word, w).ratio() >= 0.8)
               for w in words)


def _fit(said, goal):
    """How well what was said (verb forms, the other words) names goal: 0 unless every word
    said is in it, else the share of its words said. Under 0.6 doesn't count, so "I read the
    email" isn't "no outstanding emails"."""
    forms, words = said
    names = [w for w in _pieces(goal) if w not in _FILL]
    if not names or not all(_like(w, names) for w in words):
        return 0
    return sum(any(_like(w, [n]) for w in words + forms) for n in names) / len(names)


def reported_goals(text):
    """The goals a plain "I did X (and Y)" report of today means, or None if it isn't one or a
    part of it doesn't name exactly one goal."""
    m = _REPORT_START.fullmatch(_norm(text))
    if not m:
        return None
    parts = [p for p in _PARTS.split(m.group(1)) if p]
    if not parts or any(_NOT_TODAY & set(p.split()) for p in parts):
        return None
    names, found = None, []
    for part in parts:
        verb, *rest = part.split()
        forms = _verb_forms(verb)
        words = [w for w in _pieces(" ".join(rest)) if not _like(w, _FILL)]
        if not forms or not words and not rest:
            return None
        if names is None:
            names = _goal_names()
        counted = _HOW_MANY.fullmatch(part)  # "studied 2 lectures": a count, for Claude
        if counted and any(re.fullmatch(SERIES_NAME.format(word=counted.group(2)), _norm(g))
                           for g in names):
            return None
        fits = {g: _fit((forms, words), g) for g in names}
        best = max(fits.values(), default=0)
        picks = [g for g, f in fits.items() if f == best]
        if best < 0.6 or len(picks) != 1:
            return None
        found.append(picks[0])
    return found


def local_reply(text):
    """CHECKED after ticking the goals a plain report names, or None to leave it to Claude."""
    try:
        goals = reported_goals(text)
        if not goals:
            return None
        log.info("habit report %r: ticking %s", text, goals)
        tick(goals)
    except Exception:
        log.exception("couldn't tick %r without Claude", text)
        return None
    return CHECKED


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
    """Tick the daily goal Benji ticks by itself for role (bed, wake) on day, if that week's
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
        if extra := extras(block, grid, SUN + d):
            entry["extra_lectures"] = extra
        days.append(entry)
    ticked = lambda g: sum(_at(grid, g["row"], SUN + d) is True for d in range(7))  # noqa: E731
    weighed = lambda g: (f", bonus +{g['bonus']:.0%} a day" if g.get("bonus")  # noqa: E731
                         else "" if g["weight"] == DEFAULT_WEIGHT else f", weight {g['weight']:g}")
    daily = {g["name"]: f"{ticked(g)} of 7 days{weighed(g)}" for g in block["daily"]}
    weekly = {g["name"]: f"{ticked(g)} of {_at(grid, g['row'], TARGET):g}"
                         f" ({_pct(_at(grid, g['row'], SCORE))}){weighed(g)}" for g in block["weekly"]}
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
                       "reaches its final value on Saturday. Weights: 2 = normal, 1 = half, "
                       "3 = one and a half; extra lectures and bonus goals (weight 0, e.g. "
                       "+5% a day) can take a day past 100%.")
    return out


# --- Tools ---------------------------------------------------------------------------------

@tool("Tick off goals in the owner's habit tracker when they say they did something (\"I went "
      "to the gym and did cardio\", \"took my supplements\"), or untick them to correct a "
      "mistake. Each goal has a box per day, daily goals (supplements, reading...) and weekly "
      "ones (gym, cardio, seeing friends...) alike: a weekly goal's count is the days ticked. "
      "Map what they said to the goal names; if a name doesn't match, the error lists the goals. "
      "Numbered goals (study lecture 1 ... study lecture 5): \"lecture 3\" is that one; for "
      "\"I studied 2 lectures\" pass \"2 lectures\", which ticks the next 2 not yet ticked that "
      "day, and past the last one counts the rest as extra lectures (\"7 lectures\" = all 5 + 2 "
      "extra; \"2 more lectures\" after all 5 = 2 more extra). With done false it takes that "
      "many off: extra first, then the last ticked. Counts add to what's there. Bonus goals "
      "(e.g. stretching: they add a few % to the day) are ticked like any other. After ticking, "
      "reply with just \"Checked.\"",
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


def _columns(tab_id, c0, c1):
    """Columns c0..c1 from row 2 down, for a colour rule."""
    return {"sheetId": tab_id, "startRowIndex": 1, "startColumnIndex": c0, "endColumnIndex": c1}


def tracker_rules(t, grid):
    """Requests replacing the Tracker tab's colour rules: the column-wide ones (accuracy
    against target, today's date, ticked boxes, the calendars) and each block's day score
    heatmap. Put back whole after every week or month that goes in: an insert shifts a rule's
    formula and its range differently, which would leave them a row apart."""
    cal, first_cal = _columns(t, CAL, CAL + 7), _a1(2, CAL)
    # the rules' cells, relative to row 2: the label, a day or score, the target beside it
    label, cell, beside = f"${_col(NAME)}2", _a1(2, SUN), f"${_col(SUN + 2)}2"
    return [
        *_rules(t,
                (_columns(t, SUN, SUN + 1), f'=AND({label}="{ACCURACY_ROW}",ISNUMBER({cell}),'
                                            f'{cell}>={beside})', GREEN, True),
                (_columns(t, SUN, SUN + 1), f'=AND({label}="{ACCURACY_ROW}",ISNUMBER({cell}),'
                                            f'{cell}<{beside})', RED, True),
                (_columns(t, SUN, SUN + 7), f'=AND(OR({label}="{HEADER}",{label}="{WEEKLY_HEADER}"),'
                                            f'ISNUMBER({cell}),{cell}=TODAY())', TODAY, True),
                (_columns(t, SUN, SUN + 7), f"=AND(ISLOGICAL({cell}),{cell})", TICKED, False),
                # calendars: days to come grey, then the days red -> yellow -> green by
                # score (their values), green at the target in AB1
                (cal, f'={first_cal}="{FUTURE}"', PAST, False),
                (cal,)),
        *day_score_rules(t, grid),  # each block's own
    ]


BONUS_NOTE = ("Bonus: a daily goal of weight 0 isn't part of what the day is out of; ticking it "
              "adds its bonus (blank = 5%) to the day's score. Weekly goals of weight 0 just "
              "don't count.")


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

    def hidden(tab_id, c0, c1, hide):
        return {"updateDimensionProperties": {
            "range": {"sheetId": tab_id, "dimension": "COLUMNS", "startIndex": c0, "endIndex": c1},
            "properties": {"hiddenByUser": hide}, "fields": "hiddenByUser"}}

    meta = _sheets().get(spreadsheetId=config.TRACKER_SHEET_ID,
                         fields="sheets.properties(sheetId,gridProperties.columnCount)").execute()
    have = next(s["properties"]["gridProperties"]["columnCount"] for s in meta["sheets"]
                if s["properties"]["sheetId"] == t)
    if have < CAL + 7:  # room for the calendars
        _batch([{"appendDimension": {"sheetId": t, "dimension": "COLUMNS",
                                     "length": CAL + 7 - have}}])
    requests = [
        # Tracker: a banner row, the blocks, hidden note columns, then the calendars
        *widths(t, [46, 200] + [78] * 7 + [60, 56, 64]),
        hidden(t, 0, META, False),
        hidden(t, META, WIDTH, True),
        hidden(t, WIDTH, CAL + 7, False),
        *widths(t, [28] + [46] * 7, start=WIDTH),
        frozen(t, 1),
        {"unmergeCells": {"range": _range(t, 0, 1, 0, CAL + 7)}},
        {"updateCells": {"range": _range(t, 0, 1, 0, CAL + 7), "fields": "userEnteredValue",
                         "rows": [{"values": [
                             {"userEnteredValue": {"stringValue": "Habit tracker"}}, {},
                             {"userEnteredValue": {"stringValue":
                                 "This week on top, older weeks below. Goals, weights and the "
                                 "target come from the Goals tab when a week begins."}},
                             *[{}] * (CAL - 3),
                             {"userEnteredValue": {"stringValue": "Day scores, green at"}},
                             *[{}] * 5,
                             {"userEnteredValue": {"formulaValue":
                                 f'=INDEX({_tab(GOALS)}!${_col(G_VALUE)}:${_col(G_VALUE)},'
                                 f'MATCH("Target accuracy",{_tab(GOALS)}!${_col(G_SETTING)}:'
                                 f'${_col(G_SETTING)},0))'}}]}]}},
        {"mergeCells": {"range": _range(t, 0, 1, 0, SUN), "mergeType": "MERGE_ALL"}},
        {"mergeCells": {"range": _range(t, 0, 1, SUN, SCORE + 1), "mergeType": "MERGE_ALL"}},
        {"mergeCells": {"range": _range(t, 0, 1, CAL, CAL + 6), "mergeType": "MERGE_ALL"}},
        _fmt(_range(t, 0, 1, 0, SUN), textFormat={"bold": True, "fontSize": 14},
             verticalAlignment="MIDDLE"),
        _fmt(_range(t, 0, 1, SUN, CAL + 6), textFormat={"italic": True, "foregroundColor": GREY},
             verticalAlignment="MIDDLE"),
        _fmt(_range(t, 0, 1, CAL, CAL + 6), horizontalAlignment="RIGHT"),
        _fmt(_range(t, 0, 1, CAL + 6, CAL + 7), numberFormat=_number("0%"), verticalAlignment="MIDDLE",
             horizontalAlignment="CENTER", textFormat={"bold": True}),
        {"updateDimensionProperties": {"range": {"sheetId": t, "dimension": "ROWS",
                                                 "startIndex": 0, "endIndex": 1},
                                       "properties": {"pixelSize": 36}, "fields": "pixelSize"}},
        *tracker_rules(t, _grid(TRACKER)),
        # Goals: three tables side by side
        *widths(g, [52, 220, 140, 60, 24, 52, 180, 100, 24, 230, 90]),
        frozen(g, 1),
        _fmt(_range(g, 0, 1, 0, G_VALUE + 1), textFormat={"bold": True}),
        *[_fmt(_range(g, 0, 1, c0, c1), backgroundColor=LIGHT)
          for c0, c1 in ((G_DW, G_BONUS + 1), (G_WW, G_TARGET + 1), (G_SETTING, G_VALUE + 1))],
        _fmt(_range(g, 0, 200, G_BONUS, G_BONUS + 1), horizontalAlignment="CENTER"),
        _fmt(_range(g, 1, 200, G_BONUS, G_BONUS + 1), numberFormat=_number("0%")),
        {"setDataValidation": {"range": _range(g, 1, 200, G_BONUS, G_BONUS + 1), "rule": {
            "condition": {"type": "NUMBER_GREATER_THAN_EQ", "values": [{"userEnteredValue": "0"}]},
            "inputMessage": "For a goal of weight 0: what ticking it adds to its day (blank = 5%)",
            "strict": True}}},
        *[_fmt(_range(g, 0, 200, c, c + 1), horizontalAlignment="CENTER") for c in (G_DW, G_WW)],
        *[{"setDataValidation": {"range": _range(g, 1, 200, c, c + 1), "rule": {
            "condition": {"type": "NUMBER_GREATER_THAN_EQ", "values": [{"userEnteredValue": "0"}]},
            "inputMessage": "Weight: 2 = normal, 1 = half, 3 = one and a half; blank = 2",
            "strict": True}}} for c in (G_DW, G_WW)],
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
                (_columns(m, 1, 2), "=AND(ISNUMBER(B2),B2>=C2)", GREEN, False),
                (_columns(m, 1, 2), "=AND(ISNUMBER(B2),B2<C2)", RED, False),
                (_columns(m, 3, 4), '=D2="Yes"', GREEN, True),
                (_columns(m, 3, 4), '=D2="No"', RED, True)),
    ]
    _batch(requests)
    if GOALS in created:
        notes = ["Changes here apply from the next week's block (Sunday at midnight); the "
                 "current week keeps the goals it started with.",
                 "\"Benji ticks it from\": goodnight = said before bed-by; morning alarm = an "
                 "alarm set for before up-by, turned off; screen time = under the limit.",
                 "Weight: how much a goal counts in the day score and week accuracy; 2 = normal, "
                 "1 = half, 3 = one and a half, blank = 2. Only for goals new to the weekly blocks: "
                 "a weight changed in a week's block carries on to the next weeks.",
                 BONUS_NOTE]
        cells = {(1, G_DW): "Weight", (1, G_DAILY): "Daily goals", (1, G_ROLE): "Benji ticks it from",
                 (1, G_BONUS): "Bonus", (10, G_SETTING): notes[3],
                 (1, G_WW): "Weight", (1, G_WEEKLY): "Weekly goals", (1, G_TARGET): "Target / week",
                 (1, G_SETTING): "Setting", (1, G_VALUE): "Value",
                 (7, G_SETTING): notes[0], (8, G_SETTING): notes[1], (9, G_SETTING): notes[2]}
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
