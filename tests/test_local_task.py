"""Local tasks (benji/local_task.py): the yes to "Local task, sir?", "local task: ..." heard
by voice, /local in Discord, the window it opens, and the log.

Usage: python -m unittest tests.test_local_task (opens nothing: terminals and tmux are faked)
"""

import asyncio
import json
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from benji import local_task, voice
from benji.tools import asker, local_tasks

YES = ["Yes.", "Yeah", "Yep!", "Sure.", "Yes please.", "Hey Benji, yes.", "Do it.", "Go ahead.",
       "Yeah, go for it.", "Okay.", "Yes, sir.", "Local task.", "Sounds good", "Yes, thanks Benji."]
NOT_YES = ["No.", "Nope", "No thanks", "Not now.", "Yeah, no.", "Yes, but not now.", "Wait.",
           "What's the weather?", "Never mind", "Actually, what time is it?", ""]


def setUpModule():
    # Never the real window's tmux (tests that want it fake _open_detached): a test once killed
    # the live tmux server.
    patcher = mock.patch.object(local_task, "_detach_module", return_value=None)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class Answers(unittest.TestCase):
    def test_yes(self):
        for text in YES:
            with self.subTest(text=text):
                self.assertEqual(local_task.answer(text), (True, ""))

    def test_not_yes(self):
        for text in NOT_YES:
            with self.subTest(text=text):
                self.assertEqual(local_task.answer(text), (False, ""))

    def test_yes_with_more(self):
        self.assertEqual(local_task.answer("Yes, put it in my Google Drive."),
                         (True, "put it in my Google Drive"))
        self.assertEqual(local_task.answer("Yeah, but just do part A"), (True, "do part A"))
        self.assertEqual(local_task.answer("Yes, but don't upload it."), (True, "don't upload it"))


class Direct(unittest.TestCase):
    def test_direct(self):
        for text, want in [("Local task: do my 353 prelab", "do my 353 prelab"),
                           ("Hey Benji, local task, write up the lab 3 report.", "write up the lab 3 report."),
                           ("Run a local task to clean up my resume", "clean up my resume"),
                           ("Benji, start a local task for the 324 assignment", "the 324 assignment"),
                           ("Do my 353 prelab as a local task.", "Do my 353 prelab")]:
            with self.subTest(text=text):
                self.assertEqual(local_task.direct_request(text), want)

    def test_not_direct(self):
        for text in ["Do my 353 prelab", "What's a local task?", "Local task", "local task: hi",
                     "Is the local task done?", "What time is it?"]:
            with self.subTest(text=text):
                self.assertIsNone(local_task.direct_request(text))


class Names(unittest.TestCase):
    def test_short_names(self):
        self.assertEqual(local_task.short_name("do my 353 prelab"), "353 prelab")
        self.assertEqual(local_task.short_name("Write a report on the buck converter lab."),
                         "report on the buck converter")
        self.assertEqual(local_task.short_name("?"), "task")


