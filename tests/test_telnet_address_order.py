# -*- coding: utf-8 -*-
"""Telnet の接続先が複数のアドレスに解決されるときの、試す順と打ち切りを検証する。

何が起きていたか。connect() が socket.create_connection へ名前をそのまま
渡していたので、localhost や A と AAAA の両方を持つ名前は OS の順（::1 が先）で
アドレスごとに最大 10 秒ずつ試していた。1.3.4 は IPv4 へすぐ繋いでいたので、
127.0.0.1 だけで待つ相手には 2 秒遅れ、両方が応答しないときは時間切れが
20 秒に伸びていた。また、接続待ちのうちにタブを閉じても、次のアドレスへの
新しい接続を始めていた。

IPv4 の結果があればそれだけを、無ければ IPv6 の結果を順に試すこと、閉じられた
後は次のアドレスへ進まないことを、getaddrinfo と create_connection を差し替えて
確かめる。ネットワークへは出ない。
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

V6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 23, 0, 0))
V6_B = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::2", 23, 0, 0))
V4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 23))
V4_B = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.51.100.1", 23))


class TelnetAddressOrderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _attempts(self, infos, conn=None, on_attempt=None):
        """getaddrinfo が infos を返すとき、create_connection へ渡された宛先の列"""
        conn = conn or TelnetConnection("dual.example.com", 23)
        errors = []
        conn.error_occurred.connect(errors.append)
        attempts = []

        def refused(address, *args, **kwargs):
            attempts.append(address[0])
            if on_attempt is not None:
                on_attempt(conn)
            raise socket.timeout("timed out")

        with mock.patch.object(telnet_connection.socket, "getaddrinfo",
                               return_value=list(infos)), \
                mock.patch.object(telnet_connection.socket, "create_connection",
                                  side_effect=refused):
            result = conn.connect()
        self.assertFalse(result)
        return attempts, errors

    def test_ipv4_only_tried_when_name_has_both_families(self):
        attempts, errors = self._attempts([V6, V4])
        self.assertEqual(attempts, ["192.0.2.1"])
        self.assertEqual(errors, ["接続タイムアウト: dual.example.com:23"])

    def test_ipv6_tried_when_name_has_no_ipv4(self):
        attempts, _ = self._attempts([V6])
        self.assertEqual(attempts, ["2001:db8::1"])

    def test_every_ipv4_address_tried_in_order(self):
        attempts, _ = self._attempts([V6, V4, V6_B, V4_B])
        self.assertEqual(attempts, ["192.0.2.1", "198.51.100.1"])

    def test_every_ipv6_address_tried_in_order_without_ipv4(self):
        attempts, _ = self._attempts([V6, V6_B])
        self.assertEqual(attempts, ["2001:db8::1", "2001:db8::2"])

    def test_ipv6_scope_kept_for_link_local_address(self):
        scoped = (socket.AF_INET6, socket.SOCK_STREAM, 6, "",
                  ("fe80::1", 23, 0, 3))
        attempts, _ = self._attempts([scoped])
        self.assertEqual(attempts, ["fe80::1%3"])

    def test_dispose_while_waiting_starts_no_next_address(self):
        attempts, errors = self._attempts(
            [V4, V4_B], on_attempt=lambda conn: conn.dispose())
        self.assertEqual(attempts, ["192.0.2.1"])
        self.assertEqual(errors, [])

    def test_name_resolution_failure_message_unchanged(self):
        conn = TelnetConnection("no-such-host.invalid", 23)
        errors = []
        conn.error_occurred.connect(errors.append)
        failure = socket.gaierror(11001, "getaddrinfo failed")
        with mock.patch.object(telnet_connection.socket, "getaddrinfo",
                               side_effect=failure):
            self.assertFalse(conn.connect())
        self.assertEqual(errors, ["接続エラー: [Errno 11001] getaddrinfo failed"])


if __name__ == "__main__":
    unittest.main()
