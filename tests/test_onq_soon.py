"""Last-minute OnQ alerts (proactive.check_onq_soon) and goodnight held for homework due
tonight (routines.homework_hold). Nothing here reaches OnQ, Discord or the speaker.

    .venv/bin/python -m unittest tests.test_onq_soon
"""

import unittest
from datetime import datetime, timedelta
from unittest import mock

from jarvis import proactive, routines
from jarvis.tools import onq
from jarvis.tools.clock import TZ

NIGHT = datetime(2026, 11, 23, 22, 0, tzinfo=TZ)
DUE = NIGHT.replace(hour=23, minute=59, second=59)


def item(kind="assignment", title="Lab 5 Report", code="ELEC 353", when=DUE, submitted=False,
         id_="1182428/dropbox482835"):
    return {"course": "ELEC 353 F26", "code": code, "title": title, "when": when, "kind": kind,
            "id": id_, "submitted": submitted}


class Sent:
    """notify.post and notify.send("voice") recorded, with voice there and DND off."""

    def __init__(self, dnd=False):
        self.posts, self.spoken = [], []
        self.patches = [
            mock.patch.object(proactive.notify, "post", self.posts.append),
            mock.patch.object(proactive.notify, "send", lambda name, text: self.spoken.append(text)),
            mock.patch.object(proactive.notify, "available", lambda name: True),
            mock.patch.object(proactive.dnd, "active", lambda: dnd),
        ]

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


def soon(items, now, state, handed_in=False):
    proactive._onq_seen.update(at=now, until=now + timedelta(days=2), items=items)
    with mock.patch.object(onq, "submitted", lambda i: handed_in):
        proactive.check_onq_soon(state, now)


class LastMinuteAlerts(unittest.TestCase):
    def test_hour_half_hour_and_ten_minutes(self):
        state, work = {}, [item()]
        with Sent() as sent:
            soon(work, DUE - timedelta(minutes=61), state)
            self.assertEqual(sent.posts, [])
            soon(work, DUE - timedelta(minutes=59, seconds=50), state)
            self.assertEqual(sent.posts, ["⏰ **Lab 5 Report** (ELEC 353) is due in 1 hour, at "
                                          "11:59 PM, not submitted yet"])
            self.assertEqual(sent.spoken, ["Sir, your ELEC three fifty three Lab 5 Report is due "
                                           "in an hour, and it isn't handed in yet."])
            soon(work, DUE - timedelta(minutes=45), state)
            self.assertEqual(len(sent.posts), 1)  # nothing new between
            soon(work, DUE - timedelta(minutes=29, seconds=40), state)
            soon(work, DUE - timedelta(minutes=9, seconds=40), state)
            self.assertEqual(len(sent.posts), 3)
            self.assertIn("in 10 minutes", sent.posts[2])
            self.assertIn("in ten minutes", sent.spoken[2])
            soon(work, DUE - timedelta(minutes=5), state)
            self.assertEqual(len(sent.posts), 3)

    def test_handed_in_meanwhile_is_not_reminded(self):
        """OnQ is asked again right before each: a group member's submission stops it."""
        state, work = {}, [item()]
        with Sent() as sent:
            soon(work, DUE - timedelta(minutes=59), state, handed_in=True)
            soon(work, DUE - timedelta(minutes=29), state, handed_in=False)
        self.assertEqual(sent.posts, [])  # the list now knows it's in

    def test_submitted_in_the_list_is_not_asked_again(self):
        with Sent() as sent, mock.patch.object(onq, "submitted", side_effect=AssertionError):
            proactive._onq_seen.update(at=NIGHT, items=[item(submitted=True)])
            proactive.check_onq_soon({}, DUE - timedelta(minutes=9))
        self.assertEqual(sent.posts, [])

    def test_quiz_wording(self):
        quiz = item("quiz", "COMM301 Quiz #2 - November 23-29 2025", "COMM 301", id_="smith-1/quiz255850")
        with Sent() as sent:
            soon([quiz], DUE - timedelta(minutes=10), {})
        self.assertEqual(sent.posts, ["⏰ **COMM301 Quiz #2 - November 23-29 2025** (COMM 301) "
                                      "closes in 10 minutes, at 11:59 PM, not done yet"])
        self.assertEqual(sent.spoken, ["Sir, your COMM three oh one Quiz 2 closes in ten minutes, "
                                       "and you haven't done it yet."])

    def test_missed_while_off_comes_once(self):
        state = {}
        with Sent() as sent:
            soon([item()], DUE - timedelta(minutes=8), state)
            soon([item()], DUE - timedelta(minutes=7), state)
        self.assertEqual(len(sent.posts), 1)
        self.assertIn("in 8 minutes", sent.posts[0])

    def test_unknown_is_still_reminded(self):
        with Sent() as sent, mock.patch.object(onq, "submitted", side_effect=onq.LoginNeeded("x")):
            proactive._onq_seen.update(at=NIGHT, items=[item()])
            proactive.check_onq_soon({}, DUE - timedelta(minutes=30))
        self.assertEqual(sent.posts, ["⏰ **Lab 5 Report** (ELEC 353) is due in 30 minutes, at 11:59 PM"])

    def test_dnd_posts_without_speaking(self):
        with Sent(dnd=True) as sent:
            soon([item()], DUE - timedelta(minutes=30), {})
        self.assertEqual((len(sent.posts), sent.spoken), (1, []))

    def test_calendar_events_and_past_work_are_left_out(self):
        with Sent() as sent:
            soon([item("event", submitted=None), item(when=NIGHT - timedelta(minutes=1))], NIGHT, {})
        self.assertEqual(sent.posts, [])


