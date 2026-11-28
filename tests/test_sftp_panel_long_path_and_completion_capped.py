# -*- coding: utf-8 -*-
"""機器が返す長い現在のパス・長い名前の完了の文面で、SFTP パネルの表示が膨らまないことを検証する。

現在のディレクトリ（REALPATH の応答）はパスの表示へ、一覧の名前は完了の文面
（パネル下の表示）へ、長さを見ずに折り返さないラベルへ出ていた。25 万文字で
GUI が 1 秒ほど止まり、パネルの最小幅が約 175 万 px に広がった。

どちらの表示もエラーの文面と同じ切り方（SFTPPanel.clip_for_display。上限
500 文字、先頭と末尾を残す）で切ること。上限以下の文字列は変えないこと。
パスの表示を切っても、操作に使う現在のパス（マネージャが持つ値）は切らないこと。
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, "src")

LIMIT = 500
# 機器名の前置きと省略の添え書きに許す長さ
ALLOWANCE = 60
HUGE = 250000


class SftpPanelLongPathAndCompletionCappedTest(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _panel(self, path="/flash"):
        from ui.sftp_panel import SFTPPanel
        panel = SFTPPanel()
        manager = mock.Mock()
        manager.current_path = path
        manager.get_current_path.return_value = path
        panel.set_sftp_manager(manager, "rtrA")
        type(self)._keep += [panel, manager]
        return panel, manager

    def _min_width(self, panel):
        return panel.minimumSizeHint().width()

    def _assert_width_near_normal(self, panel, normal):
        # 切らないと約 175 万 px。500 文字のラベルは数千 px に収まる
        # （test_sftp_error_long_message_capped と同じ目安）
        self.assertLess(self._min_width(panel),
                        max(self._min_width(normal), 1000) + 8000)

    def test_a_long_current_path_is_cut_in_the_path_label(self):
        long_path = "/" + "d" * HUGE + "/tail-dir"
        normal, _ = self._panel()
        normal._update_file_list([])
        panel, manager = self._panel(long_path)
        panel._update_file_list([])

        text = panel.path_label.text()
        self.assertLessEqual(len(text), LIMIT + ALLOWANCE)
        self.assertTrue(text.startswith("rtrA: /ddd"), text[:40])
        self.assertTrue(text.endswith("/tail-dir"), text[-40:])
        self.assertIn(format(len(long_path) - LIMIT, ","), text)
        self._assert_width_near_normal(panel, normal)
        # 操作に使う値は元のまま（表示だけを切る）
        self.assertEqual(manager.current_path, long_path)
        self.assertEqual(manager.get_current_path(), long_path)

    def test_entering_a_folder_under_a_long_path_uses_the_whole_path(self):
        long_path = "/" + "d" * HUGE
        panel, manager = self._panel(long_path)
        panel._update_file_list([{"name": "sub", "is_dir": True, "size": 0,
                                  "permissions": "drwxr-xr-x", "mtime": 0}])
        panel._on_item_double_clicked(panel.model.index(0, 0))
        manager.change_directory.assert_called_once_with(long_path + "/sub")

    def test_a_long_completion_message_is_cut(self):
        message = "ダウンロード完了: " + "n" * HUGE + ".cfg"
        normal, _ = self._panel()
        normal._on_transfer_complete("ダウンロード完了: a.cfg")
        panel, _ = self._panel()
        panel._on_transfer_complete(message)

        text = panel.status_label.text()
        self.assertLessEqual(len(text), LIMIT + ALLOWANCE)
        self.assertTrue(text.startswith("ダウンロード完了: nnn"), text[:40])
        self.assertTrue(text.endswith("nnn.cfg"), text[-40:])
        self.assertIn(format(len(message) - LIMIT, ","), text)
        self._assert_width_near_normal(panel, normal)

    def test_a_long_completion_after_the_drop_is_cut(self):
        """畳んだあとに届いた完了も、切ったうえで切断の表示を添えること。"""
        from ui.sftp_panel import SFTPPanel
        message = "ダウンロード完了: " + "n" * HUGE + ".cfg"
        panel, manager = self._panel()
        with mock.patch.object(SFTPPanel, "_manager_is_live",
                               return_value=False):
            panel._on_transfer_complete(message)
        text = panel.status_label.text()
        self.assertLessEqual(len(text), LIMIT + ALLOWANCE + len(panel.DROPPED_TEXT))
        self.assertTrue(text.endswith("nnn.cfg。" + panel.DROPPED_TEXT), text[-80:])

    def test_short_texts_are_shown_whole(self):
        for length in (10, LIMIT):
            with self.subTest(length=length):
                path = "/" + "p" * (length - 1)
                panel, _ = self._panel(path)
                panel._update_file_list([])
                self.assertEqual(panel.path_label.text(), "rtrA: " + path)
                message = "m" * length
                panel._on_transfer_complete(message)
                self.assertEqual(panel.status_label.text(), message)


if __name__ == "__main__":
    unittest.main()
