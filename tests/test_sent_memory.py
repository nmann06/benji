"""Benji's memory: what it sends unprompted, what was said on the other channels and before a
restart, all shown to each conversation. Also a bare "stop" ("Okay."), habit reports ticked
without Claude ("Checked."), and only the owner's own email attachments being saved.

Usage: python -m unittest tests.test_sent_memory
"""

import unittest
from datetime import datetime, timedelta
from unittest import mock

from benji import learn, llm, notify, voice
from benji.tools import dnd, gmail, tracker


class Sent(unittest.TestCase):
    def setUp(self):
        self.posted = []
        for p in [mock.patch.dict(notify._sinks, {"voice": self.posted.append,
                                                  "discord": self.posted.append}, clear=True),
                  mock.patch.object(notify, "_sent", notify.collections.deque(maxlen=notify.SENT_KEEP)),
                  mock.patch.object(notify, "SENT_FILE", notify.SENT_FILE.with_name(f"sent-{id(self)}.jsonl")),
                  mock.patch.object(dnd, "active", lambda: False),
                  mock.patch.object(llm.anthropic, "Anthropic")]:
            p.start()
            self.addCleanup(p.stop)
        self.brain = llm.Brain("discord")

    def test_reminders_and_alerts_shown_once(self):
        notify.post("⏰ **ELEC 343 lab** is tomorrow at 9:30")
        notify.send("voice", "Sir, your tea timer is done.")
        shown = self.brain._unprompted()
        self.assertIn("posted in #benji: ⏰ **ELEC 343 lab** is tomorrow at 9:30", shown)
        self.assertIn("said aloud: Sir, your tea timer is done.", shown)
        self.assertEqual(self.brain._unprompted(), "")  # already in that turn's note
        notify.post("🔋 The laptop is on battery (80%).")
        self.assertIn("battery", self.brain._unprompted())

    def test_kept_across_a_restart(self):
        notify.post("⏰ **ELEC 343 lab** is tomorrow at 9:30")
        with mock.patch.object(notify, "_sent", None):  # a restart: read back from the file
            self.assertIn("ELEC 343 lab", llm.Brain("discord")._unprompted())

    def test_own_tools_records_and_terminal_answers_left_out(self):
        token = notify.source.set(id(self.brain))
        notify.record("📅 Added to Calendar: dentist")  # its own tool, during its turn
        notify.source.reset(token)
        notify.send("voice-answer", "It's nine degrees.")  # `benji -a`: the terminal has it
        self.assertEqual(self.brain._unprompted(), "")
        other = llm.Brain("voice")
        self.assertIn("dentist", other._unprompted())

    def test_do_not_disturb_logged_once_as_posted(self):
        with mock.patch.object(dnd, "active", lambda: True):
            notify.send("voice", "Sir, a reminder.")
        self.assertEqual(self.brain._unprompted(), "")  # voice posts it instead, logged then
        notify.post("🔕 Sir, a reminder.")
        self.assertIn("posted in #benji: 🔕", self.brain._unprompted())


class Stop(unittest.TestCase):
    def test_bare_stops(self):
        for text in ["Stop", "Benji stop", "To Benji, stop.", "Stop, dude. Stop.", "Okay, stop it please"]:
            self.assertTrue(voice.is_stop(text), text)

    def test_requests_go_on(self):
        for text in ["stop the music", "stop the timer", "stop by the store", "never mind"]:
            self.assertFalse(voice.is_stop(text), text)


class Exchanges(unittest.TestCase):
    def setUp(self):
        for p in [mock.patch.object(learn, "_feed", []), mock.patch.object(learn, "_feed_n", 0),
                  mock.patch.object(llm.anthropic, "Anthropic")]:
            p.start()
            self.addCleanup(p.stop)

    def log(self, channel, heard, reply, hours_ago=0):
        learn.log_exchange(channel, heard, reply, [reply], [])
        if hours_ago:
            learn._feed[-1]["time"] = (datetime.now() - timedelta(hours=hours_ago)).isoformat()

    def test_a_new_conversation_starts_with_its_channel_s_recent_exchanges(self):
        self.log("voice", "What's on tomorrow?", "Two classes, first at nine thirty.")
        self.log("voice", "Old question", "Old answer", hours_ago=30)
        self.log("discord", "Hi", "Hello, sir.")
        brain = llm.Brain("voice")
        said = [m["content"] for m in brain._messages() if m["role"] != "system"]
        self.assertEqual(said, ["What's on tomorrow?", "Two classes, first at nine thirty."])

    def test_other_channels_shown_once(self):
        brain = llm.Brain("discord")
        brain._others()  # what came before it is in its own history or too old to matter
        self.log("voice", "Lights off", "Lights off, sir.")
        self.log("discord", "own", "own reply")
        shown = brain._others()
        self.assertIn("by voice: the owner: 'Lights off'; you: 'Lights off, sir.'", shown)
        self.assertNotIn("own reply", shown)
        self.assertEqual(brain._others(), "")

    def test_local_answers_are_remembered_and_logged(self):
        brain = llm.Brain("voice")
        brain.remember("I made my bed", "Checked.")
        self.assertEqual(brain._messages()[-1], {"role": "assistant", "content": "Checked."})
        self.assertTrue(learn._feed[-1]["local"])
        self.assertIn("Checked.", llm.Brain("discord")._others())


