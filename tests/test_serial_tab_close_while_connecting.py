# -*- coding: utf-8 -*-
"""シリアルの接続待ちの最中にタブを閉じても、接続スレッドが例外の記録を残さないことを検証する。

何が起きていたか。ポートを開くのを待っている間（Bluetooth の COM ポートなどは
待ちが長い）にタブを閉じると、SerialConnection は deleteLater で破棄される。
あとで待ちが終わった接続スレッドが「接続失敗」の output_received や、except 節の
error_occurred を emit すると「wrapped C/C++ object ... has been deleted」の
RuntimeError になり、スレッドの未捕捉例外として traceback がログに残っていた
（SSH の接続スレッドは 1.3.5 で塞いだ形）。

SerialConnection.connect を差し替えて、テストが合図するまで待ってから
失敗を返す（または例外を上げる）形で作る。実在のシリアルポートは開かない。
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, "src")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import sip  # noqa: E402
from PyQt6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from core.serial_connection import SerialConnection  # noqa: E402

DEVICE = {"name": "con", "host": "COM250", "protocol": "console",
          "baudrate": 9600}


class SerialTabCloseWhileConnectingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from core.config_manager import ConfigManager
        from ui.main_window import MainWindow
        d = tempfile.mkdtemp(prefix="netbelt-serial-tabclose-")
        with mock.patch("ui.main_window.ConfigManager") as fake, \
                mock.patch.object(MainWindow, "_check_for_updates_on_startup"):
            fake.return_value = ConfigManager(
                config_path=os.path.join(d, "config.json"))
            self.window = MainWindow()
        self.addCleanup(self._close_window)
        self.thread_errors = []
        patcher = mock.patch.object(
            threading, "excepthook",
            side_effect=lambda args: self.thread_errors.append(
                repr(args.exc_value)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _close_window(self):
        self.window.close()
        self._pump(0.1)

    def _pump(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.app.processEvents()
            time.sleep(0.005)
        self.app.processEvents()

    def _run_connect(self, finish_wait, close_tab):
        """接続待ちに入れ、close_tab なら破棄を済ませてから待ちを終わらせる"""
        entered = threading.Event()
        release = threading.Event()

        def stalled_connect(conn):
            entered.set()
            release.wait(10)
            return finish_wait(conn)

        threads_before = set(threading.enumerate())
        with mock.patch.object(SerialConnection, "connect", stalled_connect):
            self.window._connect_serial(dict(DEVICE))
            self.assertTrue(entered.wait(5), "前提: 接続待ちに入った")
            conn = self.window.connections["con"]
            errors = []
            outputs = []
            conn.error_occurred.connect(errors.append)
            conn.output_received.connect(outputs.append)
            if close_tab:
                self.window._on_tab_closed("con")
                # deleteLater を済ませる（processEvents だけでは破棄が走らない）
                self._pump(0.1)
                QCoreApplication.sendPostedEvents(
                    None, QEvent.Type.DeferredDelete.value)
                self.assertTrue(sip.isdeleted(conn),
                                "前提: 接続オブジェクトは破棄済み")
            release.set()
            for t in set(threading.enumerate()) - threads_before:
                t.join(5)
        self._pump(0.1)
        return errors, outputs

    def test_failure_after_tab_close_leaves_no_thread_error(self):
        self._run_connect(lambda conn: False, close_tab=True)
        self.assertEqual(self.thread_errors, [])
        self.assertNotIn("con", self.window.connections)

    def test_exception_after_tab_close_leaves_no_thread_error(self):
        def broken(conn):
            raise OSError("could not open port")
        self._run_connect(broken, close_tab=True)
        self.assertEqual(self.thread_errors, [])

    def test_failure_still_reported_while_tab_open(self):
        errors, outputs = self._run_connect(
            lambda conn: False, close_tab=False)
        self.assertEqual(self.thread_errors, [])
        self.assertIn("\r\n接続失敗\r\n", outputs)

    def test_thread_error_still_reported_while_tab_open(self):
        def broken(conn):
            raise ValueError("boom")
        errors, _ = self._run_connect(broken, close_tab=False)
        self.assertEqual(self.thread_errors, [])
        self.assertEqual(errors, ["接続スレッドエラー: boom"])


if __name__ == "__main__":
    unittest.main()
