# -*- coding: utf-8 -*-
"""転送の待ちの「意図」を守るテスト（TFTP-01 / TFTP-03 / TFTP-04 の直しの補強）。

既存のテストは「〜秒以内に終わる」ことを主に見ていて、次の形に変えても通ってしまっていた:
- 無関係なデータグラムを読み飛ばす 2 か所（_send_and_wait_ack）で停止要求を見ない
  → 1 秒より短い間隔で何か届き続けると、stop() が転送スレッドを待ちきれない
- 一過性の受信エラー（10054 など）のたびに、締切を待たずに試行・再送回数を使う
  → 相手がポートを閉じた転送が、既定の約 12 秒ではなく数秒以内に「タイムアウト」になる
- 確立前の上限が、オプション無しの RRQ の最初の DATA の再送（timeout x 6）を縮める
- 相手からの古い ACK 1 つで試行を打ち切る（docstring の「古い/重複 ACK は無視」に反する）

確かめ方: 127.0.0.1 のみ。転送スレッドの中で作られたソケットだけ、recvfrom が
指定の回数ぶん続けて ConnectionResetError(10054) を上げるものへ差し替える。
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
from core.tftp_server import TFTPServer, OP_ACK, OP_DATA, OP_OACK  # noqa: E402

_real_socket = socket.socket


class _BurstResetSocket(_real_socket):
    """転送スレッドの中で作られたソケットだけ、burst の回数ぶん recvfrom が続けて 10054 を上げる"""

    burst = 0
    _lock = threading.Lock()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._in_worker = threading.current_thread() is not threading.main_thread()

    def recvfrom(self, *args):
        cls = type(self)
        if self._in_worker:
            with cls._lock:
                fire = cls.burst > 0
                if fire:
                    cls.burst -= 1
            if fire:
                raise ConnectionResetError(10054, "reset by peer")
        return super().recvfrom(*args)


def _req(op, filename, **opts):
    pkt = struct.pack("!H", op) + filename.encode() + b"\x00octet\x00"
    for k, v in opts.items():
        pkt += k.encode() + b"\x00" + str(v).encode() + b"\x00"
    return pkt


def _head(pkt):
    return struct.unpack("!HH", pkt[:4])


class _Base(unittest.TestCase):

    def setUp(self):
        _BurstResetSocket.burst = 0
        patcher = mock.patch.object(tftp_server.socket, "socket", _BurstResetSocket)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, _BurstResetSocket, "burst", 0)
        self.root = tempfile.mkdtemp(prefix="nb-tftp-intent-")
        self.addCleanup(shutil.rmtree, self.root, True)
        with open(os.path.join(self.root, "r.bin"), "wb") as f:
            f.write(b"R" * 700)    # 2 ブロック（512 + 188）
        self.events = []
        self.srv = TFTPServer(port=0, root_dir=self.root,
                              on_event=lambda *a: self.events.append(a))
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

    def _keep_sending(self, sock, dest, payload, interval):
        def run():
            while not self._halt.wait(interval):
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

    def _wait_event(self, kind, limit=3.0):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if any(e[0] == kind for e in self.events):
                return True
            time.sleep(0.05)
        return False

    def _protocol_errors(self):
        return [e for e in self.events if e[0] == "protocol_error"]


class StopWhileJunkKeepsComingTest(_Base):
    """無関係なデータグラムが 1 秒より短い間隔で届き続けても、停止要求にすぐ応じる"""

    def _check(self, establish, from_requester):
        c = self._socket()
        c.sendto(_req(1, "r.bin", timeout=255), ("127.0.0.1", self.srv.port))
        reply, worker = c.recvfrom(2048)
        self.assertEqual(struct.unpack("!H", reply[:2])[0], OP_OACK)
        if establish:
            c.sendto(struct.pack("!HH", OP_ACK, 0), worker)
            data1, _ = c.recvfrom(2048)
            self.assertEqual(_head(data1), (OP_DATA, 1))
        if from_requester:
            self._keep_sending(c, worker, struct.pack("!HH", OP_ACK, 99), 0.8)
        else:
            self._keep_sending(self._socket(), worker, b"x", 0.8)
        time.sleep(1.0)      # 無関係なものが 1 個届いた後で止める
        started = time.monotonic()
        finished = self.srv.stop()
        took = time.monotonic() - started
        self.assertTrue(finished, "無関係なデータグラムが届き続けるあいだ、停止しきれない")
        self.assertLess(took, 2.5, "無関係なデータグラムが届き続けるあいだ、停止要求に応じない")

    def test_unestablished_rrq_with_third_party_junk(self):
        self._check(False, False)

    def test_unestablished_rrq_with_requester_junk(self):
        self._check(False, True)

    def test_established_rrq_with_third_party_junk(self):
        self._check(True, False)

    def test_established_rrq_with_requester_junk(self):
        self._check(True, True)


class ResetBurstBeforeDeadlineTest(_Base):
    """締切の前にまとまって出た一過性のエラーは、試行・再送回数を使わない"""

    BURST = 12    # 再送回数 + 1 の 2 倍

    def test_download_survives_a_burst_of_resets(self):
        c = self._socket()
        c.sendto(_req(1, "r.bin"), ("127.0.0.1", self.srv.port))
        data1, worker = c.recvfrom(1024)
        self.assertEqual(_head(data1), (OP_DATA, 1))
        c.sendto(struct.pack("!HH", OP_ACK, 1), worker)
        data2, _ = c.recvfrom(1024)
        self.assertEqual(_head(data2), (OP_DATA, 2))
        _BurstResetSocket.burst = self.BURST
        time.sleep(1.3)                       # いまの受信の待ち（最長 1 秒）が明けて、まとめて出る
        self.assertEqual(_BurstResetSocket.burst, 0)
        c.sendto(struct.pack("!HH", OP_ACK, 2), worker)
        self.assertTrue(self._wait_event("transfer_complete"),
                        "一過性のエラーがまとまって出ただけで、ダウンロードが終わった")
        self.assertEqual(self._protocol_errors(), [])

    def test_upload_survives_a_burst_of_resets(self):
        c = self._socket()
        c.sendto(_req(2, "up.cfg"), ("127.0.0.1", self.srv.port))
        ack0, worker = c.recvfrom(1024)
        self.assertEqual(_head(ack0), (OP_ACK, 0))
        c.sendto(struct.pack("!HH", OP_DATA, 1) + b"A" * 512, worker)
        self.assertEqual(_head(c.recvfrom(1024)[0]), (OP_ACK, 1))
        _BurstResetSocket.burst = self.BURST
        time.sleep(1.3)
        self.assertEqual(_BurstResetSocket.burst, 0)
        c.sendto(struct.pack("!HH", OP_DATA, 2) + b"end", worker)
        # 締切（2 秒）の前なので、ACK(1) の再送は 1 つも出ていないはず
        self.assertEqual(_head(c.recvfrom(1024)[0]), (OP_ACK, 2),
                         "一過性のエラーがまとまって出ただけで、ACK を再送した")
        self.assertTrue(self._wait_event("transfer_complete"))
        self.assertEqual(self._protocol_errors(), [])


class PlainRrqStillRetransmitsTest(_Base):
    """確立前の上限（既定 30 秒）は、オプション無しの RRQ の既定の再送（timeout x 6）を縮めない"""

    def test_first_data_is_retransmitted_and_a_late_ack_completes(self):
        self.srv._timeout = 0.5
        c = self._socket()
        c.sendto(_req(1, "r.bin"), ("127.0.0.1", self.srv.port))
        data1, worker = c.recvfrom(1024)
        self.assertEqual(_head(data1), (OP_DATA, 1))
        # 最初の DATA(1) は落ちたことにする。timeout 3 回ぶん待ってから、再送に ACK する
        time.sleep(1.6)
        with self.srv._workers_lock:
            self.assertEqual(len(self.srv._workers), 1, "再送が残っているのに、確立前の待ちを打ち切った")
        again, _ = c.recvfrom(1024)
        self.assertEqual(_head(again), (OP_DATA, 1))
        c.sendto(struct.pack("!HH", OP_ACK, 1), worker)
        data2, _ = c.recvfrom(1024)
        while _head(data2) == (OP_DATA, 1):
            data2, _ = c.recvfrom(1024)
        self.assertEqual(_head(data2), (OP_DATA, 2))
        c.sendto(struct.pack("!HH", OP_ACK, 2), worker)
        self.assertTrue(self._wait_event("transfer_complete"))


class StaleAcksAreIgnoredTest(_Base):
    """相手からの古い ACK は読み飛ばし、締切の前に DATA を再送しない"""

    def test_repeated_old_ack_does_not_trigger_retransmission(self):
        c = self._socket()
        c.sendto(_req(1, "r.bin"), ("127.0.0.1", self.srv.port))
        data1, worker = c.recvfrom(1024)
        self.assertEqual(_head(data1), (OP_DATA, 1))
        c.sendto(struct.pack("!HH", OP_ACK, 1), worker)
        data2, _ = c.recvfrom(1024)
        self.assertEqual(_head(data2), (OP_DATA, 2))
        for _ in range(6):    # 再送回数 + 1。8 個までは読み飛ばす
            c.sendto(struct.pack("!HH", OP_ACK, 1), worker)
        # 締切（既定 2 秒）より前に届いたものを集める
        c.settimeout(0.7)
        resent = []
        try:
            while True:
                resent.append(c.recvfrom(1024)[0])
        except socket.timeout:
            pass
        self.assertEqual(resent, [], "古い ACK を受けて、締切の前に DATA を再送した")
        c.settimeout(3)
        c.sendto(struct.pack("!HH", OP_ACK, 2), worker)
        self.assertTrue(self._wait_event("transfer_complete"),
                        "古い ACK が続いただけで、ダウンロードが終わった")
        self.assertEqual(self._protocol_errors(), [])


if __name__ == "__main__":
    unittest.main()
