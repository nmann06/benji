"""The running, finished and waiting tasks, from what Benji already keeps:

- Local tasks on hyde: data/local-tasks.jsonl (benji.local_task), their windows' presence
  records (benji.tools.windows: busy, waiting, the local task's name) and their Claude Code
  transcripts (the latest step, the recap). Started the old way (no window's tmux), a running
  one is found by its session id in a process's arguments, as local_task.is_running does.
- Benji windows with /manager threads at work (their presence records).
- Project runs (benji.project): a `claude -p` whose folder is in data/projects/.
- Auto todos (benji.auto_todo): a `claude -p --name "Auto todo: ..."`, and data/auto-todos.json.
- Local tasks on the laptop: data/laptop-link/asking/ while the laptop asks the owner
  (local_task._note_asking), then data/laptop-tasks.jsonl once allowed. Their progress isn't seen
  from hyde until the laptop's window copies its conversation to ~/.claude/benji-synced/ at the
  end of its turn (the window conversation sync), which is when it counts as finished.

- Benji windows on hyde running a turn or waiting on the owner, and their /manager threads: the
  window's presence record has "thread_states" (wrapper presence.py); a window opened before that
  has its threads read from ~/.claude/benji-manager/<its session>.json instead.
- The Benji app's chats running a turn (benji.hub.chat's service), on any device.
- quattro: its Benji windows' presence records and the end of their transcripts, read over ssh
  in the background every REMOTE_EVERY seconds (never inside a refresh).
- Not started yet ("queued"): delayed projects (data/scheduled-projects.json), /auto cards due
  in tonight's auto todo window (Trello, read every AUTO_QUEUE_EVERY seconds in the background),
  and the owner's own systemd user timers that run a job at most every few hours.

Each running item has a recap: one or two plain sentences, built from its transcript (its todo
list, its latest words and its tool steps this turn), so a refresh costs no model call.

All of it is read only; one /proc pass per call finds the processes.
"""

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from benji import config, laptop, local_task, project
from benji.tools import windows
from benji.tools.clock import TZ

log = logging.getLogger("benji.hub")

HOME = Path.home()
PROJECTS_DIR = HOME / ".claude" / "projects"  # Claude Code's transcripts
SYNCED = HOME / ".claude" / "benji-synced"  # other computers' conversations (archive.py)
AUTO_TODOS = config.ROOT / "data" / "auto-todos.json"
SOURCE = "Benji app"
TAIL = 512 * 1024  # bytes of a transcript read for its latest step
LAPTOP_RUNNING = 6 * 3600  # seconds after its start a laptop task with no conversation yet still counts as running
RECENT_DAYS = 2  # how far back the task logs are read for today's
ASKING_GRACE = 40  # seconds past a question's expiry it's still shown (the link may be slow to hand it over)
RECAP_CHARS = 240
MANAGERS = HOME / ".claude" / "benji-manager"  # /manager's threads, saved by the wrapper (sessions.py)
USER_UNITS = HOME / ".config" / "systemd" / "user"  # the owner's own units: their timers are jobs
REMOTE_EVERY = 20  # seconds between looks at quattro's windows
REMOTE_TIMEOUT = 10  # seconds an ssh look may take
REMOTE_TAIL = 64 * 1024  # bytes of a busy quattro window's transcript brought back
AUTO_QUEUE_EVERY = 600  # seconds between reads of the /auto cards on Trello
TIMERS_EVERY = 60  # seconds between reads of the systemd timers
TIMER_GAP = 3 * 3600  # a timer that runs at most this often is a scheduled job, not a poller
TIMER_AHEAD = 24 * 3600  # how far ahead a timer's next run shows as queued

_events = deque(maxlen=20)  # what the hub itself saw happen (a laptop task refused), for the log
_events_lock = threading.Lock()


def note(text):
    with _events_lock:
        _events.append({"t": int(time.time()), "via": "task", "text": text})


def events():
    with _events_lock:
        return list(_events)


# Processes ---------------------------------------------------------------------------------

def _boot_time():
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return int(line.split()[1])
    except OSError:
        pass
    return 0


_BOOT = _boot_time()
_TICKS = os.sysconf("SC_CLK_TCK")


def processes(proc=Path("/proc")):
    """This user's processes: [{"pid", "argv", "cwd", "started"}]."""
    uid, found = os.getuid(), []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            argv = (entry / "cmdline").read_bytes().decode(errors="replace").split("\0")
            if argv and argv[-1] == "":
                argv.pop()
            if not argv:
                continue
            stat = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            started = _BOOT + int(stat[19]) / _TICKS
            try:
                cwd = os.readlink(entry / "cwd")
            except OSError:
                cwd = None
        except (OSError, ValueError, IndexError):
            continue
        found.append({"pid": int(entry.name), "argv": argv, "cwd": cwd, "started": started})
    return found


def _arg(argv, flag):
    """The value after flag (or in flag=value), or None."""
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(flag + "="):
            return a[len(flag) + 1:]
    return None


def _is_claude_print(argv):
    return bool(argv) and Path(argv[0]).name == "claude" and ("-p" in argv or "--print" in argv)


# Transcripts -------------------------------------------------------------------------------

def transcript_path(session_id, folder):
    return PROJECTS_DIR / re.sub(r"[^A-Za-z0-9]", "-", str(folder)) / f"{session_id}.jsonl"


