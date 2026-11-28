# -*- coding: utf-8 -*-
"""RRQ の ACK 待ちが、一過性の受信エラー（WinError 10054 など）が続くあいだも、
締切・確立前の上限・停止要求を見ることを確かめる。

何が起きていたか: _send_and_wait_ack は、一過性の受信エラーを素の continue で
読み捨てていた。締切と停止要求は socket.timeout の分岐でしか見ないので、エラーが
ソケットの待ち（最長 1 秒）より短い間隔で続くあいだ、再送もタイムアウトも確立前の
上限も停止も働かず、ワーカー枠と読み出し中のファイルを握り続けた。停止の後も
転送スレッドが残り、次の起動を「前回の停止が完了していません」で断り続けた。

一過性のエラーでは転送を終えない（1.3.5 の意図）ことも併せて確かめる。

確かめ方: 127.0.0.1 のみ。転送スレッドが作るソケットの recvfrom を、0.1 秒ごとに
ConnectionResetError(10054) を上げるものへ差し替える（待受と、テストのクライアントの
ソケットはそのまま）。
"""
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from core import tftp_server  # noqa: E402
from core.tftp_server import (  # noqa: E402
    TFTPServer, TFTPServerManager, OP_ACK, OP_DATA, OP_OACK)

_real_socket = socket.socket


class _ResettingSocket(_real_socket):
    """転送スレッドの中で作られたソケットだけ、active のあいだ recvfrom が 10054 を上げる"""

    active = False      # True のあいだ上げ続ける
    limit = None        # 数なら、各ソケットでその回数だけ上げて後は本物

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._in_worker = threading.current_thread() is not threading.main_thread()
        self._raised = 0

    def recvfrom(self, *args):
        cls = type(self)
        if (self._in_worker and cls.active
                and (cls.limit is None or self._raised < cls.limit)):
            self._raised += 1
            time.sleep(0.1)
            raise ConnectionResetError(10054, "reset by peer")
        return super().recvfrom(*args)


def _req(op, filename, **opts):
    pkt = struct.pack("!H", op) + filename.encode() + b"\x00octet\x00"
    for k, v in opts.items():
        pkt += k.encode() + b"\x00" + str(v).encode() + b"\x00"
    return pkt


class _Base(unittest.TestCase):
    CAP = 2.0           # 確立前の上限（秒）
    TIMEOUT = 0.5       # 1 回の待ち（秒）。再送 5 回で timeout x 6 = 3 秒

    def setUp(self):
        _ResettingSocket.active = False
        _ResettingSocket.limit = None
        patcher = mock.patch.object(tftp_server.socket, "socket", _ResettingSocket)
        patcher.start()
        self.addCleanup(patcher.stop)
        # 失敗したときに転送スレッドを回り続けさせない（後片付けで流れを止める）
        self.addCleanup(setattr, _ResettingSocket, "active", False)
        self.root = tempfile.mkdtemp(prefix="nb-tftp-resetstream-")
        self.addCleanup(shutil.rmtree, self.root, True)
        with open(os.path.join(self.root, "r.bin"), "wb") as f:
            f.write(b"R" * 700)

    def _client(self):
        c = _real_socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(c.close)
        c.settimeout(3)
        return c


