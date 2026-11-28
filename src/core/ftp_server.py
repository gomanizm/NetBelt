"""FTP サーバー（pyftpdlib ラッパ）。UI 通知は Qt シグナル。"""
import errno
import logging
import os
import socket
import threading
import time

from PyQt6.QtCore import QObject, pyqtSignal
from pyftpdlib.authorizers import DummyAuthorizer
from pyftpdlib.exceptions import _RetryError
from pyftpdlib.filesystems import AbstractedFS
from pyftpdlib.handlers import FTPHandler, DTPHandler
from pyftpdlib.servers import FTPServer as _PyFTPServer
from pyftpdlib.ioloop import IOLoop as _PyIOLoop
from pyftpdlib.ioloop import _ERRNOS_DISCONNECTED, _ERRNOS_RETRY
from pyftpdlib.log import logger as _ftp_logger

from .crypto import PasswordCrypto
from .safe_names import check_relative_path
from .sockets import set_exclusive_bind

_log = logging.getLogger(__name__)

# 復号できずに暗号文のまま残ったパスワードを渡されたときの通知文。
# 暗号文そのものは含めない（画面・ログに出さない）。
UNDECRYPTABLE_PASSWORD_MESSAGE = (
    "保存されたパスワードを復号できないため、サーバーを起動しません。"
    "別の Windows アカウント/PC で保存された設定の可能性があります。"
    "パスワードを入力し直してください")

# 停止時の join が上限で諦めたとき、ソケットを閉じるのは待受スレッド自身
# なのでポートは掴まれたままになる。その状態での起動を断る理由の文言。
PREVIOUS_STOP_INCOMPLETE_MESSAGE = (
    "前回の停止が完了していません（待受スレッドが終了しておらず、"
    "ポートが解放されていない可能性があります）。"
    "しばらく待ってからもう一度お試しください")

# データ接続の TCP keepalive。この秒数黙ったら、この間隔で相手を確かめる
# （Windows は 10 回で諦めて切る）。SFTP の keepalive_seconds と揃える
DATA_KEEPALIVE_SECONDS = 30
DATA_KEEPALIVE_INTERVAL_SECONDS = 5


def _enable_keepalive(sock):
    """データ接続に TCP keepalive を掛ける。掛けられない環境では何もしない。"""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hasattr(socket, "SIO_KEEPALIVE_VALS"):
            sock.ioctl(socket.SIO_KEEPALIVE_VALS,
                       (1, DATA_KEEPALIVE_SECONDS * 1000,
                        DATA_KEEPALIVE_INTERVAL_SECONDS * 1000))
    except (AttributeError, OSError, ValueError):
        pass


# 受信中のデータ接続の recv が返したとき、相手が消えた（転送は未完了）と
# みなすエラー。keepalive の確かめが尽きたときに返るのは ETIMEDOUT などの
# どれか（OS による。localhost では作れないので、どれが返るかは確かめていない）。
# RST（ECONNRESET）も、届いた時刻によらず含める。Windows は読み終えていない
# 受信データを RST の到着で捨てるので、データの直後の RST でも、0 バイトや
# 途中までのファイルになりうる（実測）。vsftpd も受信中の読み取りエラーは 426。
# 中身が揃っていても RST で終われば未完了になるが、ストリームモードの終わりは
# データ接続の閉じ方でしか示されず、ほかに揃ったかを確かめる手段が無い
_DATA_LOST_ERRNOS = frozenset(
    getattr(errno, name) for name in
    ("ETIMEDOUT", "ENOTCONN", "ECONNABORTED", "ENETRESET", "ECONNRESET")
    if hasattr(errno, name))


class _NoPassivePort(Exception):
    """パッシブの範囲に待ち受けられる番号が無い（_RangePassiveDTP が投げる）"""


class _RangePassiveDTP(FTPHandler.passive_dtp):
    """PASV / EPSV の待ち受け。パッシブの範囲の番号でしか待ち受けない。

    pyftpdlib 2.2.0 の PassiveDTP は、範囲の番号を無作為な順に bind する。最後に
    試した番号が使用中（EADDRINUSE）だと、黙って OS に任せた番号（範囲の外。
    ファイアウォールで許可した範囲からも外れる）で待ち受ける。最後に試した番号が
    断られた（WSAEACCES。ほかのアプリの排他の待ち受けなど）ときは、bind しない
    まま listen へ進んで例外になり、制御接続ごと切れる（どちらも実測）。
    待ち受ける直前に番号を確かめ、範囲の外（bind していないときを含む）なら
    閉じて _NoPassivePort を投げる（_Handler._make_epasv が 425 で断る）。
    範囲を指定しない（None）ときは pyftpdlib のまま（start() は必ず範囲を渡す）
    """

    def listen(self, num):
        ports = self.cmd_channel.passive_ports
        try:
            port = self.socket.getsockname()[1]
        except OSError:     # bind していない（Windows は WSAEINVAL）
            port = None
        if ports is not None and port not in ports:
            self.close()    # ioloop への登録も外す
            raise _NoPassivePort()
        super().listen(num)


class _SafeNamesFS(AbstractedFS):
    """Windows で別の実体に化ける名前（core.safe_names）をルート拘束で断るファイルシステム。

    pyftpdlib の validpath は realpath と接頭辞の比較だけで、NUL・`name:stream`・
    末尾のドットや空白をルート配下として通す。pyftpdlib はパスを取るコマンド
    （STOR / APPE / RETR / DELE / RNFR / RNTO / MKD / RMD / SIZE / MDTM / CWD /
    一覧など）をすべてここで確かめ、False なら 550 で断る（STOU は _Handler が呼ぶ）
    """

    _display_only = False

    def validpath(self, path):
        if not super().validpath(path):
            return False
        if self._display_only:
            return True
        root = os.path.normpath(self.root)
        path = os.path.normpath(path)
        if os.path.normcase(path[:len(root)]) == os.path.normcase(root):
            rel = path[len(root):]
        else:
            rel = os.path.basename(path)
        try:
            check_relative_path(rel)
        except ValueError as e:
            notify = getattr(self.cmd_channel, "on_unsafe_name", None)
            if notify is not None:
                notify(self.fs2ftp(path), e)
            return False
        return True

    def fs2ftp(self, fspath):
        # 表示用の変換では名前を断らない（False だと "/" に化け、断った名前が
        # ログにも応答にも出なくなる）
        self._display_only = True
        try:
            return super().fs2ftp(fspath)
        finally:
            self._display_only = False


