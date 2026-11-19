"""形の違う mib_cache.json で名前の解決が止まらないことを検証する。

キャッシュの読み込みは JSON として読めるかだけを見ていて、files と mibs
の型を確かめていなかった。files が配列・文字列・null だと、読み込みの try
の外で .get が AttributeError になり、MIBResolver の生成が毎回失敗する
（内蔵の標準の名前まで解決できなくなり、キャッシュも書き直されないので
起動し直しても直らない）。mibs の値が数値だと resolve_oid が数値を返す。

形の違うキャッシュは、読めないキャッシュと同じく解析し直して書き直す。
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, "src")

SMI_HEAD = "TEST-SMI DEFINITIONS ::= BEGIN\n"
SMI_TAIL = "\nEND\n"
LINK_DOWN = "1.3.6.1.6.3.1.1.5.3"
ACME_OID = "1.3.6.1.4.1.65001.1"


class MibCacheWrongShapeTest(unittest.TestCase):
    def setUp(self):
        # exe の隣に mibs/・mib_cache.json を置く凍結ビルドとして動かす。
        # リポジトリ直下の mib_cache.json・custom_mibs.json には触れない
        self.exe_dir = tempfile.mkdtemp(prefix="netbelt-mib-cache-shape-")
        self.addCleanup(shutil.rmtree, self.exe_dir, ignore_errors=True)
        exe = os.path.join(self.exe_dir, "NetBelt.exe")
        for patch in (mock.patch.object(sys, "frozen", True, create=True),
                      mock.patch.object(sys, "executable", exe)):
            patch.start()
            self.addCleanup(patch.stop)
        os.makedirs(os.path.join(self.exe_dir, "mibs"))
        self.cache_file = os.path.join(self.exe_dir, "mib_cache.json")
        with io.open(os.path.join(self.exe_dir, "mibs", "ACME.my"), "w",
                     encoding="utf-8") as f:
            f.write(SMI_HEAD
                    + "acmeAlarm OBJECT IDENTIFIER ::= { enterprises 65001 1 }\n"
                    + SMI_TAIL)

    def _resolver(self):
        from core.mib_resolver import MIBResolver
        return MIBResolver()

    def _read_cache(self):
        with io.open(self.cache_file, "r", encoding="utf-8") as f:
            return json.load(f)

    def _tamper_cache(self, **changes):
        data = self._read_cache()
        data.update(changes)
        with io.open(self.cache_file, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def _assert_recovers(self, **changes):
        first = self._resolver()
        self.assertEqual(first.resolve_oid(ACME_OID), "acmeAlarm")
        self._tamper_cache(**changes)

        resolver = self._resolver()
        self.assertEqual(resolver.resolve_oid(LINK_DOWN), "linkDown",
                         "内蔵の標準の名前が解決できない")
        self.assertEqual(resolver.resolve_oid(ACME_OID), "acmeAlarm",
                         "MIB ファイルの名前が解決できない")
        data = self._read_cache()
        self.assertIsInstance(data.get("files"), dict,
                              "キャッシュが書き直されていない")
        self.assertIn("ACME.my", data["files"])
        self.assertEqual(data.get("mibs", {}).get(ACME_OID), "acmeAlarm",
                         "キャッシュが書き直されていない")

    def test_files_as_a_list_is_rebuilt(self):
        self._assert_recovers(files=[])

    def test_files_as_a_string_is_rebuilt(self):
        self._assert_recovers(files="ACME.my")

    def test_files_as_null_is_rebuilt(self):
        self._assert_recovers(files=None)

    def test_mibs_as_a_list_is_rebuilt(self):
        self._assert_recovers(mibs=[[ACME_OID, "acmeAlarm"]])

    def test_mibs_with_a_number_value_is_rebuilt(self):
        self._assert_recovers(mibs={ACME_OID: 5})

    def _listdir_failure_message(self, **changes):
        """形の違うキャッシュで mibs フォルダの一覧が失敗したときの出力。"""
        resolver = self._resolver()
        self._tamper_cache(**changes)
        mibs_dir = os.path.join(self.exe_dir, "mibs")
        real_listdir = os.listdir

        def listdir(path="."):
            if os.path.normcase(os.path.abspath(path)) == \
                    os.path.normcase(os.path.abspath(mibs_dir)):
                raise PermissionError(13, "Access is denied", path)
            return real_listdir(path)

        out = io.StringIO()
        with mock.patch("os.listdir", side_effect=listdir), \
                mock.patch("sys.stdout", out):
            result = resolver._load_or_update_mib_cache(mibs_dir)
        return result, out.getvalue()

    def test_listdir_failure_treats_wrong_shape_like_unreadable_cache(self):
        """形の違うキャッシュは、一覧が失敗した経路でも読めないキャッシュと
        同じ扱いにすること（『キャッシュも古い』という誤った理由を出さない）。"""
        for changes in ({"files": []},
                        {"mibs": [[ACME_OID, "acmeAlarm"]]},
                        {"mibs": {ACME_OID: 5}}):
            with self.subTest(changes=changes):
                result, output = self._listdir_failure_message(**changes)
                self.assertEqual(result, {})
                self.assertIn("一覧を取得できません", output)
                self.assertNotIn("キャッシュも古い", output)
                self.assertIn("キャッシュがあればその内容を使います", output)

    def test_a_good_cache_is_still_reused(self):
        """正しい形のキャッシュは、これまでどおり読んで使うこと。"""
        self._resolver()
        self._tamper_cache(mibs={"9.9.9": "servedFromCache"})
        resolver = self._resolver()
        self.assertEqual(resolver.resolve_oid("9.9.9"), "servedFromCache")


if __name__ == "__main__":
    unittest.main()
