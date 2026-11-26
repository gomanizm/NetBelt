# -*- coding: utf-8 -*-
"""THIRD-PARTY-NOTICES.txt の一覧の版が、requirements.txt の固定と合っていることの検証。

何が起きていたか。1.3.5 で cryptography・PyNaCl・pysnmp・pyasn1 の版を上げ、certifi の
版を固定したとき、リポジトリに置いてある THIRD-PARTY-NOTICES.txt を作り直しておらず、
一覧の 5 件が古い版のままだった（配布物に入る通知は、リリースの手順が毎回作り直すので
合っていた。食い違っていたのは、リポジトリを読む人に見える方）。

どう直したか。リリースと同じ作りの環境（Python 3.11 の venv に requirements.txt と
pytest だけを入れたもの）で tools/gen_third_party_notices.py を流して作り直した。
requirements.txt の版を変えたのに通知を作り直し忘れると、このテストが落ちる。

一覧に載るが requirements.txt で固定していないもの（pip など）は比べない。
"""
import io
import os
import re
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REQUIREMENTS = os.path.join(REPO_ROOT, "requirements.txt")
NOTICES = os.path.join(REPO_ROOT, "THIRD-PARTY-NOTICES.txt")

# 一覧に必ず載る部品（一覧を読み損ねたときに、比べる相手が無くて素通りするのを防ぐ）
EXPECTED_IN_LIST = ("cryptography", "paramiko", "pysnmp", "pyasn1", "certifi", "pynacl")


def _normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _pins():
    """requirements.txt の name==version を、正規化した名前で返す"""
    pins = {}
    with io.open(REQUIREMENTS, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            m = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*(\S+)", line)
            if m:
                pins[_normalize(m.group(1))] = m.group(2)
    return pins


def _listed():
    """THIRD-PARTY-NOTICES.txt の「一覧」の行を、正規化した名前 → 版で返す"""
    with io.open(NOTICES, encoding="utf-8") as f:
        lines = f.read().splitlines()
    start = lines.index("一覧") + 2  # 見出しと、その下の罫線を飛ばす
    listed = {}
    for line in lines[start:]:
        parts = line.split()
        if len(parts) < 2:
            break
        listed[_normalize(parts[0])] = parts[1]
    return listed


class ThirdPartyNoticesMatchPinsTest(unittest.TestCase):

    def setUp(self):
        self.pins = _pins()
        self.listed = _listed()

    def test_the_list_was_read(self):
        for name in EXPECTED_IN_LIST:
            self.assertIn(name, self.listed, "一覧に %s が無い（一覧の読み方が合っていない）" % name)
            self.assertIn(name, self.pins, "%s が requirements.txt で固定されていない" % name)

    def test_listed_versions_match_the_pinned_versions(self):
        compared = 0
        for name, version in sorted(self.listed.items()):
            if name not in self.pins:
                continue
            compared += 1
            with self.subTest(package=name):
                self.assertEqual(
                    version, self.pins[name],
                    "THIRD-PARTY-NOTICES.txt の %s は %s だが、requirements.txt は %s。"
                    "通知を作り直す（tools/gen_third_party_notices.py）"
                    % (name, version, self.pins[name]))
        self.assertGreaterEqual(compared, len(EXPECTED_IN_LIST))


if __name__ == "__main__":
    unittest.main()
