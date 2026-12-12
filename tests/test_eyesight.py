"""Eyesight mode: the phrases, toggling, the 20-minute timing, do not disturb turning it off, the
carry-over across a restart, and that nothing is ever posted to Discord.

Usage: python -m unittest tests.test_eyesight (says nothing: the clock, speaker and Discord are
fake, and the state goes to a temporary folder)
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from benji import alarms, config, eyesight, notify, voice
from benji.tools import dnd

START = 1_000_000.0
MIN = 60.0


class Fake(unittest.TestCase):
    """The state file in a temp folder, do not disturb and alarms faked, voice and Discord
    recorded."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dnd_on, self.ringing = False, False
        self.spoken, self.posted = [], []
        patches = [mock.patch.object(eyesight, "STATE", Path(folder.name) / "eyesight.json"),
                   mock.patch.object(config, "EYESIGHT_MINUTES", 20),
                   mock.patch.object(dnd, "active", side_effect=lambda: self.dnd_on),
                   mock.patch.object(alarms, "ringing", side_effect=lambda: self.ringing),
                   mock.patch.dict(notify._sinks, {}, clear=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        notify.register("discord", self.posted.append)
        notify.register(eyesight.SINK, self.spoken.append)

    def say(self, text, at=START):
        return eyesight.local_reply(text, "voice", now=at)


class Phrases(unittest.TestCase):
    def test_on(self):
        for text in ["Eyesight", "eyesight mode", "Eyesight.", "Eye sight", "I sight", "Eyesight mode.",
                     "20 20 20", "twenty twenty twenty", "20-20-20", "2020 20", "Twenty-twenty-twenty.",
                     "Hey Benji, eyesight", "turn on eyesight", "Turn on eyesight mode",
                     "start eyesight mode", "enable eyesight", "eyesight mode on", "eyesight on",
                     "turn eyesight mode on", "start 20 20 20", "turn on 20 20 20", "enable twenty "
                     "twenty twenty", "please start eyesight mode", "turn on the eyesight mode"]:
            self.assertIn(eyesight.request(text), ("on", "toggle"), text)
        for text in ["turn on eyesight", "start eyesight mode", "eyesight on", "enable 20 20 20"]:
            self.assertEqual(eyesight.request(text), "on", text)
        for text in ["eyesight", "Eyesight mode.", "20 20 20", "Eye sight", "I sight", "2020 20",
                     "Benji, I say it.", "I say it"]:  # Whisper's "I say it" (2026-12-11)
            self.assertEqual(eyesight.request(text), "toggle", text)
        self.assertEqual(eyesight.request("turn on I say it"), "on")

    def test_off(self):
        for text in ["eyesight off", "stop eyesight", "turn off eyesight", "Turn off eyesight mode.",
                     "disable 20 20 20", "eyesight mode off", "stop eyesight mode", "turn eyesight off",
                     "Hey Benji, stop eyesight", "end eyesight mode", "turn off 20-20-20",
                     "eye sight off", "stop twenty twenty twenty"]:
            self.assertEqual(eyesight.request(text), "off", text)

    def test_status(self):
        for text in ["is eyesight mode on?", "Is eyesight on", "is 20 20 20 on", "eyesight status"]:
            self.assertEqual(eyesight.request(text), "status", text)

    def test_other_sentences_go_to_claude(self):
        for text in ["my eyesight is bad", "what is eyesight mode", "how does eyesight mode work",
                     "tell me about the 20 20 20 rule", "set an alarm for 20 minutes", "stop",
                     "turn off the lights", "eyesight is important", "set a timer for 20 20",
                     "do not disturb", "can you explain eyesight mode", "I sight a bird",
                     "20 minutes", "what's twenty twenty vision", "I say it's fine",
                     "what do I say it to"]:
            self.assertIsNone(eyesight.request(text), text)


class Toggling(Fake):
    def test_on_and_off(self):
        self.assertEqual(self.say("eyesight mode"), "Eyesight mode on, every twenty minutes, sir.")
        self.assertTrue(eyesight.active())
        self.assertEqual(self.say("eyesight"), "Eyesight mode off.")
        self.assertFalse(eyesight.active())

    def test_explicit_phrases(self):
        self.say("turn on eyesight")
        self.assertEqual(self.say("turn on eyesight"), "Eyesight mode on, every twenty minutes, sir.")
        self.assertTrue(eyesight.active())
        self.assertEqual(self.say("stop eyesight"), "Eyesight mode off.")
        self.assertEqual(self.say("disable 20 20 20"), "Eyesight mode off.")
        self.assertFalse(eyesight.active())

    def test_turning_on_again_keeps_the_start(self):
        self.say("eyesight on", START)
        self.say("eyesight on", START + 5 * MIN)
        self.assertEqual(eyesight._load()["start"], START)

    def test_a_question_never_toggles(self):
        self.assertEqual(self.say("is eyesight mode on?"), "Eyesight mode is off, sir.")
        self.assertFalse(eyesight.active())
        self.say("eyesight on")
        self.assertEqual(self.say("is eyesight mode on?"),
                         "Eyesight mode is on, every twenty minutes, sir.")
        self.assertTrue(eyesight.active())
        self.assertIsNone(self.say("my eyesight is bad"))
        self.assertTrue(eyesight.active())

    def test_the_interval_is_a_setting(self):
        with mock.patch.object(config, "EYESIGHT_MINUTES", 30):
            self.assertEqual(self.say("eyesight on"), "Eyesight mode on, every thirty minutes, sir.")
            self.assertEqual(eyesight.interval(), 1800)
        with mock.patch.object(config, "EYESIGHT_MINUTES", 1):
            self.assertEqual(self.say("eyesight mode"), "Eyesight mode off.")
            self.assertEqual(self.say("eyesight mode"), "Eyesight mode on, every minute, sir.")

    def test_discord_reply_uses_digits(self):
        self.assertEqual(eyesight.local_reply("eyesight", "discord", now=START),
                         "Eyesight mode on, every 20 minutes, sir.")

    def test_not_turned_on_during_do_not_disturb(self):
        self.dnd_on = True
        self.assertIn("Do not disturb is on", self.say("eyesight"))
        self.assertFalse(eyesight.active())


class Timing(Fake):
    def test_every_twenty_minutes_from_when_it_was_turned_on(self):
        self.say("eyesight", START)
        self.assertFalse(eyesight.tick(START + 19 * MIN + 59))
        self.assertEqual(self.spoken, [])
        self.assertTrue(eyesight.tick(START + 20 * MIN + 1))
        self.assertFalse(eyesight.tick(START + 20 * MIN + 2))  # once per interval
        self.assertFalse(eyesight.tick(START + 39 * MIN))
        self.assertTrue(eyesight.tick(START + 40 * MIN))
        self.assertTrue(eyesight.tick(START + 60 * MIN + 30))
        self.assertEqual(self.spoken, ["Eyesight."] * 3)

    def test_nothing_while_off(self):
        self.assertFalse(eyesight.tick(START + 20 * MIN))
        self.say("eyesight", START)
        self.say("eyesight", START + 5 * MIN)  # toggled off
        self.assertFalse(eyesight.tick(START + 40 * MIN))
        self.assertEqual(self.spoken, [])

    def test_turned_on_again_restarts_the_count(self):
        self.say("eyesight on", START)
        self.say("eyesight off", START + 5 * MIN)
        self.say("eyesight on", START + 10 * MIN)
        self.assertFalse(eyesight.tick(START + 20 * MIN))
        self.assertTrue(eyesight.tick(START + 30 * MIN))

    def test_the_interval_setting(self):
        with mock.patch.object(config, "EYESIGHT_MINUTES", 5):
            self.say("eyesight on", START)
            self.assertFalse(eyesight.tick(START + 4 * MIN))
            self.assertTrue(eyesight.tick(START + 5 * MIN))
            self.assertTrue(eyesight.tick(START + 10 * MIN))

    def test_skipped_while_an_alarm_rings_and_not_queued(self):
        self.say("eyesight", START)
        self.ringing = True
        self.assertFalse(eyesight.tick(START + 20 * MIN))
        self.ringing = False
        self.assertFalse(eyesight.tick(START + 20 * MIN + 5))  # not made up afterwards
        self.assertEqual(self.spoken, [])
        self.assertTrue(eyesight.tick(START + 40 * MIN))  # the next one is on time

    def test_says_just_eyesight(self):
        self.say("eyesight", START)
        eyesight.tick(START + 20 * MIN)
        self.assertEqual(self.spoken, ["Eyesight."])


class DoNotDisturb(Fake):
    def test_turns_the_mode_off(self):
        self.say("eyesight", START)
        self.dnd_on = True
        self.assertFalse(eyesight.tick(START + 20 * MIN))
        self.assertFalse(eyesight.active())
        self.assertEqual(self.spoken + self.posted, [])
        self.dnd_on = False  # and it stays off afterwards
        self.assertFalse(eyesight.tick(START + 40 * MIN))
        self.assertEqual(self.spoken + self.posted, [])

    def test_off_before_the_first_reminder_is_due(self):
        self.say("eyesight", START)
        self.dnd_on = True
        eyesight.tick(START + 2 * MIN)
        self.assertFalse(eyesight.active())


class Restart(Fake):
    def test_carries_on_with_the_same_rhythm(self):
        self.say("eyesight", START)
        self.assertTrue(eyesight.tick(START + 20 * MIN))
        # A restart: nothing in memory but the file.
        self.assertTrue(eyesight.active())
        self.assertFalse(eyesight.tick(START + 20 * MIN + 10))  # not said twice
        self.assertFalse(eyesight.tick(START + 35 * MIN))
        self.assertTrue(eyesight.tick(START + 40 * MIN + 3))  # still on the 20-minute grid

    def test_a_reminder_missed_while_off_is_skipped_not_said_late(self):
        self.say("eyesight", START)
        self.assertFalse(eyesight.tick(START + 27 * MIN))  # Benji was down at 20
        self.assertEqual(self.spoken, [])
        self.assertTrue(eyesight.tick(START + 40 * MIN))

    def test_state_file(self):
        self.say("eyesight", START)
        self.assertEqual(eyesight._load(), {"on": True, "start": START, "last": 0.0})
        eyesight.STATE.write_text("not json")
        self.assertFalse(eyesight.active())


class NoDiscord(Fake):
    def test_never_posted(self):
        self.say("eyesight", START)
        for minutes in range(1, 100):
            eyesight.tick(START + minutes * MIN)
        self.assertEqual(self.spoken.count("Eyesight."), 4)
        self.assertEqual(self.posted, [])

    def test_voice_off_means_skipped_not_sent_to_discord(self):
        notify._sinks.pop(eyesight.SINK)  # only Discord is running
        self.say("eyesight", START)
        self.assertFalse(eyesight.tick(START + 20 * MIN))
        self.assertEqual(self.posted, [])


class Voice(unittest.TestCase):
    """voice.say's drop_in_dnd, the way the reminder is sent."""

    def setUp(self):
        self.posted = []
        patches = [mock.patch.object(voice.notify, "post", side_effect=self.posted.append),
                   mock.patch.object(voice.spotify, "duck"),
                   mock.patch.object(voice, "_wake", object()),
                   mock.patch.object(voice, "_alerts", voice.queue.Queue())]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_dropped_not_posted_under_do_not_disturb(self):
        with mock.patch.object(dnd, "active", return_value=True):
            voice.say("Eyesight.", drop_in_dnd=True)
        self.assertEqual(self.posted, [])
        self.assertTrue(voice._alerts.empty())

    def test_other_alerts_are_still_posted(self):
        with mock.patch.object(dnd, "active", return_value=True):
            voice.say("Your tea timer is done.")
        self.assertEqual(len(self.posted), 1)

    def test_queued_for_the_voice_loop(self):
        with mock.patch.object(dnd, "active", return_value=False):
            voice.say("Eyesight.", drop_in_dnd=True)
        self.assertEqual(voice._alerts.get_nowait(), "Eyesight.")


if __name__ == "__main__":
    unittest.main()
