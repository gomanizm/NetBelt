# -*- coding: utf-8 -*-
"""起動時の「未適用の更新」の確認が、控えの版をリッチテキストとして描かないことを検証する。

確認の本文の 1 行目には、ダウンロード時に控えた版（.version。リリースのタグ由来）
が入る。静的な QMessageBox.question の既定（AutoText）のままだと、版が
9.9.9<b>x</b> のような形ならタグとして描かれ、表示が崩れていた。

実物の QMessageBox（offscreen）を出し、表示されたら本文のラベルの形式と文字を
控えてから「いいえ」で閉じる。適用はしない。
"""
import hashlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, "src")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

TAGGED_VERSION = "9.9.9<b>x</b>"
BODY = b"PK" + b"payload-for-plain-text" * 50


class PendingUpdateQuestionPlainTextTest(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from core.version_manager import VersionManager
        self.tmp = tempfile.mkdtemp(prefix="netbelt-pending-plain-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.object(VersionManager, "UPDATE_DIR", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _place(self, version):
        path = os.path.join(self.tmp, "NetBelt-update.zip")
        with io.open(path, "wb") as f:
            f.write(BODY)
        with io.open(path + ".sha256", "w") as f:
            f.write(hashlib.sha256(BODY).hexdigest())
        with io.open(path + ".version", "w") as f:
            f.write(version)
        return path

    def _inspect_next_dialog(self):
        """次に開くモーダルの本文ラベルを控えてから「いいえ」で閉じる"""
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QApplication, QLabel, QMessageBox
        seen = []
        timer = QTimer()
        timer.setInterval(10)

        def poll():
            dialog = QApplication.activeModalWidget()
            if dialog is None:
                return
            timer.stop()
            for label in dialog.findChildren(QLabel):
                if label.text():
                    seen.append((label.text(), label.textFormat()))
            no = (dialog.button(QMessageBox.StandardButton.No)
                  if isinstance(dialog, QMessageBox) else None)
            if no is not None:
                no.click()
            else:
                dialog.close()
        timer.timeout.connect(poll)
        timer.start()
        self.addCleanup(timer.stop)
        type(self)._keep.append(timer)
        return seen

    def test_the_pending_version_is_shown_as_plain_text(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QWidget
        from ui.main_window import MainWindow

        self._place(TAGGED_VERSION)
        applied = []

        class Host(QWidget):
            def _apply_pending_update(self, path, version=None):
                applied.append(path)

        host = Host()
        type(self)._keep.append(host)
        seen = self._inspect_next_dialog()
        with mock.patch("core.version_manager.running_from_source",
                        return_value=False):
            MainWindow._check_pending_updates(host)

        expected = "前回ダウンロードした更新 v%s" % TAGGED_VERSION
        matches = [s for s in seen if expected in s[0]]
        self.assertTrue(matches, "確認の本文に控えの版が文字のまま無い: %r"
                        % seen)
        for shown, fmt in matches:
            self.assertEqual(fmt, Qt.TextFormat.PlainText, shown)
        self.assertEqual(applied, [], "「いいえ」なのに適用した")


if __name__ == "__main__":
    unittest.main()
