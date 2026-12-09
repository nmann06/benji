"""The onedrive_* tools on the synced folder, while the API isn't set up."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from benji import config
from benji.tools import onedrive


class Local(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "OneDrive"
        (self.root / "353" / "353 Lab 5").mkdir(parents=True)
        (self.root / "353" / "353 Lab 5" / "handout.md").write_text("Lab 5: the common-emitter amplifier")
        (self.root / "353" / "Test 2 Crib Sheet.md").write_text("crib")
        (self.root / ".hidden").write_text("x")
        for patch in (mock.patch.object(config, "ONEDRIVE_FOLDER", self.root),
                      mock.patch.object(config, "ONEDRIVE_CLIENT_ID", ""),
                      mock.patch.object(onedrive.notify, "record")):
            patch.start()
            self.addCleanup(patch.stop)

    def test_only_without_the_api(self):
        self.assertEqual(onedrive._local(), self.root)
        token = Path(self.root.parent / "token.json")
        token.write_text("{}")
        with mock.patch.object(config, "ONEDRIVE_CLIENT_ID", "abc"), \
                mock.patch.object(onedrive, "TOKEN_FILE", token):
            self.assertIsNone(onedrive._local())
        with mock.patch.object(config, "ONEDRIVE_FOLDER", self.root / "missing"):
            self.assertIsNone(onedrive._local())

    def test_list(self):
        self.assertEqual([e["name"] for e in onedrive.onedrive_list("")], ["353"])
        listed = onedrive.onedrive_list("/353/")
        self.assertEqual([(e["name"], e["type"]) for e in listed],
                         [("353 Lab 5", "folder"), ("Test 2 Crib Sheet.md", "file")])
        self.assertEqual(listed[0]["items"], 1)
        with self.assertRaises(ValueError):
            onedrive.onedrive_list("nope")

    def test_search_by_words_in_the_path(self):
        self.assertEqual([e["path"] for e in onedrive.onedrive_search("lab 5")],
                         ["353/353 Lab 5", "353/353 Lab 5/handout.md"])
        self.assertEqual([e["path"] for e in onedrive.onedrive_search("crib")], ["353/Test 2 Crib Sheet.md"])
        self.assertEqual(onedrive.onedrive_search("5 crib"), "Nothing in OneDrive matches '5 crib'.")  # not in "353"

    def test_read(self):
        self.assertIn("common-emitter", onedrive.onedrive_read("353/353 Lab 5/handout.md"))
        with self.assertRaises(ValueError):
            onedrive.onedrive_read("353/nothing.md")

    def test_never_outside_the_folder(self):
        (self.root.parent / "secret.txt").write_text("no")
        for call in (lambda: onedrive.onedrive_read("../secret.txt"),
                     lambda: onedrive.onedrive_list("../"),
                     lambda: onedrive.onedrive_save("../x.md", "no"),
                     lambda: onedrive.onedrive_create_folder("353/../../out")):
            with self.assertRaises(ValueError):
                call()
        self.assertFalse((self.root.parent / "x.md").exists())
        self.assertFalse((self.root.parent / "out").exists())

    def test_folders(self):
        self.assertEqual(onedrive.onedrive_create_folder("353/353 Lab 6/Data"), "Made 353/353 Lab 6/Data.")
        self.assertTrue((self.root / "353" / "353 Lab 6" / "Data").is_dir())
        self.assertEqual(onedrive.onedrive_create_folder("353"), "353 already exists.")

    def test_save_never_replaces(self):
        self.assertIn("Saved notes.md", onedrive.onedrive_save("353/notes.md", "one"))
        self.assertIn("Saved notes (2).md", onedrive.onedrive_save("353/notes.md", "two"))
        onedrive.onedrive_save("353/notes.md", "three")
        self.assertEqual([(self.root / "353" / n).read_text() for n in ("notes.md", "notes (2).md", "notes (3).md")],
                         ["one", "two", "three"])
        with self.assertRaises(ValueError):
            onedrive.onedrive_save("353/no such folder/x.md", "x")

    def test_save_a_word_document(self):
        onedrive.onedrive_save("353/353 Lab 5/Report.docx", "# Lab 5\nIt works.")
        self.assertEqual(onedrive.onedrive_read("353/353 Lab 5/Report.docx"), "Lab 5\nIt works.")


if __name__ == "__main__":
    unittest.main()
