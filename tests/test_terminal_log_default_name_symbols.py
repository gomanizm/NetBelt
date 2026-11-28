# -*- coding: utf-8 -*-
"""端末の「全ログ保存」「ログ記録開始」の既定名が、機器名の記号で崩れないことを検証する。

既定名は 機器名_日時.log で、機器名（タブ名）をそのまま使っていた。機器名には
/ \\ : * ? " < > | が入りうる（機器のダイアログが断るのは空と「ホーム」だけ）。
この名前をフォルダと join して保存ダイアログへ渡していたため、/ や \\ があると
名前の前半がフォルダ扱いになって初期フォルダが cwd/logs から外れ、コロンがあると
代替データストリームへ記録され、* や ? があると既定名のままでは開けなかった。

保存ダイアログへ渡る初期パスのフォルダは既定の場所のままで、既定名の記号は _ に
置き換わること。普通の機器名の既定名は変わらないこと。
"""
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, "src")

BS = "\\"

# (機器名, 既定名の「_日時.log」より前に入るべき名前)
SYMBOL_NAMES = [
    ("DC1/SW1", "DC1_SW1"),
    ("DC1" + BS + "SW1", "DC1_SW1"),
    ("x" + BS + ".." + BS + ".." + BS + "other" + BS + "core", "x_.._.._other_core"),
    ("sw1:22", "sw1_22"),
    ("2001:db8::1", "2001_db8__1"),
    ("core*sw?", "core_sw_"),
    ('a"b<c>d|e', "a_b_c_d_e"),
]

ORDINARY_NAMES = ["SW1", "コアスイッチ 1", "rtr.lab-01"]


class TerminalLogDefaultNameSymbolsTest(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        # cwd/logs を作られてもリポジトリを汚さないよう、作業場所を移す
        self.cwd = tempfile.mkdtemp(prefix="netbelt-logname-")
        self.addCleanup(shutil.rmtree, self.cwd, True)
        old_cwd = os.getcwd()
        os.chdir(self.cwd)
        self.addCleanup(os.chdir, old_cwd)

    def _terminal(self, device_name):
        from ui.terminal_widget import TerminalWidget
        w = TerminalWidget()
        w.create_terminal_tab(device_name)
        w.append_output(device_name, "Router#show version\r\n")
        type(self)._keep.append(w)
        return w

    def _initial_path(self, device_name, action):
        w = self._terminal(device_name)
        with mock.patch("PyQt6.QtWidgets.QFileDialog.getSaveFileName",
                        return_value=("", "")) as dialog:
            getattr(w, action)()
        dialog.assert_called_once()
        self.assertNotIn(device_name, w._log_files)
        return dialog.call_args[0][2], w._default_log_dir()

    def _check(self, device_name, expected):
        for action in ("save_current_log", "start_log_recording"):
            with self.subTest(device_name=device_name, action=action):
                initial, log_dir = self._initial_path(device_name, action)
                self.assertEqual(
                    os.path.normcase(os.path.dirname(os.path.abspath(initial))),
                    os.path.normcase(os.path.abspath(log_dir)),
                    "初期フォルダが既定の場所から外れた: %r" % initial)
                self.assertRegex(os.path.basename(initial),
                                 r"^%s_\d{8}_\d{6}\.log$" % re.escape(expected))

    def test_symbols_in_the_device_name_become_underscores(self):
        for device_name, expected in SYMBOL_NAMES:
            self._check(device_name, expected)

    def test_ordinary_device_names_are_kept(self):
        for device_name in ORDINARY_NAMES:
            self._check(device_name, device_name)


if __name__ == "__main__":
    unittest.main()
