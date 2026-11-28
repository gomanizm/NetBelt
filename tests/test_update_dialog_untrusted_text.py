# -*- coding: utf-8 -*-
"""更新ダイアログが、GitHub の応答の文字列をリッチテキストとして解釈しないことを検証する。

何が起きていたか。版の文字列（リリースのタグ由来）は AutoText の QLabel に
入っており、タグの形の文字があるとリッチテキストとして描かれ、<img> の指す
パスを開いていた。同じ版は、スキップすると設定ダイアログのラベルにも出る。
リリースノートは Markdown で描いており、![x](パス) の画像を、ダイアログを
開いただけでファイルとして読みに行っていた（UNC のパスなら SMB の接続になる）。

ここでは一時フォルダに 320x400 の画像を置き、ノートの欄の文書がその画像を
読み込んでいないこと（文書の資源の読み込み結果と、配置した高さ）を見る。
Qt は欄の loadResource が空を返しても、画像の名前から自分でファイルを
読むので、loadResource の呼び出しの有無ではなく、読んだ結果を観測する。
"""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, "src")

TAGGED = '9.9.9<b>x</b><img src="nb-test.png">'
IMG_W, IMG_H = 320, 400


class UpdateDialogUntrustedTextTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _image_url(self):
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QColor, QImage
        folder = tempfile.mkdtemp(prefix="nb-notes-img-")
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "a.png")
        img = QImage(IMG_W, IMG_H, QImage.Format.Format_RGB32)
        img.fill(QColor(1, 2, 3))
        self.assertTrue(img.save(path))
        return QUrl.fromLocalFile(path).toString()

    def _open(self, info):
        """UpdateDialog を開いて、ノートの欄の配置まで済ませる。"""
        from PyQt6.QtTest import QTest
        from ui.dialogs.update_dialog import UpdateDialog

        dialog = UpdateDialog(None, info)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog.show()
        QTest.qWait(200)
        return dialog

    def test_version_label_shows_tags_as_text(self):
        from PyQt6.QtCore import Qt
        dialog = self._open({"version": TAGGED})
        self.assertEqual(dialog.version_label.textFormat(),
                         Qt.TextFormat.PlainText)
        self.assertIn(TAGGED, dialog.version_label.text())

    def test_release_notes_do_not_read_image_files(self):
        url = self._image_url()
        notes = ("## 変更点\n\n"
                 "- 修正 A\n\n"
                 "![logo](<%s>)\n\n"
                 '<img src="%s"/>\n' % (url, url))
        dialog = self._open({"version": "9.9.9", "release_notes": notes})
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QTextDocument
        doc = dialog.notes_text.document()
        # 画像が文書に入っていれば、その高さ以上になる
        self.assertLess(doc.size().height(), IMG_H)
        # 文書が読み込んだ資源が、置いたファイルの画像でないこと
        res = doc.resource(QTextDocument.ResourceType.ImageResource.value,
                           QUrl(url))
        size = res.size() if hasattr(res, "size") else None
        self.assertFalse(
            size is not None and (size.width(), size.height()) == (IMG_W, IMG_H),
            "置いた画像が読み込まれた: %r" % (size,))
        # Markdown としての描き方は保つ（記号が並ばない）
        text = dialog.notes_text.toPlainText()
        self.assertIn("修正 A", text)
        self.assertNotIn("##", text)

    def test_high_dpi_paint_does_not_look_up_2x_image_files(self):
        """拡大率 2 で描いても、画像の名前から @2x のファイルを探さないこと。

        Qt の既定の画像の描き方は、描画先の devicePixelRatio が 1 を超えると
        「<名前>@2x.<拡張子>」をファイルで探し、見つかればその名前で資源を
        求める。a.png と a@2x.png を置いて、欄に @2x の名前が届かないことを見る。
        """
        from unittest import mock
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QColor, QImage, QPainter
        from ui.dialogs import update_dialog
        d = tempfile.mkdtemp(prefix="nb-notes-2x-")
        self.addCleanup(shutil.rmtree, d, True)
        for name in ("a.png", "a@2x.png"):
            img = QImage(32, 40, QImage.Format.Format_RGB32)
            img.fill(QColor(1, 2, 3))
            self.assertTrue(img.save(os.path.join(d, name)))
        url = QUrl.fromLocalFile(os.path.join(d, "a.png")).toString()
        requested = []
        original = update_dialog._ReleaseNotesView.loadResource

        def spy(view, rtype, res_url):
            requested.append(res_url.toString())
            return original(view, rtype, res_url)

        with mock.patch.object(update_dialog._ReleaseNotesView,
                               "loadResource", spy):
            dialog = self._open({"version": "9.9.9",
                                 "release_notes": "![x](<%s>)\n" % url})
            target = QImage(400, 400, QImage.Format.Format_ARGB32)
            target.setDevicePixelRatio(2.0)
            painter = QPainter(target)
            dialog.notes_text.document().drawContents(painter)
            painter.end()
        self.assertFalse([u for u in requested if "@2x" in u],
                         "@2x の画像を探した: %r" % (requested,))

    def test_release_notes_do_not_read_stylesheet_files(self):
        """本文の <link rel="stylesheet"> が指すファイルを読まないこと。"""
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QTextDocument
        folder = tempfile.mkdtemp(prefix="nb-notes-css-")
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "a.css")
        with open(path, "wb") as f:
            f.write(b"p { color: #ff0000; }\n")
        url = QUrl.fromLocalFile(path).toString()
        notes = ('<link rel="stylesheet" type="text/css" href="%s"/>\n\n'
                 "text\n" % url)
        dialog = self._open({"version": "9.9.9", "release_notes": notes})
        res = dialog.notes_text.document().resource(
            QTextDocument.ResourceType.StyleSheetResource.value, QUrl(url))
        content = bytes(res) if res is not None else b""
        self.assertNotIn(b"#ff0000", content,
                         "スタイルシートのファイルを読んだ: %r" % (content,))

    def test_link_title_tooltip_is_not_shown(self):
        """リンクの題のツールチップを出さないこと（題の <img> を描かない）。"""
        from PyQt6.QtCore import QEvent
        from PyQt6.QtGui import QHelpEvent
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication, QToolTip
        notes = '[link](https://example.invalid/x "<b>tip</b>")\n'
        dialog = self._open({"version": "9.9.9", "release_notes": notes})
        view = dialog.notes_text
        pos = view.cursorRect(view.document().find("link")).center()
        self.addCleanup(QToolTip.hideText)
        for target in (view.viewport(), view):
            QToolTip.hideText()
            QApplication.sendEvent(target, QHelpEvent(
                QEvent.Type.ToolTip, pos, view.viewport().mapToGlobal(pos)))
            QTest.qWait(50)
            self.assertFalse(QToolTip.isVisible() and "tip" in QToolTip.text(),
                             "リンクの題をツールチップに出した: %r"
                             % (QToolTip.text(),))

    def test_skip_confirm_shows_version_as_text(self):
        """スキップの確認が、版のタグの形の文字を平文のまま出すこと。"""
        from unittest import mock
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QMessageBox
        dialog = self._open({"version": TAGGED})
        shown = []

        def fake_exec(box):
            shown.append((box.textFormat(), box.text()))
            return QMessageBox.StandardButton.No.value

        def fake_question(parent, title, text, *args, **kwargs):
            # 静的な question は既定の AutoText で描く
            shown.append((Qt.TextFormat.AutoText, text))
            return QMessageBox.StandardButton.No

        with mock.patch.object(QMessageBox, "exec", fake_exec), \
                mock.patch.object(QMessageBox, "question", fake_question):
            dialog.skip_button.click()
        self.assertEqual(len(shown), 1, shown)
        self.assertEqual(shown[0][0], Qt.TextFormat.PlainText)
        self.assertIn(TAGGED, shown[0][1])
        # 「いいえ」ならスキップしない（ダイアログは開いたまま）
        self.assertTrue(dialog.isVisible())

    def test_skip_confirm_yes_skips_and_default_is_no(self):
        """スキップの確認で「はい」なら SKIP_VERSION で閉じ、既定のボタンは「いいえ」。"""
        from unittest import mock
        from PyQt6.QtWidgets import QMessageBox
        from ui.dialogs.update_dialog import UpdateDialog
        dialog = self._open({"version": "9.9.9"})
        defaults = []

        def fake_exec(box):
            default = box.defaultButton()
            defaults.append(box.standardButton(default) if default else None)
            return QMessageBox.StandardButton.Yes.value

        def fake_question(*args, **kwargs):
            # 静的な question は実物の箱を開いて待つ。テストを固まらせない
            defaults.append("static question")
            return QMessageBox.StandardButton.Yes

        with mock.patch.object(QMessageBox, "exec", fake_exec), \
                mock.patch.object(QMessageBox, "question", fake_question):
            dialog.skip_button.click()
        self.assertEqual(defaults, [QMessageBox.StandardButton.No])
        self.assertEqual(dialog.result(), UpdateDialog.SKIP_VERSION)
        self.assertFalse(dialog.isVisible())

    def test_copying_the_notes_does_not_read_image_files(self):
        """ノートを選択してコピーしても、画像の記法が指すファイルを読まないこと。

        コピーの ODF の書き出しは、文書が覚えていない画像を名前から
        ファイルとして読み、中身をクリップボードのデータへ入れる。
        """
        import io
        import zipfile
        from PyQt6.QtCore import QUrl
        from PyQt6.QtWidgets import QApplication
        folder = tempfile.mkdtemp(prefix="nb-notes-copy-")
        self.addCleanup(shutil.rmtree, folder, True)
        secrets = []
        names = []
        for i, as_url in enumerate((True, False)):
            secret = b"NB-TEST-FILE-%d-" % i + b"0123456789abcdef" * 4
            path = os.path.join(folder, "a%d.png" % i)
            with open(path, "wb") as f:
                f.write(secret)
            secrets.append(secret)
            # 1 つ目は file の URL、2 つ目は素のパス。画像が 2 つあれば、
            # 先頭の 1 つだけを先に求める誤りも見える
            names.append(QUrl.fromLocalFile(path).toString() if as_url
                         else path.replace(os.sep, "/"))
        # どちらも <> で囲む（一時フォルダの名前に空白や括弧があっても画像の記法になる）
        notes = "before\n\n![x](<%s>)\n\n![y](<%s>)\n\nafter\n" % tuple(names)
        dialog = self._open({"version": "9.9.9", "release_notes": notes})
        doc = dialog.notes_text.document()
        self.assertEqual(
            sorted(f.toImageFormat().name() for f in doc.allFormats()
                   if f.isImageFormat()), sorted(names))
        self.addCleanup(QApplication.clipboard().clear)
        dialog.notes_text.selectAll()
        dialog.notes_text.copy()
        mime = QApplication.clipboard().mimeData()
        # 貼り付け先が文字だけを求めても、データはまとめて作られる
        self.assertIn("before", mime.text())
        data = bytes(mime.data("application/vnd.oasis.opendocument.text"))
        # ODF が作られないと、下の確認は何も見ずに通ってしまう
        self.assertTrue(data, "コピーで ODF が作られなかった（確かめられない）")
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            pictures = [z.read(n) for n in z.namelist()
                        if n.startswith("Pictures/")]
        for secret in secrets:
            self.assertFalse([p for p in pictures if secret in p],
                             "画像の記法が指すファイルを読んだ: %r" % (secret[:16],))


class SettingsDialogSkippedVersionTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_skipped_version_shows_tags_as_text(self):
        from PyQt6.QtCore import Qt
        from core.config_manager import ConfigManager
        from ui.dialogs.settings_dialog import SettingsDialog
        d = tempfile.mkdtemp(prefix="nb-settings-skip-")
        self.addCleanup(shutil.rmtree, d, True)
        cm = ConfigManager(config_path=os.path.join(d, "config.json"))
        cm.set_skipped_version(TAGGED)
        dlg = SettingsDialog(None, config_manager=cm)
        self.addCleanup(dlg.deleteLater)
        self.assertEqual(dlg.skipped_version_label.textFormat(),
                         Qt.TextFormat.PlainText)
        self.assertIn(TAGGED, dlg.skipped_version_label.text())


if __name__ == "__main__":
    unittest.main()
