"""excepthook が GUI スレッド以外でダイアログを開かないことを検証する。

PyQt6 は QThread.run() から出た未捕捉例外で、そのワーカースレッドのまま
sys.excepthook を呼ぶ。そこで QMessageBox を開くと、プロセスが落ちるか、
閉じても戻らないダイアログを抱えてスレッドが終わらなくなる。
ワーカースレッドでは記録（stderr）だけにし、GUI スレッドでは今までどおり
記録とダイアログを出す。
"""
import io
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, "src")


def _a_traceback(message):
    """本物の traceback を持つ例外情報を作って返す。"""
    try:
        raise ValueError(message)
    except ValueError:
        return sys.exc_info()


class ExcepthookWorkerThreadTest(unittest.TestCase):
    def setUp(self):
        self._hook = sys.excepthook
        self.addCleanup(lambda: setattr(sys, "excepthook", self._hook))
        self._stderr = sys.stderr
        self.addCleanup(lambda: setattr(sys, "stderr", self._stderr))
        self.log = io.StringIO()
        sys.stderr = self.log
        import main
        main.install_excepthook()
        patcher = mock.patch("PyQt6.QtWidgets.QMessageBox.critical")
        self.critical = patcher.start()
        self.addCleanup(patcher.stop)

    def test_worker_thread_logs_without_opening_a_dialog(self):
        """別スレッドから呼ぶと記録だけが書かれ、ダイアログは開かないこと。"""
        info = _a_traceback("WORKER_BOOM")
        worker = threading.Thread(target=sys.excepthook, args=info)
        worker.start()
        worker.join(10)
        self.assertFalse(worker.is_alive(), "hook が戻らずスレッドが終わらない")
        self.assertIn("WORKER_BOOM", self.log.getvalue())
        self.assertIn("Traceback", self.log.getvalue())
        self.critical.assert_not_called()

    def test_main_thread_still_logs_and_opens_the_dialog(self):
        """メインスレッドから呼ぶと今までどおり記録とダイアログが出ること。"""
        sys.excepthook(*_a_traceback("GUI_BOOM"))
        self.assertIn("GUI_BOOM", self.log.getvalue())
        self.critical.assert_called_once()
        self.assertIn("GUI_BOOM", self.critical.call_args[0][2])


if __name__ == "__main__":
    unittest.main()
