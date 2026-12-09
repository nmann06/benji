"""Start Benji: the voice loop and/or the Discord bot, sharing the same tools.

Run: python -m benji.main   (Ctrl+C to stop). This is what the systemd service runs.
"""

import logging
import os
import threading

from benji import config

log = logging.getLogger("benji")


def _voice():
    from benji import voice
    try:
        voice.run()
    except Exception:
        log.exception("voice loop crashed")
    os._exit(1)  # take the whole process down so systemd restarts it


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    for noisy in ("httpx", "httpx2", "faster_whisper", "discord"):  # routine chatter
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("discord.client").setLevel(logging.ERROR)  # "PyNaCl not installed": voice chat, unused

    if not config.VOICE_ENABLED and not config.DISCORD_TOKEN:
        raise SystemExit("Nothing to run: voice is off and DISCORD_TOKEN is not set.")
    if not config.VOICE_ENABLED:
        from benji import tools
        tools.warm_up()  # the voice loop does this itself when it runs
    from benji import alerts
    alerts.start()  # e.g. "I'm finished in ...": spoken, or posted if voice is off
    from benji import alarms
    alarms.start()  # rings even with voice off; Discord can turn it off then
    from benji import eyesight
    eyesight.start()  # "Eyesight." every 20 minutes while eyesight mode is on
    from benji import prewarm
    prewarm.start()  # 90 minutes before each alarm, starts the Claude plan's usage window
    from benji.tools import timers
    timers.restore()  # timers that were running before a restart
    from benji import mcp_server
    mcp_server.start()  # Claude sessions on any device, through Tailscale Funnel
    from benji import memtrim
    memtrim.start_periodic()  # freed memory back to the system every half hour
    if config.VOICE_ENABLED:
        threading.Thread(target=_voice, name="voice", daemon=True).start()
    if config.DISCORD_TOKEN and not config.DISCORD_OWNER_ID:
        raise SystemExit("DISCORD_TOKEN is set but DISCORD_OWNER_ID isn't")
    if config.DISCORD_TOKEN:
        from benji import discord_bot, extras, proactive
        proactive.start()  # briefing, reminders and email alerts, once the bot is connected
        extras.start()  # private/'s background work, if it has any
        discord_bot.run()  # blocks
        os._exit(1)
    else:
        log.info("DISCORD_TOKEN not set, voice only")
        threading.Event().wait()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