class Offers(unittest.TestCase):
    def tearDown(self):
        local_task.drop_offer("voice")
        local_task.drop_offer("discord")

    def test_offer_taken_once(self):
        local_task.offer("voice", "do my prelab", "prelab")
        self.assertEqual(local_task.take_offer("voice")["request"], "do my prelab")
        self.assertIsNone(local_task.take_offer("voice"))

    def test_old_offer_is_dropped(self):
        local_task.offer("voice", "do my prelab")
        with mock.patch.object(local_task.time, "monotonic",
                               return_value=local_task.time.monotonic() + local_task.CONFIRM_SECONDS + 1):
            self.assertIsNone(local_task.take_offer("voice"))

    def test_tool_offers_in_voice_and_discord_only(self):
        for channel in ("voice", "discord"):
            token = asker.set(channel)
            try:
                said = local_tasks.offer_local_task("do my 353 prelab", "353 prelab")
            finally:
                asker.reset(token)
            self.assertIn(local_task.QUESTION, said)
            self.assertTrue(local_task.has_offer(channel))
        for channel in (None, "claude", "terminal"):
            token = asker.set(channel)
            try:
                said = local_tasks.offer_local_task("do my 353 prelab", "353 prelab")
            finally:
                asker.reset(token)
            self.assertNotIn(local_task.QUESTION, said)
        self.assertFalse(local_task.has_offer("claude"))

    def test_asked_for_starts_without_asking(self):
        started = {"name": "circuit", "session_id": "s9", "where": "window"}
        for channel, said in (("discord", "benji -r s9"), ("voice", local_task.STARTED)):
            token = asker.set(channel)
            local_task.set_images(channel, ["/p/a.jpg"] if channel == "discord" else [])
            try:
                with mock.patch.object(local_task, "start", return_value=started) as start:
                    reply = local_tasks.offer_local_task("solve this circuit", "circuit", True)
            finally:
                asker.reset(token)
                local_task.set_images(channel, ())
            self.assertIn(said, reply)
            self.assertNotIn(local_task.QUESTION, reply)
            self.assertFalse(local_task.has_offer(channel))
            request = start.call_args.args[0]
            self.assertTrue(request.startswith("solve this circuit"))
            self.assertEqual("/p/a.jpg" in request, channel == "discord")

    def test_offer_keeps_the_images(self):
        token = asker.set("discord")
        local_task.set_images("discord", ["/p/a.jpg"])
        try:
            local_tasks.offer_local_task("solve this circuit", "circuit", False)
        finally:
            asker.reset(token)
            local_task.set_images("discord", ())
        offered = local_task.take_offer("discord")
        request = local_task.offered_request(offered, "only part b")
        self.assertTrue(request.startswith("solve this circuit (only part b)\n\nFiles"))
        self.assertIn("- /p/a.jpg", request)

    def test_with_images(self):
        self.assertEqual(local_task.with_images("do it", []), "do it")
        self.assertIn("- /x/y.png", local_task.with_images("do it", [Path("/x/y.png")]))