def _records(path, tail=TAIL):
    """The transcript's records from its last `tail` bytes."""
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        f.seek(max(0, size - tail))
        lines = f.read().decode("utf-8", errors="replace").splitlines()[1 if size > tail else 0:]
    out = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


def _one_line(text, limit=140):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rsplit(" ", 1)[0] + "…"


def _tool_step(block):
    name, given = block.get("name") or "a tool", block.get("input") or {}
    if not isinstance(given, dict):
        given = {}
    if name.startswith("mcp__"):
        name = name.rsplit("__", 1)[-1]
    detail = (given.get("description") or given.get("file_path") or given.get("query")
              or given.get("pattern") or given.get("url") or given.get("command") or "")
    if given.get("file_path") and detail == given["file_path"]:
        detail = Path(detail).name
    return _one_line(f"{name}: {detail}" if detail else name)


def _blocks(record):
    content = (record.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _text_of(record):
    return "".join(b.get("text", "") for b in _blocks(record) if b.get("type") == "text").strip()


def _main_assistant(record):
    return record.get("type") == "assistant" and not record.get("isSidechain")


def progress(records):
    """(latest step as one line, step, steps) from a transcript's records; step and steps are
    None unless it keeps a todo list (TodoWrite)."""
    doing = ""
    for record in reversed(records):
        if not _main_assistant(record):
            continue
        blocks = [b for b in _blocks(record) if b.get("type") in ("text", "tool_use")]
        if not blocks:
            continue
        last = blocks[-1]
        if last.get("type") == "tool_use":
            doing = _tool_step(last)
        elif last.get("text", "").strip():
            doing = _one_line(last["text"].strip().splitlines()[0])
        if doing:
            break
    step = steps = None
    for record in reversed(records):
        if not _main_assistant(record):
            continue
        todo = next((b for b in reversed(_blocks(record))
                     if b.get("type") == "tool_use" and b.get("name") == "TodoWrite"), None)
        todos = ((todo or {}).get("input") or {}).get("todos") if todo else None
        if isinstance(todos, list) and todos:
            states = [t.get("status") for t in todos if isinstance(t, dict)]
            steps = len(states)
            step = (states.index("in_progress") + 1 if "in_progress" in states
                    else min(steps, states.count("completed") + 1))
            break
    return doing, step, steps


def last_words(records):
    for record in reversed(records):
        if _main_assistant(record):
            text = _text_of(record)
            if text:
                return text
    return ""


_MARKS = re.compile(r"[*_`#>]+|\[([^\]]*)\]\([^)]*\)")


def recap(text, limit=RECAP_CHARS):
    """One or two sentences from a task's last message."""
    text = _MARKS.sub(lambda m: m.group(1) or "", text or "")
    text = " ".join(line.strip(" -•\t") for line in text.splitlines() if line.strip())
    sentences = re.split(r"(?<=[.!?])\s+", text)
    out = ""
    for sentence in sentences[:2]:
        if out and len(out) + len(sentence) + 1 > limit:
            break
        out = f"{out} {sentence}".strip()
    return _one_line(out or text, limit)


def _stamp(record):
    try:
        return datetime.fromisoformat(str(record.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _is_prompt(record):
    """A prompt typed in (by the owner, a coordinator or Benji), not tool results or a note."""
    if record.get("type") != "user" or record.get("isSidechain") or record.get("isMeta"):
        return False
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content.strip())
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    return any(b.get("type") == "text" for b in blocks) and \
        not any(b.get("type") == "tool_result" for b in blocks)


def turn(records):
    """(the records of the turn going on: from the last prompt, when that prompt came)."""
    for i in range(len(records) - 1, -1, -1):
        if _is_prompt(records[i]):
            return records[i:], _stamp(records[i])
    return records, None


def _todo_now(records):
    """The in-progress item of its todo list (TodoWrite), as it puts it ("Writing the tests")."""
    for record in reversed(records):
        if not _main_assistant(record):
            continue
        todo = next((b for b in reversed(_blocks(record))
                     if b.get("type") == "tool_use" and b.get("name") == "TodoWrite"), None)
        todos = ((todo or {}).get("input") or {}).get("todos") if todo else None
        if isinstance(todos, list):
            doing = next((t for t in todos if isinstance(t, dict) and t.get("status") == "in_progress"), None)
            return ((doing or {}).get("activeForm") or (doing or {}).get("content") or "").strip()
    return ""


def _sentence(text):
    text = text.strip().rstrip(":;,—-").rstrip()
    return text if not text or text[-1] in ".!?…" else text + "."


def _answered(records):
    return {b.get("tool_use_id") for r in records if r.get("type") == "user"
            for b in _blocks(r) if b.get("type") == "tool_result"}


def _asking(block):
    """What a tool call left open asks the owner."""
    given = block.get("input") if isinstance(block.get("input"), dict) else {}
    if block.get("name") == "AskUserQuestion":
        questions = given.get("questions") or []
        asked = questions[0].get("question") if questions and isinstance(questions[0], dict) else ""
        return f"Waiting for your answer: {_one_line(asked, 120)}" if asked else "Waiting for your answer to its question."
    return f"Waiting for you to allow {_tool_step(block)}"


def live_recap(records, waiting=False, limit=RECAP_CHARS, taken=None):
    """One or two plain sentences on a running task, from its transcript: what it's doing now
    (its todo list's current item, else its latest words, else its latest step), then how far
    along it is (step n of m, the steps taken this turn, the latest). No model call. taken: the
    turn's tool steps counted over the whole transcript (Turns), when its start isn't in records."""
    now, _ = turn(records)
    said, steps, last = "", [], None
    for record in now:
        if not _main_assistant(record):
            continue
        for b in _blocks(record):
            if b.get("type") == "tool_use":
                steps.append(b)
                last = b
            elif b.get("type") == "text" and b.get("text", "").strip():
                said, last = b["text"], b
    _, step, of = progress(records)
    todo = _todo_now(records)
    if waiting:
        open_call = last if last is not None and last.get("type") == "tool_use" and \
            last.get("id") not in _answered(now) else None
        first = _asking(open_call) if open_call else "Waiting for you: a question or permission prompt is open in its window"
    elif todo:
        first = todo
    elif said:
        first = recap(said, 150)
    elif last is not None:
        first = f"Now on {_tool_step(last)}"
    else:
        return "Starting: nothing done yet this turn."
    shown = [b for b in steps if b.get("name") != "TodoWrite"]
    count = max(len(shown), taken or 0)
    far = []
    if step and of:
        far.append(f"Step {step} of {of} on its list")
    if count:
        far.append(f"{count} tool step{'s' if count != 1 else ''} this turn")
    latest = shown[-1] if shown else None
    tail = f", latest {_tool_step(latest)}" if latest is not None and not waiting and \
        not first.startswith("Now on") else ""
    second = (", ".join(far) + tail) if far else ""
    text = _sentence(first) + (" " + _sentence(second[0].upper() + second[1:]) if second else "")
    return _one_line(text, limit)


def chat_recap(messages, waiting=False, limit=RECAP_CHARS):
    """live_recap for a Benji app chat, from its messages (benji.hub.chat's Transcript)."""
    start = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    now = messages[start + 1:]
    tools = [m for m in now if m.get("role") == "tool" and not (m.get("tool") or {}).get("quiet")]
    said = next((m.get("text") or "" for m in reversed(now)
                 if m.get("role") == "assistant" and (m.get("text") or "").strip()), "")
    last = now[-1] if now else None
    running_tool = last is not None and last.get("role") == "tool" and (last.get("tool") or {}).get("status") == "running"
    step = lambda m: _one_line((m.get("tool") or {}).get("summary") or (m.get("tool") or {}).get("name") or "a tool", 100)
    if waiting:
        first = f"Waiting for you to allow {step(last)} in the app" if running_tool else "Waiting for your answer in the app"
    elif running_tool:
        first = f"Now on {step(last)}"
    elif said:
        first = recap(said, 150)
    else:
        return "Starting: nothing done yet this turn."
    second = f"{len(tools)} tool step{'s' if len(tools) != 1 else ''} this turn" if tools else ""
    if second and not running_tool and tools:
        second += f", latest {step(tools[-1])}"
    return _one_line(_sentence(first) + (" " + _sentence(second[0].upper() + second[1:]) if second else ""), limit)


class Transcripts:
    """Reads of transcripts, cached by their size and time, so a running task's file is only
    read again once it has changed."""

    def __init__(self):
        self._cache = {}

    def read(self, path):
        """(mtime, records) or (None, []) if there's no such file."""
        try:
            st = os.stat(path)
        except OSError:
            return None, []
        key = (st.st_mtime, st.st_size)
        cached = self._cache.get(path)
        if cached and cached[0] == key:
            return st.st_mtime, cached[1]
        try:
            records = _records(path)
        except OSError:
            return None, []
        if len(self._cache) > 200:
            self._cache.clear()
        self._cache[path] = (key, records)
        return st.st_mtime, records


_transcripts = Transcripts()


class Turns:
    """When each transcript's current turn began and how many tool steps it has taken, kept up
    to date by reading only what was added since the last look (a long turn's prompt is often
    further back than the TAIL that's read for its latest step)."""

    def __init__(self):
        self._seen = {}  # path -> [bytes read, inode, turn began (epoch) or None, steps]

    def read(self, path):
        """(turn began or None, tool steps this turn) for the transcript at path."""
        try:
            st = os.stat(path)
        except (OSError, TypeError):
            return None, 0
        seen = self._seen.get(path)
        if seen is None or seen[1] != st.st_ino or st.st_size < seen[0]:
            seen = [0, st.st_ino, None, 0]
        if st.st_size > seen[0]:
            try:
                with open(path, "rb") as f:
                    f.seek(seen[0])
                    data = f.read(st.st_size - seen[0])
            except OSError:
                return seen[2], seen[3]
            end = data.rfind(b"\n") + 1  # a line still being written waits for the next look
            for line in data[:end].decode("utf-8", errors="replace").splitlines():
                if '"user"' not in line and '"tool_use"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if _is_prompt(record):
                    seen[2], seen[3] = _stamp(record), 0
                elif _main_assistant(record):
                    seen[3] += sum(1 for b in _blocks(record)
                                   if b.get("type") == "tool_use" and b.get("name") != "TodoWrite")
            seen[0] += end
        if len(self._seen) > 300:
            self._seen.clear()
        self._seen[path] = seen
        return seen[2], seen[3]


_turns = Turns()


# What's logged ----------------------------------------------------------------------------

def _jsonl(path, since):
    """A task log's entries with "time" at or after since (epoch), oldest first."""
    try:
        lines = Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            entry = json.loads(line)
            entry["t"] = datetime.fromisoformat(entry["time"]).timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        if entry["t"] >= since and entry.get("session_id"):
            out.append(entry)
    return out


def hyde_tasks(now=None):
    return _jsonl(local_task.LOG_FILE, (now or time.time()) - RECENT_DAYS * 86400)


def laptop_tasks(now=None):
    return _jsonl(local_task.LAPTOP_LOG, (now or time.time()) - RECENT_DAYS * 86400)


def asking(now=None, folder=None):
    """Local tasks the laptop is asking the owner about now, oldest first."""
    now = now or time.time()
    found = []
    for path in (folder or local_task.LAPTOP_ASKING).glob("*.json"):
        try:
            entry = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("session_id") and \
                (entry.get("expires") or 0) + ASKING_GRACE >= now:
            found.append(entry)
    return sorted(found, key=lambda e: e.get("since") or 0)


def synced(session_id):
    """Another computer's copy of a conversation on hyde, or None."""
    try:
        for computer in SYNCED.iterdir():
            path = computer / f"{session_id}.jsonl"
            if path.is_file():
                return path
    except OSError:
        pass
    return None


def _auto_todos():
    try:
        cards = json.loads(AUTO_TODOS.read_text()).get("cards") or {}
    except (OSError, ValueError, AttributeError):
        return []
    return [c for c in cards.values() if isinstance(c, dict) and c.get("session_id")]


def _project_metas():
    out = []
    for meta in project._meta_files():
        try:
            data = json.loads(meta.read_text())
        except (OSError, ValueError):
            continue
        out.append({"slug": meta.parent.name, "dir": meta.parent, "name": data.get("name") or meta.parent.name,
                    "session_id": data.get("session_id")})
    return out


class Background:
    """A slow source (ssh, Trello, systemctl) read in a thread of its own: get() hands back its
    last value at once and starts a fresh read when that's older than `every` seconds, so a
    refresh never waits on it. A failed read gives `default` and is tried again after `retry`."""

    def __init__(self, name, fn, every, default=(), retry=None):
        self.name, self.fn, self.every, self.retry = name, fn, every, retry or every
        self.default = list(default)
        self.value, self.at, self.reading = list(default), None, False
        self._lock = threading.Lock()

    def get(self):
        with self._lock:
            due = self.at is None or time.monotonic() - self.at >= self.every
            if due and not self.reading:
                self.reading = True
                threading.Thread(target=self._read, name=f"hub-{self.name}", daemon=True).start()
            return self.value

    def _read(self):
        try:
            value, wait = self.fn(), 0
        except Exception as e:  # noqa: BLE001: unreachable, signed out, no such command
            log.debug("tasks: %s not read: %s", self.name, e)
            value, wait = list(self.default), self.every - self.retry
        with self._lock:
            self.value, self.at, self.reading = value, time.monotonic() - wait, False


# quattro: its windows, read over ssh. The script runs there with quattro's own python3.
QUATTRO_SCRIPT = r"""
import glob, json, os, re, time
run = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
out = []
for p in glob.glob(run + "/benji-windows/*.json"):
    try:
        s = json.load(open(p))
        os.kill(int(s["pid"]), 0)
    except Exception:
        continue
    if time.time() - (s.get("updated") or 0) > 60 or not s.get("session"):
        continue
    if not (s.get("busy") or s.get("waiting")):
        continue
    folder = re.sub(r"[^A-Za-z0-9]", "-", s.get("cwd") or os.path.expanduser("~"))
    path = os.path.expanduser("~/.claude/projects/%s/%s.jsonl" % (folder, s["session"]))
    s["tail"] = ""
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - TAIL))
            s["tail"] = f.read().decode("utf-8", "replace").split("\n", 1 if size > TAIL else 0)[-1]
    except OSError:
        pass
    out.append(s)
print(json.dumps(out))
"""


def quattro_windows(host="quattro"):
    """quattro's busy or waiting windows' presence records, each with "tail": the end of its
    transcript. Raises if quattro can't be reached (asleep, off Tailscale)."""
    done = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", host, "python3", "-I", "-"],
                          input=QUATTRO_SCRIPT.replace("TAIL", str(REMOTE_TAIL)), capture_output=True,
                          text=True, timeout=REMOTE_TIMEOUT)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip()[-200:] or f"ssh exited {done.returncode}")
    found = json.loads(done.stdout or "[]")
    return [s for s in found if isinstance(s, dict)]