class RrqResetStreamDeadlineTest(_Base):

    def setUp(self):
        super().setUp()
        self.events = []
        self.srv = TFTPServer(port=0, root_dir=self.root,
                              on_event=lambda *a: self.events.append(a))
        self.srv.ESTABLISH_WAIT_MAX_SECONDS = self.CAP
        self.srv._timeout = self.TIMEOUT
        self.srv.start()
        self.addCleanup(self.srv.stop)
        self.port = self.srv.port

    def _wait_workers_gone(self, limit):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            with self.srv._workers_lock:
                if not self.srv._workers:
                    return True
            time.sleep(0.05)
        return False

    def test_oack_wait_ends_at_the_establish_cap_while_resets_keep_coming(self):
        _ResettingSocket.active = True
        c = self._client()
        c.sendto(_req(1, "r.bin", timeout=255), ("127.0.0.1", self.port))
        reply, _ = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!H", reply[:2])[0], OP_OACK)
        self.assertTrue(self._wait_workers_gone(self.CAP + 3),
                        "10054 が続くあいだ、確立前の RRQ が上限を過ぎても枠を握っている")
        self.assertEqual([e for e in self.events if e[0] == "protocol_error"], [])

    def test_plain_rrq_ends_when_retries_run_out_while_resets_keep_coming(self):
        _ResettingSocket.active = True
        c = self._client()
        c.sendto(_req(1, "r.bin"), ("127.0.0.1", self.port))
        reply, _ = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", reply[:4]), (OP_DATA, 1))
        self.assertTrue(self._wait_workers_gone(self.TIMEOUT * 6 + 3),
                        "10054 が続くあいだ、オプション無しの RRQ が終わらない")
        # 未確立なので何も通知しない（孤児として撤退）
        self.assertEqual([e for e in self.events if e[0] == "protocol_error"], [])

    def test_established_rrq_times_out_while_resets_keep_coming(self):
        c = self._client()
        c.sendto(_req(1, "r.bin"), ("127.0.0.1", self.port))
        data1, worker = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", data1[:4]), (OP_DATA, 1))
        c.sendto(struct.pack("!HH", OP_ACK, 1), worker)
        data2, _ = c.recvfrom(1024)
        while struct.unpack("!HH", data2[:4]) == (OP_DATA, 1):   # 再送された 1 番
            data2, _ = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", data2[:4]), (OP_DATA, 2))
        # 確立後。2 番に ACK せず、10054 を流し続ける
        _ResettingSocket.active = True
        started = time.monotonic()
        self.assertTrue(self._wait_workers_gone(self.TIMEOUT * 6 + 3),
                        "10054 が続くあいだ、確立後の RRQ が timeout x (再送回数+1) で終わらない")
        self.assertLess(time.monotonic() - started, self.TIMEOUT * 6 + 3)
        reasons = [e[2][1] for e in self.events if e[0] == "protocol_error"]
        self.assertEqual(reasons, ["ダウンロードがタイムアウト"])

    def test_a_few_resets_do_not_end_the_transfer(self):
        _ResettingSocket.active = True
        _ResettingSocket.limit = 3
        c = self._client()
        c.sendto(_req(1, "r.bin"), ("127.0.0.1", self.port))
        data1, worker = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", data1[:4]), (OP_DATA, 1))
        c.sendto(struct.pack("!HH", OP_ACK, 1), worker)
        data2, _ = c.recvfrom(1024)
        while struct.unpack("!HH", data2[:4]) == (OP_DATA, 1):
            data2, _ = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", data2[:4]), (OP_DATA, 2))
        c.sendto(struct.pack("!HH", OP_ACK, 2), worker)
        self.assertTrue(self._wait_workers_gone(5.0))
        kinds = [e[0] for e in self.events]
        self.assertIn("transfer_complete", kinds)
        self.assertNotIn("protocol_error", kinds)


class StopDuringResetStreamTest(_Base):
    """停止要求に応じ、停止の後に起動し直せること（マネージャー経由）"""

    def _start(self, m):
        self.assertTrue(m.start(port=0, root_dir=self.root))
        m._srv.ESTABLISH_WAIT_MAX_SECONDS = 30.0
        m._srv._timeout = 2.0
        return m._srv.port

    def _check(self, request, ack_block_1=False):
        m = TFTPServerManager()
        errors = []
        m.error_occurred.connect(errors.append)
        self.addCleanup(m.stop)
        port = self._start(m)
        c = self._client()
        c.sendto(request, ("127.0.0.1", port))
        reply, worker = c.recvfrom(1024)
        if ack_block_1:
            self.assertEqual(struct.unpack("!HH", reply[:4]), (OP_DATA, 1))
            c.sendto(struct.pack("!HH", OP_ACK, 1), worker)
            reply, _ = c.recvfrom(1024)
            while struct.unpack("!HH", reply[:4]) == (OP_DATA, 1):
                reply, _ = c.recvfrom(1024)
            self.assertEqual(struct.unpack("!HH", reply[:4]), (OP_DATA, 2))
        _ResettingSocket.active = True
        # いま入っている本物の受信の待ち（最長 1 秒）を抜けて、流れの中に入るまで待つ
        time.sleep(1.5)
        started = time.monotonic()
        m.stop()
        self.assertLess(time.monotonic() - started, 1.5,
                        "10054 が続くあいだ、停止要求に応じない")
        self.assertIsNone(m._stopped_srv, "停止の後も転送スレッドが残っている")
        self.assertTrue(m.start(port=0, root_dir=self.root),
                        "停止の後に起動し直せない: %r" % errors)

    def test_stop_during_oack_wait(self):
        self._check(_req(1, "r.bin", timeout=255))

    def test_stop_during_first_data_wait(self):
        self._check(_req(1, "r.bin"))

    def test_stop_after_established(self):
        self._check(_req(1, "r.bin"), ack_block_1=True)


if __name__ == "__main__":
    unittest.main()
