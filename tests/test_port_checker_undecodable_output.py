"""netstat / tasklist の出力に既定のコードページで読めないバイトがあっても、
ポートチェックの結果が捨てられないことを確認する。

_run_command は text=True（既定のコードページで復号）で出力を読む。ANSI と
OEM のコードページが違う Windows では、netstat の見出しや tasklist の
プロセス名に復号できないバイトが混じる。期限つきの check_output は読み取り
スレッドの中で復号するので、UnicodeDecodeError はそのスレッドを止めるだけで、
戻り値は None になる。その後の行の選び出しが AttributeError になり、
取れていたバインドテストの結果まで捨てて「想定外のエラー」だけが出ていた。

直し方: errors="replace" で読み、読めないバイトは置き換え文字にする。
"""
import os
import subprocess
import sys
import unittest

sys.path.insert(0, "src")

# 0x81 0x20 は cp932（後続バイトとして不正）・cp1252・cp1250・UTF-8 の
# どれでも復号できない
CHILD_CODE = (
    "import sys; "
    "sys.stdout.buffer.write(b'  TCP    192.0.2.1:40404  0.0.0.0:0  LISTENING  4242\\r\\n'"
    " + b'Etat \\x81\\x20 end\\r\\n'); "
    "sys.stdout.buffer.flush()"
)


class PortCheckerUndecodableOutputTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_undecodable_bytes_still_return_the_output_as_text(self):
        """読めないバイトを書くコマンドでも、出力が文字列で返ること。"""
        from ui.port_checker_gui import PortCheckThread
        cmd = subprocess.list2cmdline([sys.executable, "-c", CHILD_CODE])
        thread = PortCheckThread(40404, "netstat", "TCP")

        output = thread._run_command(cmd)

        self.assertIsInstance(output, str,
                              "読めないバイトで出力が失われた: %r" % (output,))
        self.assertIn("LISTENING  4242", output)
        self.assertIn("end", output)


if __name__ == "__main__":
    unittest.main()
