# -*- coding: utf-8 -*-
"""WALK が行数の上限に達したら、次の応答を取りに行かずに終えることを検証する。

test_snmp_result_row_limit.py の代わりの _snmp_walk は有限（20 行）なので、
上限のあとも応答を取り続ける実装でも通ってしまう。その実装では、応答し
続ける機器への WALK が停止を押すまで終わらず、結果も届かない。ここでは
際限なく 1 行ずつ応答を返す代わりを使い、取り出された応答の数と close を
数える。
"""
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, "src")


class _Pretty:
    def __init__(self, text):
        self._text = text

    def prettyPrint(self):
        return self._text


class SnmpWalkStopsAskingAtRowLimitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_an_endless_walk_stops_asking_at_the_limit(self):
        from core.snmp_manager import SNMPWorker
        pulled = []
        closed = []

        def endless(*args, **kwargs):
            """際限なく 1 行ずつ返す _snmp_walk の代わり"""
            try:
                index = 0
                while True:
                    index += 1
                    pulled.append(index)
                    yield (None, None, None, [
                        (_Pretty("1.3.6.1.4.1.32473.3.%d.0" % index),
                         _Pretty("row-%d" % index))])
            finally:
                closed.append(True)

        worker = SNMPWorker("walk", {
            "host": "192.0.2.1", "port": 161, "version": "v2c",
            "community": "public", "oid": "1.3.6.1.4.1.32473.3"})
        seen, warnings = [], []
        worker.result_ready.connect(lambda ok, r: seen.append((ok, len(r))))
        worker.partial_result.connect(warnings.append)
        with mock.patch.object(SNMPWorker, "MAX_RESULT_ROWS", 5), \
                mock.patch("core.snmp_manager._snmp_walk", endless):
            thread = threading.Thread(target=worker.run, daemon=True)
            thread.start()
            thread.join(5)
            if thread.is_alive():
                # 後始末してから落とす（スレッドを残さない）
                worker.cancel()
                thread.join(10)
                self.fail("上限に達したあとも WALK が応答を取り続けた")
        self.app.processEvents()
        # 上限の 5 行 + 上限を超えたと分かった 1 個だけを取り出す
        self.assertEqual(len(pulled), 6)
        self.assertEqual(closed, [True], "WALK のジェネレータが close されていない")
        self.assertEqual(seen, [(True, 5)])
        self.assertEqual(len(warnings), 1)
        self.assertIn("上限", warnings[0])


if __name__ == "__main__":
    unittest.main()
