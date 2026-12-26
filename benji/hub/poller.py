"""Reading each State section on its own interval, in worker threads, and publishing it only
when it changed. One failing source never stops the others: its section keeps its last value
and the error is logged (once, then again at most every COMPLAIN_EVERY while it lasts)."""

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from benji.hub import bus

log = logging.getLogger("benji.hub")

COMPLAIN_EVERY = 600  # seconds between log lines about the same source still failing
_complained = {}  # source -> when it was last logged


def complain(source, error):
    """Log a source's failure, without filling the log while it keeps failing."""
    now = time.monotonic()
    first = source not in _complained
    if first or now - _complained[source] >= COMPLAIN_EVERY:
        _complained[source] = now
        if first:
            log.warning("%s failed: %s: %s", source, type(error).__name__, error,
                        exc_info=not isinstance(error, (OSError, RuntimeError, ValueError)))
        else:
            log.warning("%s still failing: %s: %s", source, type(error).__name__, error)


def recovered(source):
    if _complained.pop(source, None) is not None:
        log.info("%s works again", source)


class Kept:
    """A slow or flaky source inside a section: fn()'s last good value, read again once it's
    older than `every` seconds. A failure keeps the last value (default until one is read) and
    tries again after `retry` seconds. Used from one section's thread at a time."""

    def __init__(self, name, fn, every, default=None, retry=60):
        self.name, self.fn, self.every, self.retry = name, fn, every, retry
        self.value, self.at, self.ok = default, None, False

    def get(self, now=None):
        now = time.monotonic() if now is None else now
        if self.at is None or now - self.at >= self.every:
            try:
                self.value, self.ok = self.fn(), True
                self.at = now
                recovered(self.name)
            except Exception as e:  # noqa: BLE001: keep the last value
                complain(self.name, e)
                self.at = now - self.every + min(self.retry, self.every)
        return self.value

    def expire(self):
        self.at = None


class Section:
    """A section read by read() (blocking, in a thread) every `every` seconds."""

    def __init__(self, name, read, every, timeout=None):
        self.name, self.read, self.every = name, read, every
        self.timeout = timeout or max(20.0, every * 2)
        self.pending = None  # the read still running from an earlier round, if it hung

    async def once(self, executor):
        """One read; True if it was published as news."""
        loop = asyncio.get_running_loop()
        if self.pending is not None and not self.pending.done():
            return False  # the last one is still stuck: don't pile up threads
        future = self.pending = loop.run_in_executor(executor, self.read)
        done, _ = await asyncio.wait({future}, timeout=self.timeout)
        if not done:
            complain(f"section {self.name}", TimeoutError(f"no answer within {self.timeout:.0f} s"))
            return False
        self.pending = None
        try:
            data = future.result()
        except Exception as e:  # noqa: BLE001: the section keeps its last value
            complain(f"section {self.name}", e)
            return False
        recovered(f"section {self.name}")
        return bus.publish(self.name, data)

    async def run(self, executor):
        while True:
            started = time.monotonic()
            await self.once(executor)
            await asyncio.sleep(max(0.5, self.every - (time.monotonic() - started)))


def executor():
    # Its own threads, so a slow source never holds up aiohttp's (which uses the default pool).
    return ThreadPoolExecutor(max_workers=16, thread_name_prefix="hub")