class _ExclusiveFTPServer(_PyFTPServer):
    """制御の待ち受けを排他（SO_EXCLUSIVEADDRUSE）にした pyftpdlib の FTPServer。

    pyftpdlib の待ち受けは排他でなく、Windows では同じ PC の同じユーザーの
    ほかのソケットが特定アドレス（127.0.0.1 や LAN の IP）の同じ番号へ bind でき
    （別のユーザーの bind は今の形でも OS が断る）、その宛先への
    制御接続はそちらへ届く。PASV の待ち受けもその一つで、制御ポートが
    パッシブの範囲に入ると、後から来た制御接続をデータ接続として受け付けた
    （実測。今は start() が範囲から制御ポートを除くので、PASV はこの形にならない）。
    ほかの受信機能（SFTP / TFTP / Syslog / SNMP Trap）と同じく排他にすると、
    その bind は断られる。
    排他の設定は bind の前でないと効かない。
    pyftpdlib は bind の直前に set_reuse_addr() を呼ぶ（Windows では何も
    しない形に上書きされている）ので、そこで掛ける
    """

    def set_reuse_addr(self):
        super().set_reuse_addr()   # Windows 以外の SO_REUSEADDR はそのまま
        set_exclusive_bind(self.socket)

    def _map_len(self):
        # 認証に失敗した制御接続は auth_failed_timeout（3 秒）のあいだ
        # socket_map から外れる（ソケットは開いたまま）。数えないと、そのあいだに
        # 足された接続が max_cons を超えて受け付けられ、外れていた接続が戻ると
        # select の上限（Windows は 512 本）を超えて待ち受けが止まる。
        # 外れている分（ip_map の件数と socket_map の制御接続の件数の差）も数える。
        # ip_map は pyftpdlib の内部なので、無い・形が違うときは元の数え方に戻る
        count = super()._map_len()
        try:
            in_map = sum(1 for h in list(self.ioloop.socket_map.values())
                         if isinstance(h, FTPHandler))
            return count + max(0, len(self.ip_map) - in_map)
        except (AttributeError, TypeError):
            return count


