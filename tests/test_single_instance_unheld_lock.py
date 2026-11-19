# -*- coding: utf-8 -*-
"""誰も持っていない残った錠で起動を断らず、生きている相手の錠は奪わないことを確認する。

何が起きていたか: 錠の取り直しは「錠に書かれた PID が自分と同じとき」だけ
だった。QLockFile は錠の PID のプロセスが同じ名前で生きていれば相手が持って
いると判定し、中身の読めない錠・別のホストの錠は古いと判定しない。そのため
次の 3 つでは、誰も錠を持っていないのに「起動済み」と読み、約 3 秒後に
窓もメッセージも出さずに終わっていた（錠を手で消すまで毎回）。
- 異常終了で残った錠の PID を、同じ名前の別のプロセス（onefile の起動部など）
  が引き継いだ
- 錠が 0 バイト・壊れた中身で残った
- 錠に別のホスト名が書かれている（プロファイルの移行・PC 名の変更）

直し方: 錠を取れなかったら、PID によらず古い錠として外すのを 1 回試す。
Windows では持ち主が生きている錠はハンドルが開いたままで消せないので、
消せた＝誰も持っていない。生きている別のプロセスが持つ錠は消せず、今までどおり
断る（多重起動の防止は崩さない）ことも子プロセスで確かめる。

錠はテストごとの一時フォルダにだけ作る。
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, "src")

REPO_ROOT = Path(__file__).resolve().parent.parent

# 子プロセスの本体。錠を QLockFile で取るだけで、名前（QLocalServer）は
# 待ち受けない。待ち受けると、錠を誤って奪えたときも「名前へ繋がる」方の
# 確認で断られてしまい、錠の判定を確かめられない
_HOLDER = r"""
import sys, time
from PyQt6.QtCore import QCoreApplication, QLockFile
app = QCoreApplication([])
lock = QLockFile(sys.argv[1])
lock.setStaleLockTime(0)
print("HELD" if lock.tryLock(0) else "FAILED", flush=True)
sys.stdin.read()
"""

# 錠を持たずに眠っているだけの子プロセス（PID の持ち主として使う）
_SLEEPER = r"""
import os, sys
print(os.getpid(), flush=True)
sys.stdin.read()
"""


class UnheldLeftoverLockTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="nb-lock-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        root = self.root
        patcher = mock.patch(
            "core.single_instance.default_lock_path",
            lambda name: os.path.join(root, "%s.lock" % name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.name = "netbelt-test-%s" % uuid.uuid4().hex
        self.path = os.path.join(root, "%s.lock" % self.name)

    def _guard(self):
        from core.single_instance import SingleInstanceGuard
        guard = SingleInstanceGuard(name=self.name)
        guard.RAISE_RETRY_MS = 200
        self.addCleanup(guard.close)
        return guard

    def _spawn(self, code, *args):
        env = dict(os.environ, PYTHONIOENCODING="utf-8",
                   QT_QPA_PLATFORM="offscreen")
        process = subprocess.Popen(
            [sys.executable, "-c", code] + list(args), cwd=str(REPO_ROOT),
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace")

        def stop():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=30)
        self.addCleanup(stop)
        return process

    def _template(self):
        """本物の QLockFile が書いた錠の中身（PID は自分のもの）を返す"""
        from PyQt6.QtCore import QLockFile
        lock = QLockFile(self.path)
        lock.setStaleLockTime(0)
        self.assertTrue(lock.tryLock(0))
        with open(self.path, "rb") as f:
            content = f.read()
        lock.unlock()
        self.assertFalse(os.path.exists(self.path))
        return content

    @staticmethod
    def _replace_line(content, index, value):
        lines = content.split(b"\n")
        lines[index] = value
        return b"\n".join(lines)

    def _leave(self, content):
        """どのプロセスも開いていない錠ファイルを置く（異常終了の模擬）"""
        with open(self.path, "wb") as f:
            f.write(content)

    def _assert_reclaimed(self, guard, what):
        started = time.monotonic()
        refused = guard.another_instance_is_running()
        self.assertFalse(refused, "%s の残った錠で起動を断っている" % what)
        self.assertIsNotNone(guard._lock, "%s の残った錠を取り直せていない" % what)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_a_lock_whose_pid_belongs_to_another_live_process_is_reclaimed(self):
        """錠の PID を同じ名前の別のプロセスが引き継いでいても、取り直せること。"""
        template = self._template()
        sleeper = self._spawn(_SLEEPER)
        pid = int(sleeper.stdout.readline().strip())
        self.assertNotEqual(pid, os.getpid())
        self._leave(self._replace_line(template, 0, str(pid).encode()))

        self._assert_reclaimed(self._guard(), "生きている別のプロセスの PID")

    def test_unparsable_or_foreign_host_locks_are_reclaimed(self):
        """中身の読めない錠・別のホストの錠も、誰も持っていなければ取り直せること。"""
        template = self._template()
        # PID は終わったプロセスのもの（自分の PID のままだと、PID の一致
        # だけで取り直す作りでも通ってしまう）
        finished = self._spawn(_SLEEPER)
        dead_pid = finished.stdout.readline().strip().encode()
        finished.stdin.close()
        finished.wait(timeout=30)
        other_host = self._replace_line(self._replace_line(
            self._replace_line(template, 0, dead_pid),
            2, b"OTHER-HOST-EXAMPLE"), 3, b"0123456789abcdef")
        cases = [
            ("empty", b""),
            ("garbage", b"\xff\xfegarbage"),
            ("other host", other_host),
        ]
        for what, content in cases:
            with self.subTest(what):
                self._leave(content)
                guard = self._guard()
                self._assert_reclaimed(guard, what)
                guard.close()

    def test_a_lock_held_by_a_live_process_is_not_taken(self):
        """別のプロセスが実際に持っている錠は奪わず、起動済みと判定すること。"""
        holder = self._spawn(_HOLDER, self.path)
        self.assertEqual(holder.stdout.readline().strip(), "HELD",
                         "子プロセスが錠を取れていない")

        guard = self._guard()
        self.assertTrue(guard.another_instance_is_running(),
                        "生きているプロセスの持つ錠を奪って起動を通している")
        self.assertIsNone(guard._lock)
        self.assertTrue(os.path.exists(self.path),
                        "生きているプロセスの持つ錠が消された")
        self.assertIsNone(holder.poll())


if __name__ == "__main__":
    unittest.main()
