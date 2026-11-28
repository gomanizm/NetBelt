"""リリースのワークフローが、ZIP と別にチェックサムを添付することの検証。

build-release.yml は、Compress-Archive で portable\\* を ZIP にした「後」で、
ZIP の外に "<ZIP 名>.sha256" を作り、Create Release で ZIP と並べて添付する。
自動更新は、選んだ ZIP と同じ名前に .sha256 を足した添付を探して照合する
（src/core/version_manager.py の check_for_updates と download_update）。
添付が見つからないと「チェックサムを取得できないため更新を中止します」で
止まるので、ワークフローが添付をやめると、自動更新はだれの手元でも通らなくなる。

ここでは、ワークフローの 3 か所（ZIP の名前、.sha256 を書き出す所、Release に
添付するファイルの指定）がそろっていることを確かめる。

このテストは、もとは tests/test_release_body_checksum.py にあった（リリース
本文に続けていた案内文が、チェックサムの在り処を正しく案内することの検証と
一緒だった）。1.3.5 でリリース本文に案内文を続けるのをやめ、
案内文のファイルを消したので、ワークフローを見るこの 1 件だけを残した。
"""
import io
import os
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOW = os.path.join(REPO_ROOT, ".github", "workflows", "build-release.yml")


def _read(path):
    with io.open(path, encoding="utf-8") as f:
        return f.read()


class ReleaseChecksumAssetTest(unittest.TestCase):

    def setUp(self):
        self.workflow = _read(WORKFLOW)

    def test_the_checksum_is_attached_beside_the_zip(self):
        """ワークフローは ZIP と別に "<ZIP 名>.sha256" を作り、添付すること。"""
        self.assertIn('$zipName = "NetBelt-v${version}-Windows-Portable.zip"',
                      self.workflow)
        self.assertIn('"$zipName.sha256"', self.workflow)
        self.assertIn("NetBelt-v*-Windows-Portable.zip.sha256", self.workflow)


if __name__ == "__main__":
    unittest.main()
