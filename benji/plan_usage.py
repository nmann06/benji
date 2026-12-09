"""How much of the owner's Claude plan is used: the 5-hour and weekly percentages and when each
window resets, as Claude Code itself reports them (what /usage shows).

It asks the way the Benji window does (benji-wrapper's fetch_usage): a `claude -p` started
with stream-json input, sent the "initialize" and "get_usage" control requests, then closed.
No prompt is sent, so it uses nothing of the plan, and it takes about half a second. Like
benji.prewarm, the child gets no API key or other Claude setting, so it reads the plan's
usage (the owner's login), never the API's. --strict-mcp-config and --no-session-persistence:
no MCP servers started, and no conversation left behind.

    python -m benji.plan_usage          prints what it reads
    python -m benji.plan_usage --json   the same as JSON, resets as epoch seconds (the panel's sampler)
"""

import json
import os
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime

from benji import prewarm

TIMEOUT = 60  # seconds to wait for an answer


def _when(text):
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def parse(response):
    """get_usage's response -> {"five_hour", "weekly"}: each {"percent", "resets"} (an aware
    datetime, or None), or None if it didn't say. Prefers the precise figures."""
    limits = response.get("rate_limits") or {}
    listed = {l.get("kind"): l for l in limits.get("limits") or [] if isinstance(l, dict)}
    out = {}
    for name, key, kind in (("five_hour", "five_hour", "session"), ("weekly", "seven_day", "weekly_all")):
        window, item = limits.get(key) or {}, listed.get(kind) or {}
        percent = next((v for v in (window.get("utilization_precise"), window.get("utilization"),
                                    item.get("percent_precise"), item.get("percent"))
                        if isinstance(v, (int, float))), None)
        resets = _when(window.get("resets_at") or item.get("resets_at"))
        out[name] = None if percent is None else {"percent": float(percent), "resets": resets}
    return out


def _claude():
    return shutil.which("claude") or prewarm.CLAUDE


def read(timeout=TIMEOUT):
    """The plan's usage now (see parse()); raises RuntimeError if Claude Code doesn't say."""
    argv = [_claude(), "-p", "--input-format", "stream-json", "--output-format", "stream-json",
            "--verbose", "--strict-mcp-config", "--no-session-persistence"]
    proc = subprocess.Popen(argv, cwd=tempfile.gettempdir(), env=prewarm.child_env(os.environ),
                            text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        def ask(request_id, subtype):
            proc.stdin.write(json.dumps({"type": "control_request", "request_id": request_id,
                                         "request": {"subtype": subtype}}) + "\n")
            proc.stdin.flush()
            for line in proc.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                response = msg.get("response") or {}
                if msg.get("type") == "control_response" and response.get("request_id") == request_id:
                    if response.get("subtype") == "error":
                        raise RuntimeError(f"Claude Code said no to {subtype}: {response.get('error')}")
                    return response.get("response") or {}
            raise RuntimeError(f"Claude Code didn't answer {subtype}")

        ask("benji-init", "initialize")
        usage = parse(ask("benji-usage", "get_usage"))
    except OSError as e:
        raise RuntimeError(f"couldn't talk to Claude Code: {e}") from None
    finally:
        timer.cancel()
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if usage["weekly"] is None:
        raise RuntimeError("Claude Code didn't say how much of the week is used")
    return usage


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--json"]:
        try:
            found = read()
        except RuntimeError as e:
            sys.exit(str(e))
        print(json.dumps({name: window and {"percent": window["percent"],
                                            "resets": window["resets"] and window["resets"].timestamp()}
                          for name, window in found.items()}))
        sys.exit()
    for name, window in read().items():
        print(f"{name}: " + (f"{window['percent']:g}%, resets {window['resets']:%a %b %d %H:%M %Z}"
                             if window and window["resets"] else str(window)))
