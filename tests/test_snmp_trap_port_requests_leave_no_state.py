# -*- coding: utf-8 -*-
"""Trap の待ち受けポートへ届いた v1/v2c の要求 PDU（GET・GETNEXT・GETBULK・
SET）が、pysnmp の控えを残さないことを検証する。

受信機は通知（Trap・Inform）の受け手しか登録していなかった。コミュニティの
合う要求は pysnmp（7.1.28〜7.1.31）の「受け手の無い PDU」の経路に入り、
v1/v2c の prepare_response_message は応答を作らずに nonReportable で抜ける。
そのとき MP の控えから取り出した securityStateReference を放さないので、
コミュニティのセキュリティモデルの控え（期限切れの仕組みが無い）が 1 通ごとに
1 件残り、受信を止めるまで増え続けた。

あわせて、応答を返さないこと（今と同じ）、そのあとも Trap・Inform を
これまでどおり受け取れること、v3 の要求にはこれまでどおり pysnmp の Report
（snmpUnknownPDUHandlers）が返ること、受信を止めると足した登録も外れることを
確かめる。
"""
import asyncio
import os
import socket
import sys
import time
import unittest
import unittest.mock

sys.path.insert(0, "src")


def _ber_len(n):
    if n < 0x80:
        return bytes([n])
    body = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(body)]) + body


def _tlv(tag, body):
    return bytes([tag]) + _ber_len(len(body)) + body


