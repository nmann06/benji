"""The hub for Benji v2: a service on hyde that gives the Benji desktop app its live data
(~/benji-v2/API.md is the contract). `python -m benji.hub` runs it; deploy/benji-hub.service
keeps it running.

- server.py: the aiohttp app on port 8770 (127.0.0.1 and hyde's Tailscale address only), token
  auth, CORS, JSON errors, the SSE stream, approvals, tasks and the panel link.
- bus.py: the current State and the stream's subscribers; publish(name, data) pushes a section.
- poller.py: reads each section on its own interval and publishes it only when it changed.
- sections.py, tasks.py, devices.py: what each section is read from (Benji's own code and data).
- chat.py and plans.py are other parts' modules, mounted when they import.
"""
