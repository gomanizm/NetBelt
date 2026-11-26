# -*- coding: utf-8 -*-
"""終了処理に入った窓を、2 つ目の起動の合図で出し直さないことを確認する。

何が起きていたか: 閉じる操作の待ち（応答しない機器への SNMP の WALK を
止める 5 秒など）の間に NetBelt をもう一度起動すると、2 つ目は錠を取れずに
動いている方へ「窓を前へ出せ」と合図して終わる。その合図は closeEvent が
終わって窓が隠れた直後に配られ、raise_window() の show() が Qt の自動終了を
取り消す。後始末を済ませた窓（接続は破棄済み・ダイアログは出さない・
受信やサーバーは停止）がもう一度表示され、そのまま動き続けていた。

直し方: raise_window() は、覚えている窓が終了処理に入っていれば
（MainWindow の _shutting_down が真）何もしない。
"""
import os
import sys
import time
import unittest
import uuid
from unittest import mock

sys.path.insert(0, "src")


class ShuttingDownWindowIsNotRaisedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _guard(self):
        from core.single_instance import SingleInstanceGuard
        guard = SingleInstanceGuard(name="netbelt-test-%s" % uuid.uuid4().hex)
        guard.RAISE_RETRY_MS = 200
        self.addCleanup(guard.close)
        return guard

    @staticmethod
    def _mock_window(shutting_down):
        from PyQt6.QtCore import Qt
        window = mock.MagicMock()
        window._shutting_down = shutting_down
        window.windowState.return_value = Qt.WindowState.WindowNoState
        return window

    def test_raise_window_leaves_a_shutting_down_window_alone(self):
        """終了処理に入った窓には show・raise・activate を呼ばないこと。"""
        guard = self._guard()
        from PyQt6.QtCore import Qt
        window = self._mock_window(True)
        # 最小化中にしておく。判定が「最小化を戻す処理」より後ろにずれると
        # setWindowState が呼ばれ、下の assert で落ちる
        window.windowState.return_value = Qt.WindowState.WindowMinimized
        guard.set_window(window)

        guard.raise_window()

        window.show.assert_not_called()
        window.raise_.assert_not_called()
        window.activateWindow.assert_not_called()
        window.setWindowState.assert_not_called()

    def test_raise_window_still_raises_a_running_window(self):
        """終了処理に入っていない窓は、今までどおり前へ出すこと。"""
        guard = self._guard()
        window = self._mock_window(False)
        guard.set_window(window)

        guard.raise_window()

        window.show.assert_called_once_with()
        window.raise_.assert_called_once_with()
        window.activateWindow.assert_called_once_with()

    def test_a_second_start_does_not_show_a_closed_window_again(self):
        """閉じ終えた窓は、2 つ目の起動の合図で再表示されないこと。"""
        from PyQt6.QtWidgets import QWidget
        first = self._guard()
        self.assertFalse(first.another_instance_is_running())
        self.assertTrue(first.listen())
        window = QWidget()
        self.addCleanup(window.deleteLater)
        window.show()
        # closeEvent の先頭で立つ印と、閉じ終えて隠れた状態
        window._shutting_down = True
        window.hide()
        first.set_window(window)
        # 合図が 1 つ目へ届いた（raise_window が呼ばれた）ことを記録してから元を呼ぶ。
        # 届く前に判定すると、直しが無くても窓は出ていないので通ってしまう
        raised = []
        original_raise = first.raise_window

        def recording_raise():
            raised.append(True)
            original_raise()

        first.raise_window = recording_raise

        second = self._guard()
        second._name = first._name
        self.assertTrue(second.another_instance_is_running())
        deadline = time.monotonic() + 5.0
        while not raised and time.monotonic() < deadline:
            self.app.processEvents()
        self.assertTrue(raised, "2 つ目の起動の合図が 5 秒たっても届かない")
        self.app.processEvents()

        self.assertFalse(window.isVisible(),
                         "終了処理を終えた窓が出し直された")


if __name__ == "__main__":
    unittest.main()
