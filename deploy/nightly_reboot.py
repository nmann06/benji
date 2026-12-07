"""hyde's nightly restart: whether now's a good time, and putting the Benji windows back after.

    python3 deploy/nightly_reboot.py check [--dry-run]   0: restart now (windows saved), 3: not now
    python3 deploy/nightly_reboot.py reopen              at boot: reopen the saved windows

`check` runs as the owner from the root timer deploy/nightly-reboot.timer (every 15 minutes
from 3:00 to 4:45), which restarts the machine when it exits 0. It says no unless all of these hold:

- hyde has been up MIN_UPTIME_DAYS or more (so it's once in a while, not every night);
- every Benji window (~/benji-wrapper) says it's idle: no turn going, no /manager thread working
  or waiting on a dialog, nothing waiting out the usage limit (/keepitgoin). The windows say so in
  $XDG_RUNTIME_DIR/benji-windows/<pid>.json (benji_code/presence.py); a window without one, or
  one gone quiet, counts as busy, so windows opened before that existed hold the restart off;
- Benji itself isn't doing anything: nothing running in benji.service besides Benji (a reply
  being spoken, an alarm ringing, a project's or an overnight auto todo's `claude -p`), and no
  user service mid-run (job funnel);
- no alarm in the next ALARM_MARGIN minutes (its briefing is written before it) and no timer
  running out in the next TIMER_MARGIN (running timers are saved and come back by themselves).

Then it writes REOPEN: the Benji windows in the benji tmux (`tmux -L benji`, which benji-code
starts over ssh: attached or detached, session names benji-1, benji-2...), every session of
the owner's own tmux (folder, and the Benji window's conversation in it), and Benji windows
opened outside tmux, which come back in tmux sessions of their own. Two kinds of window don't
come back (layout()): a second window on a conversation another window has open (resuming it
again from the laptop, with the first one left running detached, made five of one), and one
whose conversation has had no message for STALE_DAYS; either can be opened again with
`benji -r <id>`. A session of the owner's tmux left with nothing else isn't reopened.
At boot, deploy/benji-reopen.service runs `reopen`: the benji tmux sessions come back on that
socket under the same names, started as benji_code/detach.py starts them, so `benji attach`
finds them; the owner's own sessions come back as they were (`tmux attach -t <name>`). Each
Benji window is reopened on its conversation with `benji -r <id>` (manager threads come back
with it; nothing is sent, so no turn starts). A window that won't open doesn't stop the others.

Benji was Jarvis before: windows still running from then report in jarvis-windows/ and sit on
`tmux -L jarvis`, the service may still be jarvis.service and REOPEN jarvis-reopen.json, so
those are read too (a jarvis tmux window comes back on the benji tmux).
"""

import argparse
import importlib.util
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime

HOME = os.path.expanduser("~")
BENJI = os.path.join(HOME, "benji")
WRAPPER = os.path.join(HOME, "benji-wrapper")
RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
WINDOWS = os.path.join(RUNTIME, "benji-windows")
OLD_WINDOWS = os.path.join(RUNTIME, "jarvis-windows")  # windows from before the rename
REOPEN = os.path.join(HOME, ".claude", "benji-reopen.json")
OLD_REOPEN = os.path.join(HOME, ".claude", "jarvis-reopen.json")
UNITS = ("benji", "jarvis")  # Benji's service, under its new name or its old one
HOLD = os.path.join(HOME, ".claude", "no-nightly-reboot-until")  # epoch seconds: "not tonight"

MIN_UPTIME_DAYS = 3
FRESH = 30          # seconds: a window's file older than this means the window has stopped writing it
ALARM_MARGIN = 60   # minutes
TIMER_MARGIN = 15   # minutes
REOPEN_MAX_AGE = 6 * 3600  # seconds: an older REOPEN is from a restart that didn't happen
STALE_DAYS = 2  # a window whose conversation has been quiet this long isn't reopened
PROJECTS = os.path.join(HOME, ".claude", "projects")  # Claude Code's transcripts
NOT_NOW = 3
BENJI_SOCKET = "benji"  # detach.SOCKET: `tmux -L benji`
OLD_SOCKET = "jarvis"  # detach.OLD_SOCKET, before the rename


def log(text):
    print(text, flush=True)


# --- check -------------------------------------------------------------------------------------

def uptime_days():
    with open("/proc/uptime") as f:
        return float(f.read().split()[0]) / 86400


def wrapper_pids():
    """The owner's running Benji windows: python ... benji-wrapper/launch.py."""
    pids = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            if os.stat(f"/proc/{name}").st_uid != os.getuid():
                continue
            with open(f"/proc/{name}/cmdline", "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        if any(a.endswith(b"launch.py") and (b"benji-wrapper" in a or b"jarvis-wrapper" in a)
               for a in args):
            pids.append(int(name))
    return sorted(pids)