class FTPServerManager(QObject):
    started = pyqtSignal()
    stopped = pyqtSignal()
    error_occurred = pyqtSignal(str)
    client_activity = pyqtSignal(str, str)      # ip, message
    # サイズは object で渡す。int だと C++ の 32bit int へ丸められ、
    # 2GiB 超の転送が例外も出さず小さい値や負値として表示される
    transfer_started = pyqtSignal(str, str, object, str)        # ip, filename, total, direction
    transfer_progress = pyqtSignal(str, str, object, object, str)  # ip, filename, done, total, direction
    transfer_complete = pyqtSignal(str, str, object, object, str)  # ip, filename, done, total, direction
    # 未完了で終わった転送（ABOR・接続断・停止）。TFTP と同じ口
    transfer_interrupted = pyqtSignal(str, str, str)            # ip, filename, direction
    # 待受スレッドが想定外の例外で止まった（server, 理由）。GUI スレッドで受ける
    _listener_failed = pyqtSignal(object, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._listener_failed.connect(self._on_listener_failed)
        self._server = None
        self._thread = None
        self._stop_event = threading.Event()
        self.is_running = False
        self.port = 0
        # (ip, path, direction) 単位の表示コアレス。機器が1回の copy で複数FTP接続を張っても
        # 論理転送1本=履歴1行にする（Cisco IOS は本転送前に接続→RETR→即切断のプローブを複数回行う）。
        # path は実ファイルのパス（省略時は filename）、値はその転送の表示名。basename で
        # 束ねると、別ディレクトリの同名ファイルの並行転送が1本にまとめられる
        self._tx = {}
        # 同じ鍵で持つ行の状態: 開始を届けた（shown）／配送待ちの上限で
        # 省いた（hidden）。_tx の値は表示名なので、そこへは混ぜられない
        self._tx_row = {}
        # 同じ鍵で持つ行の番号。行を作るたびに新しい番号を振る。捨てた転送の
        # 行を閉じるとき、それが自分の加わった行か（閉じられた後で別の接続が
        # 作り直した行でないか）を見分ける
        self._tx_ids = {}
        self._tx_next_id = 0
        # GUI へ渡したまま、まだ処理されていない通知の件数の上限。
        # 接続と切断のたびに 1 件出るので、認証の要らない相手が接続して即切断を
        # 繰り返すと、GUI が他の処理で塞がっている間に Qt の配送キューへ際限なく
        # 積み上がる（パネルのログの行数上限が効くのは配送の後）。TFTP の
        # protocol_event と同じく、超過中は数えるだけにして、はけた時点で
        # 省略した件数を 1 行だけ出す。数え違えないよう、この信号はすべて
        # 配送待ちに数えてから出す（_emit_activity と、省略件数の要約）。
        # 転送の通知（開始・進捗・完了・中断）も同じカウンタに数える。
        # 数えないと、機器が小さいファイルの RETR を連打するだけで、
        # 接続・切断と同じようにキューへ積み上がる
        self.max_pending_notices = 1000
        self._notice_lock = threading.Lock()
        self._pending_notices = 0
        self._dropped_notices = 0
        # 自分の信号を自分でも受ける。待受スレッドから emit した分はキュー経由で
        # GUI スレッドへ届くので、呼ばれたことが「GUI が 1 件処理した」の合図
        for signal in (self.client_activity, self.transfer_started,
                       self.transfer_progress, self.transfer_complete,
                       self.transfer_interrupted):
            signal.connect(self._on_notice_delivered)
        # 書き込み中の保存先の鍵（_upload_key）→ STOR を受けた制御接続。
        # 同じ保存先へ 2 本の STOR が同時に走ると、どちらも 226 で終わるのに
        # 中身が混ざる・片方が黙って消える（SFTP・TFTP と同じく後の方を断る）。
        # 読み書きするのは待受スレッド（ioloop）だけ
        self._uploads = {}

    @staticmethod
    def _upload_key(path):
        """保存先を比べるための鍵（SFTP・TFTP と同じく realpath → normcase）"""
        return os.path.normcase(os.path.realpath(path))

    def _reserve_upload(self, handler, path):
        """保存先を handler（制御接続）の STOR に予約する。

        Returns:
            None: 別の接続が書き込み中（断る）
            True: 新しく予約した（STOR が失敗したら外す）
            False: この接続が既に予約していた（外さない）
        """
        key = self._upload_key(path)
        holder = self._uploads.get(key)
        if holder is None:
            self._uploads[key] = handler
            return True
        return False if holder is handler else None

    def _release_uploads(self, handler, path=None):
        """handler の予約を外す。path を渡したらその保存先の分だけ。

        受信の完了・未完了では全部外す。データ接続は 1 本なので、その時点で
        まだ持っている他の予約は、後の STOR で pyftpdlib が手放した分だけ
        """
        key = None if path is None else self._upload_key(path)
        for k in [k for k, h in self._uploads.items()
                  if h is handler and (key is None or k == key)]:
            del self._uploads[k]

    def _take_notice(self, force=False, count_drop=True):
        """配送待ちを 1 件ぶん確保する。確保できたら True（呼び出し側が emit する）。

        上限に達している間は False。count_drop なら省略件数へ足す（進捗は
        次の進捗か完了で置き換わるので足さない）。force は上限を超えても
        確保する（開始を届けた転送の行を閉じる通知。捨てると行が残る）
        """
        with self._notice_lock:
            if not force and self._pending_notices >= self.max_pending_notices:
                if count_drop:
                    self._dropped_notices += 1
                return False
            self._pending_notices += 1
            return True

    def _take_closing_notice(self, row):
        """完了・中断を渡すかを決める。

        開始を届けた行を閉じる 1 件は必ず渡す。開始を省いた転送のものは
        渡さずに省略件数へ足し、配送待ちが 0 ならその場で要約を出す。行の
        無いもの（台帳に無い＝束ねた相手が先に閉じた）は上限の範囲でだけ渡す
        """
        if row == "shown":
            return self._take_notice(force=True)
        if row == "hidden":
            with self._notice_lock:
                self._dropped_notices += 1
                # 配送待ちが 0 だと、要約を出すきっかけ（次の配送）が来ない
                dropped = self._take_summary()
            self._emit_summary(dropped)
            return False
        return self._take_notice()

    def _emit_activity(self, ip, message):
        """client_activity を 1 件渡す。配送待ちが上限に達している間は数えるだけ。"""
        if self._take_notice():
            self.client_activity.emit(ip, message)

    def _take_summary(self):
        """配送待ちが 0 で省略件数があれば、要約の枠を取って件数を返す（無ければ 0）。

        _notice_lock の中で呼ぶ。要約の枠は取り出すのと同じ錠の中で取る。
        錠を離してから取ると、その隙に別スレッドが枠を埋めて要約ごと省かれ、
        件数が失われる
        """
        if self._pending_notices or not self._dropped_notices:
            return 0
        dropped, self._dropped_notices = self._dropped_notices, 0
        self._pending_notices += 1
        return dropped

    def _emit_summary(self, dropped):
        """_take_summary で枠を取った要約を出す（錠の外で呼ぶ）"""
        if dropped:
            self.client_activity.emit("", "表示が追いつかず %d 件の通知を省略しました" % dropped)

    def _on_notice_delivered(self, *_args):
        """GUI が通知を 1 件処理したので配送待ちを戻す（GUI スレッドで動く）"""
        with self._notice_lock:
            if self._pending_notices > 0:
                self._pending_notices -= 1
            dropped = self._take_summary()
        self._emit_summary(dropped)

    def _emit_started(self, ip, filename, total, direction, path=None, ftp_path=None):
        """開始を通知し、この転送の表示名を返す（束ねたときは既存の行の表示名）。

        接続側はこれを覚えて、後の進捗・完了・中断に display として渡す。
        束ねた接続の片方が先に終わると台帳の鍵が外れるので、残った接続の
        通知を basename に戻すと、別フォルダの同名ファイルの行へ付いてしまう
        """
        key = (ip, path or filename, direction)
        if key in self._tx:
            return self._tx[key]  # 既に行がある（機器の複数接続を1行に束ねる）
        # パネルは表示名で行を追跡する。同じ相手・同じ方向で別の場所の同名
        # ファイルが転送中なら、取り違えないようルートからのパスで見せる
        name = filename
        if ftp_path and name in [v for (i, _, d), v in list(self._tx.items())
                                 if i == ip and d == direction]:
            name = ftp_path
        self._tx[key] = name
        self._tx_next_id += 1
        self._tx_ids[key] = self._tx_next_id
        shown = self._take_notice()
        self._tx_row[key] = "shown" if shown else "hidden"
        if shown:
            self.transfer_started.emit(ip, name, int(total), direction)
        return name

    # 以下の display は、その接続が開始時に受け取った表示名（無ければ None）。
    # 台帳に鍵が無いときは basename より先にこれを使う
    def _emit_progress(self, ip, filename, done, total, direction, path=None,
                       display=None):
        key = (ip, path or filename, direction)
        name = self._tx.get(key, display or filename)
        # 開始を省いた転送の進捗は出さない（行が片側だけになる）。進捗は
        # 次の進捗か完了で置き換わるので、省略件数には数えない
        if self._tx_row.get(key) == "hidden":
            return
        if self._take_notice(count_drop=False):
            self.transfer_progress.emit(ip, name, int(done), int(total), direction)

    def _emit_complete(self, ip, filename, done, total, direction, path=None,
                       display=None):
        # 完了で解放し次の転送は新規行に
        key = (ip, path or filename, direction)
        name = self._tx.pop(key, display or filename)
        self._tx_ids.pop(key, None)
        if self._take_closing_notice(self._tx_row.pop(key, None)):
            self.transfer_complete.emit(ip, name, int(done), int(total), direction)

    def _emit_interrupted(self, ip, filename, direction, path=None, display=None):
        """未完了で終わった転送（ABOR・接続断・停止）を通知する。

        完了と同じく鍵を解放する。残したままにすると、進行中の表示が
        そのまま残り、同じファイルの再試行が開始として通知されない。
        """
        key = (ip, path or filename, direction)
        name = self._tx.pop(key, display or filename)
        self._tx_ids.pop(key, None)
        if self._take_closing_notice(self._tx_row.pop(key, None)):
            self.transfer_interrupted.emit(ip, name, direction)

    def _drop_uploads(self, handler, ip, keep=None):
        """handler の予約を keep（続いている受信の保存先）以外すべて外し、
        ip からのその保存先のアップロード行を中断で閉じる。閉じた行のパスを返す。

        待ち行列から捨てられた STOR の分。pyftpdlib は後の STOR で待ち行列を
        上書きするので、手元に残るのは最後の 1 件だけで、それより前の分は
        予約と行だけが残っている
        """
        keep_key = None if keep is None else self._upload_key(keep)
        keys = {k for k, h in self._uploads.items()
                if h is handler and k != keep_key}
        for k in keys:
            del self._uploads[k]
        closed = []
        if not keys:
            return closed
        for (i, path, d) in list(self._tx):
            if i == ip and d == "upload" and self._upload_key(path) in keys:
                self._emit_interrupted(ip, os.path.basename(path), "upload", path)
                closed.append(path)
        return closed

    # 匿名に与える権限。認証ユーザー用の "elradfmwMT" を使い回すと、
    # 資格情報なしでルート配下を上書き・削除・改名・フォルダ作成できる。
    # このパネルの主用途は `copy running-config ftp://…`、つまり機器が
    # コンフィグを置きに来る経路なので、書き込みを許す場合もそれに要る
    # 分だけにする（d 削除 / f 改名 / m フォルダ作成 / M chmod / T chmtime は不要）。
    ANON_PERM_READ = "elr"          # cd / 一覧 / 取得
    ANON_PERM_WRITE = "elrw"        # + 置く

    def start(self, port=21, root_dir="./ftp_root", username="",
              password="", anonymous=False, passive_ports=(50100, 50150),
              anonymous_write=False):
        if self.is_running:
            self.error_occurred.emit("サーバーは既に実行中です")
            return False
        # 前回の stop() で待受スレッドが抜けきらなかったときは、ソケットを
        # 閉じるのもそのスレッドなのでポートはまだ掴まれている。bind して
        # 原因の分からない失敗にする前に、もう一度だけ待つ
        if not self._await_previous_thread():
            self.error_occurred.emit(PREVIOUS_STOP_INCOMPLETE_MESSAGE)
            return False
        # 復号に失敗した値は "DPAPI:..." の暗号文のまま設定から渡ってくる。
        # それを認証パスワードとして登録すると、暗号文でログインできる一方で
        # 本来のパスワードは 530 になり、利用者には原因が分からない。
        # 判定は下の add_user と同じ条件（username と password が両方非空）に
        # 合わせる。匿名専用の構成ではパスワードは誰の資格情報にもならないので、
        # 古い暗号文が残っているだけで起動を断ると回帰になる
        if username and PasswordCrypto().is_encrypted(password):
            self.error_occurred.emit(UNDECRYPTABLE_PASSWORD_MESSAGE)
            return False
        import os
        try:
            os.makedirs(root_dir, exist_ok=True)
        except OSError as e:
            self.error_occurred.emit("ルートディレクトリの作成に失敗: %s" % e)
            return False
        # ファイアウォールは自動設定しない（3CDaemon 方式）。管理者昇格(UAC)を避けるため、
        # 制御21/passive の受信許可は Windows 標準の初回プロンプト／既存ルールに委ねる。
        self._emit_activity("", "ファイアウォール: 自動設定なし（Windowsの許可に委ねます）")

        try:
            authorizer = DummyAuthorizer()
            if username and password:
                # pyftpdlib はユーザー名 "anonymous" を特別扱いし、パスワードの
                # 照合を省略する（2.2.0 は厳密一致。大文字小文字の違いも紛らわしい
                # ので保守的に断る）。通常ユーザーとして登録すると「匿名を許可
                # しない」設定でも任意のパスワードで全権限が通ってしまう。
                # パスワードが空なら add_user は呼ばれず、権限を絞った匿名の
                # 経路だけが動くので、その組み合わせは断らない
                if username.strip().lower() == "anonymous":
                    self.error_occurred.emit(
                        "ユーザー名 anonymous は通常ユーザーとして登録できません"
                        "（パスワードが照合されません）。匿名を使う場合は「匿名を許可」を"
                        "有効にし、ユーザー名とパスワードは空にしてください")
                    return False
                authorizer.add_user(username, password, root_dir, perm="elradfmwMT")
            if anonymous:
                authorizer.add_anonymous(
                    root_dir,
                    perm=(self.ANON_PERM_WRITE if anonymous_write
                          else self.ANON_PERM_READ))
            if not authorizer.has_user(username) and not authorizer.has_user("anonymous"):
                self.error_occurred.emit("ユーザー名/パスワードを入力するか、匿名を許可してください")
                return False
        except ValueError as e:
            self.error_occurred.emit("FTP認証設定エラー: %s" % e)
            return False
        mgr = self

        class _ProgressDTP(DTPHandler):
            """データチャネルの送受信ごとに進捗を発火（TFTPと同じ見た目にするため）。"""
            def __init__(self, sock, cmd_channel):
                # 回線断などで黙って消えた書き手は、送るものの無いこちらの TCP
                # では気づけず、予約が無通信の期限（DTPHandler.timeout = 300 秒）
                # まで残って同じ名前へのアップロードを断り続けた。keepalive を
                # 送れば確かめが尽きたところで recv がエラーになり、下の recv が
                # 未完了として閉じて予約を外す。生きている相手は応答するだけ
                # なので、黙っている転送は切らない
                _enable_keepalive(sock)
                super().__init__(sock, cmd_channel)
            def recv(self, buffer_size):
                # pyftpdlib（ioloop.AsyncChat.recv）は ETIMEDOUT・ENOTCONN・
                # ECONNRESET など接続断のエラーを EOF と同じく扱い、受信中なら
                # 完了（226）にする。keepalive や RST で切れた書き手の途中までの
                # ファイルが完了と記録される（実測: エラーを差し込むと 226 と
                # 完了。送り切った直後の RST では 0 バイトのファイルが完了）ので、
                # 相手が消えたときは未完了（426）で閉じる。それ以外は pyftpdlib
                # と同じ扱い
                if not self.receive:
                    return super().recv(buffer_size)
                try:
                    data = self.socket.recv(buffer_size)
                except OSError as err:
                    if err.errno in _DATA_LOST_ERRNOS:
                        self._resp = ("426 Connection lost; transfer aborted.",
                                      _ftp_logger.info)
                        self.close()   # on_incomplete_file_received が予約を外す
                        return b""
                    if err.errno in _ERRNOS_DISCONNECTED:
                        self.handle_close()
                        return b""
                    if err.errno in _ERRNOS_RETRY:
                        raise _RetryError from err
                    raise
                if not data:
                    self.handle_close()   # 通常の EOF（完了）
                    return b""
                return data
            def send(self, data):
                result = super().send(data)
                try: self.cmd_channel._emit_tx_progress(self.get_transmitted_bytes())
                except Exception: pass
                return result
            def handle_read(self):
                super().handle_read()
                try: self.cmd_channel._emit_tx_progress(self.get_transmitted_bytes())
                except Exception: pass
            # ioloop が呼ぶのは handle_read_event。DTPHandler はクラス定義時に
            # handle_read_event = handle_read と別名を束縛しているので、上書き
            # した handle_read にも付け直さないと呼ばれず、STOR の進捗が出ない
            handle_read_event = handle_read

        class _Handler(FTPHandler):
            dtp_handler = _ProgressDTP
            passive_dtp = _RangePassiveDTP
            abstracted_fs = _SafeNamesFS
            # データ接続を使う転送コマンド
            _TRANSFER_COMMANDS = ("STOR", "APPE", "STOU", "RETR",
                                  "LIST", "NLST", "MLSD")

            def pre_process_command(self, line, cmd, arg):
                # REST の位置を 0 に戻すのは pyftpdlib の ftp_STOR / ftp_RETR の
                # 先頭だけ。権限で断る 550（ftp_* を呼ばずに戻る）や APPE / STOU
                # の 450 は位置を残し、次の REST 無しの STOR / RETR が途中から
                # 書く・返していた（実測）。REST は直後の転送コマンドにだけ効く
                # （RFC 959）ので、転送コマンドを終えたら結果によらず戻す。
                # データ接続を使う一覧（LIST / NLST / MLSD）も転送コマンドで、
                # pyftpdlib は位置を読まずに残す（REST → LIST の後の RETR が
                # 途中から返していた）。PASV・TYPE などは消費しない
                try:
                    return super().pre_process_command(line, cmd, arg)
                finally:
                    if cmd in self._TRANSFER_COMMANDS:
                        self._restart_position = 0

            def process_command(self, cmd, *args, **kwargs):
                # データ接続で転送が進んでいる間に次の転送コマンドを受けると、
                # pyftpdlib はそのデータ接続で 125 を返し、送受信するファイル
                # （file_obj）を途中で差し替える。先の転送の行が開始のまま残り
                # （取り切った RETR も完了にならず、同じ名前の取り直しが束ねられて
                # 開始が出ない）、STOR は受けた中身が 2 つのファイルに分かれて
                # 完了は後の名前だけになっていた（実測）。転送中は断る。張った
                # だけで待っているデータ接続（cmd が None）は今までどおり使える
                dc = self.data_channel
                if (cmd in self._TRANSFER_COMMANDS and not self._closed
                        and dc is not None and dc.cmd is not None):
                    arg = args[0] if args else ""
                    msg = "Data connection busy: another transfer is in progress."
                    self.respond("425 " + msg)
                    self.log_cmd(cmd, arg, 425, msg)
                    if arg and cmd != "STOU":   # STOU 以外は実パスになっている
                        arg = self.fs.fs2ftp(arg)
                    mgr._emit_activity(
                        self.remote_ip,
                        ("データ接続で別の転送が進行中のため断りました: %s %s"
                         % (cmd, arg)).rstrip())
                    return
                super().process_command(cmd, *args, **kwargs)

            def _make_epasv(self, extmode=False):
                # 範囲に待ち受けられる番号が無いときは、範囲の外の番号を使わずに
                # 425 で断る（_RangePassiveDTP）。制御接続はそのまま続き、番号が
                # 空けば次の PASV / EPSV から使える
                try:
                    super()._make_epasv(extmode)
                except _NoPassivePort:
                    self.respond("425 Can't open data connection: "
                                 "no free port in the passive range.")
                    mgr._emit_activity(
                        self.remote_ip,
                        "passiveポート範囲 %d-%d に待ち受けられる番号が無いため"
                        " %s を断りました（ほかの接続の PASV、NetBelt の SFTP"
                        " サーバー・Syslog(TCP) などの受信機能、ほかのアプリが"
                        "使用中）" % (passive_ports[0], passive_ports[1],
                                    "EPSV" if extmode else "PASV"))

            def ftp_RETR(self, file):
                result = super().ftp_RETR(file)  # 成功時はftpパスを返す
                if result is not None:
                    try: total = self.fs.getsize(file)
                    except Exception: total = 0
                    self._tx_name = os.path.basename(file); self._tx_total = int(total)
                    self._tx_dir = "download"; self._tx_last = 0.0; self._tx_path = file
                    self._tx_display = mgr._emit_started(
                        self.remote_ip, self._tx_name, self._tx_total, "download",
                        file, self.fs.fs2ftp(file))
                    # 加わった行（束ねたときは既存の行）の番号
                    self._tx_row_id = mgr._tx_ids.get(
                        (self.remote_ip, file, "download"))
                return result

            def ftp_STOR(self, file, mode="w"):
                # APPE と REST 付きの STOR もここを通る。開く前に保存先を予約し、
                # 別の接続が書き込み中なら断る（開くと 'wb' が相手の書きかけを
                # 切り詰め、どちらも 226 で終わるのに中身が混ざる）
                fresh = mgr._reserve_upload(self, file)
                if fresh is None:
                    # pyftpdlib は STOR / RETR のたびに REST の位置を読んで
                    # 0 に戻す。ここで断ると super() を通らないので、戻さないと
                    # 次の REST 無しの STOR / RETR が残った位置から始まる
                    # （実測: 上書きが途中から書かれ、取得が先頭を欠く）
                    self._restart_position = 0
                    self.respond("450 File busy: another upload is writing it.")
                    mgr._emit_activity(self.remote_ip,
                                       "他の転送が書き込み中のため断りました: %s"
                                       % self.fs.fs2ftp(file))
                    return None
                result = None
                prev = self._in_dtp_queue
                try:
                    result = super().ftp_STOR(file, mode)
                finally:
                    if result is None and fresh:
                        # 開けなかった（550 / 554）。残すと、この接続を閉じるまで
                        # 同じ保存先へ誰も書けない
                        mgr._release_uploads(self, file)
                if result is not None:
                    self._leave_overwritten_stor(prev, file)
                    # _tx_* を設定する前に呼ぶ（同じファイルの RETR を捨てると _forget_tx が走る）
                    self._leave_queued_send(prev)
                    self._tx_name = os.path.basename(file); self._tx_total = 0  # アップロードは総サイズ不明
                    self._tx_dir = "upload"; self._tx_last = 0.0; self._tx_path = file
                    self._tx_display = mgr._emit_started(
                        self.remote_ip, self._tx_name, 0, "upload",
                        file, self.fs.fs2ftp(file))
                return result

            def on_unsafe_name(self, ftp_path, reason):
                mgr._emit_activity(self.remote_ip,
                                   "Windows で別の実体に化ける名前のため断りました"
                                   "（%s）: %s" % (reason, ftp_path))

            def ftp_STOU(self, line):
                # pyftpdlib は STOU の名前をルート拘束で確かめない
                if line and not self.fs.validpath(self.fs.ftp2fs(line)):
                    self.respond("550 Name not allowed on this server.")
                    return None
                prev = self._in_dtp_queue
                result = super().ftp_STOU(line)
                self._leave_overwritten_stor(prev)
                self._leave_queued_send(prev)
                return result

            def _leave_queued_send(self, prev):
                """受信を待ち行列に積んだ（prev から変わった）とき、待っていた送信を捨てる。

                pyftpdlib は受信と送信の待ち行列を別々に持ち、データ接続が来ると
                送信の方だけを使う。RETR・一覧の後に STOR / APPE / STOU を受けると、
                データ接続では先の RETR が返されて送った中身は書かれず、受信の方が
                予約と行ごと残って次のデータ接続に結びついていた（実測）。後の
                転送コマンドを残し、先の送信は RETR の上書きと同じく片付ける
                """
                if self._in_dtp_queue is prev or self._out_dtp_queue is None:
                    return
                out_q, self._out_dtp_queue = self._out_dtp_queue, None
                self._leave_queued_retr(out_q)

            def _leave_overwritten_stor(self, prev, keep=None):
                """待ち行列の受信（prev）が後の STOR / APPE / STOU で上書きされていたら片付ける。

                pyftpdlib は、データ接続を待っている STOR の後に来たこれらで
                待ち行列を上書きし、先の方を黙って捨てる（ファイルも閉じない）。
                後の方を送り切っても先の行が開始のまま残り、同じ名前の上げ直しが
                その行に束ねられて開始が出なかった（実測）。REIN / USER / ABOR と
                同じく片付け、予約は keep（新しく待ちにした保存先）だけ残す。
                同じパスの積み直しは、行も予約もそのまま
                """
                if prev is None or self._in_dtp_queue is prev:
                    return
                self._abandon_queued(prev, None, keep)
                # 大文字小文字だけ違う名前などで同じ保存先を積み直すと、予約は
                # 同じなので上で外れないが、行はパスごとなので先の方が残る
                old = getattr(prev[0], "name", None)
                if keep is not None and old != keep and (
                        self.remote_ip, old, "upload") in mgr._tx:
                    mgr._emit_interrupted(self.remote_ip, os.path.basename(old),
                                          "upload", old, self._display_for(old))

            def _display_for(self, file):
                """file の転送について開始時に受け取った表示名。別の転送なら None"""
                if file is not None and getattr(self, "_tx_path", None) == file:
                    return getattr(self, "_tx_display", None)
                return None

            def _emit_tx_progress(self, done):
                name = getattr(self, "_tx_name", None)
                if not name: return
                now = time.monotonic()
                if now - getattr(self, "_tx_last", 0.0) < 0.2: return  # 約200msに間引き
                self._tx_last = now
                path = getattr(self, "_tx_path", None)
                mgr._emit_progress(self.remote_ip, name, int(done),
                                   int(getattr(self, "_tx_total", 0)), getattr(self, "_tx_dir", "download"),
                                   path, self._display_for(path))

            def _forget_tx(self):
                """終わった転送を制御接続から降ろす。

                進捗はデータチャネルの送受信ごとに出るが、ftp_STOR を
                通らないデータ転送（名前をサーバが決める STOU、一覧の
                LIST / NLST）もある。消さずに残すと、それらの進捗が
                直前に終わった転送の名前・方向で出てしまう
                """
                self._tx_name = None; self._tx_path = None; self._tx_row_id = None

            def _may_close_row(self, file):
                """待ち行列から捨てた RETR（file）の行を閉じてよいか。

                台帳の行は同じ IP の接続で共有する（機器のプローブを束ねる）ので、
                鍵だけで閉じると、束ねた別の接続が取得中の行や、別の接続が閉じた
                後で作り直した行まで中断にしていた（実測）。この接続が加わった
                行がまだ開いていて、その行に加わったほかの（切断していない）
                接続が無いときだけ閉じる。ほかの接続は、転送中のものも待ち行列に
                置いているだけのものも数える（閉じずに残すのは、この片付けを
                入れる前と同じ扱い）
                """
                row_id = getattr(self, "_tx_row_id", None)
                if row_id is None or mgr._tx_ids.get(
                        (self.remote_ip, file, "download")) != row_id:
                    return False
                return not any(
                    h is not self and isinstance(h, _Handler)
                    and getattr(h, "_tx_row_id", None) == row_id
                    for h in list(self.ioloop.socket_map.values()))

            def on_file_sent(self, file):
                try: total = os.path.getsize(file)
                except OSError: total = 0
                mgr._emit_complete(self.remote_ip, os.path.basename(file), total, total, "download",
                                   file, self._display_for(file))
                self._forget_tx()
            def on_file_received(self, file):
                mgr._release_uploads(self)   # 閉じ終えた（pyftpdlib は閉じてから呼ぶ）
                try: total = os.path.getsize(file)
                except OSError: total = 0
                mgr._emit_complete(self.remote_ip, os.path.basename(file), total, total, "upload",
                                   file, self._display_for(file))
                self._forget_tx()
            # 未完了で終わったとき（ABOR・データ接続の切断・サーバ停止）。
            # pyftpdlib が DTP を閉じる際に必ずどちらかを呼ぶ
            def on_incomplete_file_sent(self, file):
                mgr._emit_interrupted(self.remote_ip, os.path.basename(file), "download",
                                      file, self._display_for(file))
                self._forget_tx()
            def on_incomplete_file_received(self, file):
                mgr._release_uploads(self)
                mgr._emit_interrupted(self.remote_ip, os.path.basename(file), "upload",
                                      file, self._display_for(file))
                self._forget_tx()
            def close(self):
                # STOR を受けたがデータ接続が来ないまま相手が去ると（受動ポートが
                # 塞がれているなど）、pyftpdlib はファイルを閉じるだけで上の
                # コールバックを呼ばない。予約が残ると同じ名前へ書けなくなる。
                # 待っていた STOR / APPE の行も開始のまま残り、中断が出ず、
                # 上げ直しがその行に束ねられていた（実測: 150 の後の切断・QUIT）。
                # pyftpdlib は待ち行列を消すので、先に控えて REIN / ABOR と同じく
                # 片付ける。待っていた RETR の行は残す（機器のプローブ＝接続→
                # RETR→即切断を 1 行に束ねる設計。
                # tests/test_ftp_server_abandoned_retr_shared_row.py）
                queued = None
                if not getattr(self, "_closed", True):
                    queued = getattr(self, "_in_dtp_queue", None)
                try:
                    super().close()
                finally:
                    try:
                        if queued is not None:
                            self._abandon_queued(queued, None)
                    finally:
                        mgr._release_uploads(self)
            def _abandon_queued(self, in_q, out_q, keep=None):
                """待ち行列から捨てた転送を片付ける（REIN / USER / ABOR、STOR / STOU の上書き、切断）。

                pyftpdlib はそのファイルを閉じず、上の未完了のコールバックも
                呼ばない。予約が制御接続を閉じるまで残って同じ保存先へ誰も
                書けず、行も開始のまま残って、後の一覧の進捗がその名前で出て
                いた（実測）。ファイルを閉じ、この接続の予約を keep（続いている
                受信の保存先）以外すべて外し、捨てた転送の行を中断で閉じる
                """
                if in_q and in_q[0] is not None:
                    try: in_q[0].close()
                    except Exception: pass
                closed = mgr._drop_uploads(self, self.remote_ip, keep)
                if out_q is not None:
                    self._leave_queued_retr(out_q)
                if getattr(self, "_tx_path", None) in closed:
                    self._forget_tx()
            def _leave_queued_retr(self, out_q, keep_row=False):
                """待ち行列から外れた送信（out_q）のファイルを閉じ、RETR ならその行を離れる。

                行は _may_close_row が許すときだけ中断で閉じる。keep_row なら
                行に加わったままにする（同じファイルの RETR を積み直した）
                """
                f = out_q[2]
                if f is not None:
                    try: f.close()
                    except Exception: pass
                if f is None or out_q[3] != "RETR" or keep_row:
                    return
                file = f.name
                if self._may_close_row(file):
                    mgr._emit_interrupted(self.remote_ip, os.path.basename(file),
                                          "download", file, self._display_for(file))
                # 閉じなくても、この接続はもうその行に加わっていない
                self._tx_row_id = None
                if getattr(self, "_tx_path", None) == file:
                    self._forget_tx()
            def push_dtp_data(self, data, isproducer=False, file=None, cmd=None):
                # pyftpdlib は、データ接続を待っている送信の後に来た転送コマンド
                # （RETR・LIST など）で待ち行列を上書きし、先の RETR を黙って
                # 捨てる（ファイルも閉じない）。その行が開始のまま残り、同じ名前の
                # 取り直しも束ねられて開始が出なかった（実測）。上書きされた RETR は
                # ここで片付ける。同じファイルの RETR の積み直しは同じ行のまま
                prev = self._out_dtp_queue
                super().push_dtp_data(data, isproducer, file, cmd)
                if self._out_dtp_queue is not prev and self._in_dtp_queue is not None:
                    # 待っていた受信（STOR など）も捨てる。データ接続は送信の方
                    # だけを使うので、受信の方が予約と行ごと残り、次のデータ接続に
                    # 結びついていた（実測: 次の取得が 425 で断られ、閉じると
                    # 何も受けていない STOR が 0 バイトで完了になった）
                    in_q, self._in_dtp_queue = self._in_dtp_queue, None
                    self._abandon_queued(in_q, None)
                if prev is None or self._out_dtp_queue is prev:
                    return
                self._leave_queued_retr(prev, keep_row=(
                    file is not None and prev[2] is not None
                    and prev[2].name == file.name))
            def flush_account(self):
                # REIN と認証済みの USER は待ち行列を捨てる。進行中の転送は
                # RFC 959 どおり最後まで続くので、その保存先の予約だけは残す
                in_q, out_q = self._in_dtp_queue, self._out_dtp_queue
                super().flush_account()
                dc = self.data_channel   # 残っていれば続いている転送
                keep = (dc.file_obj.name if dc is not None and dc.receive
                        and dc.file_obj is not None else None)
                self._abandon_queued(in_q, out_q, keep)
            def ftp_ABOR(self, line):
                # ABOR は直前の転送コマンドを取り消す（RFC 959）が、pyftpdlib は
                # データ接続の受け口を閉じるだけで待ち行列を残す。予約と行が
                # 残り、後で張ったデータ接続が取り消した転送を受け取っていた
                # （実測: ABOR 後の LIST に RETR したファイルの中身が流れた）
                in_q, out_q = self._in_dtp_queue, self._out_dtp_queue
                super().ftp_ABOR(line)   # 続いていたデータ接続はここで閉じる
                self._in_dtp_queue = self._out_dtp_queue = None
                self._abandon_queued(in_q, out_q)
            def add_channel(self, map=None, events=None):
                # pyftpdlib は認証失敗の 3 秒後のコールバックで、閉じた後の接続でも
                # add_channel する（誤ったログインと QUIT をまとめて送る・外れて
                # いる間に切断する、など）。閉じた fd が select の一覧へ戻ると
                # Windows の select が WinError 10038 で落ち、待ち受けが止まる
                if getattr(self, "_closed", False):
                    return
                super().add_channel(map=map, events=events)
            def on_connect(self):
                mgr._emit_activity(self.remote_ip, "接続")
            def on_disconnect(self):
                mgr._emit_activity(self.remote_ip, "切断")

        _Handler.authorizer = authorizer
        _Handler.passive_ports = range(passive_ports[0], passive_ports[1] + 1)
        try:
            # pyftpdlib は is_logging_configured()==False だと config_logging() を呼び、
            # logging._srcfile/logThreads/logProcesses/logMultiprocessing 等プロセス全体の
            # 状態を書き換えてしまう。"pyftpdlib" ロガーに handler を付けて configured 済み
            # とみなさせ、その変異を回避する。level=WARNING で接続/コマンド単位のINFOスパムも抑止
            # （propagate はデフォルトTrueのままなので WARNING 以上はアプリのログへ届く）。
            import logging
            _pyftpd_logger = logging.getLogger("pyftpdlib")
            _pyftpd_logger.setLevel(logging.WARNING)
            if not _pyftpd_logger.handlers:
                _pyftpd_logger.addHandler(logging.NullHandler())
            # ioloop を渡さないと、pyftpdlib はプロセス全体で 1 つの共有
            # インスタンスを使う。共有すると、片方を停止したときの
            # close_all() がもう片方の待ち受けソケットまで閉じる
            # （実測で、動いている側へログインできなくなった）。
            # 2 本の待受スレッドが同じ fd の一覧を同時に読み書きする
            # 状態も、pyftpdlib が想定していない
            self._server = _ExclusiveFTPServer(("0.0.0.0", port), _Handler,
                                               ioloop=_PyIOLoop.factory())
            self.port = self._server.address[1]
        except Exception as e:
            self.error_occurred.emit("FTP起動失敗: %s" % e)
            self._server = None
            return False
        # 制御ポートはパッシブの範囲から外す。PASV の待ち受けは制御接続の自分側の
        # アドレス（127.0.0.1 や LAN の IP）へ bind し、制御の待ち受けが排他でな
        # かったころは、Windows では 0.0.0.0 で待ち受け中の制御ポートと同じ番号でも
        # 通った。そうなると、その宛先へ来た別の制御接続がデータ接続として受け付け
        # られた（127.0.0.1 で実測）。排他にした今（_ExclusiveFTPServer）はその
        # bind は断られるが、範囲に残すと使えない番号が候補に混ざる。
        # 外した結果、番号が残らない範囲（制御ポートだけ・下限が上限より大きい）
        # では起動しない。起動すると、PASV のたびに 425 で断ることになる
        # （排他と 425 の前は、別の制御接続の取り違えか、制御接続ごと切れた。実測）
        passive = [p for p in _Handler.passive_ports if p != self.port]
        if not passive:
            self._server.close_all()
            self._server = None
            lo, hi = passive_ports[0], passive_ports[1]
            if lo > hi:
                reason = "下限が上限より大きく、使える番号がありません"
            else:
                reason = "制御ポート %d を除くと、使える番号がありません" % self.port
            self.error_occurred.emit(
                "passiveポート範囲 %d-%d は%s。下限を上限以下にし、"
                "制御ポートと重ならない範囲にしてください" % (lo, hi, reason))
            return False
        _Handler.passive_ports = passive
        self._stop_event = threading.Event()
        # 前回の待受スレッドは終わっている（_await_previous_thread）ので、
        # 閉じ損ねた接続の予約が残っていても持ち越さない
        self._uploads = {}
        self._thread = threading.Thread(
            target=self._serve, args=(self._server, self._stop_event),
            daemon=True)
        self._thread.start()
        self.is_running = True
        self.started.emit()
        return True

    # ioloop を 1 周させる間隔。停止要求に気づくまでの遅れの上限でもある
    POLL_INTERVAL_SECONDS = 0.2

    # 待受スレッドの終了を待つ上限。停止要求は 1 周ごとに見るので、
    # 通常は POLL_INTERVAL_SECONDS 以内に抜ける
    STOP_TIMEOUT_SECONDS = 3.0

    def _serve(self, server, stop_event):
        """待受スレッド本体。ソケットを閉じるのもこのスレッドで行う。

        serve_forever() に任せると、停止は別スレッド（GUI スレッド）から
        close_all() を呼ぶしかない。ioloop を回しているのとは別のスレッドが
        その ioloop の socket_map と fd の一覧を書き換えることになり、
        pyftpdlib はそれを想定していない（同じ ioloop に対する登録・解除は
        すべて poll しているスレッドから行われる前提で書かれている）。

        そこで ioloop は 1 周ずつ自分で回し、停止要求に気づいたら
        このスレッドから閉じる。停止までの遅れは 1 周ぶんで済む。

        補足: これを入れた時点では、全体テストを落としていた access
        violation の原因がここだと考えていた。実際の原因は別（シグナルの
        中継に .emit を渡していたこと。tests/
        test_signal_relay_outlives_receiver.py を参照）で、select 実行中に
        別スレッドがその list を縮めても Python 3.12 / Windows 11 では
        落ちないことが後の実測で確かめられている。この形自体は
        pyftpdlib の前提に沿っていて害が無いので残している。
        """
        failure = None
        try:
            while not stop_event.is_set():
                if server.ioloop.socket_map:
                    server.ioloop.loop(self.POLL_INTERVAL_SECONDS,
                                       blocking=False)
                else:
                    # 待受ソケットまで閉じられた（外から close_all された
                    # など）。空回りせずに停止要求を待つ
                    stop_event.wait(self.POLL_INTERVAL_SECONDS)
        except Exception as e:
            # poll の想定外の例外（Windows の select は 512 本を超える fd で
            # ValueError）。黙って抜けると、待受は閉じるのに起動中のまま残る
            _log.exception("FTP listener thread stopped by an unexpected error")
            failure = "%s: %s" % (type(e).__name__, e)
        finally:
            try:
                server.close_all()
            except Exception:
                pass
        if failure is not None and not stop_event.is_set():
            self._listener_failed.emit(server, failure)

    def _on_listener_failed(self, server, reason):
        """待受スレッドが止まったことを停止として扱い、理由を知らせる（GUI スレッド）。"""
        if server is not self._server:
            return   # 既に停止・再起動した後に届いた
        self.stop()
        self.error_occurred.emit(
            "FTPサーバーの待受が想定外のエラーで止まりました（%s）。"
            "もう一度起動してください" % reason)

    def _await_previous_thread(self):
        """前回の停止で抜けきらなかった待受スレッドを待ち直す。

        停止できたかを返す。閉じる役目が待受スレッド側にあるため、join が
        上限で諦めた時点ではポートがまだ解放されていない。stop() は参照を
        残すので、ここでもう一度だけ待ってから起動の可否を決める。
        """
        thread, self._thread = self._thread, None
        if thread is None or thread is threading.current_thread():
            return True
        thread.join(timeout=self.STOP_TIMEOUT_SECONDS)
        if thread.is_alive():
            self._thread = thread   # 次の機会にまた待てるよう捨てない
            return False
        return True

    def stop(self):
        thread, self._thread = self._thread, None
        self._stop_event.set()
        self._server = None
        # スレッドが抜けるまで待ってから戻る。待たずに戻ると、直後に
        # このマネージャ（QObject）が破棄されたとき、生き残ったスレッド
        # からの emit が解放済みオブジェクトへ届いてプロセスごと落ちる
        # （停止直後にパネルやアプリを閉じる操作で起こる）。ソケットを
        # 閉じるのもこの join のあいだにスレッド側で終わる
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self.STOP_TIMEOUT_SECONDS)
            if thread.is_alive():
                # 上限で諦めた＝ソケットはまだ閉じられていない。参照を残し、
                # 次の start() が bind する前に待ち直せるようにする
                self._thread = thread
        self.is_running = False
        self._tx.clear()
        self._tx_row.clear()
        self._tx_ids.clear()
        self.stopped.emit()

    def fix_firewall(self, port=21, passive_ports=(50100, 50150)):
        """手動: Windows FW 受信許可を追加（制御/passive/自exe、管理者昇格/UAC）。
        3CDaemon 方式で通らない環境の復旧用。押した時だけ昇格する。"""
        try:
            from .firewall import (combine_results, ensure_inbound_allow,
                                   ensure_self_program_allow)
            ok, msg = ensure_inbound_allow("FTP Server", "TCP", port)
            self._emit_activity("", "ファイアウォール(制御): %s" % msg)
            lo, hi = passive_ports
            ok2, msg2 = ensure_inbound_allow("FTP Passive", "TCP", "%d-%d" % (lo, hi))
            self._emit_activity("", "ファイアウォール(passive): %s" % msg2)
            ok3, msg3 = ensure_self_program_allow()
            self._emit_activity("", "ファイアウォール(自exe): %s" % msg3)
            return combine_results([(ok, msg), (ok2, msg2), (ok3, msg3)])
        except Exception as e:
            self.error_occurred.emit("ファイアウォール設定エラー: %s" % e)
            return False, str(e)
