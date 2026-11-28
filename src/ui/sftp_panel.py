"""SFTPファイルブラウザパネル"""
import os
from datetime import datetime
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QTreeView, QToolBar,
    QPushButton, QLabel, QProgressBar, QMenu, QMessageBox,
    QFileDialog, QInputDialog, QHeaderView, QApplication
)
from PyQt6.QtCore import Qt, QEvent, QModelIndex, QObject, pyqtSignal
from PyQt6.QtGui import QStandardItemModel, QStandardItem, QIcon, QAction, QDragEnterEvent, QDropEvent
from typing import Optional
from core import save_defaults
from core.sftp_manager import SFTPManager
from ui import theme


class _PlainTextDialogs(QObject):
    """parent が開くメッセージボックス・入力ダイアログを、最初の組版の前に平文へ切り替える

    Show では遅い。Qt はその前（setVisible の中のレイアウト）に本文を
    リッチテキストとして組み、<img src> のパス（UNC を含む）を開く。
    Polish は表示の準備の最初に届くので、ここで切り替える
    """

    def __init__(self, parent_widget):
        super().__init__()
        self._parent_widget = parent_widget

    def eventFilter(self, obj, event):
        if (event.type() == QEvent.Type.Polish
                and isinstance(obj, (QMessageBox, QInputDialog))
                and obj.parentWidget() is self._parent_widget):
            if isinstance(obj, QMessageBox):
                obj.setTextFormat(Qt.TextFormat.PlainText)
            else:
                for label in obj.findChildren(QLabel):
                    label.setTextFormat(Qt.TextFormat.PlainText)
        return False


def _plain_text(dialog_function, parent, *args, **kwargs):
    """dialog_function（QMessageBox.warning など）を、本文を平文にして呼ぶ

    本文には機器から届いた文字列（STATUS の文・一覧の名前・リンク先）や、
    GitHub のリリースに由来する版の文字列（main_window の「未適用の更新」の
    確認）のように、外から来た文字列が入る。既定の AutoText のままだと <a href=...> などを HTML として描き、
    QMessageBox はそのリンクを外部で開く。静的関数は文字の形式を渡せない
    ので、開いているあいだだけアプリにフィルタを掛けて表示の前に切り替える
    """
    app = QApplication.instance()
    hook = _PlainTextDialogs(parent)
    app.installEventFilter(hook)
    try:
        return dialog_function(parent, *args, **kwargs)
    finally:
        app.removeEventFilter(hook)


