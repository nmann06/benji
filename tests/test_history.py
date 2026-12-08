"""search_history: every channel's exchanges, what Benji sent and the window's turns, by words."""

import json
import time
from datetime import datetime
from unittest import mock

from benji import learn, llm, notify
from benji.tools import history


def _write(tmp_path):
    now = time.time()
    exchanges = tmp_path / "exchanges.jsonl"
    exchanges.write_text("\n".join(json.dumps(r) for r in [
        {"time": datetime.fromtimestamp(now - 3 * 86400).isoformat(), "channel": "voice",
         "heard": "remind me about the oscilloscope", "reply": "Noted, sir."},
        {"time": datetime.fromtimestamp(now - 3600).isoformat(), "channel": "discord",
         "heard": "send me the lab link", "reply": "Here: https://example.com/lab"},
    ]) + "\n")
    sent = tmp_path / "sent.jsonl"
    sent.write_text(json.dumps({"at": now - 600, "where": "posted in #benji",
                                "text": "📝 Lab 6 report is due tomorrow"}) + "\n")
    window = tmp_path / "window.jsonl"
    window.write_text(json.dumps({"time": datetime.fromtimestamp(now - 60).isoformat(),
                                  "computer": "hyde", "session": "s1", "heard": "fix the lab script",
                                  "reply": "Fixed."}) + "\n")
    return [mock.patch.object(learn, "EXCHANGES", exchanges), mock.patch.object(notify, "SENT_FILE", sent),
            mock.patch.object(llm, "WINDOW_TURNS", window)]


def _search(tmp_path, *args):
    patches = _write(tmp_path)
    for p in patches:
        p.start()
    try:
        return history.search_history(*args)
    finally:
        for p in patches:
            p.stop()


def test_finds_across_channels_newest_first(tmp_path):
    found = _search(tmp_path, "lab", "", 0).splitlines()
    assert len(found) == 3
    assert "Benji window" in found[0] and "unprompted" in found[1] and "Discord" in found[2]


def test_channel_and_days_narrow_it(tmp_path):
    assert "oscilloscope" in _search(tmp_path, "", "voice", 0)
    assert _search(tmp_path, "oscilloscope", "", 1) == "Nothing found for 'oscilloscope'."
    assert _search(tmp_path, "lab link", "discord", 0).count("\n") == 0
