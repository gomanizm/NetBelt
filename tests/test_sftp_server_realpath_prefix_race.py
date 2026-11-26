# -*- coding: utf-8 -*-
"""内蔵 SFTP サーバーで、realpath が一時的に \\\\?\\ 付きのパスを返してもルート配下を断らないことを検証する。

何が起きていたか: os.path.realpath（Python 3.11 の ntpath）は、まだ無いパスを調べて
いる間に途中のフォルダが別の接続に作られると、1 回目と確かめの 2 回目で失敗の理由が
変わり、\\\\?\\ 付きのまま返す。_get_real_path はそれをルートとの前方一致で比べるので、
ルート配下の正しいパスを Access denied で断り、まだ無いフォルダへの同時アップロードの
一部が失敗していた。

どう直したか: 入力に \\\\?\\ が無いのに結果に付いて返ったときだけ、realpath を最大 2 回
やり直す。閉じ込めの判定（ルートの外を断る）はそのまま。

確かめ方: os.path.realpath を差し替え、対象のパスへの返り値に \\\\?\\ を付ける。
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, "src")

LONG_PREFIX = "\\\\?\\"


class SftpServerRealpathPrefixRaceTest(unittest.TestCase):
    def setUp(self):
        from core.sftp_server import SFTPServerHandler, _OpenWriters
        self.root = tempfile.mkdtemp(prefix="netbelt-sftp-realpath-")
        self.outside = tempfile.mkdtemp(prefix="netbelt-sftp-realpath-out-")
        self.handler = SFTPServerHandler(None, self.root, open_writers=_OpenWriters())
        self.real_realpath = os.path.realpath
        self.target = os.path.join(self.real_realpath(self.root), "newdir", "b.txt")

    def _patch_realpath(self, answers):
        """対象のパスへの realpath の返り値を answers の順に返す（尽きたら最後を繰り返す）。
        ほかのパスは本物の realpath に任せる"""
        real_realpath = self.real_realpath
        target = os.path.normcase(self.target)
        calls = []

        def fake_realpath(path, *args, **kwargs):
            if os.path.normcase(os.fspath(path)) != target:
                return real_realpath(path, *args, **kwargs)
            calls.append(path)
            return answers[min(len(calls), len(answers)) - 1]

        patcher = mock.patch("os.path.realpath", fake_realpath)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_a_prefixed_answer_that_resolves_inside_the_root_on_retry_is_accepted(self):
        from paramiko import SFTPHandle
        self._patch_realpath([LONG_PREFIX + self.target, self.target])
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        handle = self.handler.open("/newdir/b.txt", flags, None)
        self.assertIsInstance(handle, SFTPHandle,
                              "realpath が一時的に \\\\?\\ 付きを返すと、ルート配下の open が断られる")
        handle.close()
        self.assertTrue(os.path.exists(self.target))

    def test_a_path_that_stays_prefixed_is_still_refused(self):
        calls = self._patch_realpath([LONG_PREFIX + self.target])
        with self.assertRaises(IOError):
            self.handler._get_real_path("/newdir/b.txt")
        # やり直しは最大 2 回（1 回目と合わせて 3 回）
        self.assertEqual(len(calls), 3)

    def test_a_retry_that_resolves_outside_the_root_is_still_refused(self):
        escaped = os.path.join(self.real_realpath(self.outside), "b.txt")
        self._patch_realpath([LONG_PREFIX + escaped, escaped])
        with self.assertRaises(IOError):
            self.handler._get_real_path("/newdir/b.txt")

    def test_a_path_that_leaves_the_root_is_still_refused(self):
        with self.assertRaises(IOError):
            self.handler._get_real_path("/../" + os.path.basename(self.outside) + "/b.txt")

    def test_a_plain_path_inside_the_root_is_resolved_once(self):
        calls = self._patch_realpath([self.target])
        self.assertEqual(self.handler._get_real_path("/newdir/b.txt"), self.target)
        self.assertEqual(len(calls), 1)

    def test_an_input_that_already_has_the_prefix_is_not_retried(self):
        from core.sftp_server import _resolve_real_path
        calls = []
        answer = LONG_PREFIX + self.target

        def fake_realpath(path, *args, **kwargs):
            calls.append(path)
            return answer

        with mock.patch("os.path.realpath", fake_realpath):
            self.assertEqual(_resolve_real_path(LONG_PREFIX + self.target), answer)
        # 入力に \\?\ が付いていれば、結果に付いていてもやり直さない
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
