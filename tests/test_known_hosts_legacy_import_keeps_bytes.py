"""旧 ~/.terminal-tool の known_hosts を引き継いでも、今の known_hosts の行をバイト列のまま残すことを検証する。

何が起きていたか。引き継ぎは今の ~/.netbelt/known_hosts を UTF-8（errors="replace"）
で読み、引き継ぐ行と合わせてファイル全体を UTF-8・LF で書き直していた。NetBelt が
既定の文字コード（日本語の Windows では cp932）で保存した日本語名の行は、名前が
EF BF BD の列に書き換わり、その機器は以後「未知」に戻った（鍵が変わっても気づけない）。
改行も CRLF から LF に変わっていた。

どう直したか。今の known_hosts は生のバイト列のまま残し（先頭の BOM は外し、末尾に
改行が無ければ足す）、引き継ぐ行だけを後ろへ足す。重複の判定と引き継ぐ行の決め方は
変えない。
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, "src")

import paramiko                                     # noqa: E402

from core import config_manager                    # noqa: E402

HOST = "東京-sw"


class LegacyImportKeepsBytesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key_a = paramiko.ECDSAKey.generate()
        cls.key_c = paramiko.ECDSAKey.generate()

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="netbelt-legacybytes-"))
        self.addCleanup(shutil.rmtree, str(self.home), True)
        (self.home / ".terminal-tool").mkdir()
        self.old_kh = self.home / ".terminal-tool" / "known_hosts"
        self.new_dir = self.home / ".netbelt"
        self.new_dir.mkdir()
        self.new_kh = self.new_dir / "known_hosts"
        # 引き継ぎ元は Path.home() から直に引くので、本物のホームを
        # 見にいかないよう差し替える
        home_patcher = mock.patch.object(Path, "home", return_value=self.home)
        home_patcher.start()
        self.addCleanup(home_patcher.stop)

    def _line(self, name, key):
        return "%s %s %s" % (name, key.get_name(), key.get_base64())

    def _import(self):
        warning = config_manager._import_legacy_known_hosts_unlocked(
            self.new_dir)
        self.assertIsNone(warning, "引き継ぎが失敗している: %s" % warning)
        return self.new_kh.read_bytes()

    def test_cp932_name_line_is_kept_byte_for_byte(self):
        """cp932 の日本語名の行（CRLF）がそのまま残り、旧ファイルの行が後ろへ足されること。"""
        current = (self._line(HOST, self.key_a) + "\r\n").encode("cp932")
        self.new_kh.write_bytes(current)
        old_line = self._line("192.0.2.9", self.key_c)
        self.old_kh.write_bytes((old_line + "\n").encode("ascii"))

        after = self._import()

        self.assertTrue(after.startswith(current),
                        "今の known_hosts の行が書き換わった: %r" % after[:40])
        self.assertEqual(after, current + (old_line + "\n").encode("utf-8"))

    def test_imported_lines_are_appended_as_utf8(self):
        """旧ファイルの日本語の行（UTF-8）は、UTF-8 のまま後ろへ足されること。"""
        current = (self._line(HOST, self.key_a) + "\r\n").encode("cp932")
        self.new_kh.write_bytes(current)
        old_lines = ["# 旧ツールのメモ（2025）",
                     self._line("大阪-sw", self.key_c)]
        self.old_kh.write_bytes(
            "".join(l + "\n" for l in old_lines).encode("utf-8"))

        after = self._import()

        self.assertEqual(
            after,
            current + "".join(l + "\n" for l in old_lines).encode("utf-8"))

    def test_bom_is_dropped_and_missing_newline_is_added(self):
        """先頭の BOM は外し、末尾に改行の無い最後の行と引き継ぐ行がつながらないこと。"""
        body = (self._line(HOST, self.key_a)).encode("cp932")
        self.new_kh.write_bytes(b"\xef\xbb\xbf" + body)
        old_line = self._line("192.0.2.9", self.key_c)
        self.old_kh.write_bytes((old_line + "\n").encode("ascii"))

        after = self._import()

        self.assertEqual(after, body + b"\n" + (old_line + "\n").encode("utf-8"))

    def test_lines_already_present_are_not_added_again(self):
        """今のファイルにある行は足さず、ファイルも書き換えないこと（判定は今までどおり）。"""
        line = self._line("192.0.2.9", self.key_c)
        current = (self._line(HOST, self.key_a) + "\r\n").encode("cp932") \
            + (line + "\r\n").encode("ascii")
        self.new_kh.write_bytes(current)
        self.old_kh.write_bytes((line + "\n").encode("ascii"))

        self.assertEqual(self._import(), current)


if __name__ == "__main__":
    unittest.main()
