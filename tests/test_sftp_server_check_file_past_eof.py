# -*- coding: utf-8 -*-
"""内蔵 SFTP サーバーが、ファイルの終わりを越える check-file の要求で回り続けないことを検証する。

何が起きていたか: サブシステムには paramiko の SFTPServer をそのまま登録している。
その check-file 拡張（paramiko の SFTPFile.check が送る）の処理は、ハンドルの read が
空の bytes を返すと読んだ数が進まないループになっている。NetBelt のハンドルは既定の
read を使うので、ファイルの終わりでは空の bytes を返す。範囲がファイルの終わりを
1 バイトでも越える要求で、そのセッションのスレッドが応答を返さないまま回り続け、
接続を切っても停止しても残った（開いたファイルの数も戻らず、書き込みで開いていると
停止の後の起動も断り続けた）。

どう直したか: ハンドルの read が、ファイルの終わりでは SFTP_EOF を返す。READ の応答は
どちらでも同じ EOF。

確かめ方: 127.0.0.1 のみ。認証済みの paramiko クライアントから実際に check を送る。
"""
import hashlib
import io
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
CONTENT = bytes((i * 31 + 7) % 251 for i in range(1200))


def free_tcp_port():
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


class SftpServerCheckFilePastEofTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        import paramiko
        cls.host_key = paramiko.RSAKey.generate(2048)

    def setUp(self):
        home = mock.patch("core.config_manager.app_data_dir",
                          return_value=Path(tempfile.mkdtemp(prefix="netbelt-testhome-")))
        home.start()
        self.addCleanup(home.stop)
        from core.sftp_server import SFTPServerManager
        self.root = tempfile.mkdtemp(prefix="netbelt-sftp-checkfile-")
        with open(os.path.join(self.root, "sample.bin"), "wb") as f:
            f.write(CONTENT)
        self.port = free_tcp_port()
        self.server = SFTPServerManager()
        self.server.host_key = self.host_key
        self.server.STOP_TIMEOUT_SECONDS = 2.0
        self.assertTrue(self.server.start(port=self.port, root_dir=self.root,
                                          username=USER, password=PASSWORD))
        self.addCleanup(self.server.stop)

    def _sftp(self):
        import paramiko
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        transport = paramiko.Transport(sock)
        self.addCleanup(transport.close)
        transport.start_client(timeout=10)
        transport.auth_password(USER, PASSWORD)
        sftp = paramiko.SFTPClient.from_transport(transport)
        sftp.get_channel().settimeout(3.0)
        return transport, sftp

    def _wait_files_closed(self):
        deadline = time.monotonic() + 3.0
        while self.server._open_files._in_use and time.monotonic() < deadline:
            time.sleep(0.05)
        return self.server._open_files._in_use

    def _check_past_eof(self, mode):
        transport, sftp = self._sftp()
        remote = sftp.open("sample.bin", mode)
        started = time.monotonic()
        try:
            remote.check("sha1", 0, len(CONTENT) + 1, 0)
        except socket.timeout:
            self.fail("ファイルの終わりを越える check-file に応答が返らない")
        except (IOError, EOFError):
            pass                    # 失敗の応答が返ればよい
        else:
            self.fail("ファイルの終わりを越える範囲のダイジェストが返った")
        self.assertLess(time.monotonic() - started, 2.0)
        transport.close()
        self.assertEqual(self._wait_files_closed(), 0,
                         "接続を切っても、開いたファイルの数が戻らない")

    def test_a_check_past_the_end_of_a_read_only_handle_fails_at_once(self):
        self._check_past_eof("r")
        self.assertTrue(self.server.stop())

    def test_a_check_past_the_end_of_a_read_write_handle_does_not_block_restart(self):
        self._check_past_eof("r+")
        self.assertTrue(self.server.stop(), "停止の後もファイル操作が残っている")
        self.assertTrue(self.server.start(port=self.port, root_dir=self.root,
                                          username=USER, password=PASSWORD))

    def test_a_check_inside_the_file_and_plain_reads_are_unchanged(self):
        _transport, sftp = self._sftp()
        with sftp.open("sample.bin", "r") as remote:
            self.assertEqual(remote.check("sha1", 0, len(CONTENT), 0),
                             hashlib.sha1(CONTENT).digest())
            self.assertEqual(remote.read(), CONTENT)
            self.assertEqual(remote.read(10), b"")      # 終わりは今までどおり EOF
            remote.seek(1000)
            self.assertEqual(remote.read(500), CONTENT[1000:])  # 途中から終わりまで
            remote.seek(100)
            self.assertEqual(remote.read(50), CONTENT[100:150])
        downloaded = io.BytesIO()
        sftp.getfo("sample.bin", downloaded)
        self.assertEqual(downloaded.getvalue(), CONTENT)


if __name__ == "__main__":
    unittest.main()
