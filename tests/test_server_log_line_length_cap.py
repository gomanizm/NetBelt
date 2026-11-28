"""サーバーパネルのログの 1 行に長さの上限があることの回帰テスト（XD-02）。

何が起きていたか（実測、127.0.0.1 の実ソケット → 実物のサーバー → 実物の
パネル）: TFTP の要求の名前は長さを見ずに受け取られ（最大 65,498 文字）、
失敗の通知に載ってパネルのログへ 1 行で足される。ログ欄は折り返しありの
QTextEdit で、切れ目の無い長い行の組版は長さの二乗で重くなる。60,000 文字の
名前の RRQ 1 個で GUI が約 244ms 止まり、毎秒 4 個送り続けると GUI の 99% が
止まった。TFTP は認証が無いので、届く相手ならだれでもこれができる
（同じプロセスの SSH・Telnet・Syslog の受信も一緒に止まる）。行数の上限
（1000 行）は件数だけを縛り、1 行の長さは縛っていなかった。

どう直したか: 3 パネルが共有する ui/plain_log.append_line() で、1 行へ畳んだ
後の行が 1,024 文字を超えるときは先頭の 1,024 文字だけを残し、
「…（以下 N 文字を省略）」（N は省いた文字数、3 桁区切り）を添える。切った
分はログ欄にもエクスポートにも残らない。1,024 文字以下の行は変えない。

ここでは時間を測らない（遅い CI で揺れるため）。止まりが消えたことは探りの
実測で確かめる。テストは行の中身と行の数だけを見る。
"""
import os
import socket
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, "src")

LIMIT = 1024
NEWLINE = chr(0x0A)
CR = chr(0x0D)


def _expected(line):
    """上限で切った後に期待する 1 行"""
    if len(line) <= LIMIT:
        return line
    return line[:LIMIT] + "…（以下 %s 文字を省略）" % format(len(line) - LIMIT, ",")


class _QtCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _edit(self):
        from PyQt6.QtWidgets import QTextEdit
        edit = QTextEdit()
        edit.setReadOnly(True)
        self.addCleanup(edit.deleteLater)
        return edit

    def _lines(self, edit):
        return edit.toPlainText().split(NEWLINE)


