# -*- coding: utf-8 -*-
"""長い名前のダウンロードで置き換えに失敗しても、残した写しの在り処が表示から消えないことを検証する。

置き換えに失敗したダウンロードは、落とした内容を一時名に残し、その絶対パスを
エラー文の末尾（「落とした内容は <一時名> に残っています」）で知らせる。
一方、パネルは長いエラー文を表示の上限（500 文字）で切っていた。先頭だけを
残す切り方だったので、保存先の名前が長い（名前は文中に 2 回入る）と文が上限を
超え、パネル下の表示と警告から一時名のパスが丸ごと消えていた。

表示に使う文は先頭と末尾の両方を残して切ること。末尾の在り処の案内が残ること。
長い名前の一時名のパスは 250 文字を超えうるので、先頭と末尾を半分ずつにする
切り方ではパスが欠ける。

保存先の名前の長さは、試験のフォルダの長さから決める（TEMP の長さに依らず、
文が上限を超え・一時名のパスが 250 文字を超え・パスと結びの言葉が末尾の枠に
収まる場面を作る）。そういう長さを選べない深いフォルダや、その長さのパスを
作れない環境（260 文字を超えるパスが無効など）では、理由を書いて飛ばす。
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

LIMIT = 500
NEW = b"new config\n"
# 表示の切り方で、末尾に残る文字数（SFTPPanel.clip_for_display）と、
# 先頭と末尾を半分ずつにした場合の末尾の文字数
TAIL = 350
HALF = LIMIT // 2
KEPT_END = " に残っています"
# 一時名で名前に足される長さ（'.' + 乱数 8 文字 + '.netbelt-part'）と、
# 一時名の上限（SFTPManager.TMP_NAME_LIMIT。超えるぶんは名前の後ろを切る）
TMP_EXTRA = len(".") + 8 + len(".netbelt-part")
TMP_NAME_LIMIT = 255
# 2 通りの文のうち短いほう（置き換えを断られたとき）の、名前とパス以外の長さ
MESSAGE_OVERHEAD = len("ダウンロードエラー: 保存先 '' へ置き換えられませんでした"
                       "（Access is denied）。落とした内容は " + KEPT_END)
# NTFS の名前 1 つの上限
NAME_MAX = 255


def choose_name_length(folder_len):
    """(保存先の名前の長さ, 一時名の絶対パスの長さ) を返す。選べなければ None。

    文が上限を超え、一時名のパスが 250 文字を超え（半分ずつの切り方では欠ける）、
    パスと結びの言葉が末尾の枠に収まる長さのうち、いちばん長い名前を選ぶ。
    """
    for stem in range(NAME_MAX - len(".cfg"), 0, -1):
        n = stem + len(".cfg")
        part = folder_len + 1 + min(n + TMP_EXTRA, TMP_NAME_LIMIT)
        if (part > HALF and part + len(KEPT_END) <= TAIL
                and MESSAGE_OVERHEAD + n + part > LIMIT):
            return n, part
    return None


class SftpErrorLongKeepsKeptCopyPathTest(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from core.sftp_manager import SFTPManager
        self.dir = tempfile.mkdtemp(prefix="netbelt-dl-long-keep-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        chosen = choose_name_length(len(self.dir))
        if chosen is None:
            self.skipTest("the temp folder is too deep (%d chars) to make "
                          "the error pass %d chars and keep the temporary "
                          "path in the last %d" % (len(self.dir), LIMIT, TAIL))
        name_len, self.part_len = chosen
        self.name = "c" * (name_len - len(".cfg")) + ".cfg"
        # 製品を動かす前に、一時名と同じ長さのパスを作れるか確かめる
        probe = os.path.join(self.dir,
                             "p" * (self.part_len - len(self.dir) - 1))
        try:
            with open(probe, "wb"):
                pass
            os.remove(probe)
        except OSError as e:
            self.skipTest("this file system cannot hold a %d-char path: %s"
                          % (self.part_len, e))
        self.target = os.path.join(self.dir, self.name)
        m = self.m = SFTPManager()
        m.is_connected = True
        m.current_path = "/flash"
        m.sftp_client = mock.Mock()
        m.sftp_client.get_channel.return_value.closed = False

        def fake_get(remote, local, callback=None, **kwargs):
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

    def _failed_download_message(self, rename_error):
        with mock.patch("core.sftp_manager.os.rename",
                        side_effect=rename_error):
            self.m.download_file("/flash/" + self.name, self.target,
                                 overwrite=False)
            self.assertTrue(self._pump(lambda: self.errors or self.done),
                            "ダウンロードの結果が届かない")
        self.assertEqual(self.done, [])
        self.assertEqual(len(self.errors), 1, self.errors)
        parts = glob.glob(os.path.join(self.dir, "*.netbelt-part"))
        self.assertEqual(len(parts), 1, os.listdir(self.dir))
        # 前提: 一時名のパスが見込みどおりの長さ（250 文字超・末尾の枠に収まる）
        self.assertEqual(len(parts[0]), self.part_len, parts[0])
        message = self.errors[0]
        self.assertGreater(len(message), LIMIT,
                           "前提: 文が表示の上限を超えていない")
        self.assertTrue(message.endswith(parts[0] + " に残っています"),
                        message[-120:])
        return message, parts[0]

    def _show(self, message):
        from ui.sftp_panel import SFTPPanel
        panel = SFTPPanel()
        manager = mock.Mock()
        manager.current_path = "/flash"
        manager.get_current_path.return_value = "/flash"
        panel.set_sftp_manager(manager, "rtrA")
        type(self)._keep += [panel, manager]
        with mock.patch("ui.sftp_panel.QMessageBox.warning") as warning:
            panel._on_error(message)
        warning.assert_called_once()
        return panel.status_label.text(), warning.call_args[0][2]

    def _assert_where_is_shown(self, message, part):
        status, shown = self._show(message)
        for text in (status, shown):
            self.assertIn(part, text, "残した写しの在り処が表示から消えた")
            self.assertTrue(text.endswith("に残っています"), text[-80:])
            self.assertLessEqual(len(text), LIMIT + 60)

    def test_a_refused_replace_of_a_long_name_keeps_the_copy_path(self):
        """置き換えを断られたとき（別のプロセスが開いているなど）の文。"""
        message, part = self._failed_download_message(
            PermissionError(13, "Access is denied"))
        self.assertIn("置き換えられませんでした", message)
        self._assert_where_is_shown(message, part)

    def test_a_target_created_meanwhile_keeps_the_copy_path(self):
        """転送のあいだに保存先が作られていたときの文。"""
        message, part = self._failed_download_message(
            FileExistsError(17, "File exists"))
        self.assertIn("が作られました", message)
        self._assert_where_is_shown(message, part)


if __name__ == "__main__":
    unittest.main()
