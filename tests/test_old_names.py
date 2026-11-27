"""Jarvis, Benji's name before the rename, still works where the owner or old data uses it.

Usage: python -m unittest tests.test_old_names
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from benji import discord_bot, project, voice
from benji.tools import spotify


class OldNames(unittest.TestCase):
    def test_both_names_wake_and_address(self):
        for text in ["Hey Benji?", "Benji", "hey jarvis", "Jarvis Jarvis"]:
            self.assertTrue(voice.is_wake_only(text), text)
        self.assertFalse(voice.is_wake_only("Benjamin"))
        self.assertTrue(voice._ADDRESSED.match("Benji, what's the time"))
        self.assertTrue(voice._ADDRESSED.match("hey jarvis what's the time"))
        self.assertFalse(voice._ADDRESSED.match("Benjamin, what's the time"))
        self.assertIn("benji stop", voice.STOP_PHRASES)
        self.assertIn("jarvis stop", voice.STOP_PHRASES)

    def test_discord_channels_fall_back_to_the_old_names(self):
        self.assertEqual(discord_bot._names("benji"), ("benji", "jarvis"))
        self.assertEqual(discord_bot._names("benji-job"), ("benji-job", "jarvis-job"))
        self.assertEqual(discord_bot._names("general"), ("general",))

    def test_soloist_under_its_old_name_is_still_benjis_speaker(self):
        self.assertTrue(spotify._own_speaker("Benji"))
        self.assertTrue(spotify._own_speaker("Jarvis"))
        self.assertFalse(spotify._own_speaker("Nate's iPhone"))
        with mock.patch.object(spotify.config, "SPOTIFY_SPEAKER", "Kitchen"):
            self.assertFalse(spotify._own_speaker("Jarvis"))

    def test_a_project_saved_before_the_rename(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(project, "PROJECTS", Path(tmp)), mock.patch.dict(project._projects, clear=True):
            (Path(tmp) / "old").mkdir()
            (Path(tmp) / "old" / project.OLD_META).write_text(json.dumps({"name": "Old one", "session_id": "s1"}))
            (Path(tmp) / "new").mkdir()
            (Path(tmp) / "new" / project.META).write_text(json.dumps({"name": "New one"}))
            self.assertEqual(sorted(project.all_names()), ["New one", "Old one"])
            self.assertEqual(project.find("old one").session_id, "s1")


if __name__ == "__main__":
    unittest.main()
