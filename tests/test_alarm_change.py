"""Changing, moving and cancelling alarms by voice or Discord, with a temporary alarm file, a
fake clock and no calendar.

Usage: python -m unittest tests.test_alarm_change (plays no sound, touches no real alarm)
"""

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from jarvis import alarms
from jarvis.tools.clock import TZ

NOW = datetime(2026, 11, 22, 0, 30, tzinfo=TZ)


def at(h, m=0, days=0):
    return datetime(2026, 11, 22, h, m, tzinfo=TZ) + timedelta(days=days)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        for p in (mock.patch.object(alarms, "PATH", Path(self.dir.name) / "alarms.json"),
                  mock.patch.object(alarms, "first_event", lambda day: None)):
            p.start()
            self.addCleanup(p.stop)
        alarms._pending.clear()

    def tearDown(self):
        self.dir.cleanup()

    def have(self, *times, sound=None):
        for t in times:
            alarms.add(t, sound)

    def say(self, text, channel="voice"):
        return alarms.local_reply(text, channel, NOW)

    def times(self):
        return [a["at"] for a in alarms.alarms()]


class TonightsPhrases(Base):
    def test_cancel_and_make_it(self):
        self.have(at(8, 30))
        self.assertEqual(self.say("Hey Jarvis, cancel that alarm and make it 840."),
                         "Alarm moved from eight thirty to eight forty today.")
        self.assertEqual(self.times(), [at(8, 40)])

    def test_cancel_and_change_it_to(self):
        self.have(at(8, 30))
        self.assertEqual(self.say("Cancel my alarm and change it to 840."),
                         "Alarm moved from eight thirty to eight forty today.")
        self.assertEqual(self.times(), [at(8, 40)])

    def test_change_my_alarm_to(self):
        self.have(at(8, 30))
        self.assertEqual(self.say("change my alarm to 840."),
                         "Alarm moved from eight thirty to eight forty today.")
        self.assertEqual(self.times(), [at(8, 40)])

    def test_cancel_the_first_alarm(self):
        self.have(at(8, 30), at(9))
        self.assertEqual(self.say("Cancel the first alarm"), "Cancelled your eight thirty today alarm.")
        self.assertEqual(self.times(), [at(9)])

    def test_discord_wording(self):
        self.have(at(8, 30))
        self.assertEqual(self.say("change my alarm to 8:40", "discord"),
                         "Alarm moved from 8:30 AM to 8:40 AM today.")


class Phrasings(Base):
    def check(self, text, expected, start=(8, 30)):
        self.have(at(*start))
        self.say(text)
        self.assertEqual(self.times(), expected, text)

    def test_verbs(self):
        for text in ["move my alarm to 9", "push my alarm to 9", "switch my alarm to 9",
                     "reschedule my alarm for 9", "make my alarm 9", "make that alarm 9 instead",
                     "set my alarm for 9 instead", "change my 8:30 alarm to 9",
                     "move my alarm from 8:30 to 9", "cancel my 8:30 alarm and set one for 9",
                     "set an alarm for 9 and cancel the 8:30 one", "shift the alarm to nine"]:
            with self.subTest(text):
                self.tearDown(), self.setUp()
                self.check(text, [at(9)])

    def test_from_to(self):
        self.check("change my alarm from 8:30 to 8:40", [at(8, 40)])

    def test_instead_of(self):
        self.check("set an alarm for 9 instead of 8:30", [at(9)])

    def test_quarter_to(self):
        self.check("change my alarm to quarter to 9", [at(8, 45)])

    def test_tomorrow(self):
        self.check("move my alarm to 7 tomorrow", [at(7, 0, 1)])

    def test_relative_shifts(self):
        for text, expected in [("push my alarm back 10 minutes", at(8, 40)),
                               ("move my alarm 20 minutes earlier", at(8, 10)),
                               ("delay my alarm by half an hour", at(9)),
                               ("bring my alarm forward an hour", at(7, 30)),
                               ("move my 8:30 alarm up 15 minutes", at(8, 15)),
                               ("change my alarm to 20 minutes from now", at(0, 50))]:
            with self.subTest(text):
                self.tearDown(), self.setUp()
                self.check(text, [expected])

    def test_shift_without_direction_asks(self):
        self.check("move my alarm 10 minutes", [at(8, 30)])
        self.assertIn("Earlier or later", self.say("move my alarm 10 minutes"))

    def test_keeps_the_sound(self):
        self.have(at(8, 30), sound="birds")
        self.say("change my alarm to 9")
        self.assertEqual(alarms.alarms()[0]["sound"], "birds")

    def test_new_sound(self):
        self.have(at(8, 30))
        self.assertIn("with chimes", self.say("change my alarm to 9 with chimes"))
        self.assertEqual(alarms.alarms()[0]["sound"], "chimes")

    def test_soon_adds_minutes(self):
        self.have(at(8, 30))
        self.assertEqual(self.say("change my alarm to 20 minutes from now"),
                         "Alarm moved from eight thirty to twelve fifty today. That's in twenty minutes.")


