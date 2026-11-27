"""Chinese in replies: split into runs, pinyin cleaned off, tones, and the mixed speech (the
output stream is a fake and nothing is played; the voices and g2pW are the real ones, so those
tests are skipped where models/ doesn't have them).

Usage: python -m unittest tests.test_mandarin
"""

import threading
import unittest
from unittest import mock

import numpy as np

from jarvis import config, mandarin, tts

HAVE_ZH = (config.PIPER_VOICE_ZH.exists() and (config.G2PW_DIR / "g2pw.onnx").exists()
           and (config.G2PW_DIR / "char_bopomofo_dict.json").exists())
HAVE_EN = config.PIPER_VOICE.exists()


class Runs(unittest.TestCase):
    def test_neighbour(self):
        for text in ['"Neighbour" in Chinese is 邻居, pronounced "lín jū".',
                     "Neighbour in Chinese is 邻居 (lín jū).",
                     "Neighbour in Chinese is 邻居, pronounced lin ju, in pinyin.",
                     "Neighbour in Chinese is 邻居."]:
            self.assertEqual(mandarin.split(text),
                             [(False, "Neighbour in Chinese is"), (True, "邻居")], text)

    def test_english_untouched(self):
        for text in ["Good evening, sir.", "It is pronounced like this, sir.", "Say lin ju."]:
            self.assertEqual(mandarin.split(text), [(False, text)])
        self.assertEqual(mandarin.clean("I like the cafe, pronounced kaff-ay."),
                         "I like the cafe, pronounced kaff-ay.")
        self.assertEqual(mandarin.split(""), [])

    def test_english_after_and_between(self):
        self.assertEqual(mandarin.split('Say “你好” to your friend, or 再见 when leaving.'),
                         [(False, "Say"), (True, "你好"), (False, "to your friend, or"),
                          (True, "再见"), (False, "when leaving.")])

    def test_pause_inside_a_run_is_kept(self):
        self.assertEqual(mandarin.split("你好，世界。")[0], (True, "你好，世界"))
        self.assertEqual(mandarin.split("买 3个 苹果 please"), [(True, "买 3个 苹果"), (False, "please")])

    def test_pinyin_after_characters_goes_but_english_stays(self):
        self.assertEqual(mandarin.clean("好 is pronounced hǎo, sir."), "好, sir.")
        self.assertEqual(mandarin.clean("谢谢 xièxie means thanks."), "谢谢 means thanks.")
        self.assertIn("means thanks", mandarin.clean("谢谢 means thanks."))

    def test_sentence_splitting_handles_full_stops(self):
        from jarvis import voice
        s = voice._Sentences()
        s.add("你好。再见！Bye")
        s.close()
        self.assertEqual(list(s), ["你好。", "再见！", "Bye"])


@unittest.skipUnless(HAVE_ZH, "Mandarin models not downloaded")
class Tones(unittest.TestCase):
    def tones(self, word):
        out, cur = [], ""
        for p in mandarin.phonemes(word)[0]:
            if p in "12345":
                out.append(cur.replace("Ø", "") + p)
                cur = ""
            elif p not in "。，？！":
                cur += p
        return " ".join(out)

    def test_spoken_tones(self):
        for word, want in {
            "邻居": "lin2 ju1", "你好": "ni2 hao3", "不是": "bu2 shi4", "一个": "yi2 ge5",
            "银行": "yin2 hang2", "行走": "xing2 zou3", "长大": "zhang3 da4", "很长": "hen3 chang2",
            "好了": "hao3 le5", "了解": "liao2 jie3", "一起": "yi4 qi3", "一天": "yi4 tian1",
            "不好": "bu4 hao3", "谢谢": "xie4 xie5", "第一": "di4 yi1", "一月": "yi1 yue4",
            "看一看": "kan4 yi5 kan4", "重要": "zhong4 yao4", "重复": "chong2 fu4",
            "还是": "hai2 shi4", "还钱": "huan2 qian2", "睡觉": "shui4 jiao4", "我很好": "wo2 hen2 hao3",
            "水果": "shui2 guo3", "对不起": "dui4 bu4 qi3", "3个苹果": "san1 ge5 ping2 guo3",
        }.items():
            self.assertEqual(self.tones(word), want, word)

    def test_pinyin_for_reading(self):
        self.assertEqual(mandarin.pinyin("邻居"), ["línjū"])
        self.assertEqual(mandarin.pinyin("你好"), ["nǐhǎo"])  # written pinyin keeps the third tone
        self.assertEqual(mandarin.pinyin("不是"), ["búshì"])
        self.assertEqual(mandarin.pinyin("绿"), ["lǜ"])

    def test_annotate(self):
        self.assertEqual(mandarin.annotate("Neighbour is 邻居."), "Neighbour is 邻居 (línjū).")
        done = "Neighbour is 邻居 (línjū)."
        self.assertEqual(mandarin.annotate(done), done)
        self.assertEqual(mandarin.annotate("No characters here."), "No characters here.")


