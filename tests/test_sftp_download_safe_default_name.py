# -*- coding: utf-8 -*-
"""SFTP のダウンロードで、機器が返した名前が保存ダイアログの初期フォルダを決めないことを検証する。

一覧の名前は機器（SFTP サーバー）が返した文字列のままで、POSIX ではバックスラッシュや
コロンも名前に使える。これを既定のダウンロード先へそのまま join して保存ダイアログへ
渡していたため、区切り・ドット 2 つ・ドライブ指定・UNC を含む名前では、ダイアログが
既定のダウンロード先ではなく機器が指したフォルダを開き、「保存」を押すだけでそこへ
書かれた。コロン・末尾のドット・予約デバイス名では、別の実体（代替データストリーム・
別の名前・デバイス）へ書かれた。

保存ダイアログへ渡す初期パスは、常に既定のダウンロード先の直下で、ファイル名は
Windows で 1 要素として扱える名前に置き換えたものであること。機器へ頼むリモートの
パスは元の名前のままであること。
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, "src")

BS = "\\"

# (機器が返した名前, ダイアログのファイル名欄に入るべき名前)
UNSAFE_NAMES = [
    ("show-tech.txt" + BS + ".." + BS + ".." + BS + "outside" + BS + "netstat.exe",
     "show-tech.txt_.._.._outside_netstat.exe"),
    ("x/../../outside/fs.txt", "x_.._.._outside_fs.txt"),
    ("..", "download"),
    ("C:rel.txt", "C_rel.txt"),
    ("C:" + BS + "Users" + BS + "Public" + BS + "x.bat", "C__Users_Public_x.bat"),
    (BS * 2 + "192.0.2.1" + BS + "share" + BS + "x.cfg", "__192.0.2.1_share_x.cfg"),
    ("backup:2026.cfg", "backup_2026.cfg"),
    ("00:11:22:33:44:55.cfg", "00_11_22_33_44_55.cfg"),
    ('a*b?c"d<e>f|g.txt', "a_b_c_d_e_f_g.txt"),
    ("NUL", "_NUL"),
    ("COM1", "_COM1"),
    ("nul.txt", "_nul.txt"),
    ("config.", "config"),
    ("config. ", "config"),
    ("log" + chr(0x01) + "x" + chr(0x1f) + ".txt", "log_x_.txt"),
    ("a" + chr(0) + "b.txt", "a_b.txt"),
]

ORDINARY_NAMES = [
    "startup-config.txt",
    "設定 バックアップ.cfg",
    "show tech.2026.11.19.tar.gz",
    ".profile",
    " lead.txt",
]


class SftpDownloadSafeDefaultNameTest(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="netbelt-sftpname-")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.download_dir = os.path.join(self.work, "受信")
        os.makedirs(self.download_dir)

    def _panel(self):
        from core.config_manager import ConfigManager
        from ui.sftp_panel import SFTPPanel
        cm = ConfigManager(config_path=os.path.join(self.work, "config.json"))
        cm.set_server_settings("sftp", {"default_download_path": self.download_dir})
        panel = SFTPPanel(config_manager=cm)
        manager = mock.Mock()
        manager.current_path = "/flash"
        manager.get_current_path.return_value = "/flash"
        panel.set_sftp_manager(manager, "rtrA")
        manager.reset_mock()
        manager.get_current_path.return_value = "/flash"
        type(self)._keep += [panel, manager]
        return panel, manager

    @staticmethod
    def _entry(name):
        return {"name": name, "is_dir": False, "size": 10,
                "permissions": "-rw-r--r--", "mtime": 0}

    def _initial_path(self, name, picked=""):
        """名前 name をダウンロードしたとき保存ダイアログへ渡る初期パス"""
        panel, manager = self._panel()
        with mock.patch("ui.sftp_panel.QFileDialog.getSaveFileName",
                        return_value=(picked, "")) as dialog:
            panel._on_download_selected(self._entry(name))
        dialog.assert_called_once()
        return dialog.call_args[0][2], manager

    def _norm(self, path):
        return os.path.normcase(os.path.abspath(path))

    def test_device_names_do_not_move_the_dialog_out_of_the_download_folder(self):
        for name, expected in UNSAFE_NAMES:
            with self.subTest(name=name):
                initial, _ = self._initial_path(name)
                self.assertEqual(self._norm(os.path.dirname(initial)),
                                 self._norm(self.download_dir),
                                 "初期フォルダが既定のダウンロード先から外れた: %r" % initial)
                self.assertEqual(os.path.basename(initial), expected)

    def test_ordinary_names_are_kept(self):
        for name in ORDINARY_NAMES:
            with self.subTest(name=name):
                initial, _ = self._initial_path(name)
                self.assertEqual(initial, os.path.join(self.download_dir, name))

    def test_the_remote_path_keeps_the_original_name(self):
        name = UNSAFE_NAMES[0][0]
        picked = os.path.join(self.download_dir, "picked.bin")
        _, manager = self._initial_path(name, picked=picked)
        manager.download_file.assert_called_once()
        args, kwargs = manager.download_file.call_args
        self.assertEqual(args[0], "/flash/" + name)
        self.assertEqual(args[1], picked)


class SafeFileNameTest(unittest.TestCase):
    def test_fallback_is_used_for_names_that_leave_nothing(self):
        from core import save_defaults
        for name in ("", ".", "..", " . ", "...", None):
            with self.subTest(name=name):
                self.assertEqual(save_defaults.safe_file_name(name, "既定"), "既定")

    def test_ordinary_names_are_returned_as_is(self):
        from core import save_defaults
        for name in ORDINARY_NAMES:
            with self.subTest(name=name):
                self.assertEqual(save_defaults.safe_file_name(name, "x"), name)


if __name__ == "__main__":
    unittest.main()
