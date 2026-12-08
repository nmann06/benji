"""Do not disturb: Benji still answers what the owner asks, but says nothing it starts itself.
And get_time_in, with Vancouver pinned to UTC-7.

Usage: python -m unittest tests.test_dnd (says nothing; the speaker, Discord and Claude are faked)
"""

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from benji import alerts, mcp_server, notify, tools, voice
from benji.tools import clock, dnd


class Dnd(unittest.TestCase):
    """dnd.active() faked on or off; the speaker and Discord recorded."""

    def setUp(self):
        self.spoken, self.posted = [], []
        patches = [mock.patch.object(voice.tts, "speak", side_effect=self.spoken.append),
                   mock.patch.object(voice.spotify, "duck"),
                   mock.patch.object(voice.notify, "post", side_effect=self.posted.append)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(setattr, voice, "_alert_until", voice._alert_until)

    def dnd(self, on):
        p = mock.patch.object(dnd, "active", return_value=on)
        p.start()
        self.addCleanup(p.stop)


class Alerts(Dnd):
    def test_alerts_posted_not_spoken(self):
        self.dnd(True)
        voice.say("Sir, your tea timer is done.")
        self.assertEqual(self.spoken, [])
        self.assertEqual(self.posted, ["\U0001f515 Sir, your tea timer is done."])

    def test_answers_still_spoken(self):
        self.dnd(True)
        voice.say("It's nine degrees, sir.", answer=True)
        self.assertEqual(self.spoken, ["It's nine degrees, sir."])
        self.assertEqual(self.posted, [])

    def test_alerts_spoken_when_off(self):
        self.dnd(False)
        voice.say("Sir, your tea timer is done.")
        self.assertEqual(self.spoken, ["Sir, your tea timer is done."])

    def test_queued_for_the_voice_loop_once_running(self):
        """So the voice loop says it, listening for stop."""
        self.dnd(False)
        with mock.patch.object(voice, "_wake", object()), \
                mock.patch.object(voice, "_alerts", voice.queue.Queue()), \
                mock.patch.object(voice, "_speak", return_value=(0.0, True)) as speak:
            voice.say("Sir, a reminder: lab report due tonight.")
            self.assertEqual(self.spoken, [])
            mic = mock.Mock()
            self.assertTrue(voice._speak_alerts(mic))  # stopped
            speak.assert_called_once_with(mic, ["Sir, a reminder: lab report due tonight."])
            self.assertTrue(voice._alerts.empty())


class Terminal(unittest.TestCase):
    """`benji -a`: the reply is queued on the answer channel; a plain alert isn't."""

    def setUp(self):
        patch = mock.patch.object(alerts, "_queue", alerts.queue.Queue())
        patch.start()
        self.addCleanup(patch.stop)

    def test_alert_goes_on_the_voice_channel(self):
        alerts.say("Claude Code is finished in benji.")
        self.assertEqual(alerts._queue.get_nowait(), ("voice", "Claude Code is finished in benji."))

    def test_aloud_reply_goes_on_the_answer_channel(self):
        brain = mock.Mock()
        brain.ask.return_value = "Nine degrees and cloudy."
        conn = mock.MagicMock()
        with mock.patch.object(alerts.llm, "Brain", return_value=brain), \
                mock.patch.dict(alerts._brains, clear=True):
            alerts._answer(conn, "what's the weather", aloud=True)
        self.assertEqual(alerts._queue.get_nowait(), ("voice-answer", "Nine degrees and cloudy."))
        sent = json.loads(conn.sendall.call_args[0][0])
        self.assertEqual(sent, {"reply": "Nine degrees and cloudy."})

    def test_answer_channel_reaches_voice_say(self):
        said = []
        with mock.patch.dict(notify._sinks, {"voice-answer": lambda t: said.append(t)},
                             clear=True):
            notify.send("voice-answer", "Nine degrees.")
        self.assertEqual(said, ["Nine degrees."])


class TellOwner(unittest.TestCase):
    def test_says_it_was_posted_in_dnd(self):
        with mock.patch.object(mcp_server.alerts, "say") as say, \
                mock.patch.dict(notify._sinks, {"voice": lambda t: None}, clear=True), \
                mock.patch.object(dnd, "active", return_value=True):
            reply = mcp_server._tell("The build passed.", aloud=True)
        say.assert_called_once_with("The build passed.")
        self.assertIn("Do not disturb is on", reply)

    def test_says_it_will_speak_otherwise(self):
        with mock.patch.object(mcp_server.alerts, "say"), \
                mock.patch.dict(notify._sinks, {"voice": lambda t: None}, clear=True), \
                mock.patch.object(dnd, "active", return_value=False):
            self.assertEqual(mcp_server._tell("The build passed.", aloud=True),
                             "Benji will say it now.")


class SayPlease(Dnd):
    def test_never_in_dnd(self):
        self.dnd(True)
        with mock.patch.object(voice, "_please_tests_left", return_value=5), \
                mock.patch.object(voice.random, "random", return_value=0.0):
            self.assertFalse(voice._please_roll("turn on the lights"))

    def test_still_rolls_when_off(self):
        self.dnd(False)
        with mock.patch.object(voice, "_please_tests_left", return_value=0), \
                mock.patch.object(voice.random, "random", return_value=0.0):
            self.assertTrue(voice._please_roll("turn on the lights"))


class Wording(unittest.TestCase):
    """What Claude and the owner are told matches: answers go on, only Benji's own talk stops."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(dnd, "STATE", Path(self.tmp.name) / "dnd.json")
        patch.start()
        self.addCleanup(patch.stop)

    def test_tool_description_says_it_still_answers(self):
        (schema,) = [s for s in tools.SCHEMAS if s["name"] == "do_not_disturb"]
        self.assertIn("still answers everything the owner asks", schema["description"])
        self.assertIn("Never stay quiet", schema["description"])

    def test_turning_it_on_says_answers_go_on(self):
        self.assertEqual(dnd.set_dnd(True), "Do not disturb is on. I'll still answer you, but "
                                            "alerts go to Discord.")
        self.assertTrue(dnd.active())
        self.assertEqual(dnd.set_dnd(False), "Do not disturb is off, sir.")


class TimeIn(unittest.TestCase):
    WINTER = datetime(2026, 11, 11, 20, 30, tzinfo=clock.TZ)  # Ontario on standard time
    SUMMER = datetime(2026, 7, 1, 12, 0, tzinfo=clock.TZ)

    def test_vancouver_two_hours_behind_in_winter(self):
        self.assertEqual(clock.get_time_in("America/Vancouver", now=self.WINTER),
                         "Wednesday 11 November 2026, 06:30 PM in America/Vancouver: "
                         "2 hours behind Kingston.")

    def test_vancouver_three_hours_behind_in_summer(self):
        self.assertIn("09:00 AM", clock.get_time_in("America/Vancouver", now=self.SUMMER))
        self.assertIn("3 hours behind", clock.get_time_in("America/Vancouver", now=self.SUMMER))

    def test_other_zones_from_tzdata(self):
        self.assertIn("5 hours ahead of Kingston", clock.get_time_in("Europe/London", now=self.WINTER))
        self.assertIn("10.5 hours ahead", clock.get_time_in("Asia/Kolkata", now=self.WINTER))
        self.assertIn("the same as Kingston", clock.get_time_in("America/Toronto", now=self.WINTER))
        self.assertIn("1 hour behind", clock.get_time_in("America/Chicago", now=self.WINTER))
        # Manitoba went to permanent UTC-5 on 31 October 2026 (tzdata 2026e): no longer behind.
        self.assertIn("the same as Kingston", clock.get_time_in("America/Winnipeg", now=self.WINTER))

    def test_unknown_zone(self):
        with self.assertRaises(ValueError):
            clock.get_time_in("Middle/Earth", now=self.WINTER)

    def test_registered_as_a_tool(self):
        self.assertIs(tools.REGISTRY["get_time_in"], clock.get_time_in)
        self.assertEqual(tools.run("get_time_in", {"time_zone": "Mars/Olympus"})[1], True)


if __name__ == "__main__":
    unittest.main()
