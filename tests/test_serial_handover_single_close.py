"""接続の成立と後始末が重なったときに、ポートを閉じるのが 1 回だけで、
閉じ忘れも無いことを検証する。

pyserial の close() には同期が無く、2 つのスレッドの close が重なると
同じハンドルに CloseHandle が 2 回呼ばれ、2 回目が別のスレッドの作った
ハンドルを閉じることがある。serial_conn へ入れた後に着地した後始末は
自分でそのポートを閉じるので、connect() は閉じてはならない。

あわせて、close の失敗を握る枝と、disconnect() から入る後始末（タブを
閉じたときの経路。_disposed を戻すが _should_stop は立ったまま）も見る。
実在のシリアルポートは開かない。
"""
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, "src")

from PyQt6.QtCore import Qt  # noqa: E402


class _IdlePort:
    """開いているが何も送ってこないポート。baudrate の代入で止められる。"""

    def __init__(self, *args, **kwargs):
        self.is_open = True
        self.in_waiting = 0
        self._baud = 9600
        self.close_calls = 0
        self.reapply_started = threading.Event()
        self.reapply_may_finish = threading.Event()
        self.fail_close = False

    @property
    def baudrate(self):
        return self._baud

    @baudrate.setter
    def baudrate(self, value):
        self._baud = value
        self.reapply_started.set()
        self.reapply_may_finish.wait(5)

    def read(self, n):
        return b""

    def close(self):
        self.close_calls += 1
        if self.fail_close:
            raise OSError("close failed")
        self.is_open = False


class _ReleaseSignallingLock:
    """放した直後（serial_conn へ入れた後）で合図して待つ包み。"""

    def __init__(self, real):
        self.real = real
        self.released = threading.Event()
        self.resume = threading.Event()

    def __enter__(self):
        self.real.acquire()
        return self

    def __exit__(self, *exc):
        self.real.release()
        self.released.set()
        self.resume.wait(5)
        return False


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


class _ParkingQueue:
    """dispose() を、印を立てた後・serial_conn を読む前（old_queue.put）で止める。"""

    def __init__(self):
        self.parked = threading.Event()
        self.go = threading.Event()

    def put(self, item):
        self.parked.set()
        self.go.wait(5)


