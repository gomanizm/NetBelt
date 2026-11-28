"""設定ダイアログ

config.json の settings 配下のうち、これまで GUI から編集できなかった項目を扱う。
保存はこのダイアログ自身が行う（MacroDialog / PresetEditDialog と同じ流儀）。
"""
import copy

from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QTabWidget, QWidget,
    QPushButton, QSpinBox, QFontComboBox, QColorDialog, QLabel, QTextEdit,
    QMessageBox, QCheckBox, QLineEdit, QFileDialog
)
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QFont

from core.config_manager import foreign_config_refusal
from ..terminal_widget import TerminalWidget
from ..sftp_panel import SFTPPanel


class SettingsDialog(QDialog):
    """アプリケーション設定ダイアログ"""

    def __init__(self, parent=None, config_manager=None):
        """
        初期化

        Args:
            parent: 親ウィジェット
            config_manager: 設定マネージャ（呼び出し側の共有インスタンスを渡すこと。
                ここで新規生成すると、終了時の _save_layout で書き戻されて設定が消える）
        """
        super().__init__(parent)
        self.config_manager = config_manager

        self.setWindowTitle("設定")
        self.setModal(True)
        self.resize(520, 460)

        self._create_ui()
        self._load_data()

    def _create_ui(self):
        """UI作成"""
        layout = QVBoxLayout(self)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._create_terminal_tab(), "ターミナル")
        self.tabs.addTab(self._create_sftp_tab(), "SFTPクライアント")
        self.tabs.addTab(self._create_update_tab(), "更新")
        layout.addWidget(self.tabs)

        button_layout = QHBoxLayout()
        button_layout.addStretch()
        self.ok_btn = QPushButton("OK")
        self.ok_btn.clicked.connect(self._on_ok)
        self.cancel_btn = QPushButton("キャンセル")
        self.cancel_btn.clicked.connect(self.reject)
        button_layout.addWidget(self.ok_btn)
        button_layout.addWidget(self.cancel_btn)
        layout.addLayout(button_layout)

    def _create_terminal_tab(self) -> QWidget:
        """ターミナルタブを作る"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        form = QFormLayout()

        self.bg_color_button = QPushButton()
        self.bg_color_button.clicked.connect(lambda: self._pick_color("background"))
        form.addRow("背景色:", self.bg_color_button)

        self.text_color_button = QPushButton()
        self.text_color_button.clicked.connect(lambda: self._pick_color("text"))
        form.addRow("文字色:", self.text_color_button)

        self.font_combo = QFontComboBox()
        self.font_combo.setFontFilters(QFontComboBox.FontFilter.MonospacedFonts)
        self.font_combo.currentFontChanged.connect(lambda _: self._update_preview())
        form.addRow("フォント:", self.font_combo)

        self.font_size_spin = QSpinBox()
        self.font_size_spin.setRange(TerminalWidget.FONT_SIZE_MIN,
                                     TerminalWidget.FONT_SIZE_MAX)
        self.font_size_spin.setSuffix(" pt")
        self.font_size_spin.valueChanged.connect(lambda _: self._update_preview())
        form.addRow("サイズ:", self.font_size_spin)

        layout.addLayout(form)

        layout.addWidget(QLabel("プレビュー:"))
        self.preview = QTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setFixedHeight(90)
        self.preview.setPlainText(
            "Router#show ip interface brief\n"
            "Interface     IP-Address    OK? Status\n"
            "GigabitEthernet0/0  192.0.2.1   YES up")
        layout.addWidget(self.preview)

        return widget

    def _pick_color(self, target: str):
        """
        色を選ぶ

        Args:
            target: 'background' または 'text'
        """
        current = self._background_color if target == "background" else self._text_color
        color = QColorDialog.getColor(QColor(current), self, "色を選択")
        if not color.isValid():
            return
        if target == "background":
            self._background_color = color.name().upper()
        else:
            self._text_color = color.name().upper()
        self._update_color_buttons()
        self._update_preview()

    def _update_color_buttons(self):
        """色ボタンに現在の色を見本として表示する"""
        self.bg_color_button.setText(self._background_color)
        self.bg_color_button.setStyleSheet(
            f"background-color: {self._background_color}; color: {self._text_color};")
        self.text_color_button.setText(self._text_color)
        self.text_color_button.setStyleSheet(
            f"background-color: {self._background_color}; color: {self._text_color};")

    def _update_preview(self):
        """プレビュー欄へ現在の選択を反映する"""
        font = QFont(self.font_combo.currentFont().family(), self.font_size_spin.value())
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.preview.setFont(font)
        self.preview.setStyleSheet(
            f"background-color: {self._background_color}; color: {self._text_color};")

    def _create_sftp_tab(self) -> QWidget:
        """SFTPクライアントタブを作る"""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        form = QFormLayout()

        path_layout = QHBoxLayout()
        self.download_path_edit = QLineEdit()
        path_layout.addWidget(self.download_path_edit)
        browse_button = QPushButton("参照...")
        browse_button.clicked.connect(self._on_browse_download_path)
        path_layout.addWidget(browse_button)
        form.addRow("既定のダウンロード先:", path_layout)

        layout.addLayout(form)

        self.show_hidden_box = QCheckBox("隠しファイル（ドットで始まる名前）を表示する")
        layout.addWidget(self.show_hidden_box)

        self.confirm_delete_box = QCheckBox("削除の前に確認する")
        layout.addWidget(self.confirm_delete_box)

        self.confirm_overwrite_box = QCheckBox("アップロードで上書きになるとき確認する")
        layout.addWidget(self.confirm_overwrite_box)

        layout.addStretch()
        return widget

    def _on_browse_download_path(self):
        """ダウンロード先ディレクトリを選ぶ"""
        directory = QFileDialog.getExistingDirectory(
            self, "既定のダウンロード先を選択", self.download_path_edit.text())
        if directory:
            self.download_path_edit.setText(directory)

    def _create_update_tab(self) -> QWidget:
        """更新タブを作る"""
        widget = QWidget()
        layout = QVBoxLayout(widget)

        self.check_on_startup_box = QCheckBox("起動時に更新を確認する")
        layout.addWidget(self.check_on_startup_box)

        layout.addWidget(QLabel("スキップ中のバージョン:"))
        skip_layout = QHBoxLayout()
        self.skipped_version_label = QLabel()
        # 版はリリースのタグ由来。タグの形の文字をリッチテキストとして描かない
        self.skipped_version_label.setTextFormat(Qt.TextFormat.PlainText)
        skip_layout.addWidget(self.skipped_version_label)
        skip_layout.addStretch()
        self.clear_skip_button = QPushButton("スキップを解除")
        self.clear_skip_button.clicked.connect(self._on_clear_skip)
        skip_layout.addWidget(self.clear_skip_button)
        layout.addLayout(skip_layout)

        # GitHub のトークンはここに出さない。config.json には平文で残るうえ、
        # 環境変数 GITHUB_TOKEN が優先される仕組みがあるため。
        layout.addStretch()
        return widget

    def _on_clear_skip(self):
        """スキップ中のバージョンを解除する（保存は save_settings で行う）"""
        self._skip_cleared = True
        self._update_skip_display(None)

    def _update_skip_display(self, version):
        """
        スキップ表示を更新する

        Args:
            version: スキップ中のバージョン文字列。無ければ None
        """
        if version:
            self.skipped_version_label.setText(f"v{version}")
            self.clear_skip_button.setEnabled(True)
        else:
            self.skipped_version_label.setText("ありません")
            self.clear_skip_button.setEnabled(False)

    def _load_data(self):
        """config から現在値を読み込む"""
        raw = self.config_manager.get_server_settings("terminal") if self.config_manager else {}
        # 生値ではなく、ターミナルが実際に使う正規化済みの値を表示する。
        # 生値のままだと "not-a-color" や 1000 がそのまま画面に出て、
        # 何も変えずに OK を押しただけで壊れた値を書き戻してしまう。
        terminal = TerminalWidget.normalize_terminal_settings(raw)

        self._background_color = terminal["background_color"]
        self._text_color = terminal["text_color"]
        self.font_combo.setCurrentFont(QFont(terminal["font_family"]))
        self.font_size_spin.setValue(terminal["font_size"])

        self._update_color_buttons()
        self._update_preview()

        # 生値を渡すと、null や "yes" で setChecked() / setText() が例外になり
        # ダイアログ自体が開かなくなる。パネルと同じ正規化を通す
        raw_sftp = self.config_manager.get_server_settings("sftp") if self.config_manager else {}
        sftp = SFTPPanel.normalize_sftp_settings(raw_sftp)

        self.download_path_edit.setText(sftp["default_download_path"])
        self.show_hidden_box.setChecked(sftp["show_hidden_files"])
        self.confirm_delete_box.setChecked(sftp["confirm_delete"])
        self.confirm_overwrite_box.setChecked(sftp["confirm_overwrite"])

        self._skip_cleared = False
        if self.config_manager:
            self.check_on_startup_box.setChecked(self.config_manager.get_check_on_startup())
            self._update_skip_display(self.config_manager.get_skipped_version())
        else:
            self._update_skip_display(None)

    def save_settings(self) -> bool:
        """
        入力内容を config へ保存する

        settings 全体を置換する update_settings ではなく、浅いマージの
        set_server_settings を使う（ui_layout など他のセクションを消さないため）。

        Returns:
            保存成功時True
        """
        if not self.config_manager:
            return False

        # 各 setter は共有 ConfigManager のメモリ上の値を書き換えてから
        # ディスクへ書く。書き込みに失敗すると OK は閉じないが、値は
        # 書き換わったままで SFTP パネルなどはそれを読む。利用者が
        # キャンセルしても変更が効き、後続の無関係な保存の成功で
        # ディスクへ永続化されてしまう。失敗したら触ったセクションを
        # 保存前の姿へ戻す
        before = self._snapshot()
        self._restore_failed = False

        saved = self.config_manager.set_server_settings("terminal", {
            "background_color": self._background_color,
            "text_color": self._text_color,
            "font_family": self.font_combo.currentFont().family(),
            "font_size": self.font_size_spin.value(),
        })

        if not self.config_manager.set_server_settings("sftp", {
                "default_download_path": self.download_path_edit.text(),
                "show_hidden_files": self.show_hidden_box.isChecked(),
                "confirm_delete": self.confirm_delete_box.isChecked(),
                "confirm_overwrite": self.confirm_overwrite_box.isChecked(),
        }):
            saved = False
        # 更新設定の setter はそれぞれ独立に save_config() を呼ぶ。どれか一つでも
        # 失敗したら保存失敗として扱う。ターミナル設定の結果だけ返すと、
        # 更新設定が書けていないのに成功したように見える。
        if not self.config_manager.set_check_on_startup(
                self.check_on_startup_box.isChecked()):
            saved = False
        if self._skip_cleared and not self.config_manager.set_skipped_version(None):
            saved = False

        if not saved:
            self._restore_failed = not self._restore(before)
        return saved

    _SECTIONS = ("settings", "update_settings")

    def _snapshot(self) -> dict:
        """save_settings が触る config のセクションを深いコピーで控える"""
        return copy.deepcopy(
            {key: self.config_manager.config.get(key) for key in self._SECTIONS})

    def _restore(self, before: dict) -> bool:
        """控えたセクションを保存前の姿へ戻す（メモリとディスクの両方）

        一部のセクションだけ書けていても全部戻す。利用者には
        「保存できませんでした」としか伝わらないので、一部だけ効いた
        状態を残さない。

        メモリだけでは足りない。部分失敗では ①失敗前のセクションは既に
        ディスクへ書かれており、②失敗後に成功した setter が、その時点の
        メモリ（＝変更後）を config 丸ごと書き出す。戻した内容をもう一度
        保存してディスクを合わせないと、次の起動で取り消したはずの変更
        （削除確認の無効化など）が復活する。

        Returns:
            ディスクも保存前の姿へ戻せたか
        """
        for key, value in before.items():
            if value is None:
                self.config_manager.config.pop(key, None)
            else:
                self.config_manager.config[key] = value
        return bool(self.config_manager.save_config())

    def _on_ok(self):
        """OKボタン押下時の処理"""
        if self.save_settings():
            self.accept()
            return
        # 黙って閉じないままだと、OK が効かない理由が利用者に伝わらない
        reason = foreign_config_refusal(self.config_manager)
        if reason:
            # 他アプリの config.json で動いている回は保存が必ず失敗するので
            # _restore も「戻せなかった」と答えるが、メモリは戻っており、
            # ファイルも書き込めないのではなく書かないだけ。断った理由を出す
            message = f"設定の変更は反映していません。\n\n{reason}"
        elif getattr(self, "_restore_failed", False):
            message = ("設定を保存できず、元に戻すこともできませんでした。\n"
                       "設定ファイルに書き込めない可能性があります。")
        else:
            message = ("設定を保存できませんでした。\n"
                       "設定ファイルに書き込めない可能性があります。")
        QMessageBox.warning(self, "エラー", message)