class AppendLineCapTest(_QtCase):
    def test_limit_is_named_1024(self):
        from ui import plain_log
        self.assertEqual(plain_log.MAX_LINE_CHARS, LIMIT)

    def test_unbroken_60000_char_line_is_cut_to_the_limit_with_a_note(self):
        from ui import plain_log
        edit = self._edit()
        line = "A" * 60000
        plain_log.append_line(edit, line)

        lines = self._lines(edit)
        self.assertEqual(len(lines), 1, "1 件が複数行になっています")
        self.assertEqual(lines[0], "A" * LIMIT + "…（以下 58,976 文字を省略）")
        self.assertEqual(lines[0], _expected(line))
        self.assertEqual(lines[0], plain_log.clip_to_limit(line))

    def test_boundary_1024_is_unchanged_and_1025_is_cut(self):
        from ui import plain_log
        edit = self._edit()
        exact = "B" * LIMIT
        over = "C" * (LIMIT + 1)
        plain_log.append_line(edit, exact)
        plain_log.append_line(edit, over)

        lines = self._lines(edit)
        self.assertEqual(lines[0], exact, "1,024 文字ちょうどの行が変わりました")
        self.assertEqual(lines[1], "C" * LIMIT + "…（以下 1 文字を省略）")

    def test_limit_counts_characters_not_bytes_or_utf16_units(self):
        # 数える単位はコードポイント。UTF-8 のバイト数で数えると上限以下の
        # 日本語の行が切られ、UTF-16 の単位で数えると BMP の外の文字が
        # 上限以下でも切られる（切り口がサロゲートの片割れになりうる）
        from ui import plain_log
        for name, char in (("hiragana", chr(0x3042)), ("emoji", chr(0x1F600))):
            with self.subTest(char=name):
                edit = self._edit()
                plain_log.append_line(edit, "first")
                plain_log.append_line(edit, char * LIMIT)
                plain_log.append_line(edit, char * (LIMIT + 1))
                lines = self._lines(edit)
                self.assertEqual(lines[1], char * LIMIT)
                self.assertEqual(lines[2], char * LIMIT + "…（以下 1 文字を省略）")
                edit.toPlainText().encode("utf-8")

    def test_lines_within_the_limit_are_untouched(self):
        from ui import plain_log
        edit = self._edit()
        # 空の行は先頭に置かない（空の文書へ空の行を足すと文書が空のままで、
        # 次の行が同じブロックへ入る。上限とは関係のない今までの挙動）
        samples = ["[12:00:00] [192.0.2.5] 転送完了: backup.cfg (1.2 KB)", "",
                   "x" * (LIMIT - 1)]
        for sample in samples:
            plain_log.append_line(edit, sample)
        self.assertEqual(self._lines(edit), samples)

    def test_folding_happens_before_counting(self):
        """改行を含む行も 1 行のままで、数えるのは畳んだ後の文字数"""
        from ui import plain_log
        edit = self._edit()
        # 畳む前は 1,000 文字（上限以下）。改行 30 個がそれぞれ 2 文字の
        # 表記に広がるので、畳んだ後は 1,030 文字になり上限を超える
        raw = ("a" * 32 + NEWLINE) * 30 + "z" * 10
        self.assertEqual(len(raw), 1000)
        folded = plain_log.fold_to_one_line(raw)
        self.assertEqual(len(folded), 1030)

        plain_log.append_line(edit, raw)
        lines = self._lines(edit)
        self.assertEqual(len(lines), 1, "改行で行が割れています: %r" % lines)
        self.assertEqual(lines[0], _expected(folded))
        self.assertTrue(lines[0].endswith("…（以下 6 文字を省略）"))

    def test_long_line_with_breaks_spread_past_the_limit_stays_one_line(self):
        from ui import plain_log
        edit = self._edit()
        raw = ("n" * 100 + CR + NEWLINE) * 200
        plain_log.append_line(edit, raw)
        lines = self._lines(edit)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0], _expected(plain_log.fold_to_one_line(raw)))

    def test_plain_text_for_export_holds_only_the_clipped_lines(self):
        from ui import plain_log
        edit = self._edit()
        entries = ["short", "D" * 5000, "E" * 70000 + NEWLINE + "tail", "end"]
        for entry in entries:
            plain_log.append_line(edit, entry)

        text = edit.toPlainText()
        lines = text.split(NEWLINE)
        self.assertEqual(len(lines), len(entries), "1 件が 1 行になっていません")
        self.assertEqual(
            lines, [_expected(plain_log.fold_to_one_line(e)) for e in entries])
        self.assertNotIn("D" * (LIMIT + 1), text, "切った分が残っています")
        self.assertNotIn("tail", text, "切った分が残っています")

    def test_line_count_limit_still_holds_with_long_lines(self):
        from ui import plain_log
        edit = self._edit()
        edit.document().setMaximumBlockCount(1000)
        for i in range(1005):
            plain_log.append_line(edit, "%05d" % i + "F" * 3000)
        self.assertLessEqual(edit.document().blockCount(), 1000)
        last = edit.document().lastBlock().text()
        self.assertEqual(last, _expected("01004" + "F" * 3000))
        scrollbar = edit.verticalScrollBar()
        self.assertEqual(scrollbar.value(), scrollbar.maximum(),
                         "末尾まで送られていません")

    def test_viewer_cursor_and_selection_are_left_alone(self):
        from PyQt6.QtGui import QTextCursor
        from ui import plain_log
        edit = self._edit()
        plain_log.append_line(edit, "first line here")
        plain_log.append_line(edit, "second line")
        cursor = edit.textCursor()
        cursor.setPosition(0)
        cursor.setPosition(5, QTextCursor.MoveMode.KeepAnchor)
        edit.setTextCursor(cursor)

        plain_log.append_line(edit, "G" * 60000)

        after = edit.textCursor()
        self.assertEqual((after.anchor(), after.position()), (0, 5))
        self.assertEqual(after.selectedText(), "first")


