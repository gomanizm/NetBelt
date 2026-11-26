"""機器が送る認証方式の一覧の中身によって、認証失敗の文言が崩れないことを検証する。

方式の一覧は認証の前に機器が送る文字列で、NetBelt はそれを方式の不一致の文言へ
載せる。文言は端末のパーサを通るので、一覧に ESC や改行を入れた相手は、接続に
失敗したタブの表示を書き換えられた。方式名は ASCII の印字文字だけでできた名前
なので、それ以外を含む名前は文言に載せない。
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

ESC = chr(27)


class _Server(paramiko.ServerInterface):
    """allowed の文字列をそのまま方式の一覧として返し、認証は必ず拒む。"""

    def __init__(self, allowed):
        self.allowed = allowed

    def get_allowed_auths(self, username):
        return self.allowed

    def check_auth_password(self, username, password):
        return paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        return paramiko.AUTH_FAILED


class _LocalSSHServer:
    """127.0.0.1 のエフェメラルポートで待ち受ける paramiko サーバ。"""

    def __init__(self, key, allowed):
        self.key = key
        self.allowed = allowed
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
                transport.start_server(server=_Server(self.allowed))
            except Exception:
                pass

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass
        for transport in self.transports:
            transport.close()


def _control_chars(text):
    """C0・DEL・C1 の制御文字を返す。"""
    return [c for c in text
            if ord(c) < 0x20 or ord(c) == 0x7F or 0x80 <= ord(c) <= 0x9F]


class SSHAuthMethodListFromDeviceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        cls.host_key = paramiko.ECDSAKey.generate()

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="netbelt-authlist-"))
        self.addCleanup(shutil.rmtree, str(self.dir), True)
        patcher = mock.patch("core.config_manager.app_data_dir",
                             return_value=self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _key_path(self):
        key_path = self.dir / "id_ecdsa"
        paramiko.ECDSAKey.generate().write_private_key_file(str(key_path))
        return str(key_path)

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

    def test_escape_sequences_in_method_names_are_not_shown(self):
        """ESC・改行・そのほかの制御文字を含む方式名は文言に載らず、ふつうの名前は載ること。"""
        # パスワードでも鍵でも方式の不一致になるよう、password と publickey は入れない
        allowed = ",".join([
            "hostbased",
            ESC + "[2J" + ESC + "[H",
            "fake\r\nLINE-FROM-DEVICE",
            "nul" + chr(0) + "byte",
            "del" + chr(0x7F),
            chr(0x9B) + "2J",
            "gssapi-with-mic",
        ])
        cases = (("password", lambda: {"password": "s3cret"}),
                 ("key", lambda: {"ssh_key": self._key_path()}))
        for label, make_kwargs in cases:
            with self.subTest(label):
                returned, errors = self._connect(allowed, **make_kwargs())

                self.assertFalse(returned)
                self.assertEqual(len(errors), 1, errors)
                self.assertEqual(_control_chars(errors[0]), [],
                                 "制御文字が文言に残っている: %r" % errors[0])
                self.assertNotIn("LINE-FROM-DEVICE", errors[0])
                self.assertIn("認証方式", errors[0])
                self.assertTrue(
                    errors[0].endswith(
                        "機器が受け付ける方式: hostbased, gssapi-with-mic"),
                    errors[0])

    def test_plain_method_names_are_still_shown(self):
        """ふつうの方式名は今までどおり、機器が送った順に載ること。"""
        returned, errors = self._connect("publickey,hostbased",
                                         password="s3cret")

        self.assertFalse(returned)
        self.assertEqual(errors, [
            "認証失敗: 機器が、設定した認証方式（パスワード）を受け付けません。"
            "機器が受け付ける方式: publickey, hostbased"])

    KEY_NOTE = "なお、鍵を指定しているためパスワードは使っていません。"

    def test_key_and_password_mismatch_says_the_password_was_not_used(self):
        """鍵とパスワードの両方があるとき、方式の不一致の文言にも添え書きが付くこと。"""
        key_path = self._key_path()
        for allowed in ("password,keyboard-interactive", "password"):
            with self.subTest(allowed):
                returned, errors = self._connect(
                    allowed, ssh_key=key_path, password="stored-but-unused")

                self.assertFalse(returned)
                self.assertEqual(errors, [
                    "認証失敗: 機器が、設定した認証方式（鍵）を受け付けません。"
                    "機器が受け付ける方式: %s。" % allowed.replace(",", ", ")
                    + self.KEY_NOTE])

    def test_key_only_mismatch_has_no_password_note(self):
        """鍵だけのときは、方式の不一致の文言に添え書きが付かないこと。"""
        key_path = self._key_path()
        for allowed in ("password,keyboard-interactive", "password"):
            with self.subTest(allowed):
                returned, errors = self._connect(allowed, ssh_key=key_path)

                self.assertFalse(returned)
                self.assertEqual(errors, [
                    "認証失敗: 機器が、設定した認証方式（鍵）を受け付けません。"
                    "機器が受け付ける方式: %s" % allowed.replace(",", ", ")])

    def test_password_only_mismatch_has_no_password_note(self):
        """パスワードだけのときは、方式の不一致の文言に添え書きが付かないこと。"""
        returned, errors = self._connect("publickey", password="s3cret")

        self.assertFalse(returned)
        self.assertEqual(errors, [
            "認証失敗: 機器が、設定した認証方式（パスワード）を受け付けません。"
            "機器が受け付ける方式: publickey"])


if __name__ == "__main__":
    unittest.main()
