# -*- coding: utf-8 -*-
"""機器の長い SFTP エラー文で、メインウィンドウのステータスバーに全文を出さないことを検証する。

SFTP パネルは長いエラー文を表示の上限で切るが、同じ通知を受ける
MainWindow._on_sftp_error は全文をステータスバーへ渡していた。その文面が
出ている間は、再描画のたびに時間が掛かっていた（全角 100 万文字で約 0.9 秒）。

ステータスバーへ出す文は、パネルと同じ切り方（SFTPPanel.clip_for_display。
上限 500 文字、先頭と末尾を残し、省いた文字数を添える）で切ること。ログ
（print）には全文を残すこと。上限以下の文は今までどおり全文を出すこと。
"""
import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, "src")

LIMIT = 500
HUGE = 1000000


class MainWindowSftpErrorStatusCappedTest(unittest.TestCase):
    _windows = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        cls._windows.clear()

    def setUp(self):
        from ui.main_window import MainWindow
        from core.config_manager import ConfigManager
        d = tempfile.mkdtemp(prefix="netbelt-sftperr-cap-")
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch("ui.main_window.ConfigManager") as fake, \
             mock.patch.object(MainWindow, "_check_for_updates_on_startup"):
            fake.return_value = ConfigManager(
                config_path=os.path.join(d, "config.json"))
            self.w = MainWindow()
        type(self)._windows.append(self.w)

    def _report(self, message):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.w._on_sftp_error("rtrA", message)
        return self.w.status_bar.currentMessage(), out.getvalue()

    def test_a_huge_error_is_cut_in_the_status_bar(self):
        message = "一覧の取得エラー: " + "全" * HUGE + " 末尾の理由"
        shown, logged = self._report(message)

        self.assertTrue(shown.startswith("SFTP エラー (rtrA): "), shown[:40])
        body = shown[len("SFTP エラー (rtrA): "):]
        self.assertLess(len(body), LIMIT + 60)
        self.assertTrue(body.startswith(message[:100]), body[:40])
        self.assertTrue(body.endswith(message[-100:]), body[-40:])
        self.assertIn(format(len(message) - LIMIT, ","), body)
        # ログには全文が残る
        self.assertIn(message, logged)

    def test_short_errors_are_shown_whole(self):
        for length in (10, LIMIT):
            with self.subTest(length=length):
                message = "e" * length
                shown, logged = self._report(message)
                self.assertEqual(shown, "SFTP エラー (rtrA): " + message)
                self.assertIn(message, logged)


if __name__ == "__main__":
    unittest.main()