class QuizPage(unittest.TestCase):
    def page(self, text):
        site = mock.Mock()
        site.get.return_value.text = text
        return onq._quiz_done({"site": site, "id": 1}, 2)

    def test_completed_counts(self):
        self.assertTrue(self.page("<td>Attempts Allowed - 2, Completed - 1</td>"))
        self.assertFalse(self.page("<td>Attempts Allowed - 2, Completed - 0</td>"))
        self.assertIsNone(self.page("<p>Something else</p>"))


def hold(channel="voice", now=NIGHT, work=(), handed_in=False):
    with mock.patch.object(proactive, "onq_items", lambda now, until: list(work)), \
            mock.patch.object(onq, "submitted", lambda i: handed_in), \
            mock.patch("jarvis.routines.datetime") as dt:
        dt.now.return_value = now
        dt.combine = datetime.combine
        dt.min = datetime.min
        return routines.homework_hold(channel)


class GoodnightHeld(unittest.TestCase):
    def setUp(self):
        routines._held_for.clear()

    def test_first_goodnight_held_second_goes_ahead(self):
        self.assertEqual(hold(work=[item()]),
                         "Before you go, sir: your ELEC three fifty three Lab 5 Report is due at "
                         "eleven fifty nine, and it isn't handed in yet. I've left the lights on. "
                         "Say goodnight again if you're turning in anyway.")
        self.assertIsNone(hold(work=[item()]))

    def test_nothing_due_or_handed_in(self):
        self.assertIsNone(hold())
        self.assertIsNone(hold(work=[item()], handed_in=True))
        self.assertIsNone(hold(work=[item(submitted=True)]))

    def test_tonight_is_until_four(self):
        seen = []
        with mock.patch.object(proactive, "onq_items", lambda now, until: seen.append(until) or []):
            routines._due_tonight(NIGHT)
            routines._due_tonight(NIGHT.replace(day=24, hour=1))
        self.assertEqual(seen, [datetime(2026, 11, 24, 4, tzinfo=TZ)] * 2)

    def test_two_things_in_discord(self):
        quiz = item("quiz", "COMM301 Quiz #2 - November 23-29 2025", "COMM 301", id_="smith-1/quiz255850")
        self.assertEqual(hold("discord", work=[item(), quiz]),
                         "Before you go, sir: you've 2 things still to hand in tonight. ELEC 353 "
                         "Lab 5 Report is due at 11:59 PM; COMM 301 Quiz 2 closes at 11:59 PM. "
                         "I've left the lights on. Say goodnight again if you're turning in anyway.")

    def test_onq_failing_never_holds_goodnight(self):
        with mock.patch.object(proactive, "onq_items", side_effect=onq.LoginNeeded("x")):
            self.assertIsNone(routines.homework_hold("voice"))

    def test_discord_held_leaves_lights_and_dnd(self):
        with mock.patch.object(routines, "homework_hold", lambda channel: "held"), \
                mock.patch.object(routines, "goodnight", side_effect=AssertionError), \
                mock.patch.object(routines.dnd, "set_dnd", side_effect=AssertionError):
            self.assertEqual(routines.written("night"), "held")


if __name__ == "__main__":
    unittest.main()
