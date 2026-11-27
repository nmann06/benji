"""The usage-window prompt sent before each alarm (jarvis/prewarm.py): what's due, that it is
sent once, that the child never gets an API key, and that failures are retried. Uses a stub in
place of Claude Code and temporary files: nothing is sent to Claude, the API or the alert socket.

Usage: python -m unittest tests.test_prewarm
"""

import json
import os
import stat
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from jarvis import alarms, prewarm
from jarvis.tools.clock import TZ

ALARM = datetime(2026, 11, 22, 8, 40, tzinfo=TZ)
DUE = ALARM - timedelta(minutes=90)  # 07:10


def alarm(at=ALARM, **extra):
    return dict({"id": 1, "at": at, "sound": "classic"}, **extra)


def due(alarm_list, now, sent=()):
    return [a["at"] for a, _ in prewarm.due(alarm_list, {k.isoformat(timespec="seconds"): "x"
                                                         for k in sent}, now, minutes=90)]


class WhatIsDue(unittest.TestCase):
    def test_not_before_the_time(self):
        self.assertEqual(due([alarm()], DUE - timedelta(seconds=1)), [])

    def test_at_and_after_the_time(self):
        self.assertEqual(due([alarm()], DUE), [ALARM])
        self.assertEqual(due([alarm()], DUE + timedelta(minutes=29)), [ALARM])

    def test_catching_up_stops_after_the_grace(self):
        self.assertEqual(due([alarm()], DUE + timedelta(minutes=31)), [])

    def test_never_after_the_alarm_itself(self):
        a = alarm(datetime(2026, 11, 22, 7, 20, tzinfo=TZ))  # due 05:50, grace to 06:20
        self.assertEqual(due([a], datetime(2026, 11, 22, 7, 25, tzinfo=TZ)), [])

    def test_once_per_alarm_time(self):
        self.assertEqual(due([alarm()], DUE, sent=[ALARM]), [])

    def test_set_too_late_gets_none(self):
        late = alarm(made=(DUE + timedelta(minutes=5)).isoformat())
        self.assertEqual(due([late], DUE + timedelta(minutes=10)), [])

    def test_set_in_time_or_unknown_gets_one(self):
        self.assertEqual(due([alarm(made=(DUE - timedelta(hours=3)).isoformat())], DUE), [ALARM])
        self.assertEqual(due([alarm()], DUE), [ALARM])  # an alarm from before "made" existed

    def test_snooze_is_not_a_new_alarm(self):
        self.assertEqual(due([alarm(set_for="2026-11-22T07:00:00-05:00")], DUE), [])

    def test_every_alarm(self):
        second = alarm(ALARM + timedelta(minutes=20), id=2)
        self.assertEqual(due([alarm(), second], DUE + timedelta(minutes=25)), [ALARM, second["at"]])


