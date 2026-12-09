"""benji.memtrim: freed memory back to the system."""

import unittest
from unittest import mock

from benji import memtrim


class Trim(unittest.TestCase):
    def test_trim_never_raises(self):
        memtrim.trim()
        memtrim.trim(collect=False)
        with mock.patch.object(memtrim, "_libc", None):
            memtrim.trim()

    def test_no_gc_pass_when_asked(self):
        with mock.patch.object(memtrim.gc, "collect") as collect:
            memtrim.trim(collect=False)
            collect.assert_not_called()
            memtrim.trim()
            collect.assert_called_once()
