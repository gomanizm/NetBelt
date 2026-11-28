# -*- coding: utf-8 -*-
"""ダウンロードの先読みの上限が、受信ウィンドウに入り切る件数より大きいことを検証する。

paramiko の get() は、先読みで送った READ の未応答が 0 件になった時点で
先読みを終えたと見なし、以後は 1 件ずつの同期読みに切り替える。先読み
スレッドがあとから送った要求の応答は読まれずに溜まり続け、メモリが
ファイルの残りの大きさぶん増える。上限が受信ウィンドウ（既定 2 MB）に
入り切る件数以下だと、速い相手では応答が全部手元に届いて読み切られ、
未応答が 0 件になってこの転落が起きる。
"""
import sys
import unittest

import paramiko.common

sys.path.insert(0, "src")

# paramiko の get() が 1 件の READ で求める大きさ（SFTPFile.MAX_REQUEST_SIZE）
_READ_SIZE = 32768


class DownloadPrefetchCapExceedsWindowTest(unittest.TestCase):
    def test_the_prefetch_cap_exceeds_what_the_receive_window_holds(self):
        from core.sftp_manager import SFTPManager
        fits_in_window = paramiko.common.DEFAULT_WINDOW_SIZE // _READ_SIZE
        self.assertGreater(
            SFTPManager._PREFETCH_REQUESTS, fits_in_window,
            "先読みの上限が受信ウィンドウに入り切る件数（%d）以下なので、"
            "速い相手からのダウンロードが同期読みに落ちる" % fits_in_window)


if __name__ == "__main__":
    unittest.main()
