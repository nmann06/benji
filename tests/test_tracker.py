"""The habit tracker: scores, the goodnight and alarm ticks, matching goal names, and the
weekly and monthly rollovers and ticks against a fake sheet (values only: formulas aren't
worked out).

Usage: python -m unittest tests.test_tracker (touches no real sheet)
"""

import json
import tempfile
import threading
import unittest
from datetime import date, datetime, time
from pathlib import Path
from unittest import mock

from jarvis import alarms, routines
from jarvis.tools import tracker
from jarvis.tools.clock import TZ

GOALS = {"daily": [("study 4.5 lectures", ""), ("take supplements", ""), ("read 10 min", ""),
                   ("10 min chinese", ""), ("bed before 12:30", "bed"), ("up before 8:45", "wake"),
                   ("<2 hrs phone screen time", "screen"), ("make bed", "")],
         "weekly": [("gym", 3), ("see friends", 2), ("cardio", 2)],
         "target": 0.8, "up_by": time(8, 45), "bed_by": time(0, 30), "screen_hours": 2.0}


def at(day, h, m=0):
    return datetime(day.year, day.month, day.day, h, m, tzinfo=TZ)


class FakeSheet:
    """The Tracker and Monthly tabs as lists of rows; batchUpdate's row and range inserts and
    cell writes are applied, formats ignored."""

    def __init__(self, goals=GOALS):
        self.tabs = {tracker.TRACKER: [["Habit tracker"]], tracker.MONTHLY: [["Month"]]}
        self.goals, self.reads = goals, 0
        self.ids = {name: i for i, name in enumerate(self.tabs)}
        self.notes = {}  # the Tracker tab's: (row, col) -> text

    def grid(self, tab):
        self.reads += 1
        return [list(r) for r in self.tabs[tab]]

    def write(self, tab, cells):
        rows = self.tabs[tab]
        for (r, c), v in cells.items():
            while len(rows) < r:
                rows.append([])
            row = rows[r - 1]
            row.extend([""] * (c + 1 - len(row)))
            row[c] = v

    def batch(self, requests):
        names = {i: name for name, i in self.ids.items()}
        for req in requests:
            if "insertDimension" in req:
                rng = req["insertDimension"]["range"]
                rows = self.tabs[names[rng["sheetId"]]]
                rows[rng["startIndex"]:rng["startIndex"]] = \
                    [[] for _ in range(rng["endIndex"] - rng["startIndex"])]
            elif "insertRange" in req:  # only these columns move down
                rng = req["insertRange"]["range"]
                rows = self.tabs[names[rng["sheetId"]]]
                s, e, c0, c1 = (rng["startRowIndex"], rng["endRowIndex"],
                                rng["startColumnIndex"], rng["endColumnIndex"])
                width = max([c1] + [len(r) for r in rows])
                rows.extend([] for _ in range(e - s))
                for r in rows:
                    r.extend([""] * (width - len(r)))
                for i in range(len(rows) - 1, e - 1, -1):
                    rows[i][c0:c1] = rows[i - (e - s)][c0:c1]
                for i in range(s, e):
                    rows[i][c0:c1] = [""] * (c1 - c0)
                self.notes = {(r + (e - s) if r > s and c0 <= c < c1 else r, c): v
                              for (r, c), v in self.notes.items()}
            elif req.get("updateCells", {}).get("fields") == "note":
                rng = req["updateCells"]["range"]
                key = (rng["startRowIndex"] + 1, rng["startColumnIndex"])
                note = req["updateCells"]["rows"][0]["values"][0].get("note")
                if note:
                    self.notes[key] = note
                else:
                    self.notes.pop(key, None)
            elif req.get("updateCells", {}).get("fields") == "userEnteredValue":
                rng = req["updateCells"]["range"]
                cells = {}
                for i, row in enumerate(req["updateCells"]["rows"]):
                    for j, cell in enumerate(row["values"]):
                        if cell:
                            (v,) = cell["userEnteredValue"].values()
                            cells[(rng["startRowIndex"] + i + 1, rng["startColumnIndex"] + j)] = v
                self.write(names[rng["sheetId"]], cells)

    def __enter__(self):
        self.patches = [mock.patch.object(tracker, "_grid", self.grid),
                        mock.patch.object(tracker, "_write", self.write),
                        mock.patch.object(tracker, "_batch", self.batch),
                        mock.patch.object(tracker, "_tab_ids", lambda: dict(self.ids)),
                        mock.patch.object(tracker, "goals", lambda: self.goals),
                        mock.patch.object(tracker, "today", lambda now=None: self.today),
                        mock.patch.object(tracker, "_notes", self.read_notes),
                        # at once, not in the background (it would outlive the patches)
                        mock.patch.object(tracker, "_notes_later", lambda *days: tracker.refresh_notes(
                            {d.replace(day=1) for d in days}))]
        self.today = date(2026, 11, 15)
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()

    def read_notes(self, tab, row0, row1, col0, col1):
        return {k: v for k, v in self.notes.items()
                if row0 <= k[0] <= row1 and col0 <= k[1] < col1}

    def note(self, day):
        """The note on day's cell in its month's calendar."""
        cal = next(c for c in tracker.calendars(self.tabs[tracker.TRACKER])
                   if c["month"] == day.replace(day=1))
        return self.notes.get(tracker._calendar_cells(cal)[day])

    def block(self, sunday):
        return next(b for b in tracker.blocks(self.tabs[tracker.TRACKER]) if b["sunday"] == sunday)

    def cell(self, row, col):
        return tracker._at(self.tabs[tracker.TRACKER], row, col)

    def goal(self, sunday, name):
        b = self.block(sunday)
        return next(g for g in b["daily"] + b["weekly"] if g["name"] == name)

    def columns(self, c0, c1):
        """The Tracker tab's cells in columns c0..c1, trailing blank rows left off."""
        rows = [[tracker._at(self.tabs[tracker.TRACKER], n, c) for c in range(c0, c1)]
                for n in range(1, len(self.tabs[tracker.TRACKER]) + 1)]
        while rows and not any(rows[-1]):
            rows.pop()
        return rows


