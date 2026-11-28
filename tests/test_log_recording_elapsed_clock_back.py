"""記録中に時計が戻っても、経過時間が負の値にならないことを検証する。

経過時間は datetime.now() と開始時刻の差で出している。記録中にシステムの
時計が開始時刻より前まで戻ると（手での変更・時刻同期の大きな補正など）、
差が負になり「経過時間: -1:01:42」のような表示になっていた。
負になるときは 00:00:00 と出す。
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, "src")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class LogRecordingElapsedClockBackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _label_with_start(self, start_time):
        from ui.dialogs.log_recording_dialog import LogRecordingDialog

        dialog = LogRecordingDialog("lab-rtr01", r"C:\logs\lab-rtr01.log")
        self.addCleanup(dialog.deleteLater)
        dialog.timer.stop()     # 実時間での自動更新を止めて値を固定する
        dialog.start_time = start_time
        dialog._update_elapsed_time()
        return dialog.elapsed_label.text()

    def test_clock_stepped_back_an_hour_shows_zero(self):
        """開始時刻が未来（時計が 1 時間戻った）なら 00:00:00 と出ること。"""
        label = self._label_with_start(datetime.now() + timedelta(hours=1))
        self.assertEqual(label, "経過時間: 00:00:00")

    def test_clock_stepped_back_a_little_shows_zero(self):
        """開始時刻を少しだけ過ぎて戻った場合も負にならないこと。"""
        label = self._label_with_start(datetime.now() + timedelta(seconds=57))
        self.assertEqual(label, "経過時間: 00:00:00")


if __name__ == "__main__":
    unittest.main()
