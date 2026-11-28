# -*- coding: utf-8 -*-
"""SSH の接続待ちの最中にタブを閉じても、接続スレッドが例外の記録を残さないことを検証する。

何が起きていたか。接続待ち（最大 20 秒）のうちにタブを閉じると、SSHConnection は
deleteLater で破棄される。あとで待ちが終わった接続スレッドが「接続失敗」の
output_received を emit すると「wrapped C/C++ object ... has been deleted」の
RuntimeError になり、except 節の error_occurred の emit も同じ例外で失敗して、
スレッドの traceback がログに残っていた（Telnet は 1.3.5 で塞いだ形）。

相手が応じない状況は、SSHConnection.connect を差し替えて、テストが合図するまで
待ってから失敗を返す形で作る。ネットワークへは出ない。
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

from core.ssh_connection import SSHConnection  # noqa: E402

DEVICE = {"name": "dev", "host": "192.0.2.1", "port": 22, "protocol": "ssh",
          "username": "admin", "password": "secret"}


class SSHTabCloseWhileConnectingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from core.config_manager import ConfigManager
        from ui.main_window import MainWindow
        d = tempfile.mkdtemp(prefix="netbelt-ssh-tabclose-")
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
        with mock.patch.object(SSHConnection, "connect", stalled_connect):
            self.window._connect_ssh(dict(DEVICE))
            self.assertTrue(entered.wait(5), "前提: 接続待ちに入った")
            ssh = self.window.connections["dev"]
            errors = []
            ssh.error_occurred.connect(errors.append)
            if close_tab:
                self.window._on_tab_closed("dev")
                # deleteLater を済ませる（processEvents だけでは破棄が走らない）
                self._pump(0.1)
                QCoreApplication.sendPostedEvents(
                    None, QEvent.Type.DeferredDelete.value)
                self.assertTrue(sip.isdeleted(ssh), "前提: 接続オブジェクトは破棄済み")
            release.set()
            for t in set(threading.enumerate()) - threads_before:
                t.join(5)
        self._pump(0.1)
        return errors

    def test_failure_after_tab_close_leaves_no_thread_error(self):
        self._run_connect(lambda conn: False, close_tab=True)
        self.assertEqual(self.thread_errors, [])
        self.assertNotIn("dev", self.window.connections)

    def test_error_after_tab_close_leaves_no_thread_error(self):
        def notify_deleted(conn):
            # 実物の _fail と同じく、破棄済みの接続へ失敗を知らせる
            conn.error_occurred.emit("接続エラー: timed out")
            return False
        self._run_connect(notify_deleted, close_tab=True)
        self.assertEqual(self.thread_errors, [])

    def test_thread_error_still_reported_while_tab_open(self):
        def broken(conn):
            raise ValueError("boom")
        errors = self._run_connect(broken, close_tab=False)
        self.assertEqual(self.thread_errors, [])
        self.assertEqual(errors, ["接続スレッドエラー: boom"])


if __name__ == "__main__":
    unittest.main()