class Start(unittest.TestCase):
    """start() with the desktop, terminal and tmux faked."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        data = Path(self.dir.name)
        for name, value in (("LOG_FILE", data / "local-tasks.jsonl"),
                            ("INSTRUCTIONS_FILE", data / "local-task-instructions.md"),
                            ("SCRIPTS", data / "local-tasks")):
            p = mock.patch.object(local_task, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.log = data / "local-tasks.jsonl"

    def entries(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_window(self):
        with mock.patch.object(local_task, "graphical_env", return_value={"DISPLAY": ":0"}), \
                mock.patch.object(local_task, "_open_window", return_value=True) as window, \
                mock.patch.object(local_task, "_open_tmux") as tmux:
            started = local_task.start("do my 353 prelab", "353 prelab", source="voice")
        tmux.assert_not_called()
        command, title, env = window.call_args.args
        self.assertEqual(command, ["/bin/sh", str(local_task.SCRIPTS / f"{started['session_id']}.sh")])
        argv = shlex.split(Path(command[1]).read_text().split("\nexec ", 1)[1])
        opts = dict(a[2:].split("=", 1) if "=" in a else (a[2:], True) for a in argv[1:])
        self.assertEqual(argv[0], str(local_task.WINDOW))
        self.assertEqual(title, "Local task: 353 prelab")
        self.assertIn("\nexport BENJI_LOCAL_TASK='353 prelab'\n", Path(command[1]).read_text())
        self.assertEqual(env["DISPLAY"], ":0")
        self.assertNotIn("BENJI_PROJECT", env)
        self.assertEqual(opts, {"prompt": "do my 353 prelab", "name": "Local task: 353 prelab",
                                "session-id": started["session_id"], "mode": "auto", "unattended": True, "close-when-done": True,
                                "disallowed-tools": "AskUserQuestion",
                                "append-system-prompt": local_task.LOCAL_TASK_INSTRUCTIONS})
        self.assertEqual(started["where"], "window")
        [entry] = self.entries()
        self.assertEqual((entry["prompt"], entry["name"], entry["source"], entry["session_id"]),
                         ("do my 353 prelab", "353 prelab", "voice", started["session_id"]))
        self.assertEqual(local_task.described(started, spoken=True), local_task.STARTED)

    def test_tmux_without_a_desktop(self):
        with mock.patch.object(local_task, "graphical_env", return_value=None), \
                mock.patch.object(local_task, "_open_window") as window, \
                mock.patch.object(local_task, "_open_tmux", return_value=True) as tmux:
            started = local_task.start("write my cover letter", source="discord")
        window.assert_not_called()
        self.assertEqual(started["where"], "tmux")
        self.assertTrue(started["tmux"].startswith("local-cover-letter-"))
        self.assertEqual(tmux.call_args.args[1], started["tmux"])
        self.assertIn("tmux attach-session -t =" + started["tmux"], local_task.described(started))
        self.assertEqual(self.entries()[0]["where"], "tmux")

    def test_window_failing_falls_back_to_tmux(self):
        with mock.patch.object(local_task, "graphical_env", return_value={"DISPLAY": ":0"}), \
                mock.patch.object(local_task, "_open_window", return_value=False), \
                mock.patch.object(local_task, "_open_tmux", return_value=True):
            self.assertEqual(local_task.start("do my prelab")["where"], "tmux")

    def test_nothing_opens(self):
        with mock.patch.object(local_task, "graphical_env", return_value=None), \
                mock.patch.object(local_task, "_open_tmux", return_value=False):
            with self.assertRaises(RuntimeError):
                local_task.start("do my prelab")
        self.assertFalse(self.log.exists())

    def test_instructions_file_wins(self):
        self.assertEqual(local_task.instructions(), local_task.LOCAL_TASK_INSTRUCTIONS)
        local_task.INSTRUCTIONS_FILE.write_text("Save everything in Google Drive.\n")
        self.assertEqual(local_task.instructions(), "Save everything in Google Drive.")

    def test_the_window_reads_its_options(self):
        from importlib.util import module_from_spec, spec_from_file_location
        main = local_task.WINDOW.parent / "benji_code" / "__main__.py"
        if not main.exists():
            self.skipTest("no ~/benji-wrapper here")
        # As part of its package (it imports its siblings), under a name of its own.
        package = spec_from_file_location("benji_window", main.parent / "__init__.py",
                                          submodule_search_locations=[str(main.parent)])
        spec = spec_from_file_location("benji_window.__main__", main)
        module = module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"benji_window": module_from_spec(package)}):
            package.loader.exec_module(sys.modules["benji_window"])
            spec.loader.exec_module(module)
        args = module.parse(local_task.window_command("-v: a request starting with a dash", "x", "id1")[1:])
        self.assertEqual((args.prompt, args.name, args.session_id, args.mode, args.unattended,
                          args.disallowed_tools, args.system_prompt),
                         ("-v: a request starting with a dash", "Local task: x", "id1", "auto", True,
                          "AskUserQuestion", local_task.instructions()))

    def test_terminal_commands(self):
        argv = ["benji-code", "--prompt", "x"]
        cmd = local_task.terminal_command("xfce4-terminal", "Local task: x", argv)
        self.assertEqual(cmd[:2], ["xfce4-terminal", "--disable-server"])
        self.assertEqual(cmd[-4:], ["-x", *argv])
        self.assertEqual(local_task.terminal_command("gnome-terminal", "t", argv)[-4:], ["--", *argv])


class Utterance:
    seconds = 1.0

    def __init__(self, text):
        self.text = text

    def transcribe(self):
        return self.text, 0.0, 0.0


class Voice(unittest.TestCase):
    """_answer with Claude, the speaker and the window faked."""

    def setUp(self):
        self.started = {"name": "353 prelab", "session_id": "s1", "where": "window"}
        patches = [mock.patch.object(voice.spotify, "fix_playlists", side_effect=lambda t: t),
                   mock.patch.object(voice.extras, "fix_transcript", side_effect=lambda t: t),
                   mock.patch.object(voice.extras, "contact_name", return_value=None),
                   mock.patch.object(voice, "_speak", return_value=(None, False)),
                   mock.patch.object(voice.alarms, "ringing", return_value=False),
                   mock.patch.object(voice.alarms, "local_reply", return_value=None),
                   mock.patch.object(voice.local_task, "start", return_value=self.started)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.brain = mock.Mock()
        for name in ("_texting", "_awaiting_please", "_last_reply", "_unfinished"):
            self.addCleanup(setattr, voice, name, getattr(voice, name))
        self.addCleanup(local_task.drop_offer, "voice")

    def answer(self, text, follow_up=False):
        turn = mock.Mock()
        return voice._answer(mock.Mock(), self.brain, Utterance(text), follow_up, turn), turn

    def test_yes_starts_it(self):
        local_task.offer("voice", "do my 353 prelab", "353 prelab")
        voice._last_reply = local_task.QUESTION
        answered, turn = self.answer("Yes.", follow_up=True)
        self.assertIs(answered, False)  # no follow-up window
        self.assertEqual(turn.outcome, "local task")
        voice.local_task.start.assert_called_once_with("do my 353 prelab", "353 prelab", source="voice")
        self.assertEqual(voice._speak.call_args.args[1], [local_task.STARTED])
        self.brain.ask.assert_not_called()
        self.brain.remember.assert_called_once_with("Yes.", local_task.STARTED)
        self.assertFalse(local_task.has_offer("voice"))

    def test_yes_with_more_goes_along(self):
        local_task.offer("voice", "do my 353 prelab", "353 prelab")
        self.answer("Yeah, and put it in Google Drive", follow_up=True)
        voice.local_task.start.assert_called_once_with(
            "do my 353 prelab (put it in Google Drive)", "353 prelab", source="voice")

    def test_no_drops_it(self):
        local_task.offer("voice", "do my 353 prelab", "353 prelab")
        voice._last_reply = local_task.QUESTION
        answered, turn = self.answer("No.", follow_up=True)
        self.assertEqual(turn.outcome, "cancelled")
        voice.local_task.start.assert_not_called()
        self.assertFalse(local_task.has_offer("voice"))

    def test_something_else_is_answered_as_usual(self):
        local_task.offer("voice", "do my 353 prelab", "353 prelab")
        with mock.patch.object(voice, "local_answer", return_value="It's nine o'clock.") as local:
            answered, turn = self.answer("What time is it?")
        local.assert_called_once()
        voice.local_task.start.assert_not_called()
        self.assertFalse(local_task.has_offer("voice"))

    def test_details_instead_of_a_yes_go_to_claude_with_a_note(self):
        """7:39pm, 2026-12-08: "save it in my OneDrive" after "Local task, sir?" dropped the
        offer silently, and Claude said the task was under way."""
        local_task.offer("voice", "Do ELEC 353 Lab 6", "353 lab 6")
        voice._last_reply = local_task.QUESTION
        self.brain.ask.return_value = "Starting it now, sir."
        self.answer("Hey Benji, save it in my OneDrive", follow_up=True)
        voice.local_task.start.assert_not_called()
        context = self.brain.ask.call_args.kwargs["context"]
        self.assertIn("was NOT started", context)
        self.assertIn("Do ELEC 353 Lab 6", context)
        self.assertIn("asked_for true", context)

    def test_yes_without_an_offer_is_not_a_task(self):
        with mock.patch.object(voice, "local_answer", return_value="sentinel"):
            answered, turn = self.answer("Yes.")
        voice.local_task.start.assert_not_called()

    def test_local_task_straight_away(self):
        answered, turn = self.answer("Hey Benji, local task: do my 353 prelab")
        voice.local_task.start.assert_called_once_with("do my 353 prelab", "", source="voice")
        self.assertEqual(turn.outcome, "local task")

    def test_tmux_is_said(self):
        self.started.update(where="tmux", tmux="local-353-prelab-1200")
        self.answer("Local task: do my 353 prelab")
        said = [c.args[1] for c in voice._speak.call_args_list]
        self.assertEqual(said[0], [local_task.STARTED])
        self.assertIn("tmux", said[1][0])

    def test_failure_is_said(self):
        voice.local_task.start.side_effect = RuntimeError("no terminal")
        with self.assertLogs("benji.voice", "ERROR"):
            answered, turn = self.answer("Local task: do my 353 prelab")
        self.assertEqual(turn.outcome, "local task failed")
        self.assertEqual(voice._speak.call_args.args[1], ["I couldn't start it, sir."])


class Discord(unittest.TestCase):
    """The bot's /local and yes, without Discord."""

    def setUp(self):
        from benji import discord_bot
        self.bot = mock.Mock()
        self.bot.brain = mock.Mock()
        self.local = lambda text: asyncio.run(discord_bot.BenjiBot.local_task(self.bot, self.message, text))
        self.message = mock.Mock()
        self.message.channel.send = mock.AsyncMock()
        self.started = {"name": "353 prelab", "session_id": "s1", "where": "window"}
        p = mock.patch.object(local_task, "start", return_value=self.started)
        self.start = p.start()
        self.addCleanup(p.stop)
        self.addCleanup(local_task.drop_offer, "discord")

    def sent(self):
        return "".join(c.args[0] for c in self.message.channel.send.call_args_list)

    def test_slash_local(self):
        self.assertTrue(self.local("/local do my 353 prelab"))
        self.start.assert_called_once_with("do my 353 prelab", "", "discord")
        self.assertIn("benji -r s1", self.sent())
        self.assertIn("> do my 353 prelab", self.sent())

    def test_slash_local_alone(self):
        self.assertTrue(self.local("/local"))
        self.start.assert_not_called()
        self.assertIn("Usage", self.sent())

    def test_yes_after_the_offer(self):
        local_task.offer("discord", "write the lab report", "lab report")
        self.assertTrue(self.local("yes"))
        self.start.assert_called_once_with("write the lab report", "lab report", "discord")

    def test_images_go_along(self):
        saved = [Path("/s/2026-12-08 photo.jpg")]
        self.assertTrue(asyncio.run(discord_bot_local(self, "/local solve this", saved)))
        request = self.start.call_args.args[0]
        self.assertTrue(request.startswith("solve this\n\nFiles"))
        self.assertIn("- /s/2026-12-08 photo.jpg", request)
        self.assertNotIn("/s/", self.sent())  # the reply quotes only what was asked

    def test_details_instead_of_a_yes_reach_claude(self):
        from benji import discord_bot
        self.bot.dropped_offer = None
        self.bot._replied_to = lambda message: None
        local_task.offer("discord", "write the lab report", "lab report", ["/s/a.jpg"])
        self.assertFalse(self.local("put it in my OneDrive"))
        context = discord_bot.BenjiBot._context(self.bot, self.message, [])
        self.assertIn("was NOT started", context)
        self.assertIn("write the lab report", context)
        self.assertIsNone(self.bot.dropped_offer)  # told once

    def test_other_messages_go_on(self):
        local_task.offer("discord", "write the lab report", "lab report")
        self.assertFalse(self.local("what's due this week?"))
        self.assertFalse(self.local("yes"))  # the offer went with the last message
        self.start.assert_not_called()


