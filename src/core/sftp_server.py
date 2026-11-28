"""SFTP サーバー実装"""
import contextlib
import logging
import os
import socket
import threading
import time
import weakref
import paramiko
from paramiko import ServerInterface, SFTPServerInterface, SFTPServer, SFTPAttributes, SFTPHandle, SFTP_OK, SFTP_FAILURE
from PyQt6.QtCore import QObject, pyqtSignal
import stat as stat_module
from .sockets import set_exclusive_bind
from .crypto import PasswordCrypto
from .safe_names import check_relative_path
from .ftp_server import UNDECRYPTABLE_PASSWORD_MESSAGE
# 停止のあとも書き込みが生き残っている間に、次の起動を断る理由の文言。
# 生き残りは保存先のファイルを握ったままなので、TFTP と同じ扱いにする
from .tftp_server import PREVIOUS_STOP_INCOMPLETE_MESSAGE

# 起動したとき、前の起動のセッションのファイルがまだ閉じ終わっていなければ
# パネルのログへ出す 1 行（件数, サーバー全体の上限）。閉じ終えるまでは
# その分の枠が埋まったままで、新しい open を断ることがある
EARLIER_SESSION_FILES_MESSAGE = (
    "前の接続の終了処理中のファイルが %d 個あり、その分の枠を使用中です"
    "（開いておけるファイルはサーバー全体で %d 個まで。閉じ終われば空きます）")


def _print_quietly(line):
    """診断の行を 1 行出す。出力先へ書けないときの例外（容量不足など）は捨てる。

    exe では標準出力がログファイルなので、保存先の容量不足などの間は print が
    例外を出す。診断の行は、開けなかった open の枠の返却・セッションの終わりの
    後始末・起動と停止の途中からも出すので、例外を出すとその処理が飛ぶ。標準出力が
    無い（None）ときに print が黙って捨てるのと同じ扱いにする
    """
    with contextlib.suppress(Exception):
        print(line)


class _LogLimiter:
    """診断の行（print）を種類ごとに間引く。

    認証済みの相手が同じ要求を繰り返すだけで、要求ごとの行が際限なく出る
    （実測: 3 秒で 2808 行ずつ・約 1.7GB/時）。exe では標準出力が上限も回転も
    無いログファイルなので、ディスクを埋められる。種類ごとに WINDOW_SECONDS
    あたり LIMIT 行まで出し、超えた分は数えるだけにする。省いた件数は、次の
    窓の最初の行の前か、flush()（サーバーの停止）で 1 行にして出す。
    接続ごとの行（接続・切断・エラー・上限で断った接続）も同じく通す。
    認証なしの接続→即切断だけでも 1 接続につき 3 行出る
    （実測: 5 秒で 2787 接続・約 608MB/時）
    """

    WINDOW_SECONDS = 60.0
    LIMIT = 100
    # 1 行の長さの上限（文字）。行数だけを数えると、認証済みの相手は名前を
    # 長くするだけで 1 行を伸ばせる（例外の文言にパスが入る。実測: 約 32K
    # 文字の名前で 1 行約 32.8KB・rename は約 65KB、1 分の窓で約 29.5MB）。
    # 超えた分は切り、切った文字数を添える
    MAX_LINE_CHARS = 500

    def __init__(self):
        self._lock = threading.Lock()
        self._windows = {}   # 種類 -> [窓の始まり, 出した行数, 省いた行数]
        self._now = time.monotonic

    def log(self, kind, text):
        now = self._now()
        lines = []
        with self._lock:
            window = self._windows.get(kind)
            if window is None or now - window[0] >= self.WINDOW_SECONDS:
                if window is not None and window[2]:
                    lines.append(self._summary(kind, window[2]))
                window = self._windows[kind] = [now, 0, 0]
            if window[1] < self.LIMIT:
                window[1] += 1
                lines.append(self._clip(text))
            else:
                window[2] += 1
        for line in lines:
            _print_quietly(line)

    def _clip(self, text):
        """MAX_LINE_CHARS を超えた行を切り、切った文字数を添える"""
        over = len(text) - self.MAX_LINE_CHARS
        if over <= 0:
            return text
        return "%s...(+%d chars)" % (text[:self.MAX_LINE_CHARS], over)

    def flush(self):
        """省いたまま出していない件数を出し、窓を空にする"""
        with self._lock:
            omitted = [(kind, window[2])
                       for kind, window in self._windows.items() if window[2]]
            self._windows.clear()
        for kind, count in omitted:
            _print_quietly(self._summary(kind, count))

    def _summary(self, kind, count):
        return ("[SFTP Server] %s: %d more line(s) suppressed (limit %d per %ds)"
                % (kind, count, self.LIMIT, self.WINDOW_SECONDS))


# サーバー全体で 1 つ（ログファイルは 1 つなので、接続ごとには分けない）
_diag_log = _LogLimiter()


def _log_limited(kind, text):
    """要求ごとに出る診断行を出す（_LogLimiter で種類ごとに間引く）"""
    _diag_log.log(kind, text)


# サーバー側の Transport だけが使うロガー名（_handle_client で付け替える）。
# 既定の paramiko.transport のままだと、バナーの前に切られるたびに
# トレースバックが 1 行ずつ root へ上がり、logging.lastResort が stderr
# （exe では上限の無いログファイル）へ書く。認証なしの接続→即切断だけで
# 1 接続あたり約 1.8KB 出た。SSH クライアント側のロガーは変えない
_PARAMIKO_SERVER_LOG = "paramiko.transport.sftp_server"


class _LimitedLogHandler(logging.Handler):
    """サーバー側の paramiko の記録を _log_limited へ渡す"""

    def emit(self, record):
        try:
            _log_limited("paramiko", "[SFTP Server] paramiko %s: %s"
                         % (record.levelname, record.getMessage()))
        except Exception:
            self.handleError(record)


_paramiko_server_logger = logging.getLogger(_PARAMIKO_SERVER_LOG)
_paramiko_server_logger.addHandler(_LimitedLogHandler(logging.WARNING))
_paramiko_server_logger.propagate = False


