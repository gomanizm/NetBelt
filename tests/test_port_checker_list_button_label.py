"""一覧ボタンの文言が、選んでいるプロトコルに合うことを確認する。

ボタンの文言は「UDP一覧」で固定だったが、押すと選んでいるプロトコルの
一覧を出す。TCP を選ぶと文言と動きが食い違っていた。
"""
import os
import sys
import unittest

sys.path.insert(0, "src")


class PortCheckerListButtonLabelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _window(self):
        from ui.port_checker_gui import PortCheckerGUI
        window = PortCheckerGUI()
        self.addCleanup(window.deleteLater)
        return window

    def test_the_default_label_is_udp(self):
        """既定（UDP）の文言はこれまでどおり「UDP一覧」であること。"""
        window = self._window()
        self.assertTrue(window.udp_radio.isChecked())
        self.assertEqual(window.check_listening_btn.text(), "UDP一覧")

    def test_the_label_follows_the_protocol_radio(self):
        """TCP を選ぶと「TCP一覧」、UDP に戻すと「UDP一覧」になること。"""
        window = self._window()
        window.tcp_radio.setChecked(True)
        self.assertEqual(window.check_listening_btn.text(), "TCP一覧")
        window.udp_radio.setChecked(True)
        self.assertEqual(window.check_listening_btn.text(), "UDP一覧")

    def test_a_tcp_preset_switches_the_label(self):
        """TCP のプリセット（HTTP）を押すと「TCP一覧」になること。"""
        window = self._window()
        window.set_preset(80, "TCP")
        self.assertEqual(window.check_listening_btn.text(), "TCP一覧")
        window.set_preset(162, "UDP")
        self.assertEqual(window.check_listening_btn.text(), "UDP一覧")


if __name__ == "__main__":
    unittest.main()
