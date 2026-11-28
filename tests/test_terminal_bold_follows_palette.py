"""色の指定が無い太字・下線の文字は、パレットの文字色に従うこと。

太字・下線だけの文字にその時点の文字色を固定で塗っていたため、設定で
配色を変えると古い文字色のまま残り、白地に変えると白い文字で読めなく
なっていた。色の指定が無い太字・下線は前景色を持たせない。背景色つき・
反転・前景色つきの文字は今までどおり前景色を持つ。
"""
import os
import sys
import unittest

sys.path.insert(0, "src")


class BoldFollowsPaletteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def widget(self):
        from ui.terminal_widget import TerminalWidget
        w = TerminalWidget()
        w.create_terminal_tab("dev")
        return w

    def format_at(self, w, needle):
        from PyQt6.QtGui import QTextCursor
        terminal = w._terminals["dev"]
        pos = terminal.toPlainText().index(needle)
        cursor = QTextCursor(terminal.document())
        cursor.setPosition(pos + 1)         # charFormat は直前の文字の書式
        return cursor.charFormat()

    def has_foreground(self, fmt):
        from PyQt6.QtGui import QTextFormat
        return fmt.hasProperty(QTextFormat.Property.ForegroundBrush)

    def test_plain_bold_has_no_explicit_foreground(self):
        from PyQt6.QtGui import QFont
        w = self.widget()
        w.append_output("dev", "\x1b[1mBOLD\x1b[m plain")
        fmt = self.format_at(w, "BOLD")
        self.assertFalse(self.has_foreground(fmt))
        self.assertEqual(fmt.fontWeight(), QFont.Weight.Bold)

    def test_plain_underline_has_no_explicit_foreground(self):
        w = self.widget()
        w.append_output("dev", "\x1b[4mUNDER\x1b[m plain")
        fmt = self.format_at(w, "UNDER")
        self.assertFalse(self.has_foreground(fmt))
        self.assertTrue(fmt.fontUnderline())

    def test_plain_bold_stays_unpinned_after_colours_change(self):
        w = self.widget()
        w.append_output("dev", "\x1b[1mBOLD\x1b[m plain\r\n")
        settings = dict(w._terminal_settings)
        settings["background_color"] = "#FFFFFF"
        settings["text_color"] = "#000000"
        w.apply_terminal_settings(settings)
        w.append_output("dev", "\x1b[1mNEWBOLD\x1b[m\r\n")
        self.assertFalse(self.has_foreground(self.format_at(w, "BOLD")))
        self.assertFalse(self.has_foreground(self.format_at(w, "NEWBOLD")))

    def test_coloured_background_keeps_the_foreground(self):
        w = self.widget()
        w.append_output("dev", "\x1b[44mONBLUE\x1b[m plain")
        fmt = self.format_at(w, "ONBLUE")
        self.assertTrue(self.has_foreground(fmt))
        self.assertEqual(fmt.foreground().color().name(),
                         w._terminal_settings["text_color"].lower())

    def test_bold_on_coloured_background_keeps_the_foreground(self):
        w = self.widget()
        w.append_output("dev", "\x1b[1;44mBOLDBLUE\x1b[m plain")
        fmt = self.format_at(w, "BOLDBLUE")
        self.assertTrue(self.has_foreground(fmt))

    def test_reverse_keeps_the_foreground(self):
        w = self.widget()
        w.append_output("dev", "\x1b[1;7mREV\x1b[m plain")
        fmt = self.format_at(w, "REV")
        self.assertTrue(self.has_foreground(fmt))
        self.assertEqual(fmt.foreground().color().name(),
                         w._terminal_settings["background_color"].lower())

    def test_coloured_foreground_keeps_the_foreground(self):
        w = self.widget()
        w.append_output("dev", "\x1b[1;31mBOLDRED\x1b[m plain")
        fmt = self.format_at(w, "BOLDRED")
        self.assertTrue(self.has_foreground(fmt))
        self.assertEqual(fmt.foreground().color().name(), "#cd0000")


if __name__ == "__main__":
    unittest.main()
