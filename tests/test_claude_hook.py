"""deploy/claude-hook.py: what it sends to Benji's alert socket, run as Claude Code runs it.

Usage: python -m unittest tests.test_claude_hook (a socket of its own; Benji needn't run)
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "deploy" / "claude-hook.py"


class ClaudeHookTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.runtime = Path(self.dir.name)
        self.socket_path = str(self.runtime / "alerts.sock")
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.socket_path)
        self.server.listen(1)
        self.server.settimeout(0.5)
        (self.runtime / "benji-claude").mkdir()

    def tearDown(self):
        self.server.close()
        self.dir.cleanup()

    def run_hook(self, event, window=None, task=None):
        """What the hook sent for event, the session handed a task two minutes ago (None if nothing)."""
        (self.runtime / "benji-claude" / "s1").write_text(str(time.time() - 120))
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("BENJI_", "JARVIS_"))}
        env.update(XDG_RUNTIME_DIR=str(self.runtime), ALERT_SOCKET=self.socket_path)
        if window:
            env["BENJI_WINDOW"] = window
        if task:
            env["BENJI_LOCAL_TASK"] = task
        event = {"session_id": "s1", "cwd": "/home/nate/benji", **event}
        done = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(event), text=True, env=env, timeout=10)
        self.assertEqual(done.returncode, 0)
        try:
            conn, _ = self.server.accept()
        except socket.timeout:
            return None
        with conn:
            return json.loads(conn.makefile().readline())["text"]

    def mute(self, window):
        muted = self.runtime / "benji-claude" / "muted"
        muted.mkdir(exist_ok=True)
        (muted / window).touch()

    def test_windows_from_before_the_rename(self):
        """JARVIS_WINDOW, jarvis-claude/muted and jarvis-claude/say from a window started before
        the rename are still read."""
        old = self.runtime / "jarvis-claude"
        (old / "muted").mkdir(parents=True)
        (old / "muted" / "w1").touch()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BENJI_", "JARVIS_"))}
        env.update(XDG_RUNTIME_DIR=str(self.runtime), ALERT_SOCKET=self.socket_path, JARVIS_WINDOW="w1")
        (self.runtime / "benji-claude" / "s1").write_text(str(time.time() - 120))
        subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"session_id": "s1", "hook_event_name": "Stop"}),
                       text=True, env=env, timeout=10)
        with self.assertRaises(socket.timeout):
            self.server.accept()  # muted
        (old / "say").mkdir()
        (old / "say" / "s1.need").write_text("Pick a voice for me")
        permission = {"hook_event_name": "Notification", "notification_type": "permission_prompt"}
        self.assertEqual(self.run_hook(permission, window="w2"), "Pick a voice for me")
        self.assertFalse((old / "say" / "s1.need").exists())

    def test_the_old_socket_until_benji_has_its_own(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BENJI_", "JARVIS_", "ALERT_"))}
        env.update(XDG_RUNTIME_DIR=str(self.runtime))
        find = [sys.executable, "-c", f"import runpy; print(runpy.run_path({str(HOOK)!r})['SOCKET'])"]
        self.assertEqual(subprocess.run(find, env=env, capture_output=True, text=True).stdout.strip(),
                         str(self.runtime / "benji.sock"))
        (self.runtime / "jarvis.sock").touch()
        self.assertEqual(subprocess.run(find, env=env, capture_output=True, text=True).stdout.strip(),
                         str(self.runtime / "jarvis.sock"))
        (self.runtime / "benji.sock").touch()
        self.assertEqual(subprocess.run(find, env=env, capture_output=True, text=True).stdout.strip(),
                         str(self.runtime / "benji.sock"))

    def test_finished(self):
        self.assertEqual(self.run_hook({"hook_event_name": "Stop"}, window="w1"), "I'm finished in benji.")

    def test_a_muted_window_is_not_said_to_be_finished(self):
        self.mute("w1")
        self.assertIsNone(self.run_hook({"hook_event_name": "Stop"}, window="w1"))
        # What needs you still is, and other windows aren't muted.
        permission = {"hook_event_name": "Notification", "notification_type": "permission_prompt"}
        self.assertEqual(self.run_hook(permission, window="w1"), "I need your permission in benji.")
        self.assertEqual(self.run_hook({"hook_event_name": "Stop"}, window="w2"), "I'm finished in benji.")

    def test_a_local_task_is_named(self):
        self.assertEqual(self.run_hook({"hook_event_name": "Stop", "cwd": "/home/nate"}, window="w1",
                                       task="353 prelab"), "The 353 prelab local task is finished.")
        permission = {"hook_event_name": "Notification", "notification_type": "permission_prompt"}
        self.assertEqual(self.run_hook(permission, task="353 prelab"),
                         "I need your permission in the 353 prelab local task.")

    def test_outside_a_benji_window_mute_flags_do_nothing(self):
        self.mute("w1")
        self.assertEqual(self.run_hook({"hook_event_name": "Stop"}), "I'm finished in benji.")

    # A window's Claude chooses the line (mcp__window__say leaves it in benji-claude/say).
    STOP = {"hook_event_name": "Stop"}
    ASK = {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion"}
    PERMISSION = {"hook_event_name": "Notification", "notification_type": "permission_prompt"}

    def say(self, kind, text, session="s1", age=0):
        folder = self.runtime / "benji-claude" / "say"
        folder.mkdir(exist_ok=True)
        path = folder / f"{session}.{kind}"
        path.write_text(text)
        os.utime(path, (time.time() - age,) * 2)
        return path

    def test_a_chosen_line_is_said_once(self):
        path = self.say("done", "The alarm fix is done, all tests pass")
        self.assertEqual(self.run_hook(self.STOP, window="w1"), "The alarm fix is done, all tests pass")
        self.assertFalse(path.exists())
        self.assertEqual(self.run_hook(self.STOP, window="w1"), "I'm finished in benji.")

    def test_a_chosen_line_for_what_needs_you(self):
        self.say("need", "I need you to pick a Mandarin voice")
        self.assertEqual(self.run_hook(self.ASK, window="w1"), "I need you to pick a Mandarin voice")
        self.assertEqual(self.run_hook(self.ASK, window="w1"), "I need an answer from you in benji.")
        self.say("need", "Please look over the plan for the alarm")
        self.assertEqual(self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "ExitPlanMode"}, window="w1"),
                         "Please look over the plan for the alarm")
        self.say("need", "I need you to approve a test run")
        self.assertEqual(self.run_hook(self.PERMISSION, window="w1"), "I need you to approve a test run")

    def test_done_and_need_lines_are_not_swapped(self):
        done, need = self.say("done", "All finished"), self.say("need", "I need a voice")
        self.assertEqual(self.run_hook(self.ASK, window="w1"), "I need a voice")
        self.assertTrue(done.exists() and not need.exists())  # the turn goes on: its done line waits
        self.assertEqual(self.run_hook(self.STOP, window="w1"), "All finished")
        self.say("need", "I need a voice")  # a need left over when the turn ends isn't for the next one
        self.run_hook(self.STOP, window="w1")
        self.assertEqual(self.run_hook(self.ASK, window="w1"), "I need an answer from you in benji.")

    def test_a_stale_line_is_not_said(self):
        path = self.say("done", "All finished", age=3600)
        self.assertEqual(self.run_hook(self.STOP, window="w1"), "I'm finished in benji.")
        self.assertFalse(path.exists())
        self.say("need", "I need a voice", age=300)
        self.assertEqual(self.run_hook(self.ASK, window="w1"), "I need an answer from you in benji.")

    def test_a_new_prompt_clears_the_lines_left_over(self):
        done, need = self.say("done", "All finished"), self.say("need", "I need a voice")
        self.assertIsNone(self.run_hook({"hook_event_name": "UserPromptSubmit"}, window="w1"))
        self.assertFalse(done.exists() or need.exists())
        self.assertEqual(self.run_hook(self.STOP, window="w1"), "I'm finished in benji.")

    def test_lines_are_kept_to_their_session_and_window_claude(self):
        other = self.say("done", "Someone else's line", session="s2")
        self.assertEqual(self.run_hook(self.STOP, window="w1"), "I'm finished in benji.")
        self.assertTrue(other.exists())
        mine = self.say("done", "All finished")
        self.assertEqual(self.run_hook(self.STOP), "I'm finished in benji.")  # not a Benji window's
        self.assertFalse(mine.exists())
        self.say("done", "All finished")
        self.assertEqual(self.run_hook(self.STOP, window="w1", task="353 prelab"),
                         "The 353 prelab local task is finished.")

    def test_a_muted_window_or_quiet_turn_still_uses_the_line_up(self):
        self.mute("w1")
        path = self.say("done", "All finished")
        self.assertIsNone(self.run_hook(self.STOP, window="w1"))
        self.assertFalse(path.exists())
        self.say("need", "I need a voice")  # and what needs you is still said, with the chosen line
        self.assertEqual(self.run_hook(self.ASK, window="w1"), "I need a voice")
        path = self.say("done", "All finished")
        (self.runtime / "benji-claude" / "s1").write_text(str(time.time()))  # sent a message just now
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BENJI_", "JARVIS_"))}
        env.update(XDG_RUNTIME_DIR=str(self.runtime), ALERT_SOCKET=self.socket_path, BENJI_WINDOW="w2")
        event = {"session_id": "s1", "cwd": "/home/nate/benji", **self.STOP}
        subprocess.run([sys.executable, str(HOOK)], input=json.dumps(event), text=True, env=env, timeout=10)
        self.assertFalse(path.exists())  # the quiet rule kept it unspoken, and it isn't kept for later
        with self.assertRaises(socket.timeout):
            self.server.accept()

    def test_a_line_that_is_not_one_short_plain_sentence_falls_back(self):
        for bad in ("", "   \n ", "word " * 13, "x" * 81, "It is done. All of it is done.",
                    "Run rm -rf build to finish", "I ran `make test`",
                    "The key is sk-abcdefgh12345678", "Token is ghp_abcdefghij", "Open /etc/passwd now",
                    "Pipe it | to grep", "Set A=1 first", "Build 3f2a9c1b7d4e6a80 is ready"):
            with self.subTest(bad=bad):
                path = self.say("done", bad)
                self.assertEqual(self.run_hook(self.STOP, window="w1"), "I'm finished in benji.")
                self.assertFalse(path.exists())

    def test_markdown_urls_and_control_characters_are_stripped(self):
        self.say("done", "**The alarm fix** is\x07 done\n\n see https://example.com/x for [details](http://a.b)\x00")
        self.assertEqual(self.run_hook(self.STOP, window="w1"), "The alarm fix is done see for details")
        self.say("done", "  The   alarm   fix is done, all tests pass.  ")
        self.assertEqual(self.run_hook(self.STOP, window="w1"), "The alarm fix is done, all tests pass.")

    def test_a_folder_or_undecodable_file_in_the_way_changes_nothing(self):
        folder = self.runtime / "benji-claude" / "say"
        folder.mkdir()
        (folder / "s1.done").write_bytes(b"\xff\xfe\x00bad")
        self.assertEqual(self.run_hook(self.STOP, window="w1"), "I'm finished in benji.")
        (folder / "s1.need").mkdir()
        self.assertEqual(self.run_hook(self.ASK, window="w1"), "I need an answer from you in benji.")


if __name__ == "__main__":
    unittest.main()
