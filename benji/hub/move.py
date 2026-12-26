"""/move: carries a conversation over to another device (~/benji-v2/API.md, "Moving a conversation").

A conversation is one Claude Code session, kept by the device that runs it as
~/.claude/projects/<slug>/<session id>.jsonl, where slug is the folder it runs in with every
character that isn't a letter or digit made '-'. Moving it means: let the turn under way finish,
close its Claude Code, put that file on the other device under the slug of the folder it will run
in there, and start Claude Code there with `--resume <session id>`. The id stays the same, so
every device following it keeps following it.

Who holds a conversation decides where its file is and how it's fetched:

* "hub": the hub runs it here on hyde (chat.HydeRunner); the file is in hyde's ~/.claude/projects.
* "ssh": the hub runs it on another device over ssh (chat.SshRunner: quattro); the file is read
  and written over the same ssh, through its stdin and stdout.
* "app": the Benji app runs it on its own device and hyde has a copy (mirror.py). hyde may not be
  able to get into that device (the Windows laptop), so the app does its half itself: the hub
  hands it a `move_out` or `move_in` command down the mirror command stream, and the app uploads
  or downloads the file through the hub and says how far it has got (POST .../moves/<job>/stage).
* "synced": a Benji window on another computer ran it, and hyde has that window's synced copy.

Folders differ between devices (C:\\Users\\nqrma\\x, /home/nate/x): the folder is taken relative to
its home and found under the other device's home, or the conversation starts in that home. The
`cwd` of each record in the file is rewritten to match.

When nothing has to be copied or started (nothing said yet, or the other device already has the
same file), the hub just changes where the conversation runs, at once. Otherwise it's a job: its
stages go out as `event: move` on the conversation's stream, the conversation notes where it
started, and a move that took a while is also told to the owner through Benji (benji.tell). A
move that fails leaves the conversation where it was, with its session intact.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import shlex
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web

from benji.hub import chat as chat_module
from benji.hub.chat import ChatError

log = logging.getLogger("benji.hub")

HOME = Path.home()
HERE = chat_module.HERE

KNOWN = ("hyde", "quattro", "laptop", "mac-vm")  # every device on the device map, in order
ALIASES = {
    "nates-laptop": "laptop", "nate-s-laptop": "laptop", "my-laptop": "laptop", "windows": "laptop",
    "the-laptop": "laptop", "pc": "laptop",
    "mac": "mac-vm", "macvm": "mac-vm", "mac-os": "mac-vm", "macos": "mac-vm", "the-mac": "mac-vm",
    "vm": "mac-vm", "the-vm": "mac-vm", "macos-vm": "mac-vm",
    "surface": "quattro", "surface-pro": "quattro", "home": "hyde", "hub": "hyde",
}
NO_CHATS = {"mac-vm": "Chats can't run on the Mac VM: it has no Benji app or Claude Code set up for them."}

STAGES = ("wait", "save", "copy", "start", "ready")
TURN_WAIT = 600     # seconds a move waits for the reply under way to finish
APP_WAIT = 120      # seconds an app has for each part of its half before the move gives up
APP_GONE = 20       # seconds an app may be off the command stream before the move gives up
SSH_WAIT = 60       # seconds for one ssh step
TELL_AFTER = 20     # a move that took longer than this is also told through Benji
PART = 1 << 20      # hyde -> app: the file comes down whole; app -> hyde: parts the app sends
KEEP_JOBS = 50


class MoveFailed(Exception):
    """Why a move stopped, said to the owner as it is."""


def resolve(name):
    """The device a name means: hyde, quattro, laptop, mac-vm, Tailscale names and the obvious
    ways of saying them ("the laptop", "Nate's laptop", "mac"); None if it's none of them."""
    key = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower().replace("'", "")).strip("-")
    key = re.sub(r"^(the|my)-", "", key)
    if key in KNOWN:
        return key
    if key in ALIASES:
        return ALIASES[key]
    if key.startswith("the-") or key.startswith("my-"):
        return resolve(key.split("-", 1)[1])
    return ALIASES.get(f"the-{key}")


def device_list():
    return ", ".join(KNOWN[:-1]) + " or " + KNOWN[-1]


# Folders and files ------------------------------------------------------------------------------

