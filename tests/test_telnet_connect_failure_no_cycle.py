# -*- coding: utf-8 -*-
"""Telnet の接続でアドレスへの接続に失敗しても、循環参照を残さないことを検証する。

何が起きていたか。アドレスごとのループは失敗した例外をローカル変数 last_error に
持つので、例外 → traceback → connect() のフレーム → last_error の輪ができ、
TelnetConnection の Python 側の殻が参照カウントでは解放されず、次の循環 GC まで
残っていた（標準ライブラリの socket.create_connection は同じ理由で例外の一覧を
空にしている）。

拒否される 127.0.0.1 のポートへ実際に繋いで失敗させ、循環 GC を止めたまま参照を
捨てると殻が消えることを確かめる。後のアドレスで繋がった場合と、途中で閉じられた
場合は、connect() のフレームが失敗の例外を持ったまま終わらないことを確かめる。
"""
import gc
import os
import socket
import sys
import unittest
import weakref
from unittest import mock

sys.path.insert(0, "src")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from core import telnet_connection  # noqa: E402
from core.telnet_connection import TelnetConnection  # noqa: E402

V4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 23))
V4_B = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.51.100.1", 23))


def _refused_port():
    """待ち受けていない 127.0.0.1 のポート番号を返す（繋ぐと拒否される）。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def _connect_frame_locals(error):
    """error の traceback から connect() のフレームを探し、終わった時点のローカル変数を返す。"""
    tb = error.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_name == "connect":
            return tb.tb_frame.f_locals
        tb = tb.tb_next
    raise AssertionError("connect() のフレームが traceback に無い")


class TelnetConnectFailureNoCycleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_refused_connection_leaves_no_cycle(self):
        """拒否されて失敗したあと、参照を捨てれば循環 GC を待たずに殻が消えること。"""
        port = _refused_port()
        gc.collect()
        gc.disable()
        self.addCleanup(gc.enable)

        conn = TelnetConnection("127.0.0.1", port)
        errors = []
        conn.error_occurred.connect(errors.append)
        self.assertFalse(conn.connect())
        self.assertEqual(len(errors), 1, errors)
        conn.dispose()
        ref = weakref.ref(conn)
        del conn

        self.assertIsNone(ref(), "connect() の失敗が循環参照を残している")

    def _connect(self, infos, create):
        conn = TelnetConnection("dual.example.com", 23)
        self.addCleanup(conn.dispose)
        with mock.patch.object(telnet_connection.socket, "getaddrinfo",
                               return_value=list(infos)), \
                mock.patch.object(telnet_connection.socket,
                                  "create_connection", side_effect=create):
            result = conn.connect()
        return conn, result

    def test_success_after_a_failed_address_drops_the_error(self):
        """前のアドレスが失敗し後のアドレスで繋がっても、フレームが失敗の例外を持たないこと。"""
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(4)
        self.addCleanup(server.close)
        failure = ConnectionRefusedError(10061, "refused")

        def create(address, *args, **kwargs):
            if address[0] == "192.0.2.1":
                raise failure
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.addCleanup(sock.close)
            sock.connect(server.getsockname())
            return sock

        conn, result = self._connect([V4, V4_B], create)

        self.assertTrue(result)
        self.assertIsNone(_connect_frame_locals(failure).get("last_error"))

    def test_close_between_addresses_drops_the_error(self):
        """アドレスの間で閉じられて返るときも、フレームが失敗の例外を持たないこと。"""
        failure = ConnectionRefusedError(10061, "refused")
        holder = {}

        def create(address, *args, **kwargs):
            holder["conn"].dispose()
            raise failure

        conn = TelnetConnection("dual.example.com", 23)
        holder["conn"] = conn
        self.addCleanup(conn.dispose)
        with mock.patch.object(telnet_connection.socket, "getaddrinfo",
                               return_value=[V4, V4_B]), \
                mock.patch.object(telnet_connection.socket,
                                  "create_connection", side_effect=create):
            result = conn.connect()

        self.assertFalse(result)
        self.assertIsNone(_connect_frame_locals(failure).get("last_error"))


if __name__ == "__main__":
    unittest.main()
