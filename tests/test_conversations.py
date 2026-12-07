"""find_conversations and read_conversation: the Benji window's conversations, from hyde and the
copies other computers send it, read through the window's archive.py.

Usage: python -m unittest tests.test_conversations
"""

import json
import tempfile
import unittest
from pathlib import Path

from benji import tools
from benji.tools import conversations


def write(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def said(kind, text, cwd="/home/nate"):
    content = text if kind == "user" else [{"type": "text", "text": text}]
    return {"type": kind, "message": {"role": kind, "content": content}, "cwd": cwd}


@unittest.skipUnless(conversations.ARCHIVE.exists(), "the Benji window isn't in ~/benji-wrapper")
class Conversations(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="benji-conv-"))
        archive = conversations.archive()
        self.saved = archive.PROJECTS, archive.SYNCED, archive.computer
        archive.PROJECTS, archive.SYNCED = str(self.dir / "projects"), str(self.dir / "synced")
        archive.computer = lambda: "hyde"
        write(self.dir / "projects" / "-home-nate" / "aaaa1111-x.jsonl",
              said("user", "fix the alarm"), said("assistant", "The alarm now survives restarts."))
        write(self.dir / "synced" / "nates-laptop" / "bbbb2222-y.jsonl",
              said("user", "ELEC 343 lab 4 prelab", cwd="C:\\Users\\nate\\lab4"),
              said("assistant", "Section 3 asks for the Bode plot."))

    def tearDown(self):
        archive = conversations.archive()
        archive.PROJECTS, archive.SYNCED, archive.computer = self.saved

    def test_finds_both_computers(self):
        text, failed = tools.run("find_conversations", {"search": "", "days": 0})
        self.assertFalse(failed)
        self.assertIn("aaaa1111 · fix the alarm", text)
        self.assertIn("bbbb2222 · ELEC 343 lab 4 prelab", text)
        self.assertIn("nates-laptop", text)

    def test_search(self):
        text, _ = tools.run("find_conversations", {"search": "bode plot", "days": 0})
        self.assertEqual(text.count("\n"), 0)
        self.assertTrue(text.startswith("bbbb2222"))

    def test_read(self):
        text, failed = tools.run("read_conversation", {"id": "bbbb"})
        self.assertFalse(failed)
        self.assertIn("on nates-laptop", text)
        self.assertIn("Owner: ELEC 343 lab 4 prelab\n\nClaude: Section 3 asks for the Bode plot.", text)
        self.assertEqual(tools.run("read_conversation", {"id": "cccc"})[0], "No conversation cccc")


if __name__ == "__main__":
    unittest.main()