class PanelsCapTest(_QtCase):
    def setUp(self):
        fw = mock.patch("core.firewall.ensure_inbound_allow",
                        return_value=(True, "test stub"))
        fw.start()
        self.addCleanup(fw.stop)

    def _cfg(self):
        cfg = mock.Mock()
        cfg.get_server_settings.return_value = {}
        return cfg

    def _assert_capped(self, name, panel, char, count):
        """長い名前（char が count 個）の行が、上限 + 添え書きになっていること"""
        lines = panel.log_text.toPlainText().split(NEWLINE)
        hits = [l for l in lines if char * 4 in l]
        self.assertEqual(len(hits), 1, "%s: 長い名前の行が見つかりません" % name)
        line = hits[0]
        # 前置き（時刻・IP・文言）はパネルが付けるので、行から読み取る
        prefix = line[:line.index(char * 4)]
        self.assertEqual(line, _expected(prefix + char * count),
                         "%s: 1 行が上限 + 添え書きになっていません (%d 文字)"
                         % (name, len(line)))
        self.assertNotIn(char * (LIMIT + 1), panel.log_text.toPlainText(),
                         "%s: 切った分が残っています" % name)
        return line

    def test_ftp_and_sftp_panels_cap_their_activity_lines(self):
        from ui.ftp_server_panel import FTPServerPanel
        from ui.sftp_server_panel import SFTPServerPanel
        for name, cls in (("FTP", FTPServerPanel), ("SFTP", SFTPServerPanel)):
            with self.subTest(panel=name):
                panel = cls(config_manager=self._cfg())
                self.addCleanup(panel.close)
                panel._on_activity_event("192.0.2.5",
                                         "要求を断りました: %s" % ("N" * 60000))
                self._assert_capped(name, panel, "N", 60000)

    def test_tftp_panel_caps_protocol_event_lines(self):
        from ui.tftp_server_panel import TFTPServerPanel
        panel = TFTPServerPanel(config_manager=self._cfg())
        # 後に登録したものが先に走る。止めてから閉じる
        self.addCleanup(panel.close)
        self.addCleanup(panel.tftp_server.stop)
        panel._on_protocol_event("192.0.2.5", "M" * 60000,
                                 "要求されたファイルがありません", "download")
        self._assert_capped("TFTP", panel, "M", 60000)

    def test_tftp_rrq_from_the_network_is_capped_in_the_panel(self):
        """127.0.0.1 の実ソケット → 実物のサーバー → パネルの経路

        受け口は 512 オクテットを超える要求を断るので、要求はちょうど
        512 オクテットにする。名前は改行を並べたもの（畳むと 1 文字が
        2 文字の表記に広がり、前置きと合わせて 1,024 文字を超える）
        """
        from ui import plain_log
        from ui.tftp_server_panel import TFTPServerPanel
        panel = TFTPServerPanel(config_manager=self._cfg())
        self.addCleanup(panel.close)
        self.addCleanup(panel.tftp_server.stop)
        root =tempfile.mkdtemp(prefix="netbelt-loglimit-root-")
        self.assertTrue(panel.tftp_server.start(port=0, root_dir=root))
        port = panel.tftp_server._srv.port

        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client.settimeout(3)
        self.addCleanup(client.close)
        name = NEWLINE * 503
        pkt = struct.pack("!H", 1) + name.encode() + b"\0" + b"octet\0"
        self.assertEqual(len(pkt), 512)
        client.sendto(pkt, ("127.0.0.1", port))
        try:
            client.recvfrom(4096)
        except OSError:
            pass

        folded = plain_log.fold_to_one_line(name)
        marker = folded[:8]
        deadline = time.time() + 5
        while time.time() < deadline and marker not in \
                panel.log_text.toPlainText():
            self.app.processEvents()
            time.sleep(0.02)
        lines = panel.log_text.toPlainText().split(NEWLINE)
        hits = [l for l in lines if marker in l]
        self.assertEqual(len(hits), 1, "長い名前の行が見つかりません")
        line = hits[0]
        self.assertIn("[127.0.0.1]", line, "実ソケットからの行ではありません")
        prefix = line[:line.index(marker)]
        self.assertGreater(len(prefix + folded), LIMIT)
        self.assertEqual(line, _expected(prefix + folded),
                         "1 行が上限 + 添え書きになっていません (%d 文字)" % len(line))


if __name__ == "__main__":
    unittest.main()
