from PyQt6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                             QPlainTextEdit, QPushButton)


class PasteConfirmDialog(QDialog):
    """改行や制御文字を含む貼り付けを、送る前に見せて確かめるダイアログ

    機器は改行ごとにコマンドとして実行するので、誤って貼ると取り消せない。
    Enter の押し癖で送らないよう、既定のボタンはキャンセルにする。
    """

    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("貼り付けの確認")
        self.setModal(True)
        self.setMinimumSize(480, 320)

        shown = text.replace("\r\n", "\n").replace("\r", "\n")
        # 送る側と同じく LF だけを行の区切りに数える。splitlines() は FF・NEL・
        # U+2028 なども区切りにして、機器へ送る行より多く数えてしまう
        lines = shown.count("\n") + (0 if shown.endswith("\n") else 1)

        layout = QVBoxLayout(self)
        if "\r" in text or "\n" in text:
            message = (f"次の {lines} 行を機器へ送ります。"
                       "改行ごとにコマンドとして実行されます。")
        else:
            # 改行が無くても確かめるのは制御文字を含むとき。「改行ごとに実行」
            # と書くと、何も実行されないと読めてしまう
            message = ("次の文字列を機器へ送ります。制御文字（Ctrl+Z・DEL など）を"
                       "含むため、入力中の行が消えたり実行されたりすることがあります。")
        layout.addWidget(QLabel(message))

        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setPlainText(shown)
        layout.addWidget(view)

        buttons = QHBoxLayout()
        buttons.addStretch()
        send = QPushButton("送信")
        send.setAutoDefault(False)
        send.clicked.connect(self.accept)
        buttons.addWidget(send)
        cancel = QPushButton("キャンセル")
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        cancel.setFocus()