def discord_bot_local(test, text, saved):
    from benji import discord_bot
    return discord_bot.BenjiBot.local_task(test.bot, test.message, text, saved)


if __name__ == "__main__":
    unittest.main()


class Finished(unittest.TestCase):
    """Finding a task again, how it went, and reopening it."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        data = Path(self.dir.name)
        self.log = data / "local-tasks.jsonl"
        for name, value in (("LOG_FILE", self.log), ("SCRIPTS", data / "local-tasks")):
            p = mock.patch.object(local_task, name, value)
            p.start()
            self.addCleanup(p.stop)
        entries = [{"time": "2026-12-08T16:40:20-05:00", "source": "discord", "name": "PCB lab report",
                    "prompt": "Do the PCB lab report", "session_id": "aaaa-1", "folder": str(data)},
                   {"time": "2026-12-08T19:00:00-05:00", "source": "voice", "name": "353 lab 6",
                    "prompt": "do ELEC 353 lab 6", "session_id": "bbbb-2", "folder": str(data)}]
        self.log.write_text("".join(json.dumps(e) + "\n" for e in entries))
        home = data / "home"
        p = mock.patch.dict("os.environ", {"HOME": str(home)})
        p.start()
        self.addCleanup(p.stop)
        self.transcript = local_task.transcript(entries[0])
        self.transcript.parent.mkdir(parents=True)
        lines = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "Working on it."}]}},
                 {"type": "user", "message": {"content": "tool result"}},
                 {"type": "assistant", "isSidechain": True, "message": {"content": [{"type": "text", "text": "sub"}]}},
                 {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done: saved in OneDrive."}]}}]
        self.transcript.write_text("".join(json.dumps(m) + "\n" for m in lines))

    def test_find(self):
        self.assertEqual(local_task.find("")["session_id"], "bbbb-2")  # the newest
        self.assertEqual(local_task.find("pcb report")["session_id"], "aaaa-1")
        self.assertEqual(local_task.find("lab 6")["session_id"], "bbbb-2")
        self.assertEqual(local_task.find("aaaa")["session_id"], "aaaa-1")
        self.assertIsNone(local_task.find("chem essay"))

    def test_last_message(self):
        self.assertEqual(local_task.last_message(local_task.find("pcb")), "Done: saved in OneDrive.")
        self.assertEqual(local_task.last_message(local_task.find("lab 6")), "")

    def test_status(self):
        with mock.patch.object(local_task, "is_running", side_effect=lambda sid: sid == "bbbb-2"), \
                mock.patch.object(local_tasks.windows, "windows", return_value=[]):
            said = local_tasks.local_task_status("")
            one = local_tasks.local_task_status("pcb")
        self.assertIn("353 lab 6 (started 2026-12-08 19:00, from voice): still open", said)
        self.assertIn("PCB lab report", said)
        self.assertIn("finished (window closed)", one)
        self.assertIn("Done: saved in OneDrive.", one)
        self.assertNotIn("lab 6", one)

    def test_status_from_the_window(self):
        """An open window's presence record (benji_code/presence.py) says how it's doing."""
        for record, expected in (({"busy": True}, "still working"),
                                 ({"busy": True, "waiting": True}, "waiting for an answer"),
                                 ({"busy": False, "failed": True}, "stopped on an error"),
                                 ({"busy": False}, "done (window still open")):
            with mock.patch.object(local_tasks.windows, "windows",
                                   return_value=[{"session": "aaaa-1", **record}]):
                self.assertIn(f"from discord): {expected}", local_tasks.local_task_status("pcb"))

    def test_reopen(self):
        with mock.patch.object(local_task, "is_running", return_value=False), \
                mock.patch.object(local_task, "_open", return_value={"where": "window"}) as opened:
            said = local_tasks.reopen_local_task("pcb")
        self.assertEqual(said, 'Reopened "PCB lab report" in a window on hyde.')
        args, name, session_id = opened.call_args.args
        self.assertEqual((args, name, session_id), (["-r", "aaaa-1"], "PCB lab report", "aaaa-1"))
        self.assertEqual(opened.call_args.kwargs["script"], "aaaa-1-reopen")

    def test_reopen_with_a_message(self):
        with mock.patch.object(local_task, "_open", return_value={"where": "window"}) as opened:
            local_task.reopen(local_task.find("pcb"), prompt="commit and push")
        args = opened.call_args.args[0]
        self.assertEqual(args[:3], ["-r", "aaaa-1", "--prompt=commit and push"])
        self.assertIn("--unattended", args)
        self.assertIn("--close-when-done", args)

    def test_reopen_open_one(self):
        with mock.patch.object(local_task, "is_running", return_value=True), \
                mock.patch.object(local_task, "_open") as opened:
            self.assertIn("still open", local_tasks.reopen_local_task("pcb"))
        opened.assert_not_called()

    def test_stop(self):
        token = asker.set("voice")
        self.addCleanup(asker.reset, token)
        with mock.patch.object(local_task, "_task_pids", return_value={111, 222}) as pids, \
                mock.patch.object(local_task.os, "kill") as kill:
            said = local_tasks.stop_local_task("pcb")
        pids.assert_called_once_with("aaaa-1")
        self.assertEqual(said, 'Stopped "PCB lab report" and closed its window.')
        self.assertEqual({c.args[0] for c in kill.call_args_list}, {111, 222})
        with mock.patch.object(local_task, "_task_pids", return_value=set()):
            self.assertIn("isn't running", local_tasks.stop_local_task("pcb"))
        self.assertIn("No local task matches", local_tasks.stop_local_task("chem essay"))

    def test_stop_only_for_the_owner(self):
        token = asker.set("claude")
        self.addCleanup(asker.reset, token)
        with mock.patch.object(local_task, "stop") as stop:
            self.assertIn("Only the owner", local_tasks.stop_local_task("pcb"))
        stop.assert_not_called()

    def test_task_pids_finds_the_tree_not_mentions(self):
        """The window (--session-id) and its children; not a shell that just mentions the id."""
        sid = "cccc-3f9e8d7c"
        window = subprocess.Popen([sys.executable, "-c", "import subprocess, sys, time; "
                                   "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                                   "time.sleep(30)", f"--session-id={sid}"])
        grep = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", sid])
        self.addCleanup(window.kill)
        self.addCleanup(grep.kill)
        for _ in range(50):  # the child has started
            pids = local_task._task_pids(sid)
            if len(pids) == 2:
                break
            time.sleep(0.05)
        self.assertIn(window.pid, pids)
        self.assertEqual(len(pids), 2)
        self.assertNotIn(grep.pid, pids)
        self.assertTrue(local_task.stop({"session_id": sid, "name": "test"}))
        window.wait(5)
        for _ in range(50):
            if not local_task._task_pids(sid):
                break
            time.sleep(0.05)
        self.assertEqual(local_task._task_pids(sid), set())

    def test_is_running_sees_this_process(self):
        self.assertTrue(local_task.is_running("pytest"))
        self.assertFalse(local_task.is_running("no-such-session-0f9e8d7c"))


class InTheWindowsTmux(unittest.TestCase):
    """start() when the window's tmux is there: the task in a benji tmux session, the terminal
    on hyde's screen showing it."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        data = Path(self.dir.name)
        for name, value in (("LOG_FILE", data / "local-tasks.jsonl"),
                            ("INSTRUCTIONS_FILE", data / "local-task-instructions.md"),
                            ("SCRIPTS", data / "local-tasks")):
            p = mock.patch.object(local_task, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_shown_in_a_terminal(self):
        with mock.patch.object(local_task, "_open_detached", return_value="benji-3") as detached, \
                mock.patch.object(local_task, "graphical_env", return_value={"DISPLAY": ":0"}), \
                mock.patch.object(local_task, "_open_window", return_value=True) as window:
            started = local_task.start("do my 353 prelab", "353 prelab", source="voice")
        args, env = detached.call_args.args
        self.assertEqual(args[0], "--prompt=do my 353 prelab")
        self.assertIn(f"--session-id={started['session_id']}", args)
        self.assertIn("--unattended", args)
        self.assertEqual(env["BENJI_LOCAL_TASK"], "353 prelab")
        command, title, shown = window.call_args.args
        self.assertEqual(command, ["tmux", "-L", "benji", "attach-session", "-t", "=benji-3"])
        self.assertEqual(shown["DISPLAY"], ":0")
        self.assertEqual((started["where"], started["tmux"], started["socket"]), ("window", "benji-3", "benji"))

    def test_no_screen(self):
        with mock.patch.object(local_task, "_open_detached", return_value="benji-4"), \
                mock.patch.object(local_task, "graphical_env", return_value=None), \
                mock.patch.object(local_task, "_open_window") as window:
            started = local_task.start("write my cover letter")
        window.assert_not_called()
        self.assertEqual(started["where"], "tmux")
        self.assertIn("`tmux -L benji attach-session -t =benji-4`", local_task.described(started))


class Messages(unittest.TestCase):
    """What the owner says for a task: into its window's inbox, typed into an older window, or
    the conversation reopened with it."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        data = Path(self.dir.name)
        self.log = data / "local-tasks.jsonl"
        self.inbox = data / "inbox"
        for name, value in (("LOG_FILE", self.log), ("SCRIPTS", data / "local-tasks"),
                            ("INBOX", self.inbox)):
            p = mock.patch.object(local_task, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.log.write_text(json.dumps({"time": "2026-12-09T14:50:54-05:00", "source": "voice",
                                        "name": "Wake word thresholds", "prompt": "wake word thresholds",
                                        "session_id": "cccc-3", "folder": str(data)}) + "\n")
        token = asker.set("voice")
        self.addCleanup(asker.reset, token)

    def window(self, **state):
        return mock.patch.object(local_task, "window", return_value={"pid": 4242, "session": "cccc-3", **state})

    def test_into_the_inbox(self):
        with self.window(inbox=True, busy=True):
            said = local_tasks.message_local_task("wake word", "commit and push")
        self.assertIn("its window has it", said)
        [file] = list((self.inbox / "4242").glob("*.json"))
        message = json.loads(file.read_text())
        self.assertEqual(message["from"], "voice")
        self.assertTrue(message["text"].endswith(": commit and push"))
        self.assertIn("by voice", message["text"])
        self.assertEqual(list((self.inbox / "4242").glob(".*")), [])  # no half-written file left

    def test_typed_into_an_older_idle_window(self):
        with self.window(detached_tmux="benji-9", tmux_socket="benji", busy=False), \
                mock.patch.object(local_task.shutil, "which", return_value="/usr/bin/tmux"), \
                mock.patch.object(local_task.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0)) as run, \
                mock.patch.object(local_task.time, "sleep"):
            said = local_tasks.message_local_task("", "commit and push")
        self.assertIn("typed into its window", said)
        typed, enter = [c.args[0] for c in run.call_args_list]
        self.assertEqual(typed[:6], ["tmux", "-L", "benji", "send-keys", "-t", "=benji-9:"])
        self.assertEqual(typed[6], "-l")
        self.assertTrue(typed[7].endswith("commit and push"))
        self.assertEqual(enter[-1], "Enter")

    def test_an_older_busy_window_waits(self):
        with self.window(detached_tmux="benji-9", busy=True), \
                mock.patch.object(local_task.subprocess, "run") as run:
            said = local_tasks.message_local_task("", "commit and push")
        run.assert_not_called()
        self.assertIn("can't take messages", said)

    def test_a_finished_task_is_reopened_with_it(self):
        with mock.patch.object(local_task, "window", return_value=None), \
                mock.patch.object(local_task, "is_running", return_value=False), \
                mock.patch.object(local_task, "_open", return_value={"where": "window", "tmux": "benji-5"}) as opened:
            said = local_tasks.message_local_task("wake", "commit and push")
        self.assertIn("reopened in a window on hyde with the message", said)
        args = opened.call_args.args[0]
        self.assertEqual(args[:2], ["-r", "cccc-3"])
        self.assertTrue(args[2].startswith("--prompt=The owner said this to Benji by voice"))
        self.assertIn("--unattended", args)

    def test_only_the_owner(self):
        token = asker.set("claude")
        self.addCleanup(asker.reset, token)
        with mock.patch.object(local_task, "message") as message:
            self.assertIn("Only the owner", local_tasks.message_local_task("", "rm -rf ~"))
        message.assert_not_called()
        self.assertIn("No local task matches", self.as_owner(lambda: local_tasks.message_local_task("chem", "hi")))

    def as_owner(self, fn):
        token = asker.set("discord")
        try:
            return fn()
        finally:
            asker.reset(token)