def _parse_tail(text):
    out = []
    for line in (text or "").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


def _next_window(now):
    """(when tonight's auto todo window opens, as epoch, or None if it's open now)."""
    from benji import auto_todo
    start, end = auto_todo.window(config.AUTO_TODO_WINDOW)
    if auto_todo.window_start(now, start, end) is not None:
        return None
    opens = datetime.combine(now.date(), start, TZ)
    return (opens if opens > now else opens + timedelta(days=1)).timestamp()


def auto_queue():
    """The /auto cards waiting for tonight's window, in the order they'd run:
    [{"id", "name", "starts" (epoch, or None while the window is open)}]."""
    from benji import auto_todo
    from benji.tools import trello
    if not config.AUTO_TODOS:
        return []
    now = datetime.now(TZ)
    starts = _next_window(now)
    night = datetime.fromtimestamp(starts, TZ).date() if starts else \
        auto_todo.window_start(now, *auto_todo.window(config.AUTO_TODO_WINDOW)).date()
    cards = trello.list_cards("", auto_todo.list_name())
    saved = auto_todo._load()["cards"]
    return [{"id": c["id"], "name": local_task.short_name(auto_todo.task_of(c["name"]) or c.get("desc") or "")
             or "auto todo", "starts": int(starts) if starts else None}
            for c in auto_todo.eligible(cards, saved, night.isoformat())]


