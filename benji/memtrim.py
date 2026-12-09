"""Give memory freed by Python back to the system.

A Whisper model the Panel loads for a while (wake tuning, corrections) is freed when it's done
with, but glibc keeps the freed heap, so the process stayed at ~1.3 GB. malloc_trim returns it:
a small.en model's 370 MB came down to 125 MB (what's left is the libraries)."""

import ctypes
import gc
import logging
import threading
import time

log = logging.getLogger(__name__)

try:
    _libc = ctypes.CDLL("libc.so.6")
except OSError:  # not glibc (Windows, macOS): nothing to do
    _libc = None


TRIM_EVERY = 1800  # seconds between start_periodic's trims


def trim(collect=True):
    """Collect garbage (unless not collect) and hand the free heap back to the system. Never
    raises. malloc_trim runs with the GIL released, so other threads carry on meanwhile."""
    if collect:
        gc.collect()
    if _libc is None:
        return
    try:
        _libc.malloc_trim(0)
    except (AttributeError, OSError) as e:
        log.debug("malloc_trim: %s", e)


def start_periodic(every=TRIM_EVERY):
    """Trim every so often in a thread of its own: Benji's own process crept from 1.8 GB to
    2.3 GB over days, mostly freed heap. No gc pass, which would stop every thread (the voice
    loop's audio included) while it walks a big heap."""
    def loop():
        while True:
            time.sleep(every)
            trim(collect=False)
    threading.Thread(target=loop, name="memtrim", daemon=True).start()
