"""Auto todos (benji/auto_todo.py): the hours they may run in, the goodnight that lets them,
the weekly usage cap, which cards are jobs, and what a night does with each job's outcome.
Uses a temporary data folder, a fake Trello, a fake usage reading and a fake run(), so no
Claude Code job is ever started and no real card is touched.

Usage: python -m unittest tests.test_auto_todo
"""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from datetime import time as clock_time
from pathlib import Path
from unittest import mock

from benji import auto_todo, config, notify, settings
from benji.tools import trello
from benji.tools.clock import TZ

MIDNIGHT, FIVE = clock_time(0, 0), clock_time(5, 0)


def at(day, h, m=0):
    return datetime(2026, 12, day, h, m, tzinfo=TZ)


class Window(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(auto_todo.window("0:00-5:00"), (MIDNIGHT, FIVE))
        self.assertEqual(auto_todo.window(" 23:30 - 4:15 "), (clock_time(23, 30), clock_time(4, 15)))
        for bad in ("", "0-5", "0:00", "24:00-5:00", "0:60-5:00", "3:00-3:00", "midnight-5"):
            with self.assertRaises(ValueError, msg=bad):
                auto_todo.window(bad)

    def test_inside_and_outside(self):
        self.assertEqual(auto_todo.window_start(at(7, 0), MIDNIGHT, FIVE), at(7, 0))
        self.assertEqual(auto_todo.window_start(at(7, 4, 59), MIDNIGHT, FIVE), at(7, 0))
        for outside in (at(7, 5), at(7, 12), at(6, 23, 59)):
            self.assertIsNone(auto_todo.window_start(outside, MIDNIGHT, FIVE), outside)
        self.assertEqual(auto_todo.window_end(at(7, 0), MIDNIGHT, FIVE), at(7, 5))

    def test_past_midnight(self):
        start, end = clock_time(23, 0), clock_time(5, 0)
        self.assertEqual(auto_todo.window_start(at(6, 23, 30), start, end), at(6, 23))
        self.assertEqual(auto_todo.window_start(at(7, 2), start, end), at(6, 23))
        self.assertIsNone(auto_todo.window_start(at(7, 6), start, end))
        self.assertEqual(auto_todo.window_end(at(6, 23), start, end), at(7, 5))

    def test_utc_now_is_read_as_local(self):
        utc = at(7, 1).astimezone(timezone.utc)
        self.assertEqual(auto_todo.window_start(utc, MIDNIGHT, FIVE), at(7, 0))

    def test_setting_checks_the_window(self):
        s = settings.BY_KEY["AUTO_TODO_WINDOW"]
        self.assertEqual(settings._check(s, "0:00-5:00"), "0:00-5:00")
        for bad in ("5", "0:00-25:00", "0:00-00:00"):
            with self.assertRaises(ValueError, msg=bad):
                settings._check(s, bad)


class Goodnight(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        p = mock.patch.object(auto_todo, "GOODNIGHT_FILE", self.dir / "goodnight.json")
        p.start()
        self.addCleanup(p.stop)

    def test_which_goodnight_counts(self):
        opened = at(7, 0)
        self.assertTrue(auto_todo.goodnight_counts(at(6, 23, 10), opened))  # before midnight
        self.assertTrue(auto_todo.goodnight_counts(at(7, 1, 30), opened))  # after it
        self.assertTrue(auto_todo.goodnight_counts(at(6, 12), opened))
        self.assertFalse(auto_todo.goodnight_counts(at(6, 11, 59), opened))
        self.assertFalse(auto_todo.goodnight_counts(at(6, 1), opened))  # last night's
        self.assertFalse(auto_todo.goodnight_counts(None, opened))

    def test_remembered_in_a_file(self):
        self.assertIsNone(auto_todo.last_goodnight())
        auto_todo.goodnight_said(at(6, 23, 40))
        self.assertEqual(auto_todo.last_goodnight(), at(6, 23, 40))


class Cap(unittest.TestCase):
    def test_whole_days(self):
        now = at(7, 2)
        self.assertAlmostEqual(auto_todo.usage_cap(now, now + timedelta(days=3), 12), 64)
        self.assertAlmostEqual(auto_todo.usage_cap(now, now + timedelta(days=7), 12), 16)
        self.assertAlmostEqual(auto_todo.usage_cap(now, now + timedelta(days=1), 10), 90)

    def test_counted_to_the_minute(self):
        now = at(7, 2)
        self.assertAlmostEqual(auto_todo.usage_cap(now, now + timedelta(days=3, hours=12), 12), 58)
        self.assertAlmostEqual(auto_todo.days_left(now, now + timedelta(hours=6)), 0.25)

    def test_reset_passed_or_unknown(self):
        now = at(7, 2)
        self.assertEqual(auto_todo.usage_cap(now, now - timedelta(hours=1), 12), 100)
        self.assertAlmostEqual(auto_todo.usage_cap(now, None, 12), 16)  # as if a week's left
        self.assertEqual(auto_todo.usage_cap(now, now + timedelta(days=7), 20), 0)  # never below 0

    def test_over_cap(self):
        now = at(7, 2)
        reading = lambda pct: {"weekly": {"percent": pct, "resets": now + timedelta(days=3)}}  # noqa: E731
        self.assertEqual(auto_todo.over_cap(reading(63.9), now, 12)[0], False)
        self.assertEqual(auto_todo.over_cap(reading(64.0), now, 12)[0], True)  # at it: stop
        over, weekly, cap = auto_todo.over_cap(reading(70), now, 12)
        self.assertEqual((over, weekly, round(cap)), (True, 70, 64))
        with mock.patch.object(config, "AUTO_TODO_DAILY_RESERVE", 5):
            self.assertEqual(round(auto_todo.over_cap(reading(70), now)[2]), 85)


def card(id, name, desc=""):
    return {"id": id, "name": name, "desc": desc}


class Cards(unittest.TestCase):
    def test_which_titles_are_jobs(self):
        self.assertEqual(auto_todo.task_of("/auto fix the wrapper"), "fix the wrapper")
        self.assertEqual(auto_todo.task_of("  /AUTO: tidy notes"), "tidy notes")
        self.assertEqual(auto_todo.task_of("/Auto - x"), "x")
        self.assertEqual(auto_todo.task_of("/auto"), "")
        for not_one in ("fix /auto later", "auto fix it", "/automate the lights", "", "/ auto x"):
            self.assertIsNone(auto_todo.task_of(not_one), not_one)

    def test_eligible(self):
        cards = [card("a", "/auto one"), card("b", "not auto"), card("c", "/auto"),
                 card("d", "/auto", "the job is in here"), card("e", "/auto two")]
        self.assertEqual([c["id"] for c in auto_todo.eligible(cards, {}, "2026-12-07")],
                         ["a", "d", "e"])  # in list order; "/auto" with nothing to do is left

    def test_tried_before(self):
        one, two, three = card("a", "/auto one"), card("b", "/auto two"), card("c", "/auto three")
        key = auto_todo.card_key
        saved = {"a": {"key": key(one), "night": "2026-12-07", "tries": 1, "state": "stopped"},
                 "b": {"key": key(two), "night": "2026-12-06", "tries": 1, "state": "stopped"},
                 "c": {"key": key(three), "night": "2026-12-05", "tries": 1, "state": "gave up"}}
        ids = lambda night: [c["id"] for c in auto_todo.eligible([one, two, three], saved, night)]  # noqa: E731
        self.assertEqual(ids("2026-12-07"), ["b"])  # once a night; given up stays given up
        saved["b"]["tries"] = auto_todo.MAX_TRIES
        self.assertEqual(ids("2026-12-08"), ["a"])
        three["desc"] = "more detail now"  # a changed card is a new job
        self.assertEqual(ids("2026-12-08"), ["a", "c"])

    def test_verdict(self):
        self.assertEqual(auto_todo.verdict("Did it.\n\nAUTO-TODO: DONE"), ("done", ""))
        self.assertEqual(auto_todo.verdict("**AUTO-TODO: DONE**"), ("done", ""))
        self.assertEqual(auto_todo.verdict("x\nAUTO-TODO: NOT DONE: needs your login"),
                         ("not done", "needs your login"))
        self.assertEqual(auto_todo.verdict("All finished, I think."), (None, ""))
        self.assertEqual(auto_todo.summary("Did it.\nAUTO-TODO: DONE\n"), "Did it.")


class Night(unittest.TestCase):
    """night() with a fake Trello list, fake usage readings and a fake run()."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.posted, self.comments, self.moved, self.ran = [], [], [], []
        self.cards = [card("a", "/auto first"), card("b", "a normal todo"), card("c", "/auto second")]
        self.weekly = 10.0
        self.outcomes = {}
        self.now = at(7, 1)
        clock = mock.Mock(wraps=datetime)
        clock.now = lambda tz=None: self.now
        patches = [
            mock.patch.object(auto_todo, "STATE_FILE", self.dir / "auto-todos.json"),
            mock.patch.object(auto_todo, "datetime", clock),
            mock.patch.object(auto_todo, "list_name", lambda: "Jarvis todo"),
            mock.patch.object(trello, "list_cards", lambda board, name: [
                c for c in self.cards if c["id"] not in self.moved]),
            mock.patch.object(trello, "comment", lambda cid, text: self.comments.append((cid, text))),
            mock.patch.object(trello, "move_to_done", lambda board, cid: self.moved.append(cid)),
            mock.patch.object(auto_todo.plan_usage, "read", lambda: {
                "weekly": {"percent": self.weekly, "resets": self.now + timedelta(days=3)}}),
            mock.patch.object(auto_todo, "run", self.fake_run),
            mock.patch.object(notify, "post", self.posted.append),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def fake_run(self, c, deadline, session_id, list_title):
        self.ran.append((c["id"], deadline))
        return self.outcomes.get(c["id"], {"how": "finished", "text": "Did it.\nAUTO-TODO: DONE",
                                           "error": ""})

    def test_does_each_auto_card_once(self):
        auto_todo.night(at(7, 0), at(7, 5))
        self.assertEqual([r[0] for r in self.ran], ["a", "c"])
        self.assertEqual(self.moved, ["a", "c"])
        self.assertIn("Did it.", self.comments[0][1])
        self.assertNotIn("AUTO-TODO", self.comments[0][1])
        self.assertEqual(self.ran[0][1], at(7, 1) + timedelta(minutes=config.AUTO_TODO_MINUTES))
        self.ran.clear()
        auto_todo.night(at(7, 0), at(7, 5))  # again the same night: nothing new
        self.assertEqual(self.ran, [])

    def test_time_limit_stops_before_the_window_closes(self):
        self.now = at(7, 4)
        auto_todo.night(at(7, 0), at(7, 5))
        self.assertEqual(self.ran[0][1], at(7, 4, 55))
        self.ran.clear()
        self.now = at(7, 4, 45)  # 10 minutes left before the margin: too little
        self.cards.append(card("d", "/auto third"))
        auto_todo.night(at(7, 0), at(7, 5))
        self.assertEqual(self.ran, [])

    def test_at_the_cap_nothing_starts(self):
        self.weekly = 64.0  # 3 days left at 12% a day
        auto_todo.night(at(7, 0), at(7, 5))
        self.assertEqual(self.ran, [])
        self.assertIn("64%", self.posted[-1])
        self.assertEqual(auto_todo._load()["stopped"]["night"], "2026-12-07")

    def test_cap_reached_mid_job_stops_the_night(self):
        self.outcomes["a"] = {"how": "usage", "weekly": 65.0, "cap": 64.0, "text": "", "error": ""}
        auto_todo.night(at(7, 0), at(7, 5))
        self.assertEqual([r[0] for r in self.ran], ["a"])
        self.assertEqual(self.moved, [])
        self.assertIn("weekly usage reached 65%", self.comments[0][1])
        self.assertIn("tried again another night", self.comments[0][1])
        self.assertEqual(auto_todo._load()["cards"]["a"]["state"], "stopped")

    def test_not_done_stays_with_a_reason(self):
        self.outcomes["a"] = {"how": "finished", "error": "",
                              "text": "Drafted it.\nAUTO-TODO: NOT DONE: needs you to send it"}
        auto_todo.night(at(7, 0), at(7, 5))
        self.assertEqual(self.moved, ["c"])
        self.assertIn("needs you to send it", self.comments[0][1])
        self.assertEqual(auto_todo._load()["cards"]["a"]["state"], "gave up")

    def test_restart_mid_job_is_noted_on_the_card(self):
        auto_todo._save({"cards": {"a": {"key": auto_todo.card_key(self.cards[0]), "title": "/auto first",
                                         "night": "2026-12-07", "tries": 1, "state": "running",
                                         "session_id": "s1"}}})
        auto_todo.night(at(7, 0), at(7, 5))
        self.assertIn("cut short when Benji restarted", self.comments[0][1])
        self.assertEqual([r[0] for r in self.ran], ["c"])  # a was tried tonight already


class Check(unittest.TestCase):
    """check(): only in the window, after goodnight, when on, and not stopped for the night."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.started = []
        patches = [
            mock.patch.object(auto_todo, "STATE_FILE", self.dir / "auto-todos.json"),
            mock.patch.object(auto_todo, "GOODNIGHT_FILE", self.dir / "goodnight.json"),
            mock.patch.object(auto_todo, "_night_safely", lambda o, c: self.started.append((o, c))),
            mock.patch.object(auto_todo, "_worker", None),
            mock.patch.object(config, "AUTO_TODOS", True),
            mock.patch.object(config, "AUTO_TODO_WINDOW", "0:00-5:00"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def check(self, now):
        self.started.clear()
        auto_todo.check({}, now)
        if auto_todo._worker is not None:
            auto_todo._worker.join(5)
        return self.started

    def test_gates(self):
        self.assertEqual(self.check(at(7, 1)), [])  # no goodnight
        auto_todo.goodnight_said(at(6, 23))
        self.assertEqual(self.check(at(6, 23, 30)), [])  # before the window
        self.assertEqual(self.check(at(7, 1)), [(at(7, 0), at(7, 5))])
        self.assertEqual(self.check(at(7, 5)), [])  # after it
        self.assertEqual(self.check(at(8, 1)), [])  # the next night needs its own goodnight
        with mock.patch.object(config, "AUTO_TODOS", False):
            self.assertEqual(self.check(at(7, 1)), [])
        auto_todo._save({"stopped": {"night": "2026-12-07", "why": "cap"}})
        self.assertEqual(self.check(at(7, 2)), [])


if __name__ == "__main__":
    unittest.main()
