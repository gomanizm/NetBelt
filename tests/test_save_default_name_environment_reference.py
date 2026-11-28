# -*- coding: utf-8 -*-
"""保存ダイアログの既定名に、環境変数の参照（%NAME%）が残らないことを検証する。

Windows のネイティブの保存ダイアログは、名前欄の %NAME% を「保存」を押した時点で
環境変数として展開する。機器が返した名前 %TEMP%x.cmd をそのまま既定名にすると、
ダイアログは既定のダウンロード先を表示していても、返るパスは TEMP の隣になり、
利用者が見ているフォルダとは別の場所へ書かれた。

設定済みの変数を指す参照があれば % を _ に置き換えること。対にならない % や
未設定の名前（100%.txt など）は普通の名前なので変えないこと。端末の既定の
ログ名も同じ関数を通る。
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, "src")

PROBE = "NBPROBE_SAFE_NAME_DIR"


class SafeFileNameEnvironmentReferenceTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {PROBE: tempfile.gettempdir()})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("NBPROBE_SAFE_NAME_NOT_SET", None)

    def test_references_to_set_variables_lose_their_percent_signs(self):
        from core import save_defaults
        cases = [
            ("%" + PROBE + "%x.txt", "_" + PROBE + "_x.txt"),
            ("a%" + PROBE + "%b", "a_" + PROBE + "_b"),
            ("%" + PROBE.lower() + "%x.txt", "_" + PROBE.lower() + "_x.txt"),
            ("%NBPROBE_SAFE_NAME_NOT_SET%%" + PROBE + "%x",
             "_NBPROBE_SAFE_NAME_NOT_SET__" + PROBE + "_x"),
        ]
        for name, expected in cases:
            with self.subTest(name=name):
                safe = save_defaults.safe_file_name(name, "fallback")
                self.assertNotIn("%", safe)
                self.assertEqual(safe, expected)

    def test_plain_percent_signs_are_kept(self):
        from core import save_defaults
        for name in ("100%.txt", "50%-75%.txt", "%NBPROBE_SAFE_NAME_NOT_SET%x.txt"):
            with self.subTest(name=name):
                self.assertEqual(save_defaults.safe_file_name(name, "fallback"), name)

    def test_references_the_dialog_would_still_expand_are_replaced(self):
        from core import save_defaults
        cases = [
            # 未設定の参照の閉じ % から始まる参照（OS はこれも展開する）
            ("%NBPROBE_SAFE_NAME_NOT_SET%" + PROBE + "%x",
             "_NBPROBE_SAFE_NAME_NOT_SET_" + PROBE + "_x"),
            # 文字の置き換え（: や / が _ になる）の後で変数名になる参照
            ("%" + PROBE.replace("_", ":") + "%x.cmd", "_" + PROBE + "_x.cmd"),
            ("%" + PROBE.replace("_", "/") + "%x.cmd", "_" + PROBE + "_x.cmd"),
            # 設定済みの参照の後ろに別の % の区間が続く名前（最後の区間だけを見ると見落とす）
            ("%" + PROBE + "%50%x.cmd", "_" + PROBE + "_50_x.cmd"),
            ("%" + PROBE + "%%NBPROBE_SAFE_NAME_NOT_SET%x",
             "_" + PROBE + "__NBPROBE_SAFE_NAME_NOT_SET_x"),
        ]
        for name, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(save_defaults.safe_file_name(name, "fallback"), expected)

    def test_variable_names_next_to_an_unpaired_percent_sign_are_kept(self):
        from core import save_defaults
        # 対にならない % の前後は参照ではないので、変数名と同じ綴りでも変えない
        for name in (PROBE + "%x.txt", "x%" + PROBE):
            with self.subTest(name=name):
                self.assertEqual(save_defaults.safe_file_name(name, "fallback"), name)


class SftpDownloadEnvironmentReferenceTest(unittest.TestCase):
    _keep = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="netbelt-sftpenv-")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.download_dir = os.path.join(self.work, "受信")
        os.makedirs(self.download_dir)
        patcher = mock.patch.dict(os.environ, {PROBE: self.work})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_download_dialog_name_has_no_environment_reference(self):
        from core.config_manager import ConfigManager
        from ui.sftp_panel import SFTPPanel
        cm = ConfigManager(config_path=os.path.join(self.work, "config.json"))
        cm.set_server_settings("sftp", {"default_download_path": self.download_dir})
        panel = SFTPPanel(config_manager=cm)
        manager = mock.Mock()
        manager.current_path = "/flash"
        manager.get_current_path.return_value = "/flash"
        panel.set_sftp_manager(manager, "rtrA")
        type(self)._keep += [panel, manager]
        name = "%" + PROBE + "%x.cmd"
        entry = {"name": name, "is_dir": False, "size": 10,
                 "permissions": "-rw-r--r--", "mtime": 0}
        with mock.patch("ui.sftp_panel.QFileDialog.getSaveFileName",
                        return_value=("", "")) as dialog:
            panel._on_download_selected(entry)
        dialog.assert_called_once()
        initial = dialog.call_args[0][2]
        self.assertEqual(os.path.normcase(os.path.dirname(initial)),
                         os.path.normcase(self.download_dir))
        self.assertEqual(os.path.basename(initial), "_" + PROBE + "_x.cmd")


if __name__ == "__main__":
    unittest.main()
