# -*- coding: utf-8 -*-
"""確立後の転送で、再送の最後の試行の最中に停止したときの通知を確かめる。

何が起きていたか: _send_and_wait_ack（ダウンロード）は停止要求で内側の待ちを
抜けた後、外側の for の先頭で停止の例外を上げるが、最後の試行の最中だと for が
尽きて末尾の socket.timeout へ出ていた。そのため、ほかの試行の最中なら「中断」に
なる停止が、最後の試行の最中だけ「ダウンロードがタイムアウト」と通知された。
アップロードの待ちも、最後の試行の締切をまたいで停止に気づくと、同じように
「アップロードがタイムアウト」と通知された。

確かめ方: 127.0.0.1 のみ。timeout 1 秒・再送 1 回に縮め、確立後に黙る。
サーバーが再送した（＝最後の試行に入った）ことをクライアントで受けてから
0.1 秒後に停止する。停止しないときは、今までどおりタイムアウトになること。
"""
import os
import shutil
import socket
import struct
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from core.tftp_server import TFTPServer, OP_ACK, OP_DATA  # noqa: E402


def _req(op, filename):
    return struct.pack("!H", op) + filename.encode() + b"\x00octet\x00"


def _head(pkt):
    return struct.unpack("!HH", pkt[:4])


class StopDuringLastAttemptTest(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="nb-tftp-lastattempt-")
        self.addCleanup(shutil.rmtree, self.root, True)
        with open(os.path.join(self.root, "r.bin"), "wb") as f:
            f.write(b"R" * 700)    # 2 ブロック（512 + 188）
        self.events = []
        self.srv = TFTPServer(port=0, root_dir=self.root,
                              on_event=lambda *a: self.events.append(a))
        self.srv._timeout = 1.0
        self.srv._retries = 1      # 試行は 2 回。2 回目が最後の試行
        self.srv.start()
        self.addCleanup(self.srv.stop)

    def _client(self):
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(c.close)
        c.bind(("127.0.0.1", 0))
        c.settimeout(3)
        return c

    def _kinds(self):
        return [e[0] for e in self.events]

    def _reasons(self):
        return [e[2][1] for e in self.events if e[0] == "protocol_error"]

    def _wait_reasons(self, limit):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if self._reasons():
                break
            time.sleep(0.05)
        return self._reasons()

    def _download_until_last_attempt(self):
        c = self._client()
        c.sendto(_req(1, "r.bin"), ("127.0.0.1", self.srv.port))
        data1, worker = c.recvfrom(1024)
        self.assertEqual(_head(data1), (OP_DATA, 1))
        c.sendto(struct.pack("!HH", OP_ACK, 1), worker)
        data2, _ = c.recvfrom(1024)
        self.assertEqual(_head(data2), (OP_DATA, 2))
        # ここから黙る。DATA(2) の再送が届いたら、最後の試行に入っている
        again, _ = c.recvfrom(1024)
        self.assertEqual(_head(again), (OP_DATA, 2))

    def _upload_until_last_attempt(self):
        c = self._client()
        c.sendto(_req(2, "up.cfg"), ("127.0.0.1", self.srv.port))
        ack0, worker = c.recvfrom(1024)
        self.assertEqual(_head(ack0), (OP_ACK, 0))
        c.sendto(struct.pack("!HH", OP_DATA, 1) + b"A" * 512, worker)
        self.assertEqual(_head(c.recvfrom(1024)[0]), (OP_ACK, 1))
        # ここから黙る。ACK(1) の再送が届いたら、最後の試行に入っている
        self.assertEqual(_head(c.recvfrom(1024)[0]), (OP_ACK, 1))

    def _stop_in_last_attempt(self):
        # 再送を受けた後なら止める時期は問わない。待ちを短くして、停止の印が
        # 立つ前に締切（再送の 1 秒後）を過ぎてしまうことへの余裕を広げる
        time.sleep(0.1)
        self.assertTrue(self.srv.stop())

    def test_download_stopped_in_last_attempt_is_interrupted(self):
        self._download_until_last_attempt()
        self._stop_in_last_attempt()
        self.assertEqual(self._reasons(), [],
                         "最後の試行の最中の停止が、タイムアウトとして通知された")
        self.assertIn("interrupted", self._kinds())

    def test_upload_stopped_in_last_attempt_is_interrupted(self):
        self._upload_until_last_attempt()
        self._stop_in_last_attempt()
        self.assertEqual(self._reasons(), [],
                         "最後の試行の最中の停止が、タイムアウトとして通知された")
        self.assertIn("interrupted", self._kinds())

    def test_download_without_stop_still_times_out(self):
        self._download_until_last_attempt()
        self.assertEqual(self._wait_reasons(3.0), ["ダウンロードがタイムアウト"])
        self.assertNotIn("interrupted", self._kinds())

    def test_upload_without_stop_still_times_out(self):
        self._upload_until_last_attempt()
        self.assertEqual(self._wait_reasons(3.0), ["アップロードがタイムアウト"])
        self.assertNotIn("interrupted", self._kinds())


if __name__ == "__main__":
    unittest.main()
