# -*- coding: utf-8 -*-
"""転送の失敗を相手へ返す ERROR の文面に、この PC のパスを載せないことを確かめる。

何が起きていたか: _handle_wrq と _handle_rrq は、OSError の str(e) をそのまま
ERROR 0 の文面にして相手へ送っていた。open() の OSError は realpath 済みの
絶対パス（Windows のユーザー名やフォルダ構成を含む）を持つので、認証の無い相手が
ルートの中のフォルダの名前へ WRQ を出して DATA を 1 つ送るだけで、ルートの場所を
知ることができた。

直した後: 相手へは C の errno の説明（Permission denied など）だけ、errno の無いもの
は固定の Transfer failed を返す。パネルへの通知の全文は今までどおり。
確かめ方: 127.0.0.1 の実ソケット。
"""
import os
import re
import shutil
import socket
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from core import tftp_server  # noqa: E402
from core.tftp_server import TFTPServer, OP_ACK, OP_DATA, OP_ERROR  # noqa: E402


def _req(op, filename):
    return struct.pack("!H", op) + filename.encode() + b"\x00octet\x00"


# ルートのフォルダ名の頭。一時フォルダの途中の名前や英語の文面と重ならない、長く一意な綴り
_ROOT_PREFIX = "nb-tftp-errtext-hidden-root-"
# ドライブの綴り（C: など）
_DRIVE = re.compile(r"[A-Za-z]:")


class ErrorTextHidesPathsTest(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix=_ROOT_PREFIX)
        self.addCleanup(shutil.rmtree, self.root, True)
        os.mkdir(os.path.join(self.root, "adir"))
        self.events = []
        self.srv = TFTPServer(port=0, root_dir=self.root,
                              on_event=lambda *a: self.events.append(a))
        self.srv.start()
        self.addCleanup(self.srv.stop)

    def _client(self):
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(c.close)
        c.bind(("127.0.0.1", 0))
        c.settimeout(3)
        return c

    def _upload_error(self, name):
        c = self._client()
        c.sendto(_req(2, name), ("127.0.0.1", self.srv.port))
        ack0, worker = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", ack0[:4]), (OP_ACK, 0))
        c.sendto(struct.pack("!HH", OP_DATA, 1) + b"abc", worker)
        reply, _ = c.recvfrom(1024)
        self.assertEqual(struct.unpack("!HH", reply[:4]), (OP_ERROR, 0))
        return reply[4:].rstrip(b"\x00").decode("utf-8")

    def _assert_no_path(self, text):
        """区切り文字・ドライブの綴り・ルートの実パスとフォルダ名が載っていないこと。

        パスの要素の部分一致では見ない。一時フォルダの途中の名前（tory・miss など）が
        固定の英語の文面の一部だと、製品と無関係に落ちるため。大小は無視して比べる
        """
        msg = "相手へ返す文面にこの PC のパスが載っている: %r" % text
        self.assertNotIn("\\", text, msg)
        self.assertNotIn("/", text, msg)
        self.assertIsNone(_DRIVE.search(text), msg)
        low = os.path.normcase(text)
        for path in (self.root, os.path.realpath(self.root)):
            self.assertNotIn(os.path.normcase(path), low, msg)
            self.assertNotIn(os.path.normcase(os.path.basename(path)), low, msg)
        self.assertNotIn(os.path.normcase(_ROOT_PREFIX), low, msg)

    def _wait_protocol_error(self):
        end = time.monotonic() + 3
        while time.monotonic() < end:
            reasons = [e[2][1] for e in self.events if e[0] == "protocol_error"]
            if reasons:
                return reasons
            time.sleep(0.05)
        return []

    def test_upload_to_a_folder_name(self):
        text = self._upload_error("adir")
        self._assert_no_path(text)
        self.assertEqual(text, "Permission denied")
        # パネルへの通知は全文のまま（パスを含む）
        reasons = self._wait_protocol_error()
        self.assertEqual(len(reasons), 1)
        self.assertTrue(reasons[0].startswith("アップロード失敗: "), reasons)
        self.assertIn("adir", reasons[0])

    def test_upload_into_a_missing_folder(self):
        text = self._upload_error("nodir/x.cfg")
        self._assert_no_path(text)
        self.assertEqual(text, "No such file or directory")

    def test_download_that_cannot_be_read(self):
        with open(os.path.join(self.root, "locked.cfg"), "wb") as f:
            f.write(b"x")
        target = os.path.realpath(os.path.join(self.root, "locked.cfg"))
        denied = PermissionError(13, "Permission denied", target)
        with mock.patch.object(tftp_server.os.path, "getsize", side_effect=denied):
            c = self._client()
            c.sendto(_req(1, "locked.cfg"), ("127.0.0.1", self.srv.port))
            reply, _ = c.recvfrom(1024)
            reasons = self._wait_protocol_error()
        self.assertEqual(struct.unpack("!HH", reply[:4]), (OP_ERROR, 0))
        text = reply[4:].rstrip(b"\x00").decode("utf-8")
        self._assert_no_path(text)
        self.assertEqual(text, "Permission denied")
        self.assertEqual(len(reasons), 1)
        self.assertIn("locked.cfg", reasons[0])


class PeerReasonTest(unittest.TestCase):
    """errno の無い失敗は固定の文面にする"""

    def test_winerror_only(self):
        e = OSError(None, "既存の接続はリモート ホストに強制的に切断されました。",
                    r"C:\secret\path", 10054)
        self.assertEqual(tftp_server._peer_reason(e), "Transfer failed")

    def test_struct_error(self):
        self.assertEqual(tftp_server._peer_reason(struct.error("unpack requires")),
                         "Transfer failed")

    def test_c_errno(self):
        e = FileNotFoundError(2, "No such file or directory", r"C:\secret\x.cfg")
        self.assertEqual(tftp_server._peer_reason(e), "No such file or directory")


if __name__ == "__main__":
    unittest.main()
