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


KBD_PASSWORD = "right-pass"


class _Server(paramiko.ServerInterface):
    """allowed で指定した方式だけを許す。パスワードは記録し、必ず拒む。

    keyboard-interactive は 1 問だけ聞き、答えが KBD_PASSWORD なら通す。
    """

    def __init__(self, allowed, log):
        self.allowed = allowed
        self.log = log

    def get_allowed_auths(self, username):
        return self.allowed

    def check_auth_password(self, username, password):
        self.log.append((username, password))
        return paramiko.AUTH_FAILED

    def check_auth_interactive(self, username, submethods):
        if "keyboard-interactive" not in self.allowed:
            return paramiko.AUTH_FAILED
        query = paramiko.InteractiveQuery()
        query.add_prompt("Password: ", False)
        return query

    def check_auth_interactive_response(self, responses):
        self.log.append(("keyboard-interactive", list(responses)))
        if list(responses) == [KBD_PASSWORD]:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_pty_request(self, *args):
        return True

    def check_channel_shell_request(self, channel):
        return True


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

    def _connect(self, allowed, username="admin", **kwargs):
        server = _LocalSSHServer(self.host_key, allowed)
        self.addCleanup(server.close)
        from core.ssh_connection import SSHConnection
        conn = SSHConnection("127.0.0.1", server.port, username, **kwargs)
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
        self.assertIn("（パスワード）", errors[0],
                      "設定した方式をパスワードと示していない: %s" % errors[0])
        self.assertIn("publickey", errors[0],
                      "機器が受け付ける方式を示していない: %s" % errors[0])

    def test_key_on_password_only_device_names_the_key(self):
        """鍵で password だけを許す機器へ繋ぐと、設定した方式を鍵と示すこと。"""
        key_path = self.dir / "id_ecdsa"
        paramiko.ECDSAKey.generate().write_private_key_file(str(key_path))
        returned, errors = self._connect("password", ssh_key=str(key_path))

        self.assertFalse(returned)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("認証方式（鍵）", errors[0])
        self.assertIn("password", errors[0])
        self.assertNotIn("（パスワード）", errors[0])

    def test_key_on_keyboard_interactive_device_names_the_key(self):
        """鍵で繋いだときは、機器が keyboard-interactive を許していても方式の不一致と示すこと。"""
        key_path = self.dir / "id_ecdsa"
        paramiko.ECDSAKey.generate().write_private_key_file(str(key_path))
        for allowed in ("keyboard-interactive",
                        "password,keyboard-interactive"):
            with self.subTest(allowed):
                returned, errors = self._connect(allowed,
                                                 ssh_key=str(key_path))

                self.assertFalse(returned)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("認証方式（鍵）", errors[0])
                self.assertIn("keyboard-interactive", errors[0])
                self.assertNotIn("authorized_keys", errors[0])

    def test_empty_username_still_names_the_missing_username(self):
        """ユーザー名が空なら、方式の不一致より先に設定漏れを知らせること（今までどおり）。"""
        returned, errors = self._connect("publickey", username="",
                                         password="s3cret")

        self.assertFalse(returned)
        self.assertEqual(errors, [
            "認証失敗: ユーザー名が設定されていません。"
            "デバイスの設定でユーザー名を入力してください。"])

    def test_wrong_password_on_keyboard_interactive_device_says_so(self):
        """keyboard-interactive でパスワードを受ける機器での打ち間違いは、パスワードの誤りと示すこと。"""
        for allowed in ("keyboard-interactive",
                        "publickey,keyboard-interactive"):
            with self.subTest(allowed):
                returned, errors = self._connect(allowed, password="wrong")

                self.assertFalse(returned)
                self.assertEqual(
                    errors,
                    ["認証失敗: ユーザー名またはパスワードが間違っています"])

    def test_right_password_on_keyboard_interactive_device_connects(self):
        """同じ機器へ正しいパスワードなら、keyboard-interactive で認証が通ること。"""
        for allowed in ("keyboard-interactive",
                        "publickey,keyboard-interactive"):
            with self.subTest(allowed):
                returned, errors = self._connect(allowed,
                                                 password=KBD_PASSWORD)

                self.assertTrue(returned, errors)

    def test_wrong_password_on_password_device_still_says_so(self):
        """パスワードを受け付ける機器で拒まれたときの文言は今までどおりであること。"""
        returned, errors = self._connect("password", password="wrong")

        self.assertFalse(returned)
        self.assertEqual(errors,
                         ["認証失敗: ユーザー名またはパスワードが間違っています"])


if __name__ == "__main__":
    unittest.main()
