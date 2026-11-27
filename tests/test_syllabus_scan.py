"""Syllabus scans at the start of a semester (jarvis.syllabus_scan.check): which courses get
scanned, and when. Nothing reaches OnQ, Claude, Trello or Discord.

    .venv/bin/python -m unittest tests.test_syllabus_scan
"""

import unittest
from datetime import datetime, timedelta
from unittest import mock

from jarvis import intake, syllabus_scan
from jarvis.tools import onq
from jarvis.tools.clock import TZ

NOW = datetime(2027, 1, 6, 9, 0, tzinfo=TZ)
ELEC = {"site": onq.ONQ, "id": 1, "code": "ELEC 374 W27", "name": "ELEC 374 Digital Systems"}
COMM = {"site": onq.ONQ, "id": 2, "code": "COMM 302 W27", "name": "COMM 302 Strategy"}


class Check(unittest.TestCase):
    def run_check(self, state, courses, now=NOW, scan=None):
        scanned = []

        def fake_scan(course, state, now):
            scanned.append(course["id"])
            if scan:
                scan(course)
        with mock.patch.object(onq, "courses", lambda: courses), \
                mock.patch.object(syllabus_scan, "scan", fake_scan), \
                mock.patch.object(syllabus_scan.notify, "post") as post:
            syllabus_scan.check(state, now)
        return scanned, post

    def test_courses_there_at_the_first_run_are_left_alone(self):
        state = {}
        scanned, _ = self.run_check(state, [ELEC])
        self.assertEqual(scanned, [])
        scanned, _ = self.run_check(state, [ELEC, COMM])  # a new term's course
        self.assertEqual(scanned, [2])
        scanned, _ = self.run_check(state, [ELEC, COMM])
        self.assertEqual(scanned, [])  # once only

    def test_no_syllabus_yet_tries_again_then_says_so_once(self):
        state = {"syllabus_scan": {"seeded": True, "courses": {}}}

        def missing(course):
            raise ValueError("No readable syllabus found")
        scanned, post = self.run_check(state, [COMM], scan=missing)
        self.assertEqual((scanned, post.called), ([2], False))
        scanned, post = self.run_check(state, [COMM], NOW + timedelta(days=3), missing)
        self.assertEqual((scanned, post.called), ([2], False))
        scanned, post = self.run_check(state, [COMM], NOW + timedelta(days=29), missing)
        self.assertIn("couldn't find a syllabus for COMM 302", post.call_args[0][0])
        scanned, post = self.run_check(state, [COMM], NOW + timedelta(days=30), missing)
        self.assertEqual(scanned, [])

    def test_a_failure_is_tried_again(self):
        state = {"syllabus_scan": {"seeded": True, "courses": {}}}

        def broken(course):
            raise RuntimeError("Claude stopped with max_tokens")
        with mock.patch.object(syllabus_scan.log, "exception"):
            self.run_check(state, [COMM], scan=broken)
        scanned, _ = self.run_check(state, [COMM])
        self.assertEqual(scanned, [2])


class Adding(unittest.TestCase):
    def test_a_syllabus_adds_more_than_intakes_limit(self):
        todos = [{"title": f"COMM 302 Case {n}", "due": "2027-02-01 23:59", "source": "COMM 302 syllabus"}
                 for n in range(12)]
        with mock.patch.object(intake.trello, "trello_add_card") as add, \
                mock.patch.object(intake.notify, "post") as post, \
                mock.patch.object(intake, "finish"), mock.patch.object(intake, "date"):
            intake.add({"todos": todos, "events": []}, {}, NOW, limit=syllabus_scan.MAX_ADDS,
                       heading="📚 From the COMM 302 syllabus:")
        self.assertEqual(add.call_count, 12)
        self.assertTrue(post.call_args[0][0].startswith("📚 From the COMM 302 syllabus:\n"))

    def test_course_code_matching(self):
        self.assertTrue(syllabus_scan._code_in("COMM 301", "COMM 301 001"))
        self.assertTrue(syllabus_scan._code_in("COMM 301", "COMM301 Quiz #2"))
        self.assertFalse(syllabus_scan._code_in("COMM 301", "COMM 3011"))


if __name__ == "__main__":
    unittest.main()
