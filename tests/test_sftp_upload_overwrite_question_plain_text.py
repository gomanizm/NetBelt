# -*- coding: utf-8 -*-
"""アップロードの上書き確認が、一覧の名前をリッチテキストとして描かないことを検証する。

上書き確認の本文には、送る名前と一覧の名前（機器が返した文字列）が入る。
1.3.5 でほかのダイアログと同じく平文にしたが、これを守るテストが無く、
素の QMessageBox.question に戻っても全件のテストが通っていた。

完全一致の名前の確認も、綴りの大小だけ違う名前の確認も、本文は平文で描くこと。
確認を断ったら送らないこと。
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, "src")


class SftpUploadOverwriteQuestionPlainTextTest(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _panel(self, names):
        from core.config_manager import ConfigManager
        from ui.sftp_panel import SFTPPanel
        d = tempfile.mkdtemp(prefix="netbelt-sftp-upq-")
        self.addCleanup(shutil.rmtree, d, True)
        cm = ConfigManager(config_path=os.path.join(d, "config.json"))
        panel = SFTPPanel(config_manager=cm)
        manager = mock.Mock()
        manager.current_path = "/flash"
        manager.get_current_path.return_value = "/flash"
        panel.set_sftp_manager(manager, "rtrA")
        manager.reset_mock()
        manager.get_current_path.return_value = "/flash"
        panel._update_file_list([
            {"name": n, "is_dir": False, "size": 1,
             "permissions": "-rw-r--r--", "mtime": 0} for n in names])
        type(self)._keep += [panel, manager, cm]
        return panel, manager

    def _inspect_next_dialog(self):
        """次に開くモーダルの本文ラベルを控えてから断る"""
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QApplication, QDialog, QLabel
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
            if isinstance(dialog, QDialog):
                dialog.reject()
            else:
                dialog.close()
        timer.timeout.connect(poll)
        timer.start()
        self.addCleanup(timer.stop)
        type(self)._keep.append(timer)
        return seen

    def _assert_plain(self, seen, text):
        from PyQt6.QtCore import Qt
        matches = [s for s in seen if text in s[0]]
        self.assertTrue(matches, "上書き確認の本文が見つからない: %r" % seen)
        for shown, fmt in matches:
            self.assertEqual(fmt, Qt.TextFormat.PlainText, shown)

    def test_the_exact_name_question_is_plain_text(self):
        # 送る名前（ローカルのファイル名）に / は入れられないので閉じタグは使わない
        name = '<b>startup.cfg'
        panel, manager = self._panel([name])
        seen = self._inspect_next_dialog()
        panel._upload_with_confirmation("C:/tmp/" + name)
        self._assert_plain(seen, "リモートに '%s' が既にあります。" % name)
        manager.upload_file.assert_not_called()

    def test_the_case_only_question_is_plain_text(self):
        listed = '<b>STARTUP.cfg'
        panel, manager = self._panel([listed])
        seen = self._inspect_next_dialog()
        panel._upload_with_confirmation("C:/tmp/<b>startup.cfg")
        self._assert_plain(seen, "リモートに '%s' があります。" % listed)
        manager.upload_file.assert_not_called()


if __name__ == "__main__":
    unittest.main()
