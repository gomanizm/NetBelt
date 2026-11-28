# -*- coding: utf-8 -*-
"""requirements.txt の、既知の脆弱性を直した版への固定が戻っていないことの検証。

1.3.5 では次の固定を入れた。どれかが 1.3.4 の姿へ戻っても、ほかのテストは
すべて通ってしまうので、ここで下限と固定の有無を確かめる。

- certifi: 1.3.5 で固定した版（2026.10.23 以上）。requests が引く
  certifi・urllib3・idna・charset-normalizer は、ビルドのたびに最新が入らないよう == で固定する
- pyasn1: 0.6.5 以上（0.6.4 には残る CVE がある）
- cryptography 50.0.2 以上・PyNaCl 1.6.2 以上・pysnmp 7.1.31 以上
"""
import io
import os
import re
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REQUIREMENTS = os.path.join(REPO_ROOT, "requirements.txt")

# == で固定されていなければならないもの（requests の推移的依存）
MUST_BE_PINNED = ("certifi", "urllib3", "idna", "charset-normalizer")

MIN_VERSIONS = {
    "certifi": (2026, 10, 23),
    "pyasn1": (0, 6, 5),
    "cryptography": (50, 0, 2),
    "pynacl": (1, 6, 2),
    "pysnmp": (7, 1, 31),
}


def _pins():
    """requirements.txt の name==version を、正規化した名前で返す"""
    pins = {}
    with io.open(REQUIREMENTS, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            m = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*(\S+)", line)
            if m:
                pins[re.sub(r"[-_.]+", "-", m.group(1)).lower()] = m.group(2)
    return pins


def _version(text):
    return tuple(int(p) for p in re.findall(r"\d+", text))


class RequirementsSecurityPinsTest(unittest.TestCase):

    def setUp(self):
        self.pins = _pins()

    def test_requests_dependencies_are_pinned(self):
        for name in MUST_BE_PINNED:
            with self.subTest(name=name):
                self.assertIn(name, self.pins, "%s が == で固定されていない" % name)

    def test_security_fixed_versions(self):
        for name, minimum in MIN_VERSIONS.items():
            with self.subTest(name=name):
                self.assertIn(name, self.pins, "%s が固定されていない" % name)
                self.assertGreaterEqual(
                    _version(self.pins[name]), minimum,
                    "%s==%s は既知の脆弱性を直す前の版" % (name, self.pins[name]))


if __name__ == "__main__":
    unittest.main()