class SFTPPanel(QWidget):
    """SFTPファイルブラウザパネル"""

    # アプリの終了処理に入ったか（MainWindow.closeEvent が立てる）。
    # 立っている間はモーダルを開かない。終了処理は記録を救うために配送待ちの
    # シグナルをその場で配るので、転送スレッドが出したエラーもそこで届く。
    # 答えるまで終了が止まるうえ、そのとき接続は既に切ってある。
    _closing = False

    # 機器から届く文字列のうち表示に残す本文の上限（文字数。clip_for_display。
    # 超えたときは省略の添え書きが加わるので、表示する文はこれより長くなる）
    ERROR_DISPLAY_LIMIT = 500

    # settings.sftp の既定値。src/resources/default_config.json に合わせてある
    SFTP_SETTING_DEFAULTS = {
        "default_download_path": "./downloads",
        "show_hidden_files": False,
        "confirm_delete": True,
        "confirm_overwrite": True,
    }
    
    def __init__(self, parent=None, config_manager=None):
        """
        初期化
        
        Args:
            parent: 親ウィジェット
            config_manager: 設定マネージャ（settings.sftp を読むために使う。
                None のときは既定値で動く）
        """
        super().__init__(parent)
        
        self.config_manager = config_manager
        self.sftp_manager: Optional[SFTPManager] = None
        self.current_device = ""
        # リモートの現在のディレクトリにある名前 -> ディレクトリか否か。
        # 上書き確認の判定に使う。表示フィルタとは別に持つ（隠しファイルを
        # 非表示にしているだけで上書き保護が外れてはいけない）
        self._current_entries = {}
        # 送信を始めたがまだ一覧に現れていない名前。一覧が来たら捨てる
        self._pending_upload_names = set()
        
        # UI初期化
        self._init_ui()
        
        # ドラッグ&ドロップを有効化
        self.setAcceptDrops(True)
    
    @classmethod
    def normalize_sftp_settings(cls, settings) -> dict:
        """
        settings.sftp を検証し、妥当でないものを既定値で埋める
        
        config.json は手で編集できるため、型の違う値が入りうる。
        真偽値のつもりの "no" は文字列として真になり、null を
        QCheckBox.setChecked() へ渡すと例外になる。設定ダイアログも
        この結果を使う（生値を渡すとダイアログが開けなくなる）。
        
        Args:
            settings: settings.sftp 相当の dict（None や dict 以外も受け付ける）
        
        Returns:
            4キーすべてが妥当な値で埋まった dict
        """
        merged = dict(cls.SFTP_SETTING_DEFAULTS)
        if not isinstance(settings, dict):
            return merged
        
        path = settings.get("default_download_path")
        if isinstance(path, str) and path.strip():
            merged["default_download_path"] = path.strip()
        
        # 真偽値は bool のみ受理する。0/1 や "no" を通すと、
        # 画面の表示と実際の動作が食い違う
        for key in ("show_hidden_files", "confirm_delete", "confirm_overwrite"):
            value = settings.get(key)
            if isinstance(value, bool):
                merged[key] = value
        
        return merged
    
    def _get_sftp_setting(self, key: str, default):
        """
        settings.sftp から設定値を取得する
        
        Args:
            key: 設定キー
            default: 未使用（正規化後の既定値を使う。呼び出し側の可読性のために残す）
        
        Returns:
            正規化済みの設定値
        """
        raw = self.config_manager.get_server_settings("sftp") if self.config_manager else {}
        return self.normalize_sftp_settings(raw)[key]
    
    # 接続先が無いときの表示
    def _band_style(self, bold: bool = False) -> str:
        return theme.band_style(self, bold=bold)

    def _hint_style(self) -> str:
        return theme.dim_style(self, padding="4px")

    NO_TARGET_TEXT = "接続先: なし"

    # SFTP のチャンネルだけが切れたときの表示（利用者の決定 2026-09-23）。
    # SSH セッションは生きているので機器のタブはそのまま残り、パネルだけが
    # 使えなくなる。何が起きたのか出さないと、操作するたびに理由の違う
    # エラーが返るだけになる
    DROPPED_TEXT = "SFTP は切断されました（機器へ接続し直してください）"

    # サーバが属性を返さなかったときの表示。0 や 1970-01-01 に丸めると
    # 「空のファイル」「1970年更新」という別の嘘になり、転送の判断を誤らせる。
    UNKNOWN_TEXT = "不明"

    # 進捗バーの目盛りの数。バイト数を直に渡すと 2GiB 超で 32bit を
    # あふれるので、割合をこの目盛りへ載せる。
    PROGRESS_STEPS = 1000

    # 未接続のときに出す案内。接続すると消す。
    HINT_TEXT = (
        "ターミナルで機器へ SSH 接続すると、このパネルが使えるようになります。\n"
        "SSH で入れても、機器が SFTP に対応していない場合は使えません。"
    )

    def _init_ui(self):
        """UIを初期化"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        
        # 接続先の明示。ツールバーより上に置く。どの機器を相手にしているかは、
        # ファイルを落とす前に必ず目に入るべき情報。
        self.target_label = QLabel(self.NO_TARGET_TEXT)
        self.target_label.setStyleSheet(self._band_style(bold=True))
        layout.addWidget(self.target_label)

        # ツールバー
        toolbar = self._create_toolbar()
        layout.addWidget(toolbar)
        
        # 現在のパス表示
        self.path_label = QLabel("接続されていません")
        self.path_label.setStyleSheet(self._band_style())
        layout.addWidget(self.path_label)
        
        # ファイルリストビュー
        self.tree_view = QTreeView()
        # セルの直接編集は機器へ反映されない（表示だけが変わり、改名や権限の
        # 変更が効いたように見える）。改名・権限変更は右クリックメニューから
        self.tree_view.setEditTriggers(QTreeView.EditTrigger.NoEditTriggers)
        self.tree_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree_view.customContextMenuRequested.connect(self._show_context_menu)
        self.tree_view.doubleClicked.connect(self._on_item_double_clicked)
        
        # モデル作成
        # 親を持たせる。setModel は所有権を取らないので、親が無いと
        # このパネルの Python 参照が消えた時点でモデルだけ先に回収され、
        # 生きているビューが解放済みのモデルを指したまま残る
        self.model = QStandardItemModel(self)
        self.model.setHorizontalHeaderLabels(["名前", "サイズ", "パーミッション", "更新日時"])
        self.tree_view.setModel(self.model)
        
        # カラム幅を調整
        header = self.tree_view.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        
        layout.addWidget(self.tree_view)
        
        # プログレスバー
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        layout.addWidget(self.progress_bar)
        
        # ステータスラベル
        self.status_label = QLabel("")
        # パスとエラーの文面は機器から届く。HTML として描かない
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.path_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status_label)

        # 使い方の案内。このパネルはターミナルの SSH セッションに相乗りする
        # 設計で、単独で接続する手段が無い。黙っていて分かるものではない。
        self.hint_label = QLabel(self.HINT_TEXT)
        self.hint_label.setWordWrap(True)
        self.hint_label.setStyleSheet(self._hint_style())
        layout.addWidget(self.hint_label)
    
    def _create_toolbar(self) -> QToolBar:
        """ツールバーを作成"""
        toolbar = QToolBar()
        toolbar.setMovable(False)
        
        # 更新ボタン
        refresh_action = QAction("更新", self)
        refresh_action.triggered.connect(self._on_refresh)
        toolbar.addAction(refresh_action)
        
        # 親ディレクトリへ移動
        up_action = QAction("↑ 親へ", self)
        up_action.triggered.connect(self._on_go_up)
        toolbar.addAction(up_action)
        
        # ホームディレクトリへ移動
        home_action = QAction("ホーム", self)
        home_action.triggered.connect(self._on_go_home)
        toolbar.addAction(home_action)
        
        toolbar.addSeparator()
        
        # アップロードボタン
        upload_action = QAction("アップロード", self)
        upload_action.triggered.connect(self._on_upload)
        toolbar.addAction(upload_action)
        
        # ダウンロードボタン
        download_action = QAction("ダウンロード", self)
        download_action.triggered.connect(self._on_download)
        toolbar.addAction(download_action)
        
        toolbar.addSeparator()
        
        # 新規ディレクトリ
        mkdir_action = QAction("新規フォルダ", self)
        mkdir_action.triggered.connect(self._on_create_directory)
        toolbar.addAction(mkdir_action)
        
        # 削除ボタン
        delete_action = QAction("削除", self)
        delete_action.triggered.connect(self._on_delete)
        toolbar.addAction(delete_action)
        
        return toolbar
    
    def _detach_manager(self):
        """いま繋いでいるマネージャから、自分の接続だけを外す

        引数なしの disconnect() はそのシグナルの全接続を外してしまい、
        MainWindow が張ったエラー監視まで消える。スロットを指定して外す。

        外さずに参照だけ捨てると、旧マネージャの遅れた通知で
        空にしたはずのパネルが埋め直される。
        """
        if not self.sftp_manager:
            return
        for signal, slot in (
            (self.sftp_manager.file_list_ready, self._update_file_list),
            (self.sftp_manager.transfer_progress, self._update_progress),
            (self.sftp_manager.transfer_complete, self._on_transfer_complete),
            (self.sftp_manager.error_occurred, self._on_error),
            (self.sftp_manager.disconnected, self._on_sftp_disconnected),
        ):
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass    # 繋がっていなければそれでよい

    def set_sftp_manager(self, sftp_manager: SFTPManager, device_name: str = "",
                         target: str = ""):
        """
        SFTPマネージャーを設定
        
        Args:
            sftp_manager: SFTPマネージャー
            device_name: デバイス名
        """
        # 既存の接続を解除（自分の分だけ）
        self._detach_manager()
        
        self.sftp_manager = sftp_manager
        self.hint_label.setVisible(False)
        # 接続先が変わるので、前の接続で観測した一覧も進捗も使えない
        self._reset_progress()
        self._current_entries = {}
        self._pending_upload_names = set()
        self.current_device = device_name
        # 前の機器の行と選択も消す。新しい一覧が届くまで残しておくと、
        # 前の機器の file_info と新しい機器の組み合わせで削除できてしまう
        self.tree_view.clearSelection()
        self.model.removeRows(0, self.model.rowCount())
        
        # シグナル接続
        self.sftp_manager.file_list_ready.connect(self._update_file_list)
        self.sftp_manager.transfer_progress.connect(self._update_progress)
        self.sftp_manager.transfer_complete.connect(self._on_transfer_complete)
        self.sftp_manager.error_occurred.connect(self._on_error)
        self.sftp_manager.disconnected.connect(self._on_sftp_disconnected)
        
        # どの機器を見ているかを出す。出さないと、送り先が違っても気づけない。
        if target:
            self.target_label.setText("接続先: %s (%s)" % (device_name, target))
        elif device_name:
            self.target_label.setText("接続先: %s" % device_name)
        else:
            self.target_label.setText(self.NO_TARGET_TEXT)
        self._update_path_label(self.sftp_manager.current_path)

        # 既に切れている相手へ一覧を頼まない。タブを戻すたびに
        # _on_terminal_tab_changed がここを通るので、頼むと戻すたびに
        # 「SFTP接続がありません」の警告が出る（利用者の決定 2026-09-23）
        if not self._manager_is_live():
            self.status_label.setText(self.DROPPED_TEXT)
            return
        self.status_label.setText("一覧を取得しています...")

        # 初期ディレクトリ一覧を取得
        self.sftp_manager.list_directory()
    
    def _update_path_label(self, path: str) -> None:
        """パスの表示に機器名を添える"""
        # 機器が返すパスは長さを選ばない。切るのは表示だけ（操作には
        # マネージャが持つ元のパスを使う）
        path = self.clip_for_display("%s" % path)
        if self.current_device:
            self.path_label.setText("%s: %s" % (self.current_device, path))
        else:
            self.path_label.setText("現在のパス: %s" % path)

    def clear(self):
        """パネルをクリア

        旧マネージャの通知が遅れて届くと、空にしたはずのパネルが
        旧機器の一覧で埋め直される。参照を捨てる前に接続を外す。
        """
        self._detach_manager()
        self.model.removeRows(0, self.model.rowCount())
        self.path_label.setText("接続されていません")
        self.target_label.setText(self.NO_TARGET_TEXT)
        self.hint_label.setVisible(True)
        self.status_label.setText("")
        self._reset_progress()
        self.sftp_manager = None
        self.current_device = ""
        # 残しておくと、次の接続で一覧を取る前に古い名前で上書き判定してしまう
        self._current_entries = {}
        self._pending_upload_names = set()
    
    def _still_on(self, manager) -> bool:
        """操作を始めた時点の機器のままかを返す。

        モーダルダイアログの間も Qt のイベントループは回るので、開いている
        間に (1) 接続が切れて clear() が走る（sftp_manager が None になる）、
        (2) 利用者が別タブへ移り、パネルが別機器のマネージャへ差し替わる、
        のどちらも起こり得る。(1) は AttributeError でプロセスごと落ち、
        (2) は落ちない代わりに別の機器へ送ってしまう。
        None 判定だけでは (2) を防げないので、同一性まで見る。
        """
        return (manager is not None and self.sftp_manager is manager
                and self._manager_is_live())

    def _manager_is_live(self) -> bool:
        """いま繋いでいる SFTP のチャンネルがまだ使えるかを返す。

        SFTP だけが切れても SSH セッションは生きているので、パネルは
        マネージャを持ったまま残る。属性を持たない差し替えでも止まらない
        よう、分からないときは使えるものとして扱う。
        """
        if self.sftp_manager is None:
            return False
        return bool(getattr(self.sftp_manager, "is_connected", True))

    def _refuse_if_dropped(self, what: str) -> bool:
        """SFTP が切れているのに操作されたら、断って True を返す。

        利用者の決定 2026-09-23: SFTP のチャンネルだけが死んだときは、
        一覧の表示は残して操作だけ止める。ここで止めずにマネージャへ
        渡すと、削除の確認ダイアログまで開いたうえで「SFTP接続が
        ありません」になり、消したつもりの相手が残る。
        """
        if self.sftp_manager is None or self._manager_is_live():
            return False
        self.status_label.setText("%sはできません。%s" % (what, self.DROPPED_TEXT))
        return True

    def _on_sftp_disconnected(self):
        """SFTP のチャンネルが切れたときの表示（利用者の決定 2026-09-23）

        機器ごと切れたときは MainWindow が clear() まで面倒を見る。ここは
        SFTP だけが落ちた場合で、画面を空にすると何を見ていたのか分からなく
        なるうえ、切断を知らせるモーダルが開いている最中に一覧が消える。
        行はそのまま残し、切れたことだけ出す。
        """
        self._show_dropped()

    def _show_dropped(self):
        """畳んだあとに届いた通知で、切断の表示を出す（既に出ていれば残す）

        畳んだあとの通知（disconnected・順番待ちの失敗・遅れた一覧・完了）は
        別々のスレッドから届き、順は決まらない。既に切断の表示が出ていれば
        書き直さない。書き直すと、先に届いた完了の知らせが消える
        （_on_transfer_complete を参照）。
        """
        if not self.status_label.text().endswith(self.DROPPED_TEXT):
            self.status_label.setText(self.DROPPED_TEXT)

    def _begin(self):
        """操作を始めた時点の「相手」と「場所」を控える。

        _still_on で相手の同一性は固定できるが、場所は固定できない。
        ディレクトリ移動も一覧の取得も非同期で、完了時に
        manager.current_path が書き換わる。ダイアログを閉じたあとで
        get_current_path() を読み直すと、利用者が選んだのとは別の
        ディレクトリに対して削除・改名・作成をしてしまう。相手が
        同じままでも起こるので、_still_on とは別に必要になる。

        Returns:
            (マネージャ, 開始時点のパス)。繋がっていなければ (None, None)
        """
        manager = self.sftp_manager
        if manager is None:
            return None, None
        return manager, manager.get_current_path()

    def _pinned_or_begin(self, pinned):
        """メニューを開いた時点で固定した (manager, path) があればそれを、
        無ければいまの状態を返す。QAction.triggered から直接呼ばれると
        pinned には bool（checked）が入るので、組でなければ無視する。"""
        if isinstance(pinned, tuple) and len(pinned) == 2:
            return pinned
        return self._begin()

    @staticmethod
    def _remote_path(base: str, name: str) -> str:
        """リモートのパスを組み立てる（ルート直下の // を避ける）"""
        return f"/{name}" if base == "/" else f"{base}/{name}"

    def _abandon(self, what: str):
        """接続が変わったので操作を取りやめたことを伝える。

        ここでモーダルを出すと、ドロップした件数ぶん出てしまう。
        ステータス欄に出すだけにする。

        ダイアログを開いている間に SFTP だけが切れることもあるので、
        そのときは理由をそちらに合わせる（接続先は変わっていない）。
        """
        if self._refuse_if_dropped(what):
            return
        self.status_label.setText("接続先が変わったため、%sを取りやめました" % what)

    def _update_file_list(self, file_list: list):
        """
        ファイル一覧を更新
        
        Args:
            file_list: ファイル情報のリスト
        """
        # 上書き確認は「リモートに何があるか」の話なので、表示フィルタを
        # かける前の一覧から作る。隠しファイルを非表示にしているだけで
        # ドットファイルが無警告で上書きされてはいけない
        self._current_entries = {f['name']: bool(f['is_dir']) for f in file_list}
        # 新しい一覧が真実なので、送信中として覚えていた名前は捨てる
        self._pending_upload_names.clear()
        
        # 隠しファイルの扱い（settings.sftp.show_hidden_files）
        show_hidden = self._get_sftp_setting(
            "show_hidden_files", self.SFTP_SETTING_DEFAULTS["show_hidden_files"])
        if not show_hidden:
            file_list = [f for f in file_list if not f['name'].startswith('.')]
        
        # モデルをクリア
        self.model.removeRows(0, self.model.rowCount())
        
        # 現在のパスを表示
        if self.sftp_manager:
            # ここで直接書くと、機器名つきの表示を消してしまう
            self._update_path_label(self.sftp_manager.get_current_path())
        
        # ファイル/ディレクトリを追加
        for file_info in file_list:
            name_item = QStandardItem(file_info['name'])
            
            # ディレクトリにはアイコンを付ける（簡易的に[DIR]を前置）
            if file_info['is_dir']:
                name_item.setText(f"📁 {file_info['name']}")
            else:
                name_item.setText(f"📄 {file_info['name']}")
            
            # サイズ
            if file_info['is_dir']:
                size_text = ""
            else:
                size_text = self._format_size(file_info['size'])
            
            # パーミッション。サーバが permissions を返さなければ None
            # （そのまま置くと空欄になる）
            perms = file_info['permissions']
            perm_text = perms if perms is not None else self.UNKNOWN_TEXT
            
            # 更新日時。サーバが ATTR_ACMODTIME を返さなければ None、
            # paramiko が符号付き 32bit で読むので負値にもなり得る。
            # ここは file_list_ready のスロット（キュー接続）なので、
            # 例外を漏らすと PyQt がプロセスごと落とす。
            time_text = self._format_mtime(file_info['mtime'])
            
            # データとして元のファイル情報を保持
            name_item.setData(file_info, Qt.ItemDataRole.UserRole)
            
            # 行を追加。項目は 1 つずつ置く。appendRow に Python のリストを
            # 渡すと、PyQt6 はその変換で new した QList を解放しない
            # （snmp_panel._add_trap_to_tree と同じ）。1 行で 2 ブロック残り、
            # 一覧を更新するたびに増え続けた（実測: 50 件で 1 回 100 ブロック・約 4.4 KB）。
            # 残りの列は setData で置く。setItem だと 1 つごとに layoutChanged が出る
            row = self.model.rowCount()
            self.model.appendRow(name_item)
            for column, text in enumerate((size_text, perm_text, time_text), 1):
                self.model.setData(self.model.index(row, column), text)
        
        # 一覧の変換はロックの外なので、届く前に SFTP が切れていることがある。
        # 行は並べたまま（利用者の決定 2026-09-23）、切れた表示は残す
        if self._manager_is_live():
            self.status_label.setText(f"{len(file_list)} 項目")
        else:
            self._show_dropped()
    
    def _reset_progress(self):
        """進捗バーを片付ける

        接続先が変わったら必ず呼ぶ。残しておくと、接続先の表示は新しい
        機器に変わっているのに、その直下のバーは前の機器の途中経過を
        出したままになる。前の機器の転送が終わっても通知はもう繋がって
        いないので、放っておくと消えない。
        """
        self.progress_bar.setVisible(False)
        self.progress_bar.setFormat("%p%")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.reset()

    def _update_progress(self, transferred: int, total: int):
        """
        転送進捗を更新
        
        Args:
            transferred: 転送済みバイト数
            total: 全体バイト数
        """
        self.progress_bar.setVisible(True)

        # QProgressBar の目盛りは 32bit int なので、バイト数をそのまま渡せない。
        # 2GiB を超えると全体サイズが負に化け、Qt が範囲外の現在値を reset()
        # するためバーは空のまま1ミリも動かない。4GiB を超えると逆に正の
        # 小さい値へ回り、真の 20% ほどで「100%」に達したあと 125%、-150%
        # まで出る。バイト数ではなく割合を固定の目盛りへ載せる。
        if total and total > 0:
            total = int(total)
            done = max(0, min(int(transferred), total))
            self.progress_bar.setRange(0, self.PROGRESS_STEPS)
            self.progress_bar.setValue(done * self.PROGRESS_STEPS // total)
            percent = done * 100 // total
            self.progress_bar.setFormat(
                f"{percent}% ({self._format_size(done)} / {self._format_size(total)})")
        else:
            # 全体サイズが分からない転送。割合を出しようがないので
            # 目盛りを伏せる（Qt の不定表示＝動くだけのバー）。
            # QProgressBar は minimum==maximum のとき text() を空にするので、
            # setFormat した文字列は画面に出ない。転送済みの量はバーの外、
            # ステータス欄へ出す。
            self.progress_bar.setRange(0, 0)
            self.status_label.setText(
                "転送中: %s" % self._format_size(transferred))
    
    def _on_transfer_complete(self, message: str):
        """
        転送完了時の処理
        
        Args:
            message: 完了メッセージ
        """
        self.progress_bar.setVisible(False)
        # 文面には機器が返した名前が入る（長さは _on_error と同じく切る）
        message = self.clip_for_display(message)
        if self._manager_is_live():
            self.status_label.setText(message)
        else:
            # 畳んだあとに届いた完了。ダウンロードは保存先を確定してから
            # 知らせるので、その間にロック待ちの一覧が畳むと disconnected が
            # 先に届く。完了だけを書くと切断の表示が消え、切断の表示だけに
            # すると完了の知らせが消える（完了にはモーダルが無い）。両方出す
            self.status_label.setText("%s。%s" % (message, self.DROPPED_TEXT))
    
    @staticmethod
    def clip_for_display(text: str) -> str:
        """上限を超える文は、本文を先頭と末尾の計 ERROR_DISPLAY_LIMIT 文字に切り、
        あいだに省いた文字数の添え書きを挟む（返す文は添え書きの分だけ上限より長い）

        機器から届く文字列はいくらでも長くなりうる。そのまま出すと組版で
        GUI が止まり、折り返さない表示がパネルの最小幅を広げる。末尾には
        残した写しの在り処（一時名の絶対パス）などの案内が来るので、先頭と
        末尾を残し、末尾を多めに取る（長い名前の一時名のパスは 300 文字を
        超えうる）。上限以下の文はそのまま返す
        """
        limit = SFTPPanel.ERROR_DISPLAY_LIMIT
        if len(text) <= limit:
            return text
        head = 150
        return "%s…（%s 文字を省略）…%s" % (
            text[:head], format(len(text) - limit, ","),
            text[len(text) - (limit - head):])

    def _on_error(self, error_message: str):
        """
        エラー発生時の処理
        
        Args:
            error_message: エラーメッセージ
        """
        # 機器の STATUS の文はいくらでも長くなりうる。そのまま出すと組版で
        # GUI が止まり、折り返さない下の表示がパネルの最小幅を広げる
        error_message = self.clip_for_display(error_message)
        self.progress_bar.setVisible(False)
        if self._manager_is_live():
            self.status_label.setText(f"エラー: {error_message}")
        else:
            # 畳んだあとに届いた失敗（ロック待ちだった転送など）。届く順は
            # disconnected と前後するので、ここで書くと切断の表示が消える。
            # 理由は下の警告で出す（_update_file_list の遅れた一覧と同じ扱い）
            self._show_dropped()
        if self._closing:
            # 終了処理の途中。表示だけ残して戻る（_closing の説明を参照）
            return
        _plain_text(QMessageBox.warning, self, "SFTP エラー", error_message)
    
    def _on_item_double_clicked(self, index: QModelIndex):
        """
        アイテムがダブルクリックされた
        
        Args:
            index: クリックされたインデックス
        """
        if not self.sftp_manager or self._refuse_if_dropped("ディレクトリの移動"):
            return
        
        # ファイル情報を取得
        name_item = self.model.item(index.row(), 0)
        file_info = name_item.data(Qt.ItemDataRole.UserRole)
        
        # ディレクトリの場合は移動
        if file_info and file_info['is_dir']:
            current_path = self.sftp_manager.get_current_path()
            new_path = f"{current_path}/{file_info['name']}" if current_path != "/" else f"/{file_info['name']}"
            self.sftp_manager.change_directory(new_path)
    
    def _open_directory(self, file_info: dict, pinned=None):
        """メニューの「開く」。メニューを開いた時点の相手と場所を基準に移動する。

        行番号（QModelIndex）を捕捉して項目選択時にモデルを読み直すと、
        メニューの間に一覧が差し替わったとき、同じ行に来た別のディレクトリへ
        移動してしまう。
        """
        manager, base_path = self._pinned_or_begin(pinned)
        if not manager or not file_info or not file_info.get('is_dir'):
            return
        if self._refuse_if_dropped("ディレクトリの移動"):
            return
        if not self._still_on(manager):
            self._abandon("ディレクトリの移動")
            return
        manager.change_directory(self._remote_path(base_path, file_info['name']))

    def _show_context_menu(self, position):
        """
        右クリックメニューを表示
        
        Args:
            position: メニュー表示位置
        """
        if not self.sftp_manager:
            return

        # 相手と場所はメニューを開いた時点で固定する。項目を選んでから読むと、
        # メニューが開いている間に届いた一覧で場所が変わっていて、古い一覧で
        # 右クリックした名前を別のディレクトリで消す
        pinned = self._begin()

        # 選択されているアイテムを取得
        index = self.tree_view.indexAt(position)

        menu = QMenu(self)

        if index.isValid():
            # アイテムが選択されている場合
            name_item = self.model.item(index.row(), 0)
            file_info = name_item.data(Qt.ItemDataRole.UserRole)

            if file_info['is_dir']:
                # ディレクトリの場合
                open_action = menu.addAction("開く")
                open_action.triggered.connect(
                    lambda: self._open_directory(file_info, pinned))
            else:
                # ファイルの場合
                download_action = menu.addAction("ダウンロード")
                download_action.triggered.connect(
                    lambda: self._on_download_selected(file_info, pinned))

            menu.addSeparator()

            # 共通メニュー
            rename_action = menu.addAction("名前変更")
            rename_action.triggered.connect(
                lambda: self._on_rename_selected(file_info, pinned))

            delete_action = menu.addAction("削除")
            delete_action.triggered.connect(
                lambda: self._on_delete_selected(file_info, pinned))

            menu.addSeparator()

            chmod_action = menu.addAction("パーミッション変更")
            chmod_action.triggered.connect(
                lambda: self._on_chmod_selected(file_info, pinned))
        else:
            # 空白部分の場合
            upload_action = menu.addAction("ファイルをアップロード")
            upload_action.triggered.connect(lambda: self._on_upload(pinned))

            menu.addSeparator()

            mkdir_action = menu.addAction("新規フォルダ作成")
            mkdir_action.triggered.connect(lambda: self._on_create_directory(pinned))
            
            menu.addSeparator()
            
            refresh_action = menu.addAction("更新")
            refresh_action.triggered.connect(self._on_refresh)
        
        try:
            menu.exec(self.tree_view.viewport().mapToGlobal(position))
        finally:
            # このパネルを親にしたメニューは、閉じただけでは子として残り、
            # 右クリックのたびに QMenu 1 件と項目が積み上がる。項目は
            # menu.addAction で作っておりメニューが所有しているので、
            # メニューを捨てれば一緒に片付く。
            menu.deleteLater()

    def _on_refresh(self):
        """更新ボタンがクリックされた"""
        if self.sftp_manager and not self._refuse_if_dropped("一覧の取得"):
            self.sftp_manager.list_directory()
    
    def _on_go_up(self):
        """親ディレクトリへ移動"""
        if self.sftp_manager and not self._refuse_if_dropped("ディレクトリの移動"):
            parent_path = self.sftp_manager.get_parent_directory()
            self.sftp_manager.change_directory(parent_path)
    
    def _on_go_home(self):
        """ホームディレクトリへ移動"""
        if self.sftp_manager and not self._refuse_if_dropped("ディレクトリの移動"):
            self.sftp_manager.change_directory(".")
    
    def _on_upload(self, pinned=None):
        """アップロードボタンがクリックされた"""
        manager, base_path = self._pinned_or_begin(pinned)
        if not manager or self._refuse_if_dropped("アップロード"):
            return

        # ファイル選択ダイアログ
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "アップロードするファイルを選択",
            "",
            "すべてのファイル (*.*)"
        )
        
        if file_path:
            self._upload_with_confirmation(file_path, manager, base_path)

    def _upload_with_confirmation(self, file_path: str, manager=None,
                                  base_path=None):
        """
        上書き確認を挟んでアップロードする

        Args:
            file_path: ローカルのファイルパス
            manager: 操作を始めた時点のマネージャ。省略時はいまの接続
            base_path: 操作を始めた時点のリモートのディレクトリ
        """
        if manager is None:
            manager, base_path = self._begin()
            if manager is None:
                return
        if self._refuse_if_dropped("アップロード"):
            return
        name = os.path.basename(file_path)
        confirm = self._get_sftp_setting(
            "confirm_overwrite", self.SFTP_SETTING_DEFAULTS["confirm_overwrite"])
        # 同名でもディレクトリなら上書きではなく単に失敗するので、
        # 「上書きしますか」とは聞かない。観測済みの種別が最優先で、
        # まだ一覧に現れていない送信中の名前も既存ファイルとして扱う
        known_is_dir = self._current_entries.get(name)
        # 綴りの大小だけ違う既存のファイル。大文字小文字を区別しない機器
        # （Windows 上のサーバーなど）では同じファイルで、確認なしだと送る
        # 直前の確かめで断られ続ける（一覧を更新しても綴りは変わらない）
        case_twin = None
        if known_is_dir is None and name not in self._pending_upload_names:
            folded = name.casefold()
            case_twin = next((entry for entry, is_dir
                              in self._current_entries.items()
                              if not is_dir and entry.casefold() == folded),
                             None)
        if known_is_dir is True:
            overwrites_file = False
        else:
            overwrites_file = (known_is_dir is False
                               or name in self._pending_upload_names
                               or case_twin is not None)
        # 上書きを許すのは、利用者が承認したときか、確認しない設定のとき
        # だけ。それ以外は SFTPManager が送る直前にリモートを確かめる。
        # ここの判定は「最後に観測した一覧」に基づくので、ダイアログの間に
        # 別ディレクトリの一覧が届く／初回の一覧が未到着だと既存を見落とす
        overwrite_granted = not confirm
        if confirm and overwrites_file:
            reply = _plain_text(QMessageBox.question, self,
                "上書き確認",
                (f"リモートに '{case_twin}' があります。大文字小文字を区別"
                 f"しない機器では、'{name}' を送るとこれを上書きします。"
                 "上書きしますか？" if case_twin is not None else
                 f"リモートに '{name}' が既にあります。上書きしますか？"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            overwrite_granted = True
        
        # アップロード完了後に sftp_manager が一覧を取り直すが、1回のドロップで
        # 複数送る間は間に合わない。送信中の名前を別に覚えておき、同じドロップ内の
        # 同名2件目以降にも確認が出るようにする。_current_entries は
        # 「最後に観測したリモートの一覧」のまま保つ（種別を汚さないため）
        if not self._still_on(manager):
            self._abandon("アップロード")
            return
        self._pending_upload_names.add(name)
        # 送り先を明示する。省略すると SFTPManager が呼ばれた時点の
        # current_path を使うので、確認ダイアログの間にディレクトリが
        # 変わっていると別の場所へ置いてしまう
        remote = self._remote_path(base_path, name)
        # 上書きの可否は、許すときも許さないときも必ず明示して渡す。省略すると
        # 受け手の既定値まかせになり、「渡し忘れ」と「許していない」が区別できない
        manager.upload_file(file_path, remote, overwrite=overwrite_granted)
    
    def _on_download(self):
        """ダウンロードボタンがクリックされた"""
        # 選択されているアイテムを取得
        indexes = self.tree_view.selectedIndexes()
        if not indexes:
            QMessageBox.information(self, "ダウンロード", "ダウンロードするファイルを選択してください。")
            return
        
        index = indexes[0]
        name_item = self.model.item(index.row(), 0)
        file_info = name_item.data(Qt.ItemDataRole.UserRole)
        
        if file_info['is_dir']:
            QMessageBox.information(self, "ダウンロード", "ディレクトリはダウンロードできません。")
            return
        
        self._on_download_selected(file_info)
    
    def _on_download_selected(self, file_info: dict, pinned=None):
        """
        選択されたファイルをダウンロード
        
        Args:
            file_info: ファイル情報
        """
        manager, base_path = self._pinned_or_begin(pinned)
        if not manager or self._refuse_if_dropped("ダウンロード"):
            return

        # 保存先を選択（settings.sftp.default_download_path を初期位置に使う）
        download_dir = self._get_sftp_setting(
            "default_download_path",
            self.SFTP_SETTING_DEFAULTS["default_download_path"])
        # 機器が返した名前は区切り・ドライブ指定・コロンなどを含みうるので、
        # 既定名は 1 要素の名前に直す（機器へ頼むパスは元の名前のまま）
        suggested = os.path.join(
            download_dir,
            save_defaults.safe_file_name(file_info['name'], "download"))

        # 上書きの確認は保存ダイアログに任せず、ここで行う。ダイアログの確認に
        # 任せると承認したかどうかが download_file へ届かず、呼ばれた時点の
        # 有無から推し量るので、確認のあと外で作られた保存先を「承認済み」と
        # 読んで置き換える（利用者の決定: 「いいえ」なら保存ダイアログを開き直す）
        while True:
            local_path, _ = QFileDialog.getSaveFileName(
                self,
                "ファイルを保存",
                suggested,
                "すべてのファイル (*.*)",
                options=QFileDialog.Option.DontConfirmOverwrite
            )
            if not local_path:
                return
            if not self._still_on(manager):
                self._abandon("ダウンロード")
                return
            overwrite = os.path.exists(local_path)
            if not overwrite:
                break
            reply = _plain_text(QMessageBox.question,
                self,
                "上書き確認",
                "'%s' が既にあります。上書きしますか？\n%s"
                % (os.path.basename(local_path), local_path),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.Yes:
                if not self._still_on(manager):
                    self._abandon("ダウンロード")
                    return
                break
            # 選び直してもらう（ネイティブの確認で「いいえ」を押したときと同じ）
            suggested = local_path
        remote_path = self._remote_path(base_path, file_info['name'])
        # 承認したかどうかをそのまま渡す。承認していなければ、このあと外で
        # 作られた保存先も download_file が置き換えずに断る
        manager.download_file(remote_path, local_path, overwrite=overwrite)
    
    def _on_create_directory(self, pinned=None):
        """新規ディレクトリ作成"""
        manager, base_path = self._pinned_or_begin(pinned)
        if not manager or self._refuse_if_dropped("フォルダの作成"):
            return

        # ディレクトリ名を入力
        dir_name, ok = QInputDialog.getText(
            self,
            "新規フォルダ作成",
            "フォルダ名を入力してください:"
        )
        
        if ok and dir_name:
            if not self._still_on(manager):
                self._abandon("フォルダの作成")
                return
            manager.create_directory(self._remote_path(base_path, dir_name))
    
    def _on_delete(self):
        """削除ボタンがクリックされた"""
        # 選択されているアイテムを取得
        indexes = self.tree_view.selectedIndexes()
        if not indexes:
            QMessageBox.information(self, "削除", "削除するアイテムを選択してください。")
            return
        
        index = indexes[0]
        name_item = self.model.item(index.row(), 0)
        file_info = name_item.data(Qt.ItemDataRole.UserRole)
        
        self._on_delete_selected(file_info)
    
    def _on_delete_selected(self, file_info: dict, pinned=None):
        """
        選択されたアイテムを削除
        
        Args:
            file_info: ファイル情報
        """
        manager, base_path = self._pinned_or_begin(pinned)
        if not manager or self._refuse_if_dropped("削除"):
            return

        # 確認ダイアログ（settings.sftp.confirm_delete）
        if self._get_sftp_setting(
                "confirm_delete", self.SFTP_SETTING_DEFAULTS["confirm_delete"]):
            reply = _plain_text(QMessageBox.question, self,
                "削除確認",
                f"'{file_info['name']}' を削除しますか？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        
        if not self._still_on(manager):
            self._abandon("削除")
            return
        item_path = self._remote_path(base_path, file_info['name'])
        # is_dir はリンクの追跡先で決まっている（ダブルクリックで先へ入れる
        # ため）。削除の相手はリンク自身なので、リンクは rmdir へ回さない
        manager.delete_item(item_path,
                            file_info['is_dir'] and not file_info.get('is_link'))
    
    def _on_rename_selected(self, file_info: dict, pinned=None):
        """
        選択されたアイテムの名前を変更
        
        Args:
            file_info: ファイル情報
        """
        manager, base_path = self._pinned_or_begin(pinned)
        if not manager or self._refuse_if_dropped("名前の変更"):
            return

        # 新しい名前を入力
        new_name, ok = QInputDialog.getText(
            self,
            "名前変更",
            "新しい名前を入力してください:",
            text=file_info['name']
        )
        
        if ok and new_name and new_name != file_info['name']:
            if not self._still_on(manager):
                self._abandon("名前の変更")
                return
            manager.rename_item(self._remote_path(base_path, file_info['name']),
                                self._remote_path(base_path, new_name))
    
    def _on_chmod_selected(self, file_info: dict, pinned=None):
        """
        選択されたアイテムのパーミッションを変更
        
        Args:
            file_info: ファイル情報
        """
        manager, base_path = self._pinned_or_begin(pinned)
        if not manager or self._refuse_if_dropped("パーミッションの変更"):
            return

        # chmod はリンクをたどって先へ効くが、一覧の mode はリンク自身
        # （多くは 0777）。それを初期値にすると、何も変えずに OK しただけで
        # リンク先が 0777 になる。リンクはリンク先の値を初期値にし、適用先を
        # ダイアログに出す。読めなければ変更しない（理由はマネージャが通知）
        mode = file_info['mode']
        applies_to = ""
        is_link = bool(file_info.get('is_link'))
        if is_link:
            found = manager.inspect_link_target(
                self._remote_path(base_path, file_info['name']))
            if found is None:
                return
            mode, target = found
            applies_to = ("リンク先 %s に適用されます\n" % target if target
                          else "'%s' のリンク先に適用されます\n" % file_info['name'])

        # 現在のパーミッションを8進数で表示。サーバが permissions を
        # 返さなかった項目は None なので、既定値は空にする。
        # setuid / setgid / sticky を含む 4 桁で出す（& 0o777 で切ると、
        # 何も書き換えずに OK を押しただけで特殊ビットが落ちる）
        if mode is None:
            current_mode_str = ""
        else:
            current_mode = mode & 0o7777
            current_mode_str = format(current_mode, '04o')  # 0o1777 -> '1777'

        # 新しいパーミッションを入力
        new_mode_str, ok = _plain_text(QInputDialog.getText, self,
            "パーミッション変更",
            applies_to +
            "新しいパーミッションを8進数で入力してください:\n"
            "（例: 0755, 0644。先頭の桁は setuid/setgid/sticky で、\n"
            "3桁で入力するとこれらは落ちます）",
            text=current_mode_str
        )
        
        if ok and new_mode_str:
            try:
                # 8進数として解釈
                new_mode = int(new_mode_str, 8)
                if is_link and new_mode == current_mode:
                    return   # リンク先の初期値のまま。何も送らない
                if not self._still_on(manager):
                    self._abandon("パーミッションの変更")
                    return
                item_path = self._remote_path(base_path, file_info['name'])
                manager.change_permissions(item_path, new_mode)
            except ValueError:
                QMessageBox.warning(self, "入力エラー", "パーミッションは8進数で入力してください（例: 755）")
    
    def dragEnterEvent(self, event: QDragEnterEvent):
        """
        ドラッグエンター時の処理
        
        Args:
            event: ドラッグエンターイベント
        """
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
    
    def dropEvent(self, event: QDropEvent):
        """
        ドロップ時の処理（ファイルアップロード）
        
        Args:
            event: ドロップイベント
        """
        manager, base_path = self._begin()
        if not manager:
            return

        # 複数まとめてドロップされると、送っている途中で切れたり
        # 別タブへ移ったりし得る。1件ごとに相手を確かめ直す。
        urls = event.mimeData().urls()
        for url in urls:
            file_path = url.toLocalFile()
            if os.path.isfile(file_path):
                self._upload_with_confirmation(file_path, manager, base_path)
    
    @staticmethod
    def _format_size(size: int) -> str:
        """
        ファイルサイズを読みやすい形式にフォーマット
        
        Args:
            size: バイト数
            
        Returns:
            str: フォーマットされたサイズ文字列
        """
        if size is None:
            return SFTPPanel.UNKNOWN_TEXT
        for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
            if size < 1024.0:
                return f"{size:.1f} {unit}"
            size /= 1024.0
        return f"{size:.1f} PB"

    @staticmethod
    def _format_mtime(mtime) -> str:
        """
        更新日時を読みやすい形式にフォーマット

        Args:
            mtime: エポック秒。サーバが返さなければ None

        Returns:
            str: フォーマットされた日時文字列。読めない値なら「不明」
        """
        if mtime is None:
            return SFTPPanel.UNKNOWN_TEXT
        try:
            return datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError, TypeError):
            # Windows の fromtimestamp は負のタイムスタンプで OSError を投げる
            return SFTPPanel.UNKNOWN_TEXT