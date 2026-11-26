# -*- coding: utf-8 -*-
"""流れているダウンロードを中止したとき、ログが「中止しました」になることを検証する。

何が起きていたか。DownloadThread.cancel() は中止の旗を立てた直後に
VersionManager.abort() を呼び、abort() は下のソケットをすぐに閉じる。
受信が次のチャンクで旗を見るより先に、閉じられたソケットの読み取りが
失敗すると、一般の except 節が「ダウンロードエラー: Connection broken…」と
記録していた。利用者が止めただけなのに、ログでは通信の障害に見える。

本番と同じ https で確かめる（平文の http では読み取りの失敗が起きにくい）。
127.0.0.1 の自己署名の証明書を一時フォルダに作り、テストの間だけ
REQUESTS_CA_BUNDLE で信頼させる。中止していない本物の切断では、今までどおり
「ダウンロードエラー」と出ることも見る。

中止が「受信が旗を見た直後・次の読み取りの前」に入り、abort() の片付けが
次の読み取りより先に終わると、受信は例外なしで途中で終わる（1.3.4 にもある
別の競合）。その回は except 節を通らないので、ここでは数えずにやり直す。
"""
import datetime
import ipaddress
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, "src")

ROUNDS = 20
CANCELLED = "ダウンロードを中止しました"
ERROR = "ダウンロードエラー"
COMPLETED = "ダウンロード完了"


