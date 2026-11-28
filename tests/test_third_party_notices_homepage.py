# -*- coding: utf-8 -*-
"""THIRD-PARTY-NOTICES.txt の「配布元」が、変更履歴ではなくホームページを指すことの検証。

Home-page の欄が無いパッケージでは Project-URL から配布元を選ぶ。先頭を無条件に
採ると、cryptography 50.0.2 のように changelog が先頭にあるパッケージでは
配布元が変更履歴のページになる。ラベルが homepage / source などのものを先に採る。
"""
import email.message
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "tools", "gen_third_party_notices.py")


def _load_generator():
    spec = importlib.util.spec_from_file_location("gen_third_party_notices_homepage", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeDist:
    def __init__(self, headers):
        self.metadata = email.message.Message()
        for key, value in headers:
            self.metadata[key] = value


class NoticesHomepageTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.gen = _load_generator()

    def test_homepage_label_wins_over_earlier_changelog(self):
        dist = _FakeDist([
            ("Name", "fakepkg"),
            ("Project-URL", "changelog, https://example.com/changelog/"),
            ("Project-URL", "Homepage, https://example.com/home"),
            ("Project-URL", "source, https://example.com/src"),
        ])
        self.assertEqual(self.gen.homepage_of(dist), "https://example.com/home")

    def test_source_label_wins_over_earlier_changelog(self):
        dist = _FakeDist([
            ("Name", "fakepkg"),
            ("Project-URL", "Changelog, https://example.com/changes"),
            ("Project-URL", "Repository, https://example.com/repo"),
        ])
        self.assertEqual(self.gen.homepage_of(dist), "https://example.com/repo")

    def test_each_home_label_wins_over_earlier_changelog(self):
        # urllib3・charset-normalizer は Code、idna は Source に頼って配布元が決まる
        for label in ("homepage", "Home", "Source", "Repository", "code"):
            with self.subTest(label=label):
                dist = _FakeDist([
                    ("Name", "fakepkg"),
                    ("Project-URL", "Changelog, https://example.com/changes"),
                    ("Project-URL", label + ", https://example.com/x"),
                ])
                self.assertEqual(self.gen.homepage_of(dist), "https://example.com/x")

    def test_first_project_url_without_known_label(self):
        dist = _FakeDist([
            ("Name", "fakepkg"),
            ("Project-URL", "Documentation, https://example.com/docs"),
            ("Project-URL", "Changelog, https://example.com/changes"),
        ])
        self.assertEqual(self.gen.homepage_of(dist), "https://example.com/docs")

    def test_home_page_field_is_kept(self):
        dist = _FakeDist([
            ("Name", "fakepkg"),
            ("Home-page", "https://example.com/hp"),
            ("Project-URL", "homepage, https://example.com/other"),
        ])
        self.assertEqual(self.gen.homepage_of(dist), "https://example.com/hp")

    def test_no_url_at_all(self):
        dist = _FakeDist([("Name", "fakepkg")])
        self.assertEqual(self.gen.homepage_of(dist), "")


class GeneratedOriginLineTest(unittest.TestCase):
    """生成物の「配布元:」の行に、ラベルで選んだ URL が載ること（main() の配線）"""

    DIST_INFO = "netbelt_fake_origin-1.0.dist-info"

    def setUp(self):
        self.site = tempfile.mkdtemp(prefix="netbelt-origin-")
        self.addCleanup(shutil.rmtree, self.site, True)
        files = {
            self.DIST_INFO + "/METADATA":
                "Metadata-Version: 2.1\nName: netbelt-fake-origin\nVersion: 1.0\n"
                "License: MIT\n"
                "Project-URL: Changelog, https://example.com/changes\n"
                "Project-URL: Homepage, https://example.com/home\n",
            self.DIST_INFO + "/LICENSE": "FAKE-ORIGIN-LICENSE-TEXT\n",
        }
        record = self.DIST_INFO + "/RECORD"
        files[record] = "".join("%s,,\n" % p for p in sorted(files)) + record + ",,\n"
        for path, body in files.items():
            full = os.path.join(self.site, *path.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with io.open(full, "w", encoding="utf-8", newline="\n") as f:
                f.write(body)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = self.site
        proc = subprocess.run([sys.executable, SCRIPT], cwd=REPO_ROOT, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr.decode("utf-8", "replace"))
        self.text = proc.stdout.decode("utf-8")

    def _section(self):
        lines = self.text.splitlines()
        start = lines.index("netbelt-fake-origin 1.0")
        end = start + 1
        while end < len(lines) and lines[end] != "=" * 78:
            end += 1
        return lines[start:end]

    def test_origin_line_uses_homepage_label(self):
        section = self._section()
        self.assertIn("配布元: https://example.com/home", section)
        self.assertNotIn("配布元: https://example.com/changes", section)


if __name__ == "__main__":
    unittest.main()
