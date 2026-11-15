"""Telling the owner's "stop" from Jarvis's own voice while it talks (jarvis.voice).

Usage: python -m unittest tests.test_stop_echo (Vosk and Whisper are faked; the replay of real
saved clips is python -m tests.replay_stops)
"""

import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

from jarvis import events, voice
from tests.test_events import FakeRecognizer, tone

QUIET, LOUD = 1500, voice.LOUD_STOP + 1000


class OwnStop(unittest.TestCase):
    def test_longer_words_count(self):
        self.assertTrue(voice._own_stop("cancel", "Cancelled your eight o'clock today alarm."))
        self.assertTrue(voice._own_stop("stop", "Stopped, sir."))
        self.assertTrue(voice._own_stop("[unk] stop", "I've stopped, and I'm standing by."))
        self.assertTrue(voice._own_stop("jarvis stop", "It's by the bus stop."))

    def test_only_the_stop_word(self):
        # "it" and "that's" are in most replies: the owner's "stop it" mustn't be lost to them.
        self.assertFalse(voice._own_stop("stop it", "Leave it there, sir."))
        self.assertFalse(voice._own_stop("that's enough", "That's a lot to take in."))
        self.assertFalse(voice._own_stop("stop", "It is tough, sir."))
        self.assertFalse(voice._own_stop("cancel", ""))

    def test_never_mind(self):
        self.assertTrue(voice._own_stop("never mind", "Mind the step."))
        self.assertFalse(voice._own_stop("never mind", "I'll remind you."))  # starts with it only


class Loudness(unittest.TestCase):
    def test_loudest_50ms(self):
        clip = np.concatenate([tone(200, 1600), tone(3000, 800), tone(200, 1600)])
        self.assertAlmostEqual(voice._loudness(clip), 3000, delta=1)
        self.assertEqual(voice._loudness(tone(3000, 100)), 0.0)  # under 50 ms


class IsEcho(unittest.TestCase):
    def echo(self, whisper, reply="All done.", phrase="stop", loudness=QUIET, sounds_like=False):
        with mock.patch.object(voice.stt, "transcribe", return_value=whisper):
            return voice._is_echo(tone(), reply, phrase, loudness, sounds_like)

    def test_whisper_hears_the_stop_word(self):
        self.assertFalse(self.echo("Stop!"))
        self.assertFalse(self.echo("Cancel", phrase="cancel"))

    def test_quiet_without_a_stop_word_is_not_a_stop(self):
        # Whisper filling in on a scrap of echo: these all stopped Jarvis before.
        for whisper in ["Thank you.", "the cast.", "he's talking.", "constantly.", ""]:
            self.assertTrue(self.echo(whisper), whisper)

    def test_loud_without_a_stop_word_is_the_owner(self):
        self.assertFalse(self.echo("Stahls", loudness=LOUD))
        self.assertFalse(self.echo("", loudness=LOUD))

    def test_loud_echo_of_the_reply(self):
        self.assertTrue(self.echo("that's a lot", "I'm sorry, sir, that's a lot to take in.",
                                  "that's enough", loudness=LOUD))

    def test_sounds_like_needs_it_loud(self):
        # "so start the" echoed: Vosk heard "stop", Whisper "stop them".
        self.assertTrue(self.echo("stop them", sounds_like=True))
        self.assertFalse(self.echo("stop them", sounds_like=True, loudness=LOUD))

    def test_jarvis_needs_vosk_or_loudness(self):
        # Whisper's "Jarvis" hotword made "Jarvis" out of echoed "your alarm is set".
        self.assertTrue(self.echo("Jarvis", phrase="enough"))
        self.assertFalse(self.echo("Jardis, Jarvis", phrase="jarvis stop"))
        self.assertFalse(self.echo("Jarvis", phrase="enough", loudness=LOUD))
        self.assertTrue(self.echo("Jarvis", reply="I'm Jarvis, sir.", phrase="jarvis stop"))


class SoundsLike(unittest.TestCase):
    def test_words(self):
        said = voice._word_list("Today is overcast, so start the day. I'm standing by.")
        self.assertEqual([w for w in said if voice._SOUNDS_LIKE_STOP.fullmatch(w)],
                         ["overcast", "start", "standing"])
        self.assertFalse(any(map(voice._SOUNDS_LIKE_STOP.fullmatch,
                                 voice._word_list("You have one alarm, at eight o'clock."))))


class Listen(unittest.TestCase):
    """voice._listen_for_stop with Vosk and Whisper faked, on audio of a given loudness."""

    def listen(self, vosk, whisper="", saying="All done.", reply=None, level=QUIET):
        stop, done = threading.Event(), threading.Event()
        blocks = iter([tone(level)] * 3)

        def read(timeout=None):
            block = next(blocks, None)
            if block is None:
                done.set()
            return block
        mic = SimpleNamespace(read=read, captured=0.0)
        recognizers = iter([FakeRecognizer(vosk), FakeRecognizer(""), FakeRecognizer("")])
        with mock.patch.object(voice, "_stop_recognizer", lambda: next(recognizers)), \
                mock.patch.object(voice.stt, "transcribe", return_value=whisper), \
                mock.patch.object(voice.config, "SAVE_STOP_AUDIO", False):
            voice._listen_for_stop(mic, stop, done, lambda: saying,
                                   lambda: saying if reply is None else reply)
        return stop

    def last(self):
        return events._stops[-1]["decision"]

    def test_own_cancelled(self):
        stop = self.listen("cancel", "Cancel", "Cancelled your eight o'clock today alarm.",
                           level=LOUD)
        self.assertFalse(stop.is_set())
        self.assertEqual(self.last(), "own_words")

    def test_real_stop(self):
        self.assertTrue(self.listen("[unk] stop", "Stop!").is_set())
        self.assertEqual(self.last(), "stopped")

    def test_loud_stop_whisper_missed(self):
        self.assertTrue(self.listen("[unk] stop", "Stahls", level=LOUD).is_set())

    def test_quiet_and_not_heard_by_whisper(self):
        self.assertFalse(self.listen("[unk] stop", "Thank you.").is_set())
        self.assertEqual(self.last(), "echo")

    def test_saying_a_sound_alike(self):
        stop = self.listen("stop", "stop them", "Today is overcast, so start the day warm.")
        self.assertFalse(stop.is_set())
        self.assertEqual(self.last(), "echo")


class SpeakSaying(unittest.TestCase):
    """_speak's saying() is what's playing (and the one before), not what Claude has written."""

    def test_follows_playback(self):
        seen = {}

        def listener(mic, stop, done, saying, reply, wake):
            seen["saying"] = saying

        def speak_all(texts, stop, thinking, played, timing):
            seen["before"] = seen["saying"]()
            for text in texts:
                played.append(text)
                seen.setdefault("during", []).append(seen["saying"]())
            return 1.0

        texts = voice._Sentences()
        for sentence in ["One.", "Two.", "Cancelled it.", "Four."]:
            texts.add(sentence + " ")
        texts.close()
        with mock.patch.object(voice, "_listen_for_stop", listener), \
                mock.patch.object(voice.tts, "speak_all", speak_all), \
                mock.patch.object(voice.alarms, "ringing", return_value=True):
            voice._speak(SimpleNamespace(), texts)
        self.assertEqual(seen["before"], "")
        self.assertEqual(seen["during"], ["One.", "One. Two.", "Two. Cancelled it.",
                                          "Cancelled it. Four."])


if __name__ == "__main__":
    unittest.main()
