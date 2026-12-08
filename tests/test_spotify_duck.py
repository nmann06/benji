"""Turning the music down on another Spotify device while Benji listens: what's saved, set and
put back, and that duck() never waits on Spotify.

Usage: python -m unittest tests.test_spotify_duck (calls no Spotify; the Web API is faked)
"""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from benji.tools import spotify


class Player:
    """A fake Web API: GET /me/player answers with one device; PUT /me/player/volume sets it."""

    def __init__(self, name="Pixel 8", volume=60, playing=True, **device):
        self.state = {"is_playing": playing,
                      "device": {"id": "dev1", "name": name, "volume_percent": volume,
                                 "supports_volume": True, "is_restricted": False, **device}}
        self.puts = []
        self.fail = None

    def __call__(self, method, path, timeout=10, **kwargs):
        if self.fail:
            raise self.fail
        if method == "GET" and path == "/me/player":
            return self.state
        if method == "PUT" and path == "/me/player/volume":
            volume = kwargs["params"]["volume_percent"]
            self.puts.append((kwargs["params"].get("device_id"), volume))
            self.state["device"]["volume_percent"] = volume
            return None
        if method == "PUT" and path in ("/me/player/pause", "/me/player/play"):
            self.puts.append((path.rsplit("/", 1)[1], (kwargs.get("params") or {}).get("device_id")))
            self.state["is_playing"] = path.endswith("play")
            return None
        raise AssertionError(f"unexpected call {method} {path}")

    @property
    def volume(self):
        return self.state["device"]["volume_percent"]


