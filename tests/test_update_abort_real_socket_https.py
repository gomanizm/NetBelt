# -*- coding: utf-8 -*-
"""中止（abort）が、https（ssl で包んだソケット）で止まった受信もすぐに打ち切ることを検証する。

本番の更新は https で取るので、応答の下のソケットは ssl.SSLSocket になる。
tests/test_update_abort_real_socket.py は http だけを見ており、
_close_raw_socket が ssl.SSLSocket を扱えなくなっても落ちない（その場合、
本番では中止しても読み取りのタイムアウトまで受信と .part が残る）。

ここでは 127.0.0.1 の自己署名の証明書を一時フォルダに作り、テストの間だけ
REQUESTS_CA_BUNDLE で信頼させて、ヘッダと本文の一部だけ送って黙る
https のサーバーへつなぐ。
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

# 中止してから受信が終わるまでの許容（相手を黙らせておく時間より十分短い）
PROMPT = 5.0
HOLD_SECONDS = 60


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


class _StalledTlsServer:
    """TLS でヘッダと本文の先頭 10 バイトだけ送り、あとは黙るサーバー。"""

    def __init__(self, cert, key):
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert, key)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.release = threading.Event()
        self.conns = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        self.conns.append(conn)
        try:
            conn = self.ctx.wrap_socket(conn, server_side=True)
            self.conns.append(conn)
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\n"
                         b"Content-Length: 1000\r\n"
                         b"Content-Type: application/octet-stream\r\n"
                         b"\r\n" + b"x" * 10)
        except (OSError, ValueError):
            return
        self.release.wait(HOLD_SECONDS)

    def close(self):
        self.release.set()
        for conn in self.conns:
            try:
                conn.close()
            except OSError:
                pass
        try:
            self.sock.close()
        except OSError:
            pass


class AbortRealTlsSocketTest(unittest.TestCase):

    def test_abort_ends_a_stalled_https_download_promptly(self):
        """https でも、中止後すぐに受信が終わり、.part が残らないこと。"""
        from core.version_manager import VersionManager

        cert, key = _make_cert(tempfile.mkdtemp(prefix="nb-cert-"))
        # 自己署名の証明書を信頼させ、プロキシの環境変数があっても
        # 127.0.0.1 へ直接つなぐ（テストの間だけ）
        env = mock.patch.dict(os.environ, {
            "REQUESTS_CA_BUNDLE": cert,
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost"})
        env.start()
        self.addCleanup(env.stop)

        server = _StalledTlsServer(cert, key)
        self.addCleanup(server.close)
        update_dir = tempfile.mkdtemp(prefix="nb-abort-tls-")

        mgr = VersionManager()
        mgr.UPDATE_DIR = update_dir
        result = {}

        def run():
            base = "https://127.0.0.1:%d/" % server.port
            result["path"] = mgr.download_update(
                base + "a.zip", sha256_url=base + "a.zip.sha256")

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        deadline = time.monotonic() + 10
        while mgr._response is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNotNone(mgr._response, "受信が始まらない")
        # 本番と同じ経路（ssl で包んだソケット）を通っていること
        sock = mgr._response.raw._connection.sock
        self.assertIsInstance(sock, ssl.SSLSocket)
        # 受信ループが recv で止まるまで待つ
        time.sleep(0.5)

        mgr.abort()
        worker.join(PROMPT)

        self.assertFalse(worker.is_alive(),
                         "中止から %.0f 秒たっても受信が終わらない" % PROMPT)
        self.assertIsNone(result.get("path"))
        self.assertEqual(
            [n for n in os.listdir(update_dir) if n.endswith(".part")], [])


if __name__ == "__main__":
    unittest.main()
