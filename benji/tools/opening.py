"""Putting something in front of the owner: "pull it up for me", "open it on my laptop". A local
task's window, a web page or a file, on the Windows laptop (through the laptop link,
benji.laptop) or on hyde's own screen.

A local task opens on the laptop as ssh to hyde showing its window's tmux session (the same
window, still working, also on hyde's screen if it's shown there); a finished one is reopened
there on its conversation. Files in ~/OneDrive open from the laptop's own synced copy; any other
file is copied over first.
"""

import logging
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

from benji import laptop, local_task
from benji.tools import asker, tool

log = logging.getLogger(__name__)

OWNER = ("voice", "discord", "terminal")
HOME = Path.home()


@tool("Open something for the owner to look at or work in, on their Windows laptop or on hyde "
      "(this computer, at home): when they ask to open, pull up, show or bring up something "
      "(\"pull it up for me\", \"open it on my laptop\", \"open the lab report\", \"open that "
      "website\", \"open Spotify on my laptop\"). what is: mac_screen for the Mac VM's screen (\"open the vnc\", \"the Mac\", "
      "\"the Mac VM\", \"VNC\"), which on the laptop opens TigerVNC connected to it, starting "
      "the VM first if it's off; app for a program on the laptop, by its "
      "name in the Start menu (Spotify, Word, Calculator, LTspice, Google Chrome); file for a document or other file (a report, lab, Word document, "
      "PDF, slides, picture, LTspice schematic (.asc, opens in LTspice): its full path on "
      "hyde, ~/OneDrive/ and the path onedrive_search gives; if you don't have it, find it "
      "first with onedrive_search; it's a file even when a local task made it); url for a web page (a "
      "link you have, such as a Google Drive file's or one from an email, or a well-known "
      "site's address you know, like a university's home page); local_task only for a local "
      "task's own window (\"pull up the task\", or \"it\" right after you've talked about "
      "a task). Say where it opened, or why not, in a few words.",
      what={"type": "string", "enum": ["local_task", "url", "file", "app", "mac_screen"]},
      target={"type": "string", "description": "For local_task, words from the task's name or "
              "request (empty: the most recent task); for url, the link; for file, its full "
              "path on hyde; for app, its name in the Start menu"},
      computer={"type": "string", "enum": ["laptop", "hyde"], "description": "laptop (their "
                "Windows laptop) unless they say hyde, here at home, this computer or the "
                "screen at home"})