def windows():
    """[(pid, state or None)] for each running Benji window. A window from before the rename
    (in OLD_WINDOWS) is on the old tmux socket if it's in one of Benji's own."""
    out = []
    for pid in wrapper_pids():
        state = None
        for folder, socket_name in ((WINDOWS, BENJI_SOCKET), (OLD_WINDOWS, OLD_SOCKET)):
            try:
                with open(os.path.join(folder, f"{pid}.json")) as f:
                    state = json.load(f)
            except (OSError, ValueError):
                continue
            if state.get("detached_tmux") and not state.get("tmux_socket"):
                state["tmux_socket"] = socket_name
            break
        out.append((pid, state))
    return out


def window_problem(pid, state, now):
    if state is None:
        return f"window {pid} doesn't say what it's doing (opened before presence.py? reopen it)"
    if now - state.get("updated", 0) > FRESH:
        return f"window {pid} hasn't reported for {now - state.get('updated', 0):.0f}s"
    if state.get("busy"):
        return f"window {pid} is busy"
    return None


def systemctl_user(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True).stdout


def benji_problems():
    problems = []
    for unit in UNITS:
        main = systemctl_user("show", unit, "-p", "MainPID", "--value").strip()
        group = systemctl_user("show", unit, "-p", "ControlGroup", "--value").strip()
        if not group:
            continue
        try:
            with open(f"/sys/fs/cgroup{group}/cgroup.procs") as f:
                others = [p for p in f.read().split() if p != main]
        except OSError:
            others = []
        for pid in others:
            try:
                with open(f"/proc/{pid}/comm") as f:
                    problems.append(f"Benji is running {f.read().strip()} (pid {pid})")
            except OSError:
                pass
    running = systemctl_user("list-units", "--type=service", "--state=activating", "--no-legend", "--plain")
    for line in running.splitlines():
        if line.split():
            problems.append(f"{line.split()[0]} is running")
    return problems


def alarm_problems(now):
    problems = []
    try:
        with open(os.path.join(BENJI, "data", "alarms.json")) as f:
            alarms = json.load(f).get("alarms", [])
    except (OSError, ValueError):
        alarms = []
    for alarm in alarms:
        minutes = (datetime.fromisoformat(alarm["at"]).timestamp() - now) / 60
        if minutes < ALARM_MARGIN:
            problems.append(f"alarm at {alarm['at']} in {minutes:.0f} min")
    try:
        with open(os.path.join(BENJI, "data", "timers.json")) as f:
            timers = json.load(f)
    except (OSError, ValueError):
        timers = []
    for timer in timers:
        minutes = (timer["ends"] - now) / 60
        if minutes < TIMER_MARGIN:
            problems.append(f"timer {timer.get('label') or ''!r} ends in {minutes:.0f} min")
    return problems


def tmux_panes():
    """{pane id: (session, window index, folder)} for every tmux pane, in order."""
    out = subprocess.run(["tmux", "list-panes", "-a", "-F",
                          "#{pane_id}\t#{session_name}\t#{window_index}\t#{pane_current_path}"],
                         capture_output=True, text=True).stdout
    panes = {}
    for line in out.splitlines():
        pane, session, window, path = line.split("\t", 3)
        panes[pane] = (session, int(window), path)
    return panes


