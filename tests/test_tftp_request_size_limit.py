"""TFTP の受け口が、規格の上限（512 オクテット）を超える要求を断ることの回帰テスト。

何が起きていたか（実測、127.0.0.1 の実ソケット）: 待ち受けは RRQ / WRQ の
長さを見ずに転送のスレッドを起こしていた。名前「A を 60,000 個 + /../xN.bin」の
WRQ は、_safe_join の realpath が長い 1 要素を「..」で打ち消すので保存先が
ルート直下の xN.bin になり、転送が成立する。長い名前は transfer_started に
そのまま載り、転送履歴の表（列幅は内容に合わせる）へ 60,010 文字のセルが入って、
行が増えるたびに GUI の止まりが伸びた。ルートに在るファイルを
「A…A/../known.cfg」で取る RRQ でも同じ。TFTP は認証が無いので、届く相手なら
だれでもこれができた。

どう直したか: RFC 2347 は要求の大きさを 512 オクテットまでと定めている。
待ち受けは、RRQ / WRQ のデータグラム全体が 512 オクテットを超えるときは
転送のスレッドを起こさず、待ち受けのソケットから短い固定の ERROR を返し、
名前を空にした protocol_error（理由は受け取ったオクテット数と上限だけ）で
知らせる。512 オクテットちょうどまでは今までどおり扱う。知らせは間隔
（OVERSIZE_NOTICE_INTERVAL）ごとに 1 件へまとめ、ほかに断った件数を添える。

ここでは時間を測らない。通信は 127.0.0.1 だけで、ポートは 0 番で取る。
"""
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, "src")

from core.tftp_server import (TFTPServer, OP_RRQ, OP_WRQ, OP_DATA,  # noqa: E402
                              OP_ACK, OP_ERROR, OP_OACK)

LIMIT = 512
KNOWN_BODY = b"hostname known-device\n"
OPTIONS = ((b"blksize", b"512"), (b"tsize", b"0"))


def _reason(octets):
    """断ったときに期待する理由（相手の名前を含まない固定の形）"""
    return "長すぎる要求を断りました（%d オクテット。上限は 512）" % octets


def _request(op, name, mode=b"octet", options=()):
    pkt = struct.pack("!H", op) + name.encode("utf-8") + b"\0" + mode + b"\0"
    for key, value in options:
        pkt += key + b"\0" + value + b"\0"
    return pkt


def _padded(op, total, suffix, pad="A", options=()):
    """全体が total オクテットになる要求を、pad を並べた長い要素 + suffix の名前で作る"""
    fixed = len(_request(op, suffix, options=options))
    name = pad * (total - fixed) + suffix
    pkt = _request(op, name, options=options)
    assert len(pkt) == total, len(pkt)
    return name, pkt


def _opcode(data):
    return struct.unpack("!H", data[:2])[0]


