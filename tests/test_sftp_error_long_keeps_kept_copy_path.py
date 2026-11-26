# -*- coding: utf-8 -*-
"""長い名前のダウンロードで置き換えに失敗しても、残した写しの在り処が表示から消えないことを検証する。

置き換えに失敗したダウンロードは、落とした内容を一時名に残し、その絶対パスを
エラー文の末尾（「落とした内容は <一時名> に残っています」）で知らせる。
一方、パネルは長いエラー文を表示の上限（500 文字）で切っていた。先頭だけを
残す切り方だったので、保存先の名前が長い（名前は文中に 2 回入る）と文が上限を
超え、パネル下の表示と警告から一時名のパスが丸ごと消えていた。

表示に使う文は先頭と末尾の両方を残して切ること。末尾の在り処の案内が残ること。
長い名前の一時名のパスは 250 文字を超えうる（この試験の一時名は約 320 文字）ので、
先頭と末尾を半分ずつにする切り方ではパスが欠ける。
"""
import glob
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, "src")

LIMIT = 500
NEW = b"new config\n"
# 文を上限より長くする保存先の名前（NTFS の 255 文字の範囲内）
LONG_NAME = "c" * 220 + ".cfg"


class SftpErrorLongKeepsKeptCopyPathTest(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from core.sftp_manager import SFTPManager
        self.dir = tempfile.mkdtemp(prefix="netbelt-dl-long-keep-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.target = os.path.join(self.dir, LONG_NAME)
        m = self.m = SFTPManager()
        m.is_connected = True
        m.current_path = "/flash"
        m.sftp_client = mock.Mock()
        m.sftp_client.get_channel.return_value.closed = False

        def fake_get(remote, local, callback=None, **kwargs):
            with open(local, "wb") as f:
                f.write(NEW)
        m.sftp_client.get.side_effect = fake_get
        self.done, self.errors = [], []
        m.transfer_complete.connect(self.done.append)
        m.error_occurred.connect(self.errors.append)
        type(self)._keep.append(m)

    def _pump(self, check, seconds=5.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            self.app.processEvents()
            if check():
                return True
            time.sleep(0.01)
        return False

    def _failed_download_message(self, rename_error):
        with mock.patch("core.sftp_manager.os.rename",
                        side_effect=rename_error):
            self.m.download_file("/flash/" + LONG_NAME, self.target,
                                 overwrite=False)
            self.assertTrue(self._pump(lambda: self.errors or self.done),
                            "ダウンロードの結果が届かない")
        self.assertEqual(self.done, [])
        self.assertEqual(len(self.errors), 1, self.errors)
        parts = glob.glob(os.path.join(self.dir, "*.netbelt-part"))
        self.assertEqual(len(parts), 1, os.listdir(self.dir))
        message = self.errors[0]
        self.assertGreater(len(message), LIMIT,
                           "前提: 文が表示の上限を超えていない")
        self.assertTrue(message.endswith(parts[0] + " に残っています"),
                        message[-120:])
        return message, parts[0]

    def _show(self, message):
        from ui.sftp_panel import SFTPPanel
        panel = SFTPPanel()
        manager = mock.Mock()
        manager.current_path = "/flash"
        manager.get_current_path.return_value = "/flash"
        panel.set_sftp_manager(manager, "rtrA")
        type(self)._keep += [panel, manager]
        with mock.patch("ui.sftp_panel.QMessageBox.warning") as warning:
            panel._on_error(message)
        warning.assert_called_once()
        return panel.status_label.text(), warning.call_args[0][2]

    def _assert_where_is_shown(self, message, part):
        status, shown = self._show(message)
        for text in (status, shown):
            self.assertIn(part, text, "残した写しの在り処が表示から消えた")
            self.assertTrue(text.endswith("に残っています"), text[-80:])
            self.assertLessEqual(len(text), LIMIT + 60)

    def test_a_refused_replace_of_a_long_name_keeps_the_copy_path(self):
        """置き換えを断られたとき（別のプロセスが開いているなど）の文。"""
        message, part = self._failed_download_message(
            PermissionError(13, "Access is denied"))
        self.assertIn("置き換えられませんでした", message)
        self._assert_where_is_shown(message, part)

    def test_a_target_created_meanwhile_keeps_the_copy_path(self):
        """転送のあいだに保存先が作られていたときの文。"""
        message, part = self._failed_download_message(
            FileExistsError(17, "File exists"))
        self.assertIn("が作られました", message)
        self._assert_where_is_shown(message, part)


if __name__ == "__main__":
    unittest.main()
