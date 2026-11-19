# -*- coding: utf-8 -*-
"""待受が一過性の受信エラーを読み捨てるたびに 1 行書かないことを確かめる。

何が起きていたか: 待受は 10054 などを読み捨てるたびに print で 1 行（約 140 バイト）
書いていた。凍結 exe では print が日ごとのログファイルへ行バッファで書かれるので、
断りの返事（server busy）を閉じたポートへ向かわせ続けるだけで、ログが際限なく伸びた。

直した後: 最初の 1 件はそのまま書き、以後は件数だけ数えて、前回書いてから
RECV_ERROR_LOG_INTERVAL 秒（60 秒）以上たったときに件数をまとめて 1 行書く。
待受は止まらない（今までどおり）。
"""
import contextlib
import io
import os
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from core.tftp_server import TFTPServer, OP_ERROR  # noqa: E402


class _ResettingListenerSocket:
    """待受ソケットの代わり。count 回 10054 を上げてから本物へ渡す"""

    def __init__(self, real, count, pause=0.0):
        self._real = real
        self._left = count
        self._pause = pause
        self._lock = threading.Lock()
        self.drained = threading.Event()

    def recvfrom(self, size):
        with self._lock:
            left = self._left
            if left > 0:
                self._left -= 1
        if left > 0:
            if self._pause:
                time.sleep(self._pause)
            raise ConnectionResetError(10054, "reset by peer")
        self.drained.set()
        return self._real.recvfrom(size)

    def __getattr__(self, name):
        return getattr(self._real, name)


class ListenerRecvErrorLogThrottleTest(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="nb-tftp-logthrottle-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.srv = TFTPServer(port=0, root_dir=self.root)
        self.srv.start()
        self.addCleanup(self.srv.stop)
        self.real = self.srv._sock
        # 停止の前に本物へ戻す（stop() は待受ソケットを閉じる）
        self.addCleanup(setattr, self.srv, "_sock", self.real)

    def _run(self, count, pause=0.0):
        fake = _ResettingListenerSocket(self.real, count, pause)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.srv._sock = fake
            self.assertTrue(fake.drained.wait(30), "待受が受信を続けていない")
        lines = [l for l in out.getvalue().splitlines() if l.startswith("[TFTP] listener:")]
        return lines

    def _assert_listener_alive(self):
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(c.close)
        c.settimeout(3)
        c.sendto(b"\x00\x01missing.bin\x00octet\x00", ("127.0.0.1", self.srv.port))
        reply, _ = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", reply[:4]), (OP_ERROR, 1))
        self.assertTrue(self.srv._running)

    def test_a_burst_writes_one_line(self):
        lines = self._run(1000)
        self.assertEqual(len(lines), 1, lines[:5])
        self.assertIn("ignoring receive error", lines[0])
        self._assert_listener_alive()

    def test_counts_are_summarised_after_the_interval(self):
        self.srv.RECV_ERROR_LOG_INTERVAL = 0.2
        total = 100
        started = time.monotonic()
        lines = self._run(total, pause=0.01)
        elapsed = time.monotonic() - started
        self.assertIn("ignoring receive error", lines[0])
        summaries = lines[1:]
        # 約 1 秒のあいだ 0.2 秒ごとに 1 行。1 件ごとではない
        self.assertGreaterEqual(len(summaries), 1, lines)
        self.assertLessEqual(len(summaries), int(elapsed / 0.2) + 1, lines)
        counts = []
        for line in summaries:
            m = re.search(r"ignored (\d+) more receive errors", line)
            self.assertIsNotNone(m, line)
            counts.append(int(m.group(1)))
        # まとめた件数は、最初の 1 件を除いた件数を超えない（最後の端数は次の機会まで持ち越す）
        self.assertLessEqual(sum(counts), total - 1)
        self.assertGreater(sum(counts), (total - 1) // 2)
        self._assert_listener_alive()


if __name__ == "__main__":
    unittest.main()
