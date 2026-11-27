#!/usr/bin/env python3
"""Ask the running Benji something from a terminal; the reply is printed. -a also speaks it.

    benji what quizzes do I have next week
    benji "what's on tomorrow?" -a
    echo "what's the weather" | benji -        (the question on stdin, as the Windows laptop sends it)

Talks to Benji's local socket (benji/alerts.py), so it uses the service's tools and
remembers the last few questions. Only the standard library, so it starts quickly.
"""

import json
import os
import socket
import sys

RUNTIME = os.getenv("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
# Benji's socket; jarvis.sock, its old name, until Benji runs under the new one.
SOCKET = os.getenv("ALERT_SOCKET") or next(
    (p for p in (os.path.join(RUNTIME, n) for n in ("benji.sock", "jarvis.sock")) if os.path.exists(p)),
    os.path.join(RUNTIME, "benji.sock"))
TIMEOUT = 180  # seconds: a question that reads syllabi or email can take a while


def main(args):
    aloud = "-a" in args
    words = [a for a in args if a != "-a"]
    question = sys.stdin.read() if words == ["-"] else " ".join(words)
    if not question.strip():
        sys.exit("usage: benji your question [-a]   (-a: Benji says the reply out loud too)")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(TIMEOUT)
            s.connect(SOCKET)
            s.sendall((json.dumps({"ask": question.strip(), "aloud": aloud}) + "\n").encode())
            line = s.makefile(encoding="utf-8").readline()
    except (FileNotFoundError, ConnectionRefusedError):
        sys.exit("Benji isn't running (systemctl --user status benji).")
    except socket.timeout:
        sys.exit("Benji took too long to answer.")
    if not line:
        sys.exit("Benji closed the connection without answering (see journalctl --user -u benji).")
    print(json.loads(line)["reply"])


if __name__ == "__main__":
    main(sys.argv[1:])
