"""Starts the owner's Claude plan usage window before each alarm.

The plan's 5-hour window starts with the first message sent in it, so CLAUDE_PREWARM_MINUTES
(90) before every alarm Jarvis sends one tiny prompt through the official Claude Code CLI; the
window then runs out about 3.5 hours after the owner is up. It follows data/alarms.json: a
moved or cancelled alarm moves or drops its send. Quietly: nothing is said, only logged.

- It must bill the plan, never the API: the child gets Jarvis's environment without
  ANTHROPIC_API_KEY or any other ANTHROPIC_*/CLAUDE* variable (provider switches, a session's
  own token), so Claude Code uses its own login.
- Once per alarm time, remembered in data/prewarm.json, so a restart doesn't repeat it. One that
  came due while Jarvis was off is still sent for GRACE_MINUTES afterwards (never after the
  alarm itself). An alarm set after its send time had passed gets none, and neither does a
  snooze, which isn't a new alarm.
- It runs in its own thread: a slow or failing send never holds up the alarm scheduler.

Try it: python -m jarvis.prewarm            what's due, and why
        python -m jarvis.prewarm --send     sends one for real (uses a little of the plan)
"""

import json
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta

from jarvis import alarms, config
from jarvis.tools.clock import TZ

log = logging.getLogger(__name__)

STATE = config.ROOT / "data" / "prewarm.json"  # {"sent": {alarm time: when it was sent}}
CLAUDE = os.path.expanduser("~/.local/bin/claude")
PROMPT = "Reply with the single word: ok"
TIMEOUT = 90  # seconds a send may take
GRACE_MINUTES = 30  # a send that came due while Jarvis was off still goes this long after
RETRY_AFTER = [20, 60, 120, 300]  # seconds to wait after each failed try (no network at boot)
POLL = 15  # seconds between looks at the alarms
KEEP = timedelta(days=3)  # how long a send is remembered
_lock = threading.Lock()


def enabled():
    return config.CLAUDE_PREWARM and config.CLAUDE_PREWARM_MINUTES > 0


def child_env(environ):
    """environ for the Claude Code child: no API key and no other auth or provider setting, so it
    uses its own login (the owner's plan). JARVIS_PROJECT keeps the Claude Code alert hook quiet."""
    env = {k: v for k, v in environ.items()
           if not k.startswith(("ANTHROPIC", "CLAUDE", "JARVIS_"))}
    env["JARVIS_PROJECT"] = "1"
    return env


def command(claude=None):
    """The cheapest request there is: the smallest model, no tools, MCP servers, hooks, skills
    or CLAUDE.md, nothing saved."""
    return [claude or shutil.which("claude") or CLAUDE, "-p", PROMPT, "--model", "haiku",
            "--effort", "low", "--tools", "", "--strict-mcp-config", "--mcp-config",
            '{"mcpServers":{}}', "--safe-mode", "--disable-slash-commands",
            "--no-session-persistence", "--output-format", "json"]


def send(claude=None, environ=None):
    """Send the prompt once. Returns "" if it went, else why it didn't."""
    folder = tempfile.mkdtemp(prefix="jarvis-prewarm-")  # empty: nothing for Claude Code to read
    try:
        proc = subprocess.Popen(command(claude), cwd=folder, text=True, start_new_session=True,
                                env=child_env(os.environ if environ is None else environ),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        try:
            out, err = proc.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            return f"no answer in {TIMEOUT} s"
        if proc.returncode:
            return f"exit {proc.returncode}: {(err or out).strip()[-300:]}"
        try:
            result = json.loads(out)
        except ValueError:
            return f"unreadable answer: {out.strip()[-300:]}"
        if result.get("is_error"):
            return f"error: {str(result.get('result'))[:300]}"
        log.info("prewarm: sent, answer %r, %.1f s", str(result.get("result", ""))[:20],
                 result.get("duration_ms", 0) / 1000)
        return ""
    except OSError as e:
        return str(e)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# --- What's due ---------------------------------------------------------------------------

def _load():
    try:
        return json.loads(STATE.read_text()).get("sent", {})
    except (OSError, ValueError, AttributeError):
        return {}


def _remember(alarm_at, now):
    with _lock:
        sent = _load()
        sent[alarm_at.isoformat(timespec="seconds")] = now.isoformat(timespec="seconds")
        sent = {k: v for k, v in sent.items() if datetime.fromisoformat(k) > now - KEEP}
        STATE.parent.mkdir(exist_ok=True)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"sent": sent}, indent=1))
        tmp.replace(STATE)


def due(alarm_list, sent, now, minutes=None, grace=None):
    """[(alarm, send time)] of the alarms whose send is due at now and hasn't gone."""
    minutes = config.CLAUDE_PREWARM_MINUTES if minutes is None else minutes
    grace = timedelta(minutes=GRACE_MINUTES if grace is None else grace)
    out = []
    for a in alarm_list:
        at, key = a["at"], a["at"].isoformat(timespec="seconds")
        when = at - timedelta(minutes=minutes)
        if a.get("set_for") or key in sent:
            continue  # a snooze; or already sent for this alarm time
        made = a.get("made")
        if made and datetime.fromisoformat(made) > when:
            continue  # it was set after its send time had passed
        if when <= now < min(at, when + grace):
            out.append((a, when))
    return out


def _still_set(alarm):
    return any(a["at"] == alarm["at"] for a in alarms.alarms())


def _attempt(alarm):
    """Send for alarm, retrying; gives up when the alarm is gone, has come due itself or the
    tries are used up."""
    for n, wait in enumerate(RETRY_AFTER + [None], 1):
        if not _still_set(alarm) or datetime.now(TZ) >= alarm["at"]:
            log.info("prewarm for the %s alarm: dropped (alarm changed or gone)", alarm["at"])
            return False
        why = send()
        if not why:
            _remember(alarm["at"], datetime.now(TZ))
            return True
        log.warning("prewarm for the %s alarm: try %d failed (%s)", alarm["at"], n, why)
        if wait is None:
            break
        time.sleep(wait)
    log.error("prewarm for the %s alarm: gave up", alarm["at"])
    _remember(alarm["at"], datetime.now(TZ))  # not retried every 15 s; the next alarm gets its own
    return False


def _loop():
    while True:
        try:
            if enabled():
                now = datetime.now(TZ)
                for alarm, when in due(alarms.alarms(), _load(), now):
                    log.info("prewarm: starting the usage window for the %s alarm (due %s)",
                             alarm["at"], when)
                    _attempt(alarm)
        except Exception:
            log.exception("prewarm: failed")
        time.sleep(POLL)


def start():
    if not enabled():
        log.info("prewarm: off")
        return
    threading.Thread(target=_loop, name="prewarm", daemon=True).start()
    log.info("prewarm: %d minutes before each alarm", config.CLAUDE_PREWARM_MINUTES)


if __name__ == "__main__":
    import sys
    if sys.argv[1:2] == ["--send"]:
        print(send() or "sent")
    else:
        now = datetime.now(TZ)
        sent = _load()
        for a in alarms.alarms():
            when = a["at"] - timedelta(minutes=config.CLAUDE_PREWARM_MINUTES)
            print(a["at"], "send at", when, "sent" if a["at"].isoformat(timespec="seconds") in sent
                  else "due now" if (a, when) in due([a], sent, now) else "not due")
