"""終わらない制御列の途中でも、NetBelt 自身の案内が画面と記録に出ること。

機器の受信が ESC ] (OSC) や ESC _ (APC)、ESC P (DCS) の途中で止まると、
パーサは終端 (ST・CAN・SUB など) が来るまで以後の文字を飲み込む。これは
仕様どおりだが、切断バナーやエラーなどの案内まで飲まれて、利用者には
何も起きていないように見えていた。案内は先頭の CAN でパーサを通常の
状態へ戻してから出す。CAN は画面にも記録にも何も出さない。
"""
import io
import os
import sys
import unittest

sys.path.insert(0, "src")

BANNER = ("\n\n" + "=" * 40 + "\nセッションが切断されました\n"
          + "=" * 40 + "\nEnterキーを押すと再接続します\n")
BANNER_LINES = ["=" * 40, "セッションが切断されました", "=" * 40,
                "Enterキーを押すと再接続します"]

# 終端の来ない列 (OSC / SOS / PM / APC / DCS / 無視する DCS / 途中の CSI /
# ESC 単独)
UNFINISHED = {
    "osc": "\x1b]0;title",
    "osc_bare": "\x1b]",
    "sos": "\x1bXjunk",
    "pm": "\x1b^junk",
    "apc": "\x1b_junk",
    "dcs": "\x1bP1$q",
    "dcs_ignore": "\x1bP1:",
    "csi": "\x1b[1;",
    "esc": "\x1b",
}


class NoticeAfterUnfinishedSequenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def widget(self):
        from ui.terminal_widget import TerminalWidget
        w = TerminalWidget()
        w._grid_size = lambda t: (24, 80)
        w.create_terminal_tab("dev")
        w._apply_grid_size("dev")
        self.log = io.StringIO()
        w._log_files["dev"] = self.log
        return w

    def printed_lines(self, w):
        text = w._terminals["dev"].toPlainText()
        return [line.rstrip() for line in text.split("\n") if line.strip()]

    def test_notice_shows_on_screen_after_unfinished_sequence(self):
        for name, sequence in UNFINISHED.items():
            with self.subTest(name):
                w = self.widget()
                w.append_output("dev", "Router>" + sequence)
                w.show_notice("dev", BANNER)
                self.assertEqual(self.printed_lines(w),
                                 ["Router>"] + BANNER_LINES)

    def test_notice_reaches_the_log_after_unfinished_sequence(self):
        for name, sequence in UNFINISHED.items():
            with self.subTest(name):
                w = self.widget()
                w.append_output("dev", "Router>" + sequence)
                w.show_notice("dev", BANNER)
                logged = self.log.getvalue()
                self.assertEqual(logged, "Router>" + BANNER)
                self.assertNotIn("\x18", logged)

    def test_queued_notice_also_resets_the_parser(self):
        # 描き待ちの後ろへ並んだ案内も、取り出して描くときに同じく出る
        w = self.widget()
        w.queue_output("dev", "Router>\x1b_junk")
        w.show_notice("dev", BANNER)
        while w._pending_output.get("dev"):
            w._flush_pending_output()
        self.assertEqual(self.printed_lines(w), ["Router>"] + BANNER_LINES)
        self.assertEqual(self.log.getvalue(), "Router>" + BANNER)

    def test_device_output_stays_swallowed_until_the_notice(self):
        # 機器の受信が終端まで飲まれる挙動 (仕様) は変えない
        w = self.widget()
        w.append_output("dev", "Router>\x1b]0;title")
        w.append_output("dev", "\r\nshow clock\r\n")
        self.assertEqual(self.printed_lines(w), ["Router>"])
        w.show_notice("dev", "\n--- 切断 ---\n")
        w.append_output("dev", "after\r\n")
        self.assertEqual(self.printed_lines(w),
                         ["Router>", "--- 切断 ---", "after"])

    def test_notice_in_ground_state_is_unchanged(self):
        # 通常の状態では、画面と記録は CAN を付ける前と同じ
        w = self.widget()
        w.append_output("dev", "Router>")
        w.show_notice("dev", BANNER)
        self.assertEqual(self.printed_lines(w), ["Router>"] + BANNER_LINES)
        self.assertEqual(self.log.getvalue(), "Router>" + BANNER)

        # 案内を CRLF にして直接流した場合と、画面も記録も一致する
        notice_log = self.log
        reference = self.widget()
        reference.append_output("dev", "Router>")
        reference.append_output(
            "dev", BANNER.replace("\n", "\r\n"))
        self.assertEqual(w._terminals["dev"].toPlainText(),
                         reference._terminals["dev"].toPlainText())
        self.assertEqual(notice_log.getvalue(), self.log.getvalue())


if __name__ == "__main__":
    unittest.main()
