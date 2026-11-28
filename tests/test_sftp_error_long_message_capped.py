# -*- coding: utf-8 -*-
"""機器の長いエラー文 1 件で、SFTP パネルの表示が膨らまないことを検証する。

失敗の文面には機器の STATUS 応答の文がそのまま入る。長さを見ずにパネル下の
表示（折り返しなしのラベル）と警告のダイアログへ出していたため、25 万文字で
GUI が 1〜2 秒、100 万文字で数秒止まり、パネルの最小幅が数百万 px に広がった。

表示に使う文面は上限（500 文字）で切り、省いた文字数を添えること。残すのは
先頭 150 文字と末尾 350 文字（末尾には残した写しの在り処などの案内が来る）。
上限以下の文面は変えないこと。
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, "src")

LIMIT = 500
HEAD = 150
TAIL = LIMIT - HEAD
# 省略の添え書きに許す長さ（「…（249,500 文字を省略）…」程度）
NOTE_ALLOWANCE = 40


class SftpErrorLongMessageCappedTest(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _panel(self):
        from ui.sftp_panel import SFTPPanel
        panel = SFTPPanel()
        manager = mock.Mock()
        manager.current_path = "/flash"
        manager.get_current_path.return_value = "/flash"
        panel.set_sftp_manager(manager, "rtrA")
        type(self)._keep += [panel, manager]
        return panel

    def _show(self, message):
        panel = self._panel()
        with mock.patch("ui.sftp_panel.QMessageBox.warning") as warning:
            panel._on_error(message)
        warning.assert_called_once()
        return panel, panel.status_label.text(), warning.call_args[0][2]

    def test_a_long_message_is_cut_with_the_omitted_count(self):
        prefix = "一覧の取得エラー: "
        suffix = " に残っています"
        message = prefix + "x" * 250000 + suffix
        panel, status, shown = self._show(message)
        omitted = len(message) - LIMIT
        self.assertLessEqual(len(shown), LIMIT + NOTE_ALLOWANCE)
        self.assertTrue(shown.startswith(message[:HEAD]), shown[:80])
        self.assertTrue(shown.endswith(message[-TAIL:]), shown[-80:])
        self.assertTrue(shown.endswith(suffix))
        self.assertIn(format(omitted, ","), shown)
        # 残すのは合わせて上限ぶん（先頭と末尾）。間は省略の添え書きだけ
        note = shown[HEAD:-TAIL]
        self.assertNotIn("x", note)
        self.assertLessEqual(len(note), NOTE_ALLOWANCE)
        self.assertEqual(status, "エラー: " + shown)
        self.assertLess(panel.minimumSizeHint().width(), 10000)

    def test_messages_up_to_the_limit_are_unchanged(self):
        for length in (10, LIMIT):
            with self.subTest(length=length):
                message = "a" * length
                _, status, shown = self._show(message)
                self.assertEqual(shown, message)
                self.assertEqual(status, "エラー: " + message)

    def test_one_character_over_the_limit_is_cut(self):
        message = "b" * (LIMIT + 1)
        _, _, shown = self._show(message)
        self.assertNotEqual(shown, message)
        self.assertTrue(shown.startswith("b" * HEAD))
        self.assertTrue(shown.endswith("b" * TAIL))
        self.assertEqual(shown.count("b"), LIMIT)
        self.assertIn("1 文字を省略", shown)


if __name__ == "__main__":
    unittest.main()