class _ServerCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="netbelt-tftp-reqlimit-")
        with open(os.path.join(self.root, "known.cfg"), "wb") as f:
            f.write(KNOWN_BODY)
        self.events = []
        self._events_lock = threading.Lock()
        self.srv = TFTPServer(port=0, root_dir=self.root, on_event=self._record)
        # 転送のスレッドを起こしたかを数える（_serve は self._spawn を呼ぶ）
        patcher = mock.patch.object(self.srv, "_spawn", wraps=self.srv._spawn)
        self.spawn = patcher.start()
        self.addCleanup(patcher.stop)
        self.srv.start()
        self.addCleanup(self.srv.stop)
        self.port = self.srv.port

    def _record(self, kind, ip, payload):
        with self._events_lock:
            self.events.append((kind, ip, payload))

    def _events(self, kind):
        with self._events_lock:
            return [e for e in self.events if e[0] == kind]

    def _wait_events(self, kind, count=1):
        deadline = time.time() + 5
        while time.time() < deadline and len(self._events(kind)) < count:
            time.sleep(0.02)
        return self._events(kind)

    def _client(self):
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        c.settimeout(3)
        self.addCleanup(c.close)
        return c

    def _send(self, pkt):
        """要求を送り、最初の返事と送り元を返す"""
        c = self._client()
        c.sendto(pkt, ("127.0.0.1", self.port))
        data, peer = c.recvfrom(65536)
        return c, data, peer

    def _play_client(self, c, data, peer, payload=b"uploaded-body"):
        """返事が転送の始まりなら、クライアントとして 1 ブロックぶん進める。

        断られていない（直しが外れた）ときに、転送が実際に成立するようにする
        """
        op = _opcode(data)
        if op == OP_DATA:
            c.sendto(struct.pack("!HH", OP_ACK, struct.unpack("!H", data[2:4])[0]),
                     peer)
        elif op == OP_OACK and data.startswith(b"\x00\x06"):
            c.sendto(struct.pack("!HH", OP_ACK, 0), peer)
            try:
                block, peer = c.recvfrom(65536)
            except OSError:
                return
            if _opcode(block) == OP_DATA:
                c.sendto(struct.pack("!HH", OP_ACK, 1), peer)
        elif op == OP_ACK:
            c.sendto(struct.pack("!HH", OP_DATA, 1) + payload, peer)
            try:
                c.recvfrom(65536)
            except OSError:
                pass

    def _assert_refused(self, data, peer, name):
        """待ち受けのソケットから、名前もパスも載せない短い ERROR で断られたこと"""
        self.assertEqual(_opcode(data), OP_ERROR,
                         "上限を超える要求が断られていません: %r" % data[:16])
        self.assertEqual(peer[1], self.port, "待ち受けのソケットからの返事ではありません")
        self.assertEqual(struct.unpack("!H", data[2:4])[0], 0)
        text = data[4:].rstrip(b"\0")
        text.decode("ascii")
        self.assertLess(len(text), 64)
        self.assertNotIn(name[:8].encode(), text)
        self.assertNotIn(os.path.basename(self.root).encode(), text)


class OversizedRequestIsRefusedTest(_ServerCase):
    def test_513_octet_rrq_and_wrq_are_refused_without_a_transfer(self):
        for index, (op, suffix, direction) in enumerate(
                ((OP_RRQ, "/../known.cfg", "download"),
                 (OP_WRQ, "/../made.bin", "upload"))):
            with self.subTest(op=op):
                name, pkt = _padded(op, LIMIT + 1, suffix)
                c, data, peer = self._send(pkt)
                self._play_client(c, data, peer)
                self._assert_refused(data, peer, name)
                self.assertEqual(self.spawn.call_count, 0,
                                 "転送のスレッドを起こしました")
                with self.srv._workers_lock:
                    self.assertEqual(self.srv._workers, [])
                # 続けて断った分の知らせは、間隔（既定 1 秒）が過ぎてから出る
                notices = self._wait_events("protocol_error", index + 1)
                self.assertEqual(len(notices), index + 1)
                self.assertEqual(notices[-1], ("protocol_error", "127.0.0.1",
                                               ("", _reason(LIMIT + 1), direction)))
        self.assertEqual(self._events("transfer_started"), [])
        self.assertEqual(sorted(os.listdir(self.root)), ["known.cfg"])

    def test_notice_holds_the_size_and_limit_but_not_the_name(self):
        name, pkt = _padded(OP_RRQ, LIMIT + 1, "/../secret-name.cfg", pad="Q")
        self._send(pkt)
        small = self._wait_events("protocol_error")[0][2]
        self.assertEqual(small[0], "", "名前が空ではありません")
        reason = small[1]
        self.assertIn("513", reason)
        self.assertIn("512", reason)
        self.assertNotIn("QQQQ", reason)
        self.assertNotIn("secret-name", reason)

        big_name, big = _padded(OP_RRQ, 65000, "/../secret-name.cfg", pad="Q")
        self._send(big)
        notices = self._wait_events("protocol_error", 2)
        self.assertEqual(len(notices), 2)
        big_reason = notices[1][2][1]
        self.assertEqual(big_reason, _reason(65000))
        self.assertNotIn("QQQQ", big_reason)
        # 長い要求でも、理由は数字の桁の分しか伸びない
        self.assertEqual(len(big_reason) - len(reason),
                         len("65000") - len("513"))

    def test_padded_wrq_that_used_to_land_in_the_root_writes_nothing(self):
        name, pkt = _padded(OP_WRQ, LIMIT + 1, "/../x.bin")
        c, data, peer = self._send(pkt)
        self._play_client(c, data, peer)
        self._assert_refused(data, peer, name)
        self.assertFalse(os.path.exists(os.path.join(self.root, "x.bin")),
                         "上限を超える要求でファイルが書かれました")

    def test_padded_rrq_for_a_known_file_reads_nothing(self):
        name, pkt = _padded(OP_RRQ, LIMIT + 1, "/../known.cfg")
        c, data, peer = self._send(pkt)
        self._play_client(c, data, peer)
        self.assertNotIn(KNOWN_BODY, data, "上限を超える要求でファイルが読まれました")
        self._assert_refused(data, peer, name)