class SerialHandoverSingleCloseTest(unittest.TestCase):
    def _conn(self):
        from core.serial_connection import SerialConnection
        conn = SerialConnection("COM99", 9600)
        self.outputs = []
        self.errors = []
        self.connected_count = 0

        def on_connected():
            self.connected_count += 1

        # 接続スレッドから出るので、イベントループ無しでも届くよう直接つなぐ
        conn.output_received.connect(
            self.outputs.append, Qt.ConnectionType.DirectConnection)
        conn.error_occurred.connect(
            self.errors.append, Qt.ConnectionType.DirectConnection)
        conn.connected.connect(
            on_connected, Qt.ConnectionType.DirectConnection)
        return conn

    def _start_connect(self, conn):
        result = {}
        worker = threading.Thread(
            target=lambda: result.setdefault("ok", conn.connect()),
            daemon=True)
        worker.start()
        return worker, result

    def test_dispose_after_assignment_is_the_only_one_to_close(self):
        """serial_conn へ入れて錠を放した直後に dispose が走ったら、閉じるのは
        dispose だけで、接続は成立させない。"""
        conn = self._conn()
        opened = []

        def open_port(*args, **kwargs):
            port = _IdlePort()
            port.reapply_may_finish.set()
            opened.append(port)
            return port

        gate = _ReleaseSignallingLock(conn._baud_lock)
        conn._baud_lock = gate
        with mock.patch("core.serial_connection.serial.Serial",
                        side_effect=open_port):
            worker, result = self._start_connect(conn)
            self.assertTrue(gate.released.wait(5), "connect が錠を放さない")
            conn.dispose()
            gate.resume.set()
            worker.join(5)
        self.assertFalse(worker.is_alive(), "connect が戻らない")
        port = opened[0]
        self.assertFalse(port.is_open)
        self.assertEqual(port.close_calls, 1, "同じポートを 2 回閉じている")
        self.assertFalse(result["ok"])
        self.assertFalse(conn.is_connected)
        self.assertEqual(self.connected_count, 0)
        self.assertIsNone(conn._read_thread)
        conn.dispose()

    def test_dispose_during_baud_reapply_is_the_only_one_to_close(self):
        """開いている最中にボーレートが変わり、開き終えた後の合わせ直しの間に
        dispose が走っても、閉じるのは 1 回だけ。"""
        conn = self._conn()
        opened = []
        in_open = threading.Event()
        leave_open = threading.Event()

        def open_port(*args, **kwargs):
            in_open.set()
            leave_open.wait(5)
            port = _IdlePort()
            opened.append(port)
            return port

        with mock.patch("core.serial_connection.serial.Serial",
                        side_effect=open_port):
            worker, result = self._start_connect(conn)
            self.assertTrue(in_open.wait(5))
            self.assertTrue(conn.set_baudrate(115200))
            leave_open.set()
            for _ in range(500):
                if opened:
                    break
                threading.Event().wait(0.01)
            port = opened[0]
            self.assertTrue(port.reapply_started.wait(5),
                            "開き終えた後の合わせ直しが始まらない")
            conn.dispose()
            port.reapply_may_finish.set()
            worker.join(5)
        self.assertFalse(worker.is_alive(), "connect が戻らない")
        self.assertFalse(port.is_open)
        self.assertEqual(port.close_calls, 1, "同じポートを 2 回閉じている")
        conn.dispose()

    def _handover(self, cleanup, fail_close=False):
        """開いた直後の確認を過ぎ、serial_conn へ入れる手前で後始末を走らせる。"""
        conn = self._conn()
        opened = []

        def open_port(*args, **kwargs):
            port = _IdlePort()
            port.reapply_may_finish.set()
            port.fail_close = fail_close
            opened.append(port)
            return port

        real = conn._baud_lock
        gate = _SignallingLock(real)
        conn._baud_lock = gate
        real.acquire()
        try:
            with mock.patch("core.serial_connection.serial.Serial",
                            side_effect=open_port):
                worker, result = self._start_connect(conn)
                self.assertTrue(gate.reached.wait(5),
                                "connect が serial_conn へ入れる手前まで来ない")
                getattr(conn, cleanup)()
        finally:
            real.release()
        worker.join(5)
        self.assertFalse(worker.is_alive(), "connect が戻らない")
        return conn, opened[0], result

    def test_disconnect_during_handover_closes_the_port(self):
        """タブを閉じたときの経路（disconnect）でも、ポートを閉じて成立させない。"""
        conn, port, result = self._handover("disconnect")
        self.assertFalse(port.is_open, "disconnect と重なったポートが開いたまま")
        self.assertEqual(port.close_calls, 1)
        self.assertFalse(result["ok"])
        self.assertIsNone(conn.serial_conn)
        self.assertEqual(self.connected_count, 0)

    def test_close_failure_during_handover_is_swallowed(self):
        """閉じるのに失敗しても、接続エラーとして知らせずに False を返す。"""
        conn, port, result = self._handover("dispose", fail_close=True)
        self.assertEqual(port.close_calls, 1)
        self.assertFalse(result["ok"])
        self.assertIsNone(conn.serial_conn)
        self.assertEqual(self.errors, [])
        self.assertFalse(any("エラー" in s for s in self.outputs))
        self.assertEqual(self.connected_count, 0)

    def test_disconnect_after_assignment_does_not_announce(self):
        """serial_conn へ入れて錠を放した直後に disconnect が走っても（_disposed は
        戻るが _should_stop は立ったまま）、閉じるのは 1 回だけで、成立させない。"""
        conn = self._conn()
        opened = []

        def open_port(*args, **kwargs):
            port = _IdlePort()
            port.reapply_may_finish.set()
            opened.append(port)
            return port

        gate = _ReleaseSignallingLock(conn._baud_lock)
        conn._baud_lock = gate
        with mock.patch("core.serial_connection.serial.Serial",
                        side_effect=open_port):
            worker, result = self._start_connect(conn)
            self.assertTrue(gate.released.wait(5), "connect が錠を放さない")
            conn.disconnect()
            gate.resume.set()
            worker.join(5)
        self.assertFalse(worker.is_alive(), "connect が戻らない")
        port = opened[0]
        self.assertFalse(port.is_open)
        self.assertEqual(port.close_calls, 1, "同じポートを 2 回閉じている")
        self.assertFalse(result["ok"], "切断されたのに接続成功を返している")
        self.assertFalse(conn.is_connected)
        self.assertEqual(self.connected_count, 0, "connected を出している")
        self.assertFalse(any("接続しました" in s for s in self.outputs))
        self.assertIsNone(conn._read_thread)

    def test_cleanup_still_running_never_sees_the_port_connect_closes(self):
        """後始末が印を立てたあと・serial_conn を読む前で止まっている間に connect が
        代入を通ったら、connect がポートを閉じ、後始末はそのポートを見ない。"""
        conn = self._conn()
        opened = []
        parking = _ParkingQueue()
        cleanup_done = threading.Event()

        class _SlowClosePort(_IdlePort):
            def close(port):
                port.close_calls += 1
                if port.close_calls == 1:
                    # connect の close の最中に後始末を先へ進める
                    parking.go.set()
                    cleanup_done.wait(5)
                port.is_open = False

        def open_port(*args, **kwargs):
            port = _SlowClosePort()
            port.reapply_may_finish.set()
            opened.append(port)
            return port

        def cleanup():
            conn.dispose()
            cleanup_done.set()

        real = conn._baud_lock
        gate = _SignallingLock(real)
        conn._baud_lock = gate
        conn._send_queue = parking
        real.acquire()
        try:
            with mock.patch("core.serial_connection.serial.Serial",
                            side_effect=open_port):
                worker, result = self._start_connect(conn)
                self.assertTrue(gate.reached.wait(5),
                                "connect が serial_conn へ入れる手前まで来ない")
                cleaner = threading.Thread(target=cleanup, daemon=True)
                cleaner.start()
                self.assertTrue(parking.parked.wait(5), "dispose が途中まで来ない")
        finally:
            real.release()
        worker.join(5)
        cleaner.join(5)
        self.assertFalse(worker.is_alive(), "connect が戻らない")
        self.assertFalse(cleaner.is_alive(), "dispose が戻らない")
        port = opened[0]
        self.assertFalse(port.is_open)
        self.assertEqual(port.close_calls, 1, "後始末も同じポートを閉じている")
        self.assertFalse(result["ok"])
        self.assertIsNone(conn.serial_conn)
        self.assertEqual(self.connected_count, 0)


if __name__ == "__main__":
    unittest.main()
