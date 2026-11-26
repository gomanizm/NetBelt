# -*- coding: utf-8 -*-
"""認証に失敗して一時的に外れている制御接続も、接続数の上限に数えることを検証する。

pyftpdlib は誤ったログインを受けた制御接続を auth_failed_timeout（3 秒）の
あいだ socket_map から外す（ソケットは開いたまま）。上限（max_cons）の判定は
socket_map の件数だけを見ていたので、外れているあいだに足された接続は
上限を超えても受け付けられ、3 秒後に外れていた接続が一斉に戻ると
select の fd が上限を超えた（Windows では 512 本を超えて ValueError になり、
待ち受けが止まる）。認証の要らない経路で、誰でも待ち受けを止められた。
ここでは max_cons を小さく差し替えて、その数え方を確かめる。
"""
import os
import re
import socket
import sys
import tempfile
import time
import unittest
import unittest.mock

sys.path.insert(0, "src")

MAX_CONS = 6          # 待ち受け 1 + 制御接続 5 本まで
USER = "netbelt"
PASSWORD = "secret-pass"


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


class FtpAuthFailedCountedInMaxConsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from core import ftp_server
        for patch in (
                unittest.mock.patch(
                    "core.firewall.ensure_inbound_allow",
                    return_value=(True, "test stub")),
                unittest.mock.patch.object(
                    ftp_server._ExclusiveFTPServer, "max_cons", MAX_CONS)):
            patch.start()
            self.addCleanup(patch.stop)
        self.root = tempfile.mkdtemp(prefix="netbelt-ftp-maxcons-")
        self.socks = []
        self.addCleanup(self._close_all)
        m = ftp_server.FTPServerManager()
        self.addCleanup(m.stop)
        self.assertTrue(m.start(port=0, root_dir=self.root, username=USER,
                                password=PASSWORD, anonymous=False))
        self.manager = m
        self.server = m._server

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

    def _map_size(self):
        return len(list(self.server.ioloop.socket_map.values()))

    def _login(self, sock, password=PASSWORD):
        sock.sendall(("USER %s\r\n" % USER).encode())
        self.assertTrue(_read_reply(sock).startswith("331"))
        sock.sendall(("PASS %s\r\n" % password).encode())

    def test_connections_beyond_the_limit_are_refused_while_failed_logins_wait(self):
        parked = []
        for _ in range(MAX_CONS - 1):
            s, banner = self._connect()
            self.assertTrue(banner.startswith("220"), banner)
            parked.append(s)
        for s in parked:
            self._login(s, password="wrong-pass")
        # 誤ったログインの制御接続は socket_map から外れる（待ち受けだけが残る）
        self.assertTrue(_wait(self.app, lambda: self._map_size() == 1),
                        "認証に失敗した接続が socket_map から外れない")

        # 外れている接続も数えるので、上限は埋まっている
        for _ in range(3):
            _s, reply = self._connect()
            self.assertTrue(reply.startswith("421"),
                            "上限を超えた接続が受け付けられた: %r" % reply)

        # 外れていた接続が戻っても、上限を超えない
        for s in parked:
            self.assertTrue(_read_reply(s).startswith("530"))
        self.assertLessEqual(self._map_size(), MAX_CONS)
        self.assertTrue(self.manager._thread.is_alive())
        self.assertTrue(self.manager.is_running)

        # 切断すれば枠が戻り、正規のログインが通る
        for s in parked:
            s.close()
        self.assertTrue(_wait(self.app, lambda: not self.server.ip_map),
                        "切断した接続が ip_map に残っている")
        s, banner = self._connect()
        self.assertTrue(banner.startswith("220"), banner)
        self._login(s)
        self.assertTrue(_read_reply(s).startswith("230"))

    def test_logged_in_and_closed_connections_are_counted_correctly(self):
        first = []
        for _ in range(MAX_CONS - 1):
            s, banner = self._connect()
            self.assertTrue(banner.startswith("220"), banner)
            first.append(s)
        for s in first[:2]:
            self._login(s)
            self.assertTrue(_read_reply(s).startswith("230"))
        # 上限ちょうどまでは断られず、超えた 1 本だけが断られる
        _s, reply = self._connect()
        self.assertTrue(reply.startswith("421"), reply)

        for s in first:
            s.close()
        self.assertTrue(_wait(self.app, lambda: not self.server.ip_map))
        # 切断のあとは枠が戻る
        for _ in range(MAX_CONS - 1):
            _s, banner = self._connect()
            self.assertTrue(banner.startswith("220"), banner)

    def test_connections_within_the_limit_are_accepted_while_failed_logins_wait(self):
        # 外れている接続を数え過ぎない: 上限に余裕があれば受け付ける
        parked = []
        for _ in range(3):
            s, banner = self._connect()
            self.assertTrue(banner.startswith("220"), banner)
            parked.append(s)
        for s in parked:
            self._login(s, password="wrong-pass")
        self.assertTrue(_wait(self.app, lambda: self._map_size() == 1),
                        "認証に失敗した接続が socket_map から外れない")
        # 外れている 3 本と合わせて 5 本までは受け付け、6 本目だけを断る
        replies = [self._connect()[1][:3] for _ in range(3)]
        self.assertEqual(replies, ["220", "220", "421"])

    def test_open_data_connection_does_not_hide_parked_connections(self):
        # データ接続は制御接続として数えない（数えると、開いているデータ接続の
        # 本数だけ外れている制御接続を数え落とし、上限を超えて受け付ける）。
        # 認証済みの 1 本が PASV のデータ接続を開いたままにする
        # （socket_map は 待ち受け + 制御 1 + データ接続 1 = 3 件）
        c, banner = self._connect()
        self.assertTrue(banner.startswith("220"), banner)
        self._login(c)
        self.assertTrue(_read_reply(c).startswith("230"))
        c.sendall(b"PASV\r\n")
        reply = _read_reply(c)
        self.assertTrue(reply.startswith("227"), reply)
        nums = re.search(r"\((\d+),(\d+),(\d+),(\d+),(\d+),(\d+)\)", reply).groups()
        data = socket.create_connection(
            ("127.0.0.1", int(nums[4]) * 256 + int(nums[5])), timeout=5)
        self.socks.append(data)
        from pyftpdlib.handlers import DTPHandler
        self.assertTrue(_wait(self.app, lambda: any(
            isinstance(h, DTPHandler)
            for h in list(self.server.ioloop.socket_map.values()))),
            "データ接続が socket_map に入らない")
        self.assertEqual(self._map_size(), 3)

        parked = []
        for _ in range(2):
            s, banner = self._connect()
            self.assertTrue(banner.startswith("220"), banner)
            parked.append(s)
        for s in parked:
            self._login(s, password="wrong-pass")
        self.assertTrue(_wait(self.app, lambda: self._map_size() == 3),
                        "認証に失敗した接続が socket_map から外れない")
        # 待ち受け 1 + 制御 1 + データ 1 + 外れている 2 = 5。あと 1 本だけ受け付ける
        replies = [self._connect()[1][:3] for _ in range(2)]
        self.assertEqual(replies, ["220", "421"])

    def test_falls_back_to_socket_map_count_when_ip_map_is_unusable(self):
        # pyftpdlib の内部（ip_map）の形が変わっても、例外で待ち受けを止めない
        expected = len(self.server.ioloop.socket_map)
        for broken in (object(), None):
            with unittest.mock.patch.object(self.server, "ip_map", broken):
                self.assertEqual(self.server._map_len(), expected)

    def test_falls_back_when_ip_map_is_missing_or_shorter_than_the_handlers(self):
        # 制御接続を 2 本張った状態（socket_map は待ち受けと合わせて 3 件）で、
        # ip_map が無い・制御接続より少ない形なら socket_map の件数へ戻る。
        # 差し替えている間は接続を開いたままにする（閉じると差し替え後の
        # ip_map から外そうとして、戻した ip_map に件数が残る）
        for _ in range(2):
            _s, banner = self._connect()
            self.assertTrue(banner.startswith("220"), banner)
        self.assertTrue(_wait(self.app, lambda: self._map_size() == 3))
        saved = self.server.ip_map
        del self.server.ip_map                  # 属性そのものが無い
        try:
            self.assertEqual(self.server._map_len(), 3)
        finally:
            self.server.ip_map = saved
        for shorter in ([], {"127.0.0.1": 2}):  # 制御接続より少ない
            with unittest.mock.patch.object(self.server, "ip_map", shorter):
                self.assertEqual(self.server._map_len(), 3)


if __name__ == "__main__":
    unittest.main()
