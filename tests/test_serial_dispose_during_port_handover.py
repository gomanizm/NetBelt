"""ポートを開き終えてから serial_conn へ入れるまでの間に dispose() が
走りきっても、開いたポートが閉じられることを検証する。

connect() は開いた直後に _should_stop を確かめ、そのあと _baud_lock の中で
serial_conn へポートを入れる。この間に dispose()（タブを閉じたときの後始末）
が終わると、dispose は serial_conn がまだ None なので何も閉じず、あとから
入ったポートを閉じる人がいなくなる。残ったポートは、その接続のオブジェクトが
回収されるまで開いたままになる（pyserial は回収のときに閉じる）。タブを
閉じた場合は接続スレッドが終わった時点で閉じるが、「切断」の場合はタブが残って
接続を握り続けるので、そのタブを閉じるか同じ機器へ繋ぎ直すまで開いたままで、
そのあいだ同じ COM ポートを使う別の機器の項目からは繋げない。

順番は、connect() が _baud_lock を取りに来たところでテスト側が本物の錠を
握って待たせることで強制する（実在のシリアルポートは開かない）。
"""
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, "src")

from PyQt6.QtCore import Qt  # noqa: E402


class _IdlePort:
    """開いているが何も送ってこないポート。"""

    def __init__(self, *args, **kwargs):
        self.is_open = True
        self.in_waiting = 0
        self.close_calls = 0

    def read(self, n):
        return b""

    def close(self):
        self.close_calls += 1
        self.is_open = False


class _SignallingLock:
    """取りに来たことを合図してから、本物の錠を取る包み。"""

    def __init__(self, real):
        self.real = real
        self.reached = threading.Event()

    def __enter__(self):
        self.reached.set()
        self.real.acquire()
        return self

    def __exit__(self, *exc):
        self.real.release()
        return False


class SerialDisposeDuringPortHandoverTest(unittest.TestCase):
    def _conn(self):
        from core.serial_connection import SerialConnection
        conn = SerialConnection("COM99", 9600)
        self.outputs = []
        self.connected_count = 0

        def on_connected():
            self.connected_count += 1

        # 接続スレッドから出るので、イベントループ無しでも届くよう直接つなぐ
        conn.output_received.connect(
            self.outputs.append, Qt.ConnectionType.DirectConnection)
        conn.connected.connect(
            on_connected, Qt.ConnectionType.DirectConnection)
        return conn

    def test_dispose_between_open_check_and_assignment_closes_the_port(self):
        """開いた直後の確認と serial_conn への代入の間に dispose が走りきっても、
        ポートを閉じて接続を成立させない。"""
        conn = self._conn()
        opened = []

        def open_port(*args, **kwargs):
            port = _IdlePort()
            opened.append(port)
            return port

        real = conn._baud_lock
        gate = _SignallingLock(real)
        conn._baud_lock = gate
        result = {}

        real.acquire()
        try:
            with mock.patch("core.serial_connection.serial.Serial",
                            side_effect=open_port):
                worker = threading.Thread(
                    target=lambda: result.setdefault("ok", conn.connect()),
                    daemon=True)
                worker.start()
                self.assertTrue(gate.reached.wait(5),
                                "connect が serial_conn へ入れる手前まで来ない")
                # 開いた直後の確認は過ぎている。ここで後始末が走りきる
                conn.dispose()
        finally:
            real.release()
        worker.join(5)
        self.assertFalse(worker.is_alive(), "connect が戻らない")

        self.assertEqual(len(opened), 1)
        port = opened[0]
        self.assertFalse(port.is_open, "後始末と重なったポートが開いたまま残っている")
        self.assertFalse(result["ok"], "後始末されたのに接続成功を返している")
        self.assertIsNone(conn.serial_conn, "閉じたポートへの参照が残っている")
        self.assertFalse(conn.is_connected)
        self.assertEqual(self.connected_count, 0, "connected を出している")
        self.assertFalse(any("接続しました" in s for s in self.outputs),
                         "「接続しました」を出している")
        self.assertIsNone(conn._read_thread, "読み取りスレッドを始めている")

    def test_plain_connect_still_succeeds(self):
        """後始末が重ならない接続は、今までどおり成立してポートは開いたまま。"""
        conn = self._conn()
        opened = []

        def open_port(*args, **kwargs):
            port = _IdlePort()
            opened.append(port)
            return port

        with mock.patch("core.serial_connection.serial.Serial",
                        side_effect=open_port):
            ok = conn.connect()
        try:
            self.assertTrue(ok)
            port = opened[0]
            self.assertTrue(port.is_open)
            self.assertEqual(port.close_calls, 0)
            self.assertIs(conn.serial_conn, port)
            self.assertTrue(conn.is_connected)
            self.assertEqual(self.connected_count, 1)
            self.assertTrue(any("接続しました" in s for s in self.outputs))
            self.assertIsNotNone(conn._read_thread)
        finally:
            conn.dispose()


if __name__ == "__main__":
    unittest.main()