class RequestsWithinTheLimitTest(_ServerCase):
    def test_512_octet_rrq_for_a_known_file_is_served(self):
        for options in ((), OPTIONS):
            with self.subTest(options=bool(options)):
                name, pkt = _padded(OP_RRQ, LIMIT, "/../known.cfg", options=options)
                c, data, peer = self._send(pkt)
                self.assertNotEqual(peer[1], self.port)
                if options:
                    self.assertEqual(_opcode(data), OP_OACK)
                    c.sendto(struct.pack("!HH", OP_ACK, 0), peer)
                    data, peer = c.recvfrom(65536)
                self.assertEqual(data, struct.pack("!HH", OP_DATA, 1) + KNOWN_BODY)
                c.sendto(struct.pack("!HH", OP_ACK, 1), peer)
        done = self._wait_events("transfer_complete", 2)
        self.assertEqual(len(done), 2)
        self.assertEqual(self._events("protocol_error"), [])

    def test_512_octet_rrq_for_a_missing_file_is_refused_as_before(self):
        name, pkt = _padded(OP_RRQ, LIMIT, "/../missing.cfg")
        c, data, peer = self._send(pkt)
        self.assertEqual(data[:4], struct.pack("!HH", OP_ERROR, 1))
        self.assertNotEqual(peer[1], self.port)
        notices = self._wait_events("protocol_error")
        self.assertEqual(notices, [("protocol_error", "127.0.0.1",
                                    (name, "要求されたファイルがありません",
                                     "download"))])

    def test_512_octet_wrq_is_accepted(self):
        for index, options in enumerate(((), OPTIONS)):
            with self.subTest(options=bool(options)):
                target = "within-%d.bin" % index
                name, pkt = _padded(OP_WRQ, LIMIT, "/../" + target, options=options)
                c, data, peer = self._send(pkt)
                self.assertEqual(_opcode(data), OP_OACK if options else OP_ACK)
                self.assertNotEqual(peer[1], self.port)
                c.sendto(struct.pack("!HH", OP_DATA, 1) + b"body-%d" % index, peer)
                ack, _ = c.recvfrom(65536)
                self.assertEqual(ack, struct.pack("!HH", OP_ACK, 1))
                self._wait_events("transfer_complete", index + 1)
                with open(os.path.join(self.root, target), "rb") as f:
                    self.assertEqual(f.read(), b"body-%d" % index)
        self.assertEqual(self._events("protocol_error"), [])

    def test_other_opcodes_and_short_datagrams_are_left_as_before(self):
        c = self._client()
        junks = [b"\x00", struct.pack("!HH", OP_ACK, 1) + b"x" * 600,
                 struct.pack("!H", OP_DATA) + b"y" * 600]
        # RRQ / WRQ 以外のオペコード（0、ERROR、OACK、定義の無い値）の上限超えも、
        # 受け口の上限の対象にしない（今までどおり黙って捨てる）
        junks.append(struct.pack("!H", 0) + b"z" * (LIMIT - 1))
        for op in (0, OP_ERROR, OP_OACK, 7, 8, 9, 0x0100, 0x0101, 0xFFFF):
            junks.append(struct.pack("!H", op) + b"z" * 598)
        for junk in junks:
            c.sendto(junk, ("127.0.0.1", self.port))
        # 同じソケットから送るので、上のどれかに返事をしていれば、それが先に届く
        c.sendto(_request(OP_RRQ, "known.cfg"), ("127.0.0.1", self.port))
        data, peer = c.recvfrom(65536)
        self.assertEqual(data, struct.pack("!HH", OP_DATA, 1) + KNOWN_BODY,
                         "RRQ / WRQ 以外のデータグラムに返事をしました: %r" % data[:16])
        self.assertNotEqual(peer[1], self.port)
        c.sendto(struct.pack("!HH", OP_ACK, 1), peer)
        self._wait_events("transfer_complete")
        self.assertEqual(self._events("protocol_error"), [])
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual([e[2][0] for e in self._events("transfer_started")],
                         ["known.cfg"])


