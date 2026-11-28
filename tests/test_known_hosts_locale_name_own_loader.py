"""既定の文字コード（cp932）で保存した日本語名の行を、自前のローダでも同じ名前で読むことを検証する。

何が起きていたか。NetBelt が known_hosts へ足す行は text モード・既定の文字コード
（日本語の Windows では cp932）で書く。一方、自前のローダ（_iter_known_hosts_lines）
は行を UTF-8（errors="replace"）で読んでいた。known_hosts に cp932 として読めない
バイト（UTF-8 で書いたコメントやメモ）・BOM・paramiko が読めない行があると自前の
ローダへ回り、cp932 の日本語名は U+FFFD の列になって、その機器は毎回「未知」に
なった。鍵が変わっても TOFU が黙って受け入れて認証を送り、保存も成功するので
警告も出ず、違う鍵の行が溜まっていった。

どう直したか。行が UTF-8 として読めればそのまま読み、読めない行だけを、空白・
タブ・カンマで区切ったかたまりごとに「UTF-8 として読めれば UTF-8、読めなければ
既定の文字コード（errors="replace"）」で読む。UTF-8 として読めるかたまりの読み方は
今までと同じなので、今まで読めていた名前は変わらない。

テストの前提: どの環境（GitHub のランナーは cp1252）で流しても日本語の Windows と
同じ読み書きになるよう、文字コードを指定しないテキストの open（paramiko の読み込みと
NetBelt の追記）を cp932 にし、locale.getpreferredencoding も cp932 を返すようにする。
known_hosts は cp932・UTF-8 のバイト列を直接書いて作る。
"""
import builtins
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

HOST = "東京-sw"
OTHER_HOST = "大阪-sw"
COMMENT = "# 本社のコアルータ（2026-01 に交換）\r\n".encode("utf-8")


def _open_with_cp932_default(file, mode="r", buffering=-1, encoding=None,
                             *args, **kwargs):
    """文字コードを指定しないテキストの open を、日本語の Windows と同じ cp932 で開く"""
    if "b" not in mode and encoding is None:
        encoding = "cp932"
    return builtins.open(file, mode, buffering, encoding, *args, **kwargs)


class _RecordingServer(paramiko.ServerInterface):
    """届いた認証を記録し、必ず拒む。"""

    def __init__(self, log):
        self.log = log

    def get_allowed_auths(self, username):
        return "password"

    def check_auth_password(self, username, password):
        self.log.append((username, password))
        return paramiko.AUTH_FAILED


class _LocalSSHServer:
    """localhost のエフェメラルポートで待ち受ける paramiko サーバ。"""

    def __init__(self, key):
        self.key = key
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
                transport.start_server(server=_RecordingServer(self.auth_log))
            except Exception:
                pass

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass
        for transport in self.transports:
            transport.close()


class KnownHostsLocaleNameOwnLoaderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        cls.key_a = paramiko.ECDSAKey.generate()
        cls.key_b = paramiko.ECDSAKey.generate()
        cls.key_c = paramiko.ECDSAKey.generate()

    def setUp(self):
        from core import ssh_connection
        self.dir = Path(tempfile.mkdtemp(prefix="netbelt-khlocale-"))
        self.addCleanup(shutil.rmtree, str(self.dir), True)
        for patcher in (
                mock.patch("core.config_manager.app_data_dir",
                           return_value=self.dir),
                mock.patch.object(paramiko.hostkeys, "open",
                                  _open_with_cp932_default, create=True),
                mock.patch.object(ssh_connection, "open",
                                  _open_with_cp932_default, create=True),
                mock.patch("locale.getpreferredencoding",
                           return_value="cp932")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.known_hosts = self.dir / "known_hosts"

    def _line(self, name, key, note=""):
        text = "%s %s %s" % (name, key.get_name(), key.get_base64())
        return text + (" " + note if note else "") + "\r\n"

    def _layouts(self):
        """cp932 の 東京-sw の行と、自前のローダへ回る形の組み合わせ。"""
        mine = self._line(HOST, self.key_a).encode("cp932")
        other = self._line("192.0.2.1", self.key_c).encode("ascii")
        noted = self._line("192.0.2.1", self.key_c,
                           "本社コア（交換済み）").encode("utf-8")
        cert = ("@cert-authority *.example.com %s %s\r\n" % (
            self.key_c.get_name(), self.key_c.get_base64())).encode("ascii")
        return {
            "utf-8 comment + cp932 line": COMMENT + mine,
            "cp932 line + utf-8 comment": mine + COMMENT,
            "cp932 line + line with utf-8 note": mine + noted,
            "BOM + cp932 line": b"\xef\xbb\xbf" + other + mine,
            "@cert-authority line + cp932 line": cert + mine,
        }

    def _connect(self, presented_key, host=HOST):
        """presented_key の相手へ host で繋ぐ（名前解決は localhost へ向ける）。"""
        server = _LocalSSHServer(presented_key)
        self.addCleanup(server.close)
        real_port = server.port

        def to_local_server(client, hostname, port):
            return [(socket.AF_INET, ("127.0.0.1", real_port))]

        from core.ssh_connection import SSHConnection
        conn = SSHConnection(host, 22, "admin", password="s3cret")
        self.addCleanup(conn.deleteLater)
        errors, outputs = [], []
        conn.error_occurred.connect(errors.append)
        conn.output_received.connect(outputs.append)
        with mock.patch.object(paramiko.SSHClient, "_families_and_addresses",
                               to_local_server):
            returned = conn.connect()
        conn.dispose()
        return returned, errors, list(server.auth_log), outputs

    def _load(self, data):
        from core.ssh_connection import load_known_hosts
        self.known_hosts.write_bytes(data)
        keys = paramiko.HostKeys()
        load_known_hosts(keys, self.known_hosts)
        return keys

    # --- 照合（偽の SSH サーバーへ実際に繋ぐ） ---

    def test_changed_key_is_refused(self):
        """保存済みの鍵と違う相手（鍵 B）へ認証を送らず、ファイルも書き換えないこと。"""
        for title, data in self._layouts().items():
            with self.subTest(title):
                self.known_hosts.write_bytes(data)
                returned, errors, auth, _ = self._connect(self.key_b)
                self.assertFalse(returned)
                self.assertEqual(auth, [],
                                 "保存済みの鍵と違う相手へ認証が届いている")
                self.assertTrue(
                    any("ホストキーが変更されています" in e for e in errors),
                    errors)
                self.assertEqual(self.known_hosts.read_bytes(), data)

    def test_saved_key_is_verified_and_nothing_is_written(self):
        """保存済みの鍵 A の相手には認証へ進み、同じ行を足さないこと。"""
        for title, data in self._layouts().items():
            with self.subTest(title):
                self.known_hosts.write_bytes(data)
                _, errors, auth, _ = self._connect(self.key_a)
                self.assertEqual(auth, [("admin", "s3cret")], errors)
                self.assertEqual(self.known_hosts.read_bytes(), data,
                                 "既知の機器なのに行が足された")

    def test_first_contact_then_same_key_then_changed_key(self):
        """UTF-8 のコメントがあるファイルで、初回 → 同じ鍵 → 違う鍵の流れ。"""
        start = COMMENT + self._line("192.0.2.1", self.key_c).encode("ascii")
        self.known_hosts.write_bytes(start)
        self._connect(self.key_a)
        saved = self.known_hosts.read_bytes()
        self.assertEqual(saved,
                         start + self._line(HOST, self.key_a).encode("cp932"))
        self._connect(self.key_a)
        self.assertEqual(self.known_hosts.read_bytes(), saved,
                         "同じ鍵の 2 回目で行が増えた")
        returned, errors, auth, _ = self._connect(self.key_b)
        self.assertFalse(returned)
        self.assertEqual(auth, [])
        self.assertTrue(
            any("ホストキーが変更されています" in e for e in errors), errors)
        self.assertEqual(self.known_hosts.read_bytes(), saved)

    def test_conflict_check_before_saving_sees_the_name(self):
        """保存直前の食い違いの確認も、cp932 の名前を同じ名前として見ること。"""
        from core.ssh_connection import HostKeyMismatchError, _TofuHostKeyPolicy
        self.known_hosts.write_bytes(
            self._line(HOST, self.key_a).encode("cp932") + COMMENT)
        client = paramiko.SSHClient()
        self.addCleanup(client.close)
        with self.assertRaises(HostKeyMismatchError):
            _TofuHostKeyPolicy(self.known_hosts).missing_host_key(
                client, HOST, self.key_b)

    def test_unreadable_line_naming_the_host_stops_the_connection(self):
        """この機器を指す読めない行（@revoked）があれば、接続を中止すること。"""
        self.known_hosts.write_bytes(
            ("@revoked " + self._line(HOST, self.key_a)).encode("cp932"))
        returned, errors, auth, _ = self._connect(self.key_a)
        self.assertFalse(returned)
        self.assertEqual(auth, [])
        self.assertTrue(any("読めない行" in e for e in errors), errors)

    def test_other_hosts_cp932_line_is_not_used_for_this_host(self):
        """別の機器（大阪-sw）の cp932 の行を、東京-sw の行として読まないこと。"""
        data = COMMENT + self._line(OTHER_HOST, self.key_a).encode("cp932")
        self.known_hosts.write_bytes(data)
        returned, errors, auth, _ = self._connect(self.key_b)
        # 東京-sw は初回なので受け入れて認証へ進み、鍵 B の行が足される
        self.assertEqual(auth, [("admin", "s3cret")], errors)
        self.assertEqual(self.known_hosts.read_bytes(),
                         data + self._line(HOST, self.key_b).encode("cp932"))

    # --- 読み方（load_known_hosts） ---

    def test_utf8_name_keeps_matching_next_to_non_utf8_bytes(self):
        """これまで読めていた UTF-8 の名前が、同じ行の cp932 のせいで読めなくならないこと。"""
        tail = " %s %s" % (self.key_a.get_name(), self.key_a.get_base64())
        cases = {
            "utf-8 name + cp932 note": HOST.encode("utf-8")
            + tail.encode("ascii") + " 予備機\r\n".encode("cp932"),
            "utf-8 name and cp932 name in one comma list":
            HOST.encode("utf-8") + b"," + OTHER_HOST.encode("cp932")
            + tail.encode("ascii") + b"\r\n",
        }
        # 欄の区切りがタブの行でも、名前のかたまりを分けて読むこと
        cases["utf-8 name + cp932 note, TAB-separated"] = (
            HOST.encode("utf-8") + b"\t"
            + self.key_a.get_name().encode("ascii") + b"\t"
            + self.key_a.get_base64().encode("ascii") + b"\t"
            + "予備機".encode("cp932") + b"\r\n")
        for title, data in cases.items():
            with self.subTest(title):
                keys = self._load(COMMENT + data)
                self.assertIsNotNone(keys.lookup(HOST),
                                     "UTF-8 の名前が読めなくなった")
                if "comma" in title:
                    self.assertIsNotNone(keys.lookup(OTHER_HOST))

    def test_chunk_readable_in_neither_encoding_does_not_break_loading(self):
        """UTF-8 でも既定の文字コードでも読めないかたまりがあっても、読み込みが例外にならないこと。"""
        # EUC-JP の「大阪」は UTF-8 としても cp932 としても読めない
        data = (self._line("192.0.2.1", self.key_c).encode("ascii")
                + self._line("192.0.2.2", self.key_a).encode("ascii")[:-2]
                + b" " + "大阪".encode("euc_jp") + b"\r\n")
        keys = self._load(data)
        self.assertIsNotNone(keys.lookup("192.0.2.1"))
        self.assertIsNotNone(keys.lookup("192.0.2.2"))

    def test_ascii_and_utf8_and_cp932_only_files_read_the_names(self):
        """ASCII の名前・UTF-8 だけのファイル・cp932 だけのファイルの名前を読むこと。"""
        cases = {
            "ascii names": (self._line("192.0.2.1", self.key_a)
                            + self._line("sw1.example.com", self.key_c)
                            ).encode("ascii"),
            "utf-8 only file": COMMENT + self._line(HOST, self.key_a)
            .encode("utf-8"),
            "cp932 only file": self._line(HOST, self.key_a).encode("cp932"),
        }
        expected = {
            "ascii names": ["192.0.2.1", "sw1.example.com"],
            "utf-8 only file": [HOST],
            "cp932 only file": [HOST],
        }
        for title, data in cases.items():
            with self.subTest(title):
                keys = self._load(data)
                self.assertEqual(sorted(keys.keys()), sorted(expected[title]))

    def test_other_hosts_line_is_not_read_as_this_host(self):
        """cp932 の 大阪-sw の行だけのファイルで、東京-sw の鍵が見つからないこと。"""
        keys = self._load(COMMENT
                          + self._line(OTHER_HOST, self.key_a).encode("cp932"))
        self.assertIsNone(keys.lookup(HOST))
        self.assertIsNotNone(keys.lookup(OTHER_HOST))

    def test_unknown_default_encoding_falls_back_to_replacement(self):
        """既定の文字コードの名前を Python が知らないときも、読み込みが例外にならないこと。"""
        data = (COMMENT + self._line(HOST, self.key_a).encode("cp932")
                + self._line("192.0.2.1", self.key_c).encode("ascii"))
        with mock.patch("locale.getpreferredencoding",
                        return_value="no-such-codec-for-netbelt"):
            keys = self._load(data)
        self.assertIsNotNone(keys.lookup("192.0.2.1"))
        self.assertIsNone(keys.lookup(HOST))


if __name__ == "__main__":
    unittest.main()