class FakeOut:
    """sd.OutputStream that keeps what it's given instead of playing it."""
    written = []
    latency = 0.0

    def __init__(self, **kw):
        self.rate = kw["samplerate"]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def write(self, data):
        self.written.append(data.copy())

    def abort(self):
        pass


@unittest.skipUnless(HAVE_EN, "English voice not downloaded")
class Speech(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tts.get_voice()
        if HAVE_ZH:
            tts.get_zh_voice()  # the background load is then done, so mocks can't meet it

    def setUp(self):
        FakeOut.written = []

    def speak(self, texts, **kw):
        with mock.patch.object(tts.sd, "OutputStream", FakeOut), \
                mock.patch.object(tts.events, "speaking"):
            return tts.speak_all(texts, **kw)

    def test_english_only_does_not_use_mandarin(self):
        with mock.patch.object(tts, "get_zh_voice", side_effect=AssertionError("loaded")):
            audio, rate = tts.synthesize("Good evening, sir.")
        self.assertGreater(len(audio), rate // 2)

    def test_without_the_mandarin_voice_english_still_speaks(self):
        with mock.patch.object(tts, "get_zh_voice", return_value=None):
            audio, rate = tts.synthesize("Neighbour in Chinese is 邻居, pronounced lín jū.")
            nothing, _ = tts.synthesize("邻居")
        english, _ = tts.synthesize("Neighbour in Chinese is")
        self.assertGreater(len(audio), rate // 2)
        self.assertEqual(len(nothing), 0)
        self.assertLess(abs(len(audio) - len(english)), rate // 4)  # Piper's timing varies run to run

    def test_played_timing_and_stop(self):
        played, marks = [], []
        timing = mock.Mock(mark=lambda *a: marks.append(a[0]))
        text = "Neighbour in Chinese is 邻居, pronounced lín jū."
        first = self.speak(iter([text, "Done."]), played=played, timing=timing)
        self.assertIsNotNone(first)
        self.assertEqual(played, [text, "Done."])
        self.assertTrue({"text", "synth", "sound"} <= set(marks))
        FakeOut.written = []
        stop = threading.Event()
        stop.set()
        self.speak([text], stop=stop)
        self.assertEqual(FakeOut.written, [])

    @unittest.skipUnless(HAVE_ZH, "Mandarin models not downloaded")
    def test_a_reply_ending_in_mandarin_ends_with_quiet(self):
        for text, quiet in (("Neighbour in Chinese is 邻居.", True), ("邻居 means neighbour.", False)):
            FakeOut.written = []
            self.speak([text])
            end = np.concatenate([np.ravel(a) for a in FakeOut.written])[-int(0.45 * 22050):]
            self.assertEqual(not np.any(end), quiet, text)

    def test_english_echo_check_cannot_take_mandarin_for_the_owner(self):
        from jarvis import voice
        # What English Whisper made of Jarvis's own Mandarin in recordings from 2026-11-22
        for heard in ("Jarvis", "I'm going to see you next time.", "Jumbo"):
            with mock.patch.object(voice.stt, "transcribe", return_value=heard), \
                    mock.patch.object(voice.events, "whisper_heard"):
                clip = np.zeros(1600, dtype=np.int16)
                self.assertTrue(voice._is_echo(clip, "胸部.", "stop", 99999, mandarin_playing=True), heard)
        for heard, phrase in (("Stop.", "stop"), ("Jarvis.", "jarvis stop")):
            with mock.patch.object(voice.stt, "transcribe", return_value=heard), \
                    mock.patch.object(voice.events, "whisper_heard"):
                self.assertFalse(voice._is_echo(clip, "邻居.", phrase, 99999, mandarin_playing=True), heard)

    @unittest.skipUnless(HAVE_ZH, "Mandarin models not downloaded")
    def test_mixed_reply_is_one_stream_matched_and_joined(self):
        en, rate = tts.synthesize("Neighbour in Chinese is")
        mixed, rate2 = tts.synthesize("Neighbour in Chinese is 邻居, pronounced lín jū.")
        self.assertEqual(rate, rate2)
        self.assertGreater(len(mixed), len(en) + rate // 4)  # the Mandarin word follows
        tail = mixed[len(en):].astype(np.float32) / 32768
        self.assertLess(abs(tts._active_rms(tail) - tts._active_rms(en / 32768)), 0.1)  # about as loud (it varies run to run)
        self.assertLess(np.abs(mixed.astype(np.int32)).max(), 32768)
        # no long dead air anywhere (a join is trimmed to about 70 ms)
        quiet = np.abs(mixed) < 300
        longest = max((len(r) for r in np.split(quiet, np.flatnonzero(np.diff(quiet)) + 1) if r[0]), default=0)
        self.assertLess(longest / rate, 0.3)

    def test_resample_to_the_english_rate(self):
        self.assertEqual(len(tts._resample(np.zeros(16000, dtype=np.int16), 16000, 22050)), 22050)
        x = np.ones(100, dtype=np.int16)
        self.assertIs(tts._resample(x, 22050, 22050), x)


if __name__ == "__main__":
    unittest.main()
