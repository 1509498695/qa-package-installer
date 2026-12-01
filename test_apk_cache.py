from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
from zipfile import BadZipFile, ZipFile

import apk_cache


class CacheTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.temp = Path(temp)
        self.root = self.temp / "cache"
        self.log = []
        self.source = self.make("a", b"first")

    def make(self, folder, data):
        where = self.temp / folder
        where.mkdir(exist_ok=True)
        path = where / "same.apks"
        with ZipFile(path, "w") as archive:
            archive.writestr("toc.pb", b"x")
            archive.writestr("universal.apk", data)
        return path

    def use(self, source=None, **options):
        source = source or self.source
        with ZipFile(source) as archive, TemporaryDirectory(dir=self.temp) as work:
            with apk_cache.universal(source, archive, archive.getinfo("universal.apk"), Path(work),
                                     options.pop("cancel", lambda: None), self.log.append,
                                     root=self.root, **options) as apk:
                return apk, apk.read_bytes()

    def test_same_name_new_build_replacement_and_corruption(self):
        a, _ = self.use()
        self.assertEqual(self.use()[0], a)
        b, _ = self.use(self.make("b", b"first"))
        self.assertNotEqual(a, b)
        self.source = self.make("a", b"other")
        c, _ = self.use()
        self.assertNotEqual(a, c)
        c.write_bytes(b"wrong")
        self.assertEqual(self.use(), (c, b"other"))
        self.assertTrue(any("校验失败" in x for x in self.log))

    def test_stop_during_extraction_and_recover_stale_partial(self):
        class Stop(Exception):
            pass

        def cancel():
            if list(self.root.glob("*.part")):
                raise Stop()

        with self.assertRaises(Stop):
            self.use(cancel=cancel)
        self.assertFalse(list(self.root.glob("*.apk")) + list(self.root.glob("*.part")))
        stale = self.root / ("0" * 64 + ".part")
        stale.write_bytes(b"unfinished")
        self.use()
        self.assertFalse(stale.exists())

    def test_concurrent_writers_prepare_only_once(self):
        entered, resume = Event(), Event()
        copy = apk_cache.copy_member
        def slow(*args):
            entered.set()
            self.assertTrue(resume.wait(4))
            copy(*args)
        with patch.object(apk_cache, "copy_member", side_effect=slow) as copies, ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.use)
            self.assertTrue(entered.wait(4))
            second = pool.submit(self.use)
            resume.set()
            self.assertEqual(first.result(), second.result())
            self.assertEqual(copies.call_count, 1)

    def test_capacity_skips_active_install_then_evicts(self):
        a, _ = self.use(capacity=5)
        other = self.make("b", b"other")
        with a.open("rb"):
            self.assertNotEqual(self.use(other, capacity=5)[0].parent, self.root)
            self.assertTrue(a.exists())
        self.assertEqual(self.use(other, capacity=5)[0].parent, self.root)
        self.assertFalse(a.exists())

    def test_wait_can_cancel_and_crashed_writer_releases_lock(self):
        self.root.mkdir()
        script = """from pathlib import Path
import os, sys, time
from apk_cache import writer_lock
root = Path(sys.argv[1])
with writer_lock(root, lambda: None):
    (root / ('0'*64 + '.part')).write_bytes(b'partial')
    print('locked', flush=True)
    sys.stdin.readline()
    os._exit(9)
"""
        with subprocess.Popen([sys.executable, "-c", script, str(self.root)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as writer:
            try:
                self.assertEqual(writer.stdout.readline().strip(), "locked")
                checks = []
                def cancel():
                    checks.append(True)
                    if len(checks) == 3:
                        raise InterruptedWait()
                class InterruptedWait(Exception):
                    pass
                with self.assertRaises(InterruptedWait):
                    self.use(cancel=cancel)
            finally:
                writer.stdin.write("\n")
                writer.stdin.flush()
                writer.wait(timeout=5)
        self.assertEqual(writer.returncode, 9)
        self.assertEqual(self.use()[1], b"first")
        self.assertFalse(list(self.root.glob("*.part")))

    def test_unavailable_cache_and_low_space_fallback(self):
        self.root.write_text("unavailable")
        self.assertEqual(self.use()[1], b"first")
        with patch("apk_cache.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            with self.assertRaisesRegex(RuntimeError, "空间不足"):
                self.use()

    def test_corrupt_source_never_publishes(self):
        self.source.write_bytes(self.source.read_bytes().replace(b"first", b"wrong", 1))
        with self.assertRaises(BadZipFile):
            self.use()
        self.assertFalse(list(self.root.glob("*.apk")) + list(self.root.glob("*.part")))