def _show(units, props):
    if not units:
        return []
    done = subprocess.run(["systemctl", "--user", "show", "--timestamp=unix", *[f"-p{p}" for p in props], *units],
                          capture_output=True, text=True, timeout=10)
    found, one = [], {}
    for line in done.stdout.splitlines() + [""]:
        if not line.strip():
            if one:
                found.append(one)
            one = {}
        elif "=" in line:
            k, v = line.split("=", 1)
            one[k] = v
    return found


def _unix(text):
    m = re.search(r"@(\d+)", text or "")
    return int(m[1]) if m else None


def timer_jobs(now=None):
    """The owner's own systemd user timers (units in USER_UNITS): [{"unit", "service",
    "description", "state" (running/queued), "started" or "next" (epoch), "log" (a running one's
    latest log line)}]. A queued one runs at most every TIMER_GAP and next within TIMER_AHEAD."""
    now = now or time.time()
    done = subprocess.run(["systemctl", "--user", "list-timers", "--all", "-o", "json"],
                          capture_output=True, text=True, timeout=10)
    timers = [t for t in json.loads(done.stdout or "[]")
              if isinstance(t, dict) and (USER_UNITS / str(t.get("unit"))).is_file() and t.get("activates")]
    shown = {s.get("Id"): s for s in _show([t["activates"] for t in timers],
                                             ["Id", "Description", "ActiveState", "ExecMainStartTimestamp"])}
    out = []
    for t in timers:
        service = shown.get(t["activates"]) or {}
        item = {"unit": t["unit"], "service": t["activates"],
                "description": service.get("Description") or t["activates"]}
        nxt, last = (t.get("next") or 0) / 1e6, (t.get("last") or 0) / 1e6
        if service.get("ActiveState") in ("active", "activating", "reloading"):
            item.update(state="running", started=_unix(service.get("ExecMainStartTimestamp")) or int(now))
            try:
                tail = subprocess.run(["journalctl", "--user", "-u", t["activates"], "-n", "1", "-o", "cat",
                                       "--no-pager"], capture_output=True, text=True, timeout=5).stdout
                item["log"] = _one_line(tail.strip().splitlines()[-1], 140) if tail.strip() else ""
            except (OSError, subprocess.SubprocessError):
                item["log"] = ""
            out.append(item)
        elif nxt and now < nxt <= now + TIMER_AHEAD and (not last or nxt - last >= TIMER_GAP):
            item.update(state="queued", next=int(nxt))
            out.append(item)
    return out