class SeveralAlarms(Base):
    def setUp(self):
        super().setUp()
        self.have(at(8, 30), at(9))

    def test_first_and_last(self):
        self.say("move my first alarm to 7")
        self.assertEqual(self.times(), [at(7), at(9)])
        self.say("push the last alarm back an hour")
        self.assertEqual(self.times(), [at(7), at(10)])

    def test_by_time(self):
        self.say("change my 9 alarm to 10")
        self.assertEqual(self.times(), [at(8, 30), at(10)])

    def test_asks_which_and_remembers_the_time(self):
        reply = self.say("change my alarm to 840")
        self.assertIn("Which one should I change to eight forty today", reply)
        self.assertEqual(self.times(), [at(8, 30), at(9)])
        self.assertEqual(self.say("the second one"), "Alarm moved from nine o'clock to eight forty today.")
        self.assertEqual(self.times(), [at(8, 30), at(8, 40)])

    def test_answer_that_says_alarm(self):
        self.say("move my alarm to 7")
        self.assertIn("moved from eight thirty to seven", self.say("the first alarm"))

    def test_asks_which_for_a_shift(self):
        self.say("push my alarm back ten minutes")
        self.say("the 8:30 one")
        self.assertEqual(self.times(), [at(8, 40), at(9)])

    def test_unrelated_answer_drops_the_question(self):
        self.say("change my alarm to 840")
        self.assertIsNone(self.say("what's the weather"))
        self.assertEqual(self.times(), [at(8, 30), at(9)])

    def test_no_such_alarm(self):
        self.assertIn("There's no alarm at that time", self.say("change my 7 alarm to 8"))
        self.assertIn("There's no third alarm", self.say("move my third alarm to 8"))
        self.assertEqual(self.times(), [at(8, 30), at(9)])

    def test_cancel_all_and_set(self):
        self.say("cancel all my alarms and set one for 7")
        self.assertEqual(self.times(), [at(7)])

    def test_cancel_by_ordinal(self):
        self.assertEqual(self.say("cancel the second alarm"), "Cancelled your nine o'clock today alarm.")
        self.assertIn("no third alarm", self.say("cancel the third alarm"))


