"""hyde's end of the laptop link (the laptop's end: ~/benji-wrapper/benji_code/laptop_link.py).

The laptop keeps an ssh connection to hyde open, running

    python3 -I ~/benji/deploy/laptop_link.py listen --computer nates-laptop

which hands it, one JSON line each, what Benji (benji/laptop.py) asks to have opened there, and
writes what comes back. They meet in data/laptop-link/:

- links/<computer>-<pid>.json: a connected laptop, {"pid", "computer", "since", "updated",
  "from"}; rewritten every PING seconds, removed as the connection ends.
- queue/<id>.json: a request from Benji, {"id", "kind", ..., "link": the pid of the link it's
  for, "expires": time}. The link it's for takes it (renaming it first, so only one does) and
  sends it; past "expires" it's dropped, so a laptop waking up hours later doesn't open things
  asked for in the meantime.
- results/<id>.json: the laptop's answer, {"id", "ok", "error"}, which Benji waits for; for a
  "battery" request also "battery": {"percent", "plugged", "secs_left"} (each may be null); for
  an "app_update" request (reinstall the Benji app there) also "update": {"installed",
  "started", "was_running", "seconds", "waited"} (clean_update()).

Standard library only: it's run with the system Python over ssh, without Benji's venv.
"""

import argparse
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

DATA = Path(os.environ.get("BENJI_LAPTOP_LINK_DATA")  # another folder: for tests
            or Path(__file__).resolve().parent.parent / "data" / "laptop-link")
POLL = 0.3   # seconds between looks at the queue
PING = 10    # seconds between pings (the laptop gives up after 45 s without a line)


def dirs(data=DATA):
    paths = {name: data / name for name in ("links", "queue", "results")}
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return paths


def clean_battery(battery):
    """A laptop's battery reading with only what's expected in it, of the expected types."""
    def number(value, low, high):
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
            and low <= value <= high else None
    plugged = battery.get("plugged")
    return {"percent": number(battery.get("percent"), 0, 100),
            "plugged": plugged if isinstance(plugged, bool) else None,
            "secs_left": number(battery.get("secs_left"), 0, 7 * 24 * 3600)}


def clean_update(update):
    """A laptop's report on an app_update with only what's expected in it, of the expected types."""
    def flag(value):
        return value if isinstance(value, bool) else None

    def seconds(value):
        return round(float(value), 1) if isinstance(value, (int, float)) \
            and not isinstance(value, bool) and 0 <= value <= 24 * 3600 else None
    installed = update.get("installed")
    return {"installed": installed[:300] if isinstance(installed, str) else None,
            "started": flag(update.get("started")),
            "was_running": flag(update.get("was_running")),
            "seconds": seconds(update.get("seconds")),
            "waited": seconds(update.get("waited"))}


def write_json(path, data):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


class Listener:
    def __init__(self, computer, out=None, inp=None, data=DATA, now=time.time):
        self.computer = re.sub(r"[^A-Za-z0-9_.-]", "-", computer)[:60] or "laptop"
        self.out = out or sys.stdout
        self.inp = inp or sys.stdin
        self.paths = dirs(data)
        self.now = now
        self.pid = os.getpid()
        self.link = self.paths["links"] / f"{self.computer}-{self.pid}.json"
        self.since = now()
        self.closed = threading.Event()

    def send(self, message):
        """One line to the laptop; False once the connection has gone."""
        try:
            self.out.write(json.dumps(message) + "\n")
            self.out.flush()
            return True
        except (OSError, ValueError):
            self.closed.set()
            return False

    def register(self):
        client = (os.environ.get("SSH_CONNECTION") or "").split(" ")[0]
        write_json(self.link, {"pid": self.pid, "computer": self.computer, "since": self.since,
                               "updated": self.now(), "from": client})

    def read_replies(self):
        """The laptop's answers, into results/; the connection is over at end of input."""
        try:
            for line in self.inp:
                try:
                    reply = json.loads(line)
                except ValueError:
                    continue
                if isinstance(reply, dict) and re.fullmatch(r"[A-Za-z0-9-]{1,64}", str(reply.get("id"))):
                    result = {"id": reply["id"], "ok": bool(reply.get("ok")),
                              "error": str(reply.get("error") or "")[:500]}
                    if isinstance(reply.get("battery"), dict):
                        result["battery"] = clean_battery(reply["battery"])
                    if isinstance(reply.get("update"), dict):
                        result["update"] = clean_update(reply["update"])
                    write_json(self.paths["results"] / f"{reply['id']}.json", result)
        except (OSError, ValueError):
            pass
        self.closed.set()

    def take(self):
        """Hand over each request waiting for this link (or any link); drop expired ones."""
        for path in sorted(self.paths["queue"].glob("*.json")):
            try:
                request = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(request, dict):
                continue
            if request.get("link") not in (None, self.pid):
                continue
            claimed = path.with_name(f"{path.stem}.{self.pid}.sending")
            try:
                os.rename(path, claimed)
            except OSError:
                continue  # another link took it
            if (request.get("expires") or 0) < self.now():
                write_json(self.paths["results"] / f"{request.get('id')}.json",
                           {"id": request.get("id"), "ok": False,
                            "error": "the laptop wasn't connected in time"})
                claimed.unlink(missing_ok=True)
                continue
            message = {k: v for k, v in request.items() if k not in ("link", "expires")}
            if not self.send(message):
                os.rename(claimed, path)  # for the next link
                return
            claimed.unlink(missing_ok=True)

    def run(self):
        threading.Thread(target=self.read_replies, daemon=True).start()
        self.register()
        last_ping = 0.0
        try:
            while not self.closed.is_set():
                if self.now() - last_ping >= PING:
                    if not self.send({"kind": "ping"}):
                        break
                    self.register()
                    last_ping = self.now()
                self.take()
                self.closed.wait(POLL)
        finally:
            self.link.unlink(missing_ok=True)
        return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=["listen"])
    parser.add_argument("--computer", default="laptop")
    args = parser.parse_args(argv)
    os.umask(0o077)
    return Listener(args.computer).run()


if __name__ == "__main__":
    sys.exit(main())
