"""offer_local_task's "this conversation": only the exchanges just before the request."""

import unittest
from datetime import datetime

from benji.tools import local_tasks


def rec(when, heard, channel="voice"):
    return {"time": when, "channel": channel, "heard": heard, "reply": "ok"}


class RecentConversation(unittest.TestCase):
    def test_stops_at_the_first_long_gap(self):
        # 2026-12-12: asked to send "this conversation" (about the battery), Claude put in
        # mishearings from the day before as well.
        records = [rec("2026-12-11T09:28:05", "C'est un peu de levain"),
                   rec("2026-12-12T13:19:23", "Open it again"),
                   rec("2026-12-12T14:39:19", "What's the current battery life at?"),
                   rec("2026-12-12T14:39:30", "Discord message", channel="discord"),
                   rec("2026-12-12T14:39:32", "What's Hyde's battery at?"),
                   rec("2026-12-12T14:40:17", "You're useless")]
        now = datetime(2026, 12, 12, 14, 40, 28).timestamp()
        heard = [h for _, h, _ in local_tasks.recent_conversation("voice", now, records)]
        self.assertEqual(heard, ["What's the current battery life at?",
                                 "What's Hyde's battery at?", "You're useless"])

    def test_nothing_recent(self):
        records = [rec("2026-12-11T09:28:05", "hello")]
        now = datetime(2026, 12, 12, 14, 40).timestamp()
        self.assertEqual(local_tasks.recent_conversation("voice", now, records), [])


if __name__ == "__main__":
    unittest.main()
