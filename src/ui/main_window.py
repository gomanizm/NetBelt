from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QHBoxLayout, QVBoxLayout, QSplitter, QDockWidget,
    QTabWidget, QScrollArea, QLabel, QTabBar,
    QMenuBar, QMenu, QStatusBar, QMessageBox, QDialog, QToolBar
)
from PyQt6 import sip
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QObject, QPoint, QTimer
from .device_tree import DeviceTree
from .terminal_widget import TerminalWidget
from .sftp_panel import SFTPPanel, _plain_text
from .sftp_server_panel import SFTPServerPanel
from .tftp_server_panel import TFTPServerPanel
from .ftp_server_panel import FTPServerPanel
from .syslog_panel import SyslogPanel
from .snmp_panel import SNMPPanel
from .dialogs.device_dialog import DeviceDialog
from .dialogs.group_dialog import GroupDialog
from .dialogs.macro_dialog import MacroDialog
from .dialogs.settings_dialog import SettingsDialog
from core.config_manager import (ConfigManager, count_macros_named,
                                 device_endpoint, foreign_config_hint,
                                 foreign_config_refusal,
                                 FOREIGN_CONFIG_PATH_NOTE)
from core.ssh_connection import SSHConnection
from core.serial_connection import SerialConnection
from core.telnet_connection import TelnetConnection
from core.macro_manager import MacroManager
from core.sftp_manager import SFTPManager
from core.syslog_receiver import SyslogReceiver
from core.snmp_manager import SNMPManager
from core.version_manager import VersionManager
from ui import theme
from typing import Dict, Union, Optional
from datetime import datetime
import os
import time


def _print_quietly(line):
    """終了処理の行を 1 行出す。出力先へ書けないときの例外（容量不足など）は捨てる。

    exe では標準出力がログファイルなので、保存先の容量不足などの間は print が
    例外を出す。closeEvent で例外を出すと、その後ろのサーバーや受信の停止・
    端末の記録の書き切り・知らせの切り離し・別ウィンドウの片付けが飛ぶ
    （core.sftp_server の _print_quietly と同じ扱い）
    """
    try:
        print(line)
    except Exception:
        pass


class DetachableTabBar(QTabBar):
    """タブを下方向へ十分ドラッグすると、そのタブを別ウィンドウへ切り離すタブバー。"""

    def __init__(self, on_detach, parent=None):
        super().__init__(parent)
        self._on_detach = on_detach       # 切り離しを実行するコールバック（index を渡す）
        self._press_pos = None
        self._press_index = -1
        # 横ドラッグの並べ替えに掌んでいる index を追従させる
        self.tabMoved.connect(self._follow_moved_tab)

    def _follow_moved_tab(self, frm, to):
        """並べ替えに合わせて _press_index を追従させる。

        movable なタブバーは横ドラッグの途中で moveTab するので、
        押した時点の index をそのまま使うと、その位置へ入れ替わって
        きた別のタブを引き離してしまう。
        """
        if self._press_index < 0:
            return
        if self._press_index == frm:
            self._press_index = to
        elif frm < self._press_index <= to:
            self._press_index -= 1
        elif to <= self._press_index < frm:
            self._press_index += 1

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
            self._press_index = self.tabAt(self._press_pos)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        # タブ列から縦方向に離れたら「引き剥がした」とみなす（誤爆を避けるため閾値は大きめ）
        if self._press_pos is not None and self._press_index >= 0:
            delta = event.position().toPoint() - self._press_pos
            if abs(delta.y()) > max(40, self.height() + 20):
                index = self._press_index
                self._press_pos = None
                self._press_index = -1
                self._on_detach(index)
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._press_pos = None
        self._press_index = -1
        super().mouseReleaseEvent(event)


class DetachedToolWindow(QWidget):
    """ツールを切り離して表示する独立ウィンドウ。

    閉じられたら親へ通知してタブに戻す。closeEvent の最中に reparent すると
    ウィンドウ破棄と競合してクラッシュするため、実際の戻し処理は次の
    イベントループへ回す（singleShot(0)）。
    """

    def __init__(self, key, on_close):
        super().__init__()
        self.setWindowFlags(Qt.WindowType.Window)
        self._key = key
        self._on_close = on_close
        self._closing = False

    def closeEvent(self, event):
        if not self._closing:
            self._closing = True
            QTimer.singleShot(0, lambda k=self._key: self._on_close(k))
        event.accept()


