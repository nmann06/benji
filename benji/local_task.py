"""Local tasks: a job handed to a Benji window (~/benji-wrapper, Claude Code on the owner's
Claude plan) opened on hyde's screen, which works on it by itself while the owner can watch it
and take over by typing in it. Unlike a project (benji.project), nothing is said aloud while
it works and nothing comes back to Benji: it's fire-and-forget, and the window's usual
"I'm finished" alert (deploy/claude-hook.py) says when it's done.

Started from voice ("do my 353 prelab" -> "Local task, sir?" -> "yes"; or "local task: ..."
straight away), Discord (/local ...) or the terminal (benji local task: ...). The yes is
heard here, not by Claude (offer/answer): across two turns Claude was found unreliable.

The window runs unattended (questions answered "use your judgement", unanswered permission
prompts refused after two minutes), in Claude Code's auto permission mode, with the standing
instructions below (or data/local-task-instructions.md, if there is one) added to its system
prompt. Each one is logged in data/local-tasks.jsonl with its session id. Once it's done and
has been idle a minute, the window closes by itself (the window's --close-when-done), so a
finished task doesn't keep a Claude Code running; local_task_status says how it went, and
reopen_local_task (or `benji -r <id>` in the home folder) opens it again. Its conversation
list shows it as "Local task: <name>".
With no desktop session to open a window on, it runs in a tmux session instead.
"""

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from benji import config

log = logging.getLogger(__name__)

# What every local task is told, after Benji's persona. Put a different text in
# data/local-task-instructions.md to change it without touching the code.
LOCAL_TASK_INSTRUCTIONS = """This is a local task. The owner asked Benji (by voice or \
Discord) for the job in the first message and walked away; nobody is watching this window to \
answer you, so:

- Work on your own. Never ask the owner anything: no AskUserQuestion, and don't end with \
"Should I...?" or "Want me to...?". Where something is unclear, make the most reasonable \
assumption, note it, and carry on.
- Finish the whole task, not a plan or a first part of it.
- The request may come from speech recognition, with misheard words: go with the most likely \
meaning. A bare number like "353" is a course code (ELEC 353).
- Course materials (lab manuals, prelab and assignment handouts, slides, syllabi) are on OnQ \
(the onq_* tools) and in the owner's OneDrive (onedrive_list, onedrive_search, onedrive_read).
- Save what you make in the cloud, not only on this computer, unless the request says otherwise:
  - Class work (anything for a course: a course code, labs, prelabs, assignments, reports) goes \
in OneDrive, in that class's folder. First look at how the folders are laid out (onedrive_list \
from the top, onedrive_search for the course code) and follow that: put it next to similar \
files (a Labs or "Lab 3" folder, say), making a new folder with onedrive_create_folder only \
where the layout calls for one. onedrive_save writes a Word document (.docx) from text, \
with "# " and "## " lines as headings; use it for written work unless asked for something else.
  - The owner's OneDrive is also synced to this computer at ~/OneDrive (each class has a \
folder, such as ~/OneDrive/353), and the onedrive_* tools may not be set up. If they fail, \
read and save there directly instead: what's written there uploads by itself. Make Word \
documents with LibreOffice (soffice --headless --convert-to docx), which is installed.
  - Everything else goes in Google Drive (the Google Drive connector's create_file).
  - If the request says where it should go, or not to upload it, do that instead.
  - If a deliverable can't be uploaded that way (a tool missing or failing, or a file \
onedrive_save can't make), keep it in the task's folder on this computer and say so.
- Keep working files on this computer in ~/local-tasks/<a short folder name for this task>/.
- End with a short summary: what you did, where each file is (its folder, and a link if you \
have one), and the assumptions you made."""

