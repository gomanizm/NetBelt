"""known_hosts の保存で、一時ファイルをディスクへ書き出してから差し替えることを検証する。

何が起きていたか。_save_known_hosts は一時ファイルへ書いて閉じるだけで、flush と
os.fsync をせずに os.replace で差し替えていた。差し替え（名前の付け替え）だけが
先にディスクへ記録された直後に電源が落ちると、known_hosts が空や 0 埋めになり、
保存済みの全機器が初回扱いに戻りうる。config.json の保存と旧 known_hosts の
引き継ぎは、差し替えの前に fsync している。

どう直したか。一時ファイルへ行を書いたあと、閉じる前に f.flush() と
os.fsync(f.fileno()) を呼ぶ。
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, "src")

import paramiko                                     # noqa: E402


class KnownHostsSaveFsyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key_a = paramiko.ECDSAKey.generate()
        cls.key_c = paramiko.ECDSAKey.generate()

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="netbelt-khfsync-"))
        self.addCleanup(shutil.rmtree, str(self.dir), True)
        self.known_hosts = self.dir / "known_hosts"

    def _save_and_record(self, entry):
        from core import ssh_connection
        events = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(fd):
            st = os.fstat(fd)
            events.append(("fsync", (st.st_dev, st.st_ino), st.st_size))
            return real_fsync(fd)

        def replace(src, dst, *args, **kwargs):
            st = os.stat(src)
            events.append(("replace", (st.st_dev, st.st_ino), st.st_size))
            return real_replace(src, dst, *args, **kwargs)

        with mock.patch.object(ssh_connection.os, "fsync", fsync), \
                mock.patch.object(ssh_connection.os, "replace", replace):
            ssh_connection._save_known_hosts(self.known_hosts, entry)
        return events

    def _assert_fsynced_before_replace(self, events):
        replaced = [e for e in events if e[0] == "replace"]
        self.assertEqual(len(replaced), 1, events)
        index = events.index(replaced[0])
        synced = [e for e in events[:index]
                  if e[0] == "fsync" and e[1] == replaced[0][1]]
        self.assertTrue(synced, "差し替えの前に一時ファイルを fsync していない: %r"
                        % (events,))
        # 書き終えた後の内容を fsync していること
        self.assertEqual(synced[-1][2], replaced[0][2])

    def test_new_file_is_fsynced_before_replace(self):
        events = self._save_and_record(("192.0.2.1", self.key_a))
        self._assert_fsynced_before_replace(events)

    def test_appended_file_is_fsynced_before_replace(self):
        self.known_hosts.write_bytes(
            ("192.0.2.2 %s %s\r\n" % (self.key_c.get_name(),
                                     self.key_c.get_base64())).encode("ascii"))
        events = self._save_and_record(("192.0.2.1", self.key_a))
        self._assert_fsynced_before_replace(events)
        self.assertIn(b"192.0.2.1 ", self.known_hosts.read_bytes())


if __name__ == "__main__":
    unittest.main()