class RemoteDuck(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        data = Path(self.dir.name)
        token = data / "spotify-token.json"
        token.write_text("{}")
        self.file = data / "spotify-remote-duck.json"
        for patch in (mock.patch.object(spotify, "REMOTE_DUCK_FILE", self.file),
                      mock.patch.object(spotify, "TOKEN_FILE", token),
                      mock.patch.object(spotify, "REMOTE_DUCK_LEVEL", 0.2),
                      mock.patch.object(spotify.config, "SPOTIFY_CLIENT_ID", "client"),
                      mock.patch.object(spotify.config, "SPOTIFY_SPEAKER", "Benji"),
                      mock.patch.object(spotify, "PAUSE_LIMIT", 3600)):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.dir.cleanup)

    def player(self, **kwargs):
        player = Player(**kwargs)
        patch = mock.patch.object(spotify, "_call", player)
        patch.start()
        self.addCleanup(patch.stop)
        return player

    def test_ducks_and_restores(self):
        player = self.player(volume=60)
        spotify._remote_duck(True)
        self.assertEqual(player.puts, [("dev1", 12)])
        self.assertEqual(json.loads(self.file.read_text())["volume"], 60)
        spotify._remote_duck(False)
        self.assertEqual(player.puts[-1], ("dev1", 60))
        self.assertFalse(self.file.exists())

    def test_leaves_benji_own_speaker_alone(self):
        player = self.player(name="benji")
        spotify._remote_duck(True)
        self.assertEqual(player.puts, [])
        self.assertFalse(self.file.exists())

    def test_leaves_paused_unsupported_and_restricted_devices_alone(self):
        for kwargs in ({"playing": False}, {"is_restricted": True},
                       {"volume": None}, {"volume": 0}):
            player = self.player(**kwargs)
            spotify._remote_duck(True)
            self.assertEqual(player.puts, [], kwargs)
            self.assertFalse(self.file.exists(), kwargs)

    def test_a_device_without_volume_is_paused_then_resumed(self):
        player = self.player(name="iPhone", volume=100, supports_volume=False)
        spotify._remote_duck(True)
        self.assertEqual(player.puts, [("pause", "dev1")])
        self.assertFalse(player.state["is_playing"])
        spotify._remote_duck(True)  # a second wake while it's paused: still resumed once, at the end
        self.assertEqual(player.puts, [("pause", "dev1")])
        spotify._remote_duck(False)
        self.assertEqual(player.puts, [("pause", "dev1"), ("play", "dev1")])
        self.assertFalse(self.file.exists())

    def test_a_long_pause_is_resumed_before_the_iphone_drops_out(self):
        player = self.player(name="iPhone", supports_volume=False)
        with mock.patch.object(spotify, "PAUSE_LIMIT", 0.05):
            spotify._remote_duck(True)
        time.sleep(0.3)
        spotify._remote.submit(lambda: None).result(timeout=2)  # the resume has run
        self.assertEqual(player.puts, [("pause", "dev1"), ("play", "dev1")])
        self.assertFalse(self.file.exists())
        spotify._remote_duck(False)  # the turn's own put-back then does nothing
        self.assertEqual(len(player.puts), 2)

    def test_the_pause_limit_leaves_a_later_pause_alone(self):
        player = self.player(name="iPhone", supports_volume=False)
        spotify._remote_duck(True)
        first = json.loads(self.file.read_text())["at"]
        spotify._remote_duck(False)
        spotify._remote_duck(True)  # the next wake pauses it again
        spotify._resume_if_still(first)  # the first pause's timer: not this pause
        self.assertEqual([p[0] for p in player.puts], ["pause", "play", "pause"])

    def test_paused_music_the_owner_played_meanwhile_is_left_alone(self):
        player = self.player(name="iPhone", supports_volume=False)
        spotify._remote_duck(True)
        player.state["is_playing"] = True  # the owner pressed play on the phone
        spotify._remote_duck(False)
        self.assertEqual(player.puts, [("pause", "dev1")])
        self.assertFalse(self.file.exists())

    def test_paused_iphone_that_dropped_out_as_active_device_is_resumed(self):
        for gone in ({}, {"is_playing": False, "device": {"id": "laptop", "name": "hyde"}}):
            player = self.player(name="iPhone", supports_volume=False)
            spotify._remote_duck(True)
            player.state = gone  # paused for more than ~5 s: no player, or another idle device
            spotify._remote_duck(False)
            self.assertEqual(player.puts, [("pause", "dev1"), ("play", "dev1")], gone)
            self.assertFalse(self.file.exists())

    def test_failed_resume_is_not_retried_later(self):
        player = self.player(name="iPhone", supports_volume=False)
        spotify._remote_duck(True)
        player.state = {}

        def play_fails(method, path, **kwargs):
            if path == "/me/player/play":
                raise RuntimeError("Spotify: Device not found")
            return player(method, path, **kwargs)

        with mock.patch.object(spotify, "_call", play_fails):
            spotify._remote_duck_quietly(False)
        self.assertFalse(self.file.exists())

    def test_asking_benji_to_pause_keeps_it_paused(self):
        player = self.player(name="iPhone", supports_volume=False)
        spotify._remote_duck(True)
        self.assertEqual(spotify.spotify_control("pause", 0), "Paused.")
        spotify._remote_duck(False)
        self.assertEqual(player.puts, [("pause", "dev1")])  # no second pause, and no resume

    def test_volume_commands_keep_the_resume(self):
        player = self.player(name="iPhone", supports_volume=False)
        spotify._remote_duck(True)
        spotify.spotify_control("volume", 50)
        spotify._remote_duck(False)
        self.assertEqual(player.puts[-1], ("play", "dev1"))

    def test_nothing_playing_anywhere(self):
        with mock.patch.object(spotify, "_call", return_value=None):
            spotify._remote_duck(True)
        self.assertFalse(self.file.exists())

    def test_not_signed_in_calls_nothing(self):
        spotify.TOKEN_FILE.unlink()
        with mock.patch.object(spotify, "_call") as call:
            spotify._remote_duck(True)
            spotify._remote_duck(False)
        call.assert_not_called()

    def test_level_one_turns_it_off(self):
        player = self.player()
        with mock.patch.object(spotify, "REMOTE_DUCK_LEVEL", 1.0):
            spotify._remote_duck(True)
        self.assertEqual(player.puts, [])

    def test_restore_with_nothing_saved_calls_nothing(self):
        with mock.patch.object(spotify, "_call") as call:
            spotify._remote_duck(False)
        call.assert_not_called()

    def test_owner_changed_the_volume_meanwhile(self):
        player = self.player(volume=60)
        spotify._remote_duck(True)
        player.state["device"]["volume_percent"] = 35  # the owner turned it up a bit
        spotify._remote_duck(False)
        self.assertEqual(player.puts, [("dev1", 12)])
        self.assertEqual(player.volume, 35)
        self.assertFalse(self.file.exists())

    def test_playback_moved_to_another_device_meanwhile(self):
        player = self.player(volume=60)
        spotify._remote_duck(True)
        player.state["device"].update(id="dev2", name="NATES-LAPTOP", volume_percent=12)
        spotify._remote_duck(False)
        self.assertEqual(player.puts, [("dev1", 12)])
        self.assertFalse(self.file.exists())

    def test_device_rounding_still_counts_as_untouched(self):
        player = self.player(volume=60)
        spotify._remote_duck(True)
        player.state["device"]["volume_percent"] = 13  # a phone's nearest step
        spotify._remote_duck(False)
        self.assertEqual(player.puts[-1], ("dev1", 60))

    def test_device_slow_to_report_the_duck(self):
        player = self.player(volume=60)
        spotify._remote_duck(True)
        player.state["device"]["volume_percent"] = 60  # still reports the old volume
        spotify._remote_duck(False)
        self.assertEqual(player.puts[-1], ("dev1", 60))

    def test_second_wake_before_restore_keeps_the_original(self):
        player = self.player(volume=60)
        spotify._remote_duck(True)
        player.fail = RuntimeError("Spotify: API rate limit exceeded")
        with self.assertLogs("benji.spotify", "WARNING"):
            spotify._remote_duck_quietly(False)  # the put-back fails: still at 12
        self.assertTrue(self.file.exists())
        player.fail = None
        spotify._remote_duck(True)
        self.assertEqual(player.puts, [("dev1", 12)])  # not turned down again from 12
        spotify._remote_duck(False)
        self.assertEqual(player.puts[-1], ("dev1", 60))

    def test_errors_are_only_logged(self):
        player = self.player()
        player.fail = RuntimeError("Spotify: API rate limit exceeded")
        with self.assertLogs("benji.spotify", "WARNING"):
            spotify._remote_duck_quietly(True)
        self.assertFalse(self.file.exists())

    def test_duck_does_not_wait_for_spotify(self):
        release = threading.Event()
        player = self.player(volume=60)

        def slow(*args, **kwargs):
            release.wait(5)
            return player(*args, **kwargs)

        with mock.patch.object(spotify, "_call", slow), \
                mock.patch.object(spotify, "DUCK_FILE", Path(self.dir.name) / "spotify-duck.json"), \
                mock.patch.object(spotify.subprocess, "run",
                                  return_value=mock.Mock(stdout="[]")), \
                mock.patch.object(spotify, "_ducks", 0):
            start = time.perf_counter()
            spotify.duck(True)
            spotify.duck(True)  # nested (an alert while talking): no second API call
            spotify.duck(False)
            spotify.duck(False)
            self.assertLess(time.perf_counter() - start, 0.5)
            release.set()
            spotify._remote.submit(lambda: None).result(5)  # wait for the background calls
        self.assertEqual(player.puts, [("dev1", 12), ("dev1", 60)])

    def test_alert_leaves_other_devices_alone(self):
        player = self.player(name="iPhone", supports_volume=False)
        with mock.patch.object(spotify, "DUCK_FILE", Path(self.dir.name) / "spotify-duck.json"), \
                mock.patch.object(spotify.subprocess, "run",
                                  return_value=mock.Mock(stdout="[]")), \
                mock.patch.object(spotify, "_ducks", 0):
            spotify.duck(True, remote=False)
            spotify.duck(False)
            spotify._remote.submit(lambda: None).result(5)
        self.assertEqual(player.puts, [])
        self.assertTrue(player.state["is_playing"])


if __name__ == "__main__":
    unittest.main()
