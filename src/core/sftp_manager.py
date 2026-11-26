"""SFTP接続管理"""
import os
import posixpath
import threading
import time
import uuid
from typing import List, Dict, Optional, Callable
from PyQt6.QtCore import QObject, pyqtSignal
import paramiko
from paramiko.sftp import (CMD_CLOSE, CMD_HANDLE, CMD_NAME, CMD_OPEN,
                           CMD_OPENDIR, CMD_READDIR, SFTP_FLAG_CREATE,
                           SFTP_FLAG_EXCL, SFTP_FLAG_WRITE)


class _DroppedConnection(IOError):
    """接続が切れた失敗を、案内文で包み直したあとも見分けるための印

    upload_file は改名の失敗を「どう確かめるか」を添えた IOError に包んで
    上へ送るので、包んだ時点で元の例外の型が消える。_fail が接続を畳む
    判断をできるよう、原因が切断・壊れた応答だったものだけこの型にする。
    """


# paramiko がトランスポートの死んだ読み取り・壊れた応答で上げる例外。
# OSError の仲間ではないので、IOError だけ見ていると取りこぼす
_DROPPED_CONNECTION_ERRORS = (EOFError, paramiko.SSHException,
                              paramiko.SFTPError, _DroppedConnection)

# 以後このチャンネルが使えないと分かる失敗（期限切れ＋切断・壊れた応答）。
# except 節へそのまま渡す
_UNUSABLE_CHANNEL_ERRORS = (TimeoutError,) + _DROPPED_CONNECTION_ERRORS

# connect() のホーム取得で接続ごと畳む失敗。SFTPError は含めない。
# REALPATH の応答を 1 件で返さない機器でもそれは起きるので、ここまで
# 広げると繋がる機器の SFTP を断ることになる（保守的な側を採る）
_UNUSABLE_CONNECT_ERRORS = (TimeoutError, EOFError, paramiko.SSHException)


def _is_dropped_connection(e: Exception) -> bool:
    """接続が切れた・応答が壊れたと分かる失敗か"""
    return isinstance(e, _DROPPED_CONNECTION_ERRORS)


def _listdir_attr(client, path: str) -> list:
    """listdir_attr の代わり。UTF-8 として読めない名前は置き換え文字で読む

    paramiko の listdir_attr は名前を errors 指定なしの UTF-8 で読むので、
    cp932 などの名前が 1 件あるだけで UnicodeDecodeError で抜け、ほかの
    項目も出ない（末尾の CMD_CLOSE も送られず、機器側にハンドルが残る）。
    手順は paramiko 4.0.0 の listdir_attr と同じで、名前の読み方だけ変える。
    paramiko の実物でないクライアントは、その listdir_attr に任せる。
    """
    if not isinstance(client, paramiko.SFTPClient):
        return client.listdir_attr(path)
    t, msg = client._request(CMD_OPENDIR, client._adjust_cwd(path))
    if t != CMD_HANDLE:
        raise paramiko.SFTPError("Expected handle")
    handle = msg.get_binary()
    filelist = []
    while True:
        try:
            t, msg = client._request(CMD_READDIR, handle)
        except EOFError:
            break   # 読み終えた（paramiko と同じ）
        if t != CMD_NAME:
            raise paramiko.SFTPError("Expected name response")
        for _ in range(msg.get_int()):
            filename = msg.get_string().decode("utf-8", errors="replace")
            longname = msg.get_string().decode("utf-8", errors="replace")
            attr = paramiko.SFTPAttributes._from_msg(msg, filename, longname)
            if filename not in (".", ".."):
                filelist.append(attr)
    client._request(CMD_CLOSE, handle)
    return filelist