def _make_cert(directory):
    """127.0.0.1 用の自己署名証明書を作り、(cert_path, key_path) を返す。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(
            [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None),
                       critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = os.path.join(directory, "cert.pem")
    key_path = os.path.join(directory, "key.pem")
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption()))
    return cert_path, key_path


class _TlsServer:
    """127.0.0.1 の HTTPS サーバー。

    flowing=True: 相手が切るまで本文を送り続ける。
    flowing=False: 本文の一部だけ送って接続を切る（Content-Length に届かない）。
    stall_after（flowing=True のときだけ）: 本文をこのバイト数だけ送ったら、
    接続を開いたまま黙る（受信は次の読み取りで待ち続ける）。
    """

    def __init__(self, cert, key, flowing, stall_after=None):
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert, key)
        self.flowing = flowing
        self.stall_after = stall_after
        self.stop = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(32)
        self.port = self.sock.getsockname()[1]
        self.conns = []
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _accept_loop(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,),
                             daemon=True).start()

    def _serve(self, conn):
        try:
            conn = self.ctx.wrap_socket(conn, server_side=True)
            self.conns.append(conn)
            request = conn.recv(65536)
            # 受信が例外なしで終わった回は、製品がチェックサムを取りに来る。
            # 流れ続ける本文を返すと 2 GB を読みに行くので、短く答えて閉じる
            if b".sha256" in request.split(b"\r\n", 1)[0]:
                conn.sendall(b"HTTP/1.1 200 OK\r\n"
                             b"Content-Length: 64\r\n"
                             b"Connection: close\r\n"
                             b"\r\n" + b"0" * 64)
                conn.close()
                return
            if self.flowing:
                conn.sendall(b"HTTP/1.1 200 OK\r\n"
                             b"Content-Length: 2000000000\r\n"
                             b"Content-Type: application/octet-stream\r\n"
                             b"\r\n")
                if self.stall_after is not None:
                    conn.sendall(b"x" * self.stall_after)
                    self.stop.wait()
                    return
                # 少しずつ間を置いて送る。受信が次のチャンクを待っている間に
                # 中止が来るので、abort() のソケットの閉鎖と読み取りがぶつかる
                block = b"x" * 65536
                while not self.stop.wait(0.002):
                    conn.sendall(block)
            else:
                conn.sendall(b"HTTP/1.1 200 OK\r\n"
                             b"Content-Length: 100000\r\n"
                             b"Content-Type: application/octet-stream\r\n"
                             b"\r\n" + b"x" * 1000)
                conn.close()
        except (OSError, ValueError):
            pass

    def url(self, name):
        return "https://127.0.0.1:%d/%s" % (self.port, name)

    def close(self):
        self.stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        for conn in self.conns:
            try:
                conn.close()
            except OSError:
                pass


class CancelLogWordingTest(unittest.TestCase):

    def setUp(self):
        import core.version_manager as vm_module
        self.logs = []
        patcher = mock.patch.object(
            vm_module, "print", create=True,
            new=lambda *a, **k: self.logs.append(
                " ".join(str(x) for x in a)))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cert, self.key = _make_cert(tempfile.mkdtemp(prefix="nb-cert-"))
        # 自己署名の証明書を信頼させ、プロキシの環境変数があっても
        # 127.0.0.1 へ直接つなぐ（テストの間だけ）
        env = mock.patch.dict(os.environ, {
            "REQUESTS_CA_BUNDLE": self.cert,
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost"})
        env.start()
        self.addCleanup(env.stop)

    def _manager(self):
        from core.version_manager import VersionManager
        mgr = VersionManager()
        mgr.UPDATE_DIR = tempfile.mkdtemp(prefix="nb-cancel-log-")
        return mgr

    def test_cancelling_a_flowing_download_logs_cancelled_not_error(self):
        """旗を立てて abort() しても、ログに「ダウンロードエラー」が出ないこと。"""
        server = _TlsServer(self.cert, self.key, flowing=True)
        self.addCleanup(server.close)
        counted = attempts = 0
        while counted < ROUNDS:
            attempts += 1
            # やり直しにも上限を置く。届かなければ黙って通さずに落とす
            self.assertLessEqual(
                attempts, ROUNDS * 3,
                "%d 回中止して、「中止しました」と出た回が %d 回しかない"
                "（ほかは受信が例外なしで終わった）" % (attempts - 1, counted))
            del self.logs[:]
            mgr = self._manager()
            flag = {"cancel": False}
            result = {}

            def run():
                result["path"] = mgr.download_update(
                    server.url("a.zip"), sha256_url=server.url("a.zip.sha256"),
                    version="9.9.9", cancel_check=lambda: flag["cancel"])

            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            deadline = time.monotonic() + 10
            while mgr._response is None and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertIsNotNone(mgr._response, "受信が始まらない")
            time.sleep(0.05)
            # DownloadThread.cancel() と同じ順（旗 → abort()）
            flag["cancel"] = True
            mgr.abort()
            worker.join(10)

            self.assertFalse(
                worker.is_alive(),
                "%d 回目: 中止から 10 秒たっても download_update が戻らない: %r"
                % (attempts, self.logs))
            self.assertIsNone(result.get("path"))
            self.assertEqual(os.listdir(mgr.UPDATE_DIR), [])
            errors = [ln for ln in self.logs if ERROR in ln]
            self.assertEqual(errors, [], "%d 回目: %r" % (attempts, errors))
            # 受信が例外なしで終わった回は except 節を通らないので数えない
            # （終わること・None・ファイルが残らないこと・エラーの無いことは上で確認済み）
            if any(COMPLETED in ln for ln in self.logs):
                continue
            self.assertTrue(any(CANCELLED in ln for ln in self.logs),
                            "%d 回目: %r" % (attempts, self.logs))
            counted += 1

    def test_a_real_disconnect_still_logs_download_error(self):
        """中止していないときの切断は、今までどおり「ダウンロードエラー」。"""
        server = _TlsServer(self.cert, self.key, flowing=False)
        self.addCleanup(server.close)
        for cancel_check in (lambda: False, None):
            del self.logs[:]
            mgr = self._manager()
            path = mgr.download_update(
                server.url("a.zip"), sha256_url=server.url("a.zip.sha256"),
                version="9.9.9", cancel_check=cancel_check)
            self.assertIsNone(path)
            self.assertEqual(os.listdir(mgr.UPDATE_DIR), [])
            self.assertTrue(any(ERROR in ln for ln in self.logs), self.logs)
            self.assertFalse(any(CANCELLED in ln for ln in self.logs),
                             self.logs)

    def test_cancelling_while_the_read_waits_logs_cancelled_not_error(self):
        """読み取りが相手を待っている間に中止しても「中止しました」になること。

        相手は本文の先頭 16384 バイトだけ送って黙る。受信がそれを受け取って
        次の読み取りで待っている間に旗 → abort() とすると、受信は旗を見る前に
        閉じられたソケットの読み取りで失敗し、必ず一般の except 節を通る
        （流れ続けるサーバーの回と違い、CPU が混んでいても同じ道を通る）。
        """
        server = _TlsServer(self.cert, self.key, flowing=True,
                            stall_after=8192 * 2)
        self.addCleanup(server.close)
        mgr = self._manager()
        flag = {"cancel": False}
        result = {}
        received = threading.Event()

        def progress(_percent, downloaded, _total):
            if downloaded >= 8192 * 2:
                received.set()

        def run():
            result["path"] = mgr.download_update(
                server.url("a.zip"), progress_callback=progress,
                sha256_url=server.url("a.zip.sha256"),
                version="9.9.9", cancel_check=lambda: flag["cancel"])

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        self.assertTrue(received.wait(10), "本文の先頭を受け取らない: %r"
                        % (self.logs,))
        # 受信が次の読み取りで相手を待つまで置く
        time.sleep(0.2)
        # DownloadThread.cancel() と同じ順（旗 → abort()）
        flag["cancel"] = True
        mgr.abort()
        worker.join(10)

        self.assertFalse(worker.is_alive(),
                         "中止から 10 秒たっても download_update が戻らない: %r"
                         % (self.logs,))
        self.assertIsNone(result.get("path"))
        self.assertEqual(os.listdir(mgr.UPDATE_DIR), [])
        self.assertEqual([ln for ln in self.logs if ERROR in ln], [],
                         self.logs)
        self.assertTrue(any(CANCELLED in ln for ln in self.logs), self.logs)


if __name__ == "__main__":
    unittest.main()
