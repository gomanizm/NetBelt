"""機器が設定した認証方式を受け付けないとき、パスワードの誤りと表示しないことを検証する。

何が起きていたか。publickey だけを許す機器（PasswordAuthentication no の Linux など）へ
パスワードで繋ぐと、paramiko は BadAuthenticationType（AuthenticationException の
子クラス。allowed_types に機器が受け付ける方式が入る）を投げる。connect() はこれを
AuthenticationException の枝で受け、「ユーザー名またはパスワードが間違っています」と
表示していた。利用者は正しいパスワードを疑って入れ直し続けることになる。

どう直したか。BadAuthenticationType を先に受け、設定した認証方式を機器が受け付け
ないことと、機器が受け付ける方式を表示する。
"""
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, "src")

import paramiko                                     # noqa: E402


class _Server(paramiko.ServerInterface):
    """allowed で指定した方式だけを許す。パスワードは記録し、必ず拒む。"""

    def __init__(self, allowed, log):
        self.allowed = allowed
        self.log = log

    def get_allowed_auths(self, username):
        return self.allowed

    def check_auth_password(self, username, password):
        self.log.append((username, password))
        return paramiko.AUTH_FAILED


class _LocalSSHServer:
    """localhost のエフェメラルポートで待ち受ける paramiko サーバ。"""

    def __init__(self, key, allowed):
        self.key = key
        self.allowed = allowed
        self.auth_log = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.transports = []
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                accepted, _ = self.sock.accept()
            except OSError:
                return
            transport = paramiko.Transport(accepted)
            transport.add_server_key(self.key)
            self.transports.append(transport)
            try:
                transport.start_server(
                    server=_Server(self.allowed, self.auth_log))
            except Exception:
                pass

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass
        for transport in self.transports:
            transport.close()


class SSHAuthMethodNotAllowedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        cls.host_key = paramiko.ECDSAKey.generate()

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="netbelt-authtype-"))
        self.addCleanup(shutil.rmtree, str(self.dir), True)
        patcher = mock.patch("core.config_manager.app_data_dir",
                             return_value=self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _connect(self, allowed, **kwargs):
        server = _LocalSSHServer(self.host_key, allowed)
        self.addCleanup(server.close)
        from core.ssh_connection import SSHConnection
        conn = SSHConnection("127.0.0.1", server.port, "admin", **kwargs)
        self.addCleanup(conn.deleteLater)
        errors = []
        conn.error_occurred.connect(errors.append)
        returned = conn.connect()
        conn.dispose()
        return returned, errors

    def test_publickey_only_device_is_not_reported_as_wrong_password(self):
        returned, errors = self._connect("publickey", password="s3cret")

        self.assertFalse(returned)
        self.assertEqual(len(errors), 1, errors)
        self.assertNotIn("パスワードが間違って", errors[0],
                         "方式の不一致をパスワードの誤りと表示している")
        self.assertIn("認証方式", errors[0])
        self.assertIn("publickey", errors[0],
                      "機器が受け付ける方式を示していない: %s" % errors[0])

    def test_wrong_password_on_password_device_still_says_so(self):
        """パスワードを受け付ける機器で拒まれたときの文言は今までどおりであること。"""
        returned, errors = self._connect("password", password="wrong")

        self.assertFalse(returned)
        self.assertEqual(errors,
                         ["認証失敗: ユーザー名またはパスワードが間違っています"])


if __name__ == "__main__":
    unittest.main()
