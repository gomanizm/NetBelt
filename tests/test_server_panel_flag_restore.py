"""config.json の FTP / TFTP の許可の欄が真偽値でも整数でもないとき、許可しない側で読むこと。

何が起きていたか: FTPServerPanel._restore_settings は anonymous / anonymous_write を、
TFTPServerPanel._restore_settings は allow_upload / allow_download を
bool(settings.get(...)) で読んでいた。手で編集した config.json に引用符付きの
"false" / "no" を書くと、空でない文字列なので True になり、匿名ログイン・
匿名の書き込み・アップロード・ダウンロードを許した状態でパネルが開いた。

どう直したか: 4 つとも、真偽値と整数だけを受け付け、それ以外の型の値
（文字列・配列・null・小数）は False（許可しない側）として読む。文字列の中身は
解釈しない。キーが無いときの既定（FTP の anonymous は False、anonymous_write は
anonymous に合わせる、TFTP の 2 つは True）は変えない。
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, "src")

# JSON の字面 → チェックが付くべきか
LITERALS = (
    ('"false"', False), ('"no"', False), ('"true"', False), ('"0"', False),
    ("[]", False), ("[1]", False), ("null", False), ("1.0", False),
    ("1", True), ("0", False), ("true", True), ("false", False),
)


def _config_text(section, fields):
    """settings.<section> に fields（欄の名前 → JSON の字面そのまま）を書いた config.json の中身"""
    body = ", ".join('"%s": %s' % (name, literal)
                     for name, literal in fields.items())
    return ('{"config_version": "1.0", "groups": [{"name": "Default", '
            '"auto_commands": [], "devices": []}], "global_macros": [], '
            '"settings": {"%s": {%s}}, '
            '"update_settings": {"check_on_startup": false}}'
            % (section, body))


class ServerPanelFlagRestoreTest(unittest.TestCase):
    _keep = []   # 配送待ちシグナルの宛先を先に解放しない（他テストと同じ理由）

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        cls.app.processEvents()
        cls._keep.clear()

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="netbelt-panel-flag-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        home = os.path.join(self.dir, "home")
        os.mkdir(home)
        patcher = mock.patch("core.config_manager.app_data_dir",
                             return_value=Path(home))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _panel(self, section, fields):
        from core.config_manager import ConfigManager
        from ui.ftp_server_panel import FTPServerPanel
        from ui.tftp_server_panel import TFTPServerPanel
        path = os.path.join(self.dir, "config.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(_config_text(section, fields))
        cm = ConfigManager(config_path=path)
        self.assertIsNone(cm.load_error)
        # 前提: 読み込みの経路を通っても値がそのまま残っている
        section_dict = cm.get_server_settings(section)
        for name in fields:
            self.assertIn(name, section_dict)
        cls = FTPServerPanel if section == "ftp_server" else TFTPServerPanel
        panel = cls(config_manager=cm)
        self._keep.append(panel)
        return panel

    def test_ftp_anonymous_reads_only_bool_and_int(self):
        for literal, expected in LITERALS:
            with self.subTest(literal=literal):
                panel = self._panel("ftp_server", {"anonymous": literal})
                self.assertEqual(panel.anonymous_check.isChecked(), expected)
                # anonymous_write が無い設定は anonymous に合わせる
                self.assertEqual(panel.anonymous_write_check.isChecked(),
                                 expected)

    def test_ftp_anonymous_write_reads_only_bool_and_int(self):
        for literal, expected in LITERALS:
            with self.subTest(literal=literal):
                panel = self._panel("ftp_server", {
                    "anonymous": "true", "anonymous_write": literal})
                self.assertTrue(panel.anonymous_check.isChecked())
                self.assertEqual(panel.anonymous_write_check.isChecked(),
                                 expected)

    def test_tftp_flags_read_only_bool_and_int(self):
        for key in ("allow_upload", "allow_download"):
            for literal, expected in LITERALS:
                with self.subTest(key=key, literal=literal):
                    panel = self._panel("tftp_server", {key: literal})
                    check = (panel.allow_upload_check if key == "allow_upload"
                             else panel.allow_download_check)
                    other = (panel.allow_download_check
                             if key == "allow_upload"
                             else panel.allow_upload_check)
                    self.assertEqual(check.isChecked(), expected)
                    # キーが無いほうは既定（許可）のまま
                    self.assertTrue(other.isChecked())

    def test_missing_keys_keep_their_defaults(self):
        panel = self._panel("ftp_server", {"port": "2121"})
        self.assertFalse(panel.anonymous_check.isChecked())
        self.assertFalse(panel.anonymous_write_check.isChecked())
        # 書き込みの可否を持たない古い設定は、匿名に合わせて許可のまま
        panel = self._panel("ftp_server", {"anonymous": "true"})
        self.assertTrue(panel.anonymous_check.isChecked())
        self.assertTrue(panel.anonymous_write_check.isChecked())
        panel = self._panel("tftp_server", {"port": "2121"})
        self.assertTrue(panel.allow_upload_check.isChecked())
        self.assertTrue(panel.allow_download_check.isChecked())


if __name__ == "__main__":
    unittest.main()