class _OpenWriters:
    """書き込み用に開いているハンドルと、それを扱う SFTP のスレッドの一覧。

    停止のあとも保存先を握ったまま生き残ったスレッドを見分けるのに使う。
    ハンドルは SFTP のスレッドが登録・解除し、マネージャが読む
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._entries = {}   # ハンドル -> (スレッド, 実パス)
        # 書き込みで開いている保存先の鍵 -> 開いたスレッド（reserve を参照）
        self._reserved = {}

    @staticmethod
    def _key(real_path):
        """保存先を比べるための鍵（TFTPServer._target_key と同じ考え方）。

        実パスは realpath 済み。Windows は大文字小文字を区別しないので
        normcase で揃える（区切り文字も '\\' へ揃う）
        """
        return os.path.normcase(real_path)

    def reserve(self, real_path):
        """保存先を 1 本の書き込みに予約する。先客がいれば False。

        開く前に取る。同じ保存先を 2 本が同時に書くと、後から開いた側の
        O_TRUNC と先の側の書き込みが交互に効いて、どちらも成功で終わるのに
        中身だけが混ざる。閉じないまま終わったスレッドの予約は先客に数えない
        """
        key = self._key(real_path)
        with self._lock:
            holder = self._reserved.get(key)
            if holder is not None and holder.is_alive():
                return False
            self._reserved[key] = threading.current_thread()
            return True

    def release(self, real_path):
        """開けなかった保存先・切り詰め終えた保存先の予約を外す"""
        with self._lock:
            self._reserved.pop(self._key(real_path), None)

    def reserve_for_truncate(self, real_path):
        """SETSTAT の切り詰めのために保存先を予約する。

        確かめるだけで予約を取らないと、確かめてから切り詰めるまでの間に
        別の接続の OPEN が予約を取って書き始め、その書きかけの先頭を
        切り詰めてしまう（どちらも成功で終わる）。確認と予約を同じ錠の中で
        済ませ、呼び出し側は切り詰め終えたら release で外す。

        Returns:
            None: 別の生きているスレッド（別の接続）が予約している（断る）
            True: 新しく予約した（切り詰めのあとで外す）
            False: このスレッドが書き込みで開いている（書いている本人の
                切り詰めは通す。予約はハンドルのものなので外さない）
        """
        key = self._key(real_path)
        me = threading.current_thread()
        with self._lock:
            holder = self._reserved.get(key)
            if holder is me:
                return False
            if holder is not None and holder.is_alive():
                return None
            self._reserved[key] = me
            return True

    def add(self, handle, real_path):
        with self._lock:
            self._entries[handle] = (threading.current_thread(), real_path)

    @contextlib.contextmanager
    def busy(self, real_path, stop_event=None):
        """保存先を触っている最中（削除・改名・切り詰めなど）を一覧へ載せる。

        書き込みハンドルと同じく alive() に出るので、共有フォルダで止まった
        まま停止を迎えたスレッドを stop() が生き残りとして数え、次の start()
        を断る。数えないと、後から戻った旧操作が新しい起動で受けた同名の
        ファイルを消す・別名へ動かす。抜けたら外す。

        パスの解決（realpath）の前から載せるので、real_path には SFTP の
        パスも渡る（停止のときの print にしか使わない）。

        stop_event（その起動の停止フラグ）が立っていれば、載せた後で断る
        （IOError）。止まった STAT などの後ろに応答待ちなしで積まれた要求は、
        停止の後にチャネルのバッファから読まれて実行される。stop() はフラグを
        立ててから一覧を読むので、「載せる→フラグを見る」の順なら、どちらが
        先でも停止に数えられるか、ここで断られる
        """
        token = object()
        with self._lock:
            self._entries[token] = (threading.current_thread(), real_path)
        try:
            if stop_event is not None and stop_event.is_set():
                raise IOError("Refused, the server has been stopped")
            yield
        finally:
            with self._lock:
                self._entries.pop(token, None)

    def discard(self, handle):
        with self._lock:
            entry = self._entries.pop(handle, None)
            # 閉じ終えたので予約も外す（自分が取った予約だけ）
            if entry is not None and \
                    self._reserved.get(self._key(entry[1])) is entry[0]:
                del self._reserved[self._key(entry[1])]

    def alive(self):
        """生きているスレッドが開いている分を (スレッド, 実パス) で返す。

        閉じないまま終わったスレッドの分はここで落とす
        """
        with self._lock:
            for handle, (thread, _path) in list(self._entries.items()):
                if not thread.is_alive():
                    del self._entries[handle]
            return list(self._entries.values())


class _OpenFiles:
    """SFTP で開いているファイルの数（セッションごと・サーバー全体）。

    開いたファイルは 1 個ずつ C ランタイム（UCRT）の低水準ファイル記述子を使う。
    その上限はプロセスで 8192 個（CRT のファイル入出力の上限で、Windows の
    ハンドル全体の上限ではない）。Python の open()（設定の保存・ログ・FTP/TFTP
    のファイル）と名前解決（getaddrinfo）も同じ表を使い、使い切ると EMFILE で
    失敗する（実測。QFile と確立済みのソケットは影響を受けない）。上限が無いと、
    認証済みの相手は SFTP のセッション 1 本で開き続けるだけで表を使い切れた
    （実測: 4.3 秒で 8189 個）。接続をまたいで数えるので錠で守る。ディレクトリの
    ハンドルは一覧をメモリに持つだけで記述子を使わないので数えない。

    サーバーは 1 個ぶんを take_slot で取り、返す権利（_Slot）を記述子のハンドル
    に持たせて、閉じたときに 1 回だけ返す。セッションの終わりや停止では
    まとめて戻さない。戻すと、旧セッションの記述子が閉じ終わる前に新しい
    open が通り、合わせて上限を超えて開ける（実測: 開いたまま停止した直後に、
    数 0 で記述子が 254 個開いていた）
    """

    def __init__(self, per_session, total):
        self._lock = threading.Lock()
        self.per_session = per_session
        self.total = total
        self._held = {}     # セッション（SFTPServerHandler）-> 開いている数
        self._in_use = 0    # サーバー全体で開いている数

    def take(self, session):
        """1 個ぶん数える。上限なら数えずに、当たった側（'session' / 'total'）を返す"""
        with self._lock:
            held = self._held.get(session, 0)
            if held >= self.per_session:
                return "session"
            if self._in_use >= self.total:
                return "total"
            self._held[session] = held + 1
            self._in_use += 1
            return None

    def take_slot(self, session):
        """1 個ぶん数えて (_Slot, None) を返す。上限なら (None, 当たった側)"""
        hit = self.take(session)
        if hit is not None:
            return None, hit
        return _Slot(self, session), None

    def give_back(self, session):
        """閉じた 1 個ぶんを戻す（end の後に閉じた分は数えない）"""
        with self._lock:
            self._give_back_locked(session)

    def _give_back_locked(self, session):
        held = self._held.pop(session, 0)
        if held > 1:
            self._held[session] = held - 1
        self._in_use -= min(held, 1)

    def release(self, slot):
        """take_slot で取った枠を返す。同じ枠は 2 回目から何もしない"""
        with self._lock:
            if slot.released:
                return
            slot.released = True
            self._give_back_locked(slot.session)

    def end(self, session):
        """セッションの残りをまとめて戻す。

        サーバーは使わない（記述子を閉じる前に戻すことになる）。セッションの
        終わりには、開いたまま残ったハンドルを閉じ、閉じた分だけ _Slot で戻す
        """
        with self._lock:
            self._in_use -= self._held.pop(session, 0)


class _Slot:
    """_OpenFiles の 1 個ぶんの枠を返す権利（take_slot が返す）。

    呼ぶと、取った _OpenFiles の、取ったセッションの数へ 1 回だけ返す。
    2 回目からは何もしないので、再起動の後に届いた旧セッションの close が、
    ほかのセッションの数を減らしたり、二重に返したりしない
    """

    def __init__(self, open_files, session):
        self.open_files = open_files
        self.session = session
        self.released = False

    def __call__(self):
        self.open_files.release(self)


class _CountedHandle(SFTPHandle):
    """閉じたら give_back を 1 回だけ呼ぶハンドル（開いているファイルの数を戻す）。

    呼ぶのは記述子を閉じる処理を試みた後。close の中で止まっている間
    （共有フォルダなど）は数に残る
    """

    def __init__(self, flags, give_back=None):
        super().__init__(flags)
        self._give_back = give_back

    def read(self, offset, length):
        """ファイルの終わりでは、空の bytes ではなく SFTP_EOF を返す。

        READ の応答はどちらでも同じ EOF。paramiko の check-file 拡張
        （SFTPServer._check_file）は、空の bytes を受けると読んだ数が進まず、
        応答を返さないまま回り続ける（接続が切れても、停止しても終わらない）
        """
        data = super().read(offset, length)
        if length > 0 and isinstance(data, bytes) and not data:
            return paramiko.sftp.SFTP_EOF
        return data

    def close(self):
        try:
            super().close()
        except Exception:
            # 途中で例外が出ても、記述子を閉じる処理は試みてから数を戻す
            # （閉じ終えたファイルの close は何もしない）
            for f in (getattr(self, "readfile", None),
                      getattr(self, "writefile", None)):
                with contextlib.suppress(Exception):
                    if f is not None:
                        f.close()
            raise
        finally:
            # 2 回目の close（finish_subsystem の後始末など）では戻さない
            give_back, self._give_back = self._give_back, None
            if give_back is not None:
                give_back()


class _WriteHandle(_CountedHandle):
    """書き込み用のハンドル。閉じ終えたら _OpenWriters から外れる。

    close() の中で止まっている間（共有フォルダへの書き出しなど）は
    一覧に残るので、まだ保存先を握っていると分かる
    """

    def __init__(self, flags, open_writers, give_back=None):
        super().__init__(flags, give_back)
        self._open_writers = open_writers

    def close(self):
        try:
            super().close()
        finally:
            self._open_writers.discard(self)


def _resolve_real_path(path):
    """os.path.realpath を呼ぶ。入力に無い \\\\?\\ が付いて返ったら最大 2 回やり直す。

    realpath（ntpath）は、まだ無いパスを調べている間に途中のフォルダが別の接続に
    作られると、失敗の理由が 1 回目と確かめの 2 回目で変わり、\\\\?\\ 付きのまま
    返す。それをルートとの前方一致で比べると、ルート配下の正しいパスを断る。
    やり直せばフォルダはもうあるので理由がそろい、realpath 自身の確かめを通って
    接頭辞が外れる。外れなかったものは今までどおり閉じ込めの判定に任せる
    """
    real = os.path.realpath(path)
    for _ in range(2):
        if path.startswith("\\\\?\\") or not real.startswith("\\\\?\\"):
            break
        real = os.path.realpath(path)
    return real


class SFTPServerHandler(SFTPServerInterface):
    """SFTP サーバーハンドラー"""
    
    def __init__(self, server, root_dir, *args, open_writers=None,
                 notify=None, stop_event=None, open_files=None, **kwargs):
        super().__init__(server, *args, **kwargs)
        self.root_dir = os.path.abspath(root_dir)
        # 書き込み用に開いたハンドルを登録する先（SFTPServerManager の一覧）
        self._open_writers = open_writers
        # 利用者へ見せる出来事をパネルのログへ渡す口（1 行の文字列を受け取る）
        self._notify = notify
        # この接続を受けた起動の停止フラグ（立った後の変更の要求を断る）
        self._stop_event = stop_event
        # 開いているファイルを数える先（SFTPServerManager の _OpenFiles。
        # None なら数えない）
        self._open_files = open_files
        # このセッションで開いたファイルのハンドル（session_ended で閉じる）。
        # 閉じて paramiko の表から外れたものは消える（弱参照）
        self._handles = weakref.WeakSet()

    def session_ended(self):
        """SFTP のセッションの終わり。開いたまま残ったファイルを 1 個ずつ閉じる。

        数（_OpenFiles）は、記述子を閉じたハンドルが 1 個ずつ戻す
        （_CountedHandle）。ここでまとめて戻すと、閉じ終える前に新しい open が
        通り、旧セッションの残りと合わせて上限を超えて開ける。paramiko の
        finish_subsystem もこの後で残ったハンドルを閉じるが、1 つが例外を
        出すと残りを閉じないので、ここで 1 個ずつ閉じる（2 回目の close は
        数を変えない）。close の中で止まったハンドル（共有フォルダなど）の
        分は、戻るまで数に残り、その間は新しい open を断ることがある。
        例外は外へ出さない（paramiko が握りつぶし、その後のハンドルの
        後始末が飛ぶ）

        paramiko の finish_subsystem は、これを呼んでからチャネルを閉じる。
        そのため、開いたまま残ったファイルはチャネルを閉じる前に閉じ、その
        close が詰まる（共有フォルダなど）間は、サーバーがチャネルを閉じるのも
        遅れる。クライアントが EOF だけ送って待つ場合、その間そのチャネルは
        1 本の接続のチャネル数の上限（SFTPServerManager の
        MAX_CHANNELS_PER_CONNECTION）の枠を使い続ける。1.3.3 では、ここで
        何もせず、paramiko が先にチャネルを閉じてからファイルを閉じていた
        （実測: close を 3 秒止め、ファイルを開いたまま EOF を送ると、チャネルが
        閉じるまで 3.0 秒。1.3.3 は 0.02 秒。開いたファイルが無ければ 0.0 秒）
        """
        for handle in list(self._handles):
            try:
                handle.close()
            except Exception as e:
                # 記録に失敗しても、残りのハンドルを閉じ続ける
                with contextlib.suppress(Exception):
                    _log_limited("session end error",
                                 f"[SFTP Server] session end error: {e}")

    def _take_open_file(self, path):
        """開いているファイルの上限（_OpenFiles）を見て 1 個ぶん数える。

        数えたら返す権利（_Slot）を、数えない（open_files が None）なら None を
        返す。上限なら、断ったことを診断の行とパネルのログへ出して False を返す
        """
        if self._open_files is None:
            return None
        slot, hit = self._open_files.take_slot(self)
        if slot is not None:
            return slot
        if hit == "session":
            limit, where = self._open_files.per_session, "1 セッションあたり"
        else:
            limit, where = self._open_files.total, "サーバー全体"
        _log_limited("open limit",
                     f"[SFTP Server] open refused, {limit} files already open "
                     f"({hit}): {path}")
        if self._notify is not None:
            self._notify("開いているファイルが%sの上限（%d 個）に達したため"
                         "断りました: %s" % (where, limit, path))
        return False

    def _busy(self, real_path):
        """保存先を触る間、停止に見えるよう一覧へ載せる（_OpenWriters.busy）。

        載せるのは操作の入口（パスを解決する前）から。共有フォルダでは
        realpath も止まり得るので、最後の syscall の間だけ載せると、解決の
        途中で止まったスレッドを停止が数えず、再起動の後に戻った旧操作が
        新しく受けたファイルを消す・切り詰める。停止の後に届いた要求は
        入口で断る（IOError）
        """
        if self._open_writers is None:
            return contextlib.nullcontext()
        return self._open_writers.busy(real_path, self._stop_event)

    def _get_real_path(self, path):
        """SFTP のパスを実際のファイルシステムパスに変換する（chroot を模擬）。

        SFTP のパス区切りは常に '/'（RFC）。一方 Windows の os.path.normpath は
        '/' を '\\' に変換するため、素直に normpath してから lstrip('/') すると
        区切りを剥がせず、os.path.join(root_dir, '\\foo') がベースを破棄して
        'C:\\foo' になる。そのため先に区切りを '/' へ統一し、先頭の '/' を
        落として必ず root_dir 配下へ寄せる。

        判定には realpath を使う。abspath は '..' を畳むだけでシンボリックリンクや
        ジャンクションを解決しないため、root 配下にリンクを1つ置かれるだけで
        その先の任意の場所へ到達できてしまう（Windows のジャンクションは
        一般ユーザーでも作成できる）。

        realpath の前に、Windows で別の実体に化ける名前（NUL などの予約
        デバイス名・コロン・末尾のドットや空白）を断る（core.safe_names）。
        realpath はそれらをルート配下のパスとして通し、open が後でデバイスや
        別のファイルに解決する。まだ無い data. は data と別の文字列のまま
        なので、同時書き込みを断る予約の鍵（_OpenWriters._key）も割れる。
        """
        relative = path.replace("\\", "/").lstrip("/")
        try:
            check_relative_path(relative)
        except ValueError:
            raise IOError("Access denied") from None
        root_real = _resolve_real_path(self.root_dir)
        real_path = _resolve_real_path(os.path.join(root_real, relative))

        # セキュリティチェック: ルートディレクトリ外へのアクセスを防ぐ。
        # 接頭辞は join(root, '') で作る。root がドライブ直下（'D:\\'）だと
        # realpath が区切りで終わるので、単純に os.sep を足すと 'D:\\\\' に
        # なり、直下のあらゆるパスが外側と判定されてしまう。
        if real_path != root_real and not real_path.startswith(os.path.join(root_real, "")):
            raise IOError("Access denied")

        return real_path

    def _get_link_path(self, path):
        """削除・改名の対象パスを返す（最終要素はリンクを解決しない）。

        _get_real_path は最終要素まで realpath で解決するので、ルート内の
        alias → target というリンクに対して「alias を消す」と target 自体を
        消してしまう。閉じ込めの判定は親ディレクトリを解決して行い、
        最終要素はその名前のまま扱う。リンクを通ってルートの外へ出る
        パス（escape/secret.txt）は親が外側に解決されるので、これまで
        どおり拒否される。
        """
        relative = path.replace("\\", "/").strip("/")
        if not relative:
            raise IOError("Access denied")
        parent_rel, _, leaf = relative.rpartition("/")
        if leaf in ("", ".", ".."):
            raise IOError("Access denied")
        # ドライブ指定の付いた leaf を拒否する。Windows の os.path.join は
        # 'C:name' のような「ドライブ相対」を渡されると左側を丸ごと捨てるため、
        # 公開ルートと別ドライブを指す名前ひとつで閉じ込めが外れる
        # （そのドライブのカレントディレクトリ直下＝アプリの起動場所に届く）。
        # コロンを含む名前は Windows では作成できないので、正規の要求では起きない。
        if os.path.splitdrive(leaf)[0] or os.path.isabs(leaf):
            raise IOError("Access denied")
        # leaf も化ける名前を断る（親は _get_real_path が確かめる）
        try:
            check_relative_path(leaf)
        except ValueError:
            raise IOError("Access denied") from None
        parent_real = self._get_real_path(parent_rel)
        return os.path.join(parent_real, leaf)

    def list_folder(self, path):
        """ディレクトリ一覧を返す。

        各項目は os.lstat で引く（SFTP の READDIR は lstat 相当を返すのが慣例）。
        os.stat だとリンクを解決してしまうため、(1) リンクはリンク先の属性で
        報告され、同じ名前に対する LSTAT の答えと食い違う、(2) リンク先を失った
        リンクは stat が失敗して一覧から丸ごと消える（ディスク上には実在し、
        名前を指定すれば削除できるのに見えない）という2つの食い違いが起きる。

        残る制限: Windows のジャンクションは os.lstat でも S_IFLNK が立たず
        （実測で st_mode = 0o40777）、一覧の側からリンクだと見分けられない。
        開発者モード等で作れる本来のシンボリックリンクでは S_IFLNK が立つ。

        それでも引けなかった項目だけを落とす。握りつぶすと「一覧に出ない」
        理由が誰にも分からなくなるので、名前と理由をログに出す。
        """
        try:
            real_path = self._get_real_path(path)

            if not os.path.isdir(real_path):
                return SFTP_FAILURE

            items = []
            for filename in os.listdir(real_path):
                file_path = os.path.join(real_path, filename)
                try:
                    stat_info = os.lstat(file_path)
                    attr = SFTPAttributes.from_stat(stat_info, filename)
                    items.append(attr)
                except Exception as e:
                    _log_limited("list_folder skipped",
                                 f"[SFTP Server] list_folder skipped {filename}: {e}")
                    continue

            return items
        except Exception as e:
            _log_limited("list_folder error", f"[SFTP Server] list_folder error: {e}")
            return SFTP_FAILURE
    
    def stat(self, path):
        """ファイル/ディレクトリの情報を返す"""
        try:
            real_path = self._get_real_path(path)
            stat_info = os.stat(real_path)
            return SFTPAttributes.from_stat(stat_info)
        except Exception as e:
            _log_limited("stat error", f"[SFTP Server] stat error: {e}")
            return SFTP_FAILURE
    
    def lstat(self, path):
        """ファイル/ディレクトリの情報を返す（シンボリックリンクをたどらない）。

        最終要素まで realpath で解決してから os.lstat を呼ぶと、LSTAT が STAT と
        同じ意味になり、リンク自身ではなくリンク先の属性を返してしまう
        （os.lstat 自体はリンクを解決しないので、渡す前に解決したら取り返せない）。
        閉じ込めの判定は親ディレクトリを解決して行い、最終要素はその名前のまま
        os.lstat へ渡す。ルート自身と '.' / '..' はリンクになり得ないので従来どおり
        解決する。リンクを通ってルートの外へ出るパスは、親が外側に解決されるので
        これまでどおり拒否される。
        """
        try:
            relative = path.replace("\\", "/").strip("/")
            if not relative or relative.rpartition("/")[2] in ("", ".", ".."):
                real_path = self._get_real_path(path)
            else:
                real_path = self._get_link_path(path)
            stat_info = os.lstat(real_path)
            return SFTPAttributes.from_stat(stat_info)
        except Exception as e:
            _log_limited("lstat error", f"[SFTP Server] lstat error: {e}")
            return SFTP_FAILURE
    
    def open(self, path, flags, attr):
        """ファイルを開く。

        SFTP のフラグ（O_TRUNC / O_CREAT / O_EXCL / O_APPEND）をそのまま OS へ渡す。
        書き込み系を一律 'wb' で開くと、読み書き両用で開いた瞬間に既存ファイルが
        truncate され、部分書き換えを行うクライアントがデータを失う。
        O_EXCL（新規作成、存在したら失敗）も黙って上書きしてしまう。

        同じ保存先を別の要求が書き込みで開いている間は、書き込みの open を
        断る（_OpenWriters.reserve を参照）。O_TRUNC を伴う open も同じ扱いに
        する（WRITE を立てない READ|CREATE|TRUNC でも、Windows の os.open() は
        相手の書きかけを 0 バイトに切り詰める）。それ以外の読み取りの open は
        妨げない。
        """
        writing = bool(flags & (os.O_WRONLY | os.O_RDWR))
        # 予約するのは書き込みか切り詰めを伴う open。モードとハンドルの
        # 選び方は writing のまま（切り詰めだけの open は読み取り専用）
        tracked = ((writing or bool(flags & os.O_TRUNC))
                   and self._open_writers is not None)
        # O_TRUNC は開く時点で切り詰めるので、パスを解決する前から、開いた
        # ハンドルを一覧へ載せ終えるまで停止に見せる（_busy を参照）。
        # 作成（O_CREAT / O_EXCL）も同じ。WRITE の無い CREATE や paramiko の
        # 'x' は O_RDONLY|O_CREAT(|O_EXCL) で届き、os.open は空ファイルを作る
        # （実測: 停止の後に積まれた分が再起動の後に作っていた）。予約は
        # 掛けない（既存のファイルは変えないので、書き込み中でも妨げない）
        guarded = tracked or bool(flags & (os.O_CREAT | os.O_EXCL))
        # 開いているファイルの上限（_OpenFiles）。数えた枠は、開けたら
        # ハンドルが記述子を閉じたときに、開けなかったらここで返す
        slot = self._take_open_file(path)
        if slot is False:
            return SFTP_FAILURE
        result = SFTP_FAILURE
        try:
            with (self._busy(path) if guarded else contextlib.nullcontext()):
                result = self._open(path, flags, writing, tracked, slot)
        except Exception as e:
            # _open は自分で失敗を返すので、ここへ来るのは停止の後の要求だけ
            _log_limited("open error", f"[SFTP Server] open error: {e}")
            result = SFTP_FAILURE
        finally:
            # 開けなかった枠は、記録の成否に関係なく返す（同じ枠は 2 回目から
            # 何もしない）
            if not isinstance(result, SFTPHandle) and slot is not None:
                slot()
        return result

    def _open(self, path, flags, writing, tracked, slot=None):
        """open の本体。

        writing と tracked は open がフラグから決めたもの。slot はハンドルが
        記述子を閉じたときに返す枠（数えないなら None）
        """
        reserved = False
        try:
            real_path = self._get_real_path(path)

            # 親ディレクトリの用意は書き込み時のみ。
            # 読み取り目的の open で空ディレクトリを作らないため。
            if writing:
                dir_path = os.path.dirname(real_path)
                if dir_path and not os.path.exists(dir_path):
                    # 同じ新しいフォルダへの同時の書き込みで、後の方が
                    # 「既にある」で失敗しないようにする（FTP・TFTP と同じ）
                    os.makedirs(dir_path, exist_ok=True)

            if tracked and not self._open_writers.reserve(real_path):
                # 開くと O_TRUNC が相手の書きかけを切り詰め、双方が成功で
                # 終わるのに中身が混ざる。TFTP の同名 WRQ と同じく断る
                _log_limited("open refused",
                             f"[SFTP Server] open refused, already open for writing: {real_path}")
                if self._notify is not None:
                    self._notify("他の転送が書き込み中のため断りました: %s" % path)
                return SFTP_FAILURE
            reserved = tracked

            fd = os.open(real_path, flags | getattr(os, "O_BINARY", 0))
            if flags & os.O_RDWR:
                mode = 'a+b' if (flags & os.O_APPEND) else 'r+b'
            elif writing:
                mode = 'ab' if (flags & os.O_APPEND) else 'wb'
            else:
                mode = 'rb'
            f = os.fdopen(fd, mode)

            fobj = (_WriteHandle(flags, self._open_writers, slot) if tracked
                    else _CountedHandle(flags, slot))
            self._handles.add(fobj)
            # モードに応じて片方だけ設定する。両方入れると、読み取り専用の
            # ハンドルが書き込み可能として応答してしまう。
            if flags & os.O_RDWR:
                fobj.readfile = f
                fobj.writefile = f
            elif writing:
                fobj.writefile = f
            else:
                fobj.readfile = f
            fobj._real_path = real_path
            if tracked:
                # 閉じ終えるまで、このスレッドが保存先を握っていると覚える
                self._open_writers.add(fobj, real_path)

            return fobj
        except Exception as e:
            if reserved:
                # 開けなかった。予約を残すと、その保存先へ二度と書けなくなる
                self._open_writers.release(real_path)
            _log_limited("open error", f"[SFTP Server] open error: {e}")
            return SFTP_FAILURE

    def remove(self, path):
        """ファイルを削除"""
        try:
            # パスの解決から停止に見せる（_busy を参照）。
            # リンクの先ではなくリンク自体を消す
            with self._busy(path):
                os.remove(self._get_link_path(path))
            return SFTP_OK
        except Exception as e:
            _log_limited("remove error", f"[SFTP Server] remove error: {e}")
            return SFTP_FAILURE
    
    def rename(self, oldpath, newpath):
        """ファイル/ディレクトリ名を変更"""
        try:
            # パスの解決から停止に見せる（_busy を参照）。
            # リンクの先ではなくリンク自体を改名する
            with self._busy("%s -> %s" % (oldpath, newpath)):
                os.rename(self._get_link_path(oldpath),
                          self._get_link_path(newpath))
            return SFTP_OK
        except Exception as e:
            _log_limited("rename error", f"[SFTP Server] rename error: {e}")
            return SFTP_FAILURE
    
    def mkdir(self, path, attr):
        """ディレクトリを作成"""
        try:
            # パスの解決から停止に見せる（_busy を参照）
            with self._busy(path):
                os.mkdir(self._get_real_path(path))
            return SFTP_OK
        except Exception as e:
            _log_limited("mkdir error", f"[SFTP Server] mkdir error: {e}")
            return SFTP_FAILURE
    
    def rmdir(self, path):
        """ディレクトリを削除"""
        try:
            # パスの解決から停止に見せる（_busy を参照）。
            # リンクの先ではなくリンク自体を外す（ジャンクションは rmdir で外れる）
            with self._busy(path):
                os.rmdir(self._get_link_path(path))
            return SFTP_OK
        except Exception as e:
            _log_limited("rmdir error", f"[SFTP Server] rmdir error: {e}")
            return SFTP_FAILURE
    
    def chattr(self, path, attr):
        """ファイル属性を変更（SETSTAT）。

        サイズ・日時・パーミッションを要求どおり反映する。以前は st_mode
        だけを見て、サイズと日時は捨てたまま SFTP_OK を返していたため、
        truncate や日時保持（sftp -p）がエラーも出ないまま効かなかった。

        制限: uid/gid は Windows で意味を持たないので受け取っても無視する
        （この用途の SFTP クライアントは所有者を送ってこない）。開いている
        ハンドルへの FSETSTAT は paramiko の既定のまま「未対応」を返す。

        パスの解決から終わりまでを停止に見せる（_busy を参照）。切り詰め
        だけでなく、再起動の後に戻った旧 chmod・utime も、新しく受けた
        ファイルを読み取り専用にする・日時を書き換える
        """
        try:
            with self._busy(path):
                return self._chattr(path, attr)
        except Exception as e:
            # _chattr は自分で失敗を返すので、ここへ来るのは停止の後の要求だけ
            _log_limited("chattr error", f"[SFTP Server] chattr error: {e}")
            return SFTP_FAILURE

    def _chattr(self, path, attr):
        """chattr の本体"""
        try:
            real_path = self._get_real_path(path)
            if attr.st_size is not None:
                # 別の接続が書き込み中の保存先は切り詰めない。相手は成功で
                # 終わるのに、切り詰めた先頭が 0 で埋まって中身が壊れる。
                # 切り詰め終えるまで予約を持つ（reserve_for_truncate を参照）
                reserved = False
                if self._open_writers is not None:
                    reserved = self._open_writers.reserve_for_truncate(real_path)
                    if reserved is None:
                        _log_limited("truncate refused",
                                     f"[SFTP Server] truncate refused, open for writing: {real_path}")
                        if self._notify is not None:
                            self._notify("他の転送が書き込み中のため断りました: %s" % path)
                        return SFTP_FAILURE
                try:
                    os.truncate(real_path, attr.st_size)
                finally:
                    if reserved:
                        # 失敗しても外す。残すと、この接続が切れるまで
                        # その保存先へ誰も書けなくなる
                        self._open_writers.release(real_path)
            atime = attr.st_atime
            mtime = attr.st_mtime
            if atime is not None or mtime is not None:
                # 片方だけ指定されたら、もう片方は現在の値を保つ
                current = os.stat(real_path)
                os.utime(real_path,
                         (current.st_atime if atime is None else atime,
                          current.st_mtime if mtime is None else mtime))
            # 読み取り専用にする要求が先に効くと、同じ要求内の truncate や
            # utime が通らなくなるので、モードは最後に適用する
            if attr.st_mode is not None:
                os.chmod(real_path, attr.st_mode)
            return SFTP_OK
        except Exception as e:
            _log_limited("chattr error", f"[SFTP Server] chattr error: {e}")
            return SFTP_FAILURE


class SSHServerInterface(ServerInterface):
    """SSH サーバーインターフェース（1 本の接続につき 1 つ）"""
    
    def __init__(self, username, password, max_channels=None, peer="",
                 notify=None):
        super().__init__()
        self.username = username
        self.password = password
        # 同時に開いておけるチャネルの上限（None は上限なし）。断ったことは
        # 相手の IP（peer）を添えて診断の行へ、notify（1 行の文字列を
        # 受け取る）でパネルのログへ出す
        self._max_channels = max_channels
        self._peer = peer
        self._notify = notify
        # 開くのを許してまだ accept() されていない数と、accept() 済みで持って
        # いるチャネル。paramiko のチャネル表は弱参照なので、受け取った
        # チャネルは閉じるまでここで持つ（捨てると GC で閉じられる）
        self._channel_lock = threading.Lock()
        self._unaccepted = 0
        self._channels = []
        # subsystem の起動に成功したチャネル（1 本につき 1 回まで）。弱参照
        # なので、捨てられたチャネルは消える（paramiko のチャネル表も弱参照で、
        # 捨てられたチャネルへの要求は paramiko が読み捨てる）
        self._subsystem_started = weakref.WeakSet()
    
    def check_auth_password(self, username, password):
        """パスワード認証"""
        if username == self.username and password == self.password:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED
    
    def check_channel_request(self, kind, chanid):
        """チャネルリクエストの許可。

        同時に開いておける session チャネルは max_channels 本まで。上限なら
        OPEN_FAILED_RESOURCE_SHORTAGE で断る（相手には Resource shortage と
        理由が見える）。ハンドラが accept() で受け取ったチャネルは、閉じたら
        ここで枠を戻す。閉じる知らせは同じ接続の次の要求より先に届くので、
        閉じてすぐ開き直しても断らない。まだ accept() されていないチャネルは、
        閉じていても accept() されるまで枠を使う（ハンドラは届いたチャネルを
        待ち受けの accept() ですぐ取り出す）
        """
        if kind != 'session':
            return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED
        with self._channel_lock:
            self._channels[:] = [c for c in self._channels if not c.closed]
            if self._max_channels is None or \
                    self._unaccepted + len(self._channels) < self._max_channels:
                self._unaccepted += 1
                return paramiko.OPEN_SUCCEEDED
        # 知らせに失敗しても例外は外へ出さない（paramiko は接続ごと切る）
        try:
            _log_limited("channel refused",
                         f"[SFTP Server] Channel refused from {self._peer}: "
                         f"limit {self._max_channels} per connection")
            if self._notify is not None:
                self._notify("1 つの接続で同時に開けるセッションの上限"
                             "（%d 本）に達したため断りました" % self._max_channels)
        except Exception:
            pass
        return paramiko.OPEN_FAILED_RESOURCE_SHORTAGE

    def keep_channel(self, channel):
        """accept() で受け取ったチャネルを閉じるまで持つ。

        閉じた分はここでも手放す（channel が None なら手放すだけ）
        """
        with self._channel_lock:
            if channel is not None:
                self._unaccepted = max(0, self._unaccepted - 1)
                self._channels.append(channel)
            self._channels[:] = [c for c in self._channels if not c.closed]

    def check_channel_subsystem_request(self, channel, name):
        """subsystem の起動は 1 本のチャネルにつき 1 回だけ（RFC 4254 6.5）。

        paramiko の既定の実装は要求のたびにハンドラのスレッドを起こすので、
        同じチャネルへ繰り返し要求されると、チャネル数の上限を素通りして
        スレッドが積み上がる（実測: 20 回で 20 本）。起動に成功したチャネル
        への要求は、ハンドラを作る前に断る。セッションが終わった後も、同じ
        チャネルでは起動し直させない。記録するのは起動に成功したときだけで、
        断った要求（未知の名前など）の後は、同じチャネルで送り直せば起動
        できる。ハンドラの作成や起動の例外も記録しない（例外はこれまでどおり
        paramiko へ返し、paramiko は接続を切る）。1 本の接続の要求は
        paramiko の 1 本のスレッドが順に呼ぶので、確かめてから記録するまでの
        間に同じチャネルの要求が割り込むことはない
        """
        with self._channel_lock:
            if channel in self._subsystem_started:
                return False
        if not super().check_channel_subsystem_request(channel, name):
            return False
        with self._channel_lock:
            self._subsystem_started.add(channel)
        return True
    
    def get_allowed_auths(self, username):
        """許可する認証方法"""
        return 'password'


class SFTPServerManager(QObject):
    """SFTP サーバーマネージャー"""
    
    # シグナル定義
    started = pyqtSignal()
    stopped = pyqtSignal()
    client_connected = pyqtSignal(str)  # クライアントIP
    client_disconnected = pyqtSignal(str)  # クライアントIP
    client_activity = pyqtSignal(str, str)  # ip, message
    file_uploaded = pyqtSignal(str, str)  # クライアントIP, ファイル名
    file_downloaded = pyqtSignal(str, str)  # クライアントIP, ファイル名
    error_occurred = pyqtSignal(str)

    # 1 本の接続で同時に開けるチャネル（SFTP のセッション）の上限。
    # max_client_connections が数えるのは TCP の接続だけで、認証を通った
    # 相手は 1 本の接続の中でセッションを何本でも開け、その本数だけ
    # スレッドが立った（実測: 200 本）。OpenSSH の MaxSessions の既定値と
    # 揃える（多重化する OpenSSH の ControlMaster は 1 接続に複数開く）。
    # 接続の上限 32 本と合わせて、同時に開いておけるチャネルは最大 320 本。
    # SFTP のスレッドは、この数を超えて残りうる。閉じたチャネルの枠はすぐ
    # 戻るが、そのスレッドは、受け取り済みの要求の処理と、セッションの終わりに
    # 開いたまま残ったファイルの close（session_ended）を終えるまで残る（止まった
    # 共有フォルダの一覧や close を含む）。実測: 1 本の接続で、一覧を止めたまま
    # 開いて閉じるのを 30 回で 30 本。close を止め、ファイルを開いたままチャネルを
    # 閉じるのを 30 回で 30 本。止めないふつうのフォルダでも、1 本あたり LSTAT
    # 1000 個をまとめて送ってから閉じるのを 30 回で 30 本。どれも処理を終えると
    # 消えた
    MAX_CHANNELS_PER_CONNECTION = 10
    # 開いておけるファイルの数の上限。1 本の SFTP セッションあたりと、
    # サーバー全体（_OpenFiles を参照）。チャネル数の上限とは別に持つ。
    # 確かめた範囲では、OpenSSH の sftp/scp は 1 セッションで同時に 1 個しか
    # 開かない（実測）。WinSCP は並べて転送するとき、ファイルごとに別の接続を
    # 使う（公式の文書）。FileZilla と機器の copy は未確認。セッションあたりは
    # Windows 版 OpenSSH の sftp-server が 1 セッションで持てる記述子の数
    # （MAX_FDS = 256）に揃える。全体は CRT の記述子の上限（8192 個）の 1/4 に
    # して、残りを設定の保存・ログ・FTP/TFTP のファイル・名前解決に残す
    # （NetBelt 自身が普段使うのは数個。実測: 画面と SFTP サーバーを起動した
    # ままで 3 個）
    MAX_OPEN_FILES_PER_SESSION = 256
    MAX_OPEN_FILES_TOTAL = 2048
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.is_running = False
        self.server_socket = None
        self.server_thread = None
        self.client_threads = []
        # 受け付けたクライアントのソケット。stop() で閉じて、バナー待ちや
        # チャネル待ちで止まっているハンドラをその場で抜けさせる
        self._client_sockets = set()
        self._client_lock = threading.Lock()
        self._stop_event = threading.Event()
        # 書き込み用に開いているハンドルの一覧（SFTP のスレッドが登録する）と、
        # 停止のあとも書き込みを抱えたまま生き残ったスレッド
        self._open_writers = _OpenWriters()
        self._unfinished = []
        # SFTP で開いているファイルの数（接続・起動をまたいで 1 つを使い回す。
        # 停止しても 0 に戻さない。旧セッションのファイルは、記述子を閉じた
        # ときにここへ戻る）
        self._open_files = _OpenFiles(self.MAX_OPEN_FILES_PER_SESSION,
                                      self.MAX_OPEN_FILES_TOTAL)

        # 同時に受け付けるクライアント接続の上限。認証前の接続でも
        # スレッドと Transport を 1 つずつ消費するので、上限が無いと
        # 待受アドレス（0.0.0.0）へ届く任意のホストに資源を積まれる。
        # 他サーバと桁を揃える（TFTP は 16、Syslog TCP は 64）
        self.max_client_connections = 32
        # 認証前の接続を打ち切る期限（秒）。paramiko の既定値と同じだが、
        # 既定に頼らず明示して、枠が返る時間を上限側で決められるようにする
        self.banner_timeout_seconds = 15.0
        self.auth_timeout_seconds = 30.0
        # 接続がこの秒数黙ったら keepalive を送る。回線断などで相手が黙って
        # 消えると、TCP は送るものが無い限り気づけず、書き込みの予約
        # （_OpenWriters）がサーバーを止めるまで残って同じ名前へのアップロードを
        # 断り続ける。送れば TCP の再送が尽きたところで接続が切れ、予約が外れる。
        # 生きている相手は読み捨てるだけなので、黙っている書き手の予約は外さない。
        # 認証の期限と同じ桁にし、FTP のデータ接続の無通信期限（300 秒）より短くする
        self.keepalive_seconds = 30.0

        # GUI へ渡したまま、まだ処理されていない通知の件数の上限。
        # 認証を通さない TCP 接続→即切断だけで接続と切断の両方が出るので、
        # GUI が他の処理で塞がっている間に Qt の配送キューへ際限なく積み上がる
        # （実測: 20 秒で 13130 件・約 11MB）。32 接続の上限は切断ごとに枠が
        # 戻るので累積を止めない。パネルのログの行数上限が効くのは配送の後。
        # FTP の max_pending_notices・TFTP の同名の仕掛けと同じく、超過中は
        # 数えるだけにして、はけた時点で省略した件数を 1 行だけ出す。
        # 書き込みを断った通知（client_activity）も同じカウンタに数える。
        # 認証済みの相手が同じ名前への要求を繰り返すだけで、要求ごとに 1 件
        # 出る（実測: 5 秒で 10642 件）。数え違えないよう、この信号はすべて
        # 配送待ちに数えてから出す（_emit_activity と、省略件数の要約）
        self.max_pending_notices = 1000
        self._notice_lock = threading.Lock()
        self._pending_notices = 0
        self._dropped_notices = 0
        # 接続を届けたかを接続ごとに覚える（_client_lock の下で読み書きする）。
        # 届けた接続の切断を省くと、パネルの「接続クライアント: N」が戻らない
        self._notice_shown = {}
        # 自分の信号を自分でも受ける。待受スレッド・ハンドラから emit した分は
        # キュー経由で GUI スレッドへ届くので、呼ばれたことが
        # 「GUI が 1 件処理した」の合図
        for signal in (self.client_connected, self.client_disconnected,
                       self.client_activity):
            signal.connect(self._on_notice_delivered)

        # サーバー設定
        self.port = 2222
        self.root_dir = "./sftp_root"
        self.username = ""
        self.password = ""
        
        # ホストキーは start() で読み込む（起動を待たせないため遅延）
        self.host_key = None
    
    def _take_notice(self, force=False):
        """配送待ちを 1 件ぶん確保する。確保できたら True（呼び出し側が emit する）。

        上限に達している間は False にして省略件数へ足す。force は上限を
        超えても確保する（接続を届けた相手の切断。捨てると接続数が戻らない）
        """
        with self._notice_lock:
            if not force and self._pending_notices >= self.max_pending_notices:
                self._dropped_notices += 1
                return False
            self._pending_notices += 1
            return True

    def _take_closing_notice(self, shown):
        """切断を渡すかを決める。

        接続を届けた相手（shown が True）の切断は必ず渡す。接続を省いた相手
        （False）のものは渡さずに省略件数へ足し、配送待ちが 0 ならその場で
        要約を出す。記録が無い（None）ものは上限の範囲でだけ渡す
        """
        if shown:
            return self._take_notice(force=True)
        if shown is False:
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

        _notice_lock の中で呼ぶ。この 1 行も client_activity なので同じく数える
        （FTP と同じ）。数えずに出すと、届いたときに他の通知の分まで戻してしまう。
        枠は取り出すのと同じ錠の中で取る。錠を離してから取ると、その隙に
        別スレッドが枠を埋めて要約ごと省かれ、件数が失われる
        """
        if self._pending_notices or not self._dropped_notices:
            return 0
        dropped, self._dropped_notices = self._dropped_notices, 0
        self._pending_notices += 1
        return dropped

    def _emit_summary(self, dropped):
        """_take_summary で枠を取った要約を出す（錠の外で呼ぶ）"""
        if dropped:
            self.client_activity.emit(
                "", "表示が追いつかず %d 件の通知を省略しました" % dropped)

    def _on_notice_delivered(self, *_args):
        """GUI が通知を 1 件処理したので配送待ちを戻す（GUI スレッドで動く）"""
        with self._notice_lock:
            if self._pending_notices > 0:
                self._pending_notices -= 1
            dropped = self._take_summary()
        self._emit_summary(dropped)

    def _load_or_create_host_key(self):
        """ホストキーをユーザデータディレクトリから読み込む。無ければ生成して保存する。

        起動のたびに生成すると毎回ホストキーが変わり、一度接続したクライアントは
        次回から host key mismatch で接続を拒否する（実質2回目以降使えない）。
        """
        from .config_manager import app_data_dir
        key_path = app_data_dir() / "sftp_host_key"
        if key_path.exists():
            try:
                return paramiko.RSAKey(filename=str(key_path))
            except Exception as e:
                print(f"[SFTP Server] ホストキーの読み込みに失敗したため再生成します: {e}")
        key = paramiko.RSAKey.generate(2048)
        try:
            key.write_private_key_file(str(key_path))
        except Exception as e:
            # 保存できなくても起動はできる（次回また変わる点だけ不利）
            print(f"[SFTP Server] ホストキーを保存できませんでした: {e}")
        return key

    def start(self, port: int = 2222, root_dir: str = "./sftp_root", 
              username: str = "", password: str = ""):
        """SFTPサーバーを起動"""
        if self.is_running:
            self.error_occurred.emit("サーバーは既に実行中です")
            return False
        # 前回の停止のあとも書き込みを抱えたスレッドが残っている間は起動しない。
        # 生き残りは保存先のファイルを握ったままなので、新しい起動で同名の
        # アップロードを受けると、後から戻った旧 write()/close() が中身を混ぜる。
        # ここでは待たない（画面を固めない）。消えていれば通す（TFTP と同じ）
        if not self._previous_stop_finished():
            self.error_occurred.emit(PREVIOUS_STOP_INCOMPLETE_MESSAGE)
            return False

        # 空の資格情報でネットワークに晒さない。UI 側でも検証しているが、
        # ここでも拒否して弱い既定値のまま起動する経路を残さない。
        if not username or not password:
            self.error_occurred.emit("ユーザー名とパスワードを指定してください")
            return False
        # 復号できなかった暗号文をそのまま認証パスワードにしない（FTP と同じ）
        if PasswordCrypto().is_encrypted(password):
            self.error_occurred.emit(UNDECRYPTABLE_PASSWORD_MESSAGE)
            return False
        
        self.port = port
        self.root_dir = os.path.abspath(root_dir)
        self.username = username
        self.password = password
        # ファイアウォールは自動設定しない（3CDaemon 方式）。管理者昇格(UAC)を避けるため、
        # 受信許可は Windows 標準の初回プロンプト／既存の許可ルールに委ねる。
        # 自動で足すと、ポートを変えて使うたびポート名入りのルールが恒久登録され、
        # 停止しても消えずに残骸が増える。通らない環境は fix_firewall() で直す。
        print("[SFTP Server] ファイアウォール: 自動設定なし（Windowsの許可に委ねます）")
        
        # ルートディレクトリが存在しない場合は作成
        if not os.path.exists(self.root_dir):
            try:
                os.makedirs(self.root_dir)
                print(f"[SFTP Server] Created root directory: {self.root_dir}")
            except Exception as e:
                self.error_occurred.emit(f"ルートディレクトリの作成に失敗: {str(e)}")
                return False
        
        # ホストキーを用意する（初回のみ生成、以後は使い回す）
        if self.host_key is None:
            self.host_key = self._load_or_create_host_key()

        # 先にバインドまで済ませ、失敗を戻り値で返す。
        # スレッドの中でバインドすると、ポート使用中でも start() が True を
        # 返してしまい、UI が「実行中」のまま何も待ち受けない状態になる。
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            set_exclusive_bind(sock)
            sock.bind(('0.0.0.0', self.port))
            sock.listen(5)
            sock.settimeout(1.0)  # 停止できるようタイムアウトを設ける
        except OSError as e:
            try:
                sock.close()
            except Exception:
                pass
            self.error_occurred.emit(
                f"ポート {self.port} で待ち受けできません: {e}")
            return False
        self.server_socket = sock
        # 前の起動のセッションのファイルが閉じ終わっていなければ（共有フォルダの
        # close が止まっているなど）、その分は数に残り、閉じ終えるまで新しい
        # open に使えない。待たずに（画面を固めない）診断の行へ残す。
        # パネルのログへは、起動した後で同じ件数を 1 回だけ出す（_run_server）。
        # 待ち受けソケットを開いた後なので、書けなくても例外で抜けない（抜けると
        # ソケットが開いたまま残り、同じポートで起動できなくなる）
        still_open = self._open_files._in_use
        if still_open:
            _print_quietly(f"[SFTP Server] {still_open} file(s) from earlier "
                           f"sessions still open, counted toward the limit "
                           f"({self._open_files.total}) until closed")

        # サーバースレッドを起動。停止フラグは起動ごとに作り直して渡す。
        # 使い回して clear() すると、前回の stop() で抜けきらなかった
        # 待受スレッドまで「停止していない」ことになり、新しいルート・
        # 資格情報で接続を処理してしまう（FTP の _serve と同じ形）
        self._stop_event = threading.Event()
        self.server_thread = threading.Thread(
            target=self._run_server, args=(sock, self._stop_event, still_open),
            daemon=True)
        self.server_thread.start()
        
        return True
    
    def fix_firewall(self, port: int = 2222):
        """手動: Windows FW 受信許可を追加（管理者昇格/UAC）

        起動時には触らない（TFTP/FTP と同じ 3CDaemon 方式）。Windows の
        初回プロンプトを拒否したなどで接続が通らない環境の復旧用で、
        押したときだけ昇格する。
        """
        try:
            from .firewall import (combine_results, ensure_inbound_allow,
                                   ensure_self_program_allow)
            ok, msg = ensure_inbound_allow("SFTP Server", "TCP", port)
            print(f"[SFTP Server] ファイアウォール: {msg}")
            ok2, msg2 = ensure_self_program_allow()
            print(f"[SFTP Server] ファイアウォール(自exe): {msg2}")
            return combine_results([(ok, msg), (ok2, msg2)])
        except Exception as e:
            print(f"[SFTP Server] ファイアウォール設定エラー: {e}")
            return False, str(e)

    # 待受スレッドの終了を待つ上限。accept は 1 秒でタイムアウトするので
    # 通常はそれ以内に抜ける
    STOP_TIMEOUT_SECONDS = 3.0
    # 停止のとき、書き込み中のスレッドが抜けるのを待つ上限（全体で）。
    # 切断に気づけば数ミリ秒で抜けるので、残るのは止まっている分だけ
    WRITER_STOP_TIMEOUT_SECONDS = 1.0

    def stop(self):
        """SFTPサーバーを停止する。

        書き込みを抱えたスレッドが残らず終われたかを返す（残っている間は
        次の start() を断る。_previous_stop_finished を参照）
        """
        thread = self.server_thread
        # is_running で判定しない。あのフラグを立てるのはワーカーの先頭で、
        # start() はスレッドを起こした直後に戻るため、start() の直後に
        # 呼ばれると「まだ立っていない」窓で空振りし、待受が生き残る
        if thread is None or not thread.is_alive():
            return self._previous_stop_finished()

        # stop() の行は、ログへ書けなくても例外で抜けない（抜けると停止フラグを
        # 立てる前に戻り、待ち受けが動き続ける）
        _print_quietly("[SFTP Server] Stopping server...")
        # 停止フラグは接続一覧と同じロックの下で立てる。待受ループは
        # accept 復帰後に同じロックの下で「まだ停止していないか」を見て
        # から登録するので、どちらが先でも接続は必ずどちらかに閉じられる
        with self._client_lock:
            self._stop_event.set()
        self.is_running = False

        # サーバーソケットを閉じる
        if self.server_socket:
            try:
                self.server_socket.close()
            except Exception:
                pass

        # クライアントのソケットを先に閉じる。ハンドラはバナー待ち
        # （start_server）やチャネル待ち（accept(timeout=20)）で止まって
        # いることがあり、join だけだと 1 本につき 1 秒固まったうえに
        # スレッドが残り、あとで client_disconnected を破棄済みの
        # マネージャへ emit して落ちる。閉じればどちらもすぐ抜ける。
        # ソケット一覧とスレッド一覧は同じロックの下で取る。待受ループが
        # 両方を 1 回のロックで登録するので、「_client_sockets に居る接続は
        # 必ず client_threads にも居る」が保たれる。join はロックの外で
        # 行う（ハンドラの後始末が同じロックを取るため）
        with self._client_lock:
            sockets = list(self._client_sockets)
            clients = list(self.client_threads)
            self.client_threads.clear()
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

        # クライアント接続の終了を待つ
        for client in clients:
            if client.is_alive():
                client.join(timeout=1)
        # 待受スレッド自身も待つ。待たずに戻ると、直後にこのマネージャ
        # （QObject）が破棄されたとき、まだ走っているスレッドからの emit が
        # 解放済みオブジェクトへ届く（FTP と同じ構造）
        if thread is not threading.current_thread():
            thread.join(timeout=self.STOP_TIMEOUT_SECONDS)
        # 接続はすべて閉じた。書き込み用のハンドルを開いたまま生きている
        # スレッドは、切断に気づいて抜ける途中か、保存先への write()/close()
        # の中で止まっている（共有フォルダの遅延・切断など）。削除・改名・
        # SETSTAT・mkdir・rmdir の最中（パスの解決から）のスレッドも同じ
        # 一覧に載る（_OpenWriters.busy。停止フラグは上で立て終えているので、
        # この後に載る要求は busy が断る）。
        # 前者を取り違えないよう少しだけ待ち、それでも残った分を覚えて、
        # 消えるまで次の start() を断る
        deadline = time.monotonic() + self.WRITER_STOP_TIMEOUT_SECONDS
        for writer, _path in self._open_writers.alive():
            writer.join(timeout=max(0.0, deadline - time.monotonic()))
        for writer, path in self._open_writers.alive():
            _print_quietly(f"[SFTP Server] File operation still in progress "
                           f"after stop: {path}")
            if writer not in self._unfinished:
                self._unfinished.append(writer)
        # 間引いたまま出していない件数を残す（同じ種類の行がもう来なくても
        # 失わない）
        _diag_log.flush()
        self.stopped.emit()
        _print_quietly("[SFTP Server] Server stopped")
        return self._previous_stop_finished()

    def _previous_stop_finished(self):
        """前回の停止が終わっているか。今の状態だけを見て、待たない。

        書き込みを抱えて生き残ったスレッドのうち、終わった分は落とす
        """
        self._unfinished = [t for t in self._unfinished if t.is_alive()]
        return not self._unfinished
    
    def _run_server(self, sock, stop_event, held_open=0):
        """サーバーのメインループ

        sock と stop_event はこの起動のもの。停止待ちが期限切れになった後で
        起動し直されても、self の側（新しい起動）の停止フラグやソケットは
        見ない。held_open は start() が数えた、前の起動のセッションの
        まだ閉じ終わっていないファイルの数（パネルのログへ出す件数）。
        """
        try:
            # ソケットは start() でバインド済み

            # start() の直後に stop() されていたら、ここで引き返す。
            # 進むと started が stopped の後に飛び、UI が「起動中」へ戻る
            if stop_event.is_set():
                return

            self.is_running = True
            self.started.emit()
            # 前の起動のセッションのファイルが残っていれば、パネルのログにも
            # 起動のたびに 1 回だけ出す（件数は start() の診断の行と同じ）。
            # started と同じスレッドから出すので「サーバー起動」の行の後に
            # 届く。起動ごとに 1 行だけなので、配送待ちが上限でも省かない
            # （省くと要約の件数に紛れて分からなくなる）
            if held_open:
                self._take_notice(force=True)
                self.client_activity.emit("", EARLIER_SESSION_FILES_MESSAGE % (
                    held_open, self._open_files.total))
            print(f"[SFTP Server] Server started on port {self.port}")
            print(f"[SFTP Server] Root directory: {self.root_dir}")
            print(f"[SFTP Server] Username: {self.username}")
            
            while not stop_event.is_set():
                try:
                    # accept は従来どおり self.server_socket に対して行う
                    # （テストが差し替えて accept の直後を止める）。ただし
                    # 停止フラグと同じロックの下で読む。stop() はこのロックの
                    # 下でフラグを立てるので、読めたのは必ずこの起動のソケットで、
                    # 起動し直した後の新しいソケットではない
                    with self._client_lock:
                        if stop_event.is_set():
                            break
                        listener = self.server_socket
                    # クライアント接続を待つ
                    client_socket, client_addr = listener.accept()
                    # 停止判定・ソケット登録・ハンドラの起動とスレッド一覧への
                    # 追加を、すべて同じロックの下で済ませる。どこかで一度でも
                    # ロックを離すと、その隙間に stop() が入った接続は誰にも
                    # 閉じられず join もされず、ハンドラが停止後に起きて
                    # 破棄済みかもしれないマネージャへ emit する
                    accepted = False
                    notice = False
                    reject_reason = ""
                    with self._client_lock:
                        if stop_event.is_set():
                            try:
                                client_socket.close()
                            except OSError:
                                pass
                            break
                        if len(self._client_sockets) >= self.max_client_connections:
                            # 上限に達している。枠が空くまでは受け付けず、
                            # スレッドも Transport も作らずにその場で閉じる
                            reject_reason = (
                                f"connection limit reached "
                                f"({self.max_client_connections})")
                        else:
                            self._client_sockets.add(client_socket)
                            client_thread = threading.Thread(
                                target=self._handle_client,
                                args=(client_socket, client_addr),
                                daemon=True
                            )
                            try:
                                client_thread.start()
                            except Exception as e:
                                # 起こせなかったハンドラのソケットは誰も
                                # 閉じない。登録を戻し、下で閉じる
                                self._client_sockets.discard(client_socket)
                                reject_reason = f"cannot start handler: {e}"
                            else:
                                # 終わったスレッドを外してから足す（Syslog と同じ）。
                                # 外さないとサーバを止めるまで単調に増える。stop() が
                                # 同じリストを走査するので、差し替えずその場で入れ替える
                                self.client_threads[:] = [t for t in self.client_threads
                                                          if t.is_alive()]
                                self.client_threads.append(client_thread)
                                # 配送枠はこのロックの下で決めて覚える。
                                # ハンドラの後始末も同じロックを取るので、
                                # 切断側がこの記録より先に読むことはない
                                notice = self._take_notice()
                                self._notice_shown[client_socket] = notice
                                accepted = True
                                if notice:
                                    # 接続の知らせもこのロックの下で出す。
                                    # 離してから出すと、その隙間に切れた相手の
                                    # 切断の知らせ（ハンドラの finally も同じ
                                    # ロックを取る）に追い越され、パネルの
                                    # 「接続クライアント: N」が 1 件ずれたまま
                                    # サーバを止めるまで戻らない
                                    self.client_connected.emit(client_addr[0])

                    if not accepted:
                        try:
                            client_socket.close()
                        except OSError:
                            pass
                        _log_limited("rejected",
                                     f"[SFTP Server] Rejected {client_addr[0]}:"
                                     f"{client_addr[1]}: {reject_reason}")
                        continue

                    # 接続ごとの行も間引く（_LogLimiter を参照）
                    _log_limited("client connected",
                                 f"[SFTP Server] Client connected from {client_addr[0]}:{client_addr[1]}")

                except socket.timeout:
                    # タイムアウトは正常（停止チェックのため）
                    continue
                except Exception as e:
                    if stop_event.is_set():
                        break
                    print(f"[SFTP Server] Accept error: {e}")
                    
        except Exception as e:
            self.error_occurred.emit(f"サーバー起動エラー: {str(e)}")
            print(f"[SFTP Server] Server error: {e}")
        finally:
            # 後始末はこの起動の分だけ。起動し直されていたら is_running も
            # self.server_socket も新しい起動のものなので触らない
            if self._stop_event is stop_event:
                self.is_running = False
            try:
                sock.close()
            except OSError:
                pass
    
    def _handle_client(self, client_socket, client_addr):
        """クライアント接続を処理"""
        transport = None
        # この接続を受けた起動の停止フラグ。起動し直した後の新しいフラグは
        # 見ない（読んだ時点で停止が済んでいれば、ソケットはもう閉じている）
        stop_event = self._stop_event
        try:
            # SSHトランスポートを作成
            transport = paramiko.Transport(client_socket)
            # サーバー側のログは間引き口へ流す（_PARAMIKO_SERVER_LOG を参照）
            transport.set_log_channel(_PARAMIKO_SERVER_LOG)
            # 認証前の接続に期限を持たせる。黙り込んだ相手が枠を占有し
            # 続けると、上限を入れても正規の接続が入れなくなる
            transport.banner_timeout = self.banner_timeout_seconds
            transport.auth_timeout = self.auth_timeout_seconds
            # 鍵交換が済むまでの期限（受け付けから。下の待ちを参照）
            kex_deadline = (time.monotonic() + self.banner_timeout_seconds
                            + self.auth_timeout_seconds)
            transport.add_server_key(self.host_key)
            
            # SFTP サブシステムを登録する。
            # paramiko の既定の ServerInterface.check_channel_subsystem_request は
            # ここで登録したハンドラを引いて起動する実装なので、登録しないと
            # クライアントの subsystem('sftp') 要求が拒否され、チャネルが閉じる。
            # 断った書き込みなどは、相手の IP を添えてパネルのログへ出す。
            # 停止の後に積まれていた変更の要求は断る（_OpenWriters.busy）
            transport.set_subsystem_handler(
                'sftp', SFTPServer, SFTPServerHandler, root_dir=self.root_dir,
                open_writers=self._open_writers,
                notify=lambda message, ip=client_addr[0]:
                    self._emit_activity(ip, message),
                stop_event=stop_event, open_files=self._open_files)
            
            # SSHサーバーインターフェースを作成（チャネル数の上限は接続ごと）
            server = SSHServerInterface(
                self.username, self.password,
                max_channels=self.MAX_CHANNELS_PER_CONNECTION,
                peer=client_addr[0],
                notify=lambda message, ip=client_addr[0]:
                    self._emit_activity(ip, message))
            
            # SSHネゴシエーション開始。鍵交換にも受け付けからの期限を持たせる。
            # paramiko は相手の KEXINIT を処理した時点で handshake の時計を止め、
            # バナーの期限は 1 回の受信ごとに数え直すので、そこで黙る・少しずつ
            # 送る相手は切られず、枠を握り続ける
            negotiated = threading.Event()
            transport.start_server(event=negotiated, server=server)
            while (not negotiated.wait(0.1) and transport.is_active()
                   and not stop_event.is_set()
                   and time.monotonic() < kex_deadline):
                pass
            if not negotiated.is_set() or not transport.is_active():
                # 失敗の扱いは、待つ形の start_server と同じ（下の except が記録する）
                raise (transport.get_exception()
                       or paramiko.SSHException("Negotiation failed."))
            # 黙って消えた相手のセッションを終わらせる（keepalive_seconds を参照）。
            # 鍵交換が済んでから入れる。途中（相手の NEWKEYS 待ち）で送ろうと
            # すると受信が止まり、相手が後から NEWKEYS を送っても繋がらない
            transport.set_keepalive(self.keepalive_seconds)

            # 認証が済むまでは auth_timeout_seconds を期限に待つ。paramiko の
            # サーバー側は auth_timeout を見ないので、鍵交換の直後から 20 秒を
            # 数えると、認証に 20 秒より長く掛かった正規の相手を期限より前に切る
            channel = None
            deadline = time.monotonic() + self.auth_timeout_seconds
            while (channel is None and transport.is_active()
                   and not transport.is_authenticated()
                   and not stop_event.is_set()
                   and time.monotonic() < deadline):
                channel = transport.accept(timeout=0.5)
            # 認証が済んだら、クライアントがチャネルを開くのを待つ
            if channel is None and transport.is_authenticated():
                channel = transport.accept(timeout=20)
            if channel is None:
                _log_limited("no channel",
                             f"[SFTP Server] No channel from {client_addr[0]}")
                return
            server.keep_channel(channel)
            
            # SFTPServer の生成と起動は set_subsystem_handler 経由で paramiko が行う。
            # ここで手動生成しても start() されないため、転送は始まらない。
            
            # 接続が切れるか停止するまで待つ。その間に開かれた 2 本目以降の
            # チャネルも accept() で取り出し、閉じるまで持つ（keep_channel）。
            # 取り出さないと、閉じた後も server_accepts に参照が溜まる。
            # server_accepts から外すのは accept() だけにする（subsystem の
            # 要求の中で外すと、1 本目を上の accept より先に外して取り逃がし、
            # 20 秒後に動いているセッションごと切ることがある）
            while transport.is_active() and not stop_event.is_set():
                server.keep_channel(transport.accept(timeout=0.5))
            
        except Exception as e:
            _log_limited("client handler error",
                         f"[SFTP Server] Client handler error: {e}")
        finally:
            if transport:
                transport.close()
            client_socket.close()
            with self._client_lock:
                self._client_sockets.discard(client_socket)
                shown = self._notice_shown.pop(client_socket, None)
            # 接続を届けた相手の切断は必ず届ける。省くとパネルの
            # 「接続クライアント: N」が減らないまま残る
            if self._take_closing_notice(shown):
                self.client_disconnected.emit(client_addr[0])
            _log_limited("client disconnected",
                         f"[SFTP Server] Client disconnected from {client_addr[0]}")