# -*- coding: utf-8 -*-
"""相手以外へ返す ERROR 5 が送れなくても、進行中の転送を切らないことを確かめる。

何が起きていたか: 転送用ポートに相手以外からデータグラムが届くと ERROR 5
（Unknown transfer ID）を返すが、その送信を例外から守っていなかった。送信元へ
経路が無いなどで sendto が失敗すると、WRQ は受信ループの except OSError から、
RRQ は _handle_rrq の外側の例外処理から、正規の相手との転送が「アップロード失敗 /
ダウンロード失敗」で終わり、正規の相手にも ERROR 0 が返った。待受の _refuse は
同じ送信を例外から守っている。

確かめ方: 127.0.0.1 のみ。転送スレッドが作るソケットの sendto を、第三者の
ポート宛てのときだけ OSError（WSAENETUNREACH 相当）を上げるものへ差し替える。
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
from core.tftp_server import TFTPServer, OP_ACK, OP_DATA  # noqa: E402

_real_socket = socket.socket


class _NoRouteSocket(_real_socket):
    """転送スレッドの中で作られたソケットだけ、blocked のポート宛ての sendto が失敗する"""

    blocked = set()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._in_worker = threading.current_thread() is not threading.main_thread()

    def sendto(self, *args):
        address = args[-1]
        if self._in_worker and address[1] in type(self).blocked:
            raise OSError(10051, "A socket operation was attempted to an unreachable network")
        return super().sendto(*args)


def _req(op, filename):
    return struct.pack("!H", op) + filename.encode() + b"\x00octet\x00"


class ThirdPartyReplyFailureTest(unittest.TestCase):

    def setUp(self):
        _NoRouteSocket.blocked = set()
        patcher = mock.patch.object(tftp_server.socket, "socket", _NoRouteSocket)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = tempfile.mkdtemp(prefix="nb-tftp-noroute-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.events = []
        self.srv = TFTPServer(port=0, root_dir=self.root,
                              on_event=lambda *a: self.events.append(a))
        self.srv.start()
        self.addCleanup(self.srv.stop)

    def _socket(self):
        s = _real_socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        s.settimeout(3)
        return s

    def _third_party_pokes(self, worker):
        third = self._socket()
        _NoRouteSocket.blocked.add(third.getsockname()[1])
        third.sendto(b"\x00\x03\x00\x02junk", worker)
        time.sleep(0.3)     # 転送スレッドが受けて ERROR 5 を返そうとするまで待つ

    def _wait_event(self, kind, limit=3.0):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if any(e[0] == kind for e in self.events):
                return True
            time.sleep(0.05)
        return False

    def test_upload_survives_a_failed_reply_to_a_third_party(self):
        c = self._socket()
        c.sendto(_req(2, "up.cfg"), ("127.0.0.1", self.srv.port))
        ack0, worker = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", ack0[:4]), (OP_ACK, 0))
        c.sendto(struct.pack("!HH", OP_DATA, 1) + b"A" * 512, worker)
        self.assertEqual(struct.unpack("!HH", c.recvfrom(1024)[0][:4]), (OP_ACK, 1))
        self._third_party_pokes(worker)
        c.sendto(struct.pack("!HH", OP_DATA, 2) + b"end", worker)
        self.assertEqual(struct.unpack("!HH", c.recvfrom(1024)[0][:4]), (OP_ACK, 2))
        self.assertTrue(self._wait_event("transfer_complete"))
        self.assertEqual([e for e in self.events if e[0] == "protocol_error"], [])
        with open(os.path.join(self.root, "up.cfg"), "rb") as f:
            self.assertEqual(f.read(), b"A" * 512 + b"end")

    def test_download_survives_a_failed_reply_to_a_third_party(self):
        with open(os.path.join(self.root, "dl.bin"), "wb") as f:
            f.write(b"D" * 700)
        c = self._socket()
        c.sendto(_req(1, "dl.bin"), ("127.0.0.1", self.srv.port))
        data1, worker = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", data1[:4]), (OP_DATA, 1))
        self._third_party_pokes(worker)
        c.sendto(struct.pack("!HH", OP_ACK, 1), worker)
        data2, _ = c.recvfrom(1024)
        while struct.unpack("!HH", data2[:4]) == (OP_DATA, 1):   # 再送された 1 番
            data2, _ = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", data2[:4]), (OP_DATA, 2))
        c.sendto(struct.pack("!HH", OP_ACK, 2), worker)
        self.assertTrue(self._wait_event("transfer_complete"))
        self.assertEqual([e for e in self.events if e[0] == "protocol_error"], [])


if __name__ == "__main__":
    unittest.main()
