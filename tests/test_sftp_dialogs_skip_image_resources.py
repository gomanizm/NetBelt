# -*- coding: utf-8 -*-
"""SFTP パネルのダイアログが、機器の文字列の中の画像のパスを開かないことを検証する。

1.3.5 でダイアログの本文を平文にしたが、切り替えは表示（Show）のときだった。
Qt はその前の組版（setVisible の中のレイアウト）で本文を AutoText のリッチテキスト
として組み、<img src> のパスをその時点で開く。そのため、エラーの文面（機器の
STATUS の文）や一覧の名前に <img src="\\\\host\\share\\x"> のようなタグがあると、
画面には文字がそのまま出るのに、NetBelt はそのパス（UNC を含む）を開きに行き、
相手が黙る間は GUI も止まった。ダウンロードの上書き確認は平文化を通っておらず、
名前の &lt; などが展開されて表示された。

最初の組版より前に平文へ切り替えること（パスを開かないこと）、文字はそのまま
表示されることを確かめる。読み込みは、文書が画像を読めなかったときに尋ねる
既定の資源の提供元（QTextDocument.setDefaultResourceProvider）で観測する。
画像のパスは一時フォルダの中の、存在しないファイルを指す。
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, "src")


class SftpDialogsSkipImageResourcesTest(unittest.TestCase):
    _keep = []
    _requested = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtGui import QTextDocument
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        cls._previous_provider = QTextDocument.defaultResourceProvider()

        def provider(url):
            cls._requested.append(url.toString())
            return None
        QTextDocument.setDefaultResourceProvider(provider)

    @classmethod
    def tearDownClass(cls):
        from PyQt6.QtGui import QTextDocument
        # 既定（提供元なし）へは戻せないので、何も返さない提供元に替える
        QTextDocument.setDefaultResourceProvider(
            cls._previous_provider or (lambda url: None))

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="netbelt-sftpimg-")
        self.addCleanup(shutil.rmtree, self.work, True)
        image = os.path.join(self.work, "probe-image.png")
        self.image_url = "file:///" + image.replace("\\", "/")
        self.tag = '<img src="%s">' % self.image_url
        type(self)._requested.clear()

    def _panel(self):
        from ui.sftp_panel import SFTPPanel
        panel = SFTPPanel()
        manager = mock.Mock()
        manager.current_path = "/flash"
        manager.get_current_path.return_value = "/flash"
        panel.set_sftp_manager(manager, "rtrA")
        manager.reset_mock()
        manager.get_current_path.return_value = "/flash"
        type(self)._keep += [panel, manager]
        return panel, manager

    def _inspect_next_dialog(self):
        """次に開くモーダルの本文ラベルを控えてから閉じる"""
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QApplication, QDialog, QLabel
        seen = []
        timer = QTimer()
        timer.setInterval(10)

        def poll():
            dialog = QApplication.activeModalWidget()
            if dialog is None:
                return
            timer.stop()
            for label in dialog.findChildren(QLabel):
                if label.text():
                    seen.append((label.text(), label.textFormat()))
            if isinstance(dialog, QDialog):
                dialog.reject()
            else:
                dialog.close()
        timer.timeout.connect(poll)
        timer.start()
        self.addCleanup(timer.stop)
        type(self)._keep.append(timer)
        return seen

    def _assert_not_loaded_and_plain(self, seen, expected_text):
        from PyQt6.QtCore import Qt
        self.assertEqual(type(self)._requested, [],
                         "機器の文字列の画像のパスを開こうとした")
        matches = [s for s in seen if expected_text in s[0]]
        self.assertTrue(matches, "本文が見つからない: %r" % seen)
        for text, fmt in matches:
            self.assertEqual(fmt, Qt.TextFormat.PlainText, text)

    def test_the_error_warning_does_not_load_the_image(self):
        panel, _ = self._panel()
        seen = self._inspect_next_dialog()
        text = "一覧の取得エラー: Permission denied " + self.tag
        panel._on_error(text)
        self._assert_not_loaded_and_plain(seen, text)

    def test_the_delete_confirmation_does_not_load_the_image(self):
        panel, manager = self._panel()
        name = "cfg" + self.tag + ".txt"
        seen = self._inspect_next_dialog()
        panel._on_delete_selected({
            'name': name, 'size': 1, 'mtime': 0, 'mode': 0o100644,
            'is_dir': False, 'is_link': False, 'permissions': '-rw-r--r--'})
        self._assert_not_loaded_and_plain(seen, name)
        manager.delete_item.assert_not_called()

    def test_the_chmod_dialog_does_not_load_the_image(self):
        panel, manager = self._panel()
        target = "/etc/" + self.tag
        manager.inspect_link_target.return_value = (0o100644, target)
        seen = self._inspect_next_dialog()
        panel._on_chmod_selected({
            'name': 'cfg-link', 'size': 1, 'mtime': 0, 'mode': 0o120777,
            'is_dir': False, 'is_link': True, 'permissions': 'lrwxrwxrwx'})
        self._assert_not_loaded_and_plain(seen, target)
        manager.change_permissions.assert_not_called()

    def test_the_download_overwrite_question_is_plain_text(self):
        """ダウンロードの上書き確認も平文で、名前の &lt; などを展開しないこと。"""
        panel, manager = self._panel()
        existing = os.path.join(self.work, "a&lt;b&#46;cfg")
        with open(existing, "wb") as f:
            f.write(b"LOCAL")
        seen = self._inspect_next_dialog()
        with mock.patch("ui.sftp_panel.QFileDialog.getSaveFileName",
                        side_effect=[(existing, ""), ("", "")]):
            panel._on_download_selected({
                'name': 'startup.cfg', 'size': 1, 'mtime': 0,
                'mode': 0o100644, 'is_dir': False, 'is_link': False,
                'permissions': '-rw-r--r--'})
        self._assert_not_loaded_and_plain(seen, "'a&lt;b&#46;cfg' が既にあります。")
        manager.download_file.assert_not_called()


if __name__ == "__main__":
    unittest.main()