class ListenerKeepsServingTest(_ServerCase):
    def test_a_normal_request_passes_right_after_a_refusal(self):
        self._send(_padded(OP_RRQ, LIMIT + 1, "/../known.cfg")[1])
        c, data, peer = self._send(_request(OP_RRQ, "known.cfg"))
        self.assertEqual(data, struct.pack("!HH", OP_DATA, 1) + KNOWN_BODY)
        c.sendto(struct.pack("!HH", OP_ACK, 1), peer)

    def test_many_refusals_do_not_use_up_the_transfer_slots(self):
        count = self.srv.max_workers + 4
        c = self._client()
        for i in range(count):
            c.sendto(_padded(OP_WRQ, LIMIT + 1, "/../stall-%02d.bin" % i)[1],
                     ("127.0.0.1", self.port))
        for _ in range(count):
            c.recvfrom(65536)
        _c, data, peer = self._send(_request(OP_WRQ, "after.bin"))
        self.assertEqual(data, struct.pack("!HH", OP_ACK, 0),
                         "上限を超える要求のあとで、ふつうの要求が断られました: %r"
                         % data)
        self.assertNotEqual(peer[1], self.port)


class RefusalNoticesAreThrottledTest(_ServerCase):
    """上限を超える要求を続けて多数送られても、知らせの件数は抑えられること。

    断りは転送のスレッドを通らないので、1 件ごとに知らせると受信の速さのまま
    GUI へ届き、処理が追いつかずに止まる（実測: 毎秒 2,000 個以上で 0.1〜0.24 秒
    ずつ止まり続けた）。返事（ERROR）は 1 件ごとに返し、知らせは間隔ごとに
    1 件へまとめて件数を添える。時間は測らず、間隔を大きくして件数で確かめる。
    """

    COUNT = 40

    def _others(self, reason):
        marker = "。ほかに "
        if marker not in reason:
            return 0
        return int(reason.split(marker, 1)[1].rstrip(" 件"))

    def test_burst_gets_one_error_each_but_few_notices_with_the_count(self):
        self.srv.OVERSIZE_NOTICE_INTERVAL = 3600.0
        c = self._client()
        for i in range(self.COUNT):
            c.sendto(_padded(OP_WRQ, LIMIT + 1, "/../burst-%02d.bin" % i)[1],
                     ("127.0.0.1", self.port))
        for _ in range(self.COUNT):
            data, peer = c.recvfrom(65536)
            self.assertEqual(data[:4], struct.pack("!HH", OP_ERROR, 0))
            self.assertEqual(peer[1], self.port)
        first = self._wait_events("protocol_error")
        time.sleep(0.3)
        self.assertEqual(len(self._events("protocol_error")), 1,
                         "間隔の内に、断った要求ごとに知らせを出しました")
        self.assertEqual(first[0], ("protocol_error", "127.0.0.1",
                                    ("", _reason(LIMIT + 1), "upload")))

        # 間隔が過ぎれば、続く要求が無くても（受信の時間切れの後に）数えた分を出す
        self.srv.OVERSIZE_NOTICE_INTERVAL = 0.0
        notices = self._wait_events("protocol_error", 2)
        self.assertEqual(len(notices), 2, "数えた分の知らせが出ていません")
        self.assertEqual(notices[1][2],
                         ("", _reason(LIMIT + 1) + "。ほかに %d 件" % (self.COUNT - 2),
                          "upload"))
        total = sum(1 + self._others(n[2][1]) for n in notices)
        self.assertEqual(total, self.COUNT)
        self.assertEqual(self.spawn.call_count, 0)

    def test_burst_with_the_default_interval_is_coalesced(self):
        # 間隔は既定のまま（上書きしない）。ERROR を COUNT 個受け取った時点で、
        # 知らせは 1 件（遅い機械で間隔をまたいでも 2 件まで）
        c = self._client()
        for i in range(self.COUNT):
            c.sendto(_padded(OP_WRQ, LIMIT + 1, "/../dflt-%02d.bin" % i)[1],
                     ("127.0.0.1", self.port))
        for _ in range(self.COUNT):
            data, peer = c.recvfrom(65536)
            self.assertEqual(data[:4], struct.pack("!HH", OP_ERROR, 0))
        notices = self._wait_events("protocol_error")
        self.assertGreaterEqual(len(notices), 1)
        self.assertLessEqual(len(notices), 2,
                             "既定の間隔で、断った要求ごとに知らせを出しました")

    def test_coalesced_notice_describes_the_last_request(self):
        # まとめた知らせは、最後に断った要求の大きさと向きを載せる
        # （先頭の要求や、別々の要求の値が混ざらない）
        self.srv.OVERSIZE_NOTICE_INTERVAL = 3600.0
        for pkt in (_padded(OP_WRQ, LIMIT + 1, "/../first.bin")[1],
                    _padded(OP_WRQ, 700, "/../second.bin")[1],
                    _padded(OP_RRQ, 600, "/../third.cfg")[1]):
            # 返事を受け取ってから次を送り、届く順を決める
            c, data, peer = self._send(pkt)
            self.assertEqual(data[:4], struct.pack("!HH", OP_ERROR, 0))
        first = self._wait_events("protocol_error")
        self.assertEqual(first[0][2], ("", _reason(LIMIT + 1), "upload"))
        self.srv.OVERSIZE_NOTICE_INTERVAL = 0.0
        notices = self._wait_events("protocol_error", 2)
        self.assertEqual(len(notices), 2)
        self.assertEqual(notices[1][1], "127.0.0.1")
        self.assertEqual(notices[1][2], ("", _reason(600) + "。ほかに 1 件", "download"))