_HOME = re.compile(r"^(?:/home/[^/]+|/Users/[^/]+|/root|[A-Za-z]:[\\/]+Users[\\/]+[^\\/]+)(?=$|[\\/])", re.I)


def relative(folder, homes=()):
    """The folder relative to its home, with '/' between parts: "benji/hub" for /home/nate/benji/hub
    or C:\\Users\\nqrma\\benji\\hub. "" if it's the home itself or isn't under one. `homes` are
    homes known to be on its device, tried first."""
    folder = folder or ""
    rest = next((folder[len(h):] for h in homes if h and (folder == h or folder.startswith(h.rstrip("/") + "/"))), None)
    if rest is None:
        m = _HOME.match(folder)
        if not m:
            return ""
        rest = folder[m.end():]
    parts = [p for p in re.split(r"[\\/]+", rest) if p]
    return "" if any(p in (".", "..") for p in parts) else "/".join(parts)


def slug(folder):
    """Claude Code's name for a folder's sessions directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", folder)


def rewrite_cwd(data, folder):
    """The session file with each record's cwd made `folder`. Records are rewritten in place
    (their other text is left byte for byte); a line that isn't JSON stays as it is."""
    if not data:
        return data
    new = json.dumps(folder, ensure_ascii=False)
    out = []
    for line in data.split(b"\n"):
        try:
            record = json.loads(line) if line.strip() else None
        except (ValueError, UnicodeDecodeError):
            record = None
        cwd = record.get("cwd") if isinstance(record, dict) else None
        if isinstance(cwd, str) and cwd != folder:
            text = line.decode("utf-8")
            old = '"cwd":' + json.dumps(cwd, ensure_ascii=False)
            if old in text:
                text = text.replace(old, '"cwd":' + new, 1)
            else:
                record["cwd"] = folder
                text = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            line = text.encode("utf-8")
        out.append(line)
    return b"\n".join(out)


