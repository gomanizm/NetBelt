# -*- coding: utf-8 -*-
"""1.3.5 で入った直しのうち、外しても既存のテストが通ってしまっていた 6 通りを守る。

(1) TFTPServerManager._on_listener_failed: 届いた失敗の知らせが今のサーバーのものかを
    見る（古いサーバーの知らせで、起動し直したサーバーを止めない）
(2) _dally: 待ちの最中の一過性の受信エラー（10054）で待ちを抜けない
(3) _dally: blksize + 4 を超える「最終 DATA」には再 ACK しない
(4) unsafe_name_reason: 拡張子の手前の空白を落としてから予約デバイス名を判定する
(5) unsafe_name_reason: 最初のドットで切って予約デバイス名を判定する
(6) unsafe_name_reason: "." と ".." 以外の、ドットと空白だけの名前を断る

確かめ方: 127.0.0.1 のみ。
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

from PyQt6.QtWidgets import QApplication  # noqa: E402

from core.safe_names import unsafe_name_reason  # noqa: E402
from core.tftp_server import TFTPServer, TFTPServerManager, OP_ACK, OP_DATA  # noqa: E402


def _req(op, name, **opts):
    pkt = struct.pack("!H", op) + name.encode() + b"\x00octet\x00"
    for k, v in opts.items():
        pkt += k.encode() + b"\x00" + str(v).encode() + b"\x00"
    return pkt


def _pump(seconds):
    app = QApplication.instance() or QApplication([])
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


class SafeNameShapesTest(unittest.TestCase):

    def test_space_before_the_extension_is_still_a_device_name(self):
        # (4) Windows 10 は "NUL .txt" もデバイスとして解決する
        for name in ("NUL .txt", "con  .cfg", "COM1 .bin"):
            with self.subTest(name=name):
                self.assertIsNotNone(unsafe_name_reason(name))

    def test_device_name_with_two_extensions(self):
        # (5) 最後のドットで切ると "nul.tar" になり素通りする
        for name in ("nul.tar.gz", "AUX.cfg.bak", "lpt1.a.b"):
            with self.subTest(name=name):
                self.assertIsNotNone(unsafe_name_reason(name))

    def test_names_of_only_dots_and_spaces(self):
        # (6)
        for name in ("...", ". ", ".. ", " ", "....  "):
            with self.subTest(name=name):
                self.assertIsNotNone(unsafe_name_reason(name))
        self.assertIsNone(unsafe_name_reason("."))
        self.assertIsNone(unsafe_name_reason(".."))


class StaleListenerFailedTest(unittest.TestCase):

    def test_old_servers_failure_does_not_stop_the_restarted_one(self):
        # (1) 古いサーバーの待受が停止の前に失敗を知らせ、配送が再起動の後になった
        root = tempfile.mkdtemp(prefix="nb-tftp-guard-")
        self.addCleanup(shutil.rmtree, root, True)
        m = TFTPServerManager()
        errors = []
        m.error_occurred.connect(errors.append)
        self.assertTrue(m.start(port=0, root_dir=root))
        old = m._srv
        m.stop()
        self.assertTrue(m.start(port=0, root_dir=root))
        self.addCleanup(m.stop)
        old.on_event("listener_failed", "", "boom")
        _pump(0.3)
        self.assertTrue(m.is_running)
        self.assertTrue(m._srv is not None and m._srv._running)
        self.assertEqual([e for e in errors if "待ち受けが止まりました" in e], [])


class DallyGuardTest(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="nb-tftp-guard-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.srv = TFTPServer(port=0, root_dir=self.root)
        self.srv.start()
        self.addCleanup(self.srv.stop)

    def _upload_request(self, c, **opts):
        c.sendto(_req(2, "f.cfg", **opts), ("127.0.0.1", self.srv.port))
        _first, worker = c.recvfrom(2048)
        return worker

    def test_oversized_final_data_is_not_reacked(self):
        # (3)
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(c.close)
        c.bind(("127.0.0.1", 0))
        c.settimeout(2)
        worker = self._upload_request(c, blksize=8)
        c.sendto(struct.pack("!HH", OP_DATA, 1) + b"abc", worker)
        self.assertEqual(c.recvfrom(2048)[0], struct.pack("!HH", OP_ACK, 1))
        c.settimeout(0.8)
        c.sendto(struct.pack("!HH", OP_DATA, 1) + b"x" * 40, worker)
        with self.assertRaises(socket.timeout):
            c.recvfrom(2048)
        # 正しい長さの再送には今までどおり再 ACK する
        c.settimeout(2)
        c.sendto(struct.pack("!HH", OP_DATA, 1) + b"abc", worker)
        self.assertEqual(c.recvfrom(2048)[0], struct.pack("!HH", OP_ACK, 1))

    def test_reset_during_dally_keeps_waiting(self):
        # (2) 最終 ACK を閉じたポートへ向かわせて本物の 10054 を起こし、
        # 同じポートで開き直した相手の再送に再 ACK が来るか
        a = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        a.bind(("127.0.0.1", 0))
        a.settimeout(2)
        port = a.getsockname()[1]
        worker = self._upload_request(a)
        a.sendto(struct.pack("!HH", OP_DATA, 1) + b"abc", worker)
        a.close()                         # 最終 ACK は閉じたポートへ向かう
        time.sleep(0.5)
        b = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(b.close)
        b.bind(("127.0.0.1", port))
        b.settimeout(2)
        b.sendto(struct.pack("!HH", OP_DATA, 1) + b"abc", worker)
        try:
            got = b.recvfrom(2048)[0]
        except OSError as e:              # 待ちを抜けていると 10054 か時間切れ
            got = repr(e)
        self.assertEqual(got, struct.pack("!HH", OP_ACK, 1))


if __name__ == "__main__":
    unittest.main()
