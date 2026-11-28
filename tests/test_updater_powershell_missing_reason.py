"""powershell を起動できないとき、ハッシュの不一致と案内しないことを見る。

何が起きていたか。updater.bat は ZIP の照合と展開の powershell の終了コードを
`if errorlevel 2` で判定しており、2 以上のあらゆる値をハッシュの不一致として
扱っていた。PATH に PowerShell のフォルダが無いと cmd が 9009 を返し、
「更新ファイルの中身が、確認した時点から変わっています」「もう一度ダウンロード
してから…」と、事実と違う原因を案内していた（やり直しても同じ所で止まる）。

ここでは子の PATH を System32・SystemRoot・Wbem だけにして（powershell が
見つからない）、正しいハッシュつきで updater.bat を走らせ、展開の失敗の案内に
なることを確かめる。本物の不一致の案内は
tests/test_updater_zip_hash_refusal_reason.py が見ている。
"""
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPDATER = os.path.join(REPO_ROOT, "updater.bat")

MISMATCH = "更新ファイルの中身が、確認した時点から変わっています"
EXPAND_FAILED = "ZIPファイルの展開に失敗しました"


@unittest.skipUnless(sys.platform == "win32", "cmd.exe が要る")
class UpdaterPowershellMissingReasonTest(unittest.TestCase):

    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="netbelt_nops_")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.app_dir = os.path.join(self.base, "app")
        os.makedirs(self.app_dir)
        self.updater = os.path.join(self.app_dir, "updater.bat")
        shutil.copyfile(UPDATER, self.updater)
        with io.open(os.path.join(self.app_dir, "NetBelt.exe"), "wb") as f:
            f.write(b"OLD-EXE")
        self.temp = os.path.join(self.base, "temp")
        os.makedirs(self.temp)

    def _make_zip(self):
        # 実際に渡されるのは stage_for_apply が作る写しなので、同じ名前にする。
        path = os.path.join(self.base, "NetBelt-apply-test.zip")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
            z.writestr("NetBelt.exe", "EXE_FROM_ZIP")
        return path

    @staticmethod
    def _sha256(path):
        digest = hashlib.sha256()
        with io.open(path, "rb") as f:
            digest.update(f.read())
        return digest.hexdigest()

    def _run_without_powershell(self, zip_path, expected, first_dirs=()):
        root = os.environ.get("SystemRoot", r"C:\Windows")
        system32 = os.path.join(root, "System32")
        env = dict(os.environ)
        env["TEMP"] = self.temp
        env["TMP"] = self.temp
        # PowerShell のフォルダを含めない（cmd が powershell を見つけられない）
        env["PATH"] = ";".join(
            list(first_dirs) + [system32, root, os.path.join(system32, "Wbem")])
        out_path = os.path.join(self.base, "out.txt")
        with io.open(out_path, "wb") as out:
            proc = subprocess.Popen(
                '"%s" "%s" "%s" "%s"' % (
                    self.updater, zip_path,
                    os.path.join(self.app_dir, "NetBelt.exe"), expected),
                stdout=out, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, env=env)
            code = proc.wait(timeout=300)
        with io.open(out_path, encoding="utf-8", errors="replace") as f:
            return code, f.read()

    def test_missing_powershell_is_not_reported_as_a_hash_mismatch(self):
        """powershell を起動できないときは、展開の失敗として伝えること。"""
        good = self._make_zip()
        code, text = self._run_without_powershell(good, self._sha256(good))

        self.assertNotEqual(code, 0, text)
        self.assertNotIn(MISMATCH, text,
                         "powershell を起動できないのに不一致と案内した:\n"
                         + text)
        self.assertIn(EXPAND_FAILED, text, text)
        self.assertNotIn("更新が完了しました", text, text)
        with io.open(os.path.join(self.app_dir, "NetBelt.exe"), "rb") as f:
            self.assertEqual(f.read(), b"OLD-EXE",
                             "インストール先の exe を書き換えた:\n" + text)

    def test_unstartable_powershell_is_not_reported_as_a_hash_mismatch(self):
        """見つかった powershell.exe を起動できない（cmd の 216）ときも、展開の失敗として伝えること。"""
        fake_dir = os.path.join(self.base, "fakeps")
        os.makedirs(fake_dir)
        # 中身が実行ファイルでない powershell.exe。cmd は起動できず 216 を返す
        with io.open(os.path.join(fake_dir, "powershell.exe"), "wb") as f:
            f.write(b"not an exe")
        good = self._make_zip()
        code, text = self._run_without_powershell(
            good, self._sha256(good), first_dirs=[fake_dir])

        self.assertNotEqual(code, 0, text)
        self.assertNotIn(MISMATCH, text,
                         "powershell を起動できないのに不一致と案内した:\n"
                         + text)
        self.assertIn(EXPAND_FAILED, text, text)
        self.assertNotIn("更新が完了しました", text, text)
        with io.open(os.path.join(self.app_dir, "NetBelt.exe"), "rb") as f:
            self.assertEqual(f.read(), b"OLD-EXE",
                             "インストール先の exe を書き換えた:\n" + text)


if __name__ == "__main__":
    unittest.main()