def open_on_computer(what, target, computer):
    if asker.get() not in OWNER:
        return "Only the owner can have things opened, by voice, in Discord or the terminal."
    target = (target or "").strip()
    if what == "local_task":
        return _local_task(target, computer)
    if what == "url":
        if urlparse(target).scheme not in ("http", "https") or not urlparse(target).netloc:
            return "Only web links (http or https) can be opened."
        request, label = {"kind": "url", "url": target}, urlparse(target).netloc
    elif what == "file":
        path = Path(target).expanduser()
        if not path.is_absolute():
            return "Give the file's full path on hyde (find it with onedrive_search first)."
        path = path.resolve()
        if not path.is_file():
            return f"There's no file {target} on hyde."
        if HOME.resolve() not in path.parents:
            return "Only files in the owner's home folder on hyde can be opened."
        request, label = laptop.file_request(path), path.name
    elif what == "mac_screen":
        booting = _start_mac_vm()
        if booting is not None and booting.startswith("Couldn't"):
            return booting
        if computer == "hyde":
            viewer = HOME / "vm" / "viewer.sh"
            env = local_task.graphical_env()
            if env is None or not viewer.is_file():
                return "There's no screen on hyde to show the Mac on."
            subprocess.Popen([str(viewer)], env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return "The Mac's screen is up on hyde." + (f" {booting}" if booting else "")
        request, label = {"kind": "vnc"}, "the Mac's screen"
        result = _on_laptop(request, label)
        return f"{result} {booting}" if booting else result
    elif what == "app":
        if not target:
            return "Say which app to open."
        if computer == "hyde":
            return "Apps can only be opened on the laptop, not on hyde."
        request, label = {"kind": "app", "name": target}, target
    else:
        return f"Can't open a {what!r}."
    if computer == "hyde":
        return _here(request.get("url") or request.get("path"), label)
    return _on_laptop(request, label)


def _start_mac_vm():
    """Start the Mac VM (the macos-vm user service) if it isn't running: None if it was
    already, else what to tell the owner."""
    try:
        state = subprocess.run(["systemctl", "--user", "is-active", "macos-vm"],
                               capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None  # can't tell: open the screen anyway
    if state in ("active", "activating", "reloading"):
        return None
    try:
        subprocess.run(["systemctl", "--user", "start", "--no-block", "macos-vm"],
                       capture_output=True, timeout=15, check=True)
    except (OSError, subprocess.SubprocessError) as e:
        return f"Couldn't start the Mac VM ({state or 'unknown'}): {e}."
    log.info("started the Mac VM (it was %s)", state)
    return ("The Mac VM was off, so it's starting now; its screen stays black for a few "
            "minutes while macOS boots.")


def _on_laptop(request, label):
    try:
        ok, why = laptop.send(request)
    except laptop.NotConnected as e:
        if str(e) == "never":
            return ("The laptop link isn't set up yet: on the laptop, update the benji command "
                    "in the PowerShell profile and run benji --update (docs/other-laptop.md "
                    "in ~/benji).")
        return ("The laptop isn't connected right now (asleep, off, or off Tailscale), so "
                f"{label} couldn't be opened there.")
    if ok:
        return f"Opened {label} on the laptop."
    if ok is None:
        return f"Sent {label} to the laptop; it hasn't said it opened it yet."
    return f"The laptop couldn't open {label}: {why}."


def _here(target, label):
    """Open a link or file on hyde's screen."""
    env = local_task.graphical_env()
    if env is None or not shutil.which("xdg-open"):
        return "There's no screen on hyde to open it on."
    try:
        subprocess.Popen(local_task._scoped(["xdg-open", target]), env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        return f"Couldn't open {label} on hyde: {e}."
    return f"Opened {label} on hyde."


def _local_task(which, computer):
    entry = local_task.find(which)
    if entry is None:
        return f"No local task matches {which!r}."
    name = entry.get("name") or "task"
    state = local_task.window(entry)
    if state is not None and state.get("detached_tmux"):
        session, socket = state["detached_tmux"], state.get("tmux_socket") or local_task.SOCKET
        command = local_task.attach_command(session, socket)
        if computer == "hyde":
            env = local_task.graphical_env()
            if env is None:
                return f"There's no screen on hyde; it's in tmux: `{shlex.join(command)}`."
            if not local_task._open_window(command, f"Local task: {name}", env):
                return f"Couldn't open a terminal on hyde for \"{name}\"."
            return f"\"{name}\" is up on hyde's screen."
        return _on_laptop({"kind": "terminal", "command": shlex.join(command),
                           "title": f"Local task: {name}"}, f"\"{name}\"")
    if state is not None or local_task.is_running(entry["session_id"]):
        # Open in a window of its own on hyde, not in the window's tmux (a task from before
        # they ran there): only one place can show it.
        if computer == "hyde":
            return f"\"{name}\" is already open in its window on hyde."
        if state is None or state.get("busy") or state.get("waiting"):
            return (f"\"{name}\" is still working in a window on hyde that can't be shown "
                    "anywhere else; it can be opened on the laptop once it's done.")
        local_task.stop(entry)  # done and idle: close it there to carry on with it here
        for _ in range(25):
            if not local_task.is_running(entry["session_id"]):
                break
            time.sleep(0.2)
    if computer == "hyde":
        try:
            opened = local_task.reopen(entry)
        except RuntimeError as e:
            return f"Couldn't reopen \"{name}\" on hyde: {e}."
        return f"Reopened \"{name}\" on hyde ({'a window' if opened['where'] == 'window' else 'tmux'})."
    folder = entry.get("folder") or str(local_task.FOLDER)
    command = (f"cd {shlex.quote(folder)} && exec {shlex.quote(str(local_task.WINDOW))} "
               f"-r {shlex.quote(entry['session_id'])}")
    return _on_laptop({"kind": "terminal", "command": command, "title": f"Local task: {name}"},
                      f"\"{name}\"")
