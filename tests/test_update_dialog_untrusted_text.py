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
        path = os.path.join(tempfile.mkdtemp(prefix="nb-notes-img-"), "a.png")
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
                 "![logo](%s)\n\n"
                 '<img src="%s">\n' % (url, url))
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
        cm = ConfigManager(config_path=os.path.join(d, "config.json"))
        cm.set_skipped_version(TAGGED)
        dlg = SettingsDialog(None, config_manager=cm)
        self.addCleanup(dlg.deleteLater)
        self.assertEqual(dlg.skipped_version_label.textFormat(),
                         Qt.TextFormat.PlainText)
        self.assertIn(TAGGED, dlg.skipped_version_label.text())


if __name__ == "__main__":
    unittest.main()