class Child(unittest.TestCase):
    ENV = {"PATH": "/usr/bin", "HOME": "/home/x", "ANTHROPIC_API_KEY": "sk-ant-x",
           "ANTHROPIC_BASE_URL": "http://x", "ANTHROPIC_AUTH_TOKEN": "t",
           "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": "1", "CLAUDECODE": "1",
           "CLAUDE_CODE_OAUTH_TOKEN": "o", "CLAUDE_CODE_SESSION_ID": "s", "CLAUDE_EFFORT": "low",
           "CLAUDE_MODEL": "m", "JARVIS_WINDOW": "w", "JARVIS_LOCAL_TASK": "t"}

    def test_environment(self):
        env = prewarm.child_env(self.ENV)
        self.assertEqual(env, {"PATH": "/usr/bin", "HOME": "/home/x", "JARVIS_PROJECT": "1"})

    def test_command_is_the_cheapest(self):
        cmd = prewarm.command("/x/claude")
        self.assertEqual(cmd[:2], ["/x/claude", "-p"])
        for flag in ("--no-session-persistence", "--strict-mcp-config", "--safe-mode"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "haiku")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertLess(len(prewarm.PROMPT), 50)

    def stub(self, folder, body):
        path = Path(folder) / "claude"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return str(path)

    def test_send_runs_a_clean_empty_directory(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "seen"
            claude = self.stub(d, f'env > {out}; pwd >> {out}; ls -A | wc -l >> {out}; '
                                  'echo \'{"result":"ok","is_error":false,"duration_ms":5}\'\n')
            self.assertEqual(prewarm.send(claude, self.ENV), "")
            seen = out.read_text().split("\n")
        self.assertFalse([l for l in seen if l.startswith(("ANTHROPIC", "CLAUDE"))])
        self.assertIn("JARVIS_PROJECT=1", seen)
        self.assertTrue(seen[-3].startswith("/tmp/jarvis-prewarm-") or "jarvis-prewarm-" in seen[-3])
        self.assertEqual(seen[-2], "0")  # nothing in its working directory

    def test_failures_are_reported(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("exit 1", prewarm.send(self.stub(d, "echo nope >&2; exit 1\n"), {}))
            self.assertIn("unreadable", prewarm.send(self.stub(d, "echo hi\n"), {}))
            self.assertIn("error: bad", prewarm.send(
                self.stub(d, 'echo \'{"is_error":true,"result":"bad"}\'\n'), {}))
            self.assertTrue(prewarm.send(str(Path(d) / "missing"), {}))

    def test_timeout_kills_it(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(prewarm, "TIMEOUT", 1):
            started = time.time()
            self.assertIn("no answer", prewarm.send(self.stub(d, "sleep 30\n"), {}))
            self.assertLess(time.time() - started, 10)


class Sending(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.stored = [alarm()]
        for p in (mock.patch.object(prewarm, "STATE", Path(self.dir.name) / "prewarm.json"),
                  mock.patch.object(alarms, "alarms", lambda: list(self.stored)),
                  mock.patch.object(prewarm, "RETRY_AFTER", [0, 0, 0]),
                  mock.patch.object(prewarm.time, "sleep", lambda s: None)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.dir.cleanup)

    def now(self, when):
        return mock.patch.object(prewarm, "datetime", wraps=datetime, **{"now.return_value": when})

    def test_sent_once_and_remembered_on_disk(self):
        with mock.patch.object(prewarm, "send", return_value="") as send, self.now(DUE):
            self.assertTrue(prewarm._attempt(alarm()))
        send.assert_called_once()
        saved = json.loads(prewarm.STATE.read_text())["sent"]
        self.assertEqual(list(saved), [ALARM.isoformat(timespec="seconds")])
        self.assertEqual(due([alarm()], DUE, sent=[datetime.fromisoformat(k) for k in saved]), [])

    def test_retries_then_succeeds(self):
        with mock.patch.object(prewarm, "send", side_effect=["no network", "no network", ""]) as send, \
                self.now(DUE):
            self.assertTrue(prewarm._attempt(alarm()))
        self.assertEqual(send.call_count, 3)

    def test_gives_up_and_does_not_hammer(self):
        with mock.patch.object(prewarm, "send", return_value="no network") as send, self.now(DUE):
            self.assertFalse(prewarm._attempt(alarm()))
        self.assertEqual(send.call_count, 4)
        self.assertIn(ALARM.isoformat(timespec="seconds"), json.loads(prewarm.STATE.read_text())["sent"])

    def test_cancelled_or_moved_alarm_is_dropped(self):
        self.stored = [alarm(ALARM + timedelta(minutes=10))]  # moved while waiting
        with mock.patch.object(prewarm, "send") as send, self.now(DUE):
            self.assertFalse(prewarm._attempt(alarm()))
        send.assert_not_called()
        self.assertFalse(prewarm.STATE.exists())

    def test_moved_alarm_gets_its_own_send(self):
        moved = alarm(ALARM + timedelta(minutes=10), made=DUE.isoformat())
        self.assertEqual(due([moved], DUE + timedelta(minutes=1)), [])  # made after its time
        later = alarm(ALARM + timedelta(minutes=10), made=(DUE - timedelta(hours=1)).isoformat())
        self.assertEqual(due([later], DUE + timedelta(minutes=10)), [later["at"]])

    def test_state_is_pruned(self):
        old = ALARM - timedelta(days=5)
        prewarm.STATE.write_text(json.dumps({"sent": {old.isoformat(timespec="seconds"): "x"}}))
        prewarm._remember(ALARM, DUE)
        self.assertEqual(list(prewarm._load()), [ALARM.isoformat(timespec="seconds")])

    def test_off_and_start(self):
        with mock.patch.object(prewarm.config, "CLAUDE_PREWARM", False), \
                mock.patch.object(prewarm.threading, "Thread") as thread:
            prewarm.start()
        thread.assert_not_called()
        with mock.patch.object(prewarm.threading, "Thread") as thread:
            prewarm.start()
        self.assertEqual(thread.call_args.kwargs["name"], "prewarm")  # its own thread

    def test_default_setting(self):
        self.assertTrue(prewarm.config.CLAUDE_PREWARM)
        self.assertEqual(prewarm.config.CLAUDE_PREWARM_MINUTES, 90)


class AlarmRecords(unittest.TestCase):
    def test_add_records_when_it_was_set(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(alarms, "PATH", Path(d) / "a.json"):
            with mock.patch.object(alarms, "datetime", wraps=datetime,
                                   **{"now.return_value": DUE + timedelta(minutes=5)}):
                alarms.add(ALARM)
            self.assertIn("made", alarms.alarms()[0])
            self.assertEqual(prewarm.due(alarms.alarms(), {}, DUE + timedelta(minutes=6), 90), [])


if __name__ == "__main__":
    unittest.main()
