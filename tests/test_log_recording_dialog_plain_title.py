# -*- coding: utf-8 -*-
"""記録中ダイアログの題と保存先が、機器名や保存先をリッチテキストとして描かないことを検証する。

題（「【機器名】のログを記録中」）と保存先のラベルは形式の指定が無く（AutoText）、
機器名が core<b>sw のようにタグの形を含むと「【coresw】のログを記録中」のように
機器名と違って描かれ、どの機器のダイアログかを題で見分けられなかった。
"""
import os
import sys
import unittest

sys.path.insert(0, "src")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

DEVICE = "core<b>sw"
PATH = "C:/logs/<b>core_20261126.log"


class LogRecordingDialogPlainTitleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _labels(self):
        from PyQt6.QtWidgets import QLabel
        from ui.dialogs.log_recording_dialog import LogRecordingDialog
        dialog = LogRecordingDialog(DEVICE, PATH)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.timer.stop)
        return dialog.findChildren(QLabel)

    def _label_with(self, text):
        labels = self._labels()
        matches = [label for label in labels if text in label.text()]
        self.assertEqual(len(matches), 1, [label.text() for label in labels])
        return matches[0]

    def test_the_title_shows_the_device_name_as_plain_text(self):
        from PyQt6.QtCore import Qt
        label = self._label_with("のログを記録中")
        self.assertEqual(label.text(), "【%s】のログを記録中" % DEVICE)
        self.assertEqual(label.textFormat(), Qt.TextFormat.PlainText)

    def test_the_save_path_is_plain_text(self):
        from PyQt6.QtCore import Qt
        label = self._label_with("保存先: ")
        self.assertEqual(label.text(), "保存先: %s" % PATH)
        self.assertEqual(label.textFormat(), Qt.TextFormat.PlainText)


if __name__ == "__main__":
    unittest.main()
