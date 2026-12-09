"""benji.tools.onq._document_text: what OnQ files can be read as text."""

import unittest

from benji.tools import onq


class DocumentText(unittest.TestCase):
    def test_matlab_with_onqs_unknown_type(self):
        code = b"% Lab 3 setup\nKp = 2.5;\nsys = tf(1, [1 2 1]);\n"
        self.assertEqual(onq._document_text(code, "elec343_lab3_setup.m", "d2l/unknowntype"), code.decode())

    def test_other_source_and_unknown_text(self):
        self.assertIn("module top", onq._document_text(b"module top();\nendmodule\n", "Top.V", "d2l/unknowntype"))
        self.assertEqual(onq._document_text(b"plain words", "notes", "d2l/unknowntype"), "plain words")

    def test_image_says_to_save_it(self):
        with self.assertRaisesRegex(ValueError, "onq_get_file"):
            onq._document_text(b"\x89PNG\r\n\x1a\n\0\0", "pic_sec1_atoj.png", "image/png")

    def test_binary_is_still_refused(self):
        with self.assertRaisesRegex(ValueError, "can't read"):
            onq._document_text(b"\0\1\2\3binary", "model.slx", "d2l/unknowntype")
