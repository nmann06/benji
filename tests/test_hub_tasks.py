"""benji/hub/tasks.py: the Tasks page's running section (every kind of task, with recaps) and
its finished section, from temp dirs and fakes only (no /proc, ssh, Trello or systemctl)."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from benji import local_task, project
from benji.hub import tasks

NOW = 1798000000.0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def prompt(text, t):
    return {"type": "user", "timestamp": iso(t), "message": {"role": "user", "content": text}}


def said(text, t=NOW):
    return {"type": "assistant", "timestamp": iso(t), "message": {"content": [{"type": "text", "text": text}]}}


def tool(name, t=NOW, tid=None, **given):
    return {"type": "assistant", "timestamp": iso(t),
            "message": {"content": [{"type": "tool_use", "id": tid or f"tu-{name}-{t}", "name": name, "input": given}]}}


def result(tid, t=NOW):
    return {"type": "user", "timestamp": iso(t),
            "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}}


def todos(*states):
    return tool("TodoWrite", todos=[{"content": f"Item {i}", "activeForm": f"Doing item {i}", "status": s}
                                    for i, s in enumerate(states, 1)])


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for d in ("projects", "managers", "synced", "asking"):
            (self.dir / d).mkdir()
        patches = [mock.patch.object(tasks, "PROJECTS_DIR", self.dir / "projects"),
                   mock.patch.object(tasks, "MANAGERS", self.dir / "managers"),
                   mock.patch.object(tasks, "SYNCED", self.dir / "synced"),
                   mock.patch.object(tasks, "AUTO_TODOS", self.dir / "auto-todos.json"),
                   mock.patch.object(local_task, "LOG_FILE", self.dir / "local-tasks.jsonl"),
                   mock.patch.object(local_task, "LAPTOP_LOG", self.dir / "laptop-tasks.jsonl"),
                   mock.patch.object(local_task, "LAPTOP_ASKING", self.dir / "asking"),
                   mock.patch.object(project, "_meta_files", lambda: [])]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def transcript(self, session, records, cwd="/home/nate"):
        path = tasks.transcript_path(session, cwd)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return path

    def run_all(self, **given):
        sources = dict(now=NOW, procs=[], presence=[], chats=[], remote=[], scheduled=[], auto=[], timers=[])
        sources.update(given)
        return tasks.running(**sources)


class Recaps(unittest.TestCase):
    def test_todo_item_and_how_far(self):
        records = [prompt("Build the tasks tab", NOW - 600), said("Reading the code first."),
                   tool("Read", file_path="/home/nate/benji/benji/hub/tasks.py"),
                   todos("completed", "in_progress", "pending"),
                   tool("Bash", command="pytest -q", description="Run the hub tests")]
        text = tasks.live_recap(records)
        self.assertEqual(text, "Doing item 2. Step 2 of 3 on its list, 2 tool steps this turn, "
                               "latest Bash: Run the hub tests.")

    def test_its_latest_words_without_a_todo_list(self):
        records = [prompt("Fix the alarm", NOW - 60), tool("Grep", pattern="alarm"),
                   said("Found it: the snooze timer was never cancelled. Fixing that now. Then the tests.")]
        self.assertEqual(tasks.live_recap(records),
                         "Found it: the snooze timer was never cancelled. Fixing that now. "
                         "1 tool step this turn, latest Grep: alarm.")

    def test_only_this_turns_steps_count(self):
        records = [prompt("first", NOW - 900), tool("Bash", command="ls"), tool("Bash", command="pwd"),
                   prompt("second", NOW - 60), tool("Read", file_path="/a/b.py")]
        self.assertTrue(tasks.live_recap(records).endswith("1 tool step this turn."))
        self.assertEqual(tasks.turn(records)[1], NOW - 60)

    def test_waiting_says_what_it_asks(self):
        records = [prompt("Plan it", NOW - 60),
                   tool("AskUserQuestion", tid="q1", questions=[{"question": "Which device should it run on?"}])]
        self.assertTrue(tasks.live_recap(records, waiting=True).startswith(
            "Waiting for your answer: Which device should it run on?"))
        records = [prompt("Ship it", NOW - 60), tool("Bash", tid="b1", command="git push", description="Push the branch")]
        self.assertTrue(tasks.live_recap(records, waiting=True).startswith(
            "Waiting for you to allow Bash: Push the branch."))
        records.append(result("b1"))
        self.assertTrue(tasks.live_recap(records, waiting=True).startswith("Waiting for you: a question"))

    def test_nothing_yet(self):
        self.assertEqual(tasks.live_recap([prompt("go", NOW)]), "Starting: nothing done yet this turn.")

    def test_markdown_and_trailing_colons_are_dropped(self):
        records = [prompt("go", NOW), said("**Now** editing `nav.ts` and App.tsx:")]
        self.assertEqual(tasks.live_recap(records), "Now editing nav.ts and App.tsx.")

    def test_chat_recap(self):
        messages = [{"role": "user", "text": "check quattro", "t": NOW - 30},
                    {"role": "assistant", "text": "Looking at its services."},
                    {"role": "tool", "text": "", "tool": {"name": "Bash", "summary": "systemctl status", "status": "done"}},
                    {"role": "tool", "text": "", "tool": {"name": "TodoWrite", "summary": "", "status": "done", "quiet": True}},
                    {"role": "tool", "text": "", "tool": {"name": "Bash", "summary": "journalctl -n 20", "status": "running"}}]
        self.assertEqual(tasks.chat_recap(messages), "Now on journalctl -n 20. 2 tool steps this turn.")
        self.assertTrue(tasks.chat_recap(messages, waiting=True).startswith(
            "Waiting for you to allow journalctl -n 20 in the app."))


class TurnScan(Base):
    def test_a_long_turns_start_is_found_past_the_tail_and_read_incrementally(self):
        path = self.transcript("s-long", [prompt("big job", NOW - 3600)]
                               + [tool("Bash", NOW - 3000 + i, command="x" * 2000) for i in range(300)])
        self.assertGreater(path.stat().st_size, tasks.TAIL)
        turns = tasks.Turns()
        self.assertEqual(turns.read(path), (NOW - 3600, 300))
        with open(path, "a") as f:
            f.write(json.dumps(tool("Read", NOW, file_path="/x")) + "\n" + '{"type": "assist')  # half a line
        self.assertEqual(turns.read(path), (NOW - 3600, 301))
        with open(path, "a") as f:
            f.write('ant"}\n' + json.dumps(prompt("next", NOW + 5)) + "\n")
        self.assertEqual(turns.read(path), (NOW + 5, 0))
        self.assertEqual(turns.read(self.dir / "missing.jsonl"), (None, 0))

    def test_running_uses_it_for_started_and_the_step_count(self):
        self.transcript("s-long", [prompt("big job", NOW - 3600)]
                        + [tool("Bash", NOW - 3000 + i, command="x" * 2000) for i in range(300)])
        rows = self.run_all(presence=[{"session": "s-long", "cwd": "/home/nate", "busy": True,
                                       "title": "Big job", "turn_started": None, "waiting": True}])
        self.assertEqual(rows[0]["started"], int(NOW - 3600))
        self.assertIn("300 tool steps this turn", rows[0]["recap"])


class Windows(Base):
    def test_window_with_thread_states(self):
        self.transcript("coord", [prompt("plan", NOW - 900), said("Starting the workers.")])
        self.transcript("t1", [prompt("build the page", NOW - 800), todos("in_progress", "pending"),
                               tool("Edit", file_path="/home/nate/benji-v2/src/Tasks.tsx")])
        self.transcript("t2", [prompt("push", NOW - 700), tool("Bash", tid="p", command="git push")])
        state = {"session": "coord", "cwd": "/home/nate", "busy": True, "waiting": False, "title": "Coordinator",
                 "turn_started": None, "turn_ended": NOW - 850, "threads": 4, "thread_states": [
                     {"number": 1, "title": "Tasks page", "session": "t1", "status": "working", "started": NOW - 800},
                     {"number": 2, "title": "Push it", "session": "t2", "status": "attention", "started": NOW - 700},
                     {"number": 3, "title": "Later", "session": "t3", "status": "paused", "resumes": NOW + 1800},
                     {"number": 4, "title": "Done one", "session": "t4", "status": "done"}]}
        rows = {r["id"]: r for r in self.run_all(presence=[state])}
        self.assertEqual(set(rows), {"coord", "t1", "t2", "t3"})
        self.assertEqual((rows["coord"]["kind"], rows["coord"]["status"], rows["coord"]["started"]),
                         ("window", "running", int(NOW - 800)))
        self.assertIn("4 /manager threads: 1 waiting on you, 1 working, 1 paused at the usage limit, 1 done",
                      rows["coord"]["recap"])
        t1 = rows["t1"]
        self.assertEqual((t1["kind"], t1["parent"], t1["status"], t1["step"], t1["steps"]), ("thread", "coord", "running", 1, 2))
        self.assertEqual(t1["recap"], "Doing item 1. Step 1 of 2 on its list, 1 tool step this turn, latest Edit: Tasks.tsx.")
        self.assertEqual(rows["t2"]["status"], "waiting")
        self.assertTrue(rows["t2"]["recap"].startswith("Waiting for you to allow Bash: git push"))
        self.assertEqual((rows["t3"]["status"], rows["t3"]["starts"]), ("queued", int(NOW + 1800)))
        order = [r["id"] for r in self.run_all(presence=[state])]
        self.assertEqual(order[0], "t2")  # waiting on the owner first
        self.assertEqual(order[-1], "t3")  # queued last

    def test_an_older_window_has_its_threads_from_the_saved_file(self):
        self.transcript("w-old", [prompt("coordinate", NOW - 300), said("Two threads going.")])
        self.transcript("t-a", [prompt("task a", NOW - 200), tool("Read", file_path="/x/a.py")])
        (self.dir / "managers" / "w-old.json").write_text(json.dumps({"threads": [
            {"number": 1, "title": "Thread A", "session": "t-a", "status": "working"},
            {"number": 2, "title": "Thread B", "session": "t-b", "status": "stopped"}]}))
        state = {"session": "w-old", "cwd": "/home/nate", "busy": True, "waiting": False,
                 "turn_started": NOW - 300, "threads": 2, "title": "Old window"}
        rows = {r["id"]: r for r in self.run_all(presence=[state])}
        self.assertEqual(set(rows), {"w-old", "t-a"})
        self.assertEqual(rows["t-a"]["started"], int(NOW - 200))
        self.assertTrue(rows["w-old"]["recap"].startswith("Two threads going."))
        self.assertIn("2 /manager threads: 1 working, 1 stopped", rows["w-old"]["recap"])

    def test_idle_and_stale_windows_are_left_out(self):
        idle = {"session": "a", "cwd": "/home/nate", "busy": False, "waiting": False, "turn_ended": NOW - 5}
        stale = {"session": "b", "cwd": "/home/nate", "busy": True, "stale": True}
        self.assertEqual(self.run_all(presence=[idle, stale]), [])

    def test_a_plain_window_mid_turn(self):
        self.transcript("w1", [prompt("look at the logs", NOW - 120), tool("Bash", command="journalctl", description="Read the logs")])
        rows = self.run_all(presence=[{"session": "w1", "cwd": "/home/nate", "busy": True, "waiting": False,
                                       "turn_started": NOW - 120, "title": "Logs", "threads": 0}])
        self.assertEqual([(r["name"], r["kind"], r["status"], r["started"]) for r in rows],
                         [("Logs", "window", "running", int(NOW - 120))])
        self.assertEqual(rows[0]["recap"], "Now on Bash: Read the logs. 1 tool step this turn.")

    def test_a_local_task_window(self):
        self.transcript("lt", [prompt("prelab", NOW - 60), said("Reading the lab handout.")])
        rows = self.run_all(presence=[{"session": "lt", "cwd": "/home/nate", "busy": True, "local_task": "353 prelab",
                                       "turn_started": NOW - 60}])
        self.assertEqual((rows[0]["name"], rows[0]["kind"]), ("353 prelab", "local_task"))
        self.assertEqual(rows[0]["recap"], "Reading the lab handout.")


class OtherSources(Base):
    def test_app_chats_running_or_waiting(self):
        def conv(cid, status, device="hyde"):
            messages = [{"role": "user", "text": "hi", "t": iso(NOW - 45)},
                        {"role": "assistant", "text": "Checking the disk."}]
            return SimpleNamespace(id=cid, status=status, title=f"Chat {cid}", device=device, started=NOW - 999,
                                   updated=NOW, transcript=SimpleNamespace(messages=messages))
        chats = [conv("c1", "running"), conv("c2", "idle"), conv("c3", "waiting", "quattro")]
        rows = {r["id"]: r for r in self.run_all(chats=chats)}
        self.assertEqual(set(rows), {"c1", "c3"})
        self.assertEqual((rows["c1"]["kind"], rows["c1"]["started"], rows["c1"]["recap"]),
                         ("chat", int(NOW - 45), "Checking the disk."))
        self.assertEqual((rows["c3"]["device"], rows["c3"]["status"]), ("quattro", "waiting"))

    def test_a_chat_a_window_already_shows_isnt_listed_twice(self):
        self.transcript("same", [prompt("x", NOW - 10)])
        chat = SimpleNamespace(id="same", status="running", title="t", device="hyde", started=None, updated=NOW,
                               transcript=SimpleNamespace(messages=[]))
        rows = self.run_all(presence=[{"session": "same", "cwd": "/home/nate", "busy": True, "turn_started": NOW - 10}],
                            chats=[chat])
        self.assertEqual([r["kind"] for r in rows], ["window"])

    def test_quattro_windows_from_the_ssh_look(self):
        tail = "".join(json.dumps(r) + "\n" for r in [prompt("show the clock", NOW - 90), said("Restarting the display.")])
        remote = [{"session": "q1", "busy": True, "waiting": False, "title": "Display", "turn_started": NOW - 90,
                   "tail": tail, "thread_states": [{"number": 1, "title": "Helper", "session": "q2",
                                                    "status": "working", "activity": "Bash(ls)", "started": NOW - 30}]}]
        rows = {r["id"]: r for r in self.run_all(remote=remote)}
        self.assertEqual((rows["q1"]["device"], rows["q1"]["recap"]), ("quattro", "Restarting the display."))
        self.assertEqual((rows["q2"]["device"], rows["q2"]["parent"], rows["q2"]["recap"]),
                         ("quattro", "q1", "Now on Bash(ls). Its steps are in its window on quattro."))

    def test_queued_delayed_projects_auto_cards_and_timer_jobs(self):
        at = datetime.fromtimestamp(NOW + 7200, timezone.utc)
        rows = self.run_all(
            scheduled=[{"id": 3, "name": "prelab", "task": "do the 353 prelab", "at": at}],
            auto=[{"id": "card1", "name": "tidy downloads", "starts": int(NOW + 3600)}],
            timers=[{"unit": "hc-sync.timer", "service": "hc-sync.service", "description": "Export words",
                     "state": "queued", "next": int(NOW + 600)},
                    {"unit": "scan.timer", "service": "scan.service", "description": "Scan job boards",
                     "state": "running", "started": int(NOW - 40), "log": "rated 12 postings"}])
        self.assertEqual([(r["id"], r["status"]) for r in rows],
                         [("timer-scan.timer", "running"), ("timer-hc-sync.timer", "queued"),
                          ("auto-card1", "queued"), ("delayed-3", "queued")])
        by = {r["id"]: r for r in rows}
        self.assertEqual(by["delayed-3"]["starts"], int(NOW + 7200))
        self.assertIn("do the 353 prelab", by["delayed-3"]["recap"])
        self.assertIn("number 1 in line", by["auto-card1"]["recap"])
        self.assertEqual(by["timer-scan.timer"]["recap"], "Scan job boards. Its log says: rated 12 postings.")

    def test_laptop_tasks_have_recaps_too(self):
        local_task.LAPTOP_LOG.write_text(json.dumps({"time": datetime.fromtimestamp(NOW - 60).isoformat(),
                                                     "session_id": "lap1", "name": "resume"}) + "\n")
        rows = self.run_all()
        self.assertEqual((rows[0]["device"], rows[0]["status"]), ("laptop", "running"))
        self.assertIn("Working alone on the laptop", rows[0]["recap"])

    def test_every_row_has_the_api_fields(self):
        self.transcript("w1", [prompt("x", NOW - 5)])
        rows = self.run_all(presence=[{"session": "w1", "cwd": "/home/nate", "busy": True, "turn_started": NOW - 5}],
                            timers=[{"unit": "a.timer", "service": "a.service", "description": "A", "state": "queued",
                                     "next": int(NOW + 99)}])
        for r in rows:
            self.assertTrue({"id", "name", "device", "kind", "status", "started", "starts", "doing", "recap",
                             "step", "steps", "parent"} <= set(r), r)
            self.assertIsInstance(r["started"], int)


class Readers(Base):
    def test_background_hands_back_the_last_value_without_waiting(self):
        gate, calls = __import__("threading").Event(), []

        def slow():
            calls.append(1)
            gate.wait(5)
            return ["fresh"]
        bg = tasks.Background("test", slow, every=60, default=[])
        self.assertEqual(bg.get(), [])  # the read is still going
        self.assertEqual(bg.get(), [])
        gate.set()
        for _ in range(100):
            if bg.get() == ["fresh"]:
                break
            time.sleep(0.01)
        self.assertEqual(bg.get(), ["fresh"])
        self.assertEqual(len(calls), 1)  # not read again until it's `every` old

    def test_background_failure_gives_the_default(self):
        def broken():
            raise RuntimeError("asleep")
        bg = tasks.Background("test", broken, every=60, default=[])
        bg.value = ["old"]
        bg.get()
        for _ in range(100):
            if not bg.reading:
                break
            time.sleep(0.01)
        self.assertEqual(bg.get(), [])

    def test_timer_jobs_only_the_owners_slow_timers(self):
        units = self.dir / "units"
        units.mkdir()
        for name in ("hc-sync.timer", "poll.timer", "scan.timer"):
            (units / name).write_text("")
        listed = [{"unit": "hc-sync.timer", "activates": "hc-sync.service", "next": (NOW + 3600) * 1e6, "last": (NOW - 82800) * 1e6},
                  {"unit": "poll.timer", "activates": "poll.service", "next": (NOW + 30) * 1e6, "last": (NOW - 30) * 1e6},
                  {"unit": "scan.timer", "activates": "scan.service", "next": (NOW + 1800) * 1e6, "last": (NOW - 1800) * 1e6},
                  {"unit": "system.timer", "activates": "system.service", "next": (NOW + 3600) * 1e6, "last": 0}]
        shown = ("Id=hc-sync.service\nDescription=Export words\nActiveState=inactive\nExecMainStartTimestamp=\n\n"
                 "Id=poll.service\nDescription=Poll\nActiveState=inactive\n\n"
                 "Id=scan.service\nDescription=Scan job boards\nActiveState=activating\nExecMainStartTimestamp=@1797999900\n")

        def fake(argv, **kw):
            out = json.dumps(listed) if "list-timers" in argv else shown if "show" in argv else "first\nrated 12 postings\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        with mock.patch.object(tasks, "USER_UNITS", units), mock.patch.object(tasks.subprocess, "run", fake):
            jobs = tasks.timer_jobs(NOW)
        self.assertEqual([(j["unit"], j["state"]) for j in jobs], [("hc-sync.timer", "queued"), ("scan.timer", "running")])
        self.assertEqual(jobs[0]["next"], int(NOW + 3600))
        self.assertEqual((jobs[1]["started"], jobs[1]["log"]), (1797999900, "rated 12 postings"))

    def test_quattro_windows_parses_the_ssh_output(self):
        found = [{"session": "q1", "busy": True, "tail": ""}, "junk"]

        def fake(argv, **kw):
            self.assertEqual(argv[:2], ["ssh", "-o"])
            self.assertIn(str(tasks.REMOTE_TAIL), kw["input"])
            return subprocess.CompletedProcess(argv, 0, json.dumps(found), "")
        with mock.patch.object(tasks.subprocess, "run", fake):
            self.assertEqual(tasks.quattro_windows(), [found[0]])
        with mock.patch.object(tasks.subprocess, "run",
                               lambda argv, **kw: subprocess.CompletedProcess(argv, 255, "", "Connection timed out")):
            with self.assertRaises(RuntimeError):
                tasks.quattro_windows()

    def test_the_quattro_script_runs(self):
        """The script itself, run here with a fake runtime dir and home."""
        run_dir, home = self.dir / "run", self.dir / "home"
        (run_dir / "benji-windows").mkdir(parents=True)
        t = home / ".claude" / "projects" / "-tmp-w"
        t.mkdir(parents=True)
        (t / "q1.jsonl").write_text(json.dumps(prompt("x", NOW)) + "\n")
        state = {"pid": os.getpid(), "session": "q1", "cwd": "/tmp/w", "busy": True, "updated": time.time()}
        (run_dir / "benji-windows" / "1.json").write_text(json.dumps(state))
        (run_dir / "benji-windows" / "2.json").write_text(json.dumps(dict(state, busy=False, session="idle")))
        done = subprocess.run(["python3", "-I", "-"], input=tasks.QUATTRO_SCRIPT.replace("TAIL", "65536"),
                              capture_output=True, text=True, timeout=10,
                              env={"XDG_RUNTIME_DIR": str(run_dir), "HOME": str(home), "PATH": os.environ["PATH"]})
        found = json.loads(done.stdout)
        self.assertEqual([s["session"] for s in found], ["q1"])
        self.assertIn('"x"', found[0]["tail"])


class Finished(Base):
    def test_finished_today_keeps_its_recaps(self):
        local_task.LOG_FILE.write_text(json.dumps({"time": datetime.fromtimestamp(NOW - 3600).isoformat(),
                                                   "session_id": "done1", "name": "tidy", "folder": "/home/nate"}) + "\n")
        path = self.transcript("done1", [prompt("tidy", NOW - 3600), said("Tidied 40 files. Nothing deleted.")])
        os.utime(path, (NOW - 60, NOW - 60))
        rows = tasks.finished(NOW - 86400, now=NOW)
        self.assertEqual([(r["id"], r["recap"], r["ok"]) for r in rows], [("done1", "Tidied 40 files. Nothing deleted.", True)])


if __name__ == "__main__":
    unittest.main()
