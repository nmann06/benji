#!/usr/bin/env python3
"""Claude Code hook: Jarvis says when a Claude session is done with a long task or needs you
to check something (a permission, a question, a plan).

Wired up in ~/.claude/settings.json for UserPromptSubmit, Stop, Notification and PreToolUse
(see README). Reads the hook's JSON on stdin and sends a line to Jarvis's alert socket
(jarvis/alerts.py). Standard library only, and it never fails or holds up Claude: if Jarvis
isn't running, nothing happens.

Quick turns stay quiet, since you're probably still watching: only something that comes more
than JARVIS_CLAUDE_MIN_SECONDS (default 30) after you last sent Claude a message is said.
A Jarvis window (~/jarvis-wrapper) muted with /mute isn't said to be finished: it runs its
Claude Codes with JARVIS_WINDOW set, and /mute leaves a flag file named for it under
$XDG_RUNTIME_DIR/jarvis-claude/muted. What needs you is still said.
A local task's window (jarvis/local_task.py) runs with JARVIS_LOCAL_TASK set to its name, which
is said instead of the folder.
A Jarvis window's Claude can choose the line itself (mcp__window__say, jarvis-wrapper's spoken.py):
it leaves a short sentence in $XDG_RUNTIME_DIR/jarvis-claude/say/<session>.done or .need, which is
said once, in place of the usual line, at that session's next Stop or prompt that needs you. It is
checked here again (one plain sentence, no commands or secrets) and deleted whether said or not;
anything missing, stale or odd falls back to the usual line.
"""

import json
import os
import re
import socket
import sys
import time
from pathlib import Path

RUNTIME = Path(os.getenv("XDG_RUNTIME_DIR") or "/tmp")
SOCKET = os.getenv("ALERT_SOCKET") or str(RUNTIME / "jarvis.sock")
STATE = RUNTIME / "jarvis-claude"  # when each session was last handed something to do
MIN_SECONDS = float(os.getenv("JARVIS_CLAUDE_MIN_SECONDS", "30"))
SAY = STATE / "say"  # the line a window's Claude chose: <session>.done, <session>.need
SAY_MAX_AGE = {"done": 600, "need": 120}  # seconds a chosen line stays good for
SAY_CHARS, SAY_WORDS = 80, 12


def project(cwd):
    """The project's name as said aloud: the repo, not the worktree inside .claude/worktrees."""
    path = cwd.split("/.claude/worktrees/")[0]
    return re.sub(r"[-_.]+", " ", os.path.basename(path.rstrip("/")) or "home")


def busy_for(session):
    """Seconds since this session was last given something to do, or None if unknown."""
    try:
        return time.time() - float((STATE / session).read_text())
    except (OSError, ValueError):
        return None


def muted():
    """This session is a muted Jarvis window's (its own conversation or a /manager thread's)."""
    window = re.sub(r"[^\w-]", "", os.getenv("JARVIS_WINDOW", ""))
    return bool(window) and (STATE / "muted" / window).exists()


def mark(session):
    STATE.mkdir(mode=0o700, exist_ok=True)
    (STATE / session).write_text(str(time.time()))


# What a chosen line mustn't be or hold (the same rules as spoken.py): code, paths, secrets, more than a sentence.
URL = re.compile(r"https?://\S+|www\.\S+")
LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
MARKDOWN = re.compile(r"[*_#>~]+")
SENTENCES = re.compile(r"[.!?]\s+\S")
SHELLISH = re.compile(r"[`$|;<>\\{}\[\]=/&@]|(?:^|\s)--?[A-Za-z]")
SECRET = re.compile(r"[A-Za-z0-9_+-]{24,}|[0-9a-fA-F]{16,}|\b(?:sk|pk|ghp|gho|ghs|xox[a-z]|AKIA|AIza|eyJ)[-_A-Za-z0-9]{6,}"
                    r"|(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z0-9]{12,}"
                    r"|\b(?:password|passphrase|secret|token|api key)\s+(?:is|was)\b", re.I)


def clean_line(text):
    """The chosen line as it may be spoken, or None: empty, too long or not plain words."""
    if not isinstance(text, str) or "`" in text:
        return None
    line = LINK.sub(r"\1", text)
    line = " ".join(MARKDOWN.sub("", URL.sub("", CONTROL.sub(" ", line))).split())
    if not line or len(line) > SAY_CHARS or len(line.split()) > SAY_WORDS:
        return None
    if SENTENCES.search(line) or SHELLISH.search(line) or SECRET.search(line):
        return None
    return line


def take(session, kind):
    """The line this session's Claude chose for kind ("done" or "need"), once: it's deleted
    here, said or not, and a stale or odd one comes back as None."""
    path = SAY / f"{session}.{kind}"
    try:
        age = time.time() - path.stat().st_mtime
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        path.unlink()
    except OSError:
        pass
    return clean_line(text) if 0 <= age <= SAY_MAX_AGE[kind] else None


def forget(session):
    for kind in SAY_MAX_AGE:
        try:
            (SAY / f"{session}.{kind}").unlink()
        except OSError:
            pass


def needs_you(event):
    name = event.get("hook_event_name")
    if name == "Notification":
        return event.get("notification_type") in ("permission_prompt", "elicitation_dialog")
    return name == "PreToolUse" and event.get("tool_name") in ("AskUserQuestion", "ExitPlanMode")


def message(event, chosen=None):
    """What to say for event: chosen (the window's Claude's own line) or the usual one."""
    name, where = event.get("hook_event_name"), project(event.get("cwd", ""))
    task = os.getenv("JARVIS_LOCAL_TASK", "").strip()
    if task:
        where = f"the {task} local task"
    if name == "Stop":
        if muted():
            return None
        return chosen or (f"The {task} local task is finished." if task else f"I'm finished in {where}.")
    if name == "Notification":
        kind = event.get("notification_type")
        if kind == "permission_prompt":
            return chosen or f"I need your permission in {where}."
        if kind == "elicitation_dialog":
            return chosen or f"I need an answer from you in {where}."
        return None  # idle_prompt comes after Stop has spoken already; auth_success is noise
    if name == "PreToolUse":
        tool = event.get("tool_name")
        if tool == "AskUserQuestion":
            return chosen or f"I need an answer from you in {where}."
        if tool == "ExitPlanMode":
            return chosen or f"I need you to check a plan in {where}."
    return None


def send(text):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        s.connect(SOCKET)
        s.sendall((json.dumps({"text": text}) + "\n").encode())


def main():
    if os.getenv("JARVIS_PROJECT"):
        return  # a Jarvis project run (jarvis/project.py), which announces itself
    event = json.load(sys.stdin)
    session = re.sub(r"[^\w-]", "", event.get("session_id", "")) or "unknown"
    name = event.get("hook_event_name")
    if name == "UserPromptSubmit":
        mark(session)
        forget(session)  # a line left from an earlier turn is never for this one
        return
    chosen = None
    if name == "Stop":
        chosen, _ = take(session, "done"), take(session, "need")  # the turn is over: neither is left
    elif needs_you(event):
        chosen = take(session, "need")
    if not os.getenv("JARVIS_WINDOW") or os.getenv("JARVIS_LOCAL_TASK"):
        chosen = None  # only a Jarvis window's own Claude chooses lines
    text = message(event, chosen)
    busy = busy_for(session)
    if event.get("hook_event_name") == "Stop":
        # Claude can carry on later by itself (a background task finishing): time that from now.
        mark(session)
    if text and busy is not None and busy >= MIN_SECONDS:
        send(text)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # Jarvis not running, odd input: never bother Claude with it
    sys.exit(0)
