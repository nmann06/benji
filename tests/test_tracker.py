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

GOALS = {"daily": [("study", "", 2, 0), ("take supplements", "", 2, 0), ("read 10 min", "", 2, 0),
                   ("10 min chinese", "", 2, 0), ("bed before 12:30", "bed", 2, 0),
                   ("up before 8:45", "wake", 2, 0), ("<2 hrs phone screen time", "screen", 2, 0),
                   ("make bed", "", 2, 0)],
         "weekly": [("gym", 3, 2), ("see friends", 2, 2), ("cardio", 2, 2)],
         "target": 0.8, "up_by": time(8, 45), "bed_by": time(0, 30), "screen_hours": 2.0}
# Nate's lectures: five numbered goals and the extra row, with weights other than 2 too
LECTURES = dict(GOALS, daily=[*[(f"study lecture {n}", "", 2, 0) for n in range(1, 6)],
                              ("extra lectures", "", 2, 0), ("take supplements", "", 1, 0),
                              ("make bed", "", 3, 0)])
# and a bonus goal: weight 0, +5% a day
BONUSES = dict(GOALS, daily=[*GOALS["daily"], ("5 min stretching", "", 0, 0.05)])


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
                        mock.patch.object(tracker, "_rules", lambda tab_id, *specs: []),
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
        names = [r[tracker.NAME] for r in rows]
        self.assertEqual(rows[0][0], tracker.title(NOV15))  # where its merged cell starts
        # heading (row 3), 8 daily goals (rows 4-11), weekly heading (12), 3 weekly (13-15)
        self.assertEqual(rows[1][:3], ["Weight", "Daily goals", tracker._serial(NOV15)])
        self.assertEqual(names[9:15], ["make bed", "Weekly goals", "gym", "see friends",
                                       "cardio", "Day score"])
        self.assertEqual(names[15:], ["Phone screen time (h)", "Week accuracy", ""])
        self.assertEqual(rows[2][:3], [2, "study", False])  # weight, name, Sunday's box
        self.assertEqual(rows[2][tracker.DONE], "=COUNTIF(C4:I4,TRUE)/7")
        gym = rows[11]
        self.assertEqual(gym[tracker.WEIGHT], 2)
        self.assertEqual(gym[2:9], [False] * 7)  # weekly goals get a box per day too
        self.assertEqual(gym[tracker.COUNT:tracker.SCORE + 1],
                         ["=COUNTIF(C13:I13,TRUE)", 3, '=IF(K13>0,MIN(J13/K13,1)+MAX(J13/K13-1,0)/2,"")'])
        w = 'IF($M$4:$M$11="extra",0,IF(ISNUMBER($A$4:$A$11),$A$4:$A$11,2))'
        day = rows[14]
        b = 'IF(ISNUMBER($N$4:$N$11),$N$4:$N$11,0)'  # bonus goals' amounts
        ww = 'IF($M$13:$M$15="extra",0,IF(ISNUMBER($A$13:$A$15),$A$13:$A$15,2))'
        # weighted share of the daily goals ticked, + ticked bonuses; blank until the day comes
        self.assertEqual(day[2], f'=IF(C$3>TODAY(),"",IFERROR((SUMPRODUCT({w},--(C4:C11=TRUE))'
                                 f'+SUMPRODUCT({b},--(C4:C11=TRUE))*SUMPRODUCT({w})'
                                 f'+SUMPRODUCT({ww},--(C13:C15=TRUE)))'  # weekly ticks on top
                                 f'/SUMPRODUCT({w}),""))')
        self.assertEqual(day[tracker.DATES], tracker._serial(NOV15))  # for the calendars
        accuracy = rows[16]
        ww = 'IF($M$13:$M$15="extra",0,IF(ISNUMBER($A$13:$A$15),$A$13:$A$15,2))'
        self.assertEqual(accuracy[2], f'=IFERROR((SUMPRODUCT({w},J4:J11)+SUMPRODUCT({b},J4:J11)'
                                      f'*SUMPRODUCT({w})+SUMPRODUCT({ww},L13:L15))'
                                      f'/(SUMPRODUCT({w})+SUMPRODUCT({ww})),"")')
        self.assertEqual(accuracy[tracker.META], tracker._serial(NOV15))
        self.assertTrue(all(len(r) == tracker.WIDTH for r in rows))

    def test_lectures_and_extra_row(self):
        rows = tracker.block_values(NOV15, LECTURES, 2)
        marks = [r[tracker.META] for r in rows[2:10]]
        self.assertEqual(marks, ["series"] * 5 + ["extra", "", ""])
        extra = rows[7]  # row 9: numbers, no weight, its week's count in Done
        self.assertEqual(extra[:3], ["", "extra lectures", ""])
        self.assertEqual(extra[tracker.DONE], "=SUM(C9:I9)")
        each = ('SUMPRODUCT(--($M$4:$M$11="series"),IF(ISNUMBER($A$4:$A$11),$A$4:$A$11,2))'
                '/COUNTIF($M$4:$M$11,"series")/2')
        day = next(r for r in rows if r[tracker.NAME] == "Day score")
        self.assertIn(f"+N(C9)*{each}+SUMPRODUCT(", day[2])  # the bonus, numerator only
        self.assertIn("))/SUMPRODUCT(IF($M$4:$M$11", day[2])
        accuracy = next(r for r in rows if r[tracker.NAME] == "Week accuracy")
        self.assertIn(f"+N(J9)*{each}/7+", accuracy[2])

    def test_weighted_scores(self):
        """What the formulas come to, worked out the same way here."""
        weights = [2] * 5 + [1, 3]  # five lectures, supplements, make bed
        ticked = [True] * 5 + [False, True]
        total = sum(weights)
        self.assertAlmostEqual(sum(w for w, t in zip(weights, ticked) if t) / total, 13 / 14)
        # 7 lectures: all five + 2 extra, each half a lecture's weight (2): over 100%
        self.assertAlmostEqual((13 + 2 * 2 / 2) / total, 15 / 14)

    def test_day_score_heatmap(self):
        """The block's day score row gets its own colour scale, green at the target in AB1."""
        rules = [r["addConditionalFormatRule"]["rule"]
                 for r in tracker.block_requests(7, NOV15, GOALS, 2) if "addConditionalFormatRule" in r]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["ranges"], [{"sheetId": 7, "startRowIndex": 15, "endRowIndex": 16,
                                               "startColumnIndex": 2, "endColumnIndex": 9}])  # C16:I16
        scale = rules[0]["gradientRule"]
        self.assertEqual([scale[p]["value"] for p in ("minpoint", "midpoint", "maxpoint")],
                         ["0", "=$AB$1/2", "=$AB$1"])
        self.assertEqual(rules[0]["gradientRule"], tracker._gradient({})["gradientRule"])

    def test_rules_put_back_after_every_insert(self):
        """An insert leaves a rule's formula a row off its range, so every week and month that
        goes in puts all the Tracker rules back (the column-wide ones, each block's own)."""
        with FakeSheet() as sheet:
            with mock.patch.object(tracker, "tracker_rules", return_value=[]) as rules:
                tracker.ensure_month(NOV15)
                tracker.ensure_week(NOV15)
                tracker.ensure_week(NOV22)
                self.assertFalse(tracker.ensure_week(NOV22))
            self.assertEqual(rules.call_count, 3)
            grid = rules.call_args.args[1]
            self.assertEqual([b["sunday"] for b in tracker.blocks(grid)], [NOV22, NOV15])

    def test_column_rules_start_on_row_2(self):
        with mock.patch.object(tracker, "_rules", side_effect=lambda t, *specs: list(specs)):
            specs = tracker.tracker_rules(0, [])
        self.assertEqual([s[0]["startRowIndex"] for s in specs], [1] * 6)
        self.assertEqual(specs[0][1], '=AND($B2="Week accuracy",ISNUMBER(C2),C2>=$E2)')
        self.assertEqual(specs[4][1], '=V2="–"')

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
        grid = [["Weight", "Daily goals", "Jarvis ticks it from", "Bonus", "", "Weight",
                 "Weekly goals", "Target / week", "", "Setting", "Value"],
                [2, "read 10 min", "", 0.1, "", 3, "gym", 3, "", "Target accuracy", 0.75],
                ["", "", "", "", "", "", "cardio", 2, "", "Up by", 0.375],  # 9:00 AM
                [1, "bed before 12:30", "goodnight", "", "", "", "", "", "", "Bed by", "1:00 AM"],
                [-1, "up before 8:45", "morning alarm", "", "", "", "nap", "", "",
                 "Phone screen time limit (hours)", 3],
                [0, "screen", "screen time"],
                ["x", "make bed"],
                [0, "5 min stretching", "", 0.1],
                [0, "plank", "", 8]]
        goals = tracker.parse_goals(grid)
        self.assertEqual(goals["daily"], [("read 10 min", "", 2, 0),  # a bonus only at weight 0
                                          ("bed before 12:30", "bed", 1, 0),
                                          ("up before 8:45", "wake", 2, 0),  # negative: 2
                                          ("screen", "screen", 0, 0.05),  # weight 0, blank: 5%
                                          ("make bed", "", 2, 0), ("5 min stretching", "", 0, 0.1),
                                          ("plank", "", 0, 0.08)])  # 8 = 8%
        self.assertEqual(goals["weekly"], [("gym", 3, 3), ("cardio", 2, 2)])  # no target: left out
        self.assertEqual((goals["target"], goals["up_by"], goals["bed_by"], goals["screen_hours"]),
                         (0.75, time(9), time(1), 3.0))

    def test_weights(self):
        self.assertEqual([tracker.weight(v) for v in (2, 1, 3, 0, 1.5, "", "x", -1, True)],
                         [2, 1, 3, 0, 1.5, 2, 2, 2, 2])

    def test_times(self):
        self.assertEqual(tracker._time("8:45 AM", None), time(8, 45))
        self.assertEqual(tracker._time("12:30 am", None), time(0, 30))
        self.assertEqual(tracker._time("0:30", None), time(0, 30))
        self.assertEqual(tracker._time(0.0208333333, None), time(0, 30))

    def test_matching_names(self):
        names = [g[0] for g in GOALS["daily"] + GOALS["weekly"]]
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
            sheet.goals = dict(GOALS, weekly=[("gym", 4, 2), ("cook performative dinner", 1, 2)],
                               target=0.9)
            tracker.ensure_week(NOV22)
            self.assertEqual([g["name"] for g in sheet.block(NOV15)["weekly"]],
                             ["gym", "see friends", "cardio"])
            new = sheet.block(NOV22)
            self.assertEqual([g["name"] for g in new["weekly"]], ["gym", "cook performative dinner"])
            self.assertEqual(sheet.cell(new["weekly"][0]["row"], tracker.TARGET), 4)
            self.assertEqual(sheet.cell(new["accuracy"], tracker.SUN + 2), 0.9)

    def test_weights_changed_in_a_block_carry_on(self):
        goals = dict(GOALS, daily=[("study", "", 2, 0), ("read 10 min", "", 2, 0),
                                   ("stretch", "", 0, 0.05), ("floss", "", 0, 0.05)],
                     weekly=[("gym", 3, 2), ("cardio", 2, 2)])
        with FakeSheet(goals) as sheet:
            tracker.ensure_week(NOV15)
            edits = {("study", 3), ("read 10 min", 1), ("stretch", 2), ("gym", 3), ("floss", "x")}
            for name, w in edits:
                sheet.write(tracker.TRACKER, {(sheet.goal(NOV15, name)["row"], tracker.WEIGHT): w})
            sheet.write(tracker.TRACKER, {(sheet.goal(NOV15, "cardio")["row"], tracker.WEIGHT): ""})
            tracker.ensure_week(NOV22)
            weights = {n: sheet.goal(NOV22, n)["weight"]
                       for n in ("study", "read 10 min", "stretch", "floss", "gym", "cardio")}
            # edits kept (stretch now counts: no bonus); blank and text: the Goals tab's weight
            self.assertEqual(weights, {"study": 3, "read 10 min": 1, "stretch": 2, "floss": 0,
                                       "gym": 3, "cardio": 2})
            self.assertEqual(sheet.goal(NOV22, "stretch")["bonus"], 0)
            self.assertEqual(sheet.goal(NOV22, "floss")["bonus"], 0.05)
            tracker.ensure_week(date(2026, 11, 29))  # and on to the week after
            self.assertEqual(sheet.goal(date(2026, 11, 29), "study")["weight"], 3)

    def test_goal_set_to_weight_0_keeps_a_bonus(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            sheet.write(tracker.TRACKER, {(sheet.goal(NOV15, "make bed")["row"], tracker.WEIGHT): 0})
            tracker.ensure_week(NOV22)
            self.assertEqual((sheet.goal(NOV22, "make bed")["weight"],
                              sheet.goal(NOV22, "make bed")["bonus"]), (0, tracker.BONUS))

    def test_new_renamed_and_removed_goals(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            for name in ("study", "gym"):
                sheet.write(tracker.TRACKER, {(sheet.goal(NOV15, name)["row"], tracker.WEIGHT): 3})
            daily = [d for d in GOALS["daily"] if d[0] != "make bed"]
            daily[0] = ("Study!", "", 1, 0)  # same words, different case and marks: the same goal
            daily.append(("meditate", "", 1, 0))  # new: the Goals tab's weight
            sheet.goals = dict(GOALS, daily=daily, weekly=[("exercise", 3, 1), ("gym", 3, 1)])
            tracker.ensure_week(NOV22)
            new = sheet.block(NOV22)
            self.assertEqual([(g["name"], g["weight"]) for g in new["daily"]][:1], [("Study!", 3)])
            self.assertEqual(sheet.goal(NOV22, "meditate")["weight"], 1)
            self.assertEqual([(g["name"], g["weight"]) for g in new["weekly"]],
                             [("exercise", 1), ("gym", 3)])
            self.assertNotIn("make bed", [g["name"] for g in new["daily"]])

    def test_weight_comes_from_the_newest_earlier_block_with_the_goal(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            sheet.write(tracker.TRACKER, {(sheet.goal(NOV15, "gym")["row"], tracker.WEIGHT): 3})
            sheet.goals = dict(GOALS, weekly=[("cardio", 2, 2)])  # gym gone for a week
            tracker.ensure_week(NOV22)
            sheet.goals = GOALS  # and back
            tracker.ensure_week(date(2026, 11, 29))
            self.assertEqual(sheet.goal(date(2026, 11, 29), "gym")["weight"], 3)

    def test_first_week_and_missed_weeks_use_the_goals_tab(self):
        with FakeSheet() as sheet:
            tracker.ensure_week(NOV15)
            self.assertEqual({g["weight"] for g in sheet.block(NOV15)["daily"]}, {2})
            sheet.write(tracker.TRACKER, {(sheet.goal(NOV15, "study")["row"], tracker.WEIGHT): 1})
            tracker.ensure_week(date(2026, 12, 6))  # a whole week missed: the newest earlier one
            self.assertEqual(sheet.goal(date(2026, 12, 6), "study")["weight"], 1)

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
        self.assertEqual(rows[4][0], '=IF(DATE(2026,11,15)>TODAY(),"–",IF(COUNTIF($N:$T,'
                                     'DATE(2026,11,15))=0,"n/a",SUMIFS($C:$I,$N:$T,DATE(2026,11,15))))')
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
            self.assertEqual(tracker.day_note(NOV15, block, grid), "Sun Nov 15: 0% (0 of 8 goals)")
            self.assertEqual(tracker.day_note(NOV15, None, grid), "")

    def test_ticks_update_notes(self):
        with FakeSheet() as sheet:
            tracker.ensure_month(NOV15)
            tracker.ensure_week(NOV15)
            tracker.tick(["supplements", "read", "gym"])  # gym: weekly, its weight on top
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 38% (2 of 8 goals, +gym)")
            tracker.tick(["gym"], done=False)
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 25% (2 of 8 goals)")
            tracker.tick(["read"], done=False)
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 12% (1 of 8 goals)")
            tracker.set_screen_time(NOV15, 60)
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 25% (2 of 8 goals)")
            tracker._tick_role("bed", NOV15)
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 38% (3 of 8 goals)")

    def test_only_changes_written_and_none_ahead(self):
        with FakeSheet() as sheet:
            tracker.ensure_month(NOV15)
            tracker.ensure_week(NOV15)
            self.assertEqual(tracker.refresh_notes(), 1)  # Nov 15 only: Nov 1-14 have no block
            self.assertEqual(tracker.refresh_notes(), 0)
            sheet.write(tracker.TRACKER, {(sheet.goal(NOV15, "make bed")["row"], tracker.SUN): True})
            self.assertEqual(tracker.refresh_notes(), 1)  # a tick by hand
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 12% (1 of 8 goals)")
            self.assertIsNone(sheet.note(date(2026, 11, 16)))
            self.assertIsNone(sheet.note(date(2026, 11, 14)))
            sheet.today = date(2026, 11, 17)
            self.assertEqual(tracker.refresh_notes(), 2)
            self.assertEqual(sheet.note(date(2026, 11, 17)), "Tue Nov 17: 0% (0 of 8 goals)")

    def test_last_month_in_the_first_week(self):
        with FakeSheet() as sheet:
            tracker.ensure_month(date(2026, 11, 29))
            tracker.ensure_week(date(2026, 11, 29))
            sheet.today = date(2026, 12, 2)
            tracker.ensure_month(date(2026, 12, 1))
            sheet.write(tracker.TRACKER, {(sheet.goal(date(2026, 11, 29), "make bed")["row"],
                                           tracker.SUN + 1): True})  # Mon Nov 30, by hand
            tracker.refresh_notes()
            self.assertEqual(sheet.note(date(2026, 11, 30)), "Mon Nov 30: 12% (1 of 8 goals)")
            self.assertEqual(sheet.note(date(2026, 12, 2)), "Wed Dec 2: 0% (0 of 8 goals)")
            self.assertIsNone(sheet.note(date(2026, 12, 3)))

    def test_notes_move_with_their_calendar(self):
        with FakeSheet() as sheet:
            tracker.ensure_month(NOV15)
            tracker.ensure_week(NOV15)
            tracker.tick(["supplements"])
            sheet.today = date(2026, 12, 1)
            tracker.ensure_month(date(2026, 12, 1))  # November moves down under December
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 12% (1 of 8 goals)")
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


class Bonuses(unittest.TestCase):
    def test_block_keeps_the_bonus(self):
        rows = tracker.block_values(NOV15, BONUSES, 2)
        stretch = rows[10]  # row 12: after the daily goals, before the weekly heading
        self.assertEqual(stretch[:3], [0, "5 min stretching", False])
        self.assertEqual((stretch[tracker.DONE], stretch[tracker.DATES]), ("=COUNTIF(C12:I12,TRUE)/7", 0.05))
        self.assertEqual(rows[11][tracker.NAME], "Weekly goals")
        with FakeSheet(BONUSES) as sheet:
            tracker.ensure_week(NOV15)
            goal = sheet.goal(NOV15, "5 min stretching")
        self.assertEqual((goal["weight"], goal["bonus"]), (0, 0.05))

    def test_note_and_score(self):
        with FakeSheet(BONUSES) as sheet:
            tracker.ensure_month(NOV15)
            tracker.ensure_week(NOV15)
            tracker.tick(["read 10 min", "supplements"])
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 25% (2 of 8 goals)")
            self.assertIn("ticked 5 min stretching", tracker.tick(["stretching"]))
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 30% (2 of 8 goals, +5% bonus)")
            tracker.tick([g[0] for g in GOALS["daily"]])  # all of them: past 100%
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 105% (8 of 8 goals, +5% bonus)")
            tracker.tick(["stretching"], done=False)
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 100% (8 of 8 goals)")

    def test_everything_done_passes_100(self):
        """Weekly goals ticked that day count on top of the daily ones, at their weight."""
        goals = dict(BONUSES, weekly=[*GOALS["weekly"], ("nap", 1, 0)])  # weight 0: nothing
        with FakeSheet(goals) as sheet:
            tracker.ensure_month(NOV15)
            tracker.ensure_week(NOV15)
            tracker.tick([g[0] for g in GOALS["daily"]] + ["gym", "see friends", "cardio", "nap"])
            # (16 + 3 x 2) / 16 = 137.5%; nap (weight 0) neither counts nor shows
            self.assertEqual(sheet.note(NOV15),
                             "Sun Nov 15: 138% (8 of 8 goals, +gym, +see friends, +cardio)")
            tracker.tick(["stretching"])
            self.assertEqual(sheet.note(NOV15),
                             "Sun Nov 15: 142% (8 of 8 goals, +gym, +see friends, +cardio, +5% bonus)")

    def test_no_weekly_goals(self):
        scores = tracker.day_scores(2, 4, 11, None, 13, None)
        self.assertNotIn("$M$13", scores[0])
        self.assertEqual(len(scores), 7)

    def test_maths(self):
        """Day: (weights ticked + bonus x total) / total; week: + bonus x total x days / 7."""
        total, ticked, days = 16, 10, 3
        self.assertAlmostEqual((ticked + 0.05 * total) / total, ticked / total + 0.05)
        week = (ticked / 7 + 0.05 * total * days / 7) / (total + 6)
        self.assertAlmostEqual(week, (10 / 7 + 2.4 / 7) / 22)


class Lectures(unittest.TestCase):
    def lectures(self, sheet, column=tracker.SUN):
        return [sheet.cell(sheet.goal(NOV15, f"study lecture {n}")["row"], column) for n in range(1, 6)]

    def extra(self, sheet, column=tracker.SUN):
        return sheet.cell(sheet.block(NOV15)["extra"]["row"], column)

    def test_counts_tick_the_next_ones(self):
        with FakeSheet(LECTURES) as sheet:
            tracker.ensure_week(NOV15)
            self.assertEqual(tracker.tick(["2 lectures"]),
                             "Sun Nov 15: ticked study lecture 1; ticked study lecture 2.")
            self.assertEqual(self.lectures(sheet), [True, True, False, False, False])
            tracker.tick(["studied one more lecture"])
            self.assertEqual(self.lectures(sheet), [True, True, True, False, False])
            self.assertIn("ticked study lecture 5", tracker.tick(["lecture 5"]))  # by number

    def test_past_the_last_one_goes_to_extra(self):
        with FakeSheet(LECTURES) as sheet:
            tracker.ensure_week(NOV15)
            reply = tracker.tick(["7 lectures"])
            self.assertTrue(reply.endswith("ticked study lecture 5; extra lectures now 2."), reply)
            self.assertEqual(self.lectures(sheet), [True] * 5)
            self.assertEqual(self.extra(sheet), 2)
            tracker.tick(["2 more lectures"])
            self.assertEqual(self.extra(sheet), 4)

    def test_untick_takes_extra_first(self):
        with FakeSheet(LECTURES) as sheet:
            tracker.ensure_week(NOV15)
            tracker.tick(["6 lectures"])
            self.assertEqual(tracker.tick(["2 lectures"], done=False),
                             "Sun Nov 15: unticked study lecture 5; extra lectures now 0.")
            self.assertEqual(self.extra(sheet), "")
            self.assertEqual(self.lectures(sheet), [True] * 4 + [False])

    def test_not_a_series(self):
        with FakeSheet(LECTURES):
            tracker.ensure_week(NOV15)
            self.assertIn("ticked make bed", tracker.tick(["make bed"]))
            with self.assertRaises(ValueError):
                tracker.tick(["lecture"])  # which one?
            with self.assertRaises(ValueError):
                tracker.tick(["2 swims"])
        with FakeSheet():  # no numbered goals: a count is just a name that doesn't match
            tracker.ensure_week(NOV15)
            self.assertIn("ticked read 10 min", tracker.tick(["read 10 min"]))
            with self.assertRaises(ValueError):
                tracker.tick(["2 lectures"])

    def test_extra_row_isnt_a_goal(self):
        with FakeSheet(LECTURES) as sheet:
            tracker.ensure_week(NOV15)
            block = sheet.block(NOV15)
            self.assertEqual([g["name"] for g in block["daily"]][5:], ["take supplements", "make bed"])
            self.assertEqual(block["extra"]["word"], "lecture")
            self.assertEqual([g["weight"] for g in block["daily"]], [2] * 5 + [1, 3])

    def test_weighted_note_past_100(self):
        with FakeSheet(LECTURES) as sheet:
            tracker.ensure_month(NOV15)
            tracker.ensure_week(NOV15)
            tracker.tick(["make bed"])  # weight 3 of 14
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 21% (1 of 7 goals)")
            tracker.tick(["7 lectures", "supplements"])  # (14 + 2 extra x 1) / 14
            self.assertEqual(sheet.note(NOV15), "Sun Nov 15: 114% (7 of 7 goals)")

    def test_extra_row_takes_whole_numbers(self):
        requests = tracker.block_requests(0, NOV15, LECTURES, 2)
        rules = [r["setDataValidation"] for r in requests if "setDataValidation" in r
                 and r["setDataValidation"]["range"]["startRowIndex"] == 8]  # row 9
        whole, weight = rules
        # checkboxes around it, never on it (they'd write FALSE in its cells)
        boxes = [(r["setDataValidation"]["range"]["startRowIndex"], r["setDataValidation"]["range"]["endRowIndex"])
                 for r in requests if "setDataValidation" in r
                 and r["setDataValidation"].get("rule", {}).get("condition", {}).get("type") == "BOOLEAN"]
        self.assertEqual(boxes, [(3, 8), (9, 11), (12, 15)])  # lectures, the 2 after it; weekly
        self.assertEqual(whole["rule"]["condition"]["values"][0]["userEnteredValue"],
                         "=OR(ISBLANK(C9),AND(ISNUMBER(C9),C9>=0,INT(C9)=C9))")
        self.assertEqual((whole["range"]["startColumnIndex"], weight["range"]["startColumnIndex"]),
                         (tracker.SUN, tracker.WEIGHT))
        self.assertNotIn("rule", weight)  # no weight for it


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
