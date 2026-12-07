"""tools/finetune_whisper.py, the parts that need no torch: the dataset, the split, WER, --dry-run.

Usage: python -m pytest -q tests/test_finetune_whisper.py
"""

import importlib.util
import io
import json
import tempfile
import unittest
import wave
from contextlib import redirect_stdout
from pathlib import Path

import numpy as np

_spec = importlib.util.spec_from_file_location(
    "finetune_whisper", Path(__file__).resolve().parent.parent / "tools" / "finetune_whisper.py")
ft = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ft)


class FineTune(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "clips").mkdir()
        rows = []
        for i in range(12):
            name = f"clips/{i}.wav"
            with wave.open(str(self.dir / name), "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
                w.writeframes(np.zeros(16000, dtype="<i2").tobytes())
            rows.append({"file_name": name, "text": f"Benji, false wake {i}"})
        rows.append({"file_name": "clips/gone.wav", "text": "deleted"})
        rows.append({"file_name": "clips/0.wav", "text": ""})
        (self.dir / "metadata.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows) + "not json\n")

    def test_load_keeps_clips_that_are_there_with_text(self):
        rows = ft.load(self.dir)
        self.assertEqual(len(rows), 12)
        self.assertEqual(rows[0], (self.dir / "clips/0.wav", "Benji, false wake 0"))

    def test_split_is_the_same_every_time_and_holds_one_out_at_least(self):
        rows = ft.load(self.dir)
        train, test = ft.split(rows)
        self.assertEqual(len(test), 1)
        self.assertEqual(ft.split(list(reversed(rows))), (train, test))
        self.assertEqual(sorted(train + test), sorted(rows))
        self.assertEqual(ft.split(rows[:1]), (rows[:1], []))

    def test_wer(self):
        self.assertEqual(ft.wer([("Benji, false wake.", "benji false wake")]), 0)
        self.assertEqual(ft.wer([("false wake", "false week")]), 0.5)
        self.assertEqual(ft.wer([("false wake", ""), ("a b", "a b c")]), 0.75)

    def test_dry_run_needs_no_torch(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(ft.main(["--dataset", str(self.dir), "--dry-run"]), 0)
        self.assertIn("12 clips (0.2 min): 11 to train on, 1 held out", out.getvalue())


if __name__ == "__main__":
    unittest.main()
