"""機器ダイアログのホスト欄の例が、選んでいるプロトコルに合うことを検証する。

ホスト欄の例（COM1 または /dev/ttyUSB0）は console 用。以前は console を
選んだときに設定するだけで消していなかったので、一度 console を選んでから
ssh / telnet へ戻すと、SSH の接続先に COM ポート名を書くよう案内したままに
なっていた。
"""
import os
import sys
import unittest

sys.path.insert(0, "src")


class DeviceDialogHostPlaceholderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _dialog(self):
        from ui.dialogs.device_dialog import DeviceDialog
        dialog = DeviceDialog(groups=["Default"])
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_console_shows_the_serial_port_example(self):
        """console のときはシリアルポートの例が出ること。"""
        dialog = self._dialog()
        dialog.protocol_combo.setCurrentText("console")
        self.assertIn("COM1", dialog.host_edit.placeholderText())

    def test_ssh_after_console_clears_the_example(self):
        """console から ssh へ戻すと例が消えること。"""
        dialog = self._dialog()
        dialog.protocol_combo.setCurrentText("console")
        dialog.protocol_combo.setCurrentText("ssh")
        self.assertEqual(dialog.host_edit.placeholderText(), "")

    def test_telnet_after_console_clears_the_example(self):
        """console から telnet へ変えても例が消えること。"""
        dialog = self._dialog()
        dialog.protocol_combo.setCurrentText("console")
        dialog.protocol_combo.setCurrentText("telnet")
        self.assertEqual(dialog.host_edit.placeholderText(), "")


if __name__ == "__main__":
    unittest.main()
