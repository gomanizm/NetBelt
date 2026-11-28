"""リリース本文が、その版の節だけでできていることの検証。

リリース本文は、更新の通知（更新ダイアログ）と GitHub のリリースのページに
そのまま出る。これまでは CHANGELOG のその版の節の下へ、区切り線を挟んで、
導入の手順やライセンスの案内（.github/release-body.md）を続けていた。通知が
長くなり、何が変わったのかが埋もれていたので、本文は見出しとその版の節だけに
した（導入の手順は README.md、ライセンスと対応するソースコードの案内は
LICENSING.md にある）。案内文のファイルは、その後リポジトリから消した。

ここでは「Build release notes」の run ブロックを yml から抜き出し、作業場所の
PowerShell に実行させる（抜き出し方と実行の形は test_release_notes_step と
同じ。手元に pwsh が無いので Windows PowerShell 5.1）。案内文のファイルを
置かない場合と、置いた場合の両方で、本文が見出しとその版の節だけになることを
確かめる。前者は、案内文を条件なしに読む形へ戻すと段が失敗して落ちる。後者は、
ファイルがあるときだけ続ける形へ戻すと落ちる。
"""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, "tests")

from test_release_notes_step import (  # noqa: E402
    VERSION, VERSION_EXPR, _notes_step)

EXPECTED_BODY = ("## v1.3.1 で変わったこと\n\n"
                 "### 修正\n\n"
                 "- fixed something\n"
                 "- fixed another thing")


@unittest.skipUnless(os.name == "nt", "PowerShell が要る")
class ReleaseNotesBodyOnlyTest(unittest.TestCase):

    def setUp(self):
        self.script, shell = _notes_step()
        self.assertIsNotNone(self.script, "run ブロックが見つからない")
        self.assertEqual(shell, "pwsh",
                         "前提が崩れている（このテストは PowerShell を前提にしている）")
        self.assertIn(VERSION_EXPR, self.script, "版の埋め込み方が変わっている")
        self.script = self.script.replace(VERSION_EXPR, VERSION)
        # 案内文のファイル（.github/release-body.md）は、ここでは置かない
        self.ws = tempfile.mkdtemp(prefix="netbelt_notesbody_")
        self.addCleanup(shutil.rmtree, self.ws, True)
        with io.open(os.path.join(self.ws, "CHANGELOG.md"), "w",
                     encoding="utf-8", newline="\n") as f:
            f.write("\n".join([
                "# Changelog", "",
                "## [1.3.1] - 2026-09-23", "",
                "### 修正", "",
                "- fixed something",
                "- fixed another thing", "",
                "## [1.3.0] - 2026-09-01",
                "- old"]) + "\n")

    def _run_step(self):
        script = os.path.join(self.ws, "step.ps1")
        with io.open(script, "w", encoding="utf-8-sig", newline="") as f:
            f.write(self.script)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-Command", "$ErrorActionPreference = 'stop'; . '%s'" % script],
            cwd=self.ws, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
        return proc.returncode, proc.stdout.decode("mbcs", "replace")

    def _notes(self):
        path = os.path.join(self.ws, "release_notes.md")
        with io.open(path, encoding="utf-8-sig", newline="") as f:
            return f.read().replace("\r\n", "\n").rstrip("\n")

    def test_the_body_is_the_heading_and_the_section_only(self):
        """本文は、見出しとその版の節だけであること（案内文のファイルが無くても作れる）。"""
        self.assertFalse(
            os.path.exists(os.path.join(self.ws, ".github", "release-body.md")),
            "前提が崩れている（作業場所に案内文のファイルがある）")

        code, out = self._run_step()

        self.assertEqual(code, 0, out)
        self.assertEqual(self._notes(), EXPECTED_BODY, out)

    def test_an_existing_guide_file_is_not_appended(self):
        """案内文のファイルがあっても、本文の下へ続けないこと。"""
        os.makedirs(os.path.join(self.ws, ".github"))
        with io.open(os.path.join(self.ws, ".github", "release-body.md"), "w",
                     encoding="utf-8", newline="\n") as f:
            f.write("## NetBelt ポータブル版\n\nタグ {{TAG}} の案内\n")

        code, out = self._run_step()

        self.assertEqual(code, 0, out)
        self.assertEqual(self._notes(), EXPECTED_BODY, out)


if __name__ == "__main__":
    unittest.main()
