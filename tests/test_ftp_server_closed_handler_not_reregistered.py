# -*- coding: utf-8 -*-
"""認証に失敗して外れている間に閉じた制御接続で、待ち受けが止まらないことを検証する。

pyftpdlib は誤ったログインを受けた制御接続を auth_failed_timeout（3 秒）の
あいだ socket_map から外し、3 秒後のコールバックで登録し直す。このコールバックは
接続を閉じても取り消されず、閉じた後の接続でも add_channel する。閉じた fd が
select の一覧へ戻ると、Windows の select が WinError 10038 で落ち、待ち受けが
止まっていた。誤った USER / PASS と QUIT を 1 回の送信でまとめて送るだけで、
認証の要らない接続 1 本から止められた。
"""
import os
import socket
import struct
import sys
import tempfile
import time
import unittest
import unittest.mock

sys.path.insert(0, "src")

USER = "netbelt"
PASSWORD = "secret-pass"
WRONG = b"USER nobody\r\nPASS wrong\r\n"


def _wait(app, cond, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    app.processEvents()
    return cond()


def _read_reply(sock, timeout=5.0):
    """応答を 1 行読む（接続が閉じられたら、それまでに届いた分）。"""
    sock.settimeout(timeout)
    buf = b""
    while b"\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf.decode("latin-1")


class FtpClosedHandlerNotReregisteredTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from core import ftp_server
        patch = unittest.mock.patch(
            "core.firewall.ensure_inbound_allow", return_value=(True, "test stub"))
        patch.start()
        self.addCleanup(patch.stop)
        self.root = tempfile.mkdtemp(prefix="netbelt-ftp-closed-")
        self.socks = []
        self.addCleanup(self._close_all)
        m = ftp_server.FTPServerManager()
        self.addCleanup(m.stop)
        self.errors = []
        m.error_occurred.connect(self.errors.append)
        self.assertTrue(m.start(port=0, root_dir=self.root, username=USER,
                                password=PASSWORD, anonymous=False))
        self.manager = m

    def _close_all(self):
        for s in self.socks:
            try:
                s.close()
            except OSError:
                pass

    def _connect(self):
        s = socket.create_connection(("127.0.0.1", self.manager.port), timeout=5)
        self.socks.append(s)
        return s, _read_reply(s)

    def _assert_still_serving(self):
        # auth_failed_timeout（3 秒）のコールバックが走り終えるまで待つ
        thread = self.manager._thread
        _wait(self.app, lambda: not thread.is_alive(), timeout=4.0)
        self.assertTrue(thread.is_alive(), "待受スレッドが止まった: %r" % self.errors)
        self.assertTrue(self.manager.is_running)
        self.assertEqual(self.errors, [])
        s, banner = self._connect()
        self.assertTrue(banner.startswith("220"), banner)
        s.sendall(("USER %s\r\n" % USER).encode())
        self.assertTrue(_read_reply(s).startswith("331"))
        s.sendall(("PASS %s\r\n" % PASSWORD).encode())
        self.assertTrue(_read_reply(s).startswith("230"))

    def test_failed_login_and_quit_sent_together(self):
        s, banner = self._connect()
        self.assertTrue(banner.startswith("220"), banner)
        s.sendall(WRONG + b"QUIT\r\n")
        self._assert_still_serving()

    def test_four_failed_logins_sent_together(self):
        s, banner = self._connect()
        self.assertTrue(banner.startswith("220"), banner)
        s.sendall(WRONG * 4)
        self._assert_still_serving()

    def test_two_failed_logins_sent_together_then_reset(self):
        s, banner = self._connect()
        self.assertTrue(banner.startswith("220"), banner)
        s.sendall(WRONG * 2)
        time.sleep(0.3)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
        s.close()
        self._assert_still_serving()


if __name__ == "__main__":
    unittest.main()