def last_active(conversation_id):
    """When the conversation last had a message (epoch seconds), from the end of its transcript
    in PROJECTS, or None if it can't be found. A window reopened on it at boot writes only
    lines without a time, so a reopen doesn't count as activity."""
    if not conversation_id:
        return None
    try:
        folders = os.listdir(PROJECTS)
    except OSError:
        return None
    for folder in folders:
        try:
            with open(os.path.join(PROJECTS, folder, f"{conversation_id}.jsonl"), "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 2 * 1024 * 1024))
                lines = f.read().splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            try:
                row = json.loads(line)
                if row.get("type") in ("user", "assistant") and row.get("timestamp"):
                    return datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
            except (ValueError, AttributeError):
                continue
        return None
    return None


def left_out(states, now):
    """{id(state): why} for the windows not worth reopening on their own: a second window on a
    conversation already open in another (the first one found comes back, one in the owner's
    own tmux before others), and one whose conversation has had nothing for STALE_DAYS (it can
    still be reopened with `benji -r <id>`)."""
    seen, out = set(), {}
    own_first = sorted(states, key=lambda s: not (s.get("tmux") and not s.get("detached_tmux")))
    for state in own_first:
        conversation_id = state.get("session")
        if conversation_id and conversation_id in seen:
            out[id(state)] = f"another window has {conversation_id} open"
            continue
        if conversation_id:
            seen.add(conversation_id)
        active = last_active(conversation_id)
        if active is not None and now - active > STALE_DAYS * 86400:
            out[id(state)] = f"{conversation_id} untouched for {(now - active) / 86400:.0f} days"
    return out


def layout(states, now=None):
    """What REOPEN holds: [{"session": name, "windows": [{"cwd", "benji": None or session id}]}],
    with "socket": "benji" (or "jarvis", the old one) on the sessions of the benji tmux
    (benji_code/detach.py). Windows left_out() don't come back: in the owner's tmux a shell
    takes the place of one, unless that's all its session had."""
    benji_in = {}  # pane id -> the window's state
    in_benji_tmux = {}  # session name -> the window's state
    outside = []
    panes = tmux_panes()
    skip = left_out(states, time.time() if now is None else now)
    dropped = {}  # session of the owner's tmux -> its windows that held a left-out Benji window
    for state in states:
        if id(state) in skip and state.get("tmux") not in panes:
            continue
        if state.get("detached_tmux"):
            in_benji_tmux[state["detached_tmux"]] = state
        elif state.get("tmux") in panes:
            benji_in[state["tmux"]] = state
        else:
            outside.append(state)
    sessions = {}
    for pane, (session, window, path) in panes.items():
        state = benji_in.get(pane)
        if state and id(state) in skip:
            entry = {"cwd": state["cwd"], "benji": None}
        else:
            entry = {"cwd": state["cwd"] if state else path,
                     "benji": (state.get("session") or "") if state else None}
        windows = sessions.setdefault(session, {})
        if windows.setdefault(window, entry) is entry and state and id(state) in skip:  # split panes come back as one window
            dropped.setdefault(session, set()).add(window)
    # A session of the owner's tmux that only ever held left-out windows doesn't come back as
    # empty shells (the outside windows a restart reopened as window-1... would otherwise stay).
    emptied = {name for name, gone in dropped.items() if gone >= set(sessions[name])}
    out = [{"session": name, "windows": [w for _, w in sorted(windows.items())]}
           for name, windows in sessions.items() if name not in emptied]
    for n, state in enumerate(outside, 1):
        name = f"window-{n}"
        while name in sessions and name not in emptied:
            name += "x"
        out.append({"session": name, "windows": [{"cwd": state["cwd"], "benji": state.get("session") or ""}]})
    for name, state in sorted(in_benji_tmux.items()):
        out.append({"session": name, "socket": state.get("tmux_socket") or BENJI_SOCKET,
                    "windows": [{"cwd": state["cwd"], "benji": state.get("session") or ""}]})
    return out


def check(dry_run):
    now, up = time.time(), uptime_days()
    if up < MIN_UPTIME_DAYS:
        if not dry_run:
            log(f"not now: up {up:.1f} days, under {MIN_UPTIME_DAYS}")
            return NOT_NOW
        log(f"(up {up:.1f} days: the timer waits for {MIN_UPTIME_DAYS}; the rest as if it were time)")
    try:
        with open(HOLD) as f:
            until = float(f.read().strip())
    except (OSError, ValueError):
        until = 0
    if until > now:
        log(f"not now: held off until {datetime.fromtimestamp(until):%Y-%m-%d %H:%M} ({HOLD})")
        return NOT_NOW
    found = windows()
    problems = [p for p in (window_problem(pid, state, now) for pid, state in found) if p]
    problems += benji_problems() + alarm_problems(now)
    if problems:
        log("not now: " + "; ".join(problems))
        return NOT_NOW
    states = [state for _, state in found if state]
    plan = {"saved": now, "sessions": layout(states, now)}
    for why in left_out(states, now).values():
        log(f"not reopening a window: {why}")
    if dry_run:
        log("would restart now; reopening:\n" + json.dumps(plan["sessions"], indent=1))
        return 0
    os.makedirs(os.path.dirname(REOPEN), exist_ok=True)
    with open(REOPEN + ".tmp", "w") as f:
        json.dump(plan, f, indent=1)
    os.replace(REOPEN + ".tmp", REOPEN)
    log(f"restarting: {len(found)} Benji window(s) idle, {len(plan['sessions'])} tmux session(s) saved")
    return 0


# --- reopen ------------------------------------------------------------------------------------

def wait_for_network(limit=180):
    """The windows' Claude Code needs to reach the API as it starts."""
    deadline = time.time() + limit
    while time.time() < deadline:
        try:
            socket.getaddrinfo("api.anthropic.com", 443)
            return True
        except OSError:
            time.sleep(3)
    return False


def tmux(*args):
    return subprocess.run(["tmux", *args], capture_output=True, text=True)


def conversation(window):
    """The window's "benji" (a REOPEN written before the rename has "jarvis")."""
    return window["benji"] if "benji" in window else window.get("jarvis")


def command(window):
    if conversation(window) is None:
        return None
    resume = ["-r", conversation(window)] if conversation(window) else []
    return shlex.join([os.path.join(WRAPPER, "benji-code"), *resume])


def detach_module():
    """benji_code/detach.py, loaded from its file (it's standard library only; importing the
    package would pull in the whole window)."""
    spec = importlib.util.spec_from_file_location("benji_detach", os.path.join(WRAPPER, "benji_code", "detach.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def window_environment():
    """What a window opened at boot runs with: this service's environment is bare, so what
    benji-code had from a login over ssh is put back (claude in ~/.local/bin, truecolor)."""
    env = dict(os.environ)
    path = [p for p in env.get("PATH", "").split(":") if p]
    for p in ("/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin", os.path.join(HOME, ".local", "bin")):
        if p not in path:
            path.insert(0, p)
    env["PATH"] = ":".join(path)
    env.setdefault("HOME", HOME)
    env.setdefault("USER", os.environ.get("LOGNAME") or os.path.basename(HOME))
    env.setdefault("LOGNAME", env["USER"])
    env.setdefault("LANG", "en_US.UTF-8")
    env.setdefault("COLORTERM", "truecolor")
    env.setdefault("SSH_CONNECTION", "reopened 0 reopened 0")  # the window was over ssh to be detachable
    return env


def reopen_benji_tmux(entry):
    """A window of the benji tmux, back under its name on that socket."""
    detach = detach_module()
    scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect"] if shutil.which("systemd-run") else []
    env = window_environment()
    name = entry["session"]
    for window in entry["windows"][:1]:  # a session there is one window
        cwd = window["cwd"] if os.path.isdir(window["cwd"]) else HOME
        args = ["-r", conversation(window)] if conversation(window) else []
        detach.revive(name, cwd, args, env, scope)
        log(f"reopened {name} on the benji tmux: {cwd}" + (f" ({shlex.join(args)})" if args else ""))


def reopen_own_tmux(entry):
    name = entry["session"]
    if tmux("has-session", "-t", f"={name}").returncode == 0:
        log(f"tmux session {name} is already there")
        return
    for i, window in enumerate(entry["windows"]):
        cwd = window["cwd"] if os.path.isdir(window["cwd"]) else HOME
        if i == 0:
            # In a scope of its own, so the tmux server outlives this oneshot service.
            made = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--collect",
                                   "tmux", "new-session", "-d", "-P", "-F", "#{pane_id}",
                                   "-s", name, "-c", cwd], capture_output=True, text=True)
        else:
            made = tmux("new-window", "-P", "-F", "#{pane_id}", "-t", f"={name}:", "-c", cwd)
        pane = made.stdout.strip()
        if made.returncode or not pane:
            log(f"couldn't open a tmux window in {name}: {made.stderr.strip()}")
            continue
        run = command(window)
        if run:
            # Typed into the shell, as the owner would: closing the window leaves the shell.
            tmux("send-keys", "-t", pane, run, "Enter")
        log(f"reopened {name}: {cwd}" + (f" ({run})" if run else ""))


def reopen():
    for path in (REOPEN, OLD_REOPEN):
        try:
            with open(path) as f:
                plan = json.load(f)
            break
        except (OSError, ValueError):
            continue
    else:
        return 0
    os.replace(path, path + ".done")  # once only, even if this fails halfway
    if time.time() - plan.get("saved", 0) > REOPEN_MAX_AGE:
        log("saved windows are from a restart that didn't happen; leaving them")
        return 0
    if not wait_for_network():
        log("no network after 3 minutes; reopening the windows anyway")
    for entry in plan.get("sessions", []):
        try:
            if entry.get("socket") in (BENJI_SOCKET, OLD_SOCKET):
                reopen_benji_tmux(entry)
            else:
                reopen_own_tmux(entry)
        except Exception as err:  # one that won't open shouldn't stop the rest
            log(f"couldn't reopen {entry.get('session')}: {err}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=["check", "reopen"])
    parser.add_argument("--dry-run", action="store_true",
                        help="check: say what it would do (ignoring uptime), save nothing")
    args = parser.parse_args()
    for name in ("TMUX", "TMUX_PANE"):  # run from inside a window, plain tmux would mean that window's server
        os.environ.pop(name, None)
    return check(args.dry_run) if args.action == "check" else reopen()


if __name__ == "__main__":
    sys.exit(main())
