"""
シリアルポート接続クラス
"""
import codecs
import serial
import serial.tools.list_ports
from PyQt6.QtCore import QObject, pyqtSignal
from typing import List, Dict, Optional
import queue
import threading
import time

from .unsendable import unsendable_notice


class _WriterHandoff:
    """ポートを閉じる役を、後始末と送信スレッドのどちらか一方に決める印。

    join が空振りしたときだけ、閉じる役が送信スレッドへ移る。判定と印付けを
    同じ錠の中で行うので、ちょうど一方だけが閉じる（二重 close も閉じ忘れも
    起きない）。
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.finished = False         # 送信スレッドがループを抜けた
        self.close_requested = False  # 閉じる役を送信スレッドへ渡した


class SerialConnection(QObject):
    """シリアルポート接続を管理するクラス"""
    
    # シグナル定義
    output_received = pyqtSignal(str)  # 受信データ
    connected = pyqtSignal()           # 接続成功
    disconnected = pyqtSignal()        # 切断
    error_occurred = pyqtSignal(str)   # エラー発生
    
    # 送信スレッドが、渡された送信を全部書き終えた（has_pending_sends が
    # False になった）。送信スレッドから出すので、受け手へはキュー接続で届く
    send_drained = pyqtSignal()
    
    def __init__(self, port: str, baudrate: int = 9600, parent: Optional[QObject] = None):
        """
        初期化
        
        Args:
            port: ポート名（例: COM3, /dev/ttyUSB0）
            baudrate: ボーレート（デフォルト: 9600）
            parent: 親オブジェクト
        """
        super().__init__(parent)
        self.port = port
        self.baudrate = baudrate
        self.serial_conn: Optional[serial.Serial] = None
        self._read_thread: Optional[threading.Thread] = None
        # 送信は GUI スレッドを止めないよう、専用スレッドがキューから書く
        self._send_queue: "queue.Queue[Optional[bytes]]" = queue.Queue()
        self._write_thread: Optional[threading.Thread] = None
        self._write_handoff: Optional[_WriterHandoff] = None
        self._is_connected = False
        self._should_stop = False
        # dispose() 済み（このオブジェクトは捨てられた）ことを覚えておく印。
        # _should_stop と違い connect() の入口で戻さないので、接続スレッドが
        # 動き出す前に着地した dispose() でも消えない
        self._disposed = False
        # set_baudrate と「開いたポートを serial_conn へ入れる」を直列にする。
        # 開いている最中に変えられた値を、開き終えたポートへ確実に届けるため
        self._baud_lock = threading.Lock()

    def connect(self) -> bool:
        """
        シリアルポートに接続

        Returns:
            接続に成功した場合True、失敗した場合False
        """
        try:
            if self._disposed:
                # 接続スレッドが動き出す前にタブが閉じられ、dispose() が先に
                # 走った。ここで印を無視して進むと、ポートは最後まで開くのに
                # 参照しているものが誰もいない状態になり、閉じる経路が無い
                # まま同じ COM への再接続が Access is denied になる
                return False

            # 既に接続されている場合は切断
            if self._is_connected:
                self.disconnect()
            
            # 開いている最中に dispose() されたことを、開き終わってから
            # 知るための印。ここで戻しておき、生成後にもう一度見る
            self._should_stop = False

            # シリアルポートを開く。開いている最中に set_baudrate されたか
            # を後で見分けるため、開くときに使った値を控えておく
            opened_at = self.baudrate
            port = serial.Serial(
                port=self.port,
                baudrate=opened_at,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=1,
                xonxoff=False,
                rtscts=False,
                dsrdtr=False
            )

            if self._should_stop:
                # 開いている間にタブが閉じられた（または後始末が走った）。
                # このまま続けると、閉じる経路の無いポートが開いたまま残り、
                # 同じ COM への再接続が Access is denied になる
                port.close()
                return False

            refused = None
            stopped = False
            with self._baud_lock:
                self.serial_conn = port
                if self._should_stop:
                    # 上の確認から serial_conn へ入れるまでの間に後始末が走った。
                    # dispose() は印を立ててから serial_conn を見るので、入れて
                    # すぐ印を見直せば、どちらかが必ずこのポートを閉じる。
                    # 入れる・見る・外すの間に呼び出しを挟まないので、ここで
                    # 閉じるのは後始末がこのポートを見ていないときだけになる
                    self.serial_conn = None
                    stopped = True
                # 開いている最中に set_baudrate されていたら、開くときに
                # 使った値は古い。開き終えたポートへ合わせ直す
                elif (self.baudrate != opened_at
                        and not self._apply_baudrate(port, self.baudrate)):
                    # ポートは開いたときの速度のまま。新しい値を名乗ると、
                    # 文字化けしているのに接続メッセージが違う速度を示す
                    refused = self.baudrate
                    self.baudrate = opened_at

            if stopped:
                try:
                    port.close()
                except Exception as e:
                    print(f"切断エラー: {e}")   # dispose と同じく握る
                return False
            if self._should_stop:
                # serial_conn へ入れた後に後始末が着地した。ポートは後始末が
                # 閉じるので、ここでは閉じない（二重の close を避ける）
                return False
            self._is_connected = True
            
            # 接続成功メッセージ
            self.output_received.emit(
                f"\r\n接続しました: {self.port} ({self.baudrate} baud)\r\n")
            if refused is not None:
                # 接続済みで拒まれたときと同じく、接続は保ってそう知らせる
                self.output_received.emit(
                    f"ボーレートを {refused} baud に変更できなかったため、"
                    f"{self.baudrate} baud のままです\r\n")
            self.connected.emit()
            
            # 読み取りスレッドを開始
            self._start_read_thread()
            
            return True
            
        except serial.SerialException as e:
            error_msg = f"接続失敗: {str(e)}"
            self.output_received.emit(f"\r\n{error_msg}\r\n")
            self.error_occurred.emit(error_msg)
            return False
        except Exception as e:
            error_msg = f"予期しないエラー: {str(e)}"
            self.output_received.emit(f"\r\n{error_msg}\r\n")
            self.error_occurred.emit(error_msg)
            return False
    
    def set_baudrate(self, baudrate: int) -> bool:
        """ボーレートを変える。開いているポートにはその場で反映する。

        機器側で `speed 115200` などを実行すると、機器のコンソールはその
        時点で新しい速度に切り替わる。こちらが旧速度のままだと画面が
        文字化けし、タブを閉じて繋ぎ直すしかなかった。

        pyserial は開いたポートの baudrate へ代入すると SetCommState で
        設定し直すので、ポートは開いたまま、読み取り・送信スレッドも
        止めずに済む。

        ポートが拒んだときは error_occurred を出さない。受け手の MainWindow
        はそれを接続エラーとして扱い、まだ使える接続を捨てて再接続待ちに
        入ってしまう。失敗は戻り値で返し、知らせ方は呼び出し側に任せる。

        Returns:
            反映できたら True。ポートが拒んだら False（値は元のまま）
        """
        with self._baud_lock:
            port = self.serial_conn
            if (port is not None and port.is_open
                    and not self._apply_baudrate(port, baudrate)):
                return False
            self.baudrate = baudrate
            return True

    @staticmethod
    def _apply_baudrate(port, baudrate: int) -> bool:
        """開いたポートのボーレートを変える。拒まれたら元の値へ戻して False。

        pyserial 3.5 は SetCommState を呼ぶ前に内部の値を書き換え、失敗しても
        戻さない。そのままだと、実際の速度（旧）とポートが名乗る速度（新）が
        食い違うので、元の値を代入し直す（実際の速度は変わっていない）。
        """
        old = port.baudrate
        try:
            port.baudrate = baudrate
            return True
        except (serial.SerialException, ValueError, OSError) as e:
            print(f"[Serial] ボーレートを変更できませんでした: {e}")
            try:
                port.baudrate = old
            except (serial.SerialException, ValueError, OSError):
                pass   # 抜かれたポートなどは戻すのも失敗しうる
            return False

    def dispose(self):
        """ポートを閉じて資源を手放す（切断の通知は出さない）

        機器側都合の切断や読み取りエラーを受けたあとの後始末で使う。
        ここで disconnected を出すと、いま処理中の切断処理がもう一度
        呼ばれて案内や後始末が二重になる。

        Windows の COM ポートは同一プロセス内でも排他なので、閉じずに
        参照だけ捨てると、同じ機器への再接続が Access is denied になる。

        これを呼んだあとの connect() は、何もせず False を返す。呼び出し元
        （タブを閉じたときの MainWindow）は dispose() の前に接続辞書から
        このオブジェクトを外しており、以後この接続を使う人はいないため。
        同じオブジェクトで繋ぎ直す場合は disconnect() を使う。

        残る制限: 接続スレッドが動き出す前の disconnect() は、繋ぎ直しの
        ために印を消すので取り消しにならない。利用者が明示的に切断してから
        タブを残す経路だけなので、この場合は接続が成立しても同じ
        オブジェクトが保持し続ける。

        残る制限: 呼び出し元（タブを閉じたときは GUI スレッド）を、
        読み取りスレッドと送信スレッドの join で最大 2 秒ずつ、合わせて
        最大約 4 秒止める。join が空振りした場合でも、残った送信スレッドは
        起動時のポートに束縛されているので、後の接続のポートへは書かない。
        空振りしたときはポートをここでは閉じず、閉じる役を送信スレッドへ
        渡すので、そのポートが閉じるのは書き込みが終わったあとになる。
        """
        self._disposed = True
        self._should_stop = True
        self._is_connected = False

        # 読み取りスレッドの終了を待つ（自分自身からの後始末では待てない）
        thread = self._read_thread
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=2)
        self._read_thread = None

        # 送信スレッドを先に終わらせる。溜まっている分は捨て、次の接続には
        # 新しいキューを使う（古い終端印が次の送信を巻き込まないように）。
        # ポートを閉じるより前に止めるのは、pyserial の write/flush と close
        # の間に同期が無く、待機中のハンドルを別スレッドから閉じるのが
        # Win32 では未定義の動作だから
        old_queue = self._send_queue
        self._send_queue = queue.Queue()
        old_queue.put(None)
        writer = self._write_thread
        handoff = self._write_handoff
        self._write_thread = None
        self._write_handoff = None
        handed_off = False
        if (writer is not None and writer.is_alive()
                and writer is not threading.current_thread()):
            writer.join(timeout=2)
            if handoff is not None:
                with handoff.lock:
                    if not handoff.finished:
                        # 時間切れ。pyserial の close() は CancelIoEx を投げた
                        # 直後にハンドルを閉じるので、write の中で待っている
                        # スレッドの足元からハンドルが消える（Win32 では
                        # 未定義の動作）。閉じる役は送信スレッドへ渡す
                        handoff.close_requested = True
                        handed_off = True

        # 接続が存在する場合は閉じる（送信スレッドへ渡した場合は向こうが閉じる）
        if not handed_off and self.serial_conn and self.serial_conn.is_open:
            try:
                self.serial_conn.close()
            except Exception as e:
                print(f"切断エラー: {e}")

        self.serial_conn = None

    def disconnect(self):
        """シリアルポートから切断（同じオブジェクトで繋ぎ直せる）"""
        self.dispose()
        # dispose() の印は「このオブジェクトは捨てた」意味なので、利用者が
        # 明示的に切断しただけの場合は消す。残すと次の connect() が
        # 取り消し扱いになり、繋ぎ直せなくなる
        self._disposed = False
        self.disconnected.emit()
    
    def _start_read_thread(self):
        """読み取りスレッドを開始"""
        # 後始末で終了を待てるよう、スレッドを保持する
        self._read_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._read_thread.start()

    def _read_loop(self):
        """データを継続的に読み取る"""
        # 受信の切れ目で割れた多バイト文字を、次の受信と繋いで復号する。
        # in_waiting > 0 で即読むので、9600bps では 3 バイト文字の途中で
        # 読むことが多く、受信ごとに復号すると日本語が頻繁に化ける
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        while self._is_connected and not self._should_stop:
            try:
                if self.serial_conn and self.serial_conn.is_open and self.serial_conn.in_waiting > 0:
                    # データを読み取り
                    data = self.serial_conn.read(self.serial_conn.in_waiting)

                    # デコードして出力
                    try:
                        text = decoder.decode(data)
                        if text:
                            self.output_received.emit(text)
                    except Exception as e:
                        self.error_occurred.emit(f"デコードエラー: {str(e)}")
                else:
                    # データがない場合は少し待つ
                    time.sleep(0.01)

            except serial.SerialException as e:
                self.error_occurred.emit(f"読み取りエラー: {str(e)}")
                self._is_connected = False
                break
            except Exception as e:
                self.error_occurred.emit(f"予期しないエラー: {str(e)}")
                break
        # 切れ目で終わった未完の文字を捨てない
        rest = decoder.decode(b'', final=True)
        if rest:
            self.output_received.emit(rest)
    
    def send_command(self, command: str):
        """
        コマンドを送信
        
        Args:
            command: 送信するコマンド
        """
        if not self._is_connected or not self.serial_conn or not self.serial_conn.is_open:
            self.error_occurred.emit("送信エラー: 接続されていません")
            return

        # GUI スレッドで write/flush を同期実行すると、送り終えるまで
        # 画面が止まる（9600 baud で 512 文字 ≈ 0.5 秒、300 baud ≈ 17 秒）。
        # 送信スレッドへ積んで、ここではすぐ戻る。順序はキューが保つ
        # コマンドを送信（改行は含めない - ターミナル側で処理済み）
        try:
            data = command.encode('utf-8')
        except UnicodeEncodeError as e:
            # 送れない文字（孤立したサロゲート）。例外をスロットの外へ流すと、
            # この区切りだけが黙って消え、前後の行が繋がって実行される。
            # 何も送らずに知らせる（貼り付けは端末の入口で丸ごと断っている）
            self.output_received.emit(
                "\r\n%s\r\n" % unsendable_notice(command, e.start))
            return
        self._ensure_write_thread()
        self._send_queue.put(data)

    def has_pending_sends(self) -> bool:
        """送信スレッドへ渡して、まだ書き終えていない送信があるか

        端末はこれが False になるまで次の区切りを渡さない。渡した分は
        こちらの列に移って取り消せなくなるので、未送信の分を端末の送信列に
        残しておくため（マクロやキープアライブの停止で取り除けるように）。
        """
        return self._send_queue.unfinished_tasks > 0

    def _ensure_write_thread(self):
        """送信スレッドが無ければ起こす（最初の送信時、または再接続後）"""
        thread = self._write_thread
        if thread is not None and thread.is_alive():
            return
        # キューと同じく、書き込み先のポートも起動時の値で束縛する。
        # self.serial_conn を読み直すと、join が空振りした古いスレッドが
        # 後の接続のポートへ前の接続の残りを書いてしまう
        self._write_handoff = _WriterHandoff()
        self._write_thread = threading.Thread(
            target=self._write_loop,
            args=(self._send_queue, self.serial_conn, self._write_handoff),
            daemon=True)
        self._write_thread.start()

    def _write_loop(self, send_queue, port, handoff):
        """キューに積まれた送信を、起動時のポートへ順に書く。None で終わる"""
        try:
            while True:
                data = send_queue.get()
                if data is None:
                    break
                self._write_one(port, data)
                # 書き終えた（書けなかった場合も）ことを数え、列が空になったら
                # 知らせる。端末はこれを待って次の区切りを渡す
                send_queue.task_done()
                if not send_queue.unfinished_tasks:
                    try:
                        self.send_drained.emit()
                    except RuntimeError:
                        pass   # 捨てられた接続（C++ 側が消えている）
        finally:
            self._finish_write_loop(port, handoff)

    def _write_one(self, port, data):
        """1 件をポートへ書く。失敗は知らせるだけで、送信スレッドは続ける"""
        if self._should_stop or port is None or not port.is_open:
            return
        try:
            port.write(data)
            port.flush()
        except serial.SerialException as e:
            # 後始末で閉じられた直後の失敗は、切断済みなので知らせない
            if self._should_stop:
                return
            self.error_occurred.emit(f"送信エラー: {str(e)}")
            self._is_connected = False
        except Exception as e:
            if self._should_stop:
                return
            self.error_occurred.emit(f"予期しないエラー: {str(e)}")

    def _finish_write_loop(self, port, handoff):
        """送信スレッドの後始末。閉じる役を渡されていればポートを閉じる。

        後始末の join が空振りした場合だけ役が回ってくる。渡されたかどうかの
        判定は dispose() と同じ錠の中で行うので、二重に閉じることはない。
        """
        with handoff.lock:
            handoff.finished = True
            should_close = handoff.close_requested
        if not should_close or port is None:
            return
        try:
            if port.is_open:
                port.close()
        except Exception as e:
            print(f"切断エラー: {e}")
    
    @property
    def is_connected(self) -> bool:
        """接続状態を取得"""
        return self._is_connected


def list_serial_ports() -> List[Dict[str, str]]:
    """
    利用可能なシリアルポートをリストアップ
    
    Returns:
        シリアルポート情報のリスト
        各要素は {'port': ポート名, 'description': 説明, 'hwid': ハードウェアID}
    """
    ports = []
    
    for port in serial.tools.list_ports.comports():
        ports.append({
            'port': port.device,
            'description': port.description,
            'hwid': port.hwid
        })
    
    return ports
