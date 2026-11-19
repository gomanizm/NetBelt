"""長い名前の保存先へも、全ログ保存・パネルのエクスポート・Syslog の保存ができること。

何が起きていたか: 一時ファイルの名前を「保存先の basename + '.' + 乱数 8 文字 + '.tmp'」で
作っていたため、保存先の名前が UTF-16 の単位で 243 以上だと、保存先そのものは NTFS の
255 単位に収まるのに一時名だけが超え、mkstemp が [Errno 22] Invalid argument で失敗して
保存できなかった（BMP の外の文字はサロゲート 2 単位で数えられるので、124 文字でも届く）。

どう直したか: 一時名の接頭辞を ui/log_export.temporary_name_prefix で作り、basename を
一時名の全体が 255 単位に収まる長さまで後ろから削る。短い名前の接頭辞は今までと同じ。
一時ファイルへ書いてから置き換える作法・失敗時の表示・後片付けは変えない。
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, "src")

EMOJI = chr(0x1F600)   # BMP の外の文字（UTF-16 で 2 単位）
TEXT = "new contents\n" * 50
OLD = "old contents\n"


def _units(name):
    return len(name.encode("utf-16-le")) // 2


def _long_names():
    names = ["a" * (n - 4) + ".log" for n in range(243, 251)]
    names.append(EMOJI * 120 + ".log")          # 244 単位
    names.append("x" + EMOJI * 121 + ".log")    # 247 単位（削る境目がペアの中）
    names.append(chr(0x6A5F) * 239 + ".log")   # 日本語 243 文字
    return names


class LongNameTemporaryTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="nb-lt-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def _target(self, name):
        path = os.path.join(self.dir, name)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(OLD)
        except OSError as e:
            self.skipTest("this file system cannot hold the name: %s" % e)
        return path

    def _assert_saved(self, path):
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), TEXT)
        self.assertEqual(
            [n for n in os.listdir(self.dir) if n.endswith(".tmp")], [])

    # 保存の 3 経路

    @staticmethod
    def _save_export(path):
        from ui import log_export
        log_export.write_text_atomically(path, TEXT)

    @staticmethod
    def _save_full_log(path):
        from ui.dialogs.log_save_dialog import LogSaveWorker
        results = []
        worker = LogSaveWorker(TEXT, path)
        worker.finished.connect(lambda ok, msg: results.append((ok, msg)))
        worker.run()   # スレッドを起こさず、その場で走らせる
        if results != [(True, "")]:
            raise OSError("full-log save failed: %r" % (results,))

    @staticmethod
    def _save_syslog(path):
        from ui.syslog_panel import _write_text_file_atomically
        _write_text_file_atomically(path, lambda f: f.write(TEXT))

    SAVERS = ("_save_export", "_save_full_log", "_save_syslog")

    def test_long_names_are_saved(self):
        for name in _long_names():
            for saver in self.SAVERS:
                with self.subTest(units=_units(name), saver=saver,
                                  name=name[:8]):
                    path = self._target(name)
                    getattr(self, saver)(path)
                    self._assert_saved(path)
                    os.remove(path)

    def test_short_name_prefix_is_unchanged(self):
        import tempfile as tempfile_module
        real_mkstemp = tempfile_module.mkstemp
        name = "router-01_20260101_000000.txt"
        for saver in self.SAVERS:
            with self.subTest(saver=saver):
                prefixes = []

                def spy(*args, **kwargs):
                    prefixes.append(kwargs.get("prefix"))
                    return real_mkstemp(*args, **kwargs)

                path = self._target(name)
                with mock.patch("tempfile.mkstemp", spy):
                    getattr(self, saver)(path)
                self._assert_saved(path)
                self.assertEqual(prefixes, [name + "."])

    def test_prefix_fits_in_255_units(self):
        from ui.log_export import temporary_name_prefix
        for name in _long_names() + ["a" * 255, EMOJI * 127 + "a"]:
            with self.subTest(units=_units(name), name=name[:8]):
                prefix = temporary_name_prefix(os.path.join(self.dir, name))
                self.assertTrue(prefix.endswith("."))
                # 一時名の全体（接頭辞 + 乱数 8 文字 + ".tmp"）が 255 単位以内
                self.assertLessEqual(_units(prefix) + 8 + len(".tmp"), 255)
                # 元の名前の前方を残す（サロゲートの片割れを作らない）
                self.assertTrue(name.startswith(prefix[:-1]))
                self.assertGreaterEqual(_units(prefix[:-1]), 241)
                prefix.encode("utf-8")   # 片割れがあれば UnicodeEncodeError

    def test_prefix_for_name_at_the_limit_is_unchanged(self):
        from ui.log_export import temporary_name_prefix
        name = "a" * 238 + ".log"   # 242 単位: 削らずに収まる最長
        self.assertEqual(
            temporary_name_prefix(os.path.join(self.dir, name)), name + ".")


if __name__ == "__main__":
    unittest.main()
