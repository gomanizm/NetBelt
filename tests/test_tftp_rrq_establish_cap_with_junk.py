# -*- coding: utf-8 -*-
"""未確立の RRQ が、無関係なデータグラムが届き続けても確立前の上限で終わることを確かめる。

何が起きていたか: 確立前の上限（ESTABLISH_WAIT_MAX_SECONDS）を渡していたのは
OACK への ACK 待ちだけで、オプション無しの RRQ の最初の DATA の ACK 待ちには
渡していなかった。さらに _send_and_wait_ack は、無関係なパケット（第三者からの
もの・相手からの期待しない ACK）を読み飛ばすあいだ締切を見ず、9 個たまるまで
1 回の試行を続けた。1 秒より短い間隔で何か届き続けると、オプション無しは約 48 秒、
オプション付きでも上限を超えてワーカー枠を握った（CHANGELOG [1.3.5] の
「届くものがあっても 30 秒で打ち切ります」と合わない）。

確かめ方: 127.0.0.1 のみ。上限を 1.5 秒に縮め、ACK を返さずに、別のソケット
（第三者）または要求した相手のソケットから 0.6 秒おきに無関係なデータグラムを送る。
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

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from core.tftp_server import TFTPServer, OP_ACK, OP_DATA, OP_OACK  # noqa: E402


def _req(op, filename, **opts):
    pkt = struct.pack("!H", op) + filename.encode() + b"\x00octet\x00"
    for k, v in opts.items():
        pkt += k.encode() + b"\x00" + str(v).encode() + b"\x00"
    return pkt


class RrqEstablishCapWithJunkTest(unittest.TestCase):
    CAP = 1.5
    INTERVAL = 0.6
    # 上限 + 無関係なパケット 1 個ぶんの遅れ + 余裕。直す前は、オプション付きで
    # 9 x 0.6 = 5.4 秒、オプション無しでは 6 試行ぶん（約 32 秒）残った
    LIMIT = CAP + 2.0

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="nb-tftp-capjunk-")
        self.addCleanup(shutil.rmtree, self.root, True)
        with open(os.path.join(self.root, "r.bin"), "wb") as f:
            f.write(b"R" * 700)
        self.events = []
        self.srv = TFTPServer(port=0, root_dir=self.root,
                              on_event=lambda *a: self.events.append(a))
        self.srv.ESTABLISH_WAIT_MAX_SECONDS = self.CAP
        self.srv.start()
        self.addCleanup(self.srv.stop)
        self._halt = threading.Event()
        self.addCleanup(self._halt.set)

    def _socket(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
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
        self.addCleanup(self._halt_and_join, t)

    def _halt_and_join(self, t):
        # 合図を立ててから待つ。addCleanup は後入れ先出しなので、setUp で
        # 登録した合図より先にここが走る。合図の前に join すると毎回 2 秒待ちきる
        self._halt.set()
        t.join(2)
        self.assertFalse(t.is_alive(), "送り続けるスレッドが止まらない")

    def _workers_gone_within(self, limit):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            with self.srv._workers_lock:
                if not self.srv._workers:
                    return True
            time.sleep(0.05)
        return False

    def _check(self, request, first_op, from_requester):
        c = self._socket()
        c.sendto(request, ("127.0.0.1", self.srv.port))
        reply, worker = c.recvfrom(2048)
        started = time.monotonic()
        self.assertEqual(struct.unpack("!H", reply[:2])[0], first_op)
        if from_requester:
            # 要求した相手から、期待しないブロック番号の ACK を送り続ける
            self._keep_sending(c, worker, struct.pack("!HH", OP_ACK, 99))
        else:
            self._keep_sending(self._socket(), worker, b"x")
        self.assertTrue(self._workers_gone_within(self.LIMIT),
                        "無関係なデータグラムが届き続けると、未確立の RRQ が上限で終わらない")
        self.assertLess(time.monotonic() - started, self.LIMIT)
        # 未確立なので何も通知しない
        self.assertEqual([e for e in self.events if e[0] != "client_activity"], [])

    def test_plain_rrq_with_third_party_junk(self):
        self._check(_req(1, "r.bin"), OP_DATA, from_requester=False)

    def test_plain_rrq_with_junk_from_the_requester(self):
        self._check(_req(1, "r.bin"), OP_DATA, from_requester=True)

    def test_rrq_with_options_and_third_party_junk(self):
        self._check(_req(1, "r.bin", timeout=255), OP_OACK, from_requester=False)

    def test_rrq_with_options_and_junk_from_the_requester(self):
        self._check(_req(1, "r.bin", timeout=255), OP_OACK, from_requester=True)

    def test_established_wait_is_unchanged(self):
        """確立後の待ちには上限を掛けない（timeout x (再送回数+1) のまま）"""
        self.srv._timeout = 1.0
        c = self._socket()
        c.sendto(_req(1, "r.bin"), ("127.0.0.1", self.srv.port))
        data1, worker = c.recvfrom(2048)
        self.assertEqual(struct.unpack("!HH", data1[:4]), (OP_DATA, 1))
        c.sendto(struct.pack("!HH", OP_ACK, 1), worker)
        # 2 番に ACK しない。上限（1.5 秒）を過ぎても、timeout 1 秒 x 6 = 6 秒は待つ
        time.sleep(self.CAP + 1.5)
        with self.srv._workers_lock:
            self.assertEqual(len(self.srv._workers), 1, "確立後の待ちが上限で打ち切られた")
        self.assertTrue(self._workers_gone_within(6.0))
        reasons = [e[2][1] for e in self.events if e[0] == "protocol_error"]
        self.assertEqual(reasons, ["ダウンロードがタイムアウト"])


if __name__ == "__main__":
    unittest.main()
