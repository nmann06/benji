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
Each window runs in a session of the window's own tmux (`tmux -L benji`, sessions benji-1,
benji-2..., started as benji_code/detach.py starts them), and the terminal on hyde's screen only
shows that session. So closing the terminal doesn't stop the work, and the same window can be
pulled up on the laptop over ssh (open_on_computer: `tmux -L benji attach -t =benji-3`), or with
`benji attach` there. With no desktop, it just runs in its session. Without the window's tmux
(no tmux, or a window too old to have detach.py), it opens in the terminal as before, or a tmux
session of the default server.

What the owner says to Benji for a task ("tell it to commit and push") goes to it with
message(): into its window's inbox if it's open (benji_code/presence.py), or as the first
prompt of the conversation reopened, unattended, if it has closed.
"""

import importlib.util
import json
import logging
import os
import re
import shlex
import shutil
import signal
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
DETACH = WINDOW.parent / "benji_code" / "detach.py"  # the window's tmux (`tmux -L benji`)
SOCKET = "benji"  # detach.SOCKET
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


def unattended():
    """The window's options for working alone: what every local task runs with."""
    return ["--mode=auto", "--unattended", "--close-when-done",
            "--disallowed-tools=AskUserQuestion", f"--append-system-prompt={instructions()}"]


def window_command(request, name, session_id):
    """The Benji window, sent the request, running unattended. "--opt=value", so a request
    starting with "-" is still a value."""
    return [str(WINDOW), f"--prompt={request}", f"--name=Local task: {name}",
            f"--session-id={session_id}", *unattended()]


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
    (on hyde's screen) or "tmux" (no screen), "tmux": its tmux session, "socket": "benji" (or
    absent for the default server)}; raises RuntimeError if nothing would start."""
    request = request.strip()
    if not request:
        raise ValueError("No task given")
    name = (name or "").strip() or short_name(request)
    session_id = str(uuid.uuid4())
    started = {"name": name, "session_id": session_id}
    with _lock:
        started.update(_open(window_command(request, name, session_id)[1:], name, session_id))
        _log(started, request, source)
    log.info("local task %r started in a %s (session %s, from %s)", name, started["where"],
             session_id, source or "?")
    return started


def _child_env():
    env = dict(os.environ)
    for key in [k for k in env if k.startswith("CLAUDE")] + ["BENJI_PROJECT", "JARVIS_PROJECT"]:
        env.pop(key, None)  # never a child of some other Claude Code session
    return env


def _detach_module():
    """The window's benji_code/detach.py, loaded from its file (standard library only), or None
    if it isn't there or there's no tmux."""
    if not DETACH.is_file() or not shutil.which("tmux"):
        return None
    try:
        spec = importlib.util.spec_from_file_location("benji_detach", DETACH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception as e:  # noqa: a broken wrapper mustn't stop the task: the old way then
        log.warning("local task: couldn't load %s: %s", DETACH, e)
        return None
    return module if hasattr(module, "revive") else None


def _open_detached(args, env):
    """The window (benji-code with args) in a new detached session of the window's tmux, as
    detach.py starts one, so it can be attached from anywhere. Its name, or None."""
    detach = _detach_module()
    if detach is None:
        return None
    scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect"] if shutil.which("systemd-run") else []
    for _ in range(5):
        session = detach.next_name({s["name"] for s in detach.sessions([detach.SOCKET])})
        try:
            detach.revive(session, str(FOLDER), args, env, scope)
            return session
        except OSError as e:
            if "already there" not in str(e):
                log.warning("local task: the window's tmux failed: %s", e)
                return None
    return None


def attach_command(session, socket=SOCKET):
    """The command that shows a task's tmux session in a terminal."""
    if socket:
        return ["tmux", "-L", socket, "attach-session", "-t", f"={session}"]
    return ["tmux", "attach-session", "-t", f"={session}"]


def _open(args, name, session_id, script=None):
    """Open the window (benji-code with args) for a task: in the window's tmux, shown in a
    terminal on the desktop if there is one; without that tmux, in a terminal, else a tmux
    session. {"where", "tmux", "socket"}. Call with _lock held."""
    env = _child_env()
    title = f"Local task: {name}"
    graphical = graphical_env()
    shown = {**env, **{k: v for k, v in (graphical or {}).items() if k in GRAPHICAL}}
    session = _open_detached(args, {**env, "BENJI_LOCAL_TASK": name})
    if session:
        opened = {"where": "tmux", "tmux": session, "socket": SOCKET}
        if graphical is not None and _open_window(attach_command(session), title, shown):
            opened["where"] = "window"
        return opened
    argv = launcher([str(WINDOW), *args], session_id, name, script)
    if graphical is not None and _open_window(argv, title, shown):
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