class MainWindow(QMainWindow):
    # 更新通知用のシグナルを追加
    update_available = pyqtSignal(dict)
    update_check_error = pyqtSignal(str)
    no_update_available = pyqtSignal()
    run_auto_commands_requested = pyqtSignal(str)  # 接続後の自動実行コマンド要求
    # SFTP セッションの確立結果をワーカーから GUI スレッドへ運ぶ内部用。
    # (機器名, SFTPManager, 接続オブジェクト, 成否)
    _sftp_session_ready = pyqtSignal(str, object, object, bool)

    # ターミナルのフォントサイズの上下限（settings.terminal.font_size）。
    # 数値の実体は TerminalWidget 側にあり、ここでは参照するだけにして
    # 二重定義を避ける。
    FONT_SIZE_MIN = TerminalWidget.FONT_SIZE_MIN
    FONT_SIZE_MAX = TerminalWidget.FONT_SIZE_MAX
    
    def __init__(self):
        super().__init__()
        
        # 終了処理に入ったか。終了処理は記録を救うために配送待ちのシグナルを
        # その場で配るので、更新チェックの知らせがここで届きうる。受け手は
        # モーダルなので、開くと終了が止まる（_show_update_dialog）
        self._shutting_down = False

        # 更新通知シグナルを接続
        self.update_available.connect(self._show_update_dialog)
        self.update_check_error.connect(self._show_update_check_error)
        self.no_update_available.connect(self._show_no_update_message)
        self.run_auto_commands_requested.connect(self._run_auto_commands)
        self._sftp_session_ready.connect(self._on_sftp_session_ready)
        
        # ConfigManager初期化
        self.config_manager = ConfigManager()
        
        # 設定ファイル読み込みエラーをチェック
        if self.config_manager.load_error:
            self._show_config_load_error()
        if self.config_manager.load_warning:
            QMessageBox.warning(self, "設定ファイルの警告",
                                self.config_manager.load_warning)
        
        # MacroManager初期化
        self.macro_manager = MacroManager()
        
        # 接続管理用辞書（SSH/Telnet/シリアル）
        self.connections: Dict[str, Union[SSHConnection, TelnetConnection, SerialConnection]] = {}  # 機器名 -> 接続
        self.device_info: Dict[str, dict] = {}  # 機器名 -> 機器データ（再接続用）
        self.keepalive_intervals: Dict[str, int] = {}  # 機器名 -> キープアライブ間隔（秒）
        self.macro_signal_connected: Dict[str, bool] = {}  # マクロシグナル接続済みフラグ
        
        # SFTP管理用辞書
        self.sftp_managers: Dict[str, SFTPManager] = {}  # 機器名 -> SFTPManager
        # 知らせ（受信・接続・切断・エラー）を lambda で結んだ接続と SFTP
        # マネージャ。辞書から外したあとも、閉じるときに結び付きを外すため
        # に控える（_detach_notifications）。弱参照なので、破棄されたものは
        # 自然に消える
        import weakref
        self._notice_sources = weakref.WeakSet()
        
        # Syslogレシーバー初期化
        self.syslog_receiver = SyslogReceiver(self)
        
        # SNMPマネージャー初期化
        self.snmp_manager = SNMPManager(self)
        
        self.setWindowTitle("NetBelt")
        self.setGeometry(100, 100, 1200, 700)
        
        # ツールバー作成
        self._create_toolbar()
        
        # メニューバー作成
        self._create_menu_bar()
        
        # メインウィジェット作成
        self._create_main_widget()
        
        # ステータスバー作成
        self._create_status_bar()
        
        # 設定から接続先リストを読み込み
        self._load_devices()
        
        # ターミナルの外観設定（config の settings.terminal）を反映
        self._apply_terminal_settings_from_config()

        # 起動時の更新チェック（非同期）
        self._check_for_updates_on_startup()

        # 保存済みレイアウト（スプリッター幅・選択タブ）を復元
        self._restore_layout()
    
    def _show_config_load_error(self):
        """設定ファイル読み込みエラーダイアログを表示"""
        error_msg = f"""設定ファイル (config.json) の読み込みに失敗しました。

エラー内容:
{self.config_manager.load_error}

対処方法:
"""
        if self.config_manager.backup_path:
            error_msg += f"""
• 破損した設定ファイルはバックアップされました:
  {self.config_manager.backup_path}

• 現在はデフォルト設定で起動しています
• バックアップファイルから手動で設定を復元できます
• 新しい設定を保存すると、config.jsonが再作成されます
"""
        else:
            error_msg += """
• 現在はデフォルト設定で起動しています
• 新しい設定を保存すると、config.jsonが再作成されます
"""
        
        QMessageBox.warning(
            self,
            "設定ファイル読み込みエラー",
            error_msg
        )
    
    def _create_toolbar(self):
        """ツールバー作成"""
        toolbar = QToolBar("メインツールバー")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)
        
        # グループ追加アクション
        add_group_action = toolbar.addAction("グループ追加")
        add_group_action.triggered.connect(self._on_add_group)
        add_group_action.setToolTip("新しいグループを追加")
    
    def _create_menu_bar(self):
        """メニューバー作成"""
        menubar = self.menuBar()
        
        # ファイルメニュー
        file_menu = menubar.addMenu("ファイル(&F)")
        file_menu.addAction("新規接続先(&N)", self._on_add_device)  # 修正
        file_menu.addSeparator()
        file_menu.addAction("終了(&X)", self.close)
        
        # 編集メニュー
        # 端末ソフトの慣習に合わせて Ctrl+Shift+C を使う。
        # Ctrl+C はターミナルから機器へ 0x03（中断）として送られるので奪わない。
        # ペースト（Ctrl+Shift+V）は置かない。改行を含む内容でも確かめずに
        # 機器へ送っていたので、貼り付けは確認つきの端末の右クリックだけにした
        edit_menu = menubar.addMenu("編集(&E)")
        self.copy_action = edit_menu.addAction("コピー(&C)")
        self.copy_action.setShortcut("Ctrl+Shift+C")
        self.copy_action.triggered.connect(self._on_copy)
        
        # 表示メニュー
        view_menu = menubar.addMenu("表示(&V)")
        self.sftp_panel_action = view_menu.addAction("SFTPクライアント(&C)")
        self.sftp_panel_action.triggered.connect(self._toggle_sftp_panel)
        
        self.sftp_server_panel_action = view_menu.addAction("SFTPサーバー(&S)")
        self.sftp_server_panel_action.triggered.connect(self._toggle_sftp_server_panel)
        
        self.tftp_server_panel_action = view_menu.addAction("TFTPサーバー(&T)")
        self.tftp_server_panel_action.triggered.connect(self._toggle_tftp_server_panel)
        
        self.ftp_server_panel_action = view_menu.addAction("FTPサーバー(&F)")
        self.ftp_server_panel_action.triggered.connect(self._toggle_ftp_server_panel)
        
        self.syslog_panel_action = view_menu.addAction("Syslogパネル(&L)")
        self.syslog_panel_action.setCheckable(True)
        self.syslog_panel_action.setChecked(False)
        self.syslog_panel_action.triggered.connect(self._toggle_syslog_panel)
        
        self.snmp_panel_action = view_menu.addAction("SNMPパネル(&N)")
        self.snmp_panel_action.setCheckable(True)
        self.snmp_panel_action.setChecked(False)
        self.snmp_panel_action.triggered.connect(self._toggle_snmp_panel)

        view_menu.addSeparator()
        self.toggle_device_list_action = view_menu.addAction("接続先リスト表示/非表示")
        self.toggle_device_list_action.setCheckable(True)
        self.toggle_device_list_action.setChecked(True)
        self.toggle_device_list_action.triggered.connect(
            self._toggle_device_list)
        self.toggle_tool_area_action = view_menu.addAction("ツールエリア表示/非表示")
        self.toggle_tool_area_action.setCheckable(True)
        self.toggle_tool_area_action.setChecked(True)
        self.toggle_tool_area_action.triggered.connect(self._toggle_tool_area)
        
        view_menu.addSeparator()
        self.font_increase_action = view_menu.addAction("フォントサイズ拡大")
        self.font_increase_action.triggered.connect(self._on_font_size_increase)
        self.font_decrease_action = view_menu.addAction("フォントサイズ縮小")
        self.font_decrease_action.triggered.connect(self._on_font_size_decrease)
        
        # ツールメニュー
        tools_menu = menubar.addMenu("ツール(&T)")
        tools_menu.addAction("マクロ設定(&M)", self._on_macro_settings)
        tools_menu.addAction("ポートチェッカー(&P)", self._on_port_checker)
        tools_menu.addSeparator()
        self.settings_action = tools_menu.addAction("設定")
        self.settings_action.triggered.connect(self._on_settings)
        
        # ログメニュー
        log_menu = menubar.addMenu("ログ(&L)")
        log_menu.addAction("ログ保存(&S)", self._on_save_log)
        log_menu.addAction("ログ記録開始(&R)", self._on_start_log_recording)
        log_menu.addAction("ログ記録停止(&T)", self._on_stop_log_recording)
        
        # ヘルプメニュー
        help_menu = menubar.addMenu("ヘルプ(&H)")
        help_menu.addAction("バージョン情報(&A)", self._on_version_info)
        help_menu.addAction("更新を確認(&U)", self._on_check_for_updates)
    
    def _create_main_widget(self):
        """メインウィジェット作成（左右分割）"""
        # 中央ウィジェット
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        
        # レイアウト
        layout = QHBoxLayout(central_widget)
        layout.setContentsMargins(0, 0, 0, 0)
        
        # スプリッター（左右分割）
        splitter = QSplitter(Qt.Orientation.Horizontal)
        
        # 左側: 接続先リスト
        self.device_tree = DeviceTree()
        self.device_tree.btn_add.clicked.connect(self._on_add_device)
        self.device_tree.btn_connect.clicked.connect(self._on_connect_button_clicked)
        self.device_tree.btn_disconnect.clicked.connect(self._on_disconnect_button_clicked)
        # シグナル接続
        self.device_tree.device_connect.connect(self._on_device_connect)
        self.device_tree.device_edit.connect(self._on_device_edit)
        self.device_tree.device_delete.connect(self._on_device_delete)
        self.device_tree.device_duplicate.connect(self._on_device_duplicate)
        self.device_tree.connect_requested.connect(self._on_connect_requested)
        self.device_tree.device_moved.connect(self._on_device_moved)
        self.device_tree.group_add_requested.connect(self._on_add_group)
        self.device_tree.group_edit_requested.connect(self._on_edit_group)
        self.device_tree.group_delete_requested.connect(self._on_delete_group)
        self.device_tree.hide_requested.connect(self._toggle_device_list)
        self.device_tree.serial_baudrate_changed.connect(
            self._on_serial_baudrate_changed)
        splitter.addWidget(self.device_tree)
        
        # 右側: ターミナル
        self.terminal_widget = TerminalWidget(config_manager=self.config_manager)
        self.terminal_widget.tab_closed.connect(self._on_tab_closed)
        self.terminal_widget.current_tab_changed.connect(
            self._on_terminal_tab_changed)
        self.terminal_widget.font_size_change_requested.connect(
            self._on_font_size_wheel)
        self.terminal_widget.macro_settings_requested.connect(self._on_macro_settings_from_context)
        # マクロの実行状態を、接続先リストの「ツール」に出す「マクロ停止」へ反映する
        self.macro_manager.command_list_state_changed.connect(
            self.terminal_widget.set_command_list_status)
        self.terminal_widget.terminal_resized.connect(self._on_terminal_resized)
        # 接続先リストの機器メニュー「ツール」（キープアライブ・マクロ）
        self.device_tree.set_tools_state_provider(self._tools_state_for)
        self.device_tree.set_tools_target_check(self._tools_target_matches)
        self.device_tree.macro_execute_requested.connect(
            self._on_macro_execute_requested)
        self.device_tree.macro_stop_requested.connect(
            self.macro_manager.stop_command_list)
        self.device_tree.keepalive_start_requested.connect(
            self._on_keepalive_start_requested)
        self.device_tree.keepalive_stop_requested.connect(
            self._on_keepalive_stop_requested)
        splitter.addWidget(self.terminal_widget)
        
        # デフォルトの分割比率を設定（30% : 70%）
        self.main_splitter = splitter
        self.tool_tabs = QTabWidget()
        self.tool_tabs.setTabPosition(QTabWidget.TabPosition.North)
        self.tool_tabs.setTabBar(DetachableTabBar(self._detach_tool_by_index, self.tool_tabs))
        self.tool_tabs.setMovable(True)   # 横ドラッグでタブの並べ替え（縦に引くとデタッチ）
        self.tool_tabs.tabBar().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tool_tabs.tabBar().customContextMenuRequested.connect(self._tool_area_context_menu)
        splitter.addWidget(self.tool_tabs)
        splitter.setSizes([250, 650, 300])
        # 接続先リストとツールエリアはハンドルを引いて畳める。
        # ターミナルは本体なので畳ませない
        splitter.setCollapsible(0, True)
        splitter.setCollapsible(1, False)
        splitter.setCollapsible(2, True)
        # 接続先リストを隠している間に仕切りが引かれたか（_toggle_device_list で使う）
        self._list_moved_while_hidden = False
        splitter.splitterMoved.connect(self._note_splitter_moved)
        
        layout.addWidget(splitter)
        
        # 各ツールをスクロール内包でタブに収める（QDockWidget は廃止）
        self.sftp_panel = SFTPPanel(config_manager=self.config_manager)
        self.sftp_server_panel = SFTPServerPanel(
            config_manager=self.config_manager)
        self.tftp_server_panel = TFTPServerPanel(config_manager=self.config_manager)
        self.ftp_server_panel = FTPServerPanel(config_manager=self.config_manager)
        for _label, _panel, _server in self._file_servers():
            _server.started.connect(self._warn_shared_server_root)
        self.syslog_panel = SyslogPanel(config_manager=self.config_manager)
        self.syslog_receiver.message_received.connect(self.syslog_panel.add_message)
        self.syslog_panel.set_syslog_receiver(self.syslog_receiver)
        self.snmp_panel = SNMPPanel(config_manager=self.config_manager)
        self.snmp_panel.set_snmp_manager(self.snmp_manager)

        # 既定のタブ並び（ユーザーは横ドラッグで自由に並べ替えられる）
        self._tool_panels = [
            ("syslog", "Syslog", self.syslog_panel),
            ("snmp", "SNMP", self.snmp_panel),
            ("ftp_server", "FTP", self.ftp_server_panel),
            ("tftp_server", "TFTP", self.tftp_server_panel),
            ("sftp_server", "SFTPサーバー", self.sftp_server_panel),
            ("sftp", "SFTPクライアント", self.sftp_panel),
        ]
        # キー -> スクロール widget。タブ位置は都度 indexOf で解決する（並べ替えに追従）
        self._tool_scrolls = {}
        for _key, _title, _panel in self._tool_panels:
            _scroll = QScrollArea()
            _scroll.setWidgetResizable(True)
            _scroll.setWidget(_panel)
            self.tool_tabs.addTab(_scroll, _title)
            self._tool_scrolls[_key] = _scroll
        # 保存済みのタブ並び順を復元する
        self._restore_tab_order()
    
    def _create_status_bar(self):
        """ステータスバー作成"""
        from PyQt6.QtWidgets import QLabel

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        # 端末の大きさ。右端の常設欄に置くので、showMessage の
        # 一時メッセージとは場所を取り合わない
        self.terminal_size_label = QLabel("")
        self.terminal_size_label.setToolTip(
            "いま機器へ伝えている端末の大きさ（桁×行）")
        self.status_bar.addPermanentWidget(self.terminal_size_label)
        self.status_bar.showMessage("準備完了")

    def _show_terminal_size(self, device_name: str) -> None:
        """表示中のターミナルの大きさを、ステータスバーへ出す。"""
        if not device_name:
            self.terminal_size_label.setText("")
            return
        cols, rows = self.terminal_widget.grid_size_for(device_name)
        self.terminal_size_label.setText("%d x %d" % (cols, rows))
    
    def _load_devices(self):
        """設定ファイルから接続先リストを読み込み"""
        groups = self.config_manager.get_groups()
        self.device_tree.load_from_config(groups)
        self.status_bar.showMessage(f"接続先リスト読み込み完了（{len(groups)}グループ）")
    
    def _device_name_conflict(self, device_name: str, allow: str = "") -> str:
        """機器名が既に使われていれば理由を返す（使えるなら空文字）

        config だけを見ると穴が残る。改名すると config からは旧名が消えるが、
        self.connections と terminal_widget のタブ名は旧名のまま残るため、
        旧名を別の機器へ付け直せてしまう。そうなると _find_group_of_device が
        旧名を新しい機器のグループへ解決し、そのグループの自動実行コマンドが、
        まだ生きている前の接続（別の機器）へ飛ぶ。

        ツリーに並ぶ自動検出COMポート名も第4の名前空間として見る。これが
        抜けていると、自動検出の COM3 が出ている状態で機器名 "COM3" の
        登録機器を作れてしまい、どちらか一方へ繋いだあとは
        self.connections["COM3"] が埋まるため、もう一方は接続できず
        「COM3 は既に接続されています」という実態と食い違う案内だけが出る。

        Args:
            device_name: 調べる機器名
            allow: この名前なら衝突とみなさない（編集で自分自身を残す場合）

        Returns:
            使われている理由の文言。使えるなら空文字
        """
        if not device_name or device_name == allow:
            return ""
        owner = self.config_manager.find_device_group(device_name)
        if owner is not None:
            return ("機器名 '%s' は既にグループ '%s' で使われています。"
                    % (device_name, owner))
        if device_name in self.connections:
            return ("機器名 '%s' は接続中のセッションで使われています。"
                    % device_name)
        if self.terminal_widget.has_terminal(device_name):
            return ("機器名 '%s' は開いているターミナルタブで使われています。"
                    % device_name)
        detected = getattr(self.device_tree, "detected_port_names", None)
        if detected is not None and device_name in detected():
            return ("機器名 '%s' は自動検出されたコンソールポートで"
                    "使われています。" % device_name)
        return ""

    def _warn_device_name_conflict(self, reason: str) -> None:
        """機器名が使えないことを知らせる

        Args:
            reason: _device_name_conflict が返した理由の文言
        """
        QMessageBox.warning(
            self, "機器名の重複",
            "%s\n別の名前を付けてください。" % reason)

    def _exec_dialog(self, dialog) -> int:
        """ダイアログを開き、閉じたあとの破棄を予約して結果を返す

        ダイアログはどれも parent=self（MainWindow）で作るので、exec() から
        抜けても非表示のまま子として残り続けていた（実測: 機器の編集を
        20 回繰り返すと DeviceDialog が 20 個・子ウィジェットが 1000 個、
        設定は 1 回あたり 47 個、マクロは 27 個増える）。OK でもキャンセル
        でも積み上がり、アプリを閉じるまで解放されない。

        戻り値を見たあとの早期 return が多いので、ここで try/finally にして
        予約を取りこぼさないようにする。deleteLater() はイベントループへ
        戻るまで実際には消さないため、戻り値を見てから dialog.get_*() を
        読む呼び出し側はそのまま動く。

        Args:
            dialog: 開くダイアログ

        Returns:
            int: exec() の戻り値（QDialog.DialogCode）
        """
        try:
            return dialog.exec()
        finally:
            dialog.deleteLater()

    def _device_dialog_groups(self) -> list:
        """機器ダイアログのグループ欄に並べる名前を返す（同じ名前は 1 つだけ）。

        手編集の config.json で同じ名前のグループが並ぶと、欄にも同じ名前が
        並び、後ろの方を選んでも名前で探すので先に並んでいる方へ入っていた
        （実測）。選び分けられるように見せない（入る先は読み込み時の案内
        どおり先に並んでいる方）。
        """
        return list(dict.fromkeys(
            g["name"] for g in self.config_manager.get_groups()))

    def _same_name_group_hint(self, group_name: str, device_name: str,
                              device_data: dict = None) -> str:
        """同じ名前のグループのどれの機器か決められずに断ったとき、訳と直し方を返す。

        同じ名前のグループの複数に名前も接続先も同じ機器があり、中身でも絞れ
        ないと、どれの機器か決められないので ConfigManager は断る
        （_group_of_device / device_group_is_ambiguous）。失敗とだけ
        出すと、訳も直し方も分からなかった（実測）。ほかの理由（移動先に同じ
        名前の機器がいる・保存の失敗など）で断ったときは、改名しても直らない
        ので付けない（グループ名が並んでいるだけで付けていた。実測）。
        付けないときは空文字。断った操作はメモリを元に戻しているので、
        断った後に聞いても、操作の前と同じ答えになる。
        """
        if not self.config_manager.device_group_is_ambiguous(
                group_name, device_name, self._endpoint_of(device_data),
                device_data):
            return ""
        return (f"\n\n同じ名前のグループ '{group_name}' の複数に、名前も接続先も"
                "同じ機器があり、どのグループの機器か決められないため、別の機器を"
                "書き換えないよう変更していません。接続先リストで先に並んでいる方を"
                "右クリックし「グループを編集」で別の名前にすると分かれます。")

    def _on_add_device(self):  # 追加
        """機器追加ダイアログを表示"""
        # グループ名リストを取得
        group_names = self._device_dialog_groups()
        
        if not group_names:
            QMessageBox.warning(
                self,
                "グループなし",
                "機器を追加するには、まずグループを作成してください。"
            )
            return
        
        # ダイアログ表示
        dialog = DeviceDialog(self, groups=group_names)
        if self._exec_dialog(dialog) == QDialog.DialogCode.Accepted:
            # 機器データ取得
            device_data = dialog.get_device_data()
            group_name = dialog.get_selected_group()

            # 機器名は全グループを通して一意。同名があると、接続や自動コマンドの
            # 所属判定が先に見つかった方を選び、別の機器へコマンドが飛ぶ
            conflict = self._device_name_conflict(device_data.get("name", ""))
            if conflict:
                self._warn_device_name_conflict(conflict)
                return

            # 設定に追加
            if self.config_manager.add_device(group_name, device_data):
                # ツリーを再読み込み
                self._load_devices()
                self.status_bar.showMessage(f"機器 '{device_data['name']}' を追加しました")
            else:
                QMessageBox.warning(self, "エラー", "機器の追加に失敗しました。"
                                    + foreign_config_hint(self.config_manager))
    
    def _on_device_connect(self, group_name: str, device_data: dict):
        """
        機器接続（右クリックメニューから）
        
        Args:
            group_name: グループ名
            device_data: 機器データ
        """
        # 実際の接続処理を実行（ダブルクリックと同じ）
        self._on_connect_requested(device_data)
    
    def _on_device_edit(self, group_name: str, device_data: dict):
        """
        機器編集
        
        Args:
            group_name: グループ名
            device_data: 機器データ
        """
        # グループ名リストを取得
        group_names = self._device_dialog_groups()
        
        # 編集ダイアログを表示
        dialog = DeviceDialog(self, groups=group_names, device_data=device_data)
        
        # デフォルトでグループを選択
        index = dialog.group_combo.findText(group_name)
        if index >= 0:
            dialog.group_combo.setCurrentIndex(index)
        
        if self._exec_dialog(dialog) == QDialog.DialogCode.Accepted:
            # 新しい機器データを取得
            new_device_data = dialog.get_device_data()
            new_group_name = dialog.get_selected_group()
            old_device_name = device_data["name"]
            new_name = new_device_data.get("name", "")

            # 改名先が別の機器の名前なら断る（名前は全グループを通して一意）。
            # 自分自身の名前のままなら、接続中でもタブが開いていても通す
            conflict = self._device_name_conflict(new_name, allow=old_device_name)
            if conflict:
                self._warn_device_name_conflict(conflict)
                return

            # タブを開いている（接続が残っている）機器の改名は断る。タブ・接続・
            # マクロの実行状態は古い名前のまま残り、接続先リストの「ツール」は
            # 新しい名前で引くので、そのセッションのマクロやキープアライブを
            # 止められなくなる。名前以外の変更はそのまま通す
            # （接続先が違えば同名の別の機器＝手編集の config のセッションなので通す）
            session_open = ((self.terminal_widget.has_terminal(old_device_name)
                             or old_device_name in self.connections)
                            and not self._session_target_conflict(
                                old_device_name, device_data))
            if new_name != old_device_name and session_open:
                QMessageBox.warning(
                    self, "機器の編集",
                    f"'{old_device_name}' のタブを開いている間は、名前を変えられません。\n"
                    "タブを閉じてから、もう一度名前を変更してください。\n"
                    "（今回の変更は保存していません）")
                return

            # 接続先（ホスト・ポート・プロトコル、シリアルならポート）の変更も
            # 同じく断る。タブと接続は古い接続先のまま残り、「ツール」から
            # 選んだマクロは古い接続先へ送られる。接続先以外の変更は通す
            if session_open and (self._endpoint_of(new_device_data)
                                 != self._endpoint_of(device_data)):
                QMessageBox.warning(
                    self, "機器の編集",
                    f"'{old_device_name}' のタブを開いている間は、接続先を変えられません。\n"
                    "タブを閉じてから変更してください。\n"
                    "（今回の変更は保存していません）")
                return

            # 差し替えは 1 回の保存で行う。削除→追加の 2 段階だと、片方の
            # 保存だけ失敗したときに機器が消えたり新旧 2 件になったりする。
            # 編集前の接続先も渡す。同じグループに同名が並んでいると、名前
            # だけでは開いた項目を指せず、別の 1 台が書き換わってしまう
            if self.config_manager.update_device(group_name, old_device_name,
                                                 new_group_name, new_device_data,
                                                 old_endpoint=self._endpoint_of(device_data),
                                                 old_device=device_data):
                # 開いているタブの再接続は device_info の写しを見る。
                # ここを更新しないと編集内容が届かず、古い接続情報のまま
                # 繋がり続ける（存在しない鍵を指定しても、以前の鍵で
                # 繋がってしまう）。名前を変えたときは古い写しを残さない。
                # 写しが名前だけ同じ別の接続先（自動検出の COM3 と登録機器
                # 「COM3」など）のものなら、そのセッションの写しなので触らない
                session = self.device_info.get(old_device_name)
                if (session is not None and self._endpoint_of(session)
                        == self._endpoint_of(device_data)):
                    del self.device_info[old_device_name]
                    self.device_info[new_device_data["name"]] = new_device_data
                # ツリーを再読み込み
                self._load_devices()
                self.status_bar.showMessage(f"機器 '{new_device_data['name']}' を更新しました")
            else:
                QMessageBox.warning(self, "エラー", "機器の更新に失敗しました。設定は変更されていません。"
                                    + self._same_name_group_hint(
                                        group_name, old_device_name, device_data)
                                    + foreign_config_hint(self.config_manager))
    
    def _on_device_delete(self, group_name: str, device_name: str,
                          device_data: dict = None):
        """
        機器削除

        Args:
            group_name: グループ名
            device_name: 機器名
            device_data: 削除を頼んだ項目の機器データ（省略時は先頭の 1 件）
        """
        # タブを開いている（接続が残っている）機器の削除は、改名と同じく断る。
        # 消すと接続先リストから項目が無くなり、実行中のマクロを「ツール」
        # から止められなくなる（接続もマクロも残る）
        # （接続先が違えば同名の別の機器＝手編集の config のセッションなので通す）
        if ((self.terminal_widget.has_terminal(device_name)
                or device_name in self.connections)
                and not (device_data is not None and
                         self._session_target_conflict(device_name, device_data))):
            QMessageBox.warning(
                self, "機器の削除",
                f"'{device_name}' のタブを開いている間は、削除できません。\n"
                "タブを閉じてから削除してください。")
            return

        # 確認ダイアログ
        reply = QMessageBox.question(
            self,
            "削除確認",
            f"機器 '{device_name}' を削除しますか？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )
        
        if reply == QMessageBox.StandardButton.Yes:
            # 削除に失敗したとき、設定に元から無かったのか（ツリーにだけ
            # 残っていた）、保存だけ失敗したのかを見分けるために控えておく。
            # 同じ名前のグループが並ぶときは、先頭だけでなく、この機器（名前と
            # 接続先）を実際に持つ同名グループがあるかで見る（remove_device が
            # グループを選ぶのと同じ読み方）。先頭だけを見ていたので、後ろの
            # グループにしか居ない機器の保存の失敗でツリーを作り直して畳んだ
            # グループが開き直り、先頭に同名の別の機器が居ると、ツリーにだけ
            # 残った行を何度削除しても消せなかった（実測）
            endpoint = self._endpoint_of(device_data)
            groups = [g for g in self.config_manager.get_groups()
                      if g.get("name") == group_name]
            if len(groups) > 1 and endpoint is not None:
                existed = any(d.get("name") == device_name
                              and self._endpoint_of(d) == endpoint
                              for g in groups for d in g.get("devices", []))
            else:
                group = self.config_manager.get_group(group_name) or {}
                existed = any(d.get("name") == device_name
                              for d in group.get("devices", []))
            # 同じグループに同名が並んでいるときは、右クリックした項目の
            # 接続先で 1 台に絞る（名前だけだと別の 1 台が消える）
            if self.config_manager.remove_device(
                    group_name, device_name,
                    endpoint=self._endpoint_of(device_data), device=device_data):
                # 消した機器の接続情報を残さない（残すと、開いたままの
                # タブで Enter を押したときに消したはずの機器へ繋がる）
                # （接続先が違う写しは、同名の別の機器のセッションのものなので残す）
                session = self.device_info.get(device_name)
                if (device_data is None or session is None
                        or self._endpoint_of(session) == self._endpoint_of(device_data)):
                    self.device_info.pop(device_name, None)
                # ツリーを再読み込み
                self._load_devices()
                self.status_bar.showMessage(f"機器 '{device_name}' を削除しました")
            else:
                if not existed:
                    # 設定に無い機器がツリーにだけ残っていた。案内だけで
                    # 済ませると、何度試しても消せない（グループの削除と同じ）。
                    # 保存に失敗しただけなら remove_device がメモリを戻して
                    # いるので、ツリーは設定と一致したまま＝作り直さない
                    self._load_devices()
                QMessageBox.warning(self, "エラー", "機器の削除に失敗しました。"
                                    + self._same_name_group_hint(
                                        group_name, device_name, device_data)
                                    + foreign_config_hint(self.config_manager))
    
    def _on_device_duplicate(self, group_name: str, device_data: dict):
        """
        機器複製
        
        Args:
            group_name: グループ名
            device_data: 機器データ
        """
        # グループ名リストを取得
        group_names = self._device_dialog_groups()
        
        # 複製データを作成（名前に「のコピー」を追加）
        duplicate_data = device_data.copy()
        duplicate_data["name"] = f"{device_data['name']}のコピー"
        
        # 追加ダイアログを表示（複製データで初期化）
        dialog = DeviceDialog(self, groups=group_names, device_data=duplicate_data)
        
        # デフォルトでグループを選択
        index = dialog.group_combo.findText(group_name)
        if index >= 0:
            dialog.group_combo.setCurrentIndex(index)
        
        if self._exec_dialog(dialog) == QDialog.DialogCode.Accepted:
            # 機器データを取得
            new_device_data = dialog.get_device_data()
            new_group_name = dialog.get_selected_group()

            # 複製でも名前の重複は理由を示して断る（追加・編集と同じ）
            conflict = self._device_name_conflict(new_device_data.get("name", ""))
            if conflict:
                self._warn_device_name_conflict(conflict)
                return

            # 設定に追加
            if self.config_manager.add_device(new_group_name, new_device_data):
                # ツリーを再読み込み
                self._load_devices()
                self.status_bar.showMessage(f"機器 '{new_device_data['name']}' を追加しました")
            else:
                QMessageBox.warning(self, "エラー", "機器の追加に失敗しました。"
                                    + foreign_config_hint(self.config_manager))
    
    def _on_device_moved(self, source_group_name: str, target_group_name: str,
                         device_name: str, device_data: dict = None):
        """
        機器移動（ドラッグアンドドロップ）

        Args:
            source_group_name: 移動元グループ名
            target_group_name: 移動先グループ名
            device_name: デバイス名
            device_data: 掴んだ項目の機器データ（省略時は先頭の 1 件）
        """
        # ConfigManagerで移動処理を実行。同じグループに同名が並んでいるときは、
        # 掴んだ項目の接続先で 1 台に絞る（名前だけだと別の 1 台が動く）
        if self.config_manager.move_device(
                source_group_name, target_group_name, device_name,
                endpoint=self._endpoint_of(device_data), device=device_data):
            # ツリーを再読み込み
            self._load_devices()
            self.status_bar.showMessage(
                f"機器 '{device_name}' を '{source_group_name}' から '{target_group_name}' に移動しました"
            )
        else:
            QMessageBox.warning(self, "エラー", "機器の移動に失敗しました。"
                                + self._same_name_group_hint(
                                    source_group_name, device_name, device_data)
                                + foreign_config_hint(self.config_manager))
    
    def _on_connect_requested(self, device_data: dict):
        """
        機器へのダブルクリック接続要求を処理
        
        Args:
            device_data: 機器データ
        """
        device_name = device_data['name']

        # 名前が同じでも接続先が違う項目からは、そのセッションへ繋がせない。
        # 繋ぐとログの記録先・再接続用の写し・タブが、別の接続先のもので
        # 上書きされる（「ツール」と同じ判定で断る）
        if self._session_target_conflict(device_name, device_data):
            self._warn_session_target_conflict(device_name)
            return

        # 既に接続中かチェック
        if device_name in self.connections:
            self.status_bar.showMessage(f"{device_name} は既に接続されています")
            return
        
        # プロトコルで分岐
        protocol = device_data.get('protocol', 'ssh')  # デフォルトはSSH
        
        if protocol == 'serial' or protocol == 'console':
            # シリアル接続
            self._connect_serial(device_data)
        elif protocol == 'telnet':
            # Telnet接続
            self._connect_telnet(device_data)
        else:
            # SSH接続
            self._connect_ssh(device_data)
    
    def _connect_ssh(self, device_data: dict):
        """
        SSH接続を確立
        
        Args:
            device_data: 機器データ
        """
        device_name = device_data['name']
        password = device_data.get('password', '')

        # 読み込み時に復号できなかったパスワードは、暗号文のままメモリに
        # 残っている。そのまま接続すると "DPAPI:..." を認証のパスワードと
        # して機器へ送り、認証失敗になる。繋ぎ直すたびに同じ値で試すので、
        # 機器側の認証失敗回数（AAA のロックアウトなど）にも数えられうる。
        # 接続を始める前に断り、機器側へは何も送らない。
        # Telnet は自動ログインをしないので対象外
        if self.config_manager.has_undecryptable_password(device_name, password):
            QMessageBox.warning(
                self, "接続できません",
                f"{device_name} のパスワードを復号できません。\n"
                "機器の編集で入れ直してください。")
            return

        # ステータスバーに接続メッセージを表示
        self.status_bar.showMessage(f"{device_name} に接続します...")

        # 新しいターミナルタブを作成
        terminal = self.terminal_widget.create_terminal_tab(device_name)

        # 接続情報を取得
        host = device_data.get('host', 'unknown')
        port = device_data.get('port', 22)
        username = device_data.get('username', '')
        ssh_key = device_data.get('ssh_key', '')
        
        # SSH接続を作成
        ssh = SSHConnection(host, port, username, password, ssh_key, self)
        # pty 要求 (RFC 4254 6.2) に、いまの表示領域の行数・桁数を使う
        cols, rows = self.terminal_widget.grid_size_for(device_name)
        ssh.set_terminal_size(cols, rows)
        
        # シグナル接続
        # 接続オブジェクトを束縛して渡す。機器名だけで辞書を引くと、
        # 接続中にタブを閉じて同名で繋ぎ直したあと、旧スレッドの遅れた
        # 通知（TCP タイムアウトは最大 20〜30 秒後）が新しい接続を捨てる
        self._attach_read_gate(device_name, ssh)
        ssh.output_received.connect(
            lambda text, c=ssh: self._on_connection_output(device_name, text, c))
        ssh.connected.connect(
            lambda c=ssh: self._on_connection_success(device_name, terminal, c))
        ssh.disconnected.connect(
            lambda c=ssh: self._on_connection_closed(device_name, c))
        ssh.error_occurred.connect(
            lambda error, c=ssh: self._on_connection_error(device_name, error, c))
        self._notice_sources.add(ssh)
        
        # ターミナルのキー入力をSSHに送信（再接続時の蓄積を防ぐため既存接続を切断）
        try:
            terminal.key_pressed.disconnect()
        except TypeError:
            pass
        terminal.key_pressed.connect(ssh.send_command)
        self._attach_send_backpressure(terminal, ssh)
        
        # 接続と機器情報を保存
        self.connections[device_name] = ssh
        self.device_info[device_name] = device_data  # 再接続用
        
        # マクロマネージャーにコールバックを登録。接続の send_command へ直結
        # せず、打鍵・貼り付けと同じターミナルの送信キューを通す。直結だと
        # まだ送り終えていない貼り付けのチャンク間へマクロやキープアライブの
        # CR が割り込み、途中までの設定行がその場で実行される
        self.macro_manager.register_send_callback(
            device_name, terminal._queue_send,
            command_callback=terminal.queue_macro_send,
            cancel_callback=terminal.cancel_macro_sends)
        
        # マクロマネージャーのシグナルをターミナルに接続（初回のみ）
        if device_name not in self.macro_signal_connected:
            self.macro_manager.command_output.connect(
                lambda dev, text, dn=device_name: self.terminal_widget.append_output(dev, text) if dev == dn else None
            )
            self.macro_signal_connected[device_name] = True
        
        # マクロリストをターミナルに設定
        macros = self.config_manager.get_global_macros()
        self.terminal_widget.set_macro_list(device_name, macros)
        
        # バックグラウンドで接続を開始
        import threading
        def connect_thread():
            try:
                success = ssh.connect()
                if not success:
                    # GUIスレッド外からウィジェットを直接触らない。
                    # 既に append_output へ接続済みのシグナルへ流す。
                    ssh.output_received.emit("\r\n接続失敗\r\n")
            except Exception as e:
                # 接続待ちの間にタブが閉じられると接続オブジェクトは破棄済みで、
                # emit が RuntimeError になる。捨てた接続の失敗は知らせない
                if not sip.isdeleted(ssh):
                    ssh.error_occurred.emit(f"接続スレッドエラー: {str(e)}")
        
        threading.Thread(target=connect_thread, daemon=True).start()
    
    def _connect_serial(self, device_data: dict):
        """
        シリアル接続を確立
        
        Args:
            device_data: 機器データ
        """
        device_name = device_data['name']
        
        # ステータスバーに接続メッセージを表示
        self.status_bar.showMessage(f"{device_name} に接続します...")
        
        # 新しいターミナルタブを作成
        terminal = self.terminal_widget.create_terminal_tab(device_name)
        
        # 接続情報を取得
        # コンソール接続ではhostフィールドにCOMポート名が入っている
        if device_data.get('protocol') == 'console':
            port = device_data.get('host', '')
        else:
            port = str(device_data.get('port', ''))
        baudrate = device_data.get('baudrate', 9600)

        # シリアル接続を作成
        serial_conn = SerialConnection(port, baudrate, self)
        
        # シグナル接続
        # 接続オブジェクトを束縛して渡す。機器名だけで辞書を引くと、
        # 接続中にタブを閉じて同名で繋ぎ直したあと、旧スレッドの遅れた
        # 通知（TCP タイムアウトは最大 20〜30 秒後）が新しい接続を捨てる
        serial_conn.output_received.connect(
            lambda text, c=serial_conn: self._on_connection_output(device_name, text, c))
        serial_conn.connected.connect(
            lambda c=serial_conn: self._on_connection_success(device_name, terminal, c))
        serial_conn.disconnected.connect(
            lambda c=serial_conn: self._on_connection_closed(device_name, c))
        serial_conn.error_occurred.connect(
            lambda error, c=serial_conn: self._on_connection_error(device_name, error, c))
        self._notice_sources.add(serial_conn)
        
        # ターミナルのキー入力をシリアルに送信（再接続時の蓄積を防ぐため既存接続を切断）
        try:
            terminal.key_pressed.disconnect()
        except TypeError:
            pass
        terminal.key_pressed.connect(serial_conn.send_command)
        # シリアルは送信スレッドが書く。書き終えるまで端末は次を渡さず、
        # 未送信の分を端末の列に残す（マクロの停止などで取り消せるように）
        terminal.set_send_backlog(serial_conn.has_pending_sends)
        serial_conn.send_drained.connect(terminal.resume_send_queue)
        
        # 接続と機器情報を保存
        self.connections[device_name] = serial_conn
        self.device_info[device_name] = device_data  # 再接続用
        
        # マクロマネージャーにコールバックを登録。接続の send_command へ直結
        # せず、打鍵・貼り付けと同じターミナルの送信キューを通す。直結だと
        # まだ送り終えていない貼り付けのチャンク間へマクロやキープアライブの
        # CR が割り込み、途中までの設定行がその場で実行される
        self.macro_manager.register_send_callback(
            device_name, terminal._queue_send,
            command_callback=terminal.queue_macro_send,
            cancel_callback=terminal.cancel_macro_sends)
        
        # マクロマネージャーのシグナルをターミナルに接続（初回のみ）
        if device_name not in self.macro_signal_connected:
            self.macro_manager.command_output.connect(
                lambda dev, text, dn=device_name: self.terminal_widget.append_output(dev, text) if dev == dn else None
            )
            self.macro_signal_connected[device_name] = True
        
        # マクロリストをターミナルに設定
        macros = self.config_manager.get_global_macros()
        self.terminal_widget.set_macro_list(device_name, macros)
        
        # バックグラウンドで接続を開始
        import threading
        def connect_thread():
            try:
                success = serial_conn.connect()
                # 接続待ちの間にタブが閉じられると接続オブジェクトは破棄済みで、
                # emit が RuntimeError になる。捨てた接続の失敗は知らせない
                if not success and not sip.isdeleted(serial_conn):
                    # GUIスレッド外からウィジェットを直接触らない。
                    # 既に append_output へ接続済みのシグナルへ流す。
                    serial_conn.output_received.emit("\r\n接続失敗\r\n")
            except Exception as e:
                if not sip.isdeleted(serial_conn):
                    serial_conn.error_occurred.emit(f"接続スレッドエラー: {str(e)}")
        
        threading.Thread(target=connect_thread, daemon=True).start()
    
    def _connect_telnet(self, device_data: dict):
        """
        Telnet接続を確立
        
        Args:
            device_data: 機器データ
        """
        device_name = device_data['name']
        
        # ステータスバーに接続メッセージを表示
        self.status_bar.showMessage(f"{device_name} に接続します...")
        
        # 新しいターミナルタブを作成
        terminal = self.terminal_widget.create_terminal_tab(device_name)
        
        # 接続情報を取得
        host = device_data.get('host', 'unknown')
        port = device_data.get('port', 23)
        username = device_data.get('username', '')
        password = device_data.get('password', '')
        
        # Telnet接続を作成
        telnet = TelnetConnection(host, port, username, password, self)
        
        # シグナル接続
        # 接続オブジェクトを束縛して渡す。機器名だけで辞書を引くと、
        # 接続中にタブを閉じて同名で繋ぎ直したあと、旧スレッドの遅れた
        # 通知（TCP タイムアウトは最大 20〜30 秒後）が新しい接続を捨てる
        self._attach_read_gate(device_name, telnet)
        telnet.output_received.connect(
            lambda text, c=telnet: self._on_connection_output(device_name, text, c))
        telnet.connected.connect(
            lambda c=telnet: self._on_connection_success(device_name, terminal, c))
        telnet.disconnected.connect(
            lambda c=telnet: self._on_connection_closed(device_name, c))
        telnet.error_occurred.connect(
            lambda error, c=telnet: self._on_connection_error(device_name, error, c))
        self._notice_sources.add(telnet)
        
        # ターミナルのキー入力をTelnetに送信（再接続時の蓄積を防ぐため既存接続を切断）
        try:
            terminal.key_pressed.disconnect()
        except TypeError:
            pass
        terminal.key_pressed.connect(telnet.send_command)
        self._attach_send_backpressure(terminal, telnet)
        
        # 接続と機器情報を保存
        self.connections[device_name] = telnet
        self.device_info[device_name] = device_data  # 再接続用
        
        # マクロマネージャーにコールバックを登録。接続の send_command へ直結
        # せず、打鍵・貼り付けと同じターミナルの送信キューを通す。直結だと
        # まだ送り終えていない貼り付けのチャンク間へマクロやキープアライブの
        # CR が割り込み、途中までの設定行がその場で実行される
        self.macro_manager.register_send_callback(
            device_name, terminal._queue_send,
            command_callback=terminal.queue_macro_send,
            cancel_callback=terminal.cancel_macro_sends)
        
        # マクロマネージャーのシグナルをターミナルに接続（初回のみ）
        if device_name not in self.macro_signal_connected:
            self.macro_manager.command_output.connect(
                lambda dev, text, dn=device_name: self.terminal_widget.append_output(dev, text) if dev == dn else None
            )
            self.macro_signal_connected[device_name] = True
        
        # マクロリストをターミナルに設定
        macros = self.config_manager.get_global_macros()
        self.terminal_widget.set_macro_list(device_name, macros)
        
        # バックグラウンドで接続を開始
        import threading
        def connect_thread():
            try:
                success = telnet.connect()
                # 接続待ちの間にタブが閉じられた接続は破棄済みのことがあり、
                # emit が RuntimeError になる。捨てた接続の失敗は知らせない
                if not success and not telnet._disposed:
                    # GUIスレッド外からウィジェットを直接触らない。
                    # 既に append_output へ接続済みのシグナルへ流す。
                    telnet.output_received.emit("\r\n接続失敗\r\n")
            except Exception as e:
                telnet.error_occurred.emit(f"接続スレッドエラー: {str(e)}")
        
        threading.Thread(target=connect_thread, daemon=True).start()
    
    def _is_current_connection(self, device_name: str, conn) -> bool:
        """conn がいま device_name に登録されている接続なら True

        conn が None の呼び出し（接続を束縛しない古い経路）は常に現在の
        ものとして扱う。
        """
        return conn is None or self.connections.get(device_name) is conn

    def _discard_stale(self, device_name: str, conn) -> None:
        """置き換えられた接続からの通知を捨て、その接続の資源を閉じる

        旧スレッドが遅れて成功した場合、Transport スレッドと機器側の
        セッションが生きたまま誰からも参照されなくなる。閉じておく。
        """
        print(f"[Connection] {device_name}: 置き換え済みの接続からの通知を無視します")
        try:
            conn.dispose()
        except Exception as e:
            print(f"[Connection] {device_name} の旧接続の後始末に失敗: {e}")
        self._release_object(conn)

    def _attach_read_gate(self, device_name: str, conn) -> None:
        """画面の描き待ちが多すぎる間、この接続の受信を止められるようにする

        TCP で繋ぐ接続（SSH / Telnet）だけに渡す。読むのを止めると相手側は
        ウィンドウが開くまで送るのを待つので、取りこぼしは起きない。
        シリアルにはその折り返しが無く（止めれば取りこぼす）、速度も
        描画が追いつかない域には届かないので渡さない。
        """
        setter = getattr(conn, "set_read_gate", None)
        if setter is not None:
            setter(self.terminal_widget.output_gate(device_name))

    @staticmethod
    def _attach_send_backpressure(terminal, conn) -> None:
        """接続が待たずに書けるときだけ、端末が次の区切りを渡すようにする

        Telnet は渡された区切りをその場で書き、SSH は書き手のスレッドへ渡して
        書き終わりを短く待つ（書き終わるまでは書けない扱い）。読むのが遅い機器へ
        大きく貼り付けると、受信ウィンドウや送信バッファが空かないまま
        時間切れになり、送信エラーとして切断していた（実機の IOSv で 16KB が
        途中で切れた）。接続の has_pending_sends を端末へ渡し、書けるように
        なった知らせ（send_drained）で続きを渡させる。未送信の分は端末の列に
        残るので、マクロの停止で取り消せ、再接続待ちでは捨てられる。
        背圧の口を持たない接続（テストの偽物など）では、これまでどおり。
        """
        backlog = getattr(conn, "has_pending_sends", None)
        drained = getattr(conn, "send_drained", None)
        if backlog is None or drained is None:
            return
        terminal.set_send_backlog(backlog)
        drained.connect(terminal.resume_send_queue)

    def _on_connection_output(self, device_name: str, text: str, conn=None):
        """受信出力をターミナルへ流す（置き換え済みの接続からは流さない）

        ただし「置き換えられた」と言えるのは、その機器に別の接続が
        登録されているときだけ。接続クラスは失敗のとき先に
        error_occurred を出すので、connect_thread の「接続失敗」は
        _on_connection_error が接続を外した直後に届く。登録が無いのに
        捨てると、失敗した接続の通知が一切画面に出なくなる。
        """
        if (not self._is_current_connection(device_name, conn)
                and self.connections.get(device_name) is not None):
            return
        self.terminal_widget.queue_output(device_name, text)

    def _drop_sftp_manager(self, device_name: str) -> None:
        """機器の SFTP マネージャを切断して外し、表示中ならパネルも空にする

        後始末では SSH の接続を先に閉じてから呼ぶ。SFTPClient.close は SFTP の
        チャネルへ CHANNEL_CLOSE を書くので、相手が TCP まで受け取りを止めて
        いる間は書けるまで GUI スレッドが止まる（実測: タブを閉じるのに 4.9 秒）。
        先に Transport が閉じていれば、チャネルも閉じ済みで何も書かない。
        SSH を閉じる前には _let_sftp_finish で進行中の操作を待っておく。
        """
        if device_name not in self.sftp_managers:
            return
        sftp_mgr = self.sftp_managers.pop(device_name)
        try:
            sftp_mgr.disconnect()
        except Exception:
            pass
        self._release_object(sftp_mgr)
        if self.sftp_panel.current_device == device_name:
            self.sftp_panel.clear()

    def _let_sftp_finish(self, device_name: str,
                         deadline: Optional[float] = None) -> None:
        """SSH を閉じる前に、その機器の SFTP の進行中の操作を上限つきで待つ

        後始末は SSH を SFTP より先に閉じる（_drop_sftp_manager 参照）。
        待たずに閉じると、置き換えの途中のアップロードが Transport ごと
        断ち切られ、機器に旧版の設定ファイルと一時名が残る。posix_rename の
        無い機器では最終名を消した直後に切れ、最終名が無くなる（実測。
        進捗が 100% に見えた直後に閉じても起きる）。知らせは画面に出ない。
        新しい操作を止め、いま走っている操作が手を離すのを待つ。待つだけで
        何も書かないので、相手が TCP まで詰まっていても止まるのは
        SFTPManager._DISCONNECT_WAIT_SECONDS まで。1 回の後始末で呼ばれる
        2 回目以降（タブの × から _on_connection_closed へ入る）と、あとの
        disconnect は、最初の期限の残りだけ待つ（SFTPManager.quiesce 参照）。
        deadline は、複数台で同じ期限を使うとき（closeEvent）に渡す。
        """
        sftp_mgr = self.sftp_managers.get(device_name)
        if sftp_mgr is None:
            return
        try:
            sftp_mgr.quiesce(deadline)
        except Exception as e:
            print(f"[SFTP] {device_name} の転送の終わりを待てませんでした: {e}")

    def _on_connection_success(self, device_name: str, terminal, conn=None):
        """接続成功時の処理（SSH/Telnet/シリアル共通）"""
        if not self._is_current_connection(device_name, conn):
            self._discard_stale(device_name, conn)
            return
        self.status_bar.showMessage(f"{device_name} に接続しました")
        terminal.set_input_enabled(True)  # キー入力を有効化
        # 再接続待ちを解くのはここ。タブを使い回す再接続（接続ボタン・
        # ダブルクリック）は create_terminal_tab を通るが、そちらで解くと
        # 再接続に失敗したときに待ちが戻らず、画面に残る「Enterキーを
        # 押すと再接続します」の案内どおりに操作できなくなる
        terminal.set_reconnect_mode(False)
        # 開いている途中に変えたボーレートをポートが拒んでいたら、ツリーと
        # 再接続用の写しを実際の速度へ戻す
        self._restore_serial_baudrate(device_name, conn)
        # グループの自動実行コマンドをGUIスレッドで送信する
        self.run_auto_commands_requested.emit(device_name)
        
        # SSH接続の場合はSFTPセッションも確立
        if device_name in self.connections:
            conn = self.connections[device_name]
            if isinstance(conn, SSHConnection) and conn.client:
                self._start_sftp_session(device_name, conn)

    def _start_sftp_session(self, device_name: str, conn) -> None:
        """SFTP セッションの確立をワーカースレッドで始める

        open_sftp() は機器が subsystem 要求に答えるまで戻らず、paramiko の
        読み取りには timeout が無い。GUI スレッドで待つと、その間イベント
        ループが完全に止まり、接続済みのシェルの受信出力すら画面に出ない。
        結果は _sftp_session_ready で GUI スレッドへ戻す。
        """
        # SFTPマネージャーを作成（親は GUI スレッドのまま）
        sftp_manager = SFTPManager(self)

        # エラーシグナルを接続してデバッグ
        sftp_manager.error_occurred.connect(
            lambda err, c=conn: self._on_sftp_error(device_name, err, c)
        )
        self._notice_sources.add(sftp_manager)

        client = conn.client

        def sftp_connect_thread():
            try:
                ok = sftp_manager.connect(client)
            except Exception as e:
                import traceback
                print(f"[ERROR] SFTP接続エラー: {device_name}")
                print(f"  エラー: {str(e)}")
                print(f"  詳細:\n{traceback.format_exc()}")
                ok = False
            self._sftp_session_ready.emit(device_name, sftp_manager, conn, ok)

        import threading
        threading.Thread(target=sftp_connect_thread, daemon=True).start()

    def _on_sftp_session_ready(self, device_name: str, sftp_manager,
                               conn, ok: bool) -> None:
        """SFTP セッションの確立結果を受け取る（GUI スレッド）

        sftp_managers へ入れないまま帰る道では、_start_sftp_session が
        parent=MainWindow で作った SFTPManager を自分で手放す。辞書から
        外す側（_drop_sftp_manager）だけでは届かないので、SFTP を有効に
        していない機器へ繋ぐたびに抜け殻が 1 個ずつ積み上がる。
        """
        if not self._is_current_connection(device_name, conn):
            # 待っている間にタブを閉じた／繋ぎ直した。遅れて開いた
            # セッションは登録せず、機器側に残さないよう閉じる
            try:
                sftp_manager.disconnect()
            except Exception:
                pass
            self._release_object(sftp_manager)
            return
        if not ok:
            # SFTP接続失敗 - エラーダイアログは表示せず、ログのみ
            print(f"[INFO] SFTP接続失敗: {device_name} - 機器がSFTPをサポートしていない可能性があります")
            # ステータスバーは通常の接続メッセージのまま（ユーザーを混乱させない）
            self._release_object(sftp_manager)
            return
        self.sftp_managers[device_name] = sftp_manager
        # 現在アクティブなタブの場合はSFTPパネルに表示
        if self.terminal_widget.get_current_tab_name() == device_name:
            self.sftp_panel.set_sftp_manager(
                sftp_manager, device_name,
                self._describe_target(device_name))
            # SFTPパネルを表示
            self._select_tool_tab("sftp")
        self.status_bar.showMessage(f"{device_name} に接続しました（SFTP有効）")


    def _describe_target(self, device_name: str) -> str:
        """機器の接続先（host:port）を返す。分からなければ空文字。

        SFTP パネルに出して、送り先の取り違えに気づけるようにする。
        """
        conn = self.connections.get(device_name)
        host = getattr(conn, "host", "")
        if not host:
            return ""
        port = getattr(conn, "port", 22)
        return host if port == 22 else "%s:%s" % (host, port)

    def _on_terminal_tab_changed(self, device_name: str) -> None:
        """表示中のターミナルに合わせて SFTP パネルを切り替える

        追従しないと、別の機器のターミナルを見ながら、その1つ前に
        繋いだ機器へファイルを送ることになる。パネルに機器名が出ない
        ため、送り先が違うことに気づけない。
        """
        manager = self.sftp_managers.get(device_name)
        if manager is not None:
            if self.sftp_panel.current_device != device_name:
                self.sftp_panel.set_sftp_manager(
                    manager, device_name, self._describe_target(device_name))
        elif self.sftp_panel.current_device:
            # いま見ている機器に SFTP が無いなら、前の機器のものを残さない
            self.sftp_panel.clear()

        self._show_terminal_size(device_name)

    def _find_group_of_device(self, device_name: str, endpoint=None):
        """機器名から所属グループを返す(見つからなければNone)

        手編集・持ち込みの config では、別々のグループに同じ名前の機器が
        並ぶ（読み込みは警告だけで残す）。名前だけで探すと必ず先頭の
        グループに当たり、2 台目へ繋いでも 1 台目のグループの自動実行
        コマンドがその機器へ流れていた（実測）。

        その名前の機器が複数のグループにあるときは、endpoint（接続した
        機器の device_endpoint() の戻り値）で 1 つに絞る。編集・削除・
        移動で同名の機器を見分けるのと同じ読み方。それでも 1 つに
        決まらなければ、どのグループの機器か分からないので None を返す。
        1 つのグループにしか無い名前は、今までどおりそのグループを返す。
        """
        groups = [group for group in self.config_manager.get_groups()
                  if any(device.get("name") == device_name
                         for device in group.get("devices", []))]
        if len(groups) <= 1:
            return groups[0] if groups else None
        matched = [group for group in groups
                   if any(device.get("name") == device_name
                          and self._endpoint_of(device) == endpoint
                          for device in group.get("devices", []))]
        return matched[0] if len(matched) == 1 else None

    def _is_autodetected_device(self, device_name: str) -> bool:
        """いま繋いでいるのが、自動検出したCOMポートかを返す

        検出したポートは config に無いので、機器名の一意性検査
        （find_device_group）にかからず、登録機器と同じ名前になりうる。
        名前だけで所属グループを引くと、別の機器のグループが見つかる。
        """
        device_data = self.device_info.get(device_name)
        if not isinstance(device_data, dict):
            return False
        return device_data.get('source') == 'autodetect'

    @staticmethod
    def _endpoint_of(device_data):
        """機器データが指す接続先を、比べられる形で返す（辞書でなければ None）

        自動検出か登録か・プロトコル・ホストとポート（シリアルはポート名）。
        _on_connect_requested と _connect_ssh / _connect_telnet /
        _connect_serial が実際に使う値と同じ読み方をする。

        ConfigManager も同名の機器を見分けるのに同じ組を使うので、読み方が
        ずれないよう core 側の device_endpoint() をそのまま呼ぶ。
        """
        return device_endpoint(device_data)

    def _tools_target_matches(self, device_name: str, device_data: dict) -> bool:
        """「ツール」を開いた項目が、その名前のセッションと同じ接続先かを返す

        「ツール」は機器名でセッションを引く。名前が同じでも接続先が違う
        項目（後から挿した自動検出の COM3 と、登録機器の「COM3」など）から
        操作させると、別の機器へマクロが送られる。セッションの接続先は、
        接続したときの機器データの写し（device_info）で見る。
        """
        session = self.device_info.get(device_name)
        return (session is not None
                and self._endpoint_of(session) == self._endpoint_of(device_data))

    def _session_target_conflict(self, device_name: str, device_data: dict) -> bool:
        """その名前のセッションと、選んだ項目の接続先が食い違うかを返す

        「ツール」と同じ照合を、接続・切断の入口にも使う。名前だけで
        セッションを引くと、後から挿した自動検出の COM3 を選んで「切断」を
        押したときに登録機器「COM3」の SSH セッションが切れ、切断済みで
        タブだけ残っている「COM3」へ繋ぐとログの記録先と再接続用の写しが
        乗っ取られる。

        セッション（タブか接続）が無ければ、名前が空いているだけなので
        通す。接続時の写しが無いときは接続先を比べられないので通す。
        """
        if not (self.terminal_widget.has_terminal(device_name)
                or device_name in self.connections):
            return False
        if self.device_info.get(device_name) is None:
            return False
        return not self._tools_target_matches(device_name, device_data)

    def _warn_session_target_conflict(self, device_name: str) -> None:
        """接続先が食い違う項目から操作されたことを伝える"""
        self.status_bar.showMessage(
            f"{device_name}: 選んだ項目は、この名前のセッションの接続先と違います")

    def _on_serial_baudrate_changed(self, port: str, baudrate: int):
        """自動検出COMポートのボーレート変更を、開いている接続と再接続用の写しへ反映する

        機器側で `speed 115200` などを実行したあと、ツリーでボーレートを
        合わせれば、タブを閉じて繋ぎ直さなくてもそのまま打てるようにする。
        開いている接続にはその場で反映する（ポートは開いたまま）。

        device_info は初回接続時の機器データの写しで、Enter による再接続は
        こちらを読む。ツリー側だけ更新すると、接続ボタン（ツリー項目を読む）
        と Enter で違うボーレートになり、コンソール出力が文字化けする。

        config 由来の機器は設定ファイルの値が正なので触らない。

        Args:
            port: ボーレートを変えたシリアルポート名
            baudrate: 新しいボーレート
        """
        for device_name, device_data in self.device_info.items():
            if not isinstance(device_data, dict):
                continue
            if device_data.get('source') != 'autodetect':
                continue
            if device_data.get('port') != port:
                continue
            device_data['baudrate'] = baudrate
            conn = self.connections.get(device_name)
            if not isinstance(conn, SerialConnection):
                continue
            if conn.set_baudrate(baudrate):
                self.status_bar.showMessage(
                    f"{device_name}: ボーレートを {baudrate} baud に変更しました")
            else:
                # 接続は生きているので切らない。ポートが拒むのは、アダプタが
                # その速度に対応していないか、抜かれた場合で、どちらも繋ぎ
                # 直して直るとは限らないので、起きたことだけを伝える。
                # ツリーと再接続用の写しは、接続が使っている値へ戻す
                self._restore_serial_baudrate(device_name, conn)
                self.status_bar.showMessage(
                    f"{device_name}: ボーレートを {baudrate} baud に変更できませんでした"
                    "（接続は元のボーレートのままです）")

    def _restore_serial_baudrate(self, device_name: str, conn) -> None:
        """自動検出の機器のツリーと再接続用の写しを、接続が使っている速度へ戻す

        ポートがボーレートの変更を拒むと、接続は元の速度のまま（conn.baudrate
        も元の値）なのに、ツリーのチェックと device_info は選んだ値のまま
        残る。Enter の再接続はその値で開こうとして失敗する。開いている途中の
        変更が拒まれた場合は、connect() が conn.baudrate を開いたときの値へ
        戻しているので、接続できたときにも呼ぶ。

        Args:
            device_name: 機器名
            conn: その機器の接続（baudrate を持たない接続では何もしない）
        """
        actual = getattr(conn, 'baudrate', None)
        device_data = self.device_info.get(device_name)
        if (actual is None or not isinstance(device_data, dict)
                or device_data.get('source') != 'autodetect'
                or device_data.get('baudrate') == actual):
            return
        device_data['baudrate'] = actual
        self.device_tree.restore_baudrate(device_data.get('port'), actual)

    def _run_auto_commands(self, device_name: str):
        """接続先グループの自動実行コマンドを送信する(GUIスレッドで実行)"""
        if device_name not in self.connections:
            return
        # 自動検出したCOMポートは、どのグループにも属さない。名前が同じ
        # というだけで登録機器のグループを当てると、SSH機器向けのコマンドが
        # シリアルコンソール（機器の素のCLI）へそのまま流れる
        if self._is_autodetected_device(device_name):
            return
        # 同名の機器が別のグループにもあるとき、繋いだ機器がどちらかは
        # 接続したときの機器データの写しの接続先で見分ける
        group = self._find_group_of_device(
            device_name, self._endpoint_of(self.device_info.get(device_name)))
        if not group:
            return
        commands = group.get("auto_commands", [])
        if not commands:
            return
        # 送る直前にもう一度、文字列だけの list かを確かめる。読み込みと
        # 保存の経路は同じ検査をしているが、そこを通らずにメモリへ入った
        # 値（外部から config を差し替えられた場合など）をそのまま list()
        # すると、文字列は 1 文字ずつ、辞書はキーだけが実機へ送られる
        if not ConfigManager._is_valid_auto_commands(commands):
            print(f"[WARNING] グループ '{group.get('name')}' の自動実行コマンドが"
                  f"文字列の配列ではないため送信しません")
            self.status_bar.showMessage(
                f"{device_name}: グループの自動実行コマンドの形式が正しくない"
                f"ため送信しません")
            return
        from PyQt6.QtCore import QTimer
        # シェルのプロンプトが出るまで少し待ってから送信する。待っている間に
        # 切断・再接続されていたら始めない（同名の新しい接続へ前の接続向けの
        # コマンドを送ることになる）。接続オブジェクトの同一性で見る
        conn = self.connections.get(device_name)

        def start_if_still_this_session():
            if self.connections.get(device_name) is conn:
                self.macro_manager.start_command_list(device_name, list(commands), 1000)

        QTimer.singleShot(800, start_if_still_this_session)
        self.status_bar.showMessage(f"{device_name}: 自動実行コマンドを送信します...")

    def _dispose_connection(self, device_name: str):
        """接続を閉じてから辞書から外す

        辞書から del するだけだと、シリアルは COM ポートを掴んだまま、
        SSH は SSHClient と Transport スレッドを抱えたまま残る。各接続は
        parent=self で作られていて Qt からも参照され続けるため、参照を
        捨てても解放されない。Windows の COM は同一プロセス内でも排他な
        ので、掴まれたままだと再接続が Access is denied で通らず、アプリを
        再起動するまで復旧できない。

        disconnect() ではなく dispose() を呼ぶ。disconnect() は末尾で
        disconnected を出すので、切断処理の中から呼ぶと再入する。
        """
        conn = self.connections.pop(device_name, None)
        if conn is None:
            return
        # この接続宛てのマクロ（コマンドリスト・キープアライブ・送信先）も
        # ここで止める。残すと切断中もインデックスが進み、同名で再接続した
        # 瞬間に残りのコマンドが新しいセッションへ送られる
        try:
            self.macro_manager.cleanup_device(device_name)
            # タブ側の「キープアライブ動作中」の印も消す。残すと再接続後の
            # 右クリックメニューが「停止」を出し続け、入れ直せない
            self.terminal_widget.set_keepalive_status(device_name, False)
        except Exception as e:
            print(f"[Connection] {device_name} のマクロ停止に失敗: {e}")
        try:
            conn.dispose()
        except Exception as e:
            print(f"[Connection] {device_name} の後始末に失敗: {e}")
        self._release_object(conn)

    # 接続・SFTP マネージャの知らせのうち、窓が lambda で受けているもの
    _NOTICE_SIGNALS = ("output_received", "connected", "disconnected",
                       "error_occurred")

    @staticmethod
    def _detach_notifications(obj) -> None:
        """閉じた窓へ、接続・SFTP の知らせ（受信・接続・切断・エラー）が届かないようにする

        これらは接続オブジェクトを既定値に束縛した lambda で受けている。窓を
        閉じたあとも接続スレッドは知らせを出しうる（Enter で始めた再接続の
        失敗など）。キュー接続なので配送待ちに残り、そのあと窓ごと GC に
        回収されると、CPython は lambda の既定値と名前を空にする。それでも
        PyQt の中継は配送待ちの知らせで空の lambda を呼ぶ（実測:
        TypeError: () missing 1 required positional argument: 'c'。excepthook が
        既定のままなら qFatal でプロセスが落ちる）。deleteLater では防げない
        （削除より先に配送待ちが届く）。結び付きを外せば、残った知らせは
        誰も呼ばない。
        """
        for name in MainWindow._NOTICE_SIGNALS:
            # シグナルを引くところから守る。接続が失敗・切断して C++ 側が
            # 破棄されても、再接続待ちの端末が has_pending_sends を握るので
            # ラッパーは登録簿に残り、引くと RuntimeError になる（実測:
            # closeEvent が途中で止まり、別ウィンドウのツールが閉じなかった）。
            # C++ 側が消えていれば結び付きも一緒に消えているので、飛ばしてよい
            try:
                signal = getattr(obj, name, None)
                if signal is None:
                    continue
                signal.disconnect()
            except (TypeError, RuntimeError, AttributeError):
                pass  # 結び付きが無い / 既に破棄済み / シグナルでない

    @staticmethod
    def _release_object(obj) -> None:
        """用済みの QObject を MainWindow の子から外す

        接続も SFTPManager も parent=MainWindow で作られるので、閉じて
        辞書から外しても Qt が参照を持ち続ける。接続・切断を繰り返す
        ほど抜け殻が積み上がり、閉じても減らない。

        その場で破棄せず deleteLater に渡す。後始末は接続自身の
        disconnected シグナルの中から呼ばれるので、発行中の
        オブジェクトをその場で壊すと落ちる。
        """
        try:
            obj.deleteLater()
        except (AttributeError, RuntimeError):
            pass  # QObject でない / 既に破棄済み

    def _on_connection_closed(self, device_name: str, conn=None):
        """接続切断時の処理（SSH/シリアル共通）"""
        if not self._is_current_connection(device_name, conn):
            self._discard_stale(device_name, conn)
            return
        self.status_bar.showMessage(f"{device_name} から切断されました")
        
        # 接続を閉じてから削除（閉じないとポートを掴んだまま残る）。
        # SFTP より先に閉じる（_drop_sftp_manager 参照）。機器がシェルだけを
        # 閉じたときは SFTP が生きているので、進行中の転送を先に待つ
        self._let_sftp_finish(device_name)
        self._dispose_connection(device_name)
        
        # SFTP接続を切断
        self._drop_sftp_manager(device_name)

        # 切断メッセージと再接続方法を表示
        self.terminal_widget.show_notice(
            device_name, 
            "\n\n========================================\n"
            "セッションが切断されました\n"
            "========================================\n"
            "Enterキーを押すと再接続します\n\n"
        )
        
        # 再接続可能な状態にする
        self.terminal_widget.enable_reconnect(device_name, self._reconnect_device)
    
    def _on_connection_error(self, device_name: str, error: str, conn=None):
        """接続エラー時の処理（SSH/シリアル共通）"""
        if not self._is_current_connection(device_name, conn):
            self._discard_stale(device_name, conn)
            return
        self.status_bar.showMessage(f"{device_name}: エラー - {error}")
        
        # エラーメッセージを表示
        if "送信エラー" in error or "Socket is closed" in error:
            # 送信エラーの場合は切断として扱う
            self._on_connection_closed(device_name, conn)
        else:
            # その他のエラー
            self.terminal_widget.show_notice(device_name, f"\nエラー: {error}\n")
            self._let_sftp_finish(device_name)
            self._dispose_connection(device_name)
            # 閉じた client を抱えた SFTP マネージャを残さない（SSH の後に閉じる）
            self._drop_sftp_manager(device_name)
            # 切断時（_on_connection_closed）と同じく再接続待ちへ戻す。
            # ここを抜かすと、Enter で始めた再接続が失敗したあと誰も待ちを
            # 張り直さず、画面に残る案内どおりに Enter を押しても何も
            # 起きない。機器の再起動中など、再接続の失敗は普通に起きる
            self.terminal_widget.show_notice(
                device_name, "\nEnterキーを押すと再接続します\n\n")
            self.terminal_widget.enable_reconnect(device_name, self._reconnect_device)
    
    def _reconnect_device(self, device_name: str):
        """
        機器に再接続
        
        Args:
            device_name: 機器名
        """
        # 機器情報を取得
        if device_name not in self.device_info:
            self.terminal_widget.show_notice(device_name, "\n再接続情報が見つかりません\n")
            return
        
        # 再接続メッセージ
        self.terminal_widget.show_notice(device_name, "再接続中...\n\n")
        
        # 接続処理を実行
        device_data = self.device_info[device_name]
        self._on_connect_requested(device_data)
    
    def _on_connect_button_clicked(self):
        """
        「接続」ボタンがクリックされたときの処理
        """
        # 選択中の機器を取得
        result = self.device_tree.get_selected_device()
        
        if result is None:
            # 何も選択されていない場合は何もしない
            return
        
        group_name, device_data = result
        
        # 接続処理を実行（ダブルクリックと同じ処理）
        self._on_connect_requested(device_data)

    def _on_disconnect_button_clicked(self):
        """
        「切断」ボタンがクリックされたときの処理

        選択中の機器が接続中なら、タブの × と同じ後始末（マクロ停止・
        SFTP 切断・接続切断）を行う。タブは閉じないので、そのまま
        再接続できる。
        """
        result = self.device_tree.get_selected_device()
        if result is None:
            return

        group_name, device_data = result
        device_name = device_data.get('name')
        if device_name not in self.connections:
            self.status_bar.showMessage(f"{device_name} は接続されていません")
            return

        # 名前が同じでも接続先が違う項目からは切らない。「ツール」は同じ
        # 判定で灰色になるのに、このボタンだけ無関係なセッションを切っていた
        if self._session_target_conflict(device_name, device_data):
            self._warn_session_target_conflict(device_name)
            return

        self._on_tab_closed(device_name)
    
    def _on_terminal_resized(self, device_name: str, cols: int, rows: int):
        """端末の行数・桁数の変化を機器へ伝える (RFC 4254 6.7)。

        SSH だけが対応している。Telnet (RFC 1073) と シリアルは未対応
        なので、伝えられない接続では黙って何もしない。
        """
        conn = self.connections.get(device_name)
        if conn is not None and hasattr(conn, "set_terminal_size"):
            conn.set_terminal_size(cols, rows)
        if device_name == self.terminal_widget.get_current_tab_name():
            self.terminal_size_label.setText("%d x %d" % (cols, rows))

    def _on_tab_closed(self, device_name: str):
        """
        タブが閉じられたときの処理
        
        Args:
            device_name: 機器名
        """
        # マクロマネージャーのクリーンアップ
        self.macro_manager.cleanup_device(device_name)
        
        # SSH接続を切断（接続が存在する場合のみ）。SFTP より先に閉じる
        # （_drop_sftp_manager 参照）。その前に進行中の転送を待つ
        self._let_sftp_finish(device_name)
        if device_name in self.connections:
            try:
                self.connections[device_name].disconnect()
            except Exception as e:
                print(f"切断エラー: {e}")
            
            # 接続辞書から削除（もう一度存在確認）
            if device_name in self.connections:
                del self.connections[device_name]
            
            self.status_bar.showMessage(f"{device_name} の接続を切断しました")
        
        # SFTP接続を切断
        self._drop_sftp_manager(device_name)
    
    def _on_add_group(self):
        """グループ追加ダイアログを表示"""
        # 既存のグループ名リストを取得
        existing_groups = [g["name"] for g in self.config_manager.get_groups()]

        # ダイアログ表示
        dialog = GroupDialog(self, existing_groups=existing_groups)
        if self._exec_dialog(dialog) == QDialog.DialogCode.Accepted:
            # グループ名と自動実行コマンドを取得
            group_name = dialog.get_group_name()
            auto_commands = dialog.get_auto_commands()

            # 設定に追加
            if self.config_manager.add_group(group_name, auto_commands):
                # ツリーを再読み込み
                self._load_devices()
                self.status_bar.showMessage(f"グループ '{group_name}' を追加しました")
            else:
                # add_group は「同名が既にある」場合も False を返す
                self._warn_change_failed(
                    "グループの追加", self.config_manager.last_save_failed)

    def _warn_change_failed(self, what: str, save_failed: bool):
        """
        設定の変更に失敗したことを知らせる

        ConfigManager の各 mutator は、保存に失敗したら in-memory の設定も
        元へ戻す（機器・マクロと同じ）。どちらの失敗でも実行中の設定は
        変わっていないので、ツリーは作り直さない。作り直すと、設定は
        変わっていないのに畳んでいたグループが開き直り、選択も外れる。

        戻り値の False だけでは「保存だけ失敗した」と「そもそも受け付け
        られなかった（同名グループが既にある等）」を区別できないので、
        ConfigManager.last_save_failed を渡してもらって文面を分ける。

        Args:
            what: 失敗した操作の名前（例: "グループ名の変更"）
            save_failed: 設定ファイルへの保存に失敗したか
        """
        if save_failed:
            QMessageBox.warning(
                self, "エラー",
                f"{what}を設定ファイルへ保存できませんでした。\n"
                "保存できなかったので、変更は反映していません。"
                + foreign_config_hint(self.config_manager))
        else:
            QMessageBox.warning(self, "エラー", f"{what}に失敗しました。")

    def _on_edit_group(self, group_name: str):
        """
        グループ編集ダイアログを表示

        Args:
            group_name: 編集対象のグループ名
        """
        # 既存のグループ名リストと、現在の自動実行コマンドを取得
        existing_groups = [g["name"] for g in self.config_manager.get_groups()]
        group = self.config_manager.get_group(group_name)
        # 読み込み時にそろえてはいるが（ConfigManager の
        # _normalize_optional_list）、ここで例外になるとこのグループは
        # 編集で直せなくなるので、読み手側でもリスト以外は空として扱う
        stored = group.get("auto_commands") if group else None
        auto_commands = list(stored) if isinstance(stored, list) else []

        # ダイアログ表示
        dialog = GroupDialog(self, group_name=group_name,
                             existing_groups=existing_groups,
                             auto_commands=auto_commands)
        if self._exec_dialog(dialog) != QDialog.DialogCode.Accepted:
            return

        new_group_name = dialog.get_group_name()
        new_auto_commands = dialog.get_auto_commands()

        # 改名は名前が変わったときだけ行う。同じ名前で rename_group を呼ぶと
        # 「既に存在します」と判定されて False が返り、誤った警告が出るため。
        if new_group_name != group_name:
            if not self.config_manager.rename_group(group_name, new_group_name):
                # rename_group は「保存失敗」のほか「対象が無い」「新名が重複」でも
                # False を返す。保存に失敗した分は巻き戻っているので、同じ
                # ダイアログで変えた自動実行コマンドも当てずにここで止める
                self._warn_change_failed(
                    "グループ名の変更", self.config_manager.last_save_failed)
                return

        # 自動実行コマンドは改名後の名前で保存する
        if not self.config_manager.set_group_auto_commands(new_group_name, new_auto_commands):
            save_failed = self.config_manager.last_save_failed
            if new_group_name != group_name:
                # 改名は上の rename_group で保存できている。ツリーを旧名の
                # まま残すと、そこからの機器の編集・削除・移動が旧名で
                # グループを探して失敗するので、作り直してから知らせる
                self._load_devices()
                QMessageBox.warning(
                    self, "エラー",
                    "グループ名の変更は保存しました。\n"
                    + ("自動実行コマンドは保存できなかったので、反映していません。"
                       if save_failed else "自動実行コマンドの保存に失敗しました。"))
                return
            self._warn_change_failed("自動実行コマンドの変更", save_failed)
            return

        self._load_devices()
        if new_group_name != group_name:
            self.status_bar.showMessage(
                f"グループ '{group_name}' を '{new_group_name}' に変更しました")
        else:
            self.status_bar.showMessage(f"グループ '{group_name}' を更新しました")
    
    def _on_delete_group(self, group_name: str):
        """
        グループ削除
        
        Args:
            group_name: 削除対象のグループ名
        """
        # グループ内の機器数を確認
        group = self.config_manager.get_group(group_name)
        if group and len(group.get("devices", [])) > 0:
            QMessageBox.warning(
                self,
                "削除エラー",
                f"グループ '{group_name}' には機器が含まれています。\n"
                "先に機器を削除するか、他のグループに移動してください。"
            )
            return
        
        # 確認ダイアログ
        reply = QMessageBox.question(
            self,
            "削除確認",
            f"グループ '{group_name}' を削除しますか？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )
        
        if reply == QMessageBox.StandardButton.Yes:
            if self.config_manager.remove_group(group_name):
                # ツリーを再読み込み
                self._load_devices()
                self.status_bar.showMessage(f"グループ '{group_name}' を削除しました")
            else:
                # remove_group は「元からグループが無かった」場合も False
                if group is None:
                    # 設定に無いグループがツリーにだけ残っていた。案内だけで
                    # 済ませると、何度試しても「失敗しました」が出るだけで、
                    # 利用者は表示から消せない。設定に合わせて作り直す
                    self._load_devices()
                self._warn_change_failed(
                    "グループの削除", self.config_manager.last_save_failed)
    
    def _on_save_log(self):
        """ログ保存メニューがクリックされたときの処理"""
        self.terminal_widget.save_current_log()
    
    def _on_start_log_recording(self):
        """ログ記録開始メニューがクリックされたときの処理"""
        self.terminal_widget.start_log_recording()
    
    def _on_stop_log_recording(self):
        """ログ記録停止メニューがクリックされたときの処理"""
        self.terminal_widget.stop_log_recording()
    
    def _on_copy(self):
        """現在のターミナルの選択範囲をクリップボードへコピーする"""
        terminal = self.terminal_widget.get_current_terminal()
        if terminal is None:
            return
        terminal.copy()

    def _apply_terminal_settings_from_config(self):
        """config の settings.terminal をターミナルへ適用する"""
        self.terminal_widget.apply_terminal_settings(
            self.config_manager.get_server_settings("terminal"))

    def _change_font_size(self, delta: int):
        """
        ターミナルのフォントサイズを変更して保存する

        Args:
            delta: 増減量（+1 / -1）
        """
        # config の生値ではなく、いま適用されている正規化済みの値を基準にする。
        # 生値は手編集で壊れていることがあり（"12" / null / true / 1000）、
        # そのまま加算すると TypeError で落ちるか、表示と無関係な値へ飛ぶ。
        current = self.terminal_widget.current_terminal_settings()["font_size"]
        new_size = max(self.FONT_SIZE_MIN, min(self.FONT_SIZE_MAX, current + delta))
        if new_size == current:
            self.status_bar.showMessage(
                f"フォントサイズは {current}pt です（{self.FONT_SIZE_MIN}〜{self.FONT_SIZE_MAX}pt）")
            return

        # settings 全体を置換する update_settings ではなく、浅いマージの
        # set_server_settings を使う（ui_layout など他のセクションを消さないため）
        saved = self.config_manager.set_server_settings("terminal", {"font_size": new_size})
        self._apply_terminal_settings_from_config()
        if saved:
            self.status_bar.showMessage(f"フォントサイズ: {new_size}pt")
        else:
            self.status_bar.showMessage(
                f"フォントサイズ: {new_size}pt（設定ファイルへ保存できませんでした）")

    def _on_font_size_wheel(self, delta: int):
        """Ctrl+ホイールでのフォントサイズ変更

        表示メニューの拡大/縮小と同じ経路を通す。QTextEdit の組込みズームは
        config を通らず上下限も効かないため、こちらへ寄せている。
        """
        self._change_font_size(delta)

    def _on_font_size_increase(self):
        """フォントサイズを1pt大きくする"""
        self._change_font_size(1)

    def _on_font_size_decrease(self):
        """フォントサイズを1pt小さくする"""
        self._change_font_size(-1)

    def _on_settings(self):
        """設定ダイアログを表示する

        config.json の読み込みに失敗していても開く。破損時はロード時に
        バックアップを取ったうえでデフォルト設定で動く仕様で、起動時の
        ダイアログも「新しい設定を保存すると config.json が再作成されます」と
        案内している。ここで塞ぐと復旧手段が無くなる。
        """
        dialog = SettingsDialog(self, config_manager=self.config_manager)
        if self._exec_dialog(dialog) == QDialog.DialogCode.Accepted:
            self._apply_terminal_settings_from_config()
            self.status_bar.showMessage("設定を保存しました")

    def _on_macro_settings(self):
        """マクロ設定メニューがクリックされたときの処理"""
        # 現在アクティブなタブを取得
        current_tab_name = self.terminal_widget.get_current_tab_name()
        
        if not current_tab_name or current_tab_name == "ホーム":
            QMessageBox.information(
                self,
                "マクロ設定",
                "マクロ設定を行うには、まず機器に接続してください。"
            )
            return
        
        # 現在の状態を取得
        keepalive_active = self.macro_manager.is_keepalive_active(current_tab_name)
        command_list_active = self.macro_manager.is_command_list_active(current_tab_name)
        
        # マクロダイアログを表示
        dialog = MacroDialog(
            self,
            device_name=current_tab_name,
            keepalive_active=keepalive_active,
            command_list_active=command_list_active,
            config_manager=self.config_manager,
            keepalive_interval=self.keepalive_intervals.get(current_tab_name, 60),
            connected=current_tab_name in self.connections
        )
        
        # シグナル接続
        self._bind_keepalive_buttons(dialog, current_tab_name)
        dialog.command_list_start_requested.connect(
            lambda commands, delay: self.macro_manager.start_command_list(
                current_tab_name, commands, delay
            )
        )
        dialog.command_list_stop_requested.connect(
            lambda: self.macro_manager.stop_command_list(current_tab_name)
        )
        
        self._exec_dialog(dialog)
    
    def _bind_keepalive_buttons(self, dialog, device_name: str):
        """マクロ設定ダイアログの開始・停止を繋ぎ、表示を実状態で更新する

        ダイアログへ渡す connected は開いた時点の値なので、開いている最中に
        相手機器が切れても「開始」は有効のまま残る。押しても
        _start_keepalive が断るのに、ダイアログが自分で
        _update_keepalive_ui(True) まで進めていたため、「状態: 動作中」の
        表示だけが進んでいた。表示は要求ではなく、macro_manager が実際に
        タイマーを持っているかで進める。

        Args:
            dialog: 繋ぐマクロ設定ダイアログ
            device_name: 機器名
        """
        def start(interval: int):
            self._start_keepalive(device_name, interval)
            dialog.show_keepalive_running(
                self.macro_manager.is_keepalive_active(device_name))

        def stop():
            self._stop_keepalive(device_name)
            dialog.show_keepalive_running(
                self.macro_manager.is_keepalive_active(device_name))

        dialog.keepalive_start_requested.connect(start)
        dialog.keepalive_stop_requested.connect(stop)

    def _start_keepalive(self, device_name: str, interval: int):
        """キープアライブを開始してUI更新

        入口は「ツール」・メニューバーのマクロ設定・タブのマクロ設定の
        3 つで、どれも開いている間に切れうる（切断してもタブは残るので、
        切断済みのタブ名でマクロ設定を開ける）。受け口ごとに確かめると
        1 つ抜けるので、必ず通るここで見る。切断時の後始末は
        macro_manager.cleanup_device を直接呼ぶため巻き込まない
        """
        if not self._session_is_live(device_name, "キープアライブを開始"):
            return
        # 間隔を保存
        self.keepalive_intervals[device_name] = interval

        self.macro_manager.start_keepalive(device_name, interval)
        self.terminal_widget.set_keepalive_status(device_name, True)
        self.status_bar.showMessage(f"{device_name}: キープアライブ開始（{interval}秒間隔）")
    
    def _stop_keepalive(self, device_name: str):
        """キープアライブを停止してUI更新

        開始と同じ 3 つの入口を通る。切れていれば、切断時の後始末
        （cleanup_device）で既に止まっている
        """
        if not self._session_is_live(device_name, "キープアライブを停止"):
            return
        self.macro_manager.stop_keepalive(device_name)
        self.terminal_widget.set_keepalive_status(device_name, False)
        self.status_bar.showMessage(f"{device_name}: キープアライブ停止")
    
    def _tools_state_for(self, device_name: str) -> dict:
        """接続先リストの「ツール」に出す状態（マクロの一覧は開くたびに設定から取る）

        端末は接続したときに渡されたマクロのリストを持ち続ける。プリセットを
        削除すると ConfigManager はリストごと差し替えるので、端末の一覧は古い
        ままになり、削除済みの項目が残って新しい項目が出ず、同じ名前で作り
        直すと古い説明のまま新しい定義が実行されていた。
        """
        state = self.terminal_widget.tools_state_for(device_name)
        if "macros" in state:
            state["macros"] = list(self.config_manager.get_global_macros())
        return state

    def _on_macro_execute_requested(self, device_name: str, macro_name: str):
        """
        右クリックメニューからマクロ実行が要求されたときの処理
        
        Args:
            device_name: 機器名
            macro_name: マクロ名
        """
        # 同じ名前が複数あると、名前で引く get_macro_by_name は先頭の 1 件を
        # 返すので、メニューで 2 件目を選んでも 1 件目のコマンドが機器へ
        # 送られる（実測）。どれを送るか決められないので、何も送らずに断る
        if count_macros_named(self.config_manager.get_global_macros(),
                              macro_name) > 1:
            QMessageBox.warning(
                self,
                "マクロ実行エラー",
                f"同じ名前のマクロ '{macro_name}' が複数あるため、"
                "どれを実行するか決められません。機器へは何も送っていません。\n"
                "設定ファイル (config.json) で名前を変えてから実行してください。"
            )
            return

        # マクロ情報を取得
        macro = self.config_manager.get_macro_by_name(macro_name)
        if not macro:
            QMessageBox.warning(
                self,
                "マクロ実行エラー",
                f"マクロ '{macro_name}' が見つかりません。"
            )
            return
        
        # コマンドリストを取得
        commands = macro.get("commands", [])
        if not commands:
            QMessageBox.warning(
                self,
                "マクロ実行エラー",
                f"マクロ '{macro_name}' にコマンドが設定されていません。"
            )
            return
        
        # マクロを実行
        self.macro_manager.start_command_list(device_name, commands, 1000)
        # 「ツール」を開いている間に切れていると、送り先が無く最初の行で
        # 止まる（macro_error は誰も聞いていない）。始まったときだけ実行中と出す
        if self.macro_manager.is_command_list_active(device_name):
            self.status_bar.showMessage(f"マクロ '{macro_name}' を実行中...")
        else:
            self.status_bar.showMessage(
                f"{device_name}: 接続が切れているためマクロを実行できません")
    
    def _on_macro_settings_from_context(self, device_name: str):
        """
        右クリックメニューからマクロ設定が要求されたときの処理
        
        Args:
            device_name: 機器名
        """
        # 現在の状態を取得
        keepalive_active = self.macro_manager.is_keepalive_active(device_name)
        command_list_active = self.macro_manager.is_command_list_active(device_name)
        
        # マクロダイアログを表示
        dialog = MacroDialog(
            self,
            device_name=device_name,
            keepalive_active=keepalive_active,
            command_list_active=command_list_active,
            config_manager=self.config_manager,
            keepalive_interval=self.keepalive_intervals.get(device_name, 60),
            connected=device_name in self.connections
        )
        
        # シグナル接続（UI更新も行う）
        self._bind_keepalive_buttons(dialog, device_name)
        dialog.command_list_start_requested.connect(
            lambda commands, delay: self.macro_manager.start_command_list(
                device_name, commands, delay
            )
        )
        dialog.command_list_stop_requested.connect(
            lambda: self.macro_manager.stop_command_list(device_name)
        )
        
        self._exec_dialog(dialog)
    
    def _session_is_live(self, device_name: str, what: str) -> bool:
        """「ツール」から来た要求を、いまも繋がっているときだけ通す

        メニューの項目の有効・無効は、メニューを作った時点の状態で決まる
        （DeviceTree._add_tools_menu）。開いている間に相手機器が切れても
        項目は有効なままなので、選ぶと切断済みの機器名で処理が走る。
        キープアライブなら新しいタイマーが立ち、そのあと同じ名前で繋ぎ
        直すと新しいセッションへ CR が飛ぶ。しかもその状態の「ツール」は
        接続なしとして灰色になるため、ツリーからは止められない。

        Args:
            device_name: 機器名
            what: できなかったことの名前（ステータスバーの文面に使う）

        Returns:
            bool: その機器の接続が残っていれば True
        """
        if device_name in self.connections:
            return True
        self.status_bar.showMessage(
            f"{device_name}: 接続が切れているため{what}できません")
        return False

    def _on_keepalive_start_requested(self, device_name: str):
        """
        右クリックメニューからキープアライブ開始が要求されたときの処理

        Args:
            device_name: 機器名
        """
        # 保存された間隔を使用（未設定の場合はデフォルト60秒）。
        # メニューを開いている間に切れていないかは _start_keepalive が見る
        interval = self.keepalive_intervals.get(device_name, 60)
        self._start_keepalive(device_name, interval)

    def _on_keepalive_stop_requested(self, device_name: str):
        """
        右クリックメニューからキープアライブ停止が要求されたときの処理

        Args:
            device_name: 機器名
        """
        # キープアライブを停止（切れていないかは _stop_keepalive が見る）
        self._stop_keepalive(device_name)
    
    @property
    def _tab_index(self):
        """キー -> 現在のタブ位置（並べ替え後も正しい値を返す）"""
        return {k: self.tool_tabs.indexOf(w) for k, w in self._tool_scrolls.items()}

    def _tool_order(self):
        """現在のタブ並び順をキーのリストで返す"""
        pairs = sorted(((self.tool_tabs.indexOf(w), k)
                        for k, w in self._tool_scrolls.items()
                        if self.tool_tabs.indexOf(w) >= 0))
        return [k for _idx, k in pairs]

    def _restore_tab_order(self):
        """保存済みのタブ並び順を適用する（未保存・不整合なら既定のまま）"""
        try:
            ui = self.config_manager.config.get("settings", {}).get("ui_layout", {})
            order = ui.get("tool_order")
            if not isinstance(order, list):
                return
            for target, key in enumerate(k for k in order if k in self._tool_scrolls):
                cur = self.tool_tabs.indexOf(self._tool_scrolls[key])
                if cur >= 0 and cur != target:
                    self.tool_tabs.tabBar().moveTab(cur, target)
        except Exception:
            pass  # 並び順の復元失敗は無視して既定順で続行

    def _select_tool_tab(self, key):
        """指定ツールのタブへ切替え、ツールエリアを表示状態にする。

        隠してあっただけなら幅は Qt が覚えているので触らない。
        触ると利用者が決めた幅を既定幅で潰してしまう。
        """
        if self.tool_tabs.isHidden():
            self.tool_tabs.setVisible(True)
        else:
            self._restore_tool_area_width()
        idx = self._tab_index.get(key)
        if idx is not None:
            self.tool_tabs.setCurrentIndex(idx)

    def _restore_layout(self):
        """保存済みのスプリッター幅・選択タブを復元（無ければ既定のまま）。"""
        try:
            ui = self.config_manager.config.get("settings", {}).get("ui_layout", {})
            sizes = ui.get("splitter_sizes")
            if isinstance(sizes, list) and len(sizes) == self.main_splitter.count():
                self.main_splitter.setSizes([int(s) for s in sizes])
            tab = ui.get("tool_tab")
            if isinstance(tab, int) and 0 <= tab < self.tool_tabs.count():
                self.tool_tabs.setCurrentIndex(tab)
        except Exception:
            pass  # レイアウト復元失敗は無視して既定で続行

    def _save_layout(self):
        """スプリッター幅・選択タブを設定に保存する。"""
        try:
            settings = self.config_manager.config.setdefault("settings", {})
            settings["ui_layout"] = {
                "splitter_sizes": list(self.main_splitter.sizes()),
                "tool_tab": self.tool_tabs.currentIndex(),
                "tool_order": self._tool_order(),
            }
            self.config_manager.save_config()
        except Exception:
            pass  # 保存失敗で終了処理を止めない

    def _tool_area_context_menu(self, pos):
        """タブバーの右クリックメニュー: そのタブの別ウィンドウ化 / エリアの非表示。"""
        menu = QMenu(self)
        index = self.tool_tabs.tabBar().tabAt(pos)
        key = self._tool_key_at(index)
        if key is not None:
            title = self.tool_tabs.tabText(index)
            if getattr(self, "_detached", {}).get(key):
                act_win = menu.addAction("「%s」をタブに戻す" % title)
                act_win.triggered.connect(lambda _=False, k=key: self._reattach_tool(k))
            else:
                act_win = menu.addAction("「%s」を別ウィンドウで開く" % title)
                act_win.triggered.connect(lambda _=False, k=key: self._detach_tool(k))
            menu.addSeparator()
        act = menu.addAction("ツールエリアを非表示")
        act.triggered.connect(self._toggle_tool_area)
        try:
            menu.exec(self.tool_tabs.tabBar().mapToGlobal(pos))
        finally:
            # ウィンドウを親にしたメニューは、閉じただけでは子として残り、
            # 右クリックのたびに QMenu 1 件と項目が積み上がる。項目は
            # menu.addAction で作っておりメニューが所有しているので、
            # メニューを捨てれば一緒に片付く。
            menu.deleteLater()

    def _tool_key_at(self, index):
        """タブ index に対応するツールキーを返す（範囲外は None）"""
        if index is None or index < 0:
            return None
        for key, idx in self._tab_index.items():
            if idx == index:
                return key
        return None

    def _detach_tool_by_index(self, index):
        """タブ index のツールを別ウィンドウへ切り離す（ドラッグから呼ばれる）"""
        key = self._tool_key_at(index)
        if key is None or getattr(self, "_detached", {}).get(key):
            return
        self._detach_tool(key)

    # ツールエリアを戻すときの幅。接続先リストと同じで、
    # 畳んだ状態から出しても 0 のままだと何も見えない
    TOOL_AREA_WIDTH = 300

    def _restore_tool_area_width(self):
        """幅 0 まで畳んだツールエリアを既定幅へ戻す（幅があれば何もしない）。"""
        sizes = self.main_splitter.sizes()
        if len(sizes) < 3 or sizes[2] >= 40:
            return
        spare = max(sizes[1] - self.TOOL_AREA_WIDTH, 100)
        self.main_splitter.setSizes(
            sizes[:1] + [spare, self.TOOL_AREA_WIDTH])

    def _toggle_tool_area(self):
        """ツールエリア全体の表示/非表示を切り替える。

        仕切りを右端まで引いて幅 0 にした状態は、見た目は消えているのに
        ウィジェットとしては表示中。幅を見ないとまず隠す側へ倒れ、
        2 回押しても幅 0 のまま戻らない。分割位置は次回起動へ持ち越されるので、
        そのままだとメニューから戻す手段がなくなる。接続先リストと同じく、
        幅が無いものは隠れていると見なす。

        ただし幅の復元は「表示中で幅 0」のときだけ。隠れている間は
        QSplitter.sizes() がそのウィジェットに 0 を返すので、区別せずに
        復元すると、Qt が覚えている幅（利用者が決めた幅）を隠す/戻すの
        たびに既定幅で上書きしてしまう。
        """
        sizes = self.main_splitter.sizes()
        was_hidden = self.tool_tabs.isHidden()
        show = was_hidden or (len(sizes) > 2 and sizes[2] < 40)
        self.tool_tabs.setVisible(show)
        if show and not was_hidden:
            self._restore_tool_area_width()
        if hasattr(self, "toggle_tool_area_action"):
            self.toggle_tool_area_action.setChecked(show)

    # 接続先リストを戻すときの幅。畳んだ状態から出すと 0 のままなので、
    # 何も見えず「戻らない」と受け取られる
    DEVICE_LIST_WIDTH = 250

    def _toggle_device_list(self):
        """接続先リストの表示/非表示を切り替える。

        仕切りを幅 0 まで引いた状態は、見た目は隠れているのに
        ウィジェットとしては表示中。分割位置は次回起動へ持ち越されるので、
        そのまま終了すると「表示メニューを押しても何も起きない」
        （実際には一度隠してから出し直している）ように見える。
        幅が無いものは隠れていると見なす。

        表示中の窓では、隠れている間の sizes() がこのリストに 0 を返す。
        そのまま判断すると、隠していただけのリストも既定幅で戻し、Qt が
        覚えている幅（利用者が決めた幅）を上書きする。出した直後に
        並べ直させ、覚えている幅を見てから決める。

        ただし隠している間に端末とツールエリアの仕切りが引かれていたら、
        Qt が覚えていたリストの幅は 0 になっている。並べ直させるとリストの
        最小幅を端末とツールエリアから比例で取り、利用者がいま決めた
        ツールエリアの幅を削るので、並べ直させずに既定幅を端末から取る。
        ツールエリアも隠れているときは並べ直させる（sizes() がツールエリアに
        返す 0 を渡すと、ツールエリアが幅 0 のまま戻る）。
        """
        sizes = self.main_splitter.sizes()
        hidden = self.device_tree.isHidden() or (sizes and sizes[0] < 40)
        moved = self._list_moved_while_hidden
        self._list_moved_while_hidden = False
        self.device_tree.setVisible(hidden)
        if hidden and not (moved and not self.tool_tabs.isHidden()):
            self.main_splitter.refresh()
            sizes = self.main_splitter.sizes()
        if hidden and sizes and sizes[0] < 40:
            spare = max(sizes[1] - self.DEVICE_LIST_WIDTH, 100)
            self.main_splitter.setSizes(
                [self.DEVICE_LIST_WIDTH, spare] + sizes[2:])
        if hasattr(self, "toggle_device_list_action"):
            self.toggle_device_list_action.setChecked(hidden)

    def _note_splitter_moved(self, _pos, _index):
        """接続先リストを隠している間に仕切りが引かれたことを控える。"""
        if self.device_tree.isHidden():
            self._list_moved_while_hidden = True

    def _toggle_sftp_panel(self):
        """SFTPクライアントパネルの表示/非表示を切り替え"""
        self._select_tool_tab("sftp")
    
    def _on_sftp_dock_visibility_changed(self, visible: bool):
        """
        SFTPクライアントドックの表示状態が変更されたときの処理
        
        Args:
            visible: 表示状態
        """
        self.sftp_panel_action.setChecked(visible)
    
    def _toggle_sftp_server_panel(self):
        """SFTPサーバーパネルの表示/非表示を切り替え"""
        self._select_tool_tab("sftp_server")
    
    def _on_sftp_server_dock_visibility_changed(self, visible: bool):
        """
        SFTPサーバードックの表示状態が変更されたときの処理
        
        Args:
            visible: 表示状態
        """
        self.sftp_server_panel_action.setChecked(visible)
    
    def _toggle_tftp_server_panel(self):
        """TFTPサーバーパネルの表示/非表示を切り替え"""
        self._select_tool_tab("tftp_server")
    
    def _on_tftp_server_dock_visibility_changed(self, visible: bool):
        """TFTPサーバードックの表示状態が変更されたときの処理"""
        self.tftp_server_panel_action.setChecked(visible)
    
    def _toggle_ftp_server_panel(self):
        """FTPサーバーパネルの表示/非表示を切り替え"""
        self._select_tool_tab("ftp_server")
    
    def _on_ftp_server_dock_visibility_changed(self, visible: bool):
        """FTPサーバードックの表示状態が変更されたときの処理"""
        self.ftp_server_panel_action.setChecked(visible)

    def _file_servers(self):
        """内蔵ファイルサーバーの (表示名, パネル, マネージャ) の組"""
        return (("FTP", self.ftp_server_panel, self.ftp_server_panel.ftp_server),
                ("SFTP", self.sftp_server_panel, self.sftp_server_panel.sftp_server),
                ("TFTP", self.tftp_server_panel, self.tftp_server_panel.tftp_server))

    def _warn_shared_server_root(self):
        """起動したサーバーのルートが、動いている別のサーバーと同じか入れ子なら警告する。

        書き込み中の保存先の予約は FTP / SFTP / TFTP がそれぞれ別に持つので、
        プロトコルをまたいだ同じ名前への同時アップロードは断れず、どれも成功と
        報告されたまま中身が混ざる（実測）。共通の予約にするのは大きいので、
        起動は断らずに、起動したパネルのログへ知らせるだけにする。
        比べるのはルートの文字列だけ（abspath → normcase）。realpath は
        ルートを開いて最終パスを問い合わせるので、動いている別サーバーの
        ルートが応答しない共有だと GUI スレッドが固まり、切れた共有では
        OSError（WinError 64 など）がスロットの外へ出て「予期しないエラー」に
        なっていた（実測）。警告だけなので、ディスクに問い合わせないと
        分からない同じフォルダの別の綴り（ジャンクション・シンボリックリンク・
        8.3 短縮名・ネットワークドライブの文字と UNC パス・subst のドライブ）
        までは追わない
        """
        def key(panel):
            # abspath は文字列とカレントディレクトリだけで決め、ディスクに触れない
            return os.path.normcase(os.path.abspath(panel.root_dir_edit.text().strip()))
        servers = self._file_servers()
        started = [s for s in servers if s[2] is self.sender()]
        if not started:
            return
        _label, panel, server = started[0]
        mine = key(panel)
        for label, other_panel, other in servers:
            if other is server or not other.is_running:
                continue
            theirs = key(other_panel)
            try:
                common = os.path.commonpath([mine, theirs])
            except ValueError:
                continue    # ドライブが違う
            if common in (mine, theirs):
                panel._add_log(
                    "注意: ルートが %s サーバーのルート（%s）と同じか入れ子です。"
                    "両方から同じファイルへ同時に書き込むと、断られずに中身が"
                    "混ざることがあります" % (label, other_panel.root_dir_edit.text().strip()))

    def _toggle_syslog_panel(self):
        """Syslog タブを別ウィンドウにデタッチ/タブに戻す（単一インスタンスを付け替え）。"""
        if getattr(self, "_detached", {}).get("syslog"):
            self._reattach_tool("syslog")
        else:
            self._detach_tool("syslog")

    def _toggle_snmp_panel(self):
        """SNMP タブを別ウィンドウにデタッチ/タブに戻す（単一インスタンスを付け替え）。"""
        if getattr(self, "_detached", {}).get("snmp"):
            self._reattach_tool("snmp")
        else:
            self._detach_tool("snmp")

    def _detach_tool(self, key):
        """タブ内のパネルを外し独立ウィンドウへ移す（同一インスタンスを reparent）。
        タブ側はプレースホルダ表示。ウィンドウを閉じるとタブに戻る。"""
        idx = self._tab_index[key]
        scroll = self.tool_tabs.widget(idx)
        panel = scroll.takeWidget()          # スクロールからパネルを外す（削除しない）
        title = self.tool_tabs.tabText(idx)
        win = DetachedToolWindow(key, self._reattach_tool)
        win.setWindowTitle(title)
        win.resize(800, 600)
        lay = QVBoxLayout(win)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(panel)
        self._detached = getattr(self, "_detached", {})
        self._detached[key] = win
        ph = QLabel("別ウィンドウで表示中")
        ph.setAlignment(Qt.AlignmentFlag.AlignCenter)
        scroll.setWidget(ph)
        self._set_tool_action_checked(key, True)
        win.show()

    def _reattach_tool(self, key):
        """デタッチしたパネルをタブへ戻す。"""
        win = getattr(self, "_detached", {}).get(key)
        if not win:
            return
        # 先に辞書から外す。closeEvent 経由の再入（close -> closeEvent -> ここ）を防ぐ
        self._detached.pop(key, None)
        idx = self._tab_index[key]
        scroll = self.tool_tabs.widget(idx)
        item = win.layout().itemAt(0)
        panel = item.widget() if item is not None else None
        if panel is not None:
            # ウィンドウ破棄に巻き込まれてパネルまで解放されないよう、親を外してから移す
            win.layout().removeWidget(panel)
            panel.setParent(None)
            scroll.setWidget(panel)          # プレースホルダは setWidget が破棄する
        self._set_tool_action_checked(key, False)
        # 差し替えた closeEvent を戻してから閉じる（再入防止）。破棄は Qt に任せる
        try:
            del win.closeEvent
        except Exception:
            pass
        win.hide()
        win.deleteLater()

    def _set_tool_action_checked(self, key, checked):
        """デタッチ状態をメニューのチェックに同期（該当アクションがある場合のみ）。"""
        act = getattr(self, {"syslog": "syslog_panel_action",
                             "snmp": "snmp_panel_action"}.get(key, ""), None)
        if act is not None and act.isCheckable():
            act.setChecked(checked)

    def _on_version_info(self):
        """バージョン情報ダイアログを表示"""
        try:
            from __version__ import __version__, APP_NAME, GITHUB_REPO
            version = __version__
            app_name = APP_NAME
            repo = GITHUB_REPO
        except ImportError:
            version = "不明"
            app_name = "NetBelt"
            repo = "gomanizm/NetBelt"
        
        # 決め打ちの色は暗い配色で沈む。地に追従させる。
        dim_colour = theme.dim(theme.surface(self)).name()
        # 起動の仕方で読む config.json が変わるので、どれかを確かめられる
        # ようにする。RichText なので & や < を含むパスは逃がし、連続した
        # 空白が 1 つに縮まないよう pre-wrap で包む（&nbsp; と違い、コピー
        # しても本物の空白のまま）。他アプリのファイルなら使っていないと添える
        from html import escape
        config_file = ('<span style="white-space: pre-wrap;">'
                       f'{escape(self.config_manager.config_file_path())}</span>')
        if foreign_config_refusal(self.config_manager):
            config_file += escape(FOREIGN_CONFIG_PATH_NOTE)
        info_text = f"""<h2>{app_name}</h2>
<p><b>バージョン:</b> {version}</p>
<p><b>リポジトリ:</b> <a href="https://github.com/{repo}">github.com/{repo}</a></p>
<p><b>設定ファイル:</b> {config_file}</p>
<br>
<p style="font-size: 10pt; color: {dim_colour};">
Copyright (C) 2026 NetBelt Contributors<br>
<br>
This program comes with ABSOLUTELY NO WARRANTY.<br>
This is free software, and you are welcome to redistribute it
under the terms of the GNU General Public License version 3 or later.<br>
See <a href="https://www.gnu.org/licenses/gpl-3.0.html">https://www.gnu.org/licenses/gpl-3.0.html</a>
for details.
</p>
"""
        
        msg = QMessageBox(self)
        msg.setWindowTitle("バージョン情報")
        msg.setTextFormat(Qt.TextFormat.RichText)
        msg.setText(info_text)
        msg.setIcon(QMessageBox.Icon.Information)
        msg.setStandardButtons(QMessageBox.StandardButton.Ok)
        # 開くたびに作る親付きのダイアログなので、ほかの窓と同じく
        # 閉じたあとの破棄を予約する（QMessageBox も QDialog）
        self._exec_dialog(msg)
    
    def _on_check_for_updates(self):
        """手動で更新をチェック"""
        self.status_bar.showMessage("更新を確認中...")
        
        # 非同期でチェック
        import threading
        def check_thread():
            try:
                github_token = self.config_manager.get_github_token()
                version_mgr = VersionManager(github_token=github_token)
                update_info = version_mgr.check_for_updates()
                
                if update_info and update_info.get('error'):
                    # 確認そのものが失敗したときに「最新です」と言わない。
                    # 更新経路が壊れていても利用者が気づけなくなるため。
                    self.update_check_error.emit(update_info['error'])
                elif update_info and update_info.get('available'):
                    # メインスレッドでダイアログを表示
                    self.update_available.emit(update_info)
                else:
                    # 最新版を使用中
                    self.no_update_available.emit()
            except Exception as e:
                print(f"[Update] 更新チェックエラー: {e}")
                self.update_check_error.emit(str(e))
        
        threading.Thread(target=check_thread, daemon=True).start()
    
    def _closing_now(self) -> bool:
        """終了処理に入っているか（更新チェックの知らせを出さない合図）

        終了処理の途中で呼ばれたモーダルは、答えるまで終了を止める。その
        時点でサーバも接続も止まっているので、開いても何もできない。
        """
        return getattr(self, "_shutting_down", False)

    # 終了処理に入ったことを伝えるパネル。ここに挙げた受け手は、印が
    # 立っている間 QMessageBox を開かない（表示とログへの記録は残す）
    _PANELS_TOLD_WHEN_CLOSING = (
        "sftp_panel",
        "snmp_panel",
        "tftp_server_panel",
        "ftp_server_panel",
        "sftp_server_panel",
        "syslog_panel",
    )

    def _tell_panels_closing(self) -> None:
        """各パネルへ「閉じている」印を渡す

        終了処理は記録を救うために配送待ちのシグナルをその場で配るので
        （_drain_output_before_log_finish）、転送・ワーカー・受信の各
        スレッドが出したエラーの知らせもここで届く。受け手がモーダルを
        開くと、答えるまで終了が止まる。そのとき接続もサーバも停止済みで、
        開いても何もできない。配送そのものは変えず、受け手の側で開かない。
        """
        for name in self._PANELS_TOLD_WHEN_CLOSING:
            panel = getattr(self, name, None)
            if panel is not None:
                panel._closing = True

    def _show_no_update_message(self):
        """最新版使用中メッセージを表示"""
        if self._closing_now():
            return
        try:
            from __version__ import __version__
            version = __version__
        except ImportError:
            version = "不明"
        
        QMessageBox.information(
            self,
            "更新確認",
            f"現在のバージョン（v{version}）は最新です。"
        )
        self.status_bar.showMessage("最新バージョンを使用中")
    
    def _show_update_check_error(self, error: str):
        """更新チェックエラーを表示"""
        if self._closing_now():
            return
        QMessageBox.warning(
            self,
            "更新確認エラー",
            f"更新の確認に失敗しました。\n\n{error}"
        )
        self.status_bar.showMessage(f"更新確認エラー: {error}")
    
    def _on_port_checker(self):
        """ポートチェッカーを起動"""
        from .port_checker_gui import PortCheckerGUI
        
        # 既に起動済みかチェック
        if hasattr(self, 'port_checker_window') and self.port_checker_window.isVisible():
            # 既に表示されている場合は前面に表示
            self.port_checker_window.raise_()
            self.port_checker_window.activateWindow()
            return
        
        # 新しいウィンドウを作成
        self.port_checker_window = PortCheckerGUI()
        self.port_checker_window.show()
        self.status_bar.showMessage("ポートチェッカーを起動しました")
    
    def _on_sftp_error(self, device_name: str, error_message: str, conn=None):
        """
        SFTP操作時のエラー処理

        同名で繋ぎ直した直後は、置き換えられた旧セッションの open_sftp が
        遅れて失敗することがある。その通知でステータスバーを書き換えると、
        成功した新接続の表示を旧接続のエラーで消してしまう。ログには残し、
        ステータスバーは触らない。

        Args:
            device_name: デバイス名
            error_message: エラーメッセージ
            conn: このセッションを張った接続オブジェクト（省略時は現在扱い）
        """
        print(f"SFTP Error [{device_name}]: {error_message}")
        if not self._is_current_connection(device_name, conn):
            return
        # ログには全文を残し、ステータスバーにはパネルと同じく切って出す
        # （長い文が出ている間は再描画のたびに時間が掛かる）
        self.status_bar.showMessage(
            f"SFTP エラー ({device_name}): "
            f"{SFTPPanel.clip_for_display(error_message)}")
    
    def _check_for_updates_on_startup(self):
        """起動時の更新チェック

        未適用の更新の提示と古い更新ファイルの掃除は、設定に関係なく行う。
        設定で切れるのは GitHub への問い合わせだけ。掃除までまとめて
        飛ばしていたときは、起動時の確認を切った利用者の更新フォルダに
        ZIP や中断した .part が積もり続けていた。
        """
        check_on_startup = self.config_manager.get_check_on_startup()

        # 未適用の更新をチェック。
        # 更新チェックの失敗で起動そのものを止めない。ここを素通しに
        # していたときは、走査中に ZIP が消えただけで MainWindow() が
        # 例外で終わり、window.show() にも app.exec() にも到達しなかった。
        # 下の非同期チェックが try で包んであるのと扱いを揃える。
        try:
            self._check_pending_updates()
        except Exception as e:
            print(f"[Update] 未適用の更新の確認に失敗しました: {e}")

        # 新しい更新をチェック（非同期）
        import threading
        def check_thread():
            try:
                # 設定で無効化されている場合は問い合わせず、掃除だけ行う。
                # 掃除にトークンは要らないので読まない（別の PC で保存された
                # トークンだと、問い合わせないのに復号の失敗がログに残る）
                if not check_on_startup:
                    VersionManager().cleanup_old_updates(24)
                    return

                # GitHubトークンを取得
                github_token = self.config_manager.get_github_token()
                version_mgr = VersionManager(github_token=github_token)
                
                # 古い更新ファイルをクリーンアップ
                version_mgr.cleanup_old_updates(24)

                update_info = version_mgr.check_for_updates()
                
                if update_info and update_info.get('error'):
                    # 起動時は記録に留める（毎回ダイアログを出すと煩わしい）
                    print(f"[Update] {update_info['error']}")
                elif update_info and update_info.get('available'):
                    # スキップされたバージョンかチェック
                    skipped_version = self.config_manager.get_skipped_version()
                    if skipped_version == update_info.get('version'):
                        print(f"[Update] バージョン {update_info.get('version')} はスキップ済み")
                        return
                    
                    # メインスレッドでダイアログを表示（シグナル経由）
                    self.update_available.emit(update_info)
            except Exception as e:
                print(f"[Update] 更新チェックエラー: {e}")
        
        threading.Thread(target=check_thread, daemon=True).start()
    
    def _check_pending_updates(self):
        """未適用の更新ファイルをチェック"""
        from core.version_manager import running_from_source
        # ソース実行では配布物を当てられないので、勧めもしない。
        # 当てるとリポジトリ直下がビルド済みの exe 一式で上書きされ、
        # ソースは変わらないので次の起動でもまた勧めることになる。
        if running_from_source():
            return

        version_mgr = VersionManager()
        pending_files = version_mgr.get_pending_update_files()

        # 候補を全部見てから、いちばん新しい版を1つだけ勧める。版ごとに
        # 名前が分かれたので、24時間以内に2回落とすと未適用の ZIP が並ぶ。
        # os.listdir 順（＝辞書順）の先頭で決めていたときは、並んだ中の
        # 古い方を勧めていた。
        best = None  # (版, ZIPのパス, 経過時間)
        for zip_path in pending_files:
            # 候補1件ぶんをまとめて包む。走査の途中で ZIP が消えるのは
            # 正常な競合で（NetBelt を二重に起動している、別インストールの
            # 掃除が走った、など）、存在確認をすり抜けた直後の getmtime が
            # FileNotFoundError を投げていた。この例外は __init__ から
            # main() まで抜け、app.exec() に到達せず起動そのものが止まる。
            # 消えた候補は黙って飛ばし、残りの走査を続ける。
            try:
                if not os.path.exists(zip_path):
                    continue

                # ダウンロード時の検証を通ったファイルだけを候補にする。
                # 中断などで残った未検証のZIPを、検証なしで適用させない。
                if not version_mgr.is_verified_update(zip_path):
                    print(f"[Main] 検証されていない更新ファイルのため無視します: {zip_path}")
                    continue

                # 落としてからどれだけ経ったかを見る
                file_age_hours = (datetime.now().timestamp() - os.path.getmtime(zip_path)) / 3600

                if file_age_hours > 24:
                    # 24時間以上前のファイルは削除済み（cleanup_old_updatesで）
                    continue

                # いま動いているものより新しいときだけ勧める。版を見ないと、
                # 手で入れ直したあとに残った古い ZIP でダウングレードさせてしまう。
                pending_version = version_mgr.pending_version(zip_path)
                if not pending_version:
                    print("[Main] 版が分からない更新ファイルのため無視します: "
                          f"{zip_path}")
                    continue
                if VersionManager.compare_versions(
                        pending_version, version_mgr.CURRENT_VERSION) <= 0:
                    print("[Main] 現在のバージョン以下のため無視します: "
                          f"{pending_version}")
                    continue
            except OSError as e:
                print(f"[Main] 更新ファイルを確認できないため無視します: {zip_path} ({e})")
                continue

            if best is None or VersionManager.compare_versions(
                    pending_version, best[0]) > 0:
                best = (pending_version, zip_path, file_age_hours)

        if best is None:
            return
        pending_version, zip_path, file_age_hours = best

        # 適用確認ダイアログ。控えの版（リリースのタグ由来）をタグとして
        # 描かないよう、本文は平文にする
        reply = _plain_text(
            QMessageBox.question,
            self,
            "未適用の更新",
            f"前回ダウンロードした更新 v{pending_version}"
            f"（{file_age_hours:.0f}時間前）がまだ適用されていません。\n"
            f"現在のバージョンは v{version_mgr.CURRENT_VERSION} です。\n\n"
            "今すぐ更新を適用しますか？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )

        if reply == QMessageBox.StandardButton.Yes:
            self._apply_pending_update(zip_path, pending_version)
    
    def _apply_pending_update(self, zip_path: str, expected_version: str = None):
        """未適用の更新を適用

        Args:
            zip_path: 適用する更新ファイル
            expected_version: 確認ダイアログで見せた版（省略時は版を確かめない）
        """
        # updater.batのパスを取得
        import sys

        from core.version_manager import (
            running_from_source, SOURCE_RUN_MESSAGE)
        # ソース実行では当てない（_check_pending_updates と同じ理由）
        if running_from_source():
            QMessageBox.information(self, "更新", SOURCE_RUN_MESSAGE)
            return

        # 候補を選んだのは確認ダイアログを出す前。閉じるまでの間に ZIP が
        # 消えたり差し替えられたりしうるので、更新ダイアログからの適用と
        # 同じ確認をここでもう一度通す。
        # 確認のあとも updater.bat が開き直すまでには間があるので、確かめた
        # 写しを作り、updater.bat にはそのパスを渡す（stage_for_apply の
        # 説明を参照）
        version_mgr = VersionManager()
        staged_path, problem = version_mgr.stage_for_apply(
            zip_path, expected_version)
        if problem:
            QMessageBox.warning(self, "エラー", problem)
            return

        if getattr(sys, 'frozen', False):
            app_dir = os.path.dirname(sys.executable)
            app_path = sys.executable
        else:
            # __file__ = <アプリのルート>\src\ui\main_window.py
            # 2回上がって src/ に、さらに1回上がってアプリのルートに
            app_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            app_path = sys.executable
        
        updater_path = os.path.join(app_dir, "updater.bat")
        
        # デバッグ情報
        print(f"[MainWindow] app_dir: {app_dir}")
        print(f"[MainWindow] updater_path: {updater_path}")
        print(f"[MainWindow] updater.bat exists: {os.path.exists(updater_path)}")
        
        try:
            # 起動できなければ、写しを片付けてから例外が戻ってくる
            # （更新ダイアログと同じ VersionManager.launch_updater を通す）
            version_mgr.launch_updater(updater_path, staged_path, app_path)

            # アプリケーションを終了する。ここは MainWindow.__init__
            # （起動時の未適用更新）から呼ばれることがあり、その時点では
            # app.exec() がまだ始まっていない。イベントループが回って
            # いないときの quit() は何もしないので、直接呼ぶと updater
            # だけ起動してアプリは表示され続ける（updater.bat は 3 秒後に
            # ロック中の NetBelt.exe へ上書きを試みる）。singleShot(0) で
            # 予約すれば、exec() に入った直後に処理される
            # 終わらせる前にこのウィンドウを閉じ、記録中のログを書き切って
            # 閉じる後始末（closeEvent）を通す（quit_for_update）
            from .dialogs.update_dialog import quit_for_update
            QTimer.singleShot(0, lambda: quit_for_update(self))
        except Exception as e:
            QMessageBox.critical(
                self,
                "エラー",
                f"更新の適用に失敗しました。\n\n{str(e)}"
            )
    
    def _show_update_dialog(self, update_info: dict):
        """更新ダイアログを表示（メインスレッドで実行）"""
        if self._closing_now():
            # 終了処理の途中で配送された知らせ。ここで開くと、答えるまで
            # 閉じられないうえ、「今すぐ更新」でダウンロードまで始まる
            return
        from .dialogs.update_dialog import UpdateDialog

        dialog = UpdateDialog(self, update_info)
        result = self._exec_dialog(dialog)
        
        # 最終チェック時刻を更新
        self.config_manager.set_last_check_time(datetime.now().isoformat())
        
        if result == UpdateDialog.SKIP_VERSION:
            # このバージョンをスキップ
            self.config_manager.set_skipped_version(update_info.get('version'))
            self.status_bar.showMessage(f"バージョン {update_info.get('version')} をスキップしました")
    
    def _drain_output_before_log_finish(self) -> None:
        """記録を閉じる前に、配送待ちの受信通知を捌く

        受信スレッドのシグナルは GUI スレッドのイベントキューへ積まれる。
        emit 済みでもまだ配送されていない分は queue_output に届いておらず、
        finish_log_recordings では救えない（実測: 受信スレッドから 200 行
        emit してイベントループを回さずに閉じると、200 行とも記録に無い）。
        終了処理はサーバの停止や MIB 読み込みの待機を通るので、時間が
        かかるほどここに溜まる（実測: 0.5 秒かかる状況で 216 行が欠けた）。
        接続を切って受信スレッドを止めたあとに一度だけ捌き、記録へ回す。

        記録が開いていないときは何もしない。終了処理の途中で配送を始める
        のは、記録を救うためだけの寄り道なので広げない。利用者の操作は
        受け付けない（ExcludeUserInputEvents）。
        """
        if not self.terminal_widget.has_open_log_recordings():
            return
        from PyQt6.QtCore import QEventLoop
        from PyQt6.QtWidgets import QApplication
        QApplication.processEvents(
            QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

    def closeEvent(self, event):
        """
        アプリケーション終了時の処理
        
        Args:
            event: 終了イベント
        """
        # 以降は終了処理。記録中の受信を取りこぼさないために、この先で
        # 配送待ちのシグナルをその場で配る（_drain_output_before_log_finish と
        # TerminalWidget._deliver_queued_output）。配られるのは受信だけでは
        # なく、未配送のキュー接続すべてなので、別スレッドの更新チェックが
        # 出した知らせもここで届く。受け手がモーダルを開くと、答えるまで
        # 終了が止まる（実測: 記録中に閉じると更新ダイアログが開いた）。
        # 更新チェック以外にも、SFTP 転送・SNMP・各サーバのエラーが同じ窓で
        # モーダルを開くので、各パネルにも同じ印を渡す
        self._shutting_down = True
        self._tell_panels_closing()
        # 機器一覧の定期確認（1 秒ごとのシリアルポート走査）を止める。
        # 閉じたあとも鳴り続け、終了処理の途中で機器一覧を組み直す
        self.device_tree.stop_serial_monitor()
        # レイアウト（スプリッター幅・選択タブ）を保存
        self._save_layout()
        # Syslogレシーバーを停止
        if hasattr(self, 'syslog_receiver') and self.syslog_receiver.is_running:
            _print_quietly("[Main] Stopping Syslog receiver...")
            self.syslog_receiver.stop()
        
        # SFTPサーバーを停止。is_running では判定しない。あのフラグを
        # 立てるのは待受ワーカーの先頭で、start() はスレッドを起こした
        # 直後に戻るため、その隙に閉じると空振りして待受が生き残る。
        # stop() 自身も同じ理由でスレッドの生死で判定している。
        # TFTP/FTP は start() の中で is_running を立ててから戻るのでこの隙は無い。
        if hasattr(self, 'sftp_server_panel'):
            sftp_thread = self.sftp_server_panel.sftp_server.server_thread
            if sftp_thread is not None and sftp_thread.is_alive():
                _print_quietly("[Main] Stopping SFTP server...")
                self.sftp_server_panel.sftp_server.stop()
        
        # TFTPサーバーを停止
        if hasattr(self, 'tftp_server_panel') and self.tftp_server_panel.tftp_server.is_running:
            _print_quietly("[Main] Stopping TFTP server...")
            self.tftp_server_panel.tftp_server.stop()
        
        # FTPサーバーを停止
        if hasattr(self, 'ftp_server_panel') and self.ftp_server_panel.ftp_server.is_running:
            _print_quietly("[Main] Stopping FTP server...")
            self.ftp_server_panel.ftp_server.stop()
        
        # SNMP Trap 受信とワーカースレッドを停止。受信スレッドを
        # アプリより長生きさせない。中継を connect(signal.emit) で
        # 書いていたころは、管理側が消えたあとに残った配送が解放済みの
        # 領域へ届いてプロセスが落ちていた（中継は 47ecbde で直した）。
        if hasattr(self, 'snmp_panel') and hasattr(self.snmp_panel, 'snmp_manager'):
            try:
                _print_quietly("[Main] Stopping SNMP threads...")
                self.snmp_panel.snmp_manager.cancel_operation()
                self.snmp_panel.snmp_manager.stop_trap_receiver()
            except Exception as e:
                _print_quietly(f"[Main] SNMP 停止エラー: {e}")
        # バックグラウンドの MIB 読み込み（QThread）も待つ。起動直後に
        # 閉じると読み込み中のことがあり、待たないと MIB キャッシュの
        # 書き出しがプロセス終了で切られる（落ちはしない。詳細は
        # SNMPPanel.wait_for_background_work）
        if hasattr(self, 'snmp_panel'):
            try:
                self.snmp_panel.wait_for_background_work()
            except Exception as e:
                _print_quietly(f"[Main] MIB 読み込みの待機エラー: {e}")

        # すべてのマクロをクリーンアップ
        for device_name in list(self.connections.keys()):
            self.macro_manager.cleanup_device(device_name)
        
        # すべての接続を切断（SSH/シリアル）。記録を閉じるより先に切るのは、
        # 受信スレッドを止めてからでないと記録し切れないため（下の
        # _drain_output_before_log_finish）。conn.disconnect() ではなく
        # _dispose_connection() を使う。disconnect() は disconnected を出し、
        # その先の _on_connection_closed が切断バナーを端末へ書くので、
        # まだ開いている記録へ終了時の案内が混ざる。
        # SFTP より先に閉じる（_drop_sftp_manager 参照）。その前に進行中の
        # 転送を待つ（_let_sftp_finish 参照）。全台で同じ期限を使い、待ちを
        # 台数ぶん積み重ねない（どの機器の転送も同じ時刻から上限まで待てる）
        deadline = time.monotonic() + SFTPManager._DISCONNECT_WAIT_SECONDS
        for device_name in list(self.sftp_managers.keys()):
            self._let_sftp_finish(device_name, deadline)
        closed = list(self.connections.values())
        for device_name in list(self.connections.keys()):
            self._dispose_connection(device_name)

        self.connections.clear()

        # すべてのSFTP接続を切断。知らせを外すのは、配送待ちを配り切った後
        closed.extend(self.sftp_managers.values())
        for device_name, sftp_mgr in list(self.sftp_managers.items()):
            try:
                sftp_mgr.disconnect()
            except Exception:
                pass
        self.sftp_managers.clear()

        # 配られていない Trap は一覧へ入れずに捨て、件数だけをログへ書く。
        # 配り切るのは待たない。下の記録の書き切り（_drain_output_before_log_finish
        # と finish_log_recordings）は配送待ちをその場で配るので、その前に
        # 数え終える。後に置くと、記録中は閉じかけの窓の一覧へ全部配ってから
        # 数えるので 0 件になる（SNMPManager.discard_undelivered_traps）
        if hasattr(self, 'snmp_panel') and hasattr(self.snmp_panel, 'snmp_manager'):
            try:
                self.snmp_panel.snmp_manager.discard_undelivered_traps()
            except Exception as e:
                _print_quietly(f"[Main] SNMP の後始末エラー: {e}")

        # 受信済みでまだ描いていない出力を記録し切ってから、記録を止めて
        # ファイルを閉じる。記録へ書くのは描くときなので、ここで済ませないと
        # 画面が流れている最中に閉じた分が記録から欠ける
        self._drain_output_before_log_finish()
        self.terminal_widget.finish_log_recordings()
        # 配り切ったので、以後の知らせはこの窓へ届かないようにする。閉じる
        # 前に辞書から外した接続・SFTP マネージャ（タブを閉じた・置き換えた）
        # も、deleteLater はイベントループへ戻るまで処理されないので残り、
        # 遅れた知らせを出しうる。控えておいたそれらも外す。窓の子を名前で
        # 一律に拾うと、SNMP・Syslog の管理役まで外し、終了処理の最中に
        # 届いたエラーがパネルの記録に残らなくなる
        seen = set()
        for obj in closed + list(self._notice_sources):
            if id(obj) not in seen:
                seen.add(id(obj))
                self._detach_notifications(obj)
        
        # 別ウィンドウにしたツールを閉じる。開いたままだと可視のトップ
        # レベルが残り、quitOnLastWindowClosed が既定 True のためイベント
        # ループが終わらず、NetBelt.exe がプロセスとして居座る。サーバ類は
        # 上で停止済みなので、残るのは何も動かない抜け殻の窓になる。
        for win in list(getattr(self, "_detached", {}).values()):
            # 「タブへ戻す」処理を予約させない。終了処理の最中に
            # singleShot で reparent が走ると、破棄と競合する
            win._closing = True
            win.close()
        self._detached = {}
        # ツール→ポートチェッカーは親を持たないトップレベルなので、
        # 同じ理由でここで閉じないと終了できない
        pc = getattr(self, "port_checker_window", None)
        if pc is not None:
            try:
                pc.close()
            except RuntimeError:
                pass  # 既に破棄済み

        # イベントを受け入れて終了
        event.accept()