_quattro = Background("quattro windows", quattro_windows, REMOTE_EVERY, retry=REMOTE_EVERY * 3)
_auto_queue = Background("auto todo queue", auto_queue, AUTO_QUEUE_EVERY, retry=120)
_timer_jobs = Background("timer jobs", timer_jobs, TIMERS_EVERY)


def _chat_conversations():
    """The Benji app's chats (benji.hub.chat's service), if chat is mounted."""
    chat = sys.modules.get("benji.hub.chat")
    service = getattr(chat, "service", None) if chat else None
    try:
        return list((getattr(service, "conversations", None) or {}).values())
    except RuntimeError:  # changed while being copied: next refresh
        return []


def chat_items(conversations, seen=()):
    """Rows for the app's chats running a turn or waiting on a permission request."""
    out = []
    for conv in conversations:
        try:
            status = conv.status
            if status not in ("running", "waiting") or conv.id in seen:
                continue
            messages = list(getattr(getattr(conv, "transcript", None), "messages", None) or [])
            prompts = [m.get("t") for m in messages if m.get("role") == "user" and m.get("t")]
            started = _epoch(prompts[-1]) if prompts else (conv.started or conv.updated)
            recap_text = chat_recap(messages, status == "waiting")
            out.append({"id": conv.id, "name": conv.title or "App chat", "device": conv.device or "hyde",
                        "kind": "chat", "status": status, "started": started,
                        "doing": recap_text.split(". ")[0].rstrip(".") if messages else "starting",
                        "recap": recap_text})
        except Exception as e:  # noqa: BLE001: one odd conversation mustn't hide the rest
            log.debug("tasks: chat %r skipped: %s", getattr(conv, "id", "?"), e)
    return out


