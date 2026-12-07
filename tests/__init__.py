"""Benji's tests. Importing the package (both pytest and `python -m unittest tests.x` do) points
the conversation log and the log of what was sent at temporary files: the live Benji reads
data/exchanges.jsonl and data/sent.jsonl back as its memory, so what tests fake mustn't land
there."""

import atexit
import shutil
import tempfile
from pathlib import Path

from benji import learn, notify

_dir = tempfile.mkdtemp(prefix="benji-tests-")
atexit.register(shutil.rmtree, _dir, ignore_errors=True)
learn.EXCHANGES = Path(_dir) / "exchanges.jsonl"
learn._feed, learn._feed_n = [], 0  # not read from the real log either
notify.SENT_FILE = Path(_dir) / "sent.jsonl"
