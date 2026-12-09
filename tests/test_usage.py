"""The Usage page: Benji's token log (benji/token_log.py) and the Claude plan (benji/panel/claude_usage.py)."""

import json
import tempfile
import time
import types
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from benji import token_log
from benji.panel import claude_usage, server

from tests.test_panel import Panel


def usage(i=0, o=0, cr=0, cw=0, cw1h=0):
    return types.SimpleNamespace(input_tokens=i, output_tokens=o, cache_read_input_tokens=cr,
                                 cache_creation_input_tokens=cw,
                                 cache_creation=types.SimpleNamespace(ephemeral_1h_input_tokens=cw1h))


class TokenLog(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        patcher = mock.patch.object(token_log, "DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_record_and_history(self):
        response = types.SimpleNamespace(model="claude-haiku-5-5", usage=usage(100, 50, 20000, 300, 300))
        token_log.record("voice", response)
        token_log.record("warmup:voice", response)
        token_log.record("proactive", model="claude-haiku-5-5", usage={"input_tokens": 10, "output_tokens": 5})
        token_log.record("discord", None)  # nothing to record: no row, no error
        h = token_log.history(3)
        today = h["days"][-1]
        self.assertEqual(today["requests"], 3)
        self.assertEqual(today["by_group"]["voice"]["requests"], 2)  # warm-ups count with their channel
        self.assertEqual(today["by_group"]["background"]["requests"], 1)
        self.assertEqual(today["kinds"], {"in": 210, "out": 105, "cr": 40000, "cw": 600})
        self.assertEqual([g for g, _ in h["groups"]], ["voice", "background"])
        # Haiku 5.5: $0.10 in, $0.50 out, $0.01 cache read, $0.20 1-hour cache write per million
        one = (100 * 0.1 + 50 * 0.5 + 20000 * 0.01 + 300 * 0.2) / 1e6
        self.assertAlmostEqual(today["by_group"]["voice"]["cost"], 2 * one)
        self.assertIsNone(h["summary"]["cost_per_month"])  # one day recorded: too little to say

    def test_bad_lines_skipped(self):
        (self.dir / f"{date.today()}.jsonl").write_text('not json\n{"t": 1}\n')
        self.assertEqual(token_log.history(1)["days"][0]["requests"], 0)

    def test_parse_log_line(self):
        row = token_log.parse_log_line(5.0, "11:13:53 benji.llm: claude claude-haiku-5-5: 13374 in (13256 from cache), 10 out, stop=end_turn")
        self.assertEqual((row["in"], row["cr"], row["cw"], row["cw1h"], row["out"]), (0, 13256, 118, 118, 10))
        row = token_log.parse_log_line(5.0, "20:14:14 jarvis.llm: claude claude-haiku-5-5: 1276 in, 70 out, stop=tool_use")
        self.assertEqual((row["in"], row["cr"], row["cw"], row["out"]), (1276, 0, 0, 70))
        row = token_log.parse_log_line(5.0, "benji.llm: cache warmed in 0.52s: 20000 tokens already cached, 310 added")
        self.assertEqual((row["cr"], row["cw"], row["out"]), (20000, 310, 0))
        self.assertIsNone(token_log.parse_log_line(5.0, "benji.llm: conversation past 1000 characters"))

    def test_backfill_stops_at_first_recorded_and_replaces_its_rows(self):
        now = time.time()
        live = {"t": now - 60, "src": "voice", "model": "claude-haiku-5-5", "in": 1, "out": 1, "cr": 0, "cw": 0, "cw1h": 0}
        (self.dir / f"{date.fromtimestamp(now - 60)}.jsonl").write_text(json.dumps(live) + "\n")
        lines = [{"__REALTIME_TIMESTAMP": str(int((now - 120) * 1e6)), "MESSAGE": "benji.llm: claude claude-haiku-5-5: 100 in (90 from cache), 5 out, stop=end_turn"},
                 {"__REALTIME_TIMESTAMP": str(int((now - 30) * 1e6)), "MESSAGE": "benji.llm: claude claude-haiku-5-5: 100 in (90 from cache), 5 out, stop=end_turn"}]
        journal = types.SimpleNamespace(stdout="\n".join(json.dumps(l) for l in lines))
        with mock.patch.object(token_log.subprocess, "run", return_value=journal):
            self.assertEqual(token_log.backfill(), 1)  # the later line is already recorded live
            self.assertEqual(token_log.backfill(), 1)  # again: replaced, not doubled
        found = sum(len(token_log.rows(p.stem)) for p in self.dir.glob("*.jsonl"))
        self.assertEqual(found, 2)


class Plan(unittest.TestCase):
    def test_series_buckets_keep_the_highest(self):
        since = 1_000_000.0
        rows = [{"t": since + 100, "five_hour": 10, "weekly": 40}, {"t": since + 200, "five_hour": 30, "weekly": 41},
                {"t": since + 7300, "five_hour": None, "weekly": 42}, {"t": since - 5, "five_hour": 99}]
        s = claude_usage.plan_series(since, since + 3 * 3600, rows)
        self.assertEqual(s["bucket"], 3600)
        self.assertEqual(s["five_hour"], [30, None, None])
        self.assertEqual(s["weekly"], [41, None, 42])
        long = claude_usage.plan_series(since, since + 90 * 86400, [])
        self.assertLessEqual(len(long["starts"]), claude_usage.MAX_POINTS)

    def test_sample_row(self):
        resets = datetime(2026, 12, 9, 19, 30).astimezone().timestamp()
        row = claude_usage.sample_row({"five_hour": {"percent": 14.9, "resets": resets}, "weekly": None}, now=5.0)
        self.assertEqual(row, {"t": 5.0, "five_hour": 14.9, "five_hour_resets": resets,
                               "weekly": None, "weekly_resets": None})


class Computers(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        for patcher in (mock.patch.object(claude_usage, "CLAUDE_DIR", self.home),
                        mock.patch.object(claude_usage, "WINDOW_SETTINGS", self.home / "benji-window.json"),
                        mock.patch.object(claude_usage, "_scanner", claude_usage._Scanner())):
            patcher.start()
            self.addCleanup(patcher.stop)

    def conversation(self, path, replies):
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        for mid, when, model, out in replies:
            for _ in range(2):  # each block of a reply repeats its usage
                lines.append({"type": "assistant", "timestamp": when.isoformat(),
                              "message": {"id": mid, "model": model, "usage": {"input_tokens": 0, "output_tokens": out}}})
        path.write_text("".join(json.dumps(l) + "\n" for l in lines))

    def test_each_computer_counted_once(self):
        now = datetime.now().astimezone()
        a = ("m1", now, "claude-opus-5-5", 1_000_000)  # $20 of output
        self.conversation(self.home / "projects" / "-home-nate" / "a.jsonl", [a, ("old", now - timedelta(days=40), "claude-opus-5-5", 5)])
        self.conversation(self.home / "projects" / "-home-nate" / "b.jsonl", [a])  # resumed: the same reply again
        self.conversation(self.home / "benji-synced" / "nates-laptop" / "c.jsonl", [("m2", now, "claude-sonnet-5-5", 1_000_000)])
        r = claude_usage.by_computer(7)
        self.assertEqual(r["computers"], ["hyde", "nates-laptop"])
        self.assertAlmostEqual(r["days"][-1]["cost"]["hyde"], 20.0)
        self.assertAlmostEqual(r["week"]["nates-laptop"], 10.0)
        self.assertEqual((r["rate"], r["rate_source"]), (claude_usage.DEFAULT_RATE, "default"))
        (self.home / "benji-window.json").write_text(json.dumps({"budget_rate": {"dollars": 30, "percent": 100}}))
        self.assertEqual(claude_usage.rate(), (0.3, "learned"))


class Routes(Panel):
    async def test_usage(self):
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(token_log, "DIR", tmp / "tokens"), \
                mock.patch.object(claude_usage, "CLAUDE_DIR", tmp / "claude"), \
                mock.patch.object(claude_usage, "WINDOW_SETTINGS", tmp / "w.json"):
            self.client.app[server.PLAN].latest = {"t": time.time(), "five_hour": 12.0, "weekly": 40.0}
            body = await self.ok(await self.get("/api/usage?days=3"))
        self.assertEqual(len(body["benji"]["days"]), 3)
        self.assertEqual(body["claude"]["now"]["five_hour"], 12.0)
        self.assertEqual(body["claude"]["computers"]["computers"], ["hyde"])
        await self.failed(await self.get("/api/usage?days=x"), 400)
        await self.failed(await self.client.get("/api/usage"), 401)


if __name__ == "__main__":
    unittest.main()
