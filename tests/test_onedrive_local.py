"""The onedrive_* tools on the synced folder, while the API isn't set up."""

import os
import tempfile
import time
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
                      mock.patch.object(onedrive.notify, "record"),
                      mock.patch.object(onedrive, "TITLES_FILE", Path(tmp.name) / "titles.json"),
                      mock.patch.object(onedrive, "_titles", None)):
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
        self.assertEqual([e["path"] for e in onedrive.onedrive_search("lab 5")],  # titled Lab 5
                         ["353/353 Lab 5/handout.md", "353/353 Lab 5"])
        self.assertEqual([e["path"] for e in onedrive.onedrive_search("353 lab")],
                         ["353/353 Lab 5", "353/353 Lab 5/handout.md"])  # its own name first
        self.assertEqual([e["path"] for e in onedrive.onedrive_search("crib")], ["353/Test 2 Crib Sheet.md"])
        closest = onedrive.onedrive_search("5 crib")  # 5 isn't in "353": only half of it matches
        self.assertIn("Nothing matches every word", closest["note"])
        self.assertEqual(closest["closest"][0]["path"], "353/Test 2 Crib Sheet.md")
        self.assertEqual(onedrive.onedrive_search("zebra"), "Nothing in OneDrive matches 'zebra'.")

    def test_search_finds_a_report_by_its_title_and_misheard_words(self):
        import docx
        lab = self.root / "353" / "PCB LAB"
        lab.mkdir()
        for name, title, age in (("PCB_LAB.docx", "ELEC 353 Lab 6 draft", 2000),
                                 ("PCB_24xw19_FinalReport.docx", "ELEC 353 Lab 6: Final Report", 0),
                                 ("Lab16_Other.docx", "ELEC 353 Lab 16", 0)):
            document = docx.Document()
            document.add_paragraph(title)
            document.save(lab / name)
            os.utime(lab / name, (time.time() - age, time.time() - age))
        (lab / "PCB_24xw19_FinalReport.pdf").write_bytes(b"%PDF-1.4")  # its PDF copy
        self.assertEqual(onedrive.onedrive_search("353 lab 6 report")[0]["path"],
                         "353/PCB LAB/PCB_24xw19_FinalReport.docx")
        for query in ("353 lab 6", "open my 353LAP6"):
            found = [e["path"] for e in onedrive.onedrive_search(query)]
            self.assertEqual(found[:2], ["353/PCB LAB/PCB_24xw19_FinalReport.docx",
                                         "353/PCB LAB/PCB_LAB.docx"], query)  # newest first
            self.assertNotIn("353/PCB LAB/Lab16_Other.docx", found)  # 6 is not 16
        self.assertEqual([e["path"] for e in onedrive.onedrive_search("final report")],
                         ["353/PCB LAB/PCB_24xw19_FinalReport.docx",
                          "353/PCB LAB/PCB_24xw19_FinalReport.pdf"])  # Word file before its PDF
        self.assertEqual(onedrive.onedrive_search("353 lab 6")[0]["title"], "ELEC 353 Lab 6: Final Report")
        self.assertIn("PCB_LAB.docx", self.root.parent.joinpath("titles.json").read_text())  # kept

    def test_search_by_kind_of_file(self):
        folder = self.root / "353" / "353 Lab 5"
        for name in ("Lab5_Feedback.asc", "Lab5_Feedback.raw", "Lab5_Feedback.log"):
            (folder / name).write_text("x")
        self.assertEqual([e["path"] for e in onedrive.onedrive_search("lab 5 simulation")][:2],
                         ["353/353 Lab 5/Lab5_Feedback.asc", "353/353 Lab 5/Lab5_Feedback.raw"])
        self.assertEqual(onedrive.onedrive_search("353 lab 5 ltspice")[0]["path"],
                         "353/353 Lab 5/Lab5_Feedback.asc")

    def test_close_words(self):
        self.assertEqual(onedrive._tokens("353LAP6 Lab5_Feedback FinalReport"),
                         ["353", "lap", "6", "lab", "5", "feedback", "final", "report"])
        self.assertEqual(onedrive._close("lap", "lab"), 0.7)
        self.assertEqual(onedrive._close("sim", "simulation"), 0.8)
        self.assertEqual(onedrive._close("6", "16"), 0.0)
        self.assertEqual(onedrive._close("lab", "tab"), 0.0)  # the first letter has to agree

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