class SFTPManager(QObject):
    """SFTPファイル転送を管理するクラス"""
    
    # シグナル定義
    file_list_ready = pyqtSignal(list)  # ファイル一覧取得完了 [(name, size, mtime, mode, is_dir), ...]
    # ワーカーから GUI スレッドへ「一覧が取れた」を運ぶ内部用。current_path の
    # 更新と file_list_ready の発火を同じスレッド・同じ順序で行うために挟む。
    # 先頭は要求番号（発行順）で、古い一覧を捨てるために使う
    _listing_done = pyqtSignal(int, str, list)
    # 転送進捗 (転送済みバイト数, 全体バイト数)
    # int で宣言すると C++ の 32bit int に対応し、2GiB を超えるバイト数が
    # 例外も出さずに黙って丸められる（負値や桁落ちした値になる）。
    # NX-OS / IOS-XE のイメージはこの用途そのものなので object で渡す。
    transfer_progress = pyqtSignal(object, object)
    transfer_complete = pyqtSignal(str)  # 転送完了 (メッセージ)
    error_occurred = pyqtSignal(str)  # エラー発生
    connected = pyqtSignal()  # 接続成功
    disconnected = pyqtSignal()  # 切断
    
    def __init__(self, parent=None):
        """
        初期化
        
        Args:
            parent: 親オブジェクト
        """
        super().__init__(parent)
        # SFTPClient は1本のチャンネルを共有するので、同時に叩くと壊れる。
        # 背景スレッドはこのロックで直列化する。
        self._sftp_lock = threading.Lock()
        self.sftp_client: Optional[paramiko.SFTPClient] = None
        self.ssh_client: Optional[paramiko.SSHClient] = None
        self.is_connected = False
        self.current_path = "/"
        # 一覧の要求に振る通し番号。最後に発行したものだけを採る
        # （list_directory は転送スレッドからも呼ばれるのでロックで守る）
        self._listing_seq = 0
        self._listing_seq_lock = threading.Lock()
        # 行き先の控え: 自動更新ではない最後の一覧の要求の場所と、その番号と、
        # その要求が機器に頼み終えた印（_pick_refresh_path が使う。
        # _listing_seq_lock で守る）
        self._listing_path = None
        # 後始末で待つ期限（time.monotonic() の値）。最初の quiesce が決め、
        # そのあとの quiesce / disconnect は残りだけ待つ（_teardown_wait）
        self._teardown_deadline: Optional[float] = None
        self._listing_path_seq = 0
        self._listing_path_fetched = None
        self._listing_done.connect(self._on_listing_done)
    
    # GUI スレッドから直接呼ぶ操作が、転送の終わりを待つ最大時間。
    # 長く待つと転送中ずっと画面が固まるので、短く切って諦める。
    _GUI_WAIT_SECONDS = 0.5

    # 切断のときに、進行中の転送が手を離すのを待つ上限。GUI スレッドから
    # 呼ばれるため、長く待つとアプリが終了できなくなる。
    _DISCONNECT_WAIT_SECONDS = 3.0

    # ダウンロードで同時に飛ばす READ 要求の上限（paramiko の get() の
    # max_concurrent_prefetch_requests）。渡さないとファイル全体ぶん
    # （32 KB 単位）を一度に送り、応答がファイルの大きさに比例して溜まる。
    # 256 なら 8 MB ほど。受信ウィンドウ（2 MB = 64 件）以下にすると、速い
    # 相手では応答が全部届いて読み切られ、未応答が 0 件になる。paramiko は
    # そこで先読みを終えたと見なして以後を同期読みに切り替え、あとから届く
    # 応答を読まずにメモリへ溜める（残りの大きさぶん増える）
    _PREFETCH_REQUESTS = 256

    # 共有チャンネルが機器の応答を待つ上限（秒）。None のままだと、機器が
    # SFTP サブシステムだけ黙ったとき（TCP は生きている）に mkdir や
    # normalize が無期限に止まる。GUI スレッドから呼ぶ操作（mkdir など）は
    # アプリ全体が固まり、ロックを持ったまま止まると以後の操作もすべて
    # 断られる。転送中は 1 回の recv/send がこの時間ゼロのまま止まったときに
    # 限って切れる（データが流れている限り切れない）。
    CHANNEL_TIMEOUT_SECONDS = 30.0

    def _acquire_for_gui(self, what: str) -> bool:
        """GUI スレッドから使うためにロックを取る（取れなければ False）

        取れないのは転送中ということ。待たせると画面が固まるので、
        実行できないことを伝えて戻る。
        """
        if self._sftp_lock.acquire(timeout=self._GUI_WAIT_SECONDS):
            # 待っているあいだに切断されたら、取れても意味がない
            if not self.is_connected or self.sftp_client is None:
                self._sftp_lock.release()
                self.error_occurred.emit("SFTP接続がありません")
                return False
            return True
        self.error_occurred.emit(
            f"転送中のため{what}を実行できません。完了してからやり直してください。")
        return False

    def _fail(self, prefix: str, e: Exception):
        """操作の失敗を通知する。接続が使えなくなったと分かるなら接続も畳む

        期限で戻ったあとも要求と応答はずれたままなので、同じチャンネルの
        以後の操作は失敗し続ける。それでも接続中のままだと、操作のたびに
        期限ぶん画面が固まり、しかも socket.timeout は str が空なので
        理由の無いエラーだけが並ぶ。使用不能と分かる形にして再接続を促す。

        切断・壊れた応答も同じ（利用者の決定 2026-09-20）。トランスポートが
        死んだ印なのに接続中の表示のまま残ると、以後の一覧・転送がすべて
        同じ失敗を繰り返すだけになる。

        ロックを持ったまま呼ばない（disconnect がロックを取りにいく）。
        """
        if isinstance(e, TimeoutError):   # socket.timeout の別名
            self.error_occurred.emit(
                f"{prefix}: 機器が{self.CHANNEL_TIMEOUT_SECONDS:g}秒応答しません。"
                "SFTP接続を切断しました。接続し直してください")
            self._disconnect_after_notice()
            return
        reason = str(e) or e.__class__.__name__
        # 機器が SFTP のチャンネルだけを閉じると、paramiko は OSError
        # ('Socket is closed') を上げるので型では見分けられない。接続中の
        # ままチャンネルが閉じていれば同じく畳む（畳んだあとの失敗には
        # 切断を重ねない）
        if _is_dropped_connection(e) or (self.is_connected
                                         and self._channel_closed()):
            # paramiko の 'Server connection dropped: ' のように、理由が
            # コロンで終わることがある。そのまま続けると「: 。」になる
            self.error_occurred.emit(
                f"{prefix}: {reason.strip().rstrip(':').rstrip()}。"
                "SFTP接続を切断しました。接続し直してください")
            self._disconnect_after_notice()
            return
        self.error_occurred.emit(f"{prefix}: {reason}")

    def _disconnect_after_notice(self):
        """通知を配ったあとに接続を畳む（配達中に捨てられていても落ちない）

        error_occurred は GUI スレッドからの操作では同期配送で、受け手の
        パネルが QMessageBox を開くと入れ子のイベントループが回る。その間に
        SSH の切断が届くと MainWindow がこのマネージャを deleteLater で
        捨てるので、戻ってきたときには C++ 側だけが消えていて
        disconnected.emit が『wrapped C/C++ object ... has been deleted』の
        RuntimeError になる。共通の例外ハンドラが受けるので落ちはしないが、
        SFTP エラーの警告を閉じた直後に「予期しないエラー」がもう 1 枚出る。

        畳む仕事（is_connected を落とす・クライアントを閉じる）は emit の
        前に終わっているので、この RuntimeError は飲んでよい。捨てた側も
        同じ後始末を済ませている。
        """
        try:
            self.disconnect()
        except RuntimeError:
            # 既に捨てられている。切断を知らせる相手も一緒に外れている
            print("[SFTP] 通知の間に破棄されたため、切断の通知は省きました")

    def _channel_closed(self) -> bool:
        """SFTP のチャンネルが既に閉じられているかを返す

        機器が SFTP サブシステムだけを閉じると（SSH のトランスポートは
        生きている）、paramiko は以後の操作で OSError('Socket is closed')
        を上げる。型では切断と見分けられないので、チャンネルの状態を見る。
        .closed が True そのもののときだけ閉じたと見なす（差し替えの Mock
        のように、真と評価されるだけの値を取り違えない）。
        """
        client = self.sftp_client
        if client is None:
            return False
        try:
            return client.get_channel().closed is True
        except Exception:
            return False

    def _abort_connect(self, e: Exception) -> bool:
        """connect() のホーム取得でチャンネルが使えないと分かったら畳み、False を返す

        connected をまだ出していないので、disconnect ではなく直接閉じる。
        SSH の接続は端末側のものなので閉じない。
        """
        if isinstance(e, TimeoutError):
            reason = f"機器が{self.CHANNEL_TIMEOUT_SECONDS:g}秒応答しません"
        else:
            # 'Server connection dropped: ' のように理由がコロンで
            # 終わることがある。理由を持たない例外は型名で出す
            reason = (str(e) or e.__class__.__name__).strip()
            reason = reason.rstrip(':').rstrip()
        try:
            self.sftp_client.close()
        except Exception:
            pass
        self.sftp_client = None
        self.ssh_client = None
        self.error_occurred.emit(f"SFTP接続エラー: {reason}")
        return False

    def _open_sftp_within_deadline(self, ssh_client):
        """open_sftp() を CHANNEL_TIMEOUT_SECONDS まで待つ（過ぎたら TimeoutError）

        paramiko の open_sftp() は subsystem 要求の返事も VERSION も期限なしで
        待つ（settimeout は開けたあとにしか掛けられない）。SFTP だけ黙る機器
        では connect が戻らず、知らせも出ないまま SFTP 非対応の機器と見分けが
        つかなくなる。内側のスレッドで呼び、期限で待つのをやめる（利用者の
        決定: 案 W）。期限のあとで開けたクライアントはそのスレッドが閉じる。
        内側のスレッドと機器側のチャンネルは、応答が来るか SSH が切れるまで残る。
        """
        box = {}
        box_lock = threading.Lock()

        def opener():
            try:
                client = ssh_client.open_sftp()
            except Exception as e:
                with box_lock:
                    box["error"] = e
                return
            with box_lock:
                if not box.get("abandoned"):
                    box["client"] = client
                    return
            try:
                client.close()   # 待つのをやめたあとに開けた。誰も使わない
            except Exception:
                pass

        worker = threading.Thread(target=opener, daemon=True)
        worker.start()
        worker.join(self.CHANNEL_TIMEOUT_SECONDS)
        with box_lock:
            if "client" in box:
                return box["client"]
            if "error" in box:
                raise box["error"]
            box["abandoned"] = True
        raise TimeoutError(f"機器が{self.CHANNEL_TIMEOUT_SECONDS:g}秒応答しません")

    def connect(self, ssh_client: paramiko.SSHClient) -> bool:
        """
        SFTP接続を開始（既存のSSHクライアントを使用）
        
        Args:
            ssh_client: 既に接続済みのparamiko.SSHClient
            
        Returns:
            bool: 接続成功時True
        """
        try:
            if not ssh_client:
                self.error_occurred.emit("SSHクライアントが無効です")
                return False
            
            # SSHクライアントからSFTPセッションを取得（期限つき）
            self.ssh_client = ssh_client
            self.sftp_client = self._open_sftp_within_deadline(ssh_client)
            # 応答待ちに期限を入れる。ここより後の normalize を含め、
            # このチャンネル越しの全操作が期限切れで socket.timeout を
            # 投げるようになり、各操作の except がエラー通知へ変える
            self.sftp_client.get_channel().settimeout(self.CHANNEL_TIMEOUT_SECONDS)

            # ホームディレクトリを取得
            try:
                self.current_path = self.sftp_client.normalize('.')
            except _UNUSABLE_CONNECT_ERRORS as e:
                # 期限切れ（socket.timeout の別名）も切断も「ホームが
                # 分からない」ではなく、チャンネルが使えないという印。
                # 要求と応答はずれたままなので、'/' から始めても以後の
                # 操作は失敗し続ける。掴んだまま接続成功を返さず、ここで
                # 畳んで失敗にする（connected をまだ出していないので、
                # disconnect ではなく直接閉じる）。切断・壊れた応答を
                # 期限切れと同じに扱うのは他の操作と揃える
                # （利用者の決定 2026-09-20。_fail を参照）
                return self._abort_connect(e)
            except Exception as e:
                # 型では切断と分からなくても、機器が SFTP のチャンネルを
                # 既に閉じていれば同じく使えない印（paramiko は
                # OSError('Socket is closed') を上げる）。開いている
                # チャンネルでの失敗はホームが分からないだけなので、
                # これまでどおり '/' から始める
                if self._channel_closed():
                    return self._abort_connect(e)
                self.current_path = "/"
            
            self.is_connected = True
            self.connected.emit()
            return True
            
        except Exception as e:
            self.error_occurred.emit(f"SFTP接続エラー: {str(e)}")
            return False
    
    def _teardown_wait(self) -> float:
        """後始末で、進行中の操作をあと何秒待ってよいか

        quiesce の前（SFTP の失敗で畳む・遅れて開いたセッションを閉じる）は
        これまでどおり _DISCONNECT_WAIT_SECONDS。quiesce のあとは、その期限
        までの残り（過ぎていれば 0 で、待たずに取れるかだけ見る）。
        """
        if self._teardown_deadline is None:
            return self._DISCONNECT_WAIT_SECONDS
        return max(0.0, self._teardown_deadline - time.monotonic())

    def quiesce(self, deadline: Optional[float] = None) -> bool:
        """新しい操作を止め、進行中の操作が手を離すのを上限つきで待つ

        機器へは何も書かない。後始末で SSH の接続を閉じる前に呼ぶ
        （MainWindow._let_sftp_finish 参照）。クライアントはまだ閉じない。

        待つのは、最初の quiesce で決めた期限まで。そのあとの quiesce と
        disconnect は残りだけ待つ。転送スレッドが手元の I/O で止まっていると
        SSH を閉じてもロックを離さないので、呼ぶたびに上限まで待つと、
        タブを閉じるだけで GUI が上限の 3 倍止まっていた（実測 9 秒）。

        Args:
            deadline: 待つ期限（time.monotonic() の値）。省略すると、いまから
                _DISCONNECT_WAIT_SECONDS 後。複数台をまとめて閉じるとき
                （MainWindow.closeEvent）は同じ期限を渡し、待ちを台数ぶん
                積み重ねない。

        Returns:
            bool: 進行中の操作が期限までに終わった（または無かった）なら True
        """
        # 新しい操作をここで止める（各メソッドが先頭で見ている）
        self.is_connected = False
        if self._teardown_deadline is None:
            if deadline is None:
                deadline = time.monotonic() + self._DISCONNECT_WAIT_SECONDS
            self._teardown_deadline = deadline
        if not self._sftp_lock.acquire(timeout=self._teardown_wait()):
            return False
        self._sftp_lock.release()
        return True

    def disconnect(self):
        """SFTP接続を切断

        閉じるのはロックの中で行う。転送や一覧取得の最中に閉じると、
        進行中のスレッドが閉じられたクライアントを触ることになる。
        先に is_connected を落として新しい操作を止め、いま走っている
        ものが手を離すまで待ってから閉じる。
        """
        # 新しい操作をここで止める（各メソッドが先頭で見ている）
        self.is_connected = False

        # 空くのを無期限には待たない。タブを閉じるときやアプリ終了時に
        # GUI スレッドから呼ばれるので、応答しない機器への転送中だと
        # 待った分だけアプリが固まる（終了できなくなる）。quiesce のあとは
        # その期限の残りだけ待つ（_teardown_wait）
        wait = self._teardown_wait()
        wait_until = time.monotonic() + wait
        acquired = self._sftp_lock.acquire(timeout=wait)
        try:
            client, self.sftp_client = self.sftp_client, None
            self.ssh_client = None
        finally:
            if acquired:
                self._sftp_lock.release()

        if client and acquired:
            def close_quietly():
                try:
                    client.close()
                except Exception:
                    pass
            if threading.current_thread() is threading.main_thread():
                # GUI スレッド。close はチャンネルの close を transport へ
                # 送るので、送信が詰まった機器では戻らない。別のスレッドで
                # 閉じ、待つのはロック待ちと合わせて同じ期限まで
                closer = threading.Thread(target=close_quietly, daemon=True)
                closer.start()
                closer.join(max(0.0, wait_until - time.monotonic()))
            else:
                close_quietly()   # 作業スレッドからはこれまでどおり
        elif client:
            # 転送が掴んだまま。ここで閉じると、その最中のスレッドが
            # 閉じたハンドルを触ることになる。参照だけ手放し、後片付けは
            # SSH 接続の終了に任せる。
            print("[SFTP] 転送中のため接続を閉じきれませんでした"
                  "（SSH の切断で解放されます）")
        self.disconnected.emit()
    
    def _on_listing_done(self, seq: int, path: str, file_list: list):
        """一覧が取れたときの GUI スレッド側の処理。

        current_path の更新と file_list_ready の発火を、同じスレッドで
        この順に行う。受け手（パネル）はスロットの中で get_current_path()
        を見て表示を組み立てるので、通知より先に更新されている必要がある。

        一覧は 1 件ごとに別スレッドで、しかも通信のロックを離してから
        変換・ソートするので、先に頼んだ分が後から届くことがある。そのまま
        current_path を書くと、移った先が勝手に元へ戻る。最後に発行した
        要求の分だけを採り、追い越された分は捨てる。
        """
        if seq != self._listing_seq:
            return
        self.current_path = path
        self.file_list_ready.emit(file_list)

    def list_directory(self, path: str = None, *, refresh: bool = False):
        """
        ディレクトリ内のファイル一覧を取得（バックグラウンド）
        
        Args:
            path: ディレクトリパス（Noneの場合は現在のパス）
            refresh: 変更のあとの自動更新（_refresh_listing）。path は使わず、
                通信のロックを取った時点で場所を選ぶ（_pick_refresh_path）
        """
        if not self.is_connected or not self.sftp_client:
            self.error_occurred.emit("SFTP接続がありません")
            return
        
        if path is None:
            path = self.current_path

        # 発行の順番を控える。これより新しい要求が出ていたら、この一覧は
        # 届いても捨てられる
        fetched = None
        with self._listing_seq_lock:
            self._listing_seq += 1
            seq = self._listing_seq
            if not refresh:
                # 自動更新は行き先を変えないので控えを置かない。機器に
                # 頼み終えたら fetched を立てる（自動更新がそれを待つ）
                fetched = threading.Event()
                self._listing_path = path
                self._listing_path_seq = seq
                self._listing_path_fetched = fetched

        def list_thread():
            import stat as stat_mod
            nonlocal path
            # 失敗したときに外す控えの番号（自動更新は追った控えの番号）
            destination_seq = None if refresh else seq
            try:
                # ディレクトリ一覧を取得（転送中なら空くまで待つ）。失敗した
                # 行き先の控えは、ロックを放す前に外す（下の except）
                self._sftp_lock.acquire()
                try:
                    if refresh:
                        path, destination_seq = self._pick_refresh_path()
                    # 待っているあいだに切断されたかもしれない。取得前の
                    # 確認だけでは足りない（起きたら None を触ることになる）。
                    # 黙って戻ると、一覧が変わらない理由が利用者に届かない。
                    # 既存の except / _fail 経路へ寄せて通知する
                    if not self.is_connected or self.sftp_client is None:
                        raise IOError("SFTP接続がありません")
                    items = _listdir_attr(self.sftp_client, path)
                    # listdir_attr の st_mode は lstat 相当（リンク自身）で、
                    # そのまま S_ISDIR に掛けるとディレクトリへのリンクが
                    # 常にファイルになる。パネルは is_dir を見てから移動を
                    # 決めるので、リンクの先へ入れなくなる。リンクの項目だけ
                    # 追跡先を引き直す（往復が増えるのはリンクの数だけ）。
                    # 引けない相手は、これまでどおりファイル扱いにする
                    link_modes = {}
                    for item in items:
                        mode = item.st_mode
                        if not isinstance(mode, int) or not stat_mod.S_ISLNK(mode):
                            continue
                        try:
                            target = self.sftp_client.stat(
                                posixpath.join(path, item.filename))
                        except TimeoutError:
                            # 期限切れは接続が使えなくなった印。リンクの数だけ
                            # 期限を積み上げると一覧が何分も返らないので、
                            # ここでやめて失敗として扱う（_fail が畳む）
                            raise
                        except Exception as link_error:
                            if (_is_dropped_connection(link_error)
                                    or self._channel_closed()):
                                # 切断・壊れた応答も期限切れと同じ扱い
                                # （利用者の決定 2026-09-20）。ここで拾って
                                # 続けると、既に切れたあとの一覧を「取得成功」
                                # として配り、接続中の表示まで残る。取れた分を
                                # 捨てることになるが、期限切れの枝が同じ選択を
                                # している。機器が SFTP のチャンネルだけを
                                # 閉じたとき（OSError('Socket is closed')）も
                                # 同じで、型では分からないので状態で見る
                                # （利用者の決定 2026-09-23。_fail が畳む）
                                raise
                            continue
                        link_modes[item.filename] = getattr(target, "st_mode", None)
                except Exception:
                    # 放してから外すと、ロックを待っていた自動更新が、失敗した
                    # 移動先を控えから選んでしまう
                    self._forget_failed_destination(destination_seq)
                    raise
                finally:
                    # 頼み終えた印は、控えを外したあと・ロックを放す前に立てる
                    if fetched is not None:
                        fetched.set()
                    self._sftp_lock.release()
                
                # ファイル情報をリストに変換
                file_list = []
                for item in items:
                    # 種別はリンクの追跡先で決める。permissions は lstat のまま
                    # 組み立てるので、リンクであることは 'l' で分かる
                    is_dir = self._is_directory(
                        link_modes.get(item.filename, item.st_mode))
                    # リンクかどうかは lstat（= listdir_attr の st_mode）で
                    # 決める。移動の可否は追跡先（is_dir）だが、削除・改名の
                    # 相手はリンク自身なので、参照先を分けて持たせる。
                    # ディレクトリへのリンクを is_dir のまま rmdir に渡すと、
                    # POSIX の rmdir は ENOTDIR で必ず失敗する
                    is_link = (isinstance(item.st_mode, int)
                               and stat_mod.S_ISLNK(item.st_mode))
                    file_list.append({
                        'name': item.filename,
                        'size': item.st_size if not is_dir else 0,
                        'mtime': item.st_mtime,
                        'mode': item.st_mode,
                        'is_dir': is_dir,
                        'is_link': is_link,
                        'permissions': self._format_permissions(item.st_mode)
                    })
                
                # 名前でソート（ディレクトリが先）
                file_list.sort(key=lambda x: (not x['is_dir'], x['name'].lower()))
                
                # current_path はここで書かない。書いてから emit すると、
                # シグナルが GUI へ届くまでの間「場所は新しい、画面は古い一覧」
                # になり、その窓で始めた操作が見ていないディレクトリへ飛ぶ。
                # 更新と通知を GUI スレッドで同じ順序に行う
                self._listing_done.emit(seq, path, file_list)
                
            except Exception as e:
                # ロックの外（変換など）で失敗したときも同じく外す
                self._forget_failed_destination(destination_seq)
                self._fail("ディレクトリ一覧取得エラー", e)
        
        # バックグラウンドスレッドで実行
        threading.Thread(target=list_thread, daemon=True).start()
    
    def _forget_failed_destination(self, seq: Optional[int]):
        """失敗した一覧の控えの番号が、まだ行き先の控えのものなら控えを外す

        失敗した移動先を、自動更新が頼み続けないように（今の場所へ戻る）。
        控えを置いた要求の失敗でも、控えを追った自動更新の失敗でも外す。
        あとに自動更新が続いていても外す。あとの移動が控えを置き換えて
        いれば、その移動の控えは残す。seq が None（控えを追わなかった
        自動更新）なら何もしない。
        """
        if seq is None:
            return
        with self._listing_seq_lock:
            if seq == self._listing_path_seq:
                self._listing_path = None

    def _pick_refresh_path(self):
        """自動更新が頼む場所を選ぶ。通信のロックを持って呼び、持ったまま戻る

        戻り値は (場所, 追った控えの番号)。今の場所なら番号は None。
        行き先の控えがあればその場所、無ければ（移動が失敗した）今の場所。
        控えを置いた要求の一覧がまだ機器に頼まれていなければ、ロックを
        一度放してそれが済むのを待ち、選び直す。先に同じ場所を頼むと、
        読めない移動先では同じ失敗を 2 回知らせ、今の場所も取り直さない。
        待つ相手は自動更新ではない（ロックしか待たない）ので待ち合わない。
        番号を取ったあとに選ぶので、選んだあとの移動はこれより新しい番号を
        持ち、この一覧は届いても捨てられる（移動を取り消さない）。
        """
        while True:
            with self._listing_seq_lock:
                path = self._listing_path
                fetched = self._listing_path_fetched
                followed = self._listing_path_seq
                if path is None:
                    return self.current_path, None
            if fetched.is_set():
                return path, followed
            self._sftp_lock.release()
            fetched.wait()
            self._sftp_lock.acquire()

    def _refresh_listing(self):
        """変更のあとの自動更新。行き先の控えの場所の一覧を取り直す

        current_path は一覧が GUI に届いたときにしか変わらない。移動の一覧が
        届く前に current_path を頼み直すと、一覧は最後に頼んだ分だけを採る
        ので、古い場所の一覧が移動先を追い越して移動を黙って取り消す。
        控えが無ければ（移動が失敗した）今の場所を取り直す。場所は通信の
        ロックを取った時点で選ぶ（_pick_refresh_path）。
        """
        self.list_directory(refresh=True)
    
    # _remote_probe が返す、送る直前のリモートの状態
    _REMOTE_MISSING = "missing"
    _REMOTE_FILE = "file"
    _REMOTE_DIR = "dir"
    _REMOTE_UNSURE = "unsure"
    # 期限切れ。有無が分からないのは unsure と同じだが、以後この接続が
    # 使えないことまで分かるので、呼び出し側が切断へ回せるよう分ける
    _REMOTE_TIMEOUT = "timeout"

    # 一時名の basename に許す長さ。多くのファイルシステムが名前を 255 で
    # 切る（Linux は 255 バイト、NTFS は 255 文字）ので、両方の数え方で見る
    TMP_NAME_LIMIT = 255

    @classmethod
    def _fit_tmp_basename(cls, basename: str, extra: int) -> str:
        """一時名が長さの制限に触れないよう、元の名前を前方だけ残して切り詰める

        一時名はどちらの向きも元の basename 全体を含むので、元の名前が
        ファイルシステムの制限内でも一時名だけが超えることがある（実測:
        240 文字の保存先で mkstemp が [Errno 22] Invalid argument）。
        元の名前は手掛かりとして前方を残す。完全に捨てて短い識別子だけに
        すると、「一時名 X が残っています」の案内から元ファイルを辿れない。

        Args:
            basename: 元のファイル名
            extra: 一時名で basename に足す分の長さ（接頭辞・識別子・接尾辞）
        """
        room = max(cls.TMP_NAME_LIMIT - extra, 0)
        fitted = basename[:room]
        # バイトで数える相手に合わせる（日本語名なら 1 文字 3 バイト）
        while fitted and len(fitted.encode("utf-8", "replace")) > room:
            fitted = fitted[:-1]
        return fitted

    def _remote_probe(self, remote_path: str):
        """送る直前のリモートの状態を stat で確かめる（ロック内で呼ぶ）

        stat の失敗を一律「無い」と読むと、既存ファイルの stat を権限エラーで
        返す機器で、確認を経ていない上書きが黙って通る（実測: stat が
        PermissionError のとき put が呼ばれ、既存が置き換わった）。「無い」
        ではないと分かる失敗（権限が無い・期限切れ）は "unsure" にして送らない。

        残る限界: 理由の分からない失敗は、これまでどおり「無い」と読む。
        見つからないときの応答が機器によって違い、汎用の失敗で返すものが
        あるため（実測: NetBelt 同梱の SFTP サーバも、無いファイルの stat に
        SFTP_FAILURE を返す＝クライアント側は IOError("Failure")）。ここを
        締めると、そうした機器へは新しい名前すら送れなくなる。

        Returns:
            (状態, 理由): 状態は "missing" / "file" / "dir" / "unsure" /
            "timeout"。"unsure" と "timeout" は有無を確かめられなかった
            ときで、理由にその説明が入る。"timeout" はチャンネルが以後
            使えないことまで分かっている場合
        """
        try:
            attr = self.sftp_client.stat(remote_path)
        except PermissionError as e:
            return self._REMOTE_UNSURE, str(e) or e.__class__.__name__
        except TimeoutError:   # socket.timeout の別名。str が空なので補う
            return self._REMOTE_TIMEOUT, (
                f"機器が{self.CHANNEL_TIMEOUT_SECONDS:g}秒応答しません")
        except Exception:
            return self._REMOTE_MISSING, ""
        mode = getattr(attr, "st_mode", None)
        if isinstance(mode, int) and self._is_directory(mode):
            return self._REMOTE_DIR, ""
        return self._REMOTE_FILE, ""

    def _carry_over_mode(self, remote_path: str, tmp_remote: str):
        """置き換え先の mode を一時名へ写す（ロック内で呼ぶ）

        一時名へ送ってから改名する作りでは、最終名の権限が一時名を作った
        ときのもの（サーバの umask 任せ）に変わる。0600 の設定ファイルを
        上書きすると緩くなり得るので、既存の mode が読めたときは改名の前に
        当て直す。所有者・グループ・ACL は SFTP では引き継げない。

        読めない相手（stat が失敗する）や、当てられない相手（機器の flash の
        ように mode が意味を持たない）では、これまでどおり何もしない。
        ただし期限切れは握りつぶさずに上へ送る。チャンネルはもう使えないので、
        そのまま改名へ進むと、もう一度期限まで待ったうえ接続中のまま残る。
        """
        try:
            mode = getattr(self.sftp_client.stat(remote_path), "st_mode", None)
        except TimeoutError:   # socket.timeout の別名
            raise
        except Exception:
            return
        if not isinstance(mode, int):
            return
        try:
            self.sftp_client.chmod(tmp_remote, mode & 0o7777)
        except TimeoutError:
            raise
        except Exception:
            # 権限を引き継げないことは、転送そのものの失敗にはしない
            pass

    def _create_tmp_with_mode(self, remote_path: str, tmp_remote: str):
        """中身を送る前に、置き換え先の mode を当てた空の一時名を作る（ロック内で呼ぶ）

        put() は mode を付けずに開くので、一時名はサーバの既定（OpenSSH なら
        0666 & ~umask = 0644 など）で作られる。_carry_over_mode が当て直すのは
        全部送ったあとなので、転送中や途中で切れて残った一時名は、0600 の
        設定ファイルの中身を他のユーザーが読める状態になる。先に空で作って
        mode を当てておけば、put() が O_TRUNC で開き直しても mode は残る。

        既存の mode が読めない（新しい名前など）ときは作らない（これまで
        どおりサーバの既定になる）。ハンドルへの chmod を受け付けない機器
        でも転送は止めない（最終名の mode は _carry_over_mode が当てる）。
        期限切れはチャンネルが使えない印なので、握りつぶさずに上へ送る。

        作るときの OPEN にも既存の mode を付ける。paramiko の open() は属性の
        無い OPEN を送るので、作ってから chmod するまでのあいだは一時名が
        サーバの既定（0644 など）になる。OpenSSH の sftp-server は OPEN の
        permissions を open(2) の mode に渡すので、最初から既存と同じ mode で
        作られる。umask で落ちたビットは続くハンドルへの chmod で当て直す。
        mode 付きの OPEN を断る機器では、これまでどおり属性なしで開く。

        当てる mode には所有者の書込みビットを足す。ここで作ったハンドルは
        すぐ閉じ、続く put() が同じ名前を 'wb' で開き直すので、既存が 0444 や
        0400 だと open(2) の権限検査で断られ、書込みビットの無いファイルを
        一切置き換えられなくなる（実測: 「[Errno 13] Permission denied」だけが
        出て、原因が一時名の mode だとは分からない）。他のユーザーへの
        見え方は広がらず（0444→0644、0400→0600）、転送後の _carry_over_mode が
        最終的に元どおりの mode を当て直す。
        """
        try:
            mode = getattr(self.sftp_client.stat(remote_path), "st_mode", None)
        except TimeoutError:   # socket.timeout の別名
            raise
        except Exception:
            return
        if not isinstance(mode, int):
            return
        tmp_mode = (mode & 0o7777) | 0o200
        try:
            handle = self._open_new_with_mode(tmp_remote, tmp_mode)
        except TimeoutError:
            raise
        except Exception:
            # mode 付きの OPEN（や EXCL）を受け付けない機器
            handle = self.sftp_client.open(tmp_remote, "wb")
        try:
            handle.chmod(tmp_mode)
        except TimeoutError:
            raise   # 閉じにいっても、さらに期限ぶん待つだけ
        except Exception:
            pass
        handle.close()

    def _open_new_with_mode(self, path: str, mode: int):
        """permissions 属性を付けた OPEN で新しいファイルを作って開く（ロック内で呼ぶ）

        paramiko の公開 API（open()）では OPEN に属性を付けられないので、
        open() と同じ要求を属性付きで直接送る。既にある名前は開かない（EXCL）。
        """
        client = self.sftp_client
        attr = paramiko.SFTPAttributes()
        attr.st_mode = mode
        t, msg = client._request(
            CMD_OPEN, client._adjust_cwd(path),
            SFTP_FLAG_WRITE | SFTP_FLAG_CREATE | SFTP_FLAG_EXCL, attr)
        if t != CMD_HANDLE:
            raise paramiko.SFTPError("Expected handle")
        return paramiko.SFTPFile(client, msg.get_binary(), "wb")

    def upload_file(self, local_path: str, remote_path: str = None,
                    overwrite: bool = False):
        """
        ファイルをアップロード（バックグラウンド）
        
        Args:
            local_path: ローカルファイルパス
            remote_path: リモートファイルパス（Noneの場合は現在のディレクトリにファイル名のみで保存）
            overwrite: True なら既存のリモートファイルを置き換える。False の
                ときは送る直前にリモートを確かめ、既にあれば送らずにエラーで
                知らせる。パネルの上書き確認は「最後に観測した一覧」で判定
                しており、一覧が送信先と食い違っていると既存を見落とすため、
                確認を経ていない送信はここで止める

        限界: 呼ばれた順に送られる保証は無い。1 件ごとにスレッドを起こし、
        そのスレッドが _sftp_lock を取った順で転送するので、順番を決めるのは
        呼び出し順ではなく OS のスケジューリングと Python のロック
        （threading.Lock は FIFO ではない）である。同じ remote_path へ
        続けて送ると、後から呼んだ方が先に書かれ、古い方が最後に残ることが
        あり得る。しかも完了通知は両方とも「アップロード完了」なので、
        利用者は見分けられない。

        実測では自然な連続投入 30 回すべてで呼び出し順どおりに書かれ、
        逆転させるにはロック取得前のローカル側 stat を 2 件目の転送完了まで
        止める必要があった。加えて既定の confirm_overwrite=True では 2 件目に
        上書き確認ダイアログが出るため、その間に 1 件目がロックを取り、順序は
        固定される。順番を本当に保証するには、接続ごとに queue.Queue と単一の
        ワーカースレッドを置いて転送要求を FIFO で処理する作りへ変える必要が
        あり、一覧・ダウンロード・削除も同じロックを共有しているので影響が
        広い。現状はこの限界として残す。
        """
        if not self.is_connected or not self.sftp_client:
            self.error_occurred.emit("SFTP接続がありません")
            return
        
        if not os.path.exists(local_path):
            self.error_occurred.emit(f"ファイルが見つかりません: {local_path}")
            return
        
        # リモートパスが指定されていない場合はファイル名のみで保存
        if remote_path is None:
            filename = os.path.basename(local_path)
            remote_path = f"{self.current_path}/{filename}"
        
        # リモートも最終名へ直接書かない。put() は先にリモートを切り詰めるので、
        # 切断や容量不足で機器側に途中までの設定ファイルが本来の名前で残る。
        # 同じディレクトリの一時名へ送り、成功してから置き換える
        remote_dir, _, remote_name = remote_path.rpartition("/")
        if not remote_dir and remote_path.startswith("/"):
            # '/name' の rpartition はディレクトリを '' で返す。そのまま
            # 相対の一時名にすると、サーバの開始ディレクトリ側へ書かれ、
            # ルートと別ファイルシステムなら改名も失敗する
            remote_dir = "/"
        # 一時名のディレクトリ部（ルートなら '/' 一つだけを前に付ける）
        tmp_dir = remote_dir if remote_dir in ("", "/") else remote_dir + "/"
        # スラッシュを含まない相対名なら、一時名も相対のまま（ルート直下に
        # しない。OpenSSH 系の機器はルートに書けないことが多い）
        # 一時名は送信ごとに一意にする（ダウンロード側の mkstemp と同じ理由）。
        # 固定名だと、置き換えに失敗して残した「唯一の完全な写し」を次の試行が
        # 黙って上書きし、その試行が失敗すれば後始末が消してしまう。一意なら
        # 消す相手は必ず今回作った一時名に限られる
        tmp_tag = "%d-%s" % (os.getpid(), uuid.uuid4().hex[:8])
        # '.' + 名前 + '.netbelt-part.' + 識別子。名前以外の長さを先に数える
        tmp_remote = (tmp_dir + ".%s.netbelt-part.%s"
                      % (self._fit_tmp_basename(
                          remote_name, len(".") + len(".netbelt-part.") + len(tmp_tag)),
                         tmp_tag))
        # 最終名を消したあとで置き換えに失敗した場合は、一時名が唯一の完全な
        # 写しになるので消さない
        keep_tmp = [False]
        # 送る直前の確認が期限切れになった印。ロックの中では接続を畳めない
        # ので、抜けてから畳むために持ち回る
        probe_timed_out = [False]
        # 期限切れで抜けるときに添える補足（転送済みの一時名など）。
        # _fail の期限切れ文面は固定なので、前置きの側へ足す
        timed_out_note = [""]
        # 畳む理由として _fail へ渡す例外。印を立てる枝のほとんどは期限切れ
        # なので既定は None（= TimeoutError）で、後始末で切断・壊れた応答を
        # 観測したときだけ、その例外に差し替えて理由を正しく出す
        fold_error = [None]
        # 元の失敗そのものが期限切れだったときの補足。通知は 1 回にまとめる
        # ので、finally ではなく元の失敗の文面へ足す
        cleanup_note = [""]

        def unknown_outcome_note(final_removed: bool = False,
                                 cause: str = "") -> str:
            """置き換わったか確かめられないときの説明を組み立てる。

            応答が期限切れになっただけで、機器側では置き換えが済んでいる
            ことがある。そこから「消してやり直す」手順へ進むと、置き換わった
            ばかりの最終名まで消し、転送した写しも一時名ごと失う。
            どちらの名前にも触れず、確かめ方だけを伝える。

            Args:
                final_removed: 復旧手順で最終名を既に remove したあとなら
                    True。利用者が最終名の無事を誤解しないよう書き添える
                cause: 確かめられない理由。期限切れのときは _fail が理由と
                    切断まで添えるので空のまま
            """
            gone = "最終名は置き換えの手順で既に消してあります。" if final_removed else ""
            return ("最終名へ置き換えられたか確かめられませんでした%s。"
                    "機器側を確認してください。" % cause + gone +
                    "一時名 %s が残っていれば置き換えは"
                    "終わっていません" % tmp_remote)

        def unknown_outcome_error(e, final_removed: bool = False) -> IOError:
            """期限切れ以外で置き換わったか確かめられない失敗を作る。

            paramiko は切断した読み取りや壊れた応答で、OSError の仲間でない
            例外（EOFError / SFTPError / SSHException）を上げる。改名の要求を
            送ったあとに落ちたのなら、置き換わったかどうかは分からない。
            確定した失敗として外側へ落とすと keep_tmp が立たず、後始末が
            転送した唯一の完全な写し（一時名）まで消す。

            原因が切断・壊れた応答だったものは _DroppedConnection にして、
            包んだあとも _fail が接続を畳む判断をできるようにする。
            """
            keep_tmp[0] = True
            wrapper = _DroppedConnection if _is_dropped_connection(e) else IOError
            return wrapper("%s: %s" % (
                unknown_outcome_note(final_removed,
                                     "（接続が切れたか応答が壊れています）"),
                str(e) or e.__class__.__name__))

        def upload_thread():
            try:
                # ファイルサイズを取得
                file_size = os.path.getsize(local_path)
                transferred = [0]  # リスト内の値を使うことでクロージャ内で更新可能
                
                def progress_callback(transferred_bytes, total_bytes):
                    """転送進捗コールバック"""
                    transferred[0] = transferred_bytes
                    self.transfer_progress.emit(transferred_bytes, total_bytes)
                
                # アップロード実行。まとめてドロップされた分はここで
                # 順番待ちになる（同時に走らせるとチャンネルが壊れる）
                with self._sftp_lock:
                    # 待っているあいだに切断されたかもしれない。取得前の
                    # 確認だけでは足りない（起きたら None を触ることになる）。
                    # 黙って戻ると、送られたのかどうかが利用者に届かない。
                    # 既存の except / _fail 経路へ寄せて通知する（まだ何も
                    # 送っていないので、後始末が消す一時名も無い）
                    if not self.is_connected or self.sftp_client is None:
                        raise IOError("SFTP接続がありません")
                    # 確認を経ていない送信は、送る直前の実際の状態で判定する。
                    # ロック内なので、先行する転送の結果も見える
                    if not overwrite:
                        state, why = self._remote_probe(remote_path)
                        if state == self._REMOTE_DIR:
                            # 一覧を取り直しても種別は変わらない。やり直し方を
                            # 案内せず、できないことをそのまま伝える
                            self.error_occurred.emit(
                                f"リモートの '{remote_name}' はディレクトリです。"
                                "ファイルで上書きできません")
                            return
                        if state == self._REMOTE_FILE:
                            self.error_occurred.emit(
                                f"リモートに '{remote_name}' が既にあります。上書きの確認を"
                                "経ていないので送りませんでした。一覧を更新してからやり直してください")
                            return
                        if state == self._REMOTE_TIMEOUT:
                            # 期限切れのあとは要求と応答がずれたままで、この
                            # 接続はもう使えない。接続中のまま戻ると、同じ
                            # 送信を繰り返す限り毎回ここで期限ぶん待たされる。
                            # ここはロックの中なので畳めない（disconnect が
                            # 同じロックを取る）。印を付けて抜けてから畳む
                            probe_timed_out[0] = True
                            return
                        if state == self._REMOTE_UNSURE:
                            self.error_occurred.emit(
                                f"リモートに '{remote_name}' があるか確かめられませんでした"
                                f"（{why}）。上書きになる恐れがあるので送りませんでした")
                            return
                    else:
                        # 置き換えなら、転送中の一時名も既存より緩くしない
                        self._create_tmp_with_mode(remote_path, tmp_remote)
                    self.sftp_client.put(local_path, tmp_remote,
                                         callback=progress_callback)
                    if not overwrite:
                        # 送る前の確認から転送のあいだに、第三者が同じ名前を
                        # 作っているかもしれない。posix_rename は既存を上書き
                        # するので、置き換える直前にもう一度確かめる。
                        # 限界: この確認と改名のあいだは依然として塞げない
                        # （SFTP に「無ければ置き換える」原子操作が無く、
                        # _sftp_lock は同一プロセス内しか直列化しない）。
                        # ただし窓は転送の全体から stat 1 往復まで縮まる
                        state, why = self._remote_probe(remote_path)
                        if state == self._REMOTE_TIMEOUT:
                            # 有無は確かめられていない。「作られました」と
                            # 断定せず、以後使えないチャンネルも畳む。
                            # ここはロックの中なので畳めない（disconnect が
                            # 同じロックを取る）。印を付けて抜けてから畳む
                            keep_tmp[0] = True
                            probe_timed_out[0] = True
                            timed_out_note[0] = (
                                "（リモートに '%s' が現れていないか確かめられませんでした。"
                                "置き換えていません。転送した内容は一時名 %s に"
                                "残っています）" % (remote_name, tmp_remote))
                            return
                        if state == self._REMOTE_UNSURE:
                            # 権限エラーなど。有無は分からないが、チャンネル
                            # そのものは使えるので接続は畳まない
                            keep_tmp[0] = True
                            raise IOError(
                                "転送しているあいだにリモートへ '%s' が現れていないか"
                                "確かめられませんでした（%s）。上書きになる恐れがあるので"
                                "置き換えていません。転送した内容は一時名 %s に"
                                "残っています" % (remote_name, why, tmp_remote))
                        if state != self._REMOTE_MISSING:
                            # 転送した内容は捨てない。一時名に残して知らせる
                            keep_tmp[0] = True
                            raise IOError(
                                "転送しているあいだにリモートへ '%s' が作られました。"
                                "上書きの確認を経ていないので置き換えていません。"
                                "転送した内容は一時名 %s に残っています"
                                % (remote_name, tmp_remote)
                                + ("（%s）" % why if why else ""))
                    else:
                        # 置き換えなら、既存の権限を一時名へ写しておく
                        # （overwrite=False のときは上で「無い」と確かめた
                        # あとなので、引き継ぐ mode は無い）
                        try:
                            self._carry_over_mode(remote_path, tmp_remote)
                        except TimeoutError:   # socket.timeout の別名
                            # 使えないチャンネルで改名へ進まない。転送した
                            # 内容は一時名に残し、抜けてから接続を畳む
                            # （ロックの中では畳めない。畳むのは finally）
                            keep_tmp[0] = True
                            probe_timed_out[0] = True
                            timed_out_note[0] = (
                                "（置き換えていません。転送した内容は一時名 %s に"
                                "残っています）" % tmp_remote)
                            return
                    # 全部送れてから最終名へ。posix_rename（OpenSSH 拡張）は
                    # 既存を上書きできるので、上書きの確認を得ている送信だけが
                    # 使う。確認を経ていない送信は、既存があれば失敗する
                    # ふつうの rename を使う（STAT を実装しない機器では送る
                    # 直前の確認も転送後の再確認も「無い」と読むので、既存を
                    # 潰さないための最後の砦がこの失敗になる）。posix_rename
                    # の無いサーバでは、まず rename を試し、既存があって失敗
                    # したときだけ消してからもう一度 rename する（先に消すと、
                    # rename に失敗した瞬間に元が消える）
                    try:
                        if overwrite:
                            self.sftp_client.posix_rename(tmp_remote, remote_path)
                        else:
                            self.sftp_client.rename(tmp_remote, remote_path)
                    except TimeoutError:      # socket.timeout の別名
                        # 期限切れのあとは要求と応答がずれたままで、この
                        # チャンネルはもう使えない。送る前の確認や権限の
                        # 引き継ぎと同じく、抜けてから接続を畳んで知らせる
                        # （ロックの中では畳めない。畳むのは finally）
                        keep_tmp[0] = True
                        probe_timed_out[0] = True
                        timed_out_note[0] = "（%s）" % unknown_outcome_note()
                        return
                    except (AttributeError, IOError) as first_error:
                        if not overwrite and self._channel_closed():
                            # 機器が SFTP のチャンネルを閉じていた。閉じた
                            # チャンネルの OSError('Socket is closed') は送る前に
                            # 上がるので、改名の要求は届いていない。「既にある」と
                            # 推して上書きへ誘わず、閉じたことを伝えて畳む
                            keep_tmp[0] = True
                            raise _DroppedConnection(
                                "リモートの '%s' へ置き換える前に SFTP のチャンネルが"
                                "閉じられました。最終名には触れていません。転送した"
                                "内容は機器の一時名 %s に残っています: %s"
                                % (remote_name, tmp_remote,
                                   str(first_error) or first_error.__class__.__name__))
                        if not overwrite:
                            # 非 posix の rename が断る理由の筆頭は
                            # 「既にある」。上書きの確認を経ていない送信で
                            # その失敗から最終名を消しにいくと、既存を
                            # 潰さないための安全網を自分で外すことになる。
                            # 最終名には触れず、一時名に残して知らせる
                            keep_tmp[0] = True
                            raise IOError(
                                "リモートの '%s' へ置き換えられませんでした"
                                "（既にある可能性があります）。上書きの確認を経て"
                                "いないので最終名には触れていません。転送した内容は"
                                "機器の一時名 %s に残っています。上書きしてよければ"
                                "一覧を更新してからやり直してください: %s"
                                # paramiko は message の無い応答でも読み進むので、
                                # str が空の IOError が届く。そのまま連結すると
                                # 理由の無い「: 」で終わる
                                % (remote_name, tmp_remote,
                                   str(first_error) or first_error.__class__.__name__))
                        # posix_rename の無いサーバ。ふつうの rename を試す
                        try:
                            self.sftp_client.rename(tmp_remote, remote_path)
                        except TimeoutError:
                            # 1 本目と同じ。畳むのは finally
                            keep_tmp[0] = True
                            probe_timed_out[0] = True
                            timed_out_note[0] = "（%s）" % unknown_outcome_note()
                            return
                        except IOError:
                            # remove が断られたら最終名は残っている。消えたと
                            # 伝えてよいのは remove が成功したときだけ
                            final_removed = False
                            try:
                                self.sftp_client.remove(remote_path)
                                final_removed = True
                            except TimeoutError:   # socket.timeout の別名
                                # IOError の仲間なので先に受ける。消せたかは
                                # 分からず、チャンネルも以後使えない。2 本目の
                                # rename へ進まず、抜けてから接続を畳む
                                keep_tmp[0] = True
                                probe_timed_out[0] = True
                                timed_out_note[0] = (
                                    "（最終名を消せたか確かめられませんでした。"
                                    "転送した内容は一時名 %s に残っています）"
                                    % tmp_remote)
                                return
                            except Exception:
                                # paramiko は OSError の仲間でない例外も上げる
                                # （EOFError / SFTPError / SSHException）。
                                # IOError だけ見ていると、外側の except へ
                                # 落ちて 2 本目の rename にも進めない
                                pass
                            try:
                                self.sftp_client.rename(tmp_remote, remote_path)
                            except TimeoutError:
                                # 1本目・2本目と同じ。機器側では置き換わって
                                # いて応答だけが返らないことがあるので、
                                # 確定した失敗として報告せず、使えなくなった
                                # チャンネルは抜けてから畳む
                                keep_tmp[0] = True
                                probe_timed_out[0] = True
                                timed_out_note[0] = "（%s）" % unknown_outcome_note(
                                    final_removed=final_removed)
                                return
                            except IOError as e:
                                # 機器が答えた失敗。改名は行われていないと
                                # 分かるので、これまでどおり断定してよい。
                                # 復旧手順で最終名を消したあとなら、利用者が
                                # 元の設定の無事を誤解しないよう書き添える
                                keep_tmp[0] = True
                                gone = ("最終名は置き換えの手順で既に消してあります。"
                                        if final_removed else "")
                                raise IOError(
                                    "最終名への置き換えに失敗しました。" + gone +
                                    "転送済みの内容は"
                                    "機器の一時名 %s に残っています: %s"
                                    # paramiko は切断した読み取りで素の
                                    # EOFError() を上げる（str が空）。
                                    # そのまま連結すると「: 」で終わる
                                    % (tmp_remote, str(e) or e.__class__.__name__))
                            except Exception as e:
                                # 切断・壊れた応答（EOFError / SFTPError /
                                # SSHException）。改名の要求は届いていて応答
                                # だけが返らなかったのなら、最終名には新しい
                                # 内容があり一時名は無い。それを「失敗した」
                                # 「写しは一時名にある」と断定すると、利用者は
                                # 両方失ったと読んで無用な復旧へ向かう。
                                # 期限切れの枝と同じく、確かめ方だけを伝える
                                raise unknown_outcome_error(
                                    e, final_removed=final_removed)
                        except Exception as e:
                            # 2 本目の rename が、機器の答えた失敗ではなく
                            # 接続の切断や壊れた応答で落ちた。置き換わったかは
                            # 分からないので、最終名を消してやり直す復旧手順へ
                            # は進まない
                            raise unknown_outcome_error(e)
                    except Exception as e:
                        # 1 本目（posix_rename / rename）が同じように落ちた。
                        # 代わりの rename へ進んでも同じチャンネルなので、
                        # 置き換わったか不明なまま一時名を残して知らせる
                        raise unknown_outcome_error(e)

                # 完了通知
                self.transfer_complete.emit(f"アップロード完了: {os.path.basename(local_path)}")
                
                # ディレクトリ一覧を更新
                self._refresh_listing()
                
            except Exception as e:
                # 送りかけの一時ファイルを機器に残さない（できる範囲で。切断後は
                # 消せず、機器側に .<名前>.netbelt-part が残る）。最終名のファイル
                # には触っていない。置き換えの途中で失敗した場合は、一時名が唯一の
                # 完全な写しなので消さない
                if not keep_tmp[0]:
                    try:
                        with self._sftp_lock:
                            if self.is_connected and self.sftp_client is not None:
                                self.sftp_client.remove(tmp_remote)
                    except _UNUSABLE_CHANNEL_ERRORS as cleanup_error:
                        # 後始末が期限切れ・切断（EOFError / SFTPError /
                        # SSHException）で落ちたなら、以後このチャンネルは
                        # 要求と応答がずれたまま使えない。元の失敗を伝えた
                        # うえで、期限切れの経路と同じように畳む（ロックの
                        # 中では畳めない。畳むのは finally）。ここで飲むと、
                        # 後始末が通った場合と出力が全く同じになり、切断を
                        # 観測したことがどこにも残らない
                        note = ("（送りかけの一時名 %s を片づけられませんでした）"
                                % tmp_remote)
                        if isinstance(e, TimeoutError) or _is_dropped_connection(e):
                            # 元の失敗そのもので接続が畳まれる。すぐ下の _fail が
                            # 既に切断まで伝えるので、印は立てない（立てると
                            # finally がもう一度 _fail を呼び、同じ文面と
                            # disconnected が 2 回出る）。死んだチャンネルでは
                            # put が期限切れなら後始末の remove も期限切れに
                            # なるので、この重なりは珍しくない。切断・壊れた
                            # 応答でも _fail は畳むので（利用者の決定
                            # 2026-09-20）、同じ重なりが起きる
                            cleanup_note[0] = note
                        else:
                            # 元の失敗は機器が答えた通常のもの。その文面を
                            # 先に出し、畳む理由は後始末で観測したほうで伝える
                            probe_timed_out[0] = True
                            timed_out_note[0] = note
                            fold_error[0] = cleanup_error
                    except Exception:
                        pass
                self._fail("アップロードエラー" + cleanup_note[0], e)
            finally:
                # ロックの外。理由を出して接続を畳むのは _fail に任せる
                if probe_timed_out[0]:
                    self._fail("アップロードエラー" + timed_out_note[0],
                               fold_error[0] or TimeoutError())
        
        # バックグラウンドスレッドで実行
        threading.Thread(target=upload_thread, daemon=True).start()
    
    # 進行中のダウンロードの保存先（_download_target_key の鍵）。機器ごとに
    # マネージャは別なので、インスタンスをまたいでプロセス全体で共有する
    _download_targets = set()
    _download_targets_lock = threading.Lock()

    @staticmethod
    def _download_target_key(local_path: str) -> str:
        """保存先を比べるための鍵。realpath で短縮名（8.3 形式）を解き、
        normcase で大文字小文字と区切り文字の違いをならす（まだ無い
        ファイルでも、あるところまでのフォルダは解かれる）"""
        return os.path.normcase(os.path.realpath(local_path))

    @classmethod
    def _release_download_target(cls, key: str):
        """保存先の予約を外す（何度呼んでもよい）"""
        with cls._download_targets_lock:
            cls._download_targets.discard(key)

    def download_file(self, remote_path: str, local_path: str,
                      overwrite: Optional[bool] = None):
        """
        ファイルをダウンロード（バックグラウンド）
        
        Args:
            remote_path: リモートファイルパス
            local_path: ローカルファイルパス
            overwrite: 利用者が保存先の上書きを承認したか。True なら既存を
                置き換え、False なら保存先があれば置き換えずに断る（呼ぶ前の
                確認のあとに外で作られた保存先も含む）。None なら下のとおり
                呼ばれた時点の有無から推し量る（パネルは必ず明示して渡す）

        同じ保存先へのダウンロードが進行中（順番待ちを含む）なら、断って
        何もしない。保存ダイアログの上書き確認はその時点で有るものしか
        見ないので、まだ無い同じ保存先へ 2 件落とすと、後から終わった方の
        置き換えで先の方が確認なしに消える。予約は転送が終わったとき
        （成功・失敗・中断）に外す。

        予約が見るのは同一プロセスの SFTP ダウンロード同士だけなので、
        別アプリ・別プロセスの書き込みは素通りする。そこで、呼ばれた時点
        （GUI スレッド、保存ダイアログの直後）で保存先の有無も控える。
        無ければ上書きは承認されていないので、最後の確定を os.replace では
        なく os.rename で行う。Windows の os.rename は宛先があると
        FileExistsError（WinError 183）で断り、宛先の中身には触れない。
        """
        if not self.is_connected or not self.sftp_client:
            self.error_occurred.emit("SFTP接続がありません")
            return
        
        # 上書きが承認されたか。渡されなければ、保存ダイアログが確認した
        # かどうかを呼ばれた時点の有無から推し量る（確認のあと、ここまでに
        # 外で作られた保存先は承認済みと読んでしまうので、明示が望ましい）
        overwrite_granted = (os.path.exists(local_path) if overwrite is None
                             else bool(overwrite))

        target_key = self._download_target_key(local_path)
        with self._download_targets_lock:
            busy = target_key in self._download_targets
            if not busy:
                self._download_targets.add(target_key)
        if busy:
            self.error_occurred.emit(
                "同じ保存先へのダウンロードが進行中です。終わってからやり直すか、"
                f"別の保存先を選んでください: {local_path}")
            return

        # 最終の保存先へ直接書かない。paramiko の get() はリモートを読む前に
        # ローカルを 'wb' で開くので、リモート側で消えていただけでも既存の
        # 正常なバックアップが 0 バイトになり、途中で切れれば部分ファイルが
        # 本来の名前で残る。同じディレクトリの一時名へ落として置き換える
        # 一時名はダウンロードごとに一意にする（同じ保存先へ続けて落とすと、
        # 同じ一時名の取り合いで片方が誤って失敗する）
        import tempfile
        try:
            # 名前 + '.' + mkstemp の乱数 8 文字 + '.netbelt-part'。
            # 名前以外の長さを先に数えて、元の名前をそのぶん切り詰める
            fd, tmp_local = tempfile.mkstemp(
                prefix=self._fit_tmp_basename(
                    os.path.basename(local_path),
                    len(".") + 8 + len(".netbelt-part")) + ".",
                suffix=".netbelt-part",
                dir=os.path.dirname(os.path.abspath(local_path)))
            os.close(fd)
        except OSError as e:
            # 始まらなかったので予約も外す
            self._release_download_target(target_key)
            # ここは GUI スレッド。例外を上げるとスロットの外へ抜けるので、
            # 転送の失敗と同じ経路で知らせる
            self.error_occurred.emit(f"ダウンロードエラー: {str(e)}")
            return

        # 置き換えを断ったときは、落とした内容が一時名にしか無いので消さない
        keep_tmp = [False]

        def download_thread():
            try:
                # ダウンロード実行
                def progress_callback(transferred_bytes, total_bytes):
                    """転送進捗コールバック"""
                    self.transfer_progress.emit(transferred_bytes, total_bytes)
                
                with self._sftp_lock:
                    # 待っているあいだに切断されたかもしれない。取得前の
                    # 確認だけでは足りない（起きたら None を触ることになる）。
                    # ここで黙って return すると、起動前に作った一時ファイルが
                    # 保存先のディレクトリに 0 バイトで残り、しかも利用者には
                    # 何も起きない。後始末と通知のある経路へ寄せる
                    if not self.is_connected or self.sftp_client is None:
                        raise IOError("SFTP接続がありません")
                    # 上限の引数は paramiko の get() のもの。実物でない
                    # クライアントには渡さない
                    cap = ({"max_concurrent_prefetch_requests":
                            self._PREFETCH_REQUESTS}
                           if isinstance(self.sftp_client, paramiko.SFTPClient)
                           else {})
                    self.sftp_client.get(remote_path, tmp_local,
                                         callback=progress_callback, **cap)

                # 全部落とせてから最終名へ（同じディレクトリなので原子的）
                try:
                    if overwrite_granted:
                        os.replace(tmp_local, local_path)
                    else:
                        # 呼ばれた時点では無かった＝上書きは承認されていない。
                        # 転送しているあいだに外から作られていたら置き換えない
                        os.rename(tmp_local, local_path)
                except OSError as replace_error:
                    # 落とした内容は一時名にしか無いので消さない（保存先を
                    # 別のプロセスが開いている・読み取り専用、などで断られる）
                    keep_tmp[0] = True
                    if (not overwrite_granted
                            and isinstance(replace_error, FileExistsError)):
                        raise OSError(
                            "転送しているあいだに保存先 '%s' が作られました。"
                            "上書きの確認を経ていないので置き換えていません。"
                            "落とした内容は %s に残っています"
                            % (os.path.basename(local_path), tmp_local))
                    # 一時名ごと消えていたら（隔離・掃除、保存先のフォルダが
                    # 見えなくなった、など）残っているとは言わない
                    if os.path.exists(tmp_local):
                        where = "落とした内容は %s に残っています" % tmp_local
                    else:
                        where = ("落とした内容（一時名 %s）も見つかりません。"
                                 "落とし直してください" % tmp_local)
                    raise OSError(
                        "保存先 '%s' へ置き換えられませんでした（%s）。%s"
                        % (os.path.basename(local_path),
                           replace_error.strerror or replace_error, where))
                # 予約は通知より先に外す（完了を見てすぐ落とし直しても断られない）
                self._release_download_target(target_key)
                # 完了通知
                # リモートの区切りは / だけ（os.path は \ でも切る）
                self.transfer_complete.emit(f"ダウンロード完了: {posixpath.basename(remote_path)}")
                
            except Exception as e:
                # 失敗した転送の残骸を消す。既存の保存先には触っていない。
                # 置き換えを断った場合は、落とした内容がここにしか無い
                if not keep_tmp[0]:
                    try:
                        os.remove(tmp_local)
                    except OSError:
                        pass
                self._release_download_target(target_key)
                self._fail("ダウンロードエラー", e)
        
        # バックグラウンドスレッドで実行
        threading.Thread(target=download_thread, daemon=True).start()
    
    def create_directory(self, path: str):
        """
        ディレクトリを作成
        
        Args:
            path: ディレクトリパス
        """
        if not self.is_connected or not self.sftp_client:
            self.error_occurred.emit("SFTP接続がありません")
            return
        
        if not self._acquire_for_gui("ディレクトリ作成"):
            return
        err = None
        try:
            self.sftp_client.mkdir(path)
        except Exception as e:
            err = e
        finally:
            self._sftp_lock.release()
        # 通知はロックを離してから（_fail が切断するときロックを取る）
        if err is not None:
            self._fail("ディレクトリ作成エラー", err)
            return
        self.transfer_complete.emit(f"ディレクトリ作成: {posixpath.basename(path)}")
        # ディレクトリ一覧を更新（ロックを離してから）
        self._refresh_listing()
    
    def delete_item(self, path: str, is_dir: bool = False):
        """
        ファイルまたはディレクトリを削除
        
        Args:
            path: ファイル/ディレクトリパス
            is_dir: 本物のディレクトリの場合True（rmdir を使う）。ディレクトリ
                へのシンボリックリンクは False で渡すこと。rmdir はリンクに
                対して ENOTDIR で必ず失敗し、リンクを消せなくなる。一覧の
                is_dir は追跡先で決まるので、そのままは渡せない
        """
        if not self.is_connected or not self.sftp_client:
            self.error_occurred.emit("SFTP接続がありません")
            return
        
        if not self._acquire_for_gui("削除"):
            return
        err = None
        try:
            if is_dir:
                self.sftp_client.rmdir(path)
            else:
                self.sftp_client.remove(path)
        except Exception as e:
            err = e
        finally:
            self._sftp_lock.release()
        if err is not None:
            self._fail("削除エラー", err)
            return
        self.transfer_complete.emit(f"削除完了: {posixpath.basename(path)}")
        # ディレクトリ一覧を更新（ロックを離してから）
        self._refresh_listing()
    
    def rename_item(self, old_path: str, new_path: str):
        """
        ファイル/ディレクトリ名を変更
        
        Args:
            old_path: 元のパス
            new_path: 新しいパス
        """
        if not self.is_connected or not self.sftp_client:
            self.error_occurred.emit("SFTP接続がありません")
            return
        
        if not self._acquire_for_gui("名前変更"):
            return
        err = None
        try:
            self.sftp_client.rename(old_path, new_path)
        except Exception as e:
            err = e
        finally:
            self._sftp_lock.release()
        if err is not None:
            self._fail("名前変更エラー", err)
            return
        self.transfer_complete.emit(f"名前変更完了: {posixpath.basename(new_path)}")
        # ディレクトリ一覧を更新（ロックを離してから）
        self._refresh_listing()
    
    def change_permissions(self, path: str, mode: int):
        """
        パーミッションを変更
        
        Args:
            path: ファイル/ディレクトリパス
            mode: パーミッション（8進数、例: 0o755）
        """
        if not self.is_connected or not self.sftp_client:
            self.error_occurred.emit("SFTP接続がありません")
            return
        
        if not self._acquire_for_gui("パーミッション変更"):
            return
        err = None
        try:
            self.sftp_client.chmod(path, mode)
        except Exception as e:
            err = e
        finally:
            self._sftp_lock.release()
        if err is not None:
            self._fail("パーミッション変更エラー", err)
            return
        self.transfer_complete.emit(f"パーミッション変更完了: {posixpath.basename(path)}")
        # ディレクトリ一覧を更新（ロックを離してから）
        self._refresh_listing()

    def inspect_link_target(self, path: str):
        """シンボリックリンクの先の mode と名前を読む（GUI スレッドから呼ぶ）

        一覧の mode はリンク自身（lstat 相当、多くは 0777）だが、chmod は
        リンクをたどって先へ効く。それを権限変更の初期値にすると、何も
        変えずに OK しただけでリンク先が 0777 になる。初期値に使うために
        stat でたどり直し、ダイアログに出す名前を readlink で読む。

        Returns:
            (mode, リンク先の名前)。名前を読めない機器では名前が None。
            リンク先を読めない（壊れたリンク・権限が無い）、転送中、
            未接続のときは None で、理由は error_occurred で通知済み
        """
        if not self.is_connected or not self.sftp_client:
            self.error_occurred.emit("SFTP接続がありません")
            return None
        if not self._acquire_for_gui("パーミッション変更"):
            return None
        err = mode = target = None
        try:
            mode = getattr(self.sftp_client.stat(path), "st_mode", None)
            try:
                target = self.sftp_client.readlink(path)
            except _UNUSABLE_CHANNEL_ERRORS:
                # 期限切れも切断・壊れた応答も、以後このチャンネルは
                # 使えない（利用者の決定 2026-09-20）。名前が読めなかった
                # だけとして進むと、リンク先なしのダイアログが開いたうえに
                # 接続中の表示が残る
                raise
            except Exception:
                # 機器が SFTP のチャンネルだけを閉じていたら
                # （OSError('Socket is closed')）、名前が読めなかったのでは
                # なく以後使えない印。上の枝と同じく外へ出す
                if self._channel_closed():
                    raise
                # 名前が読めなくても、権限は読めている
        except Exception as e:
            err = e
        finally:
            self._sftp_lock.release()
        # 通知はロックを離してから（_fail が切断するときロックを取る）。
        # チャンネルが閉じていた失敗は「リンク先を読めない」ではなく、
        # 切断として畳む（利用者の決定 2026-09-23）
        if isinstance(err, _UNUSABLE_CHANNEL_ERRORS) or (
                err is not None and self._channel_closed()):
            # 理由の整形（空の str を型名にする・末尾のコロンを落とす）も
            # 切断の文面も _fail が持っている
            self._fail("リンク先の確認エラー", err)
            return None
        if err is not None or not isinstance(mode, int):
            why = (str(err) or err.__class__.__name__) if err is not None \
                else "権限が返されませんでした"
            self.error_occurred.emit(
                f"'{posixpath.basename(path)}' のリンク先を読めないため、"
                f"パーミッションを変更できません（{why}）")
            return None
        return mode, target

    def get_current_path(self) -> str:
        """
        現在のディレクトリパスを取得
        
        Returns:
            str: 現在のディレクトリパス
        """
        return self.current_path
    
    def change_directory(self, path: str):
        """
        ディレクトリを変更（機器への問い合わせはバックグラウンド）

        normalize（REALPATH）を GUI スレッドで待つと、機器の応答 1 往復
        （黙る機器では CHANNEL_TIMEOUT_SECONDS）のあいだアプリ全体が固まる。
        ロックは今どおり GUI スレッドで取り（転送中なら 0.5 秒で断る）、
        取れたロックを持ったまま normalize だけを使い捨てのスレッドで行う。
        そのスレッドでロックを取り直すと、あとから頼まれた自動更新が先に
        取れて、移動を待たずに場所を選ぶ（移動と自動更新の順序が崩れる）。
        
        Args:
            path: 移動先ディレクトリパス
        """
        if not self.is_connected or not self.sftp_client:
            self.error_occurred.emit("SFTP接続がありません")
            return
        
        if not self._acquire_for_gui("ディレクトリ移動"):
            return
        client = self.sftp_client

        def move_thread():
            err = None
            try:
                # パスを正規化
                normalized_path = client.normalize(path)
                # 待つあいだに畳まれていたら頼まない（頼んでも「SFTP接続が
                # ありません」が出るだけ）。一覧の控えはロックを放す前に置く。
                # 放してからだと、ロックを待っていた自動更新が古い場所を選ぶ
                if self.is_connected and self.sftp_client is client:
                    # ディレクトリ一覧を取得（これによりパスの存在も確認）
                    self.list_directory(normalized_path)
            except Exception as e:
                err = e
            finally:
                self._sftp_lock.release()
            # 通知はロックを離してから（_fail が切断するときロックを取る）。
            # 畳まれたあとの失敗は知らせない。畳んだ側が知らせ済みで、
            # 期限切れなら切断の知らせが 2 回になる
            if err is not None and self.is_connected and self.sftp_client is client:
                self._fail("ディレクトリ変更エラー", err)

        try:
            threading.Thread(target=move_thread, daemon=True).start()
        except RuntimeError as e:
            # スレッドを作れない。ロックを持ったまま戻ると、以後の操作が
            # すべて「転送中」で断られる
            self._sftp_lock.release()
            self._fail("ディレクトリ変更エラー", e)
    
    def get_parent_directory(self) -> str:
        """
        親ディレクトリのパスを取得
        
        リモートのパスは POSIX なので posixpath で切る。os.path は
        Windows では ntpath になり、バックスラッシュを含む名前
        （Unix では合法）を区切りと読んで、'/a\\b' の親を '/a' という
        実在する別のディレクトリにしてしまう。

        Returns:
            str: 親ディレクトリパス
        """
        if self.current_path == "/":
            return "/"
        # 相対パスの親は空文字になる。そのまま change_directory へ渡すと
        # 意味のない要求になるので、ルートへ丸める
        return posixpath.dirname(self.current_path) or "/"
    
    @staticmethod
    def _is_directory(mode: int) -> bool:
        """
        モードからディレクトリかどうかを判定
        
        Args:
            mode: ファイルモード。サーバが permissions を返さなければ None

        Returns:
            bool: ディレクトリの場合True。モードが不明ならファイル扱い
        """
        import stat
        # SFTP v3 の permissions は省略可能。None を S_ISDIR に渡すと
        # TypeError で一覧全体が失敗し、正常な項目まで画面から消える
        if mode is None:
            return False
        return stat.S_ISDIR(mode)
    
    @staticmethod
    def _format_permissions(mode: int) -> str:
        """
        パーミッションを文字列形式に変換（例: -rwxr-xr-x、drwxrwxrwt）

        setuid / setgid / sticky は、ls と同じく実行ビットの位置へ
        s / t（実行ビットが無ければ S / T）として重ねる。9 文字の
        rwx だけを組み立てると、sticky 付きのディレクトリが普通の 777 に
        見え、利用者は落としたことに気づけない。

        Args:
            mode: ファイルモード。サーバが permissions を返さなければ None

        Returns:
            str: パーミッション文字列。モードが不明なら None（表示側が
                「不明」と出す。'---------' にすると権限の無いファイルと
                区別がつかない）
        """
        import stat

        if mode is None:
            return None

        # ファイルタイプ
        if stat.S_ISDIR(mode):
            perm_str = 'd'
        elif stat.S_ISLNK(mode):
            perm_str = 'l'
        else:
            perm_str = '-'
        
        def exec_char(executable, special, letter):
            """実行ビットの桁を ls と同じ 1 文字にする

            特殊ビットが立っていれば letter（実行ビットが無ければ大文字）、
            立っていなければ従来どおり 'x' / '-'
            """
            if special:
                return letter if executable else letter.upper()
            return 'x' if executable else '-'

        # オーナー権限（実行の桁に setuid）
        perm_str += 'r' if mode & stat.S_IRUSR else '-'
        perm_str += 'w' if mode & stat.S_IWUSR else '-'
        perm_str += exec_char(mode & stat.S_IXUSR, mode & stat.S_ISUID, 's')

        # グループ権限（実行の桁に setgid）
        perm_str += 'r' if mode & stat.S_IRGRP else '-'
        perm_str += 'w' if mode & stat.S_IWGRP else '-'
        perm_str += exec_char(mode & stat.S_IXGRP, mode & stat.S_ISGID, 's')

        # その他権限（実行の桁に sticky）
        perm_str += 'r' if mode & stat.S_IROTH else '-'
        perm_str += 'w' if mode & stat.S_IWOTH else '-'
        perm_str += exec_char(mode & stat.S_IXOTH, mode & stat.S_ISVTX, 't')

        return perm_str