class Safety(Base):
    def test_no_alarms_sets_one(self):
        self.assertEqual(self.say("change my alarm to 840"),
                         "You have no alarm to change, sir, so I've set one for eight forty today.")
        self.assertEqual(self.times(), [at(8, 40)])

    def test_no_alarms_cannot_shift(self):
        self.assertEqual(self.say("push my alarm back 10 minutes"), "You have no alarms to move, sir.")
        self.assertEqual(self.times(), [])

    def test_unparseable_time_touches_nothing(self):
        self.have(at(8, 30))
        for text in ["change my alarm to banana", "cancel my alarm and make it banana",
                     "cancel the 8:30 alarm and set one for whenever", "cancel my alarm and set a new one"]:
            self.assertEqual(self.say(text), "What time should I change it to, sir?", text)
            self.assertEqual(self.times(), [at(8, 30)], text)

    def test_the_time_asked_for_then_moves_it(self):
        self.have(at(8, 30))
        self.say("change my alarm")
        self.assertEqual(self.say("8:40"), "Alarm moved from eight thirty to eight forty today.")

    def test_old_kept_if_adding_fails(self):
        self.have(at(8, 30))
        with mock.patch.object(alarms, "add", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.say("change my alarm to 9")
        self.assertEqual(self.times(), [at(8, 30)])

    def test_same_time_or_existing_time(self):
        self.have(at(8, 30), at(9))
        self.assertIn("already at", self.say("change my 8:30 alarm to 8:30"))
        self.assertIn("already have an alarm at nine", self.say("change my 8:30 alarm to 9"))
        self.assertEqual(self.times(), [at(8, 30), at(9)])

    def test_shift_into_the_past(self):
        self.have(at(1))
        self.assertIn("in the past", self.say("move my alarm 2 hours earlier"))
        self.assertEqual(self.times(), [at(1)])

    def test_heads_up_for_the_new_time(self):
        self.have(at(8, 30))
        event = {"title": "Meeting", "calendar": "Work", "start": at(9), "end": at(10),
                 "location": None, "uid": "m"}
        with mock.patch.object(alarms, "first_event", lambda day: event):
            reply = self.say("change my alarm to 8:50")
        self.assertIn("Alarm moved from eight thirty to eight fifty today. Heads up, sir: your "
                      "Meeting starts at nine o'clock", reply)

    def test_old_alarm_does_not_hide_the_warning(self):
        # the old 8:30 is removed before the check, so the new 8:50 is the day's first alarm
        self.have(at(8, 30))
        event = {"title": "Meeting", "calendar": "Work", "start": at(9), "end": at(10),
                 "location": None, "uid": "m"}
        with mock.patch.object(alarms, "first_event", lambda day: event):
            self.assertIn("Heads up", self.say("move my alarm to 8:50"))


class LeftAlone(Base):
    def test_sound_requests(self):
        self.have(at(8, 30))
        self.assertIn("chimes from now on", self.say("change my alarm sound to chimes"))
        self.assertIn("chimes from now on", self.say("switch my alarms to chimes"))
        self.assertEqual(self.times(), [at(8, 30)])

    def test_plain_cancel(self):
        self.have(at(8, 30))
        self.assertEqual(self.say("cancel my alarm"), "Cancelled your eight thirty today alarm.")
        self.have(at(8, 30), at(9))
        self.assertEqual(self.say("cancel my 8:30 alarm"), "Cancelled your eight thirty today alarm.")
        self.assertEqual(self.times(), [at(9)])

    def test_plain_set_and_list(self):
        self.have(at(8, 30))
        self.assertEqual(self.say("set an alarm for 9"), "Alarm set for nine o'clock today.")
        self.assertEqual(self.times(), [at(8, 30), at(9)])
        self.assertIn("You have two alarms", self.say("what alarms do I have"))

    def test_messages_mentioning_alarms(self):
        self.have(at(8, 30))
        self.assertIsNone(self.say("tell Hyde to change my alarm to 9"))
        self.assertIsNone(self.say("text mom that my alarm moved to 9"))
        self.assertEqual(self.times(), [at(8, 30)])

    def test_questions_about_changes(self):
        self.have(at(8, 30))
        self.assertIsNot(self.say("what happens if I change my alarm"), None)
        self.assertEqual(self.times(), [at(8, 30)])

    def test_snooze_and_stop(self):
        self.assertEqual(self.say("snooze my alarm"), "Nothing's ringing, sir.")
        self.assertIsNone(self.say("what's the time"))


class OnlyWhenToldTo(Base):
    """A change word somewhere in the sentence isn't a command to change the alarm."""

    KEEP = [
        "don't change my alarm to 9",
        'do not cancel my alarm',
        "don't cancel my alarm",
        'should I change my alarm to 9?',
        'what time is my alarm, I might change it to 9',
        'cancel my alarm and set a timer for 10 minutes',
        'turn off my alarm and remind me at 3 to call mom',
        'move my meeting to 3 and keep my alarm',
        'change the alarm volume to 50',
        'never move my alarm',
        "I don't want to change my alarm to 9",
        "I don't want you to cancel my alarm",
        "please don't turn off my alarm",
        "don't delete my alarm",
        "don't touch my alarm",
        'leave my alarm at 8:30',
        'keep my alarm',
        'do you think I should move my alarm to 9',
        'what if I changed my alarm to 9',
        'I was thinking of moving my alarm to 9',
        'did you change my alarm to 9?',
        'move my meeting to 3 and tell me when my alarm is',
        'push my dentist appointment to 4, not my alarm',
        'cancel my 10 minute timer, not the alarm',
        'cancel the meeting at 3, the alarm is fine',
        'why did you move my alarm to 9',
        "I'm not changing my alarm to 9",
        'turn off the lights and check my alarm',
        "don't push my alarm back 10 minutes",
        "don't set an alarm for 9",
        'how do I cancel an alarm',
        'is it possible my alarm got moved to 9',
        'cancel my alarm and start a 10 minute timer',
        'I might cancel my alarm',
        'change the meeting to 3, my alarm stays',
        "no, don't move it, the alarm is fine",
        "I won't need you to move my alarm",
        'please do not push back my alarm',
        'never cancel my alarms',
        'shall we move the alarm to 9',
        'when did I change my alarm',
        'maybe I should move my alarm to 9',
        'move my interview to 2 and leave the alarm',
        "pause the music and don't touch the alarm",
        'set a timer for 20 minutes and cancel the alarm',
        'is my alarm cancelled',
        'why was my alarm moved',
        'change the lights to blue when my alarm goes off',
        "I can't change my alarm to 9 can I",
        'could you not cancel my alarm',
        'I wonder if I should cancel my alarm',
        'move my exam review to 4, alarm stays at 8:30',
        'without changing my alarm, what time is it',
        'add milk to my list and change nothing about the alarm',
        'turn the music off but not my alarm',
    ]
    ADD = [
        ('set an alarm for 5 for my shift', '05:00'),
        ('wake me at 5 for my shift', '05:00'),
        ('set an alarm for 7 to move my car', '07:00'),
        ('set my alarm for 7', '07:00'),
        ('set the alarm for 9', '09:00'),
        ('wake me up at 7 so I can update my laptop', '07:00'),
        ('set an alarm for 7 to switch the laundry', '07:00'),
        ('set another alarm for 9', '09:00'),
        ('set an alarm for 6 to bring the bins out', '06:00'),
        ('also set an alarm for 9', '09:00'),
        ('wake me at 7 I need to push code', '07:00'),
        ("don't forget to set an alarm for 7", '07:00'),
        ('set an alarm for 9, I have a meeting', '09:00'),
        ('can you set an alarm for 7', '07:00'),
        ('wake me up at 6 to change the oil', '06:00'),
        ('set an alarm for 7:15 to pull the turkey out', '07:15'),
        ('please set an alarm for 6 to switch classes', '06:00'),
        ('wake me at 9 to delay the delivery', '09:00'),
        ('create an alarm for 5 so I can adjust the heat', '05:00'),
    ]
    MOVE = [
        ('Hey Jarvis, cancel that alarm and make it 840.', '08:40'),
        ('Cancel my alarm and change it to 840.', '08:40'),
        ('change my alarm to 840.', '08:40'),
        ('Jarvis, change my alarm to 8:40', '08:40'),
        ('can you change my alarm to 840', '08:40'),
        ('can I change my alarm to 9', '09:00'),
        ('actually make my alarm 8:45', '08:45'),
        ('push my alarm back 10 minutes', '08:40'),
        ('push back my alarm 10 minutes', '08:40'),
        ('move my 8:30 alarm to nine', '09:00'),
        ('move my alarm from 8:30 to 9', '09:00'),
        ('change the alarm to quarter to nine', '08:45'),
        ('reschedule my alarm for 9', '09:00'),
        ('switch my alarm to 7', '07:00'),
        ('change my morning alarm to 7', '07:00'),
        ('change the time of my alarm to 7', '07:00'),
        ('move the first alarm to 9', '09:00'),
        ('cancel my alarm and set one for 9', '09:00'),
        ('cancel my alarm and wake me at 9', '09:00'),
        ('set an alarm for 9 and cancel the 8:30 one', '09:00'),
        ('wake me at 9 instead', '09:00'),
        ('set an alarm for 9 instead', '09:00'),
        ('bring my alarm forward half an hour', '08:00'),
        ('change my alarm to 9, I have a meeting at 10', '09:00'),
        ('never mind that, change my alarm to 9', '09:00'),
        ('delay my alarm by 15 minutes', '08:45'),
        ("change tomorrow's alarm to 9", '09:00'),
        ('change my alarm to 9 not 8:30', '09:00'),
        ("don't forget to change my alarm to 9", '09:00'),
        ('replace my alarm with 9', '09:00'),
        ('wake me up 30 minutes earlier', '08:00'),
        ('move my alarm to 10 before my meeting', '10:00'),
        ('Jarvis, could you push my alarm to 9', '09:00'),
        ('please move that alarm to 7:45', '07:45'),
        ('update my alarm to 6', '06:00'),
        ('bump my alarm back 5 minutes', '08:35'),
        ('okay change it to 9, the alarm', '09:00'),
        ('cancel the 8:30 alarm and make a new one at 9', '09:00'),
        ('alter my alarm to 10', '10:00'),
        ('change my alarm to half past nine', '09:30'),
        ('move my alarm an hour later', '09:30'),
        ('switch the 8:30 alarm to 8:50', '08:50'),
        ('postpone my alarm by 20 minutes', '08:50'),
        ('change alarm to 840', '08:40'),
    ]
    CANCEL = [
        'cancel my alarm',
        "cancel my alarm, I'm up",
        'switch off my alarm at 8:30',
        'turn off my alarm',
        "I don't need my alarm",
        'delete all alarms',
        'get rid of my alarm',
        'cancel my alarm, I have a meeting',
        'stop my alarm',
        'please cancel the alarm',
        'clear my alarms',
        'disable the 8:30 alarm',
        'kill the alarm',
    ]

    def after(self, text):
        alarms.remove({a["id"] for a in alarms.alarms()})
        alarms.drop_pending()
        self.have(at(8, 30))
        self.say(text)
        return sorted(t.strftime("%H:%M") for t in self.times())

    def test_left_alone(self):
        for text in self.KEEP:
            with self.subTest(text):
                self.assertEqual(self.after(text), ["08:30"])

    def test_setting_only_adds(self):
        for text, new in self.ADD:
            with self.subTest(text):
                self.assertEqual(self.after(text), sorted(["08:30", new]))

    def test_changes_still_change(self):
        for text, new in self.MOVE:
            with self.subTest(text):
                self.assertEqual(self.after(text), [new])

    def test_cancels_still_cancel(self):
        for text in self.CANCEL:
            with self.subTest(text):
                self.assertEqual(self.after(text), [])

    def test_no_as_the_answer_to_which_one(self):
        self.have(at(8, 30), at(9))
        self.assertIn("Which one", self.say("change my alarm to 7"))
        self.say("don't change the first one")
        self.assertEqual(self.times(), [at(8, 30), at(9)])


if __name__ == "__main__":
    unittest.main()