INSTRUCTIONS_FILE = config.ROOT / "data" / "local-task-instructions.md"
LOG_FILE = config.ROOT / "data" / "local-tasks.jsonl"
SCRIPTS = config.ROOT / "data" / "local-tasks"  # each task's launcher (see launcher())
WINDOW = Path(os.getenv("LOCAL_TASK_WINDOW", "~/benji-wrapper/benji-code")).expanduser()
FOLDER = Path(os.getenv("LOCAL_TASK_FOLDER", "~")).expanduser()  # where `benji -r` finds them
TERMINALS = ["xfce4-terminal", "gnome-terminal", "xterm"]  # hyde's first
QUESTION = "Local task, sir?"
STARTED = "Starting it now, sir."
CONFIRM_SECONDS = 120  # a yes later than this is to something else
# The desktop session's variables a window needs; a service started at boot may not have them,
# but the user manager has them once the owner's (auto-)login has put them there.
GRAPHICAL = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS",
             "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE")

_lock = threading.Lock()


def instructions():
    """The standing instructions: data/local-task-instructions.md if there is one, else
    LOCAL_TASK_INSTRUCTIONS."""
    try:
        text = INSTRUCTIONS_FILE.read_text().strip()
    except OSError:
        text = ""
    return text or LOCAL_TASK_INSTRUCTIONS


_NAME_LEAD = re.compile(r"^(?:please |can you |could you |go |and )*(?:do|finish|write|make|"
                        r"work on|start|get|help me with|help with)?\s*(?:my |the |a |an |me a |me an )?",
                        re.I)


def short_name(request):
    """A few words to call the task by: "do my 353 prelab" -> "353 prelab"."""
    words = _NAME_LEAD.sub("", request.strip().rstrip(".!?")).split()
    name = " ".join(words[:5])
    if len(name) > 40:
        name = name[:40].rsplit(" ", 1)[0]
    return name or "task"


def window_command(request, name, session_id):
    """The Benji window, sent the request, running unattended. "--opt=value", so a request
    starting with "-" is still a value."""
    return [str(WINDOW), f"--prompt={request}", f"--name=Local task: {name}",
            f"--session-id={session_id}", "--mode=auto", "--unattended", "--close-when-done",
            "--disallowed-tools=AskUserQuestion", f"--append-system-prompt={instructions()}"]


def launcher(argv, session_id, name, script=None):
    """A script that runs argv, as the command for the terminal or tmux. Not argv itself: GTK
    takes options such as --name and --display out of a terminal's command line wherever they
    are, -x or not, and tmux wants one shell command. BENJI_LOCAL_TASK is set in it, since a
    tmux server already running gives a new session its own environment, not the caller's."""
    SCRIPTS.mkdir(parents=True, exist_ok=True)
    path = SCRIPTS / f"{script or session_id}.sh"
    path.write_text(f"#!/bin/sh\n# A local task (benji/local_task.py)\n"
                    f"export BENJI_LOCAL_TASK={shlex.quote(name)}\nexec {shlex.join(argv)}\n")
    path.chmod(0o700)
    return ["/bin/sh", str(path)]


def graphical_env():
    """This process's environment with the desktop session's variables brought up to date from
    the user manager, or None if there's no display to open a window on."""
    env = dict(os.environ)
    try:
        out = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    for line in out.splitlines():
        key, _, value = line.partition("=")
        if key in GRAPHICAL:
            env[key] = value
    if env.get("WAYLAND_DISPLAY"):
        return env
    display = env.get("DISPLAY", "")
    if m := re.fullmatch(r":(\d+)(?:\.\d+)?", display):  # a local X server: its socket
        return env if Path(f"/tmp/.X11-unix/X{m[1]}").exists() else None
    return env if display else None


def terminal_command(terminal, title, argv):
    if terminal == "xfce4-terminal":  # its own process, so a bad display shows up as an exit
        return [terminal, "--disable-server", "--title", title, "--working-directory",
                str(FOLDER), "-x", *argv]
    if terminal == "gnome-terminal":
        return [terminal, "--title", title, "--working-directory", str(FOLDER), "--", *argv]
    return [terminal, "-T", title, "-e", *argv]


