"""The Benji windows open on hyde right now (~/benji-wrapper): what each is working on and how
it's going. Each window writes $XDG_RUNTIME_DIR/benji-windows/<pid>.json every few seconds
(benji_code/presence.py); its conversation is Claude Code's transcript of that session.
"""

import json
import os
import re
import time
from pathlib import Path

from benji.tools import tool

RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
DIRS = (RUNTIME / "benji-windows", RUNTIME / "jarvis-windows")  # the second from before the rename
PROJECTS = Path.home() / ".claude" / "projects"
STALE = 60  # seconds without a rewrite: the window has closed or hung
LAST_CHARS = 500  # of each window's last message


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def windows():
    """The open windows' presence records, newest activity first."""
    found = []
    for folder in DIRS:
        try:
            paths = list(folder.glob("*.json"))
        except OSError:
            continue
        for path in paths:
            try:
                state = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(state, dict) or not _alive(int(state.get("pid") or 0)):
                continue
            state["stale"] = time.time() - (state.get("updated") or 0) > STALE
            found.append(state)
    return sorted(found, key=lambda s: -(s.get("turn_started") or s.get("turn_ended") or 0))


def transcript(state):
    folder = re.sub(r"[^A-Za-z0-9]", "-", state.get("cwd") or str(Path.home()))
    return PROJECTS / folder / f"{state.get('session')}.jsonl"


def conversation(state):
    """(title, the last thing Claude said in it), from the transcript; ("", "") if none."""
    try:
        lines = transcript(state).read_text(errors="replace").splitlines()
    except OSError:
        return "", ""
    title = last = ""
    for line in lines:
        if '"custom-title"' in line or '"ai-title"' in line:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            title = record.get("customTitle") or (title if record.get("type") == "ai-title" and title
                                                   else record.get("aiTitle")) or title
    for line in reversed(lines):
        if '"assistant"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        content = (record.get("message") or {}).get("content") or []
        text = "".join(b.get("text", "") for b in content
                       if isinstance(b, dict) and b.get("type") == "text").strip()
        if text:
            last = text if len(text) <= LAST_CHARS else text[:LAST_CHARS].rsplit(" ", 1)[0] + " ..."
            break
    return title, last


def _ago(when):
    minutes = max(0, round((time.time() - when) / 60))
    if minutes < 1:
        return "just now"
    if minutes < 90:
        return f"{minutes} min ago" if minutes != 1 else "1 min ago"
    return f"{minutes / 60:.1f} hours ago"


def describe(state):
    title, last = conversation(state)
    name = state.get("title") or title or "a new conversation"
    if state.get("local_task"):
        name = f"local task: {state['local_task']}" if state["local_task"] not in name else name
    if state["stale"]:
        doing = "not responding (no update for over a minute)"
    elif state.get("waiting"):
        doing = "waiting for the owner to answer a question or permission prompt"
    elif state.get("busy"):
        started = state.get("turn_started")
        doing = "working" + (f", for {_ago(started).replace(' ago', '')}" if started else "")
    elif state.get("turn_ended"):
        doing = f"idle, finished {_ago(state['turn_ended'])}"
    else:
        doing = "idle"
    if state.get("threads"):
        doing += f", with {state['threads']} manager thread{'s' if state['threads'] != 1 else ''}"
    where = state.get("detached_tmux") or ""
    line = f"- {name} ({doing}{'; tmux ' + where if where else ''})"
    return line + (f"\n  Last message: {last}" if last else "")


@tool("The Benji windows (Claude Code on hyde) open right now: what each is working on, "
      "whether it's working, waiting for the owner or idle (and for how long), and the last "
      "thing it said. Use it when the owner asks how the Benji window, the wrapper, a coding "
      "session or a running job is going (\"what's the window doing?\", \"is it done yet?\"). "
      "For local tasks use local_task_status.",
      which={"type": "string", "description": "Words from the window's title to show just that one, "
             "or empty for all"})
def window_status(which):
    found = windows()
    if not found:
        return "No Benji windows are open on hyde."
    if which.strip():
        words = which.lower().split()
        found = [s for s in found
                 if all(w in ((s.get("title") or "") + " " + conversation(s)[0]).lower() for w in words)]
        if not found:
            return f"No open Benji window matches {which!r}."
    return "\n".join(describe(s) for s in found)
