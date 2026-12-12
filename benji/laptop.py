"""Opening things on the owner's Windows laptop, through the laptop link: the laptop keeps an ssh
connection to hyde open (benji_code/laptop_link.py in ~/benji-wrapper, started at login), and
deploy/laptop_link.py at this end hands it requests from data/laptop-link/ (see there).

    send({"kind": "url", "url": "https://..."})                      a web page
    send({"kind": "file", "path": ..., "onedrive": ..., "name": ...}) a file (file_request())
    send({"kind": "terminal", "command": ..., "title": ...})         a terminal: ssh to hyde
                                                                     running command
    send({"kind": "vnc"})                                            the Mac VM's screen
    send({"kind": "app", "name": "Spotify"})                         an app, by its name in
                                                                     the Start menu
    ask({"kind": "battery"})                                         its battery, read now
                                                                     (battery())

From a shell on hyde (a Claude Code window, say):

    ~/benji/.venv/bin/python -m benji.laptop app Spotify
    ~/benji/.venv/bin/python -m benji.laptop vnc          the Mac VM's screen, in TigerVNC
    ~/benji/.venv/bin/python -m benji.laptop url https://onq.queensu.ca
    ~/benji/.venv/bin/python -m benji.laptop file ~/OneDrive/353/Lab.docx
    ~/benji/.venv/bin/python -m benji.laptop battery
"""

import json
import os
import time
import uuid
from pathlib import Path

from benji import config

DATA = config.ROOT / "data" / "laptop-link"
ONEDRIVE = Path(os.getenv("ONEDRIVE_LOCAL", "~/OneDrive")).expanduser()
FRESH = 35      # seconds: a link not rewritten for longer than this has gone
EXPIRES = 60    # seconds a request waits for the laptop before it's dropped
WAIT = 12       # seconds to wait for the laptop to say it opened it


class NotConnected(Exception):
    pass


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def links(data=None):
    """The laptops connected now, newest connection first: [{"pid", "computer", "since",
    "updated", "from"}]."""
    folder = (data or DATA) / "links"
    found = []
    try:
        paths = list(folder.glob("*.json"))
    except OSError:
        return []
    for path in paths:
        try:
            link = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if (isinstance(link, dict) and _alive(int(link.get("pid") or 0))
                and time.time() - (link.get("updated") or 0) <= FRESH):
            found.append(link)
    return sorted(found, key=lambda l: -(l.get("since") or 0))


def ever_connected(data=None):
    """Whether a laptop has ever connected (the link has been set up)."""
    return ((data or DATA) / "links").is_dir()


def _cleanup(data):
    now = time.time()
    for folder, age in (("queue", EXPIRES * 2), ("results", 3600)):
        for path in (data / folder).glob("*"):
            try:
                if now - path.stat().st_mtime > age:
                    path.unlink()
            except OSError:
                pass


def send(request, wait=WAIT, data=None):
    """Ask the laptop to open something. (True, "") once it says it did; (False, why) if it
    said it couldn't; raises NotConnected if no laptop is connected. If it hasn't answered
    within `wait` seconds: (None, "")."""
    answer = ask(request, wait, data)
    if answer is None:
        return None, ""
    return bool(answer.get("ok")), answer.get("error") or ""


def battery(wait=WAIT, data=None):
    """The laptop's battery, read there now: {"percent", "plugged", "secs_left"} (any may be
    None). Raises NotConnected if no laptop is connected; None if it didn't answer in time;
    a string, the reason, if it couldn't read it (an old laptop_link.py there doesn't know
    the request: `benji --update` on the laptop)."""
    answer = ask({"kind": "battery"}, wait, data)
    if answer is None:
        return None
    if not answer.get("ok") or not isinstance(answer.get("battery"), dict):
        return answer.get("error") or "it sent no reading"
    return answer["battery"]


def ask(request, wait=WAIT, data=None):
    """Send the laptop a request: its whole answer ({"id", "ok", "error", ...}), or None if it
    hasn't answered within `wait` seconds. Raises NotConnected if no laptop is connected."""
    data = data or DATA
    connected = links(data)
    if not connected:
        raise NotConnected("set up" if ever_connected(data) else "never")
    for name in ("queue", "results"):
        (data / name).mkdir(parents=True, exist_ok=True, mode=0o700)
    _cleanup(data)
    request_id = uuid.uuid4().hex
    body = {**request, "id": request_id, "link": connected[0]["pid"],
            "expires": time.time() + EXPIRES}
    tmp = data / "queue" / f".{request_id}.tmp"
    tmp.write_text(json.dumps(body))
    os.replace(tmp, data / "queue" / f"{request_id}.json")
    result = data / "results" / f"{request_id}.json"
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            answer = json.loads(result.read_text())
        except (OSError, ValueError):
            time.sleep(0.2)
            continue
        result.unlink(missing_ok=True)
        return answer
    return None


def file_request(path):
    """The request for a file on hyde: its place in OneDrive too, if it's there, so the laptop
    opens its own synced copy rather than one copied over."""
    path = Path(path).expanduser().resolve()
    request = {"kind": "file", "path": str(path), "name": path.name}
    try:
        request["onedrive"] = path.relative_to(ONEDRIVE.resolve()).as_posix()
    except ValueError:
        pass
    return request


def main(argv=None):
    import argparse
    import sys
    parser = argparse.ArgumentParser(prog="python -m benji.laptop",
                                     description="Open something on the owner's laptop.")
    parser.add_argument("kind", choices=["app", "url", "file", "vnc", "battery"])
    parser.add_argument("target", nargs="*", help="the app's Start menu name, the link or the "
                        "file (none for vnc: the Mac VM's screen in TigerVNC)")
    args = parser.parse_args(argv)
    target = " ".join(args.target)
    if args.kind == "battery":
        try:
            print(battery())
        except NotConnected:
            print("The laptop isn't connected.")
            return 1
        return 0
    if args.kind != "vnc" and not target:
        parser.error(f"{args.kind} needs a target")
    if args.kind == "vnc":
        request = {"kind": "vnc"}
    elif args.kind == "file":
        request = file_request(target)
    else:
        request = {"kind": args.kind, ("name" if args.kind == "app" else "url"): target}
    try:
        ok, why = send(request)
    except NotConnected:
        print("the laptop isn't connected (asleep, off, off Tailscale, or the link isn't set up)")
        return 2
    if ok is None:
        print("sent; the laptop hasn't said it opened it yet")
        return 0
    print("opened on the laptop" if ok else f"the laptop couldn't open it: {why}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
