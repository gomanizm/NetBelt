# -*- coding: utf-8 -*-
"""確立後のアップロードが、相手が黙ったあと無関係なものが届き続けても
timeout x (再送回数+1) ほどでタイムアウトし、枠と保存先の予約を返すことを確かめる。

何が起きていたか: _handle_wrq の受信ループは、相手以外からのデータグラム（ERROR 5 を
返した後）・4 バイト未満のデータグラム・一過性の受信エラー（10054 など）のどれでも、
締切を見ずに continue していた。締切と再送の数え上げは socket.timeout の分岐にしか
無いので、ソケットの待ち（最長 1 秒）より短い間隔で何か届き続けるあいだ、確立後の
転送はタイムアウトせず、ワーカー枠と保存先の予約を握り続けた（同じ名前の置き直しは
File busy で断られ続けた）。

第三者のデータグラムで転送を切らないこと・確立後の待ちの長さを変えないことも確かめる。
確かめ方: 127.0.0.1 のみ。timeout 0.5 秒、再送 5 回（3 秒）。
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
from core.tftp_server import TFTPServer, OP_ACK, OP_DATA, OP_ERROR  # noqa: E402

_real_socket = socket.socket


class _ResettingSocket(_real_socket):
    """転送スレッドの中で作られたソケットだけ、active のあいだ recvfrom が 10054 を上げる"""

    active = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._in_worker = threading.current_thread() is not threading.main_thread()

    def recvfrom(self, *args):
        if self._in_worker and type(self).active:
            time.sleep(0.1)
            raise ConnectionResetError(10054, "reset by peer")
        return super().recvfrom(*args)


def _wrq(filename):
    return struct.pack("!H", 2) + filename.encode() + b"\x00octet\x00"


class WrqEstablishedWaitWithJunkTest(unittest.TestCase):
    TIMEOUT = 0.5
    WAIT = TIMEOUT * 6          # timeout x (再送 5 回 + 1)
    INTERVAL = 0.3

    def setUp(self):
        _ResettingSocket.active = False
        patcher = mock.patch.object(tftp_server.socket, "socket", _ResettingSocket)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, _ResettingSocket, "active", False)
        self.root = tempfile.mkdtemp(prefix="nb-tftp-wrqjunk-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.events = []
        self.srv = TFTPServer(port=0, root_dir=self.root,
                              on_event=lambda *a: self.events.append(a))
        self.srv._timeout = self.TIMEOUT
        self.srv.start()
        self.addCleanup(self.srv.stop)
        self._halt = threading.Event()
        self.addCleanup(self._halt.set)

    def _socket(self):
        s = _real_socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        s.settimeout(3)
        return s

    def _keep_sending(self, sock, dest, payload):
        def run():
            while not self._halt.wait(self.INTERVAL):
                try:
                    sock.sendto(payload, dest)
                except OSError:
                    return
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(t.join, 2)

    def _establish(self, c, name="up.cfg"):
        """WRQ を出して DATA(1)（満杯）まで送り、ACK(1) を受ける。転送用ポートを返す"""
        c.sendto(_wrq(name), ("127.0.0.1", self.srv.port))
        ack0, worker = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", ack0[:4]), (OP_ACK, 0))
        c.sendto(struct.pack("!HH", OP_DATA, 1) + b"A" * 512, worker)
        ack1, _ = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", ack1[:4]), (OP_ACK, 1))
        return worker

    def _released_within(self, limit):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            with self.srv._workers_lock:
                workers = list(self.srv._workers)
            with self.srv._targets_lock:
                targets = set(self.srv._wrq_targets)
            if not workers and not targets:
                return True
            time.sleep(0.05)
        return False

    def _check_timed_out(self, started):
        self.assertTrue(self._released_within(self.WAIT + 2.5),
                        "届くものがあるあいだ、確立後のアップロードがタイムアウトせず、"
                        "枠と保存先の予約が戻らない")
        self.assertLess(time.monotonic() - started, self.WAIT + 2.5)
        reasons = [e[2][1] for e in self.events if e[0] == "protocol_error"]
        self.assertEqual(reasons, ["アップロードがタイムアウト"])
        # 予約が外れたので、同じ名前を置き直せる
        self._halt.set()
        c2 = self._socket()
        c2.sendto(_wrq("up.cfg"), ("127.0.0.1", self.srv.port))
        reply, worker = c2.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", reply[:4]), (OP_ACK, 0))
        c2.sendto(struct.pack("!HH", OP_DATA, 1) + b"new", worker)
        reply, _ = c2.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", reply[:4]), (OP_ACK, 1))

    def test_third_party_datagrams_do_not_keep_it_alive(self):
        c = self._socket()
        worker = self._establish(c)
        started = time.monotonic()
        self._keep_sending(self._socket(), worker, b"x")
        self._check_timed_out(started)

    def test_short_datagrams_from_the_peer_do_not_keep_it_alive(self):
        c = self._socket()
        worker = self._establish(c)
        started = time.monotonic()
        self._keep_sending(c, worker, b"\x00")
        self._check_timed_out(started)

    def test_transient_receive_errors_do_not_keep_it_alive(self):
        c = self._socket()
        self._establish(c)
        started = time.monotonic()
        _ResettingSocket.active = True
        try:
            self.assertTrue(self._released_within(self.WAIT + 2.5),
                            "10054 が続くあいだ、確立後のアップロードがタイムアウトしない")
        finally:
            _ResettingSocket.active = False
        self.assertLess(time.monotonic() - started, self.WAIT + 2.5)
        reasons = [e[2][1] for e in self.events if e[0] == "protocol_error"]
        self.assertEqual(reasons, ["アップロードがタイムアウト"])

    def test_third_party_datagrams_do_not_end_it_early(self):
        """第三者が送り続けても、確立後の待ちは短くならず、相手が戻れば続けられる"""
        c = self._socket()
        worker = self._establish(c)
        third = self._socket()
        self._keep_sending(third, worker, b"x")
        # 第三者には ERROR 5 が返る
        reply, _ = third.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", reply[:4]), (OP_ERROR, 5))
        # timeout 1 回ぶんより長く黙った後でも、再送の残りがあるうちは続けられる
        time.sleep(self.TIMEOUT * 3)
        with self.srv._workers_lock:
            self.assertEqual(len(self.srv._workers), 1, "確立後の待ちが短くなった")
        c.sendto(struct.pack("!HH", OP_DATA, 2) + b"end", worker)
        while True:
            reply, _ = c.recvfrom(1024)
            if struct.unpack("!HH", reply[:4]) == (OP_ACK, 2):
                break
            self.assertEqual(struct.unpack("!HH", reply[:4]), (OP_ACK, 1))  # ACK(1) の再送
        self._halt.set()
        end = time.monotonic() + 3
        while time.monotonic() < end and not any(
                e[0] == "transfer_complete" for e in self.events):
            time.sleep(0.05)
        kinds = [e[0] for e in self.events]
        self.assertIn("transfer_complete", kinds)
        self.assertNotIn("protocol_error", kinds)
        with open(os.path.join(self.root, "up.cfg"), "rb") as f:
            self.assertEqual(f.read(), b"A" * 512 + b"end")


if __name__ == "__main__":
    unittest.main()
