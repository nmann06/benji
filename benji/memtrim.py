"""Give memory freed by Python back to the system.

A Whisper model the Panel loads for a while (wake tuning, corrections) is freed when it's done
with, but glibc keeps the freed heap, so the process stayed at ~1.3 GB. malloc_trim returns it:
a small.en model's 370 MB came down to 125 MB (what's left is the libraries)."""

import ctypes
import gc
import logging

log = logging.getLogger(__name__)

try:
    _libc = ctypes.CDLL("libc.so.6")
except OSError:  # not glibc (Windows, macOS): nothing to do
    _libc = None


def trim():
    """Collect garbage and hand the free heap back to the system. Never raises."""
    gc.collect()
    if _libc is None:
        return
    try:
        _libc.malloc_trim(0)
    except (AttributeError, OSError) as e:
        log.debug("malloc_trim: %s", e)
