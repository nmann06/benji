"""Important-email alerts: a flagged email isn't flagged again once the seen list is full.

Usage: python -m unittest tests.test_email_seen
"""

import json
import unittest
from datetime import datetime
from unittest import mock

from benji import proactive


class EmailSeen(unittest.TestCase):
    def test_full_seen_list_keeps_mail_still_in_the_inbox(self):
        inbox = [{"id": "lab2", "account": "gmail", "from": "Reza <r@queensu.ca>",
                  "subject": "Re: 343 Lab 2 Extension", "date": "", "snippet": ""}]
        state = {"emails_seen": [f"old{i}" for i in range(500)], "email_accounts": ["gmail"]}
        posted = []
        judge = json.dumps({"important": [{"id": "lab2", "why": "deadline"}]})
        with mock.patch.object(proactive.gmail, "search_email", return_value={"emails": inbox}), \
                mock.patch.object(proactive.zoho, "enabled", return_value=False), \
                mock.patch.object(proactive, "_claude", return_value=judge), \
                mock.patch.object(proactive, "_contact_names", return_value=""), \
                mock.patch.object(proactive.notify, "post", posted.append):
            for _ in range(20):
                proactive.check_email(state, datetime.now(proactive.TZ))
        self.assertEqual(len(posted), 1)
        self.assertEqual(len(state["emails_seen"]), 500)
        self.assertEqual(state["emails_seen"][-1], "lab2")
        self.assertNotIn("old0", state["emails_seen"])  # the oldest went


if __name__ == "__main__":
    unittest.main()
