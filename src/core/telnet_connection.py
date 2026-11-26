"""Telnet接続管理"""
import codecs
import socket
import threading
import time
from typing import Optional
from PyQt6.QtCore import QObject, QTimer, pyqtSignal, pyqtSlot

from .send_backpressure import DrainWatcher, socket_writable, wait_writable
from .sockets import tcp_port_number
from .unsendable import unsendable_notice


class TelnetConnection(QObject):
    """Telnet接続を管理するクラス"""
    
    # シグナル定義
    output_received = pyqtSignal(str)  # 出力を受信
    connected = pyqtSignal()  # 接続成功
    disconnected = pyqtSignal()  # 切断
    error_occurred = pyqtSignal(str)  # エラー発生
    # 待たずに書けなかったソケットが、また書けるようになった（端末の
    # resume_send_queue へ繋ぐ）。見張りのスレッドから出すのでキュー接続で届く
    send_drained = pyqtSignal()
    # 送信の見張りを始められなかったので、GUI スレッドで調べ直してほしい
    # （_drain_backlogged。受信スレッドから出すとキュー接続で届く）
    _drain_retry_wanted = pyqtSignal()
    
    def __init__(self, host: str, port: int, username: str = "", password: str = "", 
                 parent=None):
        """
        初期化
        
        Args:
            host: ホスト名またはIPアドレス
            port: ポート番号（デフォルト: 23）
            username: ユーザー名（オプション）
            password: パスワード（オプション）
            parent: 親オブジェクト
        """
        super().__init__(parent)
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        
        self.socket: Optional[socket.socket] = None
        # 大きすぎるサブネゴシエーションを捨てた後、その終端 (IAC SE) が
        # 来るまで読み飛ばし続けるための状態。持ち越しを空にするだけだと
        # 「いま SB の途中にいる」ことまで忘れ、本体の続きが画面へ漏れる
        self._discarding_sb = False
        self.is_connected = False
        self._read_thread: Optional[threading.Thread] = None
        self._stop_reading = False
        # dispose() 済み（このオブジェクトは捨てられた）ことを覚えておく印。
        # _stop_reading と違い connect() の入口で戻さないので、接続スレッドが
        # 動き出す前に着地した dispose() でも消えない（SSH・シリアルと同じ）
        self._disposed = False
        # 画面の描き待ちが多すぎる間、受信を止めておくための関所
        # （TerminalWidget.output_gate。set_read_gate で受け取る）
        self._read_gate = None
        # ソケットへの書き込み（送信と交渉の応答）を直列にする錠。受信
        # スレッドの応答が、送っている区切りの途中へ割り込んで分かれないように。
        # GUI スレッドはこの錠を待たない（_write_pending）
        self._write_lock = threading.Lock()
        # 送信の背圧（has_pending_sends）。接続が成立したときに、その
        # ソケットに束縛して作る
        self._drain_watcher: Optional[DrainWatcher] = None
        # その見張りを始められないときの調べ直し（_retry_drain）を予約済みか。
        # 予約はいつも 1 本だけにする（GUI スレッドだけが触る）
        self._drain_retry_pending = False
        # 送る列: 交渉の応答（_out_replies）と、渡された送信（_out_data）のうち、
        # まだソケットへ書いていない分。応答を先に書く。錠が取れない・待たずに
        # 書けないときはここに残し、書けるようになったら（send_drained）
        # GUI スレッドで書き出す。_out_lock は列を触る間だけ持つ
        self._out_replies = bytearray()
        self._out_data = bytearray()
        self._out_lock = threading.Lock()
        self.send_drained.connect(self._write_pending_when_drained)
        self._drain_retry_wanted.connect(self._schedule_drain_retry)

    def set_read_gate(self, gate) -> None:
        """受信を止める合図（threading.Event）を受け取る

        set されている間だけソケットから読む。閉じている間は読まないので
        OS の受信バッファが埋まり、TCP のウィンドウが閉じて機器側が送るのを
        待つ。捨てずに待たせるので、記録には全量が残る。
        """
        self._read_gate = gate

    def _wait_while_gated(self) -> bool:
        """受信を止められていれば少し待つ。待ったなら True

        待ちは短く区切る。止められている間も、停止（_stop_reading）や
        切断に気づけるようにするため。
        """
        gate = self._read_gate
        if gate is None or gate.is_set():
            return False
        gate.wait(0.05)
        return True


    def connect(self) -> bool:
        """
        Telnet接続を開始
        
        Returns:
            bool: 接続成功時True
        """
        try:
            if self._disposed:
                # 接続スレッドが動き出す前にタブが閉じられ、dispose() が先に
                # 走った。ここで印を無視して進むと、TCP は最後まで張られる
                # のに参照しているものが誰もいない状態になり、閉じる経路が
                # 無いまま機器の vty 枠を掴んだままになる
                return False

            # 手編集の config.json などで "23" と文字列になっていると、
            # socket.connect は原因の分からない英語の例外で失敗し、true は
            # 1 番へ繋ぎに行く。SSH と同じ読み方で整数へそろえ、使えない値
            # なら機器へは何も繋がずに止める
            port = tcp_port_number(self.port)
            if port is None:
                self.error_occurred.emit(
                    "ポート番号 %r は使えないため、接続しませんでした。"
                    "機器の編集で 1〜65535 の整数を設定してください。"
                    % (self.port,))
                return False
            self.port = port

            # ソケット作成と接続。AF_INET 固定だと名前解決も IPv4 に限られ、
            # IPv6 の接続先が getaddrinfo の失敗として断られていた（SSH は
            # 繋がる）。名前を自分で解決し、1.3.4 と同じく IPv4 の結果が
            # あればそれだけを、無ければ IPv6 の結果を順に試す（OS の順の
            # まま試すと localhost は ::1 が先になり、IPv4 だけで待つ相手へ
            # 繋がるのが遅れ、時間切れもアドレスの数だけ伸びる）
            infos = socket.getaddrinfo(self.host, self.port, 0,
                                       socket.SOCK_STREAM)
            infos = [i for i in infos if i[0] == socket.AF_INET] or infos
            sock = None
            last_error = None
            for info in infos:
                if self._disposed:
                    # タブが閉じられた。次のアドレスへ新しく繋ぎに行かない
                    last_error = None
                    return False
                addr = info[4]
                host = addr[0]
                if len(addr) > 3 and addr[3]:
                    # IPv6 のスコープ（fe80::1%N の N）は文字列から外れて
                    # 返るので付け直す
                    host = "%s%%%d" % (host, addr[3])
                try:
                    sock = socket.create_connection((host, addr[1]),
                                                    timeout=10)
                    break
                except OSError as e:
                    last_error = e
            # 失敗の例外を持ったままにすると、例外 → traceback → このフレーム
            # → last_error の輪ができ、このオブジェクトが循環 GC まで残る
            # （socket.create_connection も同じ理由で手放している）
            if sock is None:
                try:
                    raise last_error
                finally:
                    last_error = None
            last_error = None
            if self._disposed:
                # 名前解決や TCP 接続を待っている間にタブが閉じられた。
                # 待っている間は self.socket が空で dispose() が閉じる相手が
                # 無かったので、ここで閉じる
                sock.close()
                return False
            self.socket = sock
            
            # タイムアウトを短く設定（ノンブロッキング読み取り用）
            self.socket.settimeout(0.1)
            
            # 背圧の見張りは、このソケットに束縛する（後の接続のソケットを見ない）
            sock = self.socket
            self._drop_pending()
            self._drain_watcher = DrainWatcher(
                lambda: self._send_backlogged(sock), self._announce_drained,
                wait=lambda: wait_writable(sock, 0.05))
            
            self.is_connected = True
            self.connected.emit()
            
            # 読み取りスレッドを開始
            self._stop_reading = False
            self._read_thread = threading.Thread(target=self._read_output, daemon=True)
            self._read_thread.start()
            
            # 自動ログイン処理（オプション）
            if self.username or self.password:
                # ユーザー名とパスワードは初期接続後に手動で入力される想定
                # 自動ログインが必要な場合は、ここでプロンプトを待って送信する
                pass
            
            return True
            
        except socket.timeout:
            self._report_connect_error(f"接続タイムアウト: {self.host}:{self.port}")
            return False
        except socket.error as e:
            self._report_connect_error(f"接続エラー: {str(e)}")
            return False
        except Exception as e:
            self._report_connect_error(f"予期しないエラー: {str(e)}")
            return False

    def _report_connect_error(self, message: str):
        """接続の失敗を知らせる（待ちの間に捨てられた接続なら黙って終わる）

        接続待ち（最大 10 秒）の間にタブが閉じられると、このオブジェクトは
        deleteLater で破棄されていることがあり、emit が RuntimeError になる。
        捨てられた接続の失敗は、もう誰も受け取らない。
        """
        if not self._disposed:
            self.error_occurred.emit(message)
    
    def dispose(self):
        """ソケットを閉じて資源を手放す（切断の通知は出さない）

        機器側都合の切断やエラーを受けたあとの後始末で使う。ここで
        disconnected を出すと、いま処理中の切断処理が再入する。

        これを呼んだあとの connect() は、何もせず False を返す。呼び出し元
        （MainWindow._close_connection / _dispose_connection）は dispose() の
        前に接続辞書からこのオブジェクトを外しており、以後この接続を使う人は
        いないため。同じオブジェクトで繋ぎ直す場合は disconnect() を使う。
        """
        self._disposed = True
        self._stop_reading = True
        self.is_connected = False

        # 送信の背圧の見張りを止める。相手が読まないまま詰まっていても、
        # ここで終わる（以後は send_drained を出さない）
        watcher, self._drain_watcher = self._drain_watcher, None
        if watcher is not None:
            watcher.stop()
        # 書き残しは捨てる（繋ぎ直した先へ古い残りを書かない）
        self._drop_pending()

        if self._read_thread and self._read_thread.is_alive():
            self._read_thread.join(timeout=2)

        if self.socket:
            try:
                self.socket.close()
            except Exception:
                pass
            self.socket = None

    def disconnect(self):
        """Telnet接続を切断（同じオブジェクトで繋ぎ直せる）"""
        self.dispose()
        # dispose() の印は「このオブジェクトは捨てた」意味なので、利用者が
        # 明示的に切断しただけの場合は消す。残すと次の connect() が
        # 取り消し扱いになり、繋ぎ直せなくなる
        self._disposed = False
        self.disconnected.emit()
    
    def send_command(self, command: str):
        """
        コマンドを送信（キー入力をそのまま送信）
        
        制限（既知・意図的）: NVT（RFC 854）では CR の後に LF か NUL を
        付けるが、ここはキー入力をそのまま流すので Enter は CR 単独
        （0x0d）で出る。Cisco IOS や netkit telnetd は CR 単独で行を
        確定するため実機では顕在化しない。CR LF へ変換すると、LF を
        別の改行として扱う機器で Enter のたびに空行が増えるので、
        実機で確かめられるまで変えない。
        
        Args:
            command: 送信するコマンド（1文字または制御文字）
        """
        if not self.is_connected or not self.socket:
            return
        
        try:
            # キー入力をそのまま送信
            # Enterキーは'\r'として送られてくる
            # 送る列の後ろへ足してから書く（書き残しを後の打鍵が追い越さない）。
            # 背圧の判定のあとで受信スレッドが錠を取って書けずにいても、
            # GUI スレッドはその錠を待たない（待つと GUI 全体が固まり、
            # 切断の操作もできなくなる）。書けなかった分は列に残る
            data = command.encode('utf-8')
            with self._out_lock:
                self._out_data += data
            self._write_pending()
        except socket.error as e:
            self._report_send_error(e)
        except UnicodeEncodeError as e:
            # 送れない文字（孤立したサロゲート）。切断として扱わず、何も
            # 送らずに知らせる（貼り付けは端末の入口で丸ごと断っている）
            self.output_received.emit(
                "\r\n%s\r\n" % unsendable_notice(command, e.start))
        except Exception as e:
            self.error_occurred.emit(f"送信エラー: {str(e)}")

    def _report_send_error(self, e):
        """送信の失敗を知らせて切断として扱う（GUI スレッドから呼ぶ）"""
        self.error_occurred.emit(f"送信エラー: {str(e)}")
        if self.is_connected:
            self.is_connected = False
            self.disconnected.emit()

    # 1 回の send に渡す上限
    WRITE_PIECE = 16384
    # 書き出せずに溜めておく交渉の応答の上限（超えたら受信を止める）。
    # 普通の機器の応答は数十バイトで収まる
    MAX_PENDING_REPLIES = 64 * 1024

    def _write_pending(self) -> bool:
        """送る列を、待たずに書ける分だけ書く。書き残したら True（見張りが知らせる）

        書き込みの錠は待たずに取る。取れなければ書かない（いま書いている側が
        続けて書くか、錠が空いたら見張りが知らせる）。錠を持っている間も
        ソケットを待たない（書ける間だけ書く）。相手が本当に閉じたなどの
        失敗は OSError のまま投げる（列は捨てる）。
        """
        while True:
            # 見張りを先に読む。後始末（dispose）は is_connected を先に
            # 落とすので、見張りが無いのに接続中と読み違えない
            watcher, sock = self._drain_watcher, self.socket
            if not self.is_connected or sock is None:
                self._drop_pending()
                return False
            if not (self._out_replies or self._out_data):
                return False
            if watcher is None:
                # 見張りが無い（接続の手順を通っていない）: 待たずに書けるかを
                # 調べられないので、これまでどおり全部を sendall で書く
                with self._write_lock:
                    with self._out_lock:
                        data = bytes(self._out_replies + self._out_data)
                        self._out_replies, self._out_data = bytearray(), bytearray()
                    sock.sendall(data)
                return False
            if self._write_lock.acquire(blocking=False):
                try:
                    self._write_nowait(sock)
                except OSError:
                    self._drop_pending()   # どこへ届いたか分からない残りは書かない
                    raise
                finally:
                    self._write_lock.release()
                if not (self._out_replies or self._out_data):
                    return False
            if self._drain_backlogged(watcher):
                return True
            # 錠が空いて書けるようになった。もう一度書く

    def _write_nowait(self, sock):
        """錠を持った状態で、ソケットへ待たずに書ける間だけ送る列を書く

        応答を先に書く。応答が残っている間は送信を書かないので、途中まで
        書いた IAC の列の間へデータが入らない。後から積まれた応答は、書き
        残した送信の前へ出る（送信は UTF-8 なので 0xFF を含まず、データの
        どのバイトの間へ IAC の列が入っても相手は読み分けられる）。
        """
        while True:
            with self._out_lock:
                buf = self._out_replies or self._out_data
                head = bytes(buf[:self.WRITE_PIECE])
            if not head or not socket_writable(sock):
                return
            try:
                # send は送れたバイト数を返す。その分だけ列を進める
                sent = sock.send(head)
            except socket.timeout:
                return   # 書けると出たのに入らなかった。残りは見張りに任せる
            with self._out_lock:
                del buf[:sent]

    def _drop_pending(self):
        """送る列を捨てる（切断・後始末・繋ぎ直し）"""
        with self._out_lock:
            self._out_replies, self._out_data = bytearray(), bytearray()

    @pyqtSlot()
    def _write_pending_when_drained(self):
        """見張りが書けるようになったと知らせた（GUI スレッドで受ける）

        最後の区切りが書き切れず、端末に渡す物が無くなっていると、端末は
        続きを呼ばない。送る列の残りはここで書く。
        """
        try:
            self._write_pending()
        except OSError as e:
            self._report_send_error(e)

    def has_pending_sends(self) -> bool:
        """いま区切りを渡されても、待たずには書けないか（端末の set_send_backlog 用）

        相手の読むのが遅いと OS の送信バッファが空かず、sendall は
        ソケットの時間切れ（0.1 秒）で途中までしか送れずに失敗する。どこまで
        送れたかは分からないので、切断として扱うしかなかった。先に送る列を
        書き、それが残るか、待たずに書けない間は端末に次を渡させず、未送信の
        分を端末の列に残す。書けるようになったら send_drained で知らせる。
        """
        watcher = self._drain_watcher
        if watcher is None:
            return False
        try:
            if self._write_pending():
                return True
        except OSError as e:
            self._report_send_error(e)
            return False
        return self._drain_backlogged(watcher)

    def _drain_backlogged(self, watcher) -> bool:
        """watcher.check() と同じ（待たずに書けないなら見張りを始めて True）

        見張りのスレッドを作れない（Thread.start の RuntimeError）ときも True を
        返して送る列に残し、GUI スレッドのタイマーで調べ直す（_retry_drain）。
        例外をそのまま投げると、送信は『送信エラー』として切断に、受信
        スレッドの交渉の応答は『読み取りエラー』として切断になり、端末の送信の
        列は send_drained が来ないまま止まっていた。GUI スレッドと受信スレッドの
        両方から呼ぶので、予約はシグナルで GUI スレッドに頼む。
        """
        try:
            return watcher.check()
        except RuntimeError:
            try:
                self._drain_retry_wanted.emit()
            except RuntimeError:
                pass   # 捨てられた接続（C++ 側が消えている）
            return True

    @pyqtSlot()
    def _schedule_drain_retry(self):
        """調べ直しを予約する（GUI スレッドで受ける。予約済みなら足さない）"""
        if not self._drain_retry_pending:
            self._drain_retry_pending = True
            QTimer.singleShot(int(DrainWatcher.POLL_SECONDS * 1000),
                              self._retry_drain)

    @pyqtSlot()
    def _retry_drain(self):
        """予約した調べ直し（送信の見張りを始められなかったとき）。書けるなら send_drained を出す"""
        self._drain_retry_pending = False
        watcher = self._drain_watcher
        if watcher is None or self._drain_backlogged(watcher):
            return   # 後始末済み・まだ書けない（見張りか、次の調べ直しが知らせる）
        self._announce_drained()

    def _send_backlogged(self, sock) -> bool:
        """sock へ待たずに書けないなら True（見張りの判定）

        錠が取られている（ほかのスレッドが書いている）間も True にする。
        空いたら知らせ、GUI スレッドが送る列の続きを書く。
        閉じたとき・判定できないときは False（送らせれば送信エラーとして知らせる）。
        """
        if not self.is_connected:
            return False
        if self._write_lock.locked():
            return True
        return not socket_writable(sock)

    def _announce_drained(self):
        """見張りのスレッドから、また書けるようになったことを知らせる"""
        try:
            self.send_drained.emit()
        except RuntimeError:
            pass   # 捨てられた接続（C++ 側が消えている）

    def _read_output(self):
        """バックグラウンドで出力を読み取る"""
        # UTF-8 の途中で切れた分はデコーダの中に残り、次の受信と繋がる。
        # 溜めて閾値で強制復号すると、先頭バイトだけが化けたうえ、続きの
        # プロンプトが次に閾値を超えるまで画面に出なかった
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        pending = b''     # 途中で切れた制御シーケンス（次の受信と繋げる）

        while not self._stop_reading and self.is_connected:
            try:
                if self._wait_while_gated():
                    continue
                if len(self._out_replies) > self.MAX_PENDING_REPLIES:
                    # 書き出せない交渉の応答が溜まりすぎた（相手が読まずに
                    # 交渉だけを送り続けている）。書き出されるまで受信を止め、
                    # TCP で相手を待たせる。錠は持たないので送信・切断は止まらない
                    time.sleep(0.05)
                    continue
                if self.socket:
                    try:
                        data = self.socket.recv(4096)
                        if data:
                            # Telnet制御シーケンスの処理。途中で切れた分は
                            # pending に残し、次の受信の先頭へ繋ぐ
                            clean, pending = self._process_telnet_commands(
                                pending + data)
                            text = decoder.decode(clean)
                            if text:
                                self.output_received.emit(text)
                        else:
                            # データがない場合は接続が閉じられた
                            if self.is_connected:
                                self.is_connected = False
                                self.disconnected.emit()
                            break
                    except socket.timeout:
                        # タイムアウトは正常（ノンブロッキング読み取り）
                        time.sleep(0.01)
                    except socket.error:
                        # ソケットエラーは切断
                        if self.is_connected:
                            self.is_connected = False
                            self.disconnected.emit()
                        break
                else:
                    break
                    
            except Exception as e:
                if self.is_connected:
                    self.error_occurred.emit(f"読み取りエラー: {str(e)}")
                    self.is_connected = False
                    self.disconnected.emit()
                break
        # 切れ目で終わった未完の文字を捨てない
        rest = decoder.decode(b'', final=True)
        if rest:
            self.output_received.emit(rest)

    # 未完のシーケンスを持ち越す上限。壊れた相手が IAC SB を送り続けて
    # 終端を寄こさない場合に、際限なく溜め込まないようにする。
    # 実際のサブネゴシエーションは数十バイトで収まる。
    MAX_PENDING_BYTES = 4096

    @staticmethod
    def _find_sb_end(data: bytes, start: int):
        """サブネゴシエーションの終端 IAC SE を探す。

        `find(b"\\xff\\xf0")` では足りない。本文の中の 0xFF は IAC IAC と
        エスケープされて届くので、`0xFF 0xFF 0xF0` が並ぶと 2 つ目の
        0xFF と 0xF0 を終端と誤認し、残りの本文が画面へ漏れる。
        IAC の次のバイトを見て 1 組ずつ進める。

        Returns:
            (終端 IAC の位置, 末尾に残った対の無い IAC の数)。
            終端が無ければ位置は None。末尾が IAC 単独で終わっている
            場合は 1 を返すので、呼び出し側はそのバイトを次の受信へ
            持ち越せる（次の受信の先頭が SE や IAC と対になる）。
        """
        IAC, SE = 255, 240
        j = start
        while j < len(data):
            if data[j] != IAC:
                j += 1
                continue
            if j + 1 >= len(data):
                return None, 1
            if data[j + 1] == SE:
                return j, 0
            # IAC IAC（エスケープ）や、本文中のその他の IAC x は 1 組で飛ばす
            j += 2
        return None, 0

    def _process_telnet_commands(self, data: bytes):
        """
        Telnet制御コマンドを処理

        シーケンスは TCP の切れ目をまたぐ。途中で切れた分をその場で
        捨てたり通常データとして出したりすると、0xFF が画面へ漏れて
        UTF-8 デコードを壊し、応答も返せずに機器が待ち続ける。
        揃っていない分は次の受信まで持ち越す。

        制限（既知・意図的）: オプションは一律に拒否する（DO には
        WONT、WILL には DONT）。Python の telnetlib と同じ方針で、
        状態を持たなくても再交渉のループに陥らない。ただし端末側の
        ローカルエコーも持たないため、RFC 857 どおり DONT ECHO を
        受けてエコーを止める機器では、入力中の文字が画面に出ない。
        Cisco IOS や Linux の telnetd はエコーを pty／回線側で行う
        のでこの条件には当たらない。WILL ECHO へ DO を返す方式に
        変えるなら、素朴な実装との交渉ループを防ぐ状態管理
        （RFC 1143 の Q 法）が要る。実機で確かめられるまで変えない。

        Args:
            data: 受信データ（前回の持ち越しを先頭に連結したもの）

        Returns:
            (画面へ出すデータ, 次の受信へ持ち越す未完のシーケンス)
        """
        # Telnet制御シーケンス
        # IAC (Interpret As Command) = 0xFF (255)
        IAC = 255
        DONT = 254
        DO = 253
        WONT = 252
        WILL = 251
        SB = 250  # Subnegotiation Begin
        SE = 240  # Subnegotiation End
        
        output = bytearray()
        pending = b''
        i = 0

        # 直前に大きすぎるサブネゴシエーションを捨てていたら、その終端が
        # 来るまで読み飛ばす。ここで普通のデータとして扱うと、本体の続きが
        # 画面へ漏れ、終端の IAC SE だけがコマンドとして消費されて
        # 以後の解釈もずれる。
        if self._discarding_sb:
            end, dangling = self._find_sb_end(data, 0)
            if end is None:
                # 終端がまだ来ない。末尾が IAC 単独なら次の受信へ持ち越す。
                # 捨てると、次の受信が SE で始まる（終端が切れ目で割れた）
                # ときに二度と再同期できず、以後の受信を全部捨て続ける
                if dangling:
                    return b'', data[-dangling:]
                return b'', b''
            self._discarding_sb = False
            data = data[end + 2:]

        while i < len(data):
            if data[i] != IAC:
                # 通常のデータ
                output.append(data[i])
                i += 1
                continue

            # ここから IAC。揃っていなければ次の受信まで持ち越す。
            # 通常データとして出すと 0xFF が画面へ漏れる。
            if i + 1 >= len(data):
                pending = data[i:]
                break

            cmd = data[i + 1]

            if cmd == IAC:
                # IAC IAC = エスケープされた 0xFF
                output.append(IAC)
                i += 2
            elif cmd in (DO, DONT, WILL, WONT):
                # 3バイトコマンド: IAC + CMD + OPTION
                if i + 2 >= len(data):
                    # オプションが次の受信に入っている。捨てると応答も
                    # 返せず、待っている機器はプロンプトを出さない
                    pending = data[i:]
                    break
                option = data[i + 2]
                # 基本的な応答: DOに対してWONT、WILLに対してDONT
                if cmd == DO:
                    # 要求された機能を拒否
                    self._send_telnet_command(bytes([IAC, WONT, option]))
                elif cmd == WILL:
                    # 提案された機能を拒否
                    self._send_telnet_command(bytes([IAC, DONT, option]))
                i += 3
            elif cmd == SB:
                # サブネゴシエーション: IAC SB ... IAC SE まで読み飛ばす。
                # 本文の IAC IAC を終端と見誤らないよう、1 組ずつ進める
                end, _ = self._find_sb_end(data, i + 2)
                if end is None:
                    # 終端がまだ来ていない。破棄すると以降の本文まで失う
                    pending = data[i:]
                    break
                i = end + 2
            else:
                # その他のコマンドは2バイトとして扱う
                i += 2

        if len(pending) > self.MAX_PENDING_BYTES:
            # 終端を寄こさない相手。溜め込み続けるより捨てる。
            # ただし SB の途中なら、終端が来るまで読み飛ばす状態を残す。
            # 空にするだけだと、続きを通常データとして画面へ出してしまう。
            print("[Telnet] 未完の制御シーケンスが大きすぎるため破棄しました")
            self._discarding_sb = pending[:2] == bytes([IAC, SB])
            if self._discarding_sb:
                # 捨てる分の末尾が対の無い IAC なら、それだけは次の受信へ
                # 持ち越す。ここで捨てると、次の受信が SE で始まった
                # （終端が切れ目で割れた）ときに終端を見つけられず、
                # 以後の受信を全部捨て続ける。末尾 1 バイトで判定すると
                # 本文中の IAC IAC まで持ち越して次の SE を終端と誤認
                # するので、_find_sb_end の dangling で数える。
                _, dangling = self._find_sb_end(pending, 2)
                pending = pending[-dangling:] if dangling else b''
            else:
                pending = b''

        return bytes(output), pending
    
    def _send_telnet_command(self, command: bytes):
        """
        Telnetコマンドを送信

        交渉の応答は3バイトで1つの意味を持つ。send は送れたバイト数を
        返すだけなので、途中までしか出ないと相手から見て交渉が成立せず、
        残りは次の送信にくっついて本文として届く（WONT と DONT が
        ff ff ＝エスケープされた 0xFF 1バイトに化ける）。送れたバイト数で
        位置を進めて送り切る。

        受信スレッド（唯一の読み手）から呼ばれるので、書けるまで待たない。
        貼り付けの途中などで送信バッファが埋まっているときに送り切るまで
        送り直すと、その間は受信が止まる。出力を書き終えてから次の入力を
        読む相手とは互いの受信を待ち合い、接続中のまま送受信が止まった。
        応答は送る列（送信の持ち越しより先）へ積み、待たずに書ける分だけ
        ここで書く。残りは書けるようになったら GUI スレッドが書く。

        Args:
            command: 送信するコマンド
        """
        if self.socket and self.is_connected:
            with self._out_lock:
                self._out_replies += command
            try:
                self._write_pending()
            except OSError as e:
                # 裸の except は KeyboardInterrupt まで飲む。送信の失敗は
                # OSError（socket.error を含む。書けないだけなら列に残る）
                # だけを捕まえ、黙って落とさず操作者へ知らせる。
                # 相手が RST で消えたあとは、同じ受信に入っていた交渉の応答を
                # 書くたびに同じ失敗になる（1 回の受信で最大約 1,365 件）。
                # 接続を落としてから 1 回だけ知らせる。以後の応答は書かず、
                # 受信ループも次の周で抜ける
                if self.is_connected:
                    self.is_connected = False
                    self.error_occurred.emit(f"Telnet交渉の応答を送信できませんでした: {str(e)}")
