# -*- coding: utf-8 -*-
"""内蔵 SFTP サーバーが、鍵交換を終えない接続を受け付けからの期限で切ることを検証する。

何が起きていたか: _handle_client は transport.start_server(server=...)（終わるまで待つ形）
から戻るまで自前の期限を数えなかった。paramiko のサーバー側は、相手の KEXINIT を
処理した時点で handshake の時計を止め、バナーの期限は 1 回の受信ごとに数え直す。
そのため、バナーと KEXINIT を送って黙る接続と、改行の無いバイトを少しずつ送る接続は
切られず、接続の枠（既定 32 本）を握り続けた。
また keepalive を鍵交換の前から入れていたので、鍵交換の途中（相手の NEWKEYS 待ち。
OpenSSH が初回接続でホスト鍵の確認を待つ位置）で keepalive の間隔を過ぎると、受信の
スレッドが keepalive の送信で止まり、相手が後から NEWKEYS を送っても繋がらなかった。

確かめ方: 127.0.0.1 のみ。期限を属性で短くして、生のソケットで黙る・少しずつ送る
接続を張り、サーバーが閉じることと枠が返ることを見る。期限の内側で鍵交換を終える
遅い正規のクライアントが通ること、停止の合図で待ちがすぐ抜けることも見る。
"""
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, "src")

USER = "tester"
PASSWORD = "example-pass"


def free_tcp_port():
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def _name_list(*names):
    joined = ",".join(names).encode("ascii")
    return struct.pack(">I", len(joined)) + joined


def kexinit_packet():
    """暗号化前の SSH_MSG_KEXINIT を 1 個（RFC 4253 7.1）"""
    payload = bytes([20]) + os.urandom(16)
    payload += _name_list("curve25519-sha256", "diffie-hellman-group14-sha256")
    payload += _name_list("rsa-sha2-512", "rsa-sha2-256")
    payload += _name_list("aes128-ctr") * 2
    payload += _name_list("hmac-sha2-256") * 2
    payload += _name_list("none") * 2
    payload += _name_list() * 2
    payload += b"\x00" + struct.pack(">I", 0)
    pad = 8 - ((len(payload) + 5) % 8)
    if pad < 4:
        pad += 8
    return (struct.pack(">IB", len(payload) + pad + 1, pad) + payload
            + os.urandom(pad))


def slow_transport_class(delay):
    """サーバーの鍵交換の応答を受けてから、自分の NEWKEYS を送るまで delay 秒止まる
    クライアント（OpenSSH が初回接続でホスト鍵の確認を待つ位置）"""
    import paramiko

    class SlowTransport(paramiko.Transport):
        def _verify_key(self, host_key, sig):
            time.sleep(delay)
            return super()._verify_key(host_key, sig)

    return SlowTransport


class SftpServerKeyExchangeDeadlineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        import paramiko
        cls.host_key = paramiko.RSAKey.generate(2048)

    def setUp(self):
        home = mock.patch("core.config_manager.app_data_dir",
                          return_value=Path(tempfile.mkdtemp(prefix="netbelt-testhome-")))
        home.start()
        self.addCleanup(home.stop)
        from core.sftp_server import SFTPServerManager
        self.root = tempfile.mkdtemp(prefix="netbelt-sftp-kexdeadline-")
        self.port = free_tcp_port()
        self.server = SFTPServerManager()
        self.server.host_key = self.host_key
        self.server.STOP_TIMEOUT_SECONDS = 2.0

    def _start(self, banner, auth, keepalive=None):
        self.server.banner_timeout_seconds = banner
        self.server.auth_timeout_seconds = auth
        if keepalive is not None:
            self.server.keepalive_seconds = keepalive
        self.assertTrue(self.server.start(port=self.port, root_dir=self.root,
                                          username=USER, password=PASSWORD))
        self.addCleanup(self.server.stop)

    def _raw(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(sock.close)
        return sock

    def _closed_within(self, sock, seconds):
        """サーバーが接続を閉じたら True（届いた分は読み捨てる）"""
        deadline = time.monotonic() + seconds
        sock.settimeout(0.1)
        while time.monotonic() < deadline:
            try:
                if sock.recv(65536) == b"":
                    return True
            except socket.timeout:
                continue
            except OSError:
                return True
        return False

    def _held(self):
        with self.server._client_lock:
            return len(self.server._client_sockets)

    def _wait_held(self, count, seconds=3.0):
        deadline = time.monotonic() + seconds
        while self._held() != count and time.monotonic() < deadline:
            time.sleep(0.05)
        return self._held()

    def _stall_after_kexinit(self):
        sock = self._raw()
        sock.sendall(b"SSH-2.0-probe\r\n" + kexinit_packet())
        return sock

    def test_a_connection_that_stalls_after_its_kexinit_is_closed(self):
        # 期限は 1.0 + 2.0 = 3.0 秒。片方だけ（1.0・2.0 秒）でも、期限の後にもう一度
        # 認証の期限を待つ形（5.0 秒）でもないことを、閉じた時刻で確かめる
        import contextlib
        import io
        import core.sftp_server as sftp_server
        # 診断の行の間引きを、このテストだけの新しい状態にする（ほかのテストの行で
        # 上限に達していても、この接続の行が省かれないようにする）
        limiter = mock.patch.object(sftp_server, "_diag_log", sftp_server._LogLimiter())
        limiter.start()
        self.addCleanup(limiter.stop)
        self._start(banner=1.0, auth=2.0)
        started = time.monotonic()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sock = self._stall_after_kexinit()
            closed = self._closed_within(sock, 4.3)
        self.assertTrue(closed,
                        "KEXINIT を送って黙る接続が、鍵交換の期限を過ぎても閉じられない")
        self.assertIn("Client handler error: Negotiation failed.", out.getvalue(),
                      "期限で切った接続が、今ある Client handler error の行へ流れていない")
        self.assertGreaterEqual(time.monotonic() - started, 2.6,
                                "鍵交換の期限（banner + auth）より前に閉じられた")
        self.assertEqual(self._wait_held(0), 0, "閉じた接続の枠が返らない")

    def test_a_banner_sent_one_byte_at_a_time_is_closed(self):
        # 期限は 1.5 + 1.5 = 3.0 秒。バナーの期限（1.5 秒）は 1 回の受信ごとに
        # 数え直すので、送り手が 1.3 秒止まってもバナーの期限では切られない。
        # 下限 2.6 秒は片方だけ（1.5 秒）の期限を、上限 4.3 秒は期限の後に
        # もう一度認証の期限を待つ形（4.5 秒）を見分ける
        self._start(banner=1.5, auth=1.5)
        started = time.monotonic()
        sock = self._raw()
        stop = threading.Event()
        self.addCleanup(stop.set)

        def trickle():
            while not stop.wait(0.2):
                try:
                    sock.sendall(b"x")
                except OSError:
                    return

        threading.Thread(target=trickle, daemon=True).start()
        self.assertTrue(self._closed_within(sock, 4.3),
                        "改行の無いバイトを少しずつ送る接続が閉じられない")
        self.assertGreaterEqual(time.monotonic() - started, 2.6,
                                "鍵交換の期限（banner + auth）より前に閉じられた")
        self.assertEqual(self._wait_held(0), 0, "閉じた接続の枠が返らない")

    def test_a_slow_key_exchange_inside_the_deadline_still_logs_in(self):
        import paramiko
        # banner・auth の片方だけの期限（1.5 秒）より 0.5 秒長く、鍵交換の
        # 期限（3.0 秒）より 1.0 秒短く止まる（残りの 1.0 秒で鍵交換を済ませる）
        self._start(banner=1.5, auth=1.5)
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        transport = slow_transport_class(2.0)(sock)
        self.addCleanup(transport.close)
        transport.start_client(timeout=10)
        transport.auth_password(USER, PASSWORD)
        sftp = paramiko.SFTPClient.from_transport(transport)
        self.assertEqual(sftp.listdir("."), [])
        sftp.close()

    def test_a_pause_in_the_key_exchange_longer_than_the_keepalive_still_logs_in(self):
        import paramiko
        # keepalive の間隔（1 秒）より長く、鍵交換の期限（11 秒）より短く止まる
        self._start(banner=1.0, auth=10.0, keepalive=1.0)
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        transport = slow_transport_class(2.5)(sock)
        self.addCleanup(transport.close)
        transport.start_client(timeout=10)
        transport.auth_password(USER, PASSWORD)
        sftp = paramiko.SFTPClient.from_transport(transport)
        self.assertEqual(sftp.listdir("."), [])
        sftp.close()

    def test_the_stop_signal_ends_the_key_exchange_wait_at_once(self):
        # 期限は既定のまま（45 秒）。停止の合図だけを立て、ソケットは閉じない
        self._start(banner=15.0, auth=30.0)
        sock = self._stall_after_kexinit()
        self.assertEqual(self._wait_held(1), 1)
        time.sleep(0.5)             # 鍵交換の待ちに入るのを待つ
        self.server._stop_event.set()
        self.assertTrue(self._closed_within(sock, 3.0),
                        "停止の合図を立てても、鍵交換の待ちが抜けない")
        self.assertEqual(self._wait_held(0), 0, "閉じた接続の枠が返らない")


if __name__ == "__main__":
    unittest.main()
