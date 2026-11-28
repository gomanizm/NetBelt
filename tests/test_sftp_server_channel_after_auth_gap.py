# -*- coding: utf-8 -*-
"""内蔵 SFTP サーバーが、認証の後に少し間をおいて開かれた最初のチャネルを受け付けることを検証する。

_handle_client は、認証が済むまで accept(timeout=0.5) を繰り返して待ち、認証が
済んだら最初のチャネルを改めて待つ（accept(timeout=20)）。認証の直後にチャネルを
開くクライアントは、前の待ちの最後の accept が拾ってしまうので、後ろの待ちが
無くても通る。前の待ちは遅くとも認証の 0.5 秒後に抜けるので、それより遅れて
チャネルを開くクライアントで、後ろの待ちがあることを確かめる。

確かめ方: 127.0.0.1 のみ。20 秒を待たないよう、サーバー側の accept の待ち時間を
1 秒で打ち切る差し替えを入れ、認証の後 0.7 秒おいてから最初のチャネルを開く。
"""
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, "src")

USER = "tester"
PASSWORD = "example-pass"
ACCEPT_CAP_SECONDS = 1.0
GAP_AFTER_AUTH_SECONDS = 0.7


def free_tcp_port():
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


class SftpServerChannelAfterAuthGapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        import paramiko
        cls.host_key = paramiko.RSAKey.generate(2048)

    def setUp(self):
        import paramiko
        home = mock.patch("core.config_manager.app_data_dir",
                          return_value=Path(tempfile.mkdtemp(prefix="netbelt-testhome-")))
        home.start()
        self.addCleanup(home.stop)
        # サーバー側の accept の待ち時間を短く打ち切る（20 秒を 1 秒に）
        real_accept = paramiko.Transport.accept

        def capped_accept(transport, timeout=None):
            if timeout is None or timeout > ACCEPT_CAP_SECONDS:
                timeout = ACCEPT_CAP_SECONDS
            return real_accept(transport, timeout)

        cap = mock.patch.object(paramiko.Transport, "accept", capped_accept)
        cap.start()
        self.addCleanup(cap.stop)
        from core.sftp_server import SFTPServerManager
        self.port = free_tcp_port()
        self.server = SFTPServerManager()
        self.server.host_key = self.host_key
        self.server.STOP_TIMEOUT_SECONDS = 2.0
        root = tempfile.mkdtemp(prefix="netbelt-sftp-afterauth-")
        self.assertTrue(self.server.start(port=self.port, root_dir=root,
                                          username=USER, password=PASSWORD))
        self.addCleanup(self.server.stop)

    def test_a_channel_opened_shortly_after_authentication_is_accepted(self):
        import paramiko
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        transport = paramiko.Transport(sock)
        self.addCleanup(transport.close)
        transport.start_client(timeout=10)
        transport.auth_password(USER, PASSWORD)
        time.sleep(GAP_AFTER_AUTH_SECONDS)
        sftp = paramiko.SFTPClient.from_transport(transport)
        self.assertIsNotNone(sftp, "認証の後に開いた最初のチャネルが受け付けられない")
        self.assertEqual(sftp.listdir("."), [])
        sftp.close()


if __name__ == "__main__":
    unittest.main()