def _task_pids(session_id):
    """The processes running the task's conversation: its terminal or tmux command (the launcher
    script), the window (--session-id, or -r when reopened) and everything under them. Only
    those argv shapes, so a shell that merely mentions the id (a grep) is left alone."""
    scripts = {f"{session_id}.sh", f"{session_id}-reopen.sh"}
    children, roots = {}, set()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            argv = (proc / "cmdline").read_bytes().decode(errors="replace").split("\0")
            ppid = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        pid = int(proc.name)
        children.setdefault(ppid, []).append(pid)
        if (f"--session-id={session_id}" in argv or any(Path(a).name in scripts for a in argv)
                or any(a == "-r" and b == session_id for a, b in zip(argv, argv[1:]))):
            roots.add(pid)
    roots.discard(os.getpid())
    found, todo = set(), list(roots)
    while todo:
        pid = todo.pop()
        if pid not in found:
            found.add(pid)
            todo.extend(children.get(pid, []))
    return found


def stop(entry):
    """Close a task's window, stopping its work; its conversation stays, so reopen() can carry
    on with it. Whether anything was running."""
    pids = _task_pids(entry["session_id"])
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    if pids:
        log.info("local task %r stopped (%d processes)", entry.get("name"), len(pids))
    return bool(pids)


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


def reopen(entry, prompt=None):
    """Open a finished task's conversation in a window again: for the owner to look at (not
    unattended), or, with a prompt, sent that and working on it alone again, as at the start.
    {"name", "session_id", "where", "tmux", "socket"}; raises RuntimeError if nothing opened."""
    session_id, name = entry["session_id"], entry.get("name") or "task"
    args = ["-r", session_id]
    if prompt:
        args += [f"--prompt={prompt}", *unattended()]
    with _lock:
        opened = _open(args, name, session_id, script=f"{session_id}-reopen")
    log.info("local task %r reopened in a %s%s", name, opened["where"], " with a message" if prompt else "")
    return {"name": name, "session_id": session_id, **opened}


def window(entry):
    """The open window's presence record (benji_code/presence.py) for a task, or None."""
    from benji.tools import windows  # here: benji.tools imports this module
    found = [w for w in windows.windows() if w.get("session") == entry["session_id"]]
    found.sort(key=lambda w: (w.get("stale", False), -(w.get("updated") or 0)))
    return found[0] if found else None


INBOX = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "benji-windows" / "inbox"
FROM = {"voice": "by voice", "discord": "in Discord", "terminal": "in the terminal",
        "text": "by text"}


def relayed(message, channel):
    """What the window is sent: the owner's words, said to Benji, for it."""
    how = FROM.get(channel, "")
    return (f"The owner said this to Benji{' ' + how if how else ''} for you to do, as a message "
            f"from them: {message.strip()}")


def _tmux_type(state, text):
    """Type text into a window that has no inbox (one opened before there was one) through its
    tmux, and press Enter. Whether it went."""
    session, socket = state.get("detached_tmux"), state.get("tmux_socket") or SOCKET
    pane = state.get("tmux")
    target = ["-L", socket, "send-keys", "-t", f"={session}:"] if session else (
        ["send-keys", "-t", pane] if pane else None)
    if target is None or not shutil.which("tmux"):
        return False
    flat = " ".join(text.split())  # one line: an Enter in it would send part of it
    for keys in (["-l", flat], ["Enter"]):
        done = subprocess.run(["tmux", *target, *keys], capture_output=True, timeout=10)
        if done.returncode:
            return False
        time.sleep(0.3)
    return True


def message(entry, text, channel=""):
    """Pass the owner's words on to a task. Returns how: "inbox" (its open window has it),
    "typed" (typed into an older open window), "reopened" (its window had closed: reopened on
    it, working alone again; {"where"...} in the second item) or "busy" (an older window, mid-
    turn, that can't take it now). Raises RuntimeError if it can't be reopened."""
    text = relayed(text, channel)
    state = window(entry)
    if state is not None and not state.get("stale"):
        if state.get("inbox"):
            folder = INBOX / str(state["pid"])
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            name = f"{time.time():.6f}-{uuid.uuid4().hex[:8]}.json"
            tmp = folder / f".{name}.tmp"
            tmp.write_text(json.dumps({"text": text, "from": channel}))
            tmp.rename(folder / name)  # not *.json until it's whole: the window reads those
            return "inbox", None
        if state.get("busy") or state.get("waiting"):
            return "busy", None
        if _tmux_type(state, text):
            return "typed", None
        return "busy", None
    if is_running(entry["session_id"]):  # open, but not a window that says how it is
        return "busy", None
    return "reopened", reopen(entry, prompt=text)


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
        attach = shlex.join(attach_command(started["tmux"], started.get("socket")))
        return (f"Started local task \"{started['name']}\" in tmux (no desktop to open a window "
                f"on): `{attach}`. Session {started['session_id']}.")
    if spoken:
        return STARTED
    return (f"Started local task \"{started['name']}\" in a Benji window on hyde. "
            f"Reopen it later with `benji -r {started['session_id']}` from the home folder.")


def with_images(request, images):
    """The request with the images the owner sent with it (saved on hyde by the Discord bot)
    listed at the end, for the window to open."""
    if not images:
        return request
    return (request + "\n\nFiles the owner sent with this request (saved on this computer; "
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