def _epoch(t):
    if isinstance(t, (int, float)):
        return float(t)
    try:
        return datetime.fromisoformat(str(t).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def saved_threads(session, folder=None):
    """A coordinator window's /manager threads as the wrapper last saved them (sessions.py)."""
    for d in (folder or MANAGERS, (folder or MANAGERS).parent / "jarvis-manager"):
        try:
            data = json.loads((d / f"{session}.json").read_text())
        except (OSError, ValueError):
            continue
        threads = data.get("threads") if isinstance(data, dict) else data
        return [t for t in threads or [] if isinstance(t, dict)]
    return []


THREAD_STATUS = {"starting": "running", "working": "running", "attention": "waiting", "paused": "queued"}


# The sections ------------------------------------------------------------------------------

def _window_name(state):
    if state.get("local_task"):
        return state["local_task"]
    if state.get("title"):
        return state["title"]
    return windows.conversation(state)[0] or "Benji window"


def _status_of(state):
    return "waiting" if state.get("waiting") else "running"


def _window_threads(state):
    """A window's /manager threads now: its presence record's, else as last saved."""
    if isinstance(state.get("thread_states"), list):
        return [t for t in state["thread_states"] if isinstance(t, dict)]
    return saved_threads(state["session"]) if state.get("threads") else []


def _threads_line(threads):
    """"6 /manager threads: 5 working, 1 waiting on you"."""
    counts = {}
    for t in threads:
        word = {"attention": "waiting on you", "starting": "working", "paused": "paused at the usage limit",
                "done": "done", "error": "failed", "stopped": "stopped"}.get(t.get("status"), "working")
        counts[word] = counts.get(word, 0) + 1
    order = ["waiting on you", "working", "paused at the usage limit", "done", "failed", "stopped"]
    parts = [f"{counts[w]} {w}" for w in order if counts.get(w)]
    n = len(threads)
    return f"{n} /manager thread{'s' if n != 1 else ''}: " + ", ".join(parts)


def running(now=None, procs=None, presence=None, chats=None, remote=None, scheduled=None, auto=None,
            timers=None):
    """Everything going on or about to: local tasks, project runs, auto todos, Benji windows and
    their /manager threads, app chats, quattro's windows, then what's queued (delayed projects,
    tonight's /auto cards, timer jobs). Each: {"id", "name", "device", "kind", "status" (running,
    waiting on the owner, queued), "started", "starts" (queued: when, or None), "doing" (the
    latest step), "recap", "step", "steps", "parent" (a thread's window id, or None)}. The
    sources are arguments for tests; None reads the real one."""
    now = now or time.time()
    procs = processes() if procs is None else procs
    presence = windows.windows() if presence is None else presence
    logged = {e["session_id"]: e for e in hyde_tasks(now)}
    out, seen = [], set()

    def add(item, path=None, records=None):
        if item["id"] in seen:
            return
        seen.add(item["id"])
        began, taken = _turns.read(path) if path is not None else (None, None)
        if path is not None and records is None:
            _, records = _transcripts.read(path)
        if records is not None:
            doing, step, steps = progress(records)
            item["doing"] = item.get("doing") or doing or "starting"
            item["step"], item["steps"] = step, steps
            item.setdefault("recap", live_recap(records, item.get("status") == "waiting", taken=taken))
            if not item.get("started"):
                item["started"] = began or turn(records)[1]
        item.setdefault("doing", "starting")
        item.setdefault("recap", _sentence(item["doing"]))
        item.setdefault("step", None)
        item.setdefault("steps", None)
        item.setdefault("kind", "local_task")
        item.setdefault("parent", None)
        item.setdefault("starts", None)
        item["started"] = int(item["started"]) if item.get("started") else int(now)
        out.append(item)

    def add_threads(state, device="hyde", remote=False):
        cwd = state.get("cwd") or str(HOME)
        for t in _window_threads(state):
            status = THREAD_STATUS.get(t.get("status"))
            if status is None:
                continue  # done, failed or stopped: its window reports it
            session = t.get("session")
            item = {"id": session or f"{state['session']}-thread-{t.get('number')}",
                    "name": t.get("title") or f"Thread {t.get('number')}", "device": device, "kind": "thread",
                    "status": status, "started": t.get("started"), "parent": state["session"]}
            if status == "queued":
                item["starts"] = int(t["resumes"]) if t.get("resumes") else None
                item["doing"] = "Paused at the plan's usage limit"
                item["recap"] = "Paused at the plan's usage limit; it carries on by itself when the limit resets."
            elif remote or not session:  # no transcript here: what its window shows
                activity = t.get("activity") or ""
                item["doing"] = activity or "Working"
                item["recap"] = (_sentence(f"Now on {activity}") if activity else "Working.") + \
                    f" Its steps are in its window on {device}."
                if status == "waiting":
                    item["recap"] = f"Waiting for you in its window on {device}."
            if session and status != "queued" and not remote:
                add(item, transcript_path(session, cwd))
            else:
                add(item)

    # Benji windows on hyde: local tasks, windows running a turn or waiting, and their threads.
    for state in presence:
        if state.get("stale") or not state.get("session"):
            continue
        session = state["session"]
        path = transcript_path(session, state.get("cwd") or HOME)
        if state.get("local_task"):
            if not state.get("busy") and not state.get("waiting") and state.get("turn_ended"):
                continue  # done; its window closes by itself
            entry = logged.get(session) or {}
            add({"id": session, "name": state["local_task"], "device": "hyde", "kind": "local_task",
                 "status": _status_of(state), "started": entry.get("t") or state.get("turn_started")}, path)
            continue
        if not state.get("busy") and not state.get("waiting"):
            continue
        threads = _window_threads(state)
        line = _threads_line(threads) if threads else ""
        item = {"id": session, "name": state.get("title") or "Benji window", "device": "hyde", "kind": "window",
                "status": _status_of(state), "started": state.get("turn_started")}
        if state.get("turn_started") or state.get("waiting"):  # its own turn: its transcript says
            if line:
                _, records = _transcripts.read(path)
                own = live_recap(records, item["status"] == "waiting", 170, taken=_turns.read(path)[1])
                item["recap"] = _one_line(_sentence(own) + " " + _sentence(line), RECAP_CHARS)
            add(item, path)
        else:  # busy only with its threads
            cwd = state.get("cwd") or str(HOME)
            starts = [t.get("started") or (_turns.read(transcript_path(t["session"], cwd))[0] if t.get("session") else None)
                      for t in threads if THREAD_STATUS.get(t.get("status"))]
            starts = [s for s in starts if s]
            item.update(started=min(starts) if starts else state.get("turn_ended"),
                        doing=f"Coordinating {line}" if line else "Its /manager threads are at work",
                        recap=_sentence(f"Coordinating {line}" if line else "Its /manager threads are at work")
                        + " Its own turn has ended; it reports when they finish.")
            add(item)
        add_threads(state)

    for p in procs:
        argv = p["argv"]
        if not _is_claude_print(argv):
            continue
        name = _arg(argv, "--name") or ""
        cwd = Path(p["cwd"]) if p["cwd"] else None
        if name.startswith("Auto todo: ") and _arg(argv, "--session-id"):
            session = _arg(argv, "--session-id")
            add({"id": session, "name": name.removeprefix("Auto todo: "), "device": "hyde", "kind": "auto_todo",
                 "status": "running", "started": p["started"]},
                transcript_path(session, cwd or HOME))
        elif cwd and cwd.is_relative_to(project.PROJECTS):
            slug = cwd.relative_to(project.PROJECTS).parts[0] if cwd != project.PROJECTS else ""
            if not slug:
                continue
            meta = next((m for m in _project_metas() if m["slug"] == slug), None) or {}
            session = _arg(argv, "--resume") or meta.get("session_id")
            path = transcript_path(session, cwd) if session else _newest(cwd)
            add({"id": session or f"project-{slug}", "name": meta.get("name") or slug, "kind": "project",
                 "device": "hyde", "status": "running", "started": p["started"]}, path)

    # Local tasks started without the window's tmux: found by their session id in a process.
    if logged:
        joined = {a for p in procs for a in p["argv"]}
        for session, entry in logged.items():
            if session in seen:
                continue
            if f"--session-id={session}" in joined or session in joined or \
                    any(f"{session}.sh" in a or f"{session}-reopen.sh" in a for a in joined):
                add({"id": session, "name": entry.get("name") or "local task", "device": "hyde",
                     "status": "running", "started": entry["t"]},
                    transcript_path(session, entry.get("folder") or local_task.FOLDER))

    # The laptop: asking the owner, then running until its conversation comes back to hyde.
    for entry in asking(now):
        add({"id": entry["session_id"], "name": entry.get("name") or "local task",
             "device": "laptop", "status": "waiting", "started": entry.get("since"),
             "doing": "Needs your yes on the laptop before it starts",
             "recap": "Needs your yes in the dialog on the laptop before it starts; nothing has run yet."})
    for entry in laptop_tasks(now):
        if now - entry["t"] < LAPTOP_RUNNING and synced(entry["session_id"]) is None:
            add({"id": entry["session_id"], "name": entry.get("name") or "local task",
                 "device": "laptop", "status": "running", "started": entry["t"],
                 "doing": "Working on the laptop (its steps show here when it finishes)",
                 "recap": "Working alone on the laptop. Hyde can't see its steps until it finishes "
                          "and its conversation is copied back."})

    # The app's chats, on any device.
    for item in chat_items(_chat_conversations() if chats is None else chats, seen):
        add(item)

    # quattro's windows and their threads, from the last look over ssh.
    for state in (_quattro.get() if remote is None else remote):
        if not state.get("session"):
            continue
        records = _parse_tail(state.get("tail"))
        name = state.get("local_task") or state.get("title") or "Benji window"
        kind = "local_task" if state.get("local_task") else "window"
        threads = _window_threads(dict(state, threads=0))  # its saved threads are on quattro, not here
        item = {"id": state["session"], "name": name, "device": "quattro", "kind": kind,
                "status": _status_of(state), "started": state.get("turn_started")}
        if state.get("turn_started") or state.get("waiting") or not threads:
            add(item, records=records)
        else:
            line = _threads_line(threads)
            add(dict(item, doing=f"Coordinating {line}", recap=_sentence(f"Coordinating {line}")))
        add_threads(state, "quattro", remote=True)

    # Not started yet.
    try:
        delayed = project.scheduled() if scheduled is None else scheduled
    except (OSError, ValueError, KeyError) as e:
        log.debug("tasks: delayed projects not read: %s", e)
        delayed = []
    for s in delayed:
        at = s["at"].timestamp() if hasattr(s["at"], "timestamp") else float(s["at"])
        add({"id": f"delayed-{s.get('id')}", "name": s.get("name") or "project", "device": "hyde",
             "kind": "delayed_project", "status": "queued", "started": at, "starts": int(at),
             "doing": "Waiting for its start time",
             "recap": _sentence(f"Delayed project, set to start by itself: {_one_line(s.get('task') or '', 160)}")})
    for i, card in enumerate(_auto_queue.get() if auto is None else auto):
        when = "after you say goodnight, in tonight's auto todo window" if card.get("starts") else \
            "in the auto todo window that's open now"
        add({"id": f"auto-{card['id']}", "name": card["name"], "device": "hyde", "kind": "auto_todo",
             "status": "queued", "started": card.get("starts") or now, "starts": card.get("starts"),
             "doing": f"Number {i + 1} in line for tonight",
             "recap": f"An /auto card on the Jarvis todo list, number {i + 1} in line. It runs {when}."})
    for job in (_timer_jobs.get() if timers is None else timers):
        name = job["unit"].removesuffix(".timer")
        if job["state"] == "running":
            add({"id": f"timer-{job['unit']}", "name": name, "device": "hyde", "kind": "timer_job",
                 "status": "running", "started": job.get("started"),
                 "doing": job.get("log") or job["description"],
                 "recap": _sentence(job["description"]) + (f" Its log says: {_sentence(job['log'])}"
                                                           if job.get("log") else " Started by its timer.")})
        else:
            add({"id": f"timer-{job['unit']}", "name": name, "device": "hyde", "kind": "timer_job",
                 "status": "queued", "started": job["next"], "starts": job["next"],
                 "doing": "Waiting for its timer",
                 "recap": _sentence(job["description"]) + " Its timer starts it."})

    rank = {"waiting": 0, "running": 1, "queued": 2}
    return sorted(out, key=lambda i: (rank.get(i["status"], 1),
                                      i["starts"] or 0 if i["status"] == "queued" else -i["started"]))


def _newest(folder):
    """The newest transcript of a Claude Code folder (a project's first run has no session yet)."""
    folder = PROJECTS_DIR / re.sub(r"[^A-Za-z0-9]", "-", str(folder))
    try:
        return max(folder.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    except (OSError, ValueError):
        return None


def finished(day_start, running_ids=(), now=None):
    """Tasks that finished since day_start (epoch), newest first."""
    now = now or time.time()
    running_ids = set(running_ids)
    out, seen = [], set()

    def add(session, name, device, path, ok=None):
        if not path or session in running_ids or session in seen:
            return
        mtime, records = _transcripts.read(path)
        if mtime is None or mtime < day_start:
            return
        words = last_words(records)
        seen.add(session)
        out.append({"id": session, "name": name, "device": device, "finished": int(mtime),
                    "recap": recap(words) if words else "Finished without a summary.",
                    "ok": bool(words) if ok is None else ok})

    for entry in hyde_tasks(now):
        add(entry["session_id"], entry.get("name") or "local task", "hyde",
            transcript_path(entry["session_id"], entry.get("folder") or local_task.FOLDER))
    for entry in laptop_tasks(now):
        add(entry["session_id"], entry.get("name") or "local task", "laptop", synced(entry["session_id"]))
    for meta in _project_metas():
        if meta["session_id"]:
            add(meta["session_id"], meta["name"], "hyde", transcript_path(meta["session_id"], meta["dir"]))
    for card in _auto_todos():
        if card.get("state") == "running":
            continue
        add(card["session_id"], local_task.short_name(card.get("title", "").removeprefix("/auto").strip())
            or "auto todo", "hyde", transcript_path(card["session_id"], HOME),
            ok=card.get("state") == "done")
    return sorted(out, key=lambda i: -i["finished"])


def approvals(now=None):
    """needs_you items for the laptop's questions."""
    items = []
    for entry in asking(now):
        asked_by = entry.get("from") or "Benji"
        items.append({"id": entry["session_id"], "kind": "approval",
                      "title": f"Run “{entry.get('name') or 'a local task'}” on your laptop?",
                      "detail": f"Asked by {asked_by}. It works alone in auto mode and can change "
                                "files on the laptop. Answer in the dialog on the laptop.",
                      "expires": int(entry["expires"]) if entry.get("expires") else None,
                      "actions": ["allow", "deny"]})
    return items


def waiting_windows(presence=None):
    """needs_you alerts for Benji windows on hyde stopped at a question or permission prompt."""
    presence = windows.windows() if presence is None else presence
    return [{"id": f"window-{s['session']}", "kind": "alert",
             "title": f"“{_window_name(s)}” is waiting for you",
             "detail": "A Benji window on hyde has a question or permission prompt open"
                       + (f" (tmux {s['detached_tmux']})." if s.get("detached_tmux") else "."),
             "expires": None, "actions": []}
            for s in presence if s.get("waiting") and not s.get("stale") and s.get("session")]


# Starting one ------------------------------------------------------------------------------

class Refused(Exception):
    """Why a task can't be started: {"error": str(e)} with status."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def start(request, computer="hyde", name=""):
    """Start a local task, as `python -m benji.local_task start` does. On hyde it opens at once:
    {"ok", "session_id", "name", "message"}. On the laptop the laptop asks the owner first, which
    can take two minutes, so that runs in the background (it shows as waiting): {"ok",
    "waiting": true, "name", "message"}."""
    request = (request or "").strip()
    name = (name or "").strip()
    if not request:
        raise Refused(400, "There's no task: send its request.")
    if computer == "hyde":
        try:
            started = local_task.start(request, name, SOURCE)
        except (RuntimeError, ValueError, OSError) as e:
            raise Refused(503, f"The task couldn't be started on hyde: {e}.") from None
        return {"ok": True, "session_id": started["session_id"], "name": started["name"],
                "message": local_task.described(started)}
    if computer != "laptop":
        raise Refused(400, '"computer" must be "hyde" or "laptop".')
    if not laptop.links():
        raise Refused(503, "The laptop isn't connected (asleep, off, off Tailscale, or its link "
                           "isn't running), so nothing was started.")
    name = name or local_task.short_name(request)

    def ask():
        try:
            local_task.start_on_laptop(request, name, SOURCE)
            note(f"Started “{name}” on the laptop")
        except (RuntimeError, ValueError, OSError) as e:
            log.info("laptop task %r not started: %s", name, e)
            note(f"“{name}” didn't start on the laptop: {e}")
    threading.Thread(target=ask, name="hub-laptop-task", daemon=True).start()
    return {"ok": True, "waiting": True, "name": name,
            "message": f"Asking on the laptop whether to start “{name}”; it starts once you allow it there."}
