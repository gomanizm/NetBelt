# -*- coding: utf-8 -*-
"""置き換えに失敗したときの案内が、一時名の有無で正しく分かれることを検証する。

落とし終えたあと最終名への置き換えに失敗すると、一時名に写しが残っている
と案内する。ところが置き換えの直前に一時名が消えていた（ウイルス対策の
隔離・掃除ツール）り、保存先のフォルダごと見えなくなっていた（USB の
抜き差し・ネットワークドライブの切断）りすると、案内した場所には何も無い。
利用者は残っていると読んで落とし直さず、あとで探しても見つからない。

一時名が無いときは、見つからないので落とし直すよう案内すること。一時名が
在るときは、これまでどおり残っている場所を案内すること。
"""
import glob
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, "src")

OLD = b"old config\n"
NEW = b"new config\n"


class DownloadReplaceFailureMissingCopyTest(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from core.sftp_manager import SFTPManager
        self.dir = tempfile.mkdtemp(prefix="netbelt-dl-replace-missing-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.target = os.path.join(self.dir, "backup.cfg")
        with open(self.target, "wb") as f:
            f.write(OLD)
        m = self.m = SFTPManager()
        m.is_connected = True
        m.current_path = "/flash"
        m.sftp_client = mock.Mock()
        m.sftp_client.get_channel.return_value.closed = False
        self.tmp_names = []

        def fake_get(remote, local, callback=None, **kwargs):
            self.tmp_names.append(local)
            with open(local, "wb") as f:
                f.write(NEW)
        m.sftp_client.get.side_effect = fake_get
        self.done, self.errors = [], []
        m.transfer_complete.connect(self.done.append)
        m.error_occurred.connect(self.errors.append)
        type(self)._keep.append(m)

    def _pump(self, check, seconds=5.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            self.app.processEvents()
            if check():
                return True
            time.sleep(0.01)
        return False

    def _download_with_failing_replace(self, remove_tmp, overwrite):
        def failing_replace(src, dst, *args, **kwargs):
            if remove_tmp:
                os.remove(src)
                raise FileNotFoundError(2, "No such file", src)
            raise PermissionError(13, "Access is denied", dst)
        name = "replace" if overwrite else "rename"
        with mock.patch("core.sftp_manager.os.%s" % name,
                        side_effect=failing_replace):
            self.m.download_file("/flash/backup.cfg", self.target,
                                 overwrite=overwrite)
            self.assertTrue(self._pump(lambda: self.errors or self.done),
                            "ダウンロードの結果が届かない")
        self.assertEqual(self.done, [], "失敗したのに完了と知らせた")
        self.assertEqual(len(self.errors), 1, self.errors)
        self.assertEqual(len(self.tmp_names), 1, self.tmp_names)
        return self.errors[0], self.tmp_names[0]

    def _assert_says_missing(self, message, tmp):
        self.assertFalse(os.path.exists(tmp))
        self.assertNotIn("残っています", message,
                         "消えた一時名を残っていると案内した: %s" % message)
        self.assertIn("見つかりません", message, message)
        self.assertIn("落とし直してください", message, message)
        self.assertIn(tmp, message, "一時名が案内に無い: %s" % message)

    def test_a_vanished_copy_is_not_reported_as_kept_on_replace(self):
        """上書きの置き換えで一時名が消えていたら、見つからないと案内すること。"""
        message, tmp = self._download_with_failing_replace(
            remove_tmp=True, overwrite=True)
        self._assert_says_missing(message, tmp)
        with open(self.target, "rb") as f:
            self.assertEqual(f.read(), OLD, "既存の保存先が変わった")

    def test_a_vanished_copy_is_not_reported_as_kept_on_rename(self):
        """承認なしの改名で一時名が消えていたら、見つからないと案内すること。"""
        os.remove(self.target)
        message, tmp = self._download_with_failing_replace(
            remove_tmp=True, overwrite=False)
        self._assert_says_missing(message, tmp)

    def test_a_kept_copy_is_still_reported_as_kept(self):
        """一時名が在るときは、これまでどおり残っている場所を案内すること。"""
        message, tmp = self._download_with_failing_replace(
            remove_tmp=False, overwrite=True)
        self.assertTrue(os.path.exists(tmp))
        self.assertEqual(glob.glob(os.path.join(self.dir, "*.netbelt-part")),
                         [tmp])
        self.assertIn("落とした内容は %s に残っています" % tmp, message)
        self.assertNotIn("落とし直してください", message, message)


if __name__ == "__main__":
    unittest.main()