def _ber_int(value, tag=0x02):
    length = max(1, (value.bit_length() + 8) // 8)
    return _tlv(tag, value.to_bytes(length, "big", signed=True))


def _ber_oid(parts):
    out = bytes([40 * parts[0] + parts[1]])
    for p in parts[2:]:
        chunk = [p & 0x7F]
        p >>= 7
        while p:
            chunk.insert(0, 0x80 | (p & 0x7F))
            p >>= 7
        out += bytes(chunk)
    return _tlv(0x06, out)


_SYS_DESCR = [1, 3, 6, 1, 2, 1, 1, 1, 0]
_SYS_UPTIME = [1, 3, 6, 1, 2, 1, 1, 3, 0]
_TRAP_OID = [1, 3, 6, 1, 6, 3, 1, 1, 4, 1, 0]
# RFC 5612 の企業番号 32473 の下
_MARK_OID = [1, 3, 6, 1, 4, 1, 32473, 77, 0]


def _varbinds(pairs):
    return _tlv(0x30, b"".join(_tlv(0x30, _ber_oid(o) + v) for o, v in pairs))


def _pdu(tag, request_id, pairs, e1=0, e2=0):
    return _tlv(tag, _ber_int(request_id) + _ber_int(e1) + _ber_int(e2)
                + _varbinds(pairs))


def _message(version, body, community=b"public"):
    return _tlv(0x30, _ber_int(version) + _tlv(0x04, community) + body)


_GET_VB = [(_SYS_DESCR, _tlv(0x05, b""))]
_SET_VB = [(_SYS_DESCR, _tlv(0x04, b"x"))]


def _requests():
    """v1 の GET・GETNEXT・SET と v2c の GET・GETNEXT・GETBULK・SET"""
    return [
        _message(0, _pdu(0xA0, 11, _GET_VB)),
        _message(0, _pdu(0xA1, 12, _GET_VB)),
        _message(0, _pdu(0xA3, 13, _SET_VB)),
        _message(1, _pdu(0xA0, 21, _GET_VB)),
        _message(1, _pdu(0xA1, 22, _GET_VB)),
        _message(1, _pdu(0xA5, 23, _GET_VB, 0, 10)),
        _message(1, _pdu(0xA3, 24, _SET_VB)),
    ]


def _notification(tag, marker, request_id=1):
    """v2c の SNMPv2-Trap（0xA7）または Inform（0xA6）"""
    return _message(1, _pdu(tag, request_id, [
        (_SYS_UPTIME, _ber_int(1, tag=0x43)),
        (_TRAP_OID, _ber_oid([1, 3, 6, 1, 6, 3, 1, 1, 5, 3])),
        (_MARK_OID, _tlv(0x04, marker))]))


def _v1_trap(marker):
    body = (_ber_oid([1, 3, 6, 1, 4, 1, 32473])
            + _tlv(0x40, bytes([127, 0, 0, 1]))
            + _ber_int(6) + _ber_int(1) + _ber_int(5, tag=0x43)
            + _varbinds([(_MARK_OID, _tlv(0x04, marker))]))
    return _message(0, _tlv(0xA4, body))


class SnmpTrapPortRequestsLeaveNoStateTest(unittest.TestCase):
    _managers = []

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        from PyQt6.QtWidgets import QApplication
        for m in cls._managers:
            m.stop_trap_receiver()
        QApplication.processEvents()
        cls._managers.clear()

    def setUp(self):
        fw = unittest.mock.patch("core.firewall.ensure_inbound_allow",
                                 return_value=(True, "test stub"))
        fw.start()
        self.addCleanup(fw.stop)

    def _start(self, v3_users=None):
        from core.snmp_manager import SNMPManager
        m = SNMPManager()
        self._managers.append(m)
        self.addCleanup(m.stop_trap_receiver)
        got = []
        m.trap_received.connect(got.append)
        # ポートは 0 番（OS 任せ）で取る
        self.assertTrue(m.start_trap_receiver(0, ["public"], v3_users or []))
        port = m.trap_receiver._socket.getsockname()[1]
        self.assertTrue(self._pump(lambda: m.trap_receiver._dispatching),
                        "受信ループが回り始めない")
        return m, port, got

    def _pump(self, condition, timeout=10):
        from PyQt6.QtWidgets import QApplication
        deadline = time.time() + timeout
        while not condition() and time.time() < deadline:
            QApplication.processEvents()
            time.sleep(0.01)
        return condition()

    def _sender(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        s.setblocking(False)
        return s

    @staticmethod
    def _security_cache_sizes(engine):
        return {int(k): len(model._cache._Cache__cache_entries)
                for k, model in engine.security_models.items()
                if int(k) in (1, 2)}

    @staticmethod
    def _mp_cache_sizes(engine):
        return {int(k): len(mp._cache._Cache__stateReferenceIndex)
                for k, mp in engine.message_processing_subsystems.items()}

    @staticmethod
    def _unknown_pdu_counter(engine):
        (counter,) = engine.get_mib_builder().import_symbols(
            "__SNMP-MPD-MIB", "snmpUnknownPDUHandlers")
        return counter

    def _flood(self, sender, port, rounds=20):
        for _ in range(rounds):
            for packet in _requests():
                sender.sendto(packet, ("127.0.0.1", port))
            time.sleep(0.002)

    @staticmethod
    def _seen(got, marker):
        return any(vb.get("value") == marker
                   for trap in got for vb in trap.get("varbinds", []))

    def _drain(self, sock):
        replies = []
        while True:
            try:
                replies.append(sock.recv(65535))
            except (BlockingIOError, ConnectionResetError):
                return replies

    def test_requests_leave_no_state_and_get_no_reply(self):
        m, port, got = self._start()
        engine = m.trap_receiver._engine
        before = self._security_cache_sizes(engine)
        mp_before = self._mp_cache_sizes(engine)
        sender = self._sender()

        self._flood(sender, port, rounds=50)    # 7 種類 x 50 = 350 通
        # 後ろに印の Trap を送り、それが届いた時点で前の要求も処理済み
        sender.sendto(_notification(0xA7, b"mark-after-requests"),
                      ("127.0.0.1", port))
        self.assertTrue(self._pump(lambda: self._seen(got, "mark-after-requests")),
                        "要求のあとの Trap が届かない")

        self.assertEqual(self._security_cache_sizes(engine), before,
                         "要求 PDU の控えが残っている")
        # セキュリティモデルだけでなく、メッセージ処理（MP）の控えも残さない
        self.assertEqual(self._mp_cache_sizes(engine), mp_before,
                         "要求 PDU の MP の控えが残っている")
        self.assertEqual(self._drain(sender), [], "要求に応答を返した")
        self.assertTrue(m.trap_receiver.isRunning())

        # そのあとも v1 Trap・v2c Trap・Inform をこれまでどおり受け取る
        sender.sendto(_v1_trap(b"mark-v1-trap"), ("127.0.0.1", port))
        sender.sendto(_notification(0xA7, b"mark-v2c-trap"), ("127.0.0.1", port))
        sender.sendto(_notification(0xA6, b"mark-inform", request_id=4242),
                      ("127.0.0.1", port))
        self.assertTrue(self._pump(lambda: all(
            self._seen(got, marker)
            for marker in ("mark-v1-trap", "mark-v2c-trap", "mark-inform"))),
            "要求のあとの Trap・Inform が一覧に届かない")
        replies = []
        self.assertTrue(self._pump(
            lambda: replies.extend(self._drain(sender)) or replies),
            "Inform に応答が返らない")
        self.assertEqual(len(replies), 1)
        # v2c の Response（0xA2）で、要求 ID が Inform のもの
        self.assertIn(b"\xa2", replies[0])
        self.assertIn(_ber_int(4242), replies[0])

    def test_v3_request_still_gets_the_unknown_pdu_report(self):
        from pysnmp.hlapi.v3arch.asyncio import (
            ContextData, ObjectIdentity, ObjectType, SnmpEngine,
            UdpTransportTarget, UsmUserData, get_cmd)
        users = [{"username": "nbtest", "auth_protocol": "none",
                  "auth_password": "", "priv_protocol": "none",
                  "priv_password": "", "engine_ids": []}]
        m, port, _ = self._start(users)
        engine = m.trap_receiver._engine
        before = {int(k): len(model._cache._Cache__cache_entries)
                  for k, model in engine.security_models.items()}
        counter = self._unknown_pdu_counter(engine)
        counted_before = int(counter.syntax)

        async def ask():
            client = SnmpEngine()
            try:
                target = await UdpTransportTarget.create(
                    ("127.0.0.1", port), timeout=3, retries=0)
                result = await get_cmd(
                    client, UsmUserData("nbtest"), target, ContextData(),
                    ObjectType(ObjectIdentity("1.3.6.1.2.1.1.1.0")))
                return result[0]
            finally:
                client.close_dispatcher()

        error_indication = asyncio.run(ask())
        # snmpUnknownPDUHandlers の Report（今と同じ）。無応答の時間切れではない
        self.assertIn("1.3.6.1.6.3.11.2.1.3", str(error_indication))
        after = {int(k): len(model._cache._Cache__cache_entries)
                 for k, model in engine.security_models.items()}
        self.assertEqual(after, before, "v3 の要求の控えが残っている")
        # 直す前と同じく、v3 の要求 1 通を snmpUnknownPDUHandlers に 1 件数える
        self.assertEqual(int(self._unknown_pdu_counter(engine).syntax),
                         counted_before + 1)

    def test_failure_inside_pysnmp_stays_inside_the_request_handler(self):
        """pysnmp の内側の形が変わって例外が出ても、受け手の外へ出さず受信が続く"""
        m, port, got = self._start()
        engine = m.trap_receiver._engine
        info = engine.message_dispatcher._MsgAndPduDispatcher__transportInfo

        def gone(_state_reference):
            raise AttributeError("pop_by_state_reference")

        for model in (0, 1):
            cache = engine.message_processing_subsystems[model]._cache
            patcher = unittest.mock.patch.object(
                cache, "pop_by_state_reference", gone, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        sender = self._sender()
        self._flood(sender, port)
        sender.sendto(_notification(0xA7, b"mark-after-broken-requests"),
                      ("127.0.0.1", port))
        self.assertTrue(self._pump(
            lambda: self._seen(got, "mark-after-broken-requests")),
            "要求のあとの Trap が届かない")
        self.assertEqual(len(info), 0, "受け手の例外が pysnmp へ漏れた")
        self.assertTrue(m.trap_receiver.isRunning())

    def test_failed_request_registration_does_not_stop_trap_receiving(self):
        """要求 PDU の受け手を登録できなくても、Trap の受信は始まる"""
        with unittest.mock.patch("core.snmp_manager._request_pdu_types",
                                 side_effect=RuntimeError("no such PDU class")):
            m, port, got = self._start()
        sender = self._sender()
        sender.sendto(_notification(0xA7, b"mark-unregistered"),
                      ("127.0.0.1", port))
        self.assertTrue(self._pump(lambda: self._seen(got, "mark-unregistered")),
                        "Trap が届かない")

    def test_stopping_removes_the_request_registration(self):
        from pysnmp.proto import rfc1905
        m, _, _ = self._start()
        engine = m.trap_receiver._engine
        dispatcher = engine.message_dispatcher
        types = (rfc1905.GetRequestPDU.tagSet, rfc1905.GetNextRequestPDU.tagSet,
                 rfc1905.GetBulkRequestPDU.tagSet, rfc1905.SetRequestPDU.tagSet)
        for t in types:
            self.assertIsNotNone(dispatcher.get_registered_app(b"", t),
                                 "要求 PDU の受け手が登録されていない")

        m.stop_trap_receiver()
        self.assertTrue(self._pump(lambda: not m.is_trap_receiver_running()),
                        "受信が止まらない")
        for t in types:
            self.assertIsNone(dispatcher.get_registered_app(b"", t),
                              "止めたあとも要求 PDU の受け手が残っている")

    def _stop_with_broken_types(self, break_start):
        # 握りが外れたとき、例外でテストのプロセスごと落ちないように受け止める
        escaped = []
        hook = unittest.mock.patch.object(
            sys, "excepthook", lambda *exc: escaped.append(exc[0].__name__))
        hook.start()
        self.addCleanup(hook.stop)
        broken = unittest.mock.patch("core.snmp_manager._request_pdu_types",
                                     side_effect=RuntimeError("no such PDU class"))
        if break_start:
            broken.start()
            self.addCleanup(broken.stop)
        m, port, _ = self._start()
        if not break_start:
            broken.start()
            self.addCleanup(broken.stop)
        receiver = m.trap_receiver
        stopped = []
        m.trap_receiver_stopped.connect(lambda: stopped.append(True))
        m.stop_trap_receiver()
        self.assertTrue(self._pump(lambda: stopped), "停止の知らせが出ない")
        self.assertTrue(receiver.isFinished(), "受信スレッドが止まらない")
        self.assertEqual(escaped, [], "例外が受信スレッドの外へ出た")
        # 待ち受けのソケットが閉じている（同じポートを排他で取り直せる）
        again = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(again.close)
        again.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        again.bind(("0.0.0.0", port))

    def test_stop_finishes_when_the_request_registration_cannot_be_removed(self):
        """止めるときに登録を外せなくても（PDU の型が引けない）、停止は最後まで進む"""
        self._stop_with_broken_types(break_start=False)

    def test_stop_finishes_when_the_request_pdu_types_are_gone_from_the_start(self):
        """開始から停止まで PDU の型が引けなくても、受信は始まり、停止は最後まで進む"""
        self._stop_with_broken_types(break_start=True)


if __name__ == "__main__":
    unittest.main()