NOV15, NOV22 = date(2026, 11, 15), date(2026, 11, 22)


class Scores(unittest.TestCase):
    def test_weekly_partial_and_over(self):
        self.assertAlmostEqual(tracker.weekly_score(2, 3), 2 / 3)
        self.assertAlmostEqual(tracker.weekly_score(4, 3), 1 + 1 / 6)  # 116.7%
        self.assertEqual(tracker.weekly_score(3, 3), 1)
        self.assertEqual(tracker.weekly_score(0, 2), 0)

    def test_weeks_run_sunday_to_saturday(self):
        self.assertEqual(tracker.week_start(date(2026, 11, 15)), NOV15)  # a Sunday
        self.assertEqual(tracker.week_start(date(2026, 11, 21)), NOV15)  # Saturday
        self.assertEqual(tracker.week_start(date(2026, 11, 22)), NOV22)

    def test_titles(self):
        self.assertEqual(tracker.title(NOV15), "Week of Sun Nov 15 – Sat Nov 21, 2026")
        self.assertEqual(tracker.title(date(2026, 12, 27)),
                         "Week of Sun Dec 27, 2026 – Sat Jan 2, 2027")

    def test_before_4am_is_yesterday(self):
        self.assertEqual(tracker.today(at(NOV22, 1, 30)), date(2026, 11, 21))
        self.assertEqual(tracker.today(at(NOV22, 4)), NOV22)

    def test_block_layout_and_formulas(self):
        rows = tracker.block_values(NOV15, GOALS, 2)
        labels = [r[0] for r in rows]
        # title, heading, 8 daily goals (rows 4-11), weekly heading (12), 3 weekly (13-15)
        self.assertEqual(labels[:3], [tracker.title(NOV15), "Daily goals", "study 4.5 lectures"])
        self.assertEqual(labels[9:15], ["make bed", "Weekly goals", "gym", "see friends",
                                        "cardio", "Day score"])
        self.assertEqual(labels[15:], ["Phone screen time (h)", "Week accuracy", ""])
        self.assertEqual(rows[2][tracker.DONE], "=COUNTIF(B4:H4,TRUE)/7")
        gym = rows[11]
        self.assertEqual(gym[1:8], [False] * 7)  # weekly goals get a box per day too
        self.assertEqual(gym[tracker.COUNT:tracker.SCORE + 1],
                         ["=COUNTIF(B13:H13,TRUE)", 3, '=IF(J13>0,MIN(I13/J13,1)+MAX(I13/J13-1,0)/2,"")'])
        day = rows[14]
        self.assertEqual(day[1], '=IFERROR(COUNTIF(B4:B11,TRUE)/COUNTA($A$4:$A$11),"")')  # daily only
        self.assertEqual(day[tracker.DATES], tracker._serial(NOV15))  # for the calendars
        accuracy = rows[16]
        self.assertEqual(accuracy[1], '=IFERROR((SUM(I4:I11)+SUM(K13:K15))'
                                      '/(COUNT(I4:I11)+COUNT(K13:K15)),"")')
        self.assertEqual(accuracy[tracker.META], tracker._serial(NOV15))
        self.assertTrue(all(len(r) == tracker.WIDTH for r in rows))

    def test_day_score_heatmap(self):
        """The block's day score row gets its own colour scale, green at the target in AA1."""
        rules = [r["addConditionalFormatRule"]["rule"]
                 for r in tracker.block_requests(7, NOV15, GOALS, 2) if "addConditionalFormatRule" in r]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["ranges"], [{"sheetId": 7, "startRowIndex": 15, "endRowIndex": 16,
                                               "startColumnIndex": 1, "endColumnIndex": 8}])  # B16:H16
        scale = rules[0]["gradientRule"]
        self.assertEqual([scale[p]["value"] for p in ("minpoint", "midpoint", "maxpoint")],
                         ["0", "=$AA$1/2", "=$AA$1"])
        self.assertEqual(rules[0]["gradientRule"], tracker._gradient({})["gradientRule"])

    def test_setup_re_adds_every_blocks_rule(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            tracker.ensure_week(NOV22)
            rules = tracker.day_score_rules(3, sheet.tabs[tracker.TRACKER])
        rows = [r["addConditionalFormatRule"]["rule"]["ranges"][0]["startRowIndex"] + 1 for r in rules]
        self.assertEqual(rows, [sheet.block(NOV22)["day"], sheet.block(NOV15)["day"]])

    def test_accuracy_example(self):
        """What the formulas come to: 8 daily goals and 3 weekly ones, equal weight."""
        daily = [7, 7, 0, 3, 5, 7, 7, 6]  # days done
        weekly = [(4, 3), (1, 2), (2, 2)]  # (count, target)
        accuracy = (sum(d / 7 for d in daily) + sum(tracker.weekly_score(c, t) for c, t in weekly)) / 11
        self.assertAlmostEqual(accuracy, (42 / 7 + 7 / 6 + 0.5 + 1) / 11)


class AutoTicks(unittest.TestCase):
    SAT = date(2026, 11, 21)

    def test_goodnight_before_bed_by(self):
        self.assertEqual(tracker.bed_tick_day(at(self.SAT, 23), time(0, 30)), self.SAT)
        # 00:15 Sunday counts for Saturday, the evening's day
        self.assertEqual(tracker.bed_tick_day(at(NOV22, 0, 15), time(0, 30)), self.SAT)

    def test_goodnight_too_late_or_not_evening(self):
        self.assertIsNone(tracker.bed_tick_day(at(NOV22, 0, 30), time(0, 30)))
        self.assertIsNone(tracker.bed_tick_day(at(NOV22, 2), time(0, 30)))
        self.assertIsNone(tracker.bed_tick_day(at(self.SAT, 15), time(0, 30)))  # a nap

    def test_bed_by_before_midnight(self):
        self.assertEqual(tracker.bed_tick_day(at(self.SAT, 22, 59), time(23)), self.SAT)
        self.assertIsNone(tracker.bed_tick_day(at(self.SAT, 23, 30), time(23)))

    def test_alarm_set_before_up_by(self):
        up_by = time(8, 45)
        self.assertEqual(tracker.wake_tick_day({"at": at(NOV22, 8, 30)}, up_by), NOV22)
        self.assertIsNone(tracker.wake_tick_day({"at": at(NOV22, 8, 45)}, up_by))
        self.assertIsNone(tracker.wake_tick_day({"at": at(NOV22, 9, 15)}, up_by))
        self.assertIsNone(tracker.wake_tick_day({"at": at(NOV22, 2)}, up_by))  # not morning

    def test_snoozed_alarm_goes_by_first_time(self):
        alarm = {"at": at(NOV22, 8, 49), "set_for": at(NOV22, 8, 40).isoformat()}
        self.assertEqual(tracker.wake_tick_day(alarm, time(8, 45)), NOV22)

    def test_snooze_keeps_set_for(self):
        path = Path(tempfile.mkdtemp()) / "alarms.json"
        first = {"id": 1, "at": at(NOV22, 8, 30), "sound": "classic"}
        with mock.patch.object(alarms, "PATH", path), \
                mock.patch.object(alarms, "_ringing", {"alarm": first, "stop": threading.Event()}):
            again = alarms.snooze()
            self.assertEqual(again["set_for"], "2026-11-22T08:30:00-05:00")
            with mock.patch.object(alarms, "_ringing", {"alarm": again, "stop": threading.Event()}):
                self.assertEqual(alarms.snooze()["set_for"], "2026-11-22T08:30:00-05:00")
        self.assertEqual(json.loads(path.read_text())["alarms"][1]["set_for"],
                         "2026-11-22T08:30:00-05:00")

    def test_routines_never_wait_or_fail(self):
        """The sheet failing is logged in the background; goodnight and the alarm go on."""
        started = []
        real = threading.Thread

        def thread(*a, **kw):
            t = real(*a, **kw)
            started.append(t)
            return t
        with mock.patch.object(tracker.config, "TRACKER_SHEET_ID", "x"), \
                mock.patch.object(tracker, "goals", side_effect=RuntimeError("no sheet")), \
                mock.patch.object(tracker.threading, "Thread", thread), \
                mock.patch.object(tracker.log, "exception") as logged, \
                mock.patch("jarvis.tools.kasa.switch_all", lambda state: "Lights off, sir."), \
                mock.patch.object(alarms, "alarms", lambda: []), \
                mock.patch.object(routines, "_first_event_note", lambda now, channel: ""):
            self.assertTrue(routines.goodnight("voice").startswith("Goodnight, sir."))
            routines.alarm_stopped({"id": 1, "at": at(NOV22, 8)})
            routines.pending.clear()
            for t in started:
                t.join(5)
        self.assertEqual(len(started), 2)
        self.assertEqual(logged.call_count, 2)

    def test_no_sheet_no_thread(self):
        with mock.patch.object(tracker.config, "TRACKER_SHEET_ID", ""), \
                mock.patch.object(tracker.threading, "Thread") as thread:
            tracker.goodnight_said()
        thread.assert_not_called()


class Goals(unittest.TestCase):
    def test_parse_goals_tab(self):
        grid = [["Daily goals", "Jarvis ticks it from", "", "Weekly goals", "Target / week", "",
                 "Setting", "Value"],
                ["read 10 min", "", "", "gym", 3, "", "Target accuracy", 0.75],
                ["", "", "", "cardio", 2, "", "Up by", 0.375],  # 9:00 AM
                ["bed before 12:30", "goodnight", "", "", "", "", "Bed by", "1:00 AM"],
                ["up before 8:45", "morning alarm", "", "nap", "", "", "Phone screen time limit "
                 "(hours)", 3],
                ["screen", "screen time"]]
        goals = tracker.parse_goals(grid)
        self.assertEqual(goals["daily"], [("read 10 min", ""), ("bed before 12:30", "bed"),
                                          ("up before 8:45", "wake"), ("screen", "screen")])
        self.assertEqual(goals["weekly"], [("gym", 3), ("cardio", 2)])  # no target: left out
        self.assertEqual((goals["target"], goals["up_by"], goals["bed_by"], goals["screen_hours"]),
                         (0.75, time(9), time(1), 3.0))

    def test_times(self):
        self.assertEqual(tracker._time("8:45 AM", None), time(8, 45))
        self.assertEqual(tracker._time("12:30 am", None), time(0, 30))
        self.assertEqual(tracker._time("0:30", None), time(0, 30))
        self.assertEqual(tracker._time(0.0208333333, None), time(0, 30))

    def test_matching_names(self):
        names = [g for g, _ in GOALS["daily"]] + [g for g, _ in GOALS["weekly"]]
        self.assertEqual(tracker.match("Gym", names), "gym")
        self.assertEqual(tracker.match("chinese", names), "10 min chinese")
        self.assertEqual(tracker.match("supplements", names), "take supplements")
        self.assertEqual(tracker.match("suplements", names), "take supplements")
        self.assertIsNone(tracker.match("bed", names))  # bed before 12:30, or make bed
        self.assertIsNone(tracker.match("swimming", names))


class Rollover(unittest.TestCase):
    def test_puts_a_week_in_once(self):
        with FakeSheet() as sheet:
            self.assertTrue(tracker.ensure_week(NOV15))
            self.assertFalse(tracker.ensure_week(date(2026, 11, 18)))
            self.assertEqual(len(tracker.blocks(sheet.tabs[tracker.TRACKER])), 1)
            self.assertEqual(sheet.tabs[tracker.TRACKER][1][0], tracker.title(NOV15))

    def test_new_week_goes_on_top(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            tracker.ensure_week(NOV22)
            found = tracker.blocks(sheet.tabs[tracker.TRACKER])
            self.assertEqual([b["sunday"] for b in found], [NOV22, NOV15])
            self.assertEqual(found[0]["header"], 3)  # banner, title, header
            self.assertEqual([g["name"] for g in found[1]["weekly"]], ["gym", "see friends", "cardio"])
            self.assertFalse(tracker.ensure_week(date(2026, 11, 8)))  # older: never on top

    def test_goals_tab_changes_only_the_next_week(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            sheet.goals = dict(GOALS, weekly=[("gym", 4), ("cook performative dinner", 1)],
                               target=0.9)
            tracker.ensure_week(NOV22)
            self.assertEqual([g["name"] for g in sheet.block(NOV15)["weekly"]],
                             ["gym", "see friends", "cardio"])
            new = sheet.block(NOV22)
            self.assertEqual([g["name"] for g in new["weekly"]], ["gym", "cook performative dinner"])
            self.assertEqual(sheet.cell(new["weekly"][0]["row"], tracker.TARGET), 4)
            self.assertEqual(sheet.cell(new["accuracy"], tracker.SUN + 2), 0.9)

    def test_check_survives_being_off_at_midnight(self):
        with FakeSheet() as sheet:
            state = {}
            with mock.patch.object(tracker.config, "TRACKER_SHEET_ID", ""):
                tracker.check(state, at(NOV15, 12))  # no sheet set: nothing
            self.assertEqual(state, {})
            with mock.patch.object(tracker.config, "TRACKER_SHEET_ID", "x"):
                tracker.check(state, at(NOV15, 12))
                # Off from Saturday night; back Sunday at 9 am
                tracker.check(state, at(NOV22, 9))
                self.assertEqual((state["tracker_week"], state["tracker_month"]),
                                 ("2026-11-22", "2026-11-01"))
                reads = sheet.reads
                with mock.patch.object(tracker, "ensure_week") as week, \
                        mock.patch.object(tracker, "ensure_month") as month:
                    tracker.check(state, at(NOV22, 9, 10))
                week.assert_not_called()  # done this week and month
                month.assert_not_called()
                self.assertEqual(sheet.reads, reads + 1)  # just the calendar notes' look
                # Tuesday Dec 1: the month, and the week of Nov 29 (missed: off all Sunday)
                tracker.check(state, at(date(2026, 12, 1), 0, 5))
                self.assertEqual(state["tracker_month"], "2026-12-01")
            self.assertEqual([b["sunday"] for b in tracker.blocks(sheet.tabs[tracker.TRACKER])],
                             [date(2026, 11, 29), NOV22, NOV15])
            self.assertEqual([c["month"] for c in tracker.calendars(sheet.tabs[tracker.TRACKER])],
                             [date(2026, 12, 1), date(2026, 11, 1)])


class Calendars(unittest.TestCase):
    def test_month_layout(self):
        rows = tracker.calendar_values(date(2026, 11, 1))  # Nov 1 2026 is a Sunday
        self.assertEqual(rows[0][0], "November 2026")
        self.assertEqual(rows[1], ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"])
        self.assertEqual(len(rows), 2 + 5 + 1)  # a row per week, then a blank row
        self.assertEqual(rows[4][0], '=IF(DATE(2026,11,15)>TODAY(),"–",IF(COUNTIF($M:$S,'
                                     'DATE(2026,11,15))=0,"n/a",SUMIFS($B:$H,$M:$S,DATE(2026,11,15))))')
        self.assertEqual(rows[6][2:], [""] * 5)  # days outside the month: blank
        self.assertEqual(len(tracker.calendar_values(date(2026, 2, 1))), 2 + 4 + 1)
        self.assertEqual(len(tracker.calendar_values(date(2026, 5, 1))), 2 + 6 + 1)

    def test_day_number_format(self):
        """The cell's value is the score (for the colours); it shows the day number only."""
        self.assertEqual(tracker.day_format(date(2026, 11, 15)),
                         {"type": "NUMBER", "pattern": '"15";"15";"15";"15"'})
        requests = tracker.calendar_requests(0, date(2026, 11, 1), 2)
        formats = next(r["updateCells"] for r in requests if "updateCells" in r
                       and r["updateCells"]["fields"] == "userEnteredFormat.numberFormat")
        week3 = formats["rows"][2]["values"]
        self.assertEqual(week3[0]["userEnteredFormat"]["numberFormat"]["pattern"],
                         '"15";"15";"15";"15"')
        self.assertEqual(formats["rows"][4]["values"][2:], [{}] * 5)  # Dec 1-5: nothing

    def test_calendar_cells(self):
        cells = tracker._calendar_cells({"month": date(2026, 11, 1), "row": 2})
        self.assertEqual(cells[date(2026, 11, 1)], (4, tracker.CAL))
        self.assertEqual(cells[date(2026, 11, 15)], (6, tracker.CAL))
        self.assertEqual(cells[date(2026, 11, 30)], (8, tracker.CAL + 1))
        self.assertEqual(len(cells), 30)

    def test_newest_month_on_top_once(self):
        with FakeSheet() as sheet:
            self.assertTrue(tracker.ensure_month(NOV15))
            self.assertFalse(tracker.ensure_month(date(2026, 11, 30)))
            self.assertTrue(tracker.ensure_month(date(2026, 12, 1)))
            self.assertFalse(tracker.ensure_month(date(2026, 10, 1)))  # older: never on top
            found = tracker.calendars(sheet.tabs[tracker.TRACKER])
            self.assertEqual([(c["month"], c["row"]) for c in found],
                             [(date(2026, 12, 1), 2), (date(2026, 11, 1), 10)])
            months = [tracker._from_serial(r[0]) for r in sheet.tabs[tracker.MONTHLY][1:]]
            self.assertEqual(months, [date(2026, 12, 1), date(2026, 11, 1)])

    def test_weeks_and_months_dont_move_each_other(self):
        with FakeSheet() as sheet:
            tracker.ensure_month(NOV15)
            tracker.ensure_week(NOV15)
            calendar = sheet.columns(tracker.CAL, tracker.CAL + 7)
            for sunday in (NOV22, date(2026, 11, 29)):  # Nov 29 - Dec 5 spans two months
                tracker.ensure_week(sunday)
                self.assertEqual(sheet.columns(tracker.CAL, tracker.CAL + 7), calendar)
            weeks = sheet.columns(0, tracker.WIDTH)
            tracker.ensure_month(date(2026, 12, 1))
            self.assertEqual(sheet.columns(0, tracker.WIDTH), weeks)
            november = sheet.columns(tracker.CAL, tracker.CAL + 7)[9:]
            self.assertEqual(november, calendar[1:])  # pushed down whole, under December


class Notes(unittest.TestCase):
    def test_day_note(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            grid, block = sheet.tabs[tracker.TRACKER], sheet.block(NOV15)
            self.assertEqual(tracker.day_note(NOV15, block, grid), "Sun Nov 15: 0% (0/8)")
            self.assertEqual(tracker.day_note(NOV15, None, grid), "")

    def test_ticks_update_notes(self):
        with FakeSheet() as sheet:
            tracker.ensure_month(NOV15)
            tracker.ensure_week(NOV15)
            tracker.tick(["supplements", "read", "gym"])  # gym is weekly: not in the day score
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 25% (2/8)")
            tracker.tick(["read"], done=False)
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 12% (1/8)")
            tracker.set_screen_time(NOV15, 60)
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 25% (2/8)")
            tracker._tick_role("bed", NOV15)
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 38% (3/8)")

    def test_only_changes_written_and_none_ahead(self):
        with FakeSheet() as sheet:
            tracker.ensure_month(NOV15)
            tracker.ensure_week(NOV15)
            self.assertEqual(tracker.refresh_notes(), 1)  # Nov 15 only: Nov 1-14 have no block
            self.assertEqual(tracker.refresh_notes(), 0)
            sheet.write(tracker.TRACKER, {(sheet.goal(NOV15, "make bed")["row"], tracker.SUN): True})
            self.assertEqual(tracker.refresh_notes(), 1)  # a tick by hand
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 12% (1/8)")
            self.assertIsNone(sheet.note(date(2026, 11, 16)))
            self.assertIsNone(sheet.note(date(2026, 11, 14)))
            sheet.today = date(2026, 11, 17)
            self.assertEqual(tracker.refresh_notes(), 2)
            self.assertEqual(sheet.note(date(2026, 11, 17)), "Tue Nov 17: 0% (0/8)")

    def test_last_month_in_the_first_week(self):
        with FakeSheet() as sheet:
            tracker.ensure_month(date(2026, 11, 29))
            tracker.ensure_week(date(2026, 11, 29))
            sheet.today = date(2026, 12, 2)
            tracker.ensure_month(date(2026, 12, 1))
            sheet.write(tracker.TRACKER, {(sheet.goal(date(2026, 11, 29), "make bed")["row"],
                                           tracker.SUN + 1): True})  # Mon Nov 30, by hand
            tracker.refresh_notes()
            self.assertEqual(sheet.note(date(2026, 11, 30)), "Mon Nov 30: 12% (1/8)")
            self.assertEqual(sheet.note(date(2026, 12, 2)), "Wed Dec 2: 0% (0/8)")
            self.assertIsNone(sheet.note(date(2026, 12, 3)))

    def test_notes_move_with_their_calendar(self):
        with FakeSheet() as sheet:
            tracker.ensure_month(NOV15)
            tracker.ensure_week(NOV15)
            tracker.tick(["supplements"])
            sheet.today = date(2026, 12, 1)
            tracker.ensure_month(date(2026, 12, 1))  # November moves down under December
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 12% (1/8)")
            self.assertEqual(sheet.note(date(2026, 11, 16)), None)
            self.assertEqual(tracker.refresh_notes(), 6)  # Nov 16-21 are past now; Dec 1 has no block


class Ticking(unittest.TestCase):
    def test_daily_and_weekly(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            reply = tracker.tick(["gym", "cardio", "supplements"])
            self.assertEqual(reply, "Sun Nov 15: ticked gym (1 of 3 this week); ticked cardio "
                                    "(1 of 2 this week); ticked take supplements.")
            self.assertIs(sheet.cell(sheet.goal(NOV15, "take supplements")["row"], tracker.SUN), True)
            self.assertIs(sheet.cell(sheet.goal(NOV15, "gym")["row"], tracker.SUN), True)

    def test_weekly_counts_days(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            tracker.tick(["gym"])
            self.assertIn("gym (1 of 3 this week)", tracker.tick(["gym"]))  # same day: still 1
            sheet.today = date(2026, 11, 17)
            self.assertIn("gym (2 of 3 this week)", tracker.tick(["gym"]))
            self.assertIn("unticked gym (1 of 3 this week)", tracker.tick(["gym"], "2026-11-15", False))
            row = sheet.goal(NOV15, "gym")["row"]
            self.assertEqual([sheet.cell(row, tracker.SUN + d) for d in range(3)], [False, False, True])

    def test_untick(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            tracker.tick(["read 10 min"])
            self.assertIn("unticked read 10 min", tracker.tick(["read"], done=False))
            self.assertIs(sheet.cell(sheet.goal(NOV15, "read 10 min")["row"], tracker.SUN), False)

    def test_unknown_name_changes_nothing(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            with self.assertRaises(ValueError) as e:
                tracker.tick(["gym", "swimming"])
            self.assertIn("'swimming'", str(e.exception))
            self.assertIn("Weekly goals: gym; see friends; cardio.", str(e.exception))
            self.assertIs(sheet.cell(sheet.goal(NOV15, "gym")["row"], tracker.SUN), False)

    def test_not_ahead(self):
        with FakeSheet():
            tracker.ensure_week(NOV15)
            with self.assertRaises(ValueError):
                tracker.tick(["gym"], date(2026, 11, 16))

    def test_last_week_after_rollover(self):
        with FakeSheet() as sheet:
            tracker.ensure_month(NOV15)
            tracker.ensure_week(NOV15)
            sheet.today = NOV22
            tracker.ensure_week(NOV22)
            self.assertIn("Sat Nov 21", tracker.tick(["take supplements", "cardio"], "2026-11-21"))
            for name in ("take supplements", "cardio"):
                self.assertIs(sheet.cell(sheet.goal(NOV15, name)["row"], tracker.SUN + 6), True)
                self.assertIs(sheet.cell(sheet.goal(NOV22, name)["row"], tracker.SUN), False)

    def test_missing_week_put_in_first(self):
        """A tick on Sunday before the proactive check got to it."""
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            sheet.today = NOV22
            tracker.tick(["gym"])
            self.assertIs(sheet.cell(sheet.goal(NOV22, "gym")["row"], tracker.SUN), True)

    def test_no_block_for_an_old_week(self):
        with FakeSheet():
            tracker.ensure_week(NOV15)
            with self.assertRaises(LookupError):
                tracker.tick(["gym"], "2026-11-08")

    def test_auto_tick(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            tracker._tick_role("bed", date(2026, 11, 20))
            self.assertIs(sheet.cell(sheet.goal(NOV15, "bed before 12:30")["row"],
                                     tracker.SUN + 5), True)


class ScreenTime(unittest.TestCase):
    def test_under_and_over(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            b, row = sheet.block(NOV15), sheet.goal(NOV15, "<2 hrs phone screen time")["row"]
            self.assertEqual(tracker.set_screen_time(NOV15, 95),
                             "Sun Nov 15: 1.6 h of screen time, under 2 h: ticked")
            self.assertEqual(sheet.cell(b["screen"], tracker.SUN), 1.58)
            self.assertIs(sheet.cell(row, tracker.SUN), True)
            self.assertIn("over 2 h: unticked", tracker.set_screen_time("2026-11-15", 120))
            self.assertIs(sheet.cell(row, tracker.SUN), False)
            tracker.set_screen_time(NOV15, None)
            self.assertEqual(sheet.cell(b["screen"], tracker.SUN), "")
            self.assertIs(sheet.cell(row, tracker.SUN), False)


if __name__ == "__main__":
    unittest.main()
