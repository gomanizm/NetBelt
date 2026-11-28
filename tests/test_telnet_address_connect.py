# -*- coding: utf-8 -*-
"""Telnet の接続先が複数のアドレスに解決されるとき、繋がった側の流れを検証する。

test_telnet_address_order.py は、どのアドレスも繋がらない場合の試す順を見る。
ここでは、最初に繋がったアドレスで止まりそのソケットを使うこと、拒否された
アドレスの次で繋がれば成功になること、全部失敗したときは最後の失敗で文言が
決まること、どのアドレスも 10 秒で打ち切ること、名前解決の待ちのうちに閉じ
られたら 1 つ目のアドレスへも繋ぎに行かないことを確かめる。

getaddrinfo と create_connection を差し替えるのでネットワークへは出ない。
繋がる側は 127.0.0.1 の受け口（ポートは OS 任せ）へ数値アドレスで直接繋ぐ
（本物の create_connection は差し替えた getaddrinfo を引いて文書用の
アドレスへ繋ぎに行ってしまうので使わない）。
"""
import os
import socket
import sys
import unittest
from unittest import mock

sys.path.insert(0, "src")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from core import telnet_connection  # noqa: E402
from core.telnet_connection import TelnetConnection  # noqa: E402

V4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 23))
V4_B = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.51.100.1", 23))

OK = "ok"


class TelnetAddressConnectTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(4)
        self.addCleanup(self.server.close)

    def _connect(self, infos, outcomes):
        """outcomes: 宛先 -> 投げる例外、または OK（受け口へ繋いだソケットを返す）"""
        conn = TelnetConnection("dual.example.com", 23)
        self.addCleanup(conn.dispose)
        errors = []
        conn.error_occurred.connect(errors.append)
        attempts = []
        timeouts = []
        returned = []
        port = self.server.getsockname()[1]

        def create(address, *args, **kwargs):
            attempts.append(address[0])
            timeouts.append(kwargs.get("timeout", args[0] if args else None))
            outcome = outcomes[address[0]]
            if outcome == OK:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.addCleanup(sock.close)
                sock.settimeout(3)
                sock.connect(("127.0.0.1", port))
                returned.append(sock)
                return sock
            raise outcome

        with mock.patch.object(telnet_connection.socket, "getaddrinfo",
                               return_value=list(infos)), \
                mock.patch.object(telnet_connection.socket, "create_connection",
                                  side_effect=create):
            result = conn.connect()
        return conn, result, attempts, errors, timeouts, returned

    def test_stops_at_first_address_that_connects(self):
        conn, result, attempts, errors, _, returned = self._connect(
            [V4, V4_B], {"192.0.2.1": OK, "198.51.100.1": OK})
        self.assertTrue(result)
        self.assertEqual(attempts, ["192.0.2.1"])
        self.assertEqual(len(returned), 1)
        self.assertIs(conn.socket, returned[0])
        self.assertEqual(errors, [])

    def test_refused_address_falls_through_to_next_that_connects(self):
        refused = ConnectionRefusedError(10061, "refused")
        conn, result, attempts, errors, _, returned = self._connect(
            [V4, V4_B], {"192.0.2.1": refused, "198.51.100.1": OK})
        self.assertTrue(result)
        self.assertTrue(conn.is_connected)
        self.assertEqual(attempts, ["192.0.2.1", "198.51.100.1"])
        self.assertIs(conn.socket, returned[0])
        self.assertEqual(errors, [])

    def test_last_error_decides_the_message(self):
        refused = ConnectionRefusedError(10061, "refused")
        _, result, _, errors, _, _ = self._connect(
            [V4, V4_B], {"192.0.2.1": refused,
                         "198.51.100.1": socket.timeout("timed out")})
        self.assertFalse(result)
        self.assertEqual(errors, ["接続タイムアウト: dual.example.com:23"])

    def test_each_address_waits_ten_seconds(self):
        _, result, _, _, timeouts, _ = self._connect(
            [V4, V4_B], {"192.0.2.1": socket.timeout("timed out"),
                         "198.51.100.1": socket.timeout("timed out")})
        self.assertFalse(result)
        self.assertEqual(timeouts, [10, 10])

    def test_dispose_during_name_resolution_starts_no_connection(self):
        conn = TelnetConnection("dual.example.com", 23)
        errors = []
        conn.error_occurred.connect(errors.append)
        attempts = []

        def resolve_then_dispose(*args, **kwargs):
            # 名前解決を待っている間にタブが閉じられた
            conn.dispose()
            return [V4]

        def create(address, *args, **kwargs):
            attempts.append(address[0])
            raise socket.timeout("timed out")

        with mock.patch.object(telnet_connection.socket, "getaddrinfo",
                               side_effect=resolve_then_dispose), \
                mock.patch.object(telnet_connection.socket, "create_connection",
                                  side_effect=create):
            self.assertFalse(conn.connect())
        self.assertEqual(attempts, [])
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