def _scoped(argv):
    """argv in a systemd scope of its own, so restarting Benji's service doesn't close it."""
    if shutil.which("systemd-run"):
        return ["systemd-run", "--user", "--scope", "--quiet", "--collect", *argv]
    return argv


def _open_window(argv, title, env):
    """Open argv in a terminal window on the desktop; whether it opened."""
    terminal = next((t for t in TERMINALS if shutil.which(t)), None)
    if terminal is None:
        return False
    try:
        proc = subprocess.Popen(_scoped(terminal_command(terminal, title, argv)), cwd=FOLDER,
                                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        log.warning("local task: couldn't run %s: %s", terminal, e)
        return False
    try:
        code = proc.wait(timeout=3)  # still open after this: the window is up
    except subprocess.TimeoutExpired:
        proc.stderr.close()
        return True
    log.warning("local task: %s exited (%s): %s", terminal, code,
                proc.stderr.read().decode(errors="replace").strip()[-300:])
    return False


def _open_tmux(argv, session, env):
    """Run argv in a detached tmux session; whether it started."""
    if not shutil.which("tmux"):
        return False
    made = subprocess.run(_scoped(["tmux", "new-session", "-d", "-s", session, "-c", str(FOLDER),
                                   "-x", "200", "-y", "50", shlex.join(argv)]),
                          cwd=FOLDER, env=env, capture_output=True, text=True, timeout=15)
    if made.returncode:
        log.warning("local task: tmux failed: %s", made.stderr.strip())
    return made.returncode == 0


def start(request, name="", source=""):
    """Open a Benji window on the request. Returns {"name", "session_id", "where": "window"
    or "tmux", "tmux": session name (tmux only)}; raises RuntimeError if neither would start."""
    request = request.strip()
    if not request:
        raise ValueError("No task given")
    name = (name or "").strip() or short_name(request)
    session_id = str(uuid.uuid4())
    argv = launcher(window_command(request, name, session_id), session_id, name)
    started = {"name": name, "session_id": session_id}
    with _lock:
        started.update(_open(argv, name))
        _log(started, request, source)
    log.info("local task %r started in a %s (session %s, from %s)", name, started["where"],
             session_id, source or "?")
    return started


def _child_env():
    env = dict(os.environ)
    for key in [k for k in env if k.startswith("CLAUDE")] + ["BENJI_PROJECT", "JARVIS_PROJECT"]:
        env.pop(key, None)  # never a child of some other Claude Code session
    return env


def _open(argv, name):
    """Open argv in a window on the desktop, else a tmux session: {"where", "tmux"}. Call with
    _lock held."""
    env = _child_env()
    graphical = graphical_env()
    if graphical is not None and _open_window(argv, f"Local task: {name}", {**env, **{
            k: v for k, v in graphical.items() if k in GRAPHICAL}}):
        return {"where": "window"}
    tmux = "local-" + (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "task")
    tmux += time.strftime("-%H%M")
    if not _open_tmux(argv, tmux, env):
        raise RuntimeError("couldn't open a terminal window or a tmux session")
    return {"where": "tmux", "tmux": tmux}


# Finished tasks close their windows by themselves (the window's --close-when-done); these
# find them again, say how they went and reopen them.

def recent(limit=10):
    """The newest logged tasks first."""
    try:
        lines = LOG_FILE.read_text().splitlines()
    except OSError:
        return []
    entries = []
    for line in reversed(lines):
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
        if len(entries) >= limit:
            break
    return entries


def is_running(session_id):
    """Whether a window (or anything else) has the task's conversation open."""
    needle = session_id.encode()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if needle in (proc / "cmdline").read_bytes():
                return True
        except OSError:
            continue
    return False


def transcript(entry):
    folder = re.sub(r"[^A-Za-z0-9]", "-", entry.get("folder") or str(FOLDER))
    return Path("~/.claude/projects").expanduser() / folder / f"{entry['session_id']}.jsonl"


def last_message(entry, limit=1200):
    """The task's last words (its summary, if it finished), or ""."""
    try:
        lines = transcript(entry).read_text(errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("type") != "assistant" or msg.get("isSidechain"):
            continue
        content = (msg.get("message") or {}).get("content") or []
        text = "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text").strip()
        if text:
            return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + " ..."
    return ""


def find(which=""):
    """The newest task whose session id starts with which, or whose name or request has all of
    its words; the newest task of all for an empty which. None if nothing matches."""
    which = which.strip().lower()
    words = _words(which)
    for entry in recent(200):
        if not which:
            return entry
        if entry.get("session_id", "").startswith(which):
            return entry
        haystack = " ".join(_words(f"{entry.get('name', '')} {entry.get('prompt', '')}"))
        if words and all(re.search(r"\b" + re.escape(w), haystack) for w in words):
            return entry
    return None


def reopen(entry):
    """Open a finished task's conversation in a window again (not unattended: it's for the
    owner). {"name", "session_id", "where", "tmux"}; raises RuntimeError if nothing opened."""
    session_id, name = entry["session_id"], entry.get("name") or "task"
    argv = launcher([str(WINDOW), "-r", session_id], session_id, name, script=f"{session_id}-reopen")
    with _lock:
        opened = _open(argv, name)
    log.info("local task %r reopened in a %s", name, opened["where"])
    return {"name": name, "session_id": session_id, **opened}


def _log(started, request, source):
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    entry = {"time": datetime.now().astimezone().isoformat(timespec="seconds"),
             "source": source, "prompt": request, **started, "folder": str(FOLDER)}
    with open(LOG_FILE, "a") as f:
        f.write(json.dumps(entry) + "\n")


def described(started, spoken=False):
    """What to tell the owner about a task that started."""
    if started["where"] == "tmux":
        if spoken:
            return ("There's no screen to open it on, sir, so it's running in tmux session "
                    f"{started['tmux'].replace('-', ' ')}.")
        return (f"Started local task \"{started['name']}\" in tmux (no desktop to open a window "
                f"on): `tmux attach -t {started['tmux']}`. Session {started['session_id']}.")
    if spoken:
        return STARTED
    return (f"Started local task \"{started['name']}\" in a Benji window on hyde. "
            f"Reopen it later with `benji -r {started['session_id']}` from the home folder.")


def with_images(request, images):
    """The request with the images the owner sent with it (saved on hyde by the Discord bot)
    listed at the end, for the window to open."""
    if not images:
        return request
    return (request + "\n\nImages the owner sent with this request (saved on this computer; "
            "open them with Read):\n" + "\n".join(f"- {p}" for p in images))


# The images saved from the message being answered in a channel, for offer_local_task.
_images = {}  # channel -> [paths]


def set_images(channel, paths):
    with _lock:
        if paths:
            _images[channel] = [str(p) for p in paths]
        else:
            _images.pop(channel, None)


def images(channel):
    with _lock:
        return list(_images.get(channel, ()))


# Confirmation: "Local task, sir?" waits here for the owner's next words, per channel.
_offers = {}  # channel -> {"request", "name", "images", "at"}


def offer(channel, request, name="", images=()):
    with _lock:
        _offers[channel] = {"request": request.strip(), "name": name.strip(),
                            "images": list(images), "at": time.monotonic()}


def dropped_note(offered):
    """For Claude, when the owner's answer to "Local task, sir?" was neither a yes nor a no
    ("save it in my OneDrive"): the offer is gone, and it must neither pretend the task is
    running nor lose it if the answer meant yes."""
    return ('Your "Local task, sir?" offer was NOT started: the owner\'s reply wasn\'t a plain yes '
            f'or no. The task offered: {offered["request"]}\nIf their reply means yes or adds '
            "details for it (where to save it, what to include), call offer_local_task now with "
            "asked_for true and the request with their details added. Otherwise answer it as usual. "
            "Never say the task is running, saved or done unless a tool says so.")


def offered_request(offered, extra=""):
    """The request to start for a yes to an offer, with what more the owner said and its images."""
    request = offered["request"] + (f" ({extra})" if extra else "")
    return with_images(request, offered.get("images"))


def take_offer(channel):
    """The offer waiting in channel (taken away), or None if there's none or it's old."""
    with _lock:
        waiting = _offers.pop(channel, None)
    if waiting and time.monotonic() - waiting["at"] <= CONFIRM_SECONDS:
        return waiting
    return None


def has_offer(channel):
    with _lock:
        waiting = _offers.get(channel)
    return bool(waiting) and time.monotonic() - waiting["at"] <= CONFIRM_SECONDS


def drop_offer(channel):
    with _lock:
        _offers.pop(channel, None)


def _words(text):
    return re.sub(r"[^a-z0-9' ]+", " ", text.lower().replace("’", "'")).split()


_FILLER = {"benji", "jarvis", "hey", "ok", "okay", "sir", "please", "thanks", "thank", "you",
           "then", "now", "oh", "um", "uh", "yeah", "yes", "sure", "and", "so"}
_YES_WORDS = (r"(?:yes|yeah|yep|yup|yah|ya|sure|correct|affirmative|absolutely|definitely|"
              r"please|ok|okay|alright|do it|go ahead|go for it|go on|start it|run it|"
              r"sounds good|that's right|(?:make it )?(?:a )?local task)")
_YES = re.compile(r"^(?:(?:hey |ok |okay |oh |um |uh )?(?:jarvis |benji )?)?" + _YES_WORDS + r"\b(.*)$")
_MORE_YES = re.compile(r"^\s*" + _YES_WORDS + r"\b(.*)$")
_NOT = {"no", "not", "nope", "wait", "cancel", "stop", "never", "nevermind", "hold"}  # "yeah, no"


def answer(text):
    """The owner's reply to "Local task, sir?": (True, anything more they said, to add to the
    request) for a yes, else (False, "")."""
    words = _words(text)
    m = _YES.match(" ".join(words))
    if not m:
        return False, ""
    after = m[1]
    while (more := _MORE_YES.match(after)) or (after.split() or [""])[0] in _FILLER:
        after = more[1] if more else after.split(None, 1)[1] if len(after.split()) > 1 else ""
    rest = after.split()
    while rest and rest[0] in _FILLER | {"but", "just", "with"}:
        rest.pop(0)
    if rest and rest[0] in _NOT:
        return False, ""
    if not [w for w in rest if w not in _FILLER]:
        return True, ""
    extra = text.strip()
    # what came after the yes, in the owner's own words and capitals
    cut = re.search(r"\b" + re.escape(rest[0]) + r"\b", extra, re.I)
    return True, (extra[cut.start():] if cut else " ".join(rest)).strip(" .,!")


_DIRECT = re.compile(
    r"^(?:(?:hey |ok |okay )?(?:jarvis|benji)[,.]?\s+)?(?:(?:can you |could you |please )?"
    r"(?:run|start|do|make|open|launch|kick off)\s+(?:a |an |the )?)?(?:new )?local task"
    r"(?:\s+(?:to|for|that|which|on|about))?\s*[:,.\-]?\s+(.{3,})$", re.I | re.S)
_DIRECT_AFTER = re.compile(
    r"^(?:(?:hey |ok |okay )?(?:jarvis|benji)[,.]?\s+)?(.{3,}?)[,.]?\s+(?:as|in) (?:a |an )?local task[.!]?$",
    re.I | re.S)


def direct_request(text):
    """The request in "local task: <request>", "run a local task to <request>" or "<request>
    as a local task", or None."""
    text = text.strip()
    m = _DIRECT.match(text) or _DIRECT_AFTER.match(text)
    if not m:
        return None
    request = m[1].strip()
    return request if len(request.split()) >= 2 else None
