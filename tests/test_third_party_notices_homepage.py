# -*- coding: utf-8 -*-
"""THIRD-PARTY-NOTICES.txt の「配布元」が、変更履歴ではなくホームページを指すことの検証。

Home-page の欄が無いパッケージでは Project-URL から配布元を選ぶ。先頭を無条件に
採ると、cryptography 50.0.2 のように changelog が先頭にあるパッケージでは
配布元が変更履歴のページになる。ラベルが homepage / source などのものを先に採る。
"""
import email.message
import importlib.util
import os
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


if __name__ == "__main__":
    unittest.main()
