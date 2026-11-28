"""TFTP の転送用ソケットも、待受と同じく排他で bind されていることを確かめる。

待受のソケットは set_exclusive_bind（SO_EXCLUSIVEADDRUSE）で守っていたが、
WRQ / RRQ ごとに開く転送用のソケットは素のまま 0.0.0.0 へ bind していた。
Windows では特定アドレスの bind がワイルドカードの bind より優先されるので、
同じ PC の別のプロセスが 127.0.0.1（や LAN の IP）の同じ番号へ bind でき
（SO_REUSEADDR が無くても）、機器から届く DATA / ACK を横取りできた。

ここでは転送の途中で、サーバの転送用ポート P へ別のソケットで bind を試み、
SO_REUSEADDR の有無どちらでも OSError になることを確かめる。そのあと元の
クライアントで転送が最後まで終わり、中身が合っていることも確かめる。
set_exclusive_bind は Windows 以外では何もしないので、bind の失敗を求める
部分は Windows でだけ確かめる。
"""
import os
import shutil
import socket
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, "src")

from core.tftp_server import TFTPServer

OP_RRQ = 1
OP_WRQ = 2
OP_DATA = 3
OP_ACK = 4
OP_OACK = 6

BLKSIZE = 512
# 512 + 512 + 172 → 3 ブロック（途中で横取りを試みても、残りが続く大きさ）
PAYLOAD = bytes(range(256)) * 4 + b"tail-of-config" * 12 + b"0123"


def _request(op, filename, options=None):
    pkt = struct.pack("!H", op) + filename.encode() + b"\x00octet\x00"
    for key, value in (options or {}).items():
        pkt += key.encode() + b"\x00" + value.encode() + b"\x00"
    return pkt


class TftpTransferSocketExclusiveBindTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="netbelt-xbind-")
        # サーバーの停止より後に消えるよう、直後に登録する（後入れ先出し）
        self.addCleanup(shutil.rmtree, self.root, True)
        self.srv = TFTPServer(port=0, root_dir=self.root)
        self.srv._timeout = 1.0
        self.srv.start()
        self.addCleanup(self.srv.stop)
        self.port = self.srv.port

    def _client(self):
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        c.settimeout(3)
        self.addCleanup(c.close)
        return c

    def _assert_port_cannot_be_taken(self, port):
        """127.0.0.1:port へ別のソケットが bind できないこと（Windows でだけ見る）"""
        if sys.platform != "win32":
            return
        for reuse in (True, False):
            with self.subTest(reuse_addr=reuse):
                other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    if reuse:
                        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    with self.assertRaises(OSError,
                                           msg="転送用ポートへ別のソケットが bind できた"):
                        other.bind(("127.0.0.1", port))
                finally:
                    # bind できてしまった場合も、すぐ閉じて転送を元へ戻す
                    other.close()

    def _upload(self, filename, options=None):
        c = self._client()
        c.sendto(_request(OP_WRQ, filename, options), ("127.0.0.1", self.port))
        first, srvaddr = c.recvfrom(2048)
        op = struct.unpack("!H", first[:2])[0]
        if options:
            self.assertEqual(op, OP_OACK)
        else:
            self.assertEqual(first, struct.pack("!HH", OP_ACK, 0))

        self._assert_port_cannot_be_taken(srvaddr[1])

        blocks = [PAYLOAD[i:i + BLKSIZE] for i in range(0, len(PAYLOAD), BLKSIZE)]
        if len(blocks[-1]) == BLKSIZE:
            blocks.append(b"")
        for n, chunk in enumerate(blocks, start=1):
            c.sendto(struct.pack("!HH", OP_DATA, n) + chunk, srvaddr)
            ack, a = c.recvfrom(2048)
            self.assertEqual(a, srvaddr)
            self.assertEqual(ack, struct.pack("!HH", OP_ACK, n))
        # 最終 ACK はファイルを閉じてから返るので、ここで読んでよい
        with open(os.path.join(self.root, filename), "rb") as f:
            self.assertEqual(f.read(), PAYLOAD)

    def _download(self, filename, options=None):
        with open(os.path.join(self.root, filename), "wb") as f:
            f.write(PAYLOAD)
        c = self._client()
        c.sendto(_request(OP_RRQ, filename, options), ("127.0.0.1", self.port))
        first, srvaddr = c.recvfrom(2048)
        op = struct.unpack("!H", first[:2])[0]
        got = b""
        if options:
            self.assertEqual(op, OP_OACK)
            self._assert_port_cannot_be_taken(srvaddr[1])
            c.sendto(struct.pack("!HH", OP_ACK, 0), srvaddr)
            pkt, a = c.recvfrom(2048)
            self.assertEqual(a, srvaddr)
        else:
            self.assertEqual(op, OP_DATA)
            self._assert_port_cannot_be_taken(srvaddr[1])
            pkt = first
        expected = 1
        while True:
            self.assertEqual(struct.unpack("!HH", pkt[:4]), (OP_DATA, expected))
            chunk = pkt[4:]
            got += chunk
            c.sendto(struct.pack("!HH", OP_ACK, expected), srvaddr)
            if len(chunk) < BLKSIZE:
                break
            expected += 1
            pkt, a = c.recvfrom(2048)
            self.assertEqual(a, srvaddr)
        self.assertEqual(got, PAYLOAD)

    def test_wrq_transfer_port_is_exclusive(self):
        self._upload("xbind-up.cfg")

    def test_wrq_with_options_transfer_port_is_exclusive(self):
        self._upload("xbind-up-opt.cfg", {"blksize": str(BLKSIZE)})

    def test_rrq_transfer_port_is_exclusive(self):
        self._download("xbind-down.bin")

    def test_rrq_with_options_transfer_port_is_exclusive(self):
        self._download("xbind-down-opt.bin", {"blksize": str(BLKSIZE)})


if __name__ == "__main__":
    unittest.main()