def _sha(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


# Jobs -------------------------------------------------------------------------------------------

class Job:
    def __init__(self, cid, src, dst, src_kind, dst_kind, title):
        self.id = uuid.uuid4().hex
        self.cid, self.src, self.dst = cid, src, dst
        self.src_kind, self.dst_kind = src_kind, dst_kind
        self.title = title
        self.state = "running"        # then "done", "failed" or "cancelled"
        self.stage = "wait"
        self.error = None
        self.folder = None            # where it runs on dst, once known
        self.started, self.finished = time.time(), None
        self.changed = asyncio.Condition()
        self.data = None              # the session file, as fetched from src (None: there's none yet)
        self.src_folder = None
        self.parts = []               # an app's upload, part by part
        self.uploaded = asyncio.get_running_loop().create_future()   # src app: the file is all here
        self.ready = asyncio.get_running_loop().create_future()      # dst app: it's running there
        self.heard = time.monotonic()  # the last word from an app doing its half
        self.on_ready = None          # dst app: called with its folder when it says it's running

    def labels(self):
        src = self.src
        return {"wait": "Waiting for the reply to finish",
                "save": f"Fetching the session from {src}" if self.src_kind == "app" else f"Saving the session on {src}",
                "copy": f"Copying it to {self.dst}",
                "start": f"Starting Claude Code on {self.dst}",
                "ready": f"Running on {self.dst}"}

    def json(self):
        labels = self.labels()
        return {"id": self.id, "conversation": self.cid, "from": self.src, "to": self.dst, "state": self.state,
                "stage": self.stage, "label": labels[self.stage], "step": STAGES.index(self.stage) + 1,
                "steps": len(STAGES), "stages": [labels[s] for s in STAGES], "folder": self.folder,
                "started": round(self.started, 3), "finished": round(self.finished, 3) if self.finished else None,
                "error": self.error}

    @property
    def took(self):
        return (self.finished or time.time()) - self.started


class Mover:
    """The hub's moves. `ssh(host)` is the command a script for that device is run with (the
    script is its last argument); tests run it locally with a fake HOME."""

    def __init__(self, service, ssh=None, tell=None, turn_wait=TURN_WAIT, app_wait=APP_WAIT,
                 app_gone=APP_GONE, tell_after=TELL_AFTER, home=None):
        self.service = service
        self.ssh = ssh or (lambda host: ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", host])
        self.tell = tell or _tell
        self.turn_wait, self.app_wait, self.app_gone, self.tell_after = turn_wait, app_wait, app_gone, tell_after
        self.home = Path(home or HOME)
        self.jobs = {}      # job id -> Job
        self.latest = {}    # conversation id -> its latest Job
        self.tasks = set()

    # where things are

    def kind_of(self, conv):
        """Who holds it now: "app", "hub", "ssh" or "synced"."""
        s = self.service
        if conv.mirror is not None:
            return "app"
        if conv.device == HERE and HERE in s.runners:
            return "hub"
        if conv.device in s.runners:
            return "ssh"
        return "synced"

    def target_kind(self, dst):
        """How dst would take it: "hub", "ssh" or "app"; raises ChatError saying why it can't."""
        s = self.service
        if dst == HERE and HERE in s.runners:
            return "hub"
        runner = s.runners.get(dst)
        if runner is not None:
            why = runner.reachable() if hasattr(runner, "reachable") else None
            if why:
                raise ChatError(f"{why.rstrip('.')}, so it stays where it is.", 503)
            return "ssh"
        if s.mirrors.online(dst):
            return "app"
        if dst in NO_CHATS:
            raise ChatError(NO_CHATS[dst], 409)
        raise ChatError(f"The Benji app isn't open on {dst}, so {dst} can't take the conversation. "
                        f"Open it there and /move again.", 409)

    def homes(self, device):
        return [str(self.home)] if device == HERE else []

    def host(self, device):
        return getattr(self.service.runners.get(device), "host", device)

    def hyde_file(self, cid, folder=None):
        """Its session file in hyde's ~/.claude/projects, the folder's own first."""
        projects = self.service.projects
        if folder:
            path = projects / slug(folder) / f"{cid}.jsonl"
            if path.is_file():
                return path
        for found in sorted(projects.glob(f"*/{cid}.jsonl")):
            if found.is_file():
                return found
        return None

    # ssh

    async def run_ssh(self, device, script, data=None, timeout=SSH_WAIT):
        """(exit code, stdout) of a sh script on the device."""
        argv = [*self.ssh(self.host(device)), script]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as e:
            raise MoveFailed(f"Couldn't reach {device}: {e}") from None
        try:
            out, err = await asyncio.wait_for(proc.communicate(data), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise MoveFailed(f"{device} stopped answering partway (asleep, perhaps).") from None
        if proc.returncode == 255:
            raise MoveFailed(f"{device} isn't answering (asleep or off Tailscale).")
        if proc.returncode not in (0, 3):
            tail = err.decode(errors="replace").strip().splitlines()[-1:] or ["no reason given"]
            raise MoveFailed(f"Something went wrong on {device}: {tail[0]}")
        return proc.returncode, out

    async def ssh_folder(self, device, rel):
        """Where a home-relative folder is on the device: that folder if it's there, else its home."""
        script = (f'rel={shlex.quote(rel)}; if [ -n "$rel" ] && [ -d "$HOME/$rel" ]; then printf "%s" "$HOME/$rel"; '
                  f'else printf "%s" "$HOME"; fi')
        _, out = await self.run_ssh(device, script)
        folder = out.decode(errors="replace").strip()
        if not folder.startswith("/"):
            raise MoveFailed(f"{device} didn't say where its home folder is.")
        return folder

    def _ssh_find(self, cid, folder):
        name = shlex.quote(f"{cid}.jsonl")
        own = shlex.quote(slug(folder)) if folder else "''"
        return (f'p="$HOME/.claude/projects/"{own}/{name}; if [ ! -f "$p" ]; then '
                f'for q in "$HOME"/.claude/projects/*/{name}; do [ -f "$q" ] && p="$q" && break; done; fi; ')

    async def ssh_read(self, device, cid, folder):
        code, out = await self.run_ssh(device, self._ssh_find(cid, folder) + 'if [ -f "$p" ]; then cat "$p"; else exit 3; fi')
        return None if code == 3 else out

    async def ssh_sha(self, device, cid, folder):
        name = shlex.quote(f"{cid}.jsonl")
        script = (f'p="$HOME/.claude/projects/"{shlex.quote(slug(folder))}/{name}; '
                  f'if [ -f "$p" ]; then sha256sum "$p" | cut -c1-64; else exit 3; fi')
        try:
            code, out = await self.run_ssh(device, script, timeout=15)
        except MoveFailed:
            return None
        return out.decode().strip() if code == 0 else None

    async def ssh_write(self, device, cid, folder, data):
        """Puts the file where Claude Code on the device looks for it; other copies of the same
        session there are renamed *.jsonl.pre-move, so nothing resumes an old one."""
        name = f"{cid}.jsonl"
        d = f'"$HOME/.claude/projects/"{shlex.quote(slug(folder))}'
        script = (f'd={d}; mkdir -p "$d" && for o in "$HOME"/.claude/projects/*/{shlex.quote(name)}; do '
                  f'[ -f "$o" ] && [ "$o" != "$d/{name}" ] && mv -f "$o" "$o.pre-move"; done; '
                  f'cat > "$d/.{name}.tmp" && mv -f "$d/.{name}.tmp" "$d/{name}"')
        await self.run_ssh(device, script, data=data)

    # hyde's own files

    def hyde_write(self, cid, folder, data):
        directory = self.service.projects / slug(folder)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{cid}.jsonl"
        for other in self.service.projects.glob(f"*/{cid}.jsonl"):
            if other != path:
                os.replace(other, other.with_name(other.name + ".pre-move"))
        tmp = directory / f".{cid}.jsonl.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        return path

    def hyde_folder(self, rel):
        folder = self.home / rel if rel else self.home
        return str(folder if folder.is_dir() else self.home)

    # moving

    def current(self, cid):
        job = self.latest.get(cid)
        return job.json() if job is not None else None

    async def move(self, cid, name):
        """Starts moving a conversation: (status, body) for the answer to the request."""
        name = (name or "").strip()
        if not name:
            raise ChatError(f"Say where to move it: {device_list()}.", 400)
        s = self.service
        dst = resolve(name)
        if dst is None:  # a device that isn't on the map yet, with the Benji app open on it
            key = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
            dst = key if key and s.mirrors.online(key) else None
        if dst is None:
            raise ChatError(f"There's no device called “{name}”. Pick one of: {device_list()}.", 400)
        conv = s.get(cid)
        if getattr(conv, "moving", None):
            raise ChatError(f"It's already moving to {conv.moving}.", 409)
        if dst == conv.device:
            return 200, {"moved": False, "device": dst, "note": f"It's already on {dst}: nothing to move."}
        src_kind = self.kind_of(conv)
        if src_kind == "app" and not s.mirrors.online(conv.device):
            raise ChatError(f"It runs in the Benji app on {conv.device}, which isn't open, so its session can't be "
                            f"fetched. Open the app there and /move again.", 409)
        if src_kind == "hub":
            conv.elsewhere = s.live_sessions().get(cid)
            if conv.elsewhere is not None:
                raise ChatError("It's open in a Benji window or Claude Code on hyde. Close that one first, "
                                "then /move again.", 409)
        if src_kind == "synced" and not conv.path:
            raise ChatError(f"hyde has no copy of its session from {conv.device} to move.", 409)
        dst_kind = await asyncio.to_thread(self.target_kind, dst)
        if src_kind in ("hub", "ssh") and dst_kind in ("hub", "ssh") and conv.status == "idle":
            instant = await self._instant(conv, src_kind, dst, dst_kind)
            if instant is not None:
                return 200, instant
        job = Job(cid, conv.device, dst, src_kind, dst_kind, conv.title)
        self.jobs[job.id] = job
        self.latest[cid] = job
        for old in list(self.jobs)[:-KEEP_JOBS]:
            self.jobs.pop(old, None)
        conv.moving = dst
        self.announce(job)
        task = asyncio.ensure_future(self._run(job))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return 202, {"moved": False, "job": job.json()}

    async def _instant(self, conv, src_kind, dst, dst_kind):
        """Moves it at once if dst needs nothing copied; None if it does."""
        s = self.service
        rel = relative(conv.folder, self.homes(conv.device))
        try:
            folder = self.hyde_folder(rel) if dst_kind == "hub" else await self.ssh_folder(dst, rel)
            if src_kind == "hub":
                path = self.hyde_file(conv.id, conv.folder)
                src_sha = _sha(path.read_bytes()) if path else None
            else:
                src_sha = await self.ssh_sha(conv.device, conv.id, conv.folder)
                if src_sha is None and await self.ssh_read(conv.device, conv.id, conv.folder) is not None:
                    return None  # it's under another folder's name there: copy it properly
            if src_sha is None and conv.transcript and conv.transcript.messages:
                return None
            if src_sha is not None:
                if dst_kind == "hub":
                    there = self.hyde_file(conv.id, folder)
                    dst_sha = _sha(there.read_bytes()) if there and there.parent.name == slug(folder) else None
                else:
                    dst_sha = await self.ssh_sha(dst, conv.id, folder)
                if dst_sha != src_sha:
                    return None
        except (MoveFailed, OSError):
            return None
        if conv.busy or conv.approvals:
            return None
        await s._close(conv)
        src = conv.device
        path = self.hyde_file(conv.id, folder) if dst_kind == "hub" else None
        conv = self.become_hub(conv, dst, folder, path, started=src_sha is not None)
        self.note(conv, f"_Moved from {src} to {dst}. It carries on there, in {_short(folder)}._")
        return {"moved": True, "instant": True, "device": dst, "folder": folder, "conversation": conv.summary()}

    async def _run(self, job):
        s = self.service
        conv = s.conversations.get(job.cid)
        undo = []
        try:
            if job.src_kind == "app":
                await self._from_app(job, conv)
            else:
                await self._wait_turn(job, conv)
                self.stage(job, "save")
                await s._close(conv)
                job.src_folder = conv.folder
                if job.src_kind in ("hub", "synced"):
                    path = self.hyde_file(job.cid, conv.folder) if job.src_kind == "hub" else Path(conv.path)
                    job.data = path.read_bytes() if path and path.is_file() else None
                else:
                    job.data = await self.ssh_read(job.src, job.cid, conv.folder)
            self.stage(job, "copy")
            rel = relative(job.src_folder or "", self.homes(job.src))
            if job.dst_kind == "app":
                await self._to_app(job, conv, rel)
            else:
                if job.dst_kind == "hub":
                    folder = self.hyde_folder(rel)
                    before = self.hyde_file(job.cid, folder)
                    path = None
                    if job.data is not None:
                        path = self.hyde_write(job.cid, folder, rewrite_cwd(job.data, folder))
                        if before is None and job.src_kind != "hub":
                            undo.append(lambda p=path: p.unlink(missing_ok=True))
                else:
                    folder = await self.ssh_folder(job.dst, rel)
                    path = None
                    if job.data is not None:
                        await self.ssh_write(job.dst, job.cid, folder, rewrite_cwd(job.data, folder))
                job.folder = folder
                self.stage(job, "start")
                conv = s.conversations.get(job.cid)
                restore = self.snapshot(conv)
                conv = self.become_hub(conv, job.dst, folder, path, started=job.data is not None)
                undo.append(lambda r=restore: self.restore(r))
                try:
                    await s._open(conv)
                except Exception as e:  # noqa: BLE001: whatever stopped it is said as it is
                    raise MoveFailed(str(e) if isinstance(e, ChatError) else f"Claude Code didn't start on {job.dst}: {e}") from None
                self.note(conv, f"_Started on {job.dst} in {_short(folder)}, {_took(job.took)} after /move._")
            self.finish(job, "done")
        except asyncio.CancelledError:
            self.finish(job, "cancelled", "The move was stopped.")
            raise
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, (MoveFailed, ChatError)):
                log.exception("move %s", job.id)
            for fn in reversed(undo):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    log.exception("undoing move %s", job.id)
            why = str(e).rstrip(".")
            self.finish(job, "cancelled" if job.state == "cancelled" else "failed", f"{why}.")
            conv = s.conversations.get(job.cid)
            if conv is not None and conv.mirror is None:
                self.note(conv, f"_Couldn't move it to {job.dst}: {why}. It's still on {job.src}, as it was._")
        finally:
            conv = s.conversations.get(job.cid)
            if conv is not None:
                conv.moving = None
                s.push_status(conv)

    async def _wait_turn(self, job, conv):
        end = time.monotonic() + self.turn_wait
        while conv.busy or conv.approvals:
            if job.state == "cancelled":
                raise MoveFailed("The move was cancelled")
            if time.monotonic() > end:
                raise MoveFailed(f"The reply was still going after {self.turn_wait // 60} minutes, so I left it on {job.src}")
            await asyncio.sleep(0.25)

    async def _await_app(self, job, future, device, what):
        """Waits for an app's half; fails if it goes quiet or leaves the command stream."""
        gone = None
        while not future.done():
            if job.state == "cancelled":
                raise MoveFailed("The move was cancelled")
            if not self.service.mirrors.online(device):
                gone = gone or time.monotonic()
                if time.monotonic() - gone > self.app_gone:
                    raise MoveFailed(f"The Benji app on {device} went away partway ({what})")
            else:
                gone = None
            limit = self.turn_wait + self.app_wait if job.stage == "wait" else self.app_wait
            if time.monotonic() - job.heard > limit:
                raise MoveFailed(f"The Benji app on {device} stopped answering partway ({what})")
            try:
                await asyncio.wait_for(asyncio.shield(future), 0.5)
            except asyncio.TimeoutError:
                pass
        return future.result()

    async def _from_app(self, job, conv):
        """The app that runs it closes it and sends its file up (POST .../transcript)."""
        try:
            await self.service.mirrors.command(conv, "move_out", job=job.id, to=job.dst)
        except ChatError as e:
            raise MoveFailed(str(e)) from None
        job.heard = time.monotonic()
        await self._await_app(job, job.uploaded, job.src, "sending the session")

    async def _to_app(self, job, conv, rel):
        """The app on dst takes it: it downloads the file (GET .../transcript), writes it where its
        Claude Code looks, starts Claude Code, and says it's running (POST .../stage "ready")."""
        s = self.service
        chosen = s.settings.get(job.cid, {}) if conv.mirror is None else (conv.mirror.get("choices") or {})
        if conv.mirror is None:
            await s._close(conv)

        def ready(folder):
            job.folder = folder
            self.become_mirror(s.conversations.get(job.cid), job, folder)
        job.on_ready = ready
        target = SimpleNamespace(device=job.dst, id=job.cid)
        try:
            await s.mirrors.command(target, "move_in", job=job.id, title=conv.title, folder=job.src_folder or "",
                                    rel=rel, transcript=job.data is not None, model=chosen.get("model"),
                                    effort=chosen.get("effort"), created=int(conv.started or conv.updated or time.time()),
                                    **{"from": job.src})
        except ChatError as e:
            raise MoveFailed(str(e)) from None
        job.heard = time.monotonic()
        await self._await_app(job, job.ready, job.dst, "starting it")

    # what an app says while it does its half

    def report(self, job_id, body):
        job = self.jobs.get(job_id)
        if job is None:
            raise ChatError("There's no such move (hyde may have restarted since).", 404)
        if job.state != "running":
            return {"ok": False, "state": job.state, "error": job.error}
        job.heard = time.monotonic()
        error = str(body.get("error") or "").strip()
        stage = str(body.get("stage") or "")
        if error:
            waiting = job.uploaded if job.src_kind == "app" and not job.uploaded.done() else job.ready
            if not waiting.done():
                waiting.set_exception(MoveFailed(error))
            return {"ok": True, "state": "failed"}
        if stage == "ready":
            if job.dst_kind != "app":
                raise ChatError("That move isn't waiting for an app to start it.", 409)
            folder = str(body.get("folder") or "")
            if job.on_ready is not None and not job.ready.done():
                job.on_ready(folder)
                job.ready.set_result(folder)
            return {"ok": True, "state": "done"}
        if stage in ("wait", "save", "copy", "start") and STAGES.index(stage) >= STAGES.index(job.stage):
            self.stage(job, stage)
        return {"ok": True, "state": job.state}

    def upload(self, job_id, body):
        job = self.jobs.get(job_id)
        if job is None:
            raise ChatError("There's no such move (hyde may have restarted since).", 404)
        if job.state != "running" or job.uploaded.done():
            raise ChatError("That move isn't waiting for a session any more.", 409)
        job.heard = time.monotonic()
        part = int(body.get("part") or 0)
        if part != len(job.parts):
            raise ChatError(f"Send part {len(job.parts)} next.", 409)
        job.parts.append(str(body.get("text") or "").encode("utf-8"))
        if body.get("last"):
            job.src_folder = str(body.get("folder") or "")
            data = b"".join(job.parts)
            job.data = data if (data or body.get("exists")) else None
            job.parts = []
            job.uploaded.set_result(True)
        return {"ok": True, "next": len(job.parts)}

    def download(self, job_id):
        job = self.jobs.get(job_id)
        if job is None or job.state != "running":
            raise ChatError("That move isn't going on any more.", 404)
        job.heard = time.monotonic()
        return job.data or b""

    async def wait(self, job_id, seconds, stage=None):
        """The job, once it has finished, or moved on from `stage` if that's given, or after `seconds`."""
        job = self.jobs.get(job_id)
        if job is None:
            raise ChatError("There's no such move (hyde may have restarted since).", 404)
        try:
            seconds = max(0.0, min(float(seconds or 0), 30.0))
        except ValueError:
            seconds = 0.0
        end = time.monotonic() + seconds
        async with job.changed:
            while job.state == "running" and (stage is None or job.stage == stage) and time.monotonic() < end:
                try:
                    await asyncio.wait_for(job.changed.wait(), end - time.monotonic())
                except asyncio.TimeoutError:
                    break
        return job.json()

    def cancel(self, cid):
        job = self.latest.get(cid)
        if job is None or job.state != "running":
            raise ChatError("Nothing is moving.", 404)
        if job.stage != "wait":
            raise ChatError(f"It's too far along to stop now: {job.labels()[job.stage].lower()}.", 409)
        job.state = "cancelled"
        return job.json()

    # changing where it runs

    def snapshot(self, conv):
        s = self.service
        return {"conv": conv, "device": conv.device, "folder": conv.folder, "path": conv.path,
                "store": copy.deepcopy(s.store.get(conv.id)), "mirror": copy.deepcopy(conv.mirror),
                "subscribers": conv.subscribers}

    def restore(self, r):
        """Puts it back where it ran before the move."""
        s = self.service
        conv = r["conv"]
        if r["store"] is None:
            s.store.pop(conv.id, None)
        else:
            s.store[conv.id] = r["store"]
        s._save_store()
        now = s.conversations.get(conv.id)
        if now is not None and now is not conv:
            if now.session is not None:
                asyncio.ensure_future(s._close(now))
            conv.subscribers = now.subscribers
        conv.device, conv.folder, conv.path = r["device"], r["folder"], r["path"]
        s.conversations[conv.id] = conv
        if r["mirror"] is not None:
            s.mirrors.meta[conv.id] = conv.mirror = r["mirror"]
            s.mirrors._save(conv.id)
        s.listing = (0.0, [])
        s._send(conv, "reload", {"id": conv.id})

    def become_hub(self, conv, dst, folder, path, started):
        """The hub runs it on dst from now (its store entry says so); a copy of an app's chat
        becomes the hub's own."""
        s = self.service
        saved = dict(s.store.get(conv.id) or {"created": int(conv.started or conv.updated or time.time())})
        saved.update(device=dst, folder=folder, title=conv.title, moved=int(time.time()))
        if started:
            saved["started"] = True
        s.store[conv.id] = saved
        s._save_store()
        if conv.mirror is not None:
            new = chat_module.Conversation(conv.id, conv.title, dst, folder, None, time.time())
            new.transcript, new.subscribers = conv.transcript, conv.subscribers
            new.moving = getattr(conv, "moving", None)
            self._drop_copy(conv)
            s.conversations[conv.id] = conv = new
        conv.device, conv.folder = dst, folder
        if path is not None:
            conv.path = str(path)
            try:
                conv.offset = os.path.getsize(path)
            except OSError:
                pass
        if conv.transcript is not None:
            conv.transcript.cwd = folder
        conv.error = None
        s.listing = (0.0, [])
        s._send(conv, "reload", {"id": conv.id})
        s.push_status(conv)
        return conv

    def become_mirror(self, conv, job, folder):
        """The app on dst runs it from now: hyde keeps a copy, which the app's own copies replace."""
        s, m = self.service, self.service.mirrors
        t = conv.transcript
        meta = {"id": conv.id, "device": job.dst, "epoch": f"move-{job.id}", "v": 0, "title": conv.title,
                "folder": folder, "created": int(conv.started or conv.updated or time.time()), "started": int(time.time()),
                "updated": int(time.time()), "status": "idle", "model": t.model if t else None, "mode": None,
                "tokens": s.tokens_of(conv), "files": list(t.files) if t else [], "error": None, "approvals": [],
                "choices": conv.mirror.get("choices") if conv.mirror is not None else None}
        if conv.mirror is not None:
            self._drop_copy(conv)
        if s.store.pop(conv.id, None) is not None:
            s._save_store()
        m.meta[conv.id] = meta
        new = m._conversation(conv.id)
        if t is not None:
            m._put(new, t.snapshot())
            new.transcript.take_changed()
            new.transcript.v = max(new.transcript.v, t.v)
        new.subscribers = conv.subscribers
        if conv.tail_task:
            conv.tail_task.cancel()
        m._save(conv.id)
        s.listing = (0.0, [])
        s._send(new, "reload", {"id": conv.id})
        return new

    def _drop_copy(self, conv):
        s, m = self.service, self.service.mirrors
        m.meta.pop(conv.id, None)
        timer = m.saving.pop(conv.id, None)
        if timer:
            timer.cancel()
        (m.dir / f"{conv.id}.json").unlink(missing_ok=True)
        for aid in list(conv.approvals):
            s.approvals.pop(aid, None)
        if conv.approvals:
            conv.approvals = {}
            s._needs_you_changed()

    # telling

    def stage(self, job, stage):
        job.stage = stage
        self.announce(job)

    def finish(self, job, state, error=None):
        if job.state not in ("running", "cancelled"):
            return
        job.state, job.error, job.finished = state, error, time.time()
        if state == "done":
            job.stage = "ready"
        self.announce(job)
        if state == "done" and job.took > self.tell_after:
            text = f"“{job.title}” has started on {job.dst} ({_took(job.took)} after /move)."
            asyncio.ensure_future(asyncio.to_thread(self.tell, text))

    def announce(self, job):
        conv = self.service.conversations.get(job.cid)
        if conv is not None:
            self.service._send(conv, "move", job.json())

        async def wake():
            async with job.changed:
                job.changed.notify_all()
        asyncio.ensure_future(wake())

    def note(self, conv, text):
        conv.transcript.put(str(uuid.uuid4()), "assistant", text, time.time())
        self.service.flush(conv, now=True)
        self.service.push_status(conv)


def _short(folder):
    m = _HOME.match(folder or "")
    return "~" + folder[m.end():].replace("\\", "/") if m else folder


def _took(seconds):
    seconds = int(round(seconds))
    return f"{seconds} s" if seconds < 90 else f"{seconds // 60} min {seconds % 60} s"


def _tell(text):
    """Posts in #benji through the running Benji (the way local tasks do), quietly giving up."""
    try:
        from benji import tell
        tell.main([text])
    except Exception:  # noqa: BLE001: the app has already said it
        log.exception("telling the owner about a move")


# HTTP -------------------------------------------------------------------------------------------

MOVER_KEY = web.AppKey("benji_chat_move", Mover)


def routes(app, handler, service, mover=None):
    mover = mover or Mover(service)
    service.mover = mover
    app[MOVER_KEY] = mover

    async def start(request, chat):
        body = await chat_module._body(request)
        status, answer = await mover.move(request.match_info["id"], str(body.get("device") or ""))
        return web.json_response(answer, status=status)

    async def current(request, chat):
        return web.json_response({"job": mover.current(request.match_info["id"])})

    async def cancel(request, chat):
        return web.json_response({"job": mover.cancel(request.match_info["id"])})

    async def job(request, chat):
        return web.json_response(await mover.wait(request.match_info["job"], request.query.get("wait") or 0,
                                                  request.query.get("stage")))

    async def stage(request, chat):
        return web.json_response(mover.report(request.match_info["job"], await chat_module._body(request)))

    async def get_transcript(request, chat):
        return web.Response(body=mover.download(request.match_info["job"]), content_type="application/x-ndjson")

    async def put_transcript(request, chat):
        return web.json_response(mover.upload(request.match_info["job"], await chat_module._body(request)))

    app.router.add_post("/api/v2/chat/conversations/{id}/move", handler(start))
    app.router.add_get("/api/v2/chat/conversations/{id}/move", handler(current))
    app.router.add_delete("/api/v2/chat/conversations/{id}/move", handler(cancel))
    app.router.add_get("/api/v2/chat/moves/{job}", handler(job))
    app.router.add_post("/api/v2/chat/moves/{job}/stage", handler(stage))
    app.router.add_get("/api/v2/chat/moves/{job}/transcript", handler(get_transcript))
    app.router.add_post("/api/v2/chat/moves/{job}/transcript", handler(put_transcript))
    return mover