GOALS = ["study lecture 1", "study lecture 2", "extra lectures", "take supplements", "read 10 min",
         "10 min chinese", "no outstanding emails", "bed before 12:30", "2L water", "wash face",
         "make bed", "wear retainer", "stare at wall 20min", "gym", "see friends", "cardio"]


class Habits(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(tracker, "_goal_names", lambda: GOALS)
        p.start()
        self.addCleanup(p.stop)

    def test_plain_reports(self):
        for text, goals in [("I washed my face", ["wash face"]), ("i made mmy bed", ["make bed"]),
                            ("Okay, I washed my face and made my bed", ["wash face", "make bed"]),
                            ("I took my supplements", ["take supplements"]),
                            ("I went to the gym", ["gym"]), ("I drank 2L of water", ["2L water"]),
                            ("I've read for 10 minutes", ["read 10 min"]),
                            ("I stared at the wall for 20 minutes", ["stare at wall 20min"])]:
            self.assertEqual(tracker.reported_goals(text), goals, text)

    def test_anything_else_goes_to_claude(self):
        for text in ["I made my bed yesterday", "I didn't make my bed", "I made a mistake",
                     "I need to wash my face", "I read the email", "I did cardio at the gym",
                     "I studied 2 lectures", "I went to bed", "I did 10 minutes", "what's the weather"]:
            self.assertIsNone(tracker.reported_goals(text), text)

    def test_ticked_and_checked(self):
        with mock.patch.object(tracker, "tick") as tick:
            self.assertEqual(tracker.local_reply("I washed my face"), "Checked.")
        tick.assert_called_once_with(["wash face"])

    def test_tracker_down_goes_to_claude(self):
        with mock.patch.object(tracker, "tick", side_effect=OSError("offline")):
            self.assertIsNone(tracker.local_reply("I washed my face"))


class OwnEmail(unittest.TestCase):
    GOOGLE = ("mx.google.com; dkim=pass header.i=@queensu.ca header.s=selector1; "
              "spf=pass smtp.mailfrom=queensu.ca; dmarc=pass (p=NONE) header.from=queensu.ca")

    def setUp(self):
        p = mock.patch.object(gmail.config, "OWNER_EMAILS", ["24xw19@queensu.ca", "@nathanielmann.ca"])
        p.start()
        self.addCleanup(p.stop)

    def test_sent_from_the_account(self):
        self.assertTrue(gmail._owners(True, "anyone@example.com", [], "mx.google.com"))

    def test_owner_address_verified_by_gmail(self):
        self.assertTrue(gmail._owners(False, "24xw19@queensu.ca", [self.GOOGLE], "mx.google.com"))
        signed = "mx.google.com; dkim=pass header.i=@nathanielmann.ca header.s=resend; spf=softfail"
        self.assertTrue(gmail._owners(False, "games@nathanielmann.ca", [signed], "mx.google.com"))

    def test_forged_from_line(self):
        self.assertFalse(gmail._owners(False, "24xw19@queensu.ca", [], "mx.google.com"))
        forged = "mx.evil.com; dmarc=pass header.from=queensu.ca"  # not Gmail's own header
        self.assertFalse(gmail._owners(False, "24xw19@queensu.ca", [forged], "mx.google.com"))
        failed = "mx.google.com; dkim=none; spf=fail; dmarc=fail header.from=queensu.ca"
        self.assertFalse(gmail._owners(False, "24xw19@queensu.ca", [failed, self.GOOGLE], "mx.google.com"))

    def test_someone_else(self):
        other = self.GOOGLE.replace("queensu.ca", "example.com")
        self.assertFalse(gmail._owners(False, "prof@example.com", [other], "mx.google.com"))

    def test_attachments_of_someone_else_s_email_are_not_saved(self):
        email = ({"from": "Prof <prof@example.com>"}, "", [("a.pdf", 10, lambda: b"x", "")], False)
        with mock.patch.object(gmail, "_email", return_value=email):
            self.assertIn("only attachments in the owner's own emails", gmail.save_email_attachment("1", ""))


if __name__ == "__main__":
    unittest.main()
