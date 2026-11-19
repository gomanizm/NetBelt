# -*- coding: utf-8 -*-
"""TCP の Syslog 受信で、既存のテストが守っていなかった 2 つの振る舞いを確認する。

1. 完全なメッセージを切り出すたびに、無通信の時計を戻すこと。
   送信の区切りが毎回「前の行の終わり＋次の行の頭」に来る送り手では、受信
   バッファが空にならないので、「新しい 1 件の受信が始まった」ときの時計の
   戻しは働かない。切り出しのたびに戻さないと、送り続けているのに無通信の
   上限で切られる。改行区切りと octet-counting（RFC 6587）の両方を見る。
   既存のテストは毎回バッファが空になる送り方だけだったので、この戻しを
   外しても通っていた。

2. 受付のスレッドが例外で終わったら、繋がっていた接続のスレッドも畳むこと。
   畳まないと、パネルが「停止中」になった後も古い接続からの受信が一覧に
   入り続ける。既存のテストは受信中の印と stopped の送出だけを見ていた。
"""
import builtins
import contextlib
import os
import socket
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, "src")


class _ReceiverTestBase(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        cls.app.processEvents()
        cls._keep.clear()

    def setUp(self):
        from core.syslog_receiver import SyslogReceiver
        self.recv = SyslogReceiver()
        self._keep.append(self.recv)
        self.seen = []
        self.recv.message_received.connect(self.seen.append)
        self.addCleanup(self.recv.stop)

    def _pump(self, seconds, predicate=None):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate is not None and predicate():
                return True
            time.sleep(0.02)
        return bool(predicate is not None and predicate())

    def _client(self, port):
        c = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.addCleanup(c.close)
        return c

    def _count(self, word):
        return sum(1 for m in self.seen if word in m.message)


class SyslogTcpSplitSendsKeepConnectionTest(_ReceiverTestBase):
    IDLE = 1.5
    COUNT = 25
    INTERVAL = 0.2

    def _send_split_across_lines(self, octet_counted):
        """毎回の送信を「前の行の終わり＋次の行の頭」で終えて送り続ける。

        送り終えるまでに、無通信の上限の数倍の時間がかかる。
        """
        self.recv.tcp_idle_timeout_seconds = self.IDLE
        self.assertTrue(self.recv.start_protocol("TCP", 0))
        c = self._client(self.recv.active_port("TCP"))
        frames = []
        for i in range(self.COUNT):
            body = b"<134>Sep  9 10:00:00 host split %02d" % i
            frames.append(b"%d %s" % (len(body), body) if octet_counted
                          else body + b"\n")
        # 各件を途中で 2 つに割り、「前の件の後半＋次の件の前半」を 1 回で送る。
        # 区切りが毎回件の途中に来るので、受信バッファは一度も空にならない
        mid = len(frames[0]) // 2
        chunks = [frames[0][:mid]]
        chunks += [frames[i][mid:] + frames[i + 1][:mid]
                   for i in range(self.COUNT - 1)]
        chunks.append(frames[-1][mid:])
        started = time.monotonic()
        for chunk in chunks:
            try:
                c.sendall(chunk)
            except OSError as e:
                self.fail("送り続けている接続が %.1f 秒で切られた: %s"
                          % (time.monotonic() - started, e))
            self._pump(self.INTERVAL)
        self.assertGreater(time.monotonic() - started, self.IDLE * 3,
                           "無通信の上限より長く送り続ける前提が崩れた")
        self._pump(3.0, lambda: self._count("split") == self.COUNT)
        self.assertEqual(self._count("split"), self.COUNT,
                         "送り続けている接続の行が全件届いていない")

    def test_newline_framed_sends_split_mid_line_are_not_cut_by_idle(self):
        self._send_split_across_lines(octet_counted=False)

    def test_octet_counted_sends_split_mid_frame_are_not_cut_by_idle(self):
        self._send_split_across_lines(octet_counted=True)


class SyslogTcpAcceptDeathStopsClientsTest(_ReceiverTestBase):
    def test_connected_clients_stop_after_the_accept_thread_dies(self):
        """受付のスレッドが例外で終わると、繋がっていた接続も数秒で畳まれること。"""
        self.recv.max_tcp_connections = 1
        self.assertTrue(self.recv.start_protocol("TCP", 0))
        port = self.recv.active_port("TCP")
        a = self._client(port)
        a.sendall(b"<134>Sep  9 10:00:00 host before-death\n")
        self.assertTrue(self._pump(5.0, lambda: self._count("before-death")),
                        "接続が受信できる前提が崩れた")

        accept_thread = self.recv._servers["TCP"]["thread"]
        real_print = builtins.print

        def failing_print(*args, **kwargs):
            # 受付のスレッドでだけ print が失敗する（ログの保存先が満杯など）
            if threading.current_thread() is accept_thread:
                raise OSError(28, "No space left on device")
            return real_print(*args, **kwargs)

        with mock.patch("builtins.print", failing_print):
            # 上限を超えた接続を断るときの print が失敗し、受付のスレッドが終わる
            self._client(port)
            self.assertTrue(self._pump(5.0, lambda: not accept_thread.is_alive()),
                            "受付のスレッドが例外で終わる前提が崩れた")
        self.assertFalse(self.recv.is_protocol_running("TCP"))

        self.assertTrue(self._pump(
            5.0, lambda: not any(t.is_alive() for t in self.recv.tcp_clients)),
            "受付のスレッドが終わった後も、接続のスレッドが動き続けている")
        with contextlib.suppress(OSError):
            a.sendall(b"<134>Sep  9 10:00:00 host after-death\n")
        self._pump(1.5)
        self.assertEqual(self._count("after-death"), 0,
                         "停止した後に古い接続から送った行が配信された")


if __name__ == "__main__":
    unittest.main()
