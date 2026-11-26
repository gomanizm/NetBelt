# -*- coding: utf-8 -*-
"""名前にバックスラッシュを含むリモートの項目でも、完了の文面に名前の全体が出ることを検証する。

完了の文面（ダウンロード完了・ディレクトリ作成・削除完了・名前変更完了・
パーミッション変更完了）は、リモートのパスに os.path.basename を掛けて名前を
取り出していた。Windows の os.path.basename は \\ も区切りとして扱うので、
機器の名前に \\ が含まれると、名前の後ろの一部だけが出ていた
（例: 'a\\b.txt' の削除が「削除完了: b.txt」）。

リモートのパスの区切りは / だけ。名前は posixpath で取り出すこと。
"""
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, "src")

NAME = "a" + chr(92) + "b.txt"
REMOTE = "/flash/" + NAME


class SftpCompletionNameWithBackslashTest(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from core.sftp_manager import SFTPManager
        m = self.m = SFTPManager()
        m.is_connected = True
        m.current_path = "/flash"
        m.sftp_client = mock.Mock()
        m.sftp_client.get_channel.return_value.closed = False

        def fake_get(remote, local, callback=None, **kwargs):
            with open(local, "wb") as f:
                f.write(b"data\n")
        m.sftp_client.get.side_effect = fake_get
        self.done, self.errors = [], []
        m.transfer_complete.connect(self.done.append)
        m.error_occurred.connect(self.errors.append)
        patcher = mock.patch.object(SFTPManager, "_refresh_listing")
        patcher.start()
        self.addCleanup(patcher.stop)
        type(self)._keep.append(m)

    def _pump(self, check, seconds=5.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            self.app.processEvents()
            if check():
                return True
            time.sleep(0.01)
        return False

    def _assert_done(self, label):
        self.assertTrue(self._pump(lambda: self.errors or self.done),
                        "結果が届かない")
        self.assertEqual(self.errors, [])
        self.assertEqual(self.done, ["%s: %s" % (label, NAME)])

    def test_download_names_the_whole_remote_name(self):
        folder = tempfile.mkdtemp(prefix="netbelt-bs-name-")
        self.addCleanup(shutil.rmtree, folder, True)
        self.m.download_file(REMOTE, os.path.join(folder, "a_b.txt"),
                             overwrite=False)
        self._assert_done("ダウンロード完了")

    def test_make_directory_names_the_whole_name(self):
        self.m.create_directory(REMOTE)
        self._assert_done("ディレクトリ作成")

    def test_delete_names_the_whole_name(self):
        self.m.delete_item(REMOTE)
        self._assert_done("削除完了")

    def test_rename_names_the_whole_new_name(self):
        self.m.rename_item("/flash/old.txt", REMOTE)
        self._assert_done("名前変更完了")

    def test_change_permissions_names_the_whole_name(self):
        self.m.change_permissions(REMOTE, 0o644)
        self._assert_done("パーミッション変更完了")


if __name__ == "__main__":
    unittest.main()
