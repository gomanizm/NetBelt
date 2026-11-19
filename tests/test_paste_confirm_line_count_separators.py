"""貼り付けの確認ダイアログの「次の N 行」が、機器へ送る行の数と合うことを検証する。

送る側（send_text）は CR / LF だけを行の区切りとして CR に変える。以前は
行数を str.splitlines() で数えていたので、FF・NEL・U+2028 なども区切りに
数え、実際に送る行より多い N を出していた。
"""
import os
import sys
import unittest

sys.path.insert(0, "src")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

FF = "\x0c"
NEL = "\x85"
LS = chr(0x2028)


class PasteConfirmLineCountSeparatorsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _message(self, text):
        from PyQt6.QtWidgets import QLabel
        from ui.dialogs.paste_confirm_dialog import PasteConfirmDialog
        dialog = PasteConfirmDialog(text)
        self.addCleanup(dialog.deleteLater)
        return dialog.findChildren(QLabel)[0].text()

    def test_one_line_with_ff_nel_and_line_separator_counts_one(self):
        """FF・NEL・U+2028 を含む 1 行は「次の 1 行」になること。"""
        text = "conf t" + FF + "a" + NEL + "b" + LS + "c\n"
        self.assertIn("次の 1 行を", self._message(text))

    def test_each_separator_alone_counts_one(self):
        """区切りの文字 1 つずつでも 1 行と数えること。"""
        for sep in (FF, NEL, LS):
            with self.subTest(sep=hex(ord(sep))):
                self.assertIn("次の 1 行を", self._message("a" + sep + "b\r\n"))

    def test_plain_multi_line_counts_are_unchanged(self):
        """通常の複数行の貼り付けの N は今までと同じであること。"""
        cases = {
            "conf t\nhostname R1\n": 2,
            "conf t\nhostname R1": 2,
            "a\r\nb\r\nc\r\n": 3,
            "a\rb\r": 2,
            "a\n\nb\n": 3,
        }
        for text, n in cases.items():
            with self.subTest(text=text):
                self.assertIn("次の %d 行を" % n, self._message(text))


if __name__ == "__main__":
    unittest.main()