class DefaultNoticeIntervalTest(unittest.TestCase):
    """クラスの既定値を読むだけなので、サーバーは起こさない"""

    def test_default_interval_is_at_least_one_second(self):
        # 既定の間隔が 0 に戻ると、1 件ごとの知らせ（GUI が止まる形）に戻る
        self.assertGreaterEqual(TFTPServer.OVERSIZE_NOTICE_INTERVAL, 1.0)


class PanelShowsTheRefusalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        fw = mock.patch("core.firewall.ensure_inbound_allow",
                        return_value=(True, "test stub"))
        fw.start()
        self.addCleanup(fw.stop)

    def _wait_for_log(self, panel, text):
        deadline = time.time() + 5
        while time.time() < deadline and text not in panel.log_text.toPlainText():
            self.app.processEvents()
            time.sleep(0.02)

    def test_refusal_is_one_fixed_log_line_and_no_history_row(self):
        from ui.tftp_server_panel import TFTPServerPanel
        cfg = mock.Mock()
        cfg.get_server_settings.return_value = {}
        panel = TFTPServerPanel(config_manager=cfg)
        self.addCleanup(panel.close)
        self.addCleanup(panel.tftp_server.stop)
        root = tempfile.mkdtemp(prefix="netbelt-tftp-reqlimit-panel-")
        with open(os.path.join(root, "known.cfg"), "wb") as f:
            f.write(KNOWN_BODY)
        self.assertTrue(panel.tftp_server.start(port=0, root_dir=root))
        port = panel.tftp_server._srv.port
        rows = panel.history.rowCount()

        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client.settimeout(3)
        self.addCleanup(client.close)
        name, pkt = _padded(OP_RRQ, LIMIT + 1, "/../known.cfg", pad="Z")
        client.sendto(pkt, ("127.0.0.1", port))
        data, peer = client.recvfrom(65536)
        if _opcode(data) == OP_DATA:
            # 断られていない（直しが外れた）ときは転送を進め、表に行が入るようにする
            client.sendto(struct.pack("!HH", OP_ACK, 1), peer)
        # 後から送るふつうの要求の行が出るまで待てば、先の知らせも届いている
        client.sendto(_request(OP_RRQ, "missing.bin"), ("127.0.0.1", port))
        self._wait_for_log(panel, "missing.bin")
        self.app.processEvents()

        log = panel.log_text.toPlainText()
        lines = log.split("\n")
        hits = [l for l in lines if l.endswith("] [127.0.0.1] " + _reason(LIMIT + 1))]
        self.assertEqual(len(hits), 1, "断った行が固定の形で 1 行出ていません: %r"
                         % [l[:120] for l in lines])
        self.assertNotIn("ZZZZ", log)
        self.assertEqual(panel.history.rowCount(), rows,
                         "断った要求で転送履歴の表に行が増えました")


if __name__ == "__main__":
    unittest.main()
