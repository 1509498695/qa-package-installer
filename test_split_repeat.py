import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import android_repeat
import apk_cache
import app


class RepeatTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.file = self.folder / "base.apk"
        self.file.write_bytes(b"package")
        self.remote = "/data/app/com.example.test/base.apk"
        self.calls = []
        self.logs = []

    def shell(self, cmd, timeout):
        self.calls.append(cmd)
        if cmd.startswith("pm path"):
            return 0, "package:" + self.remote
        if cmd.startswith("sha256sum"):
            return 0, hashlib.sha256(b"package").hexdigest() + "  " + self.remote
        return 0, "Success: streamed 7 bytes"

    def control(self, cmd):
        self.calls.append(cmd)
        return 0, "Success: created install session [123]" if "create" in cmd else "Success"

    def prepare(self, shell=None, cancel=lambda: None):
        return android_repeat.prepare_session("com.example.test", [self.file], shell or self.shell,
                                              self.control, cancel, self.logs.append)

    def test_same_payload_opens_real_session_and_writes(self):
        self.assertEqual(self.prepare(), "123")
        self.assertTrue(any("install-write -S 7 123" in x for x in self.calls))

    def test_same_version_and_length_different_bytes_force_transfer(self):
        self.file.write_bytes(b"changed")
        self.assertIsNone(self.prepare())
        self.assertFalse(any("install-create" in x for x in self.calls))

    def test_partial_remote_set_never_reused(self):
        result = android_repeat.verified_payloads("com.example.test", [self.file, self.file],
                                                 self.shell, lambda: None)
        self.assertEqual(result, [])

    def test_failed_write_abandons_before_fallback(self):
        def shell(cmd, timeout):
            return (1, "Failure") if cmd.startswith("pm install-write") else self.shell(cmd, timeout)
        self.assertIsNone(self.prepare(shell))
        self.assertEqual(self.calls[-1], "pm install-abandon 123")

    def test_cancel_before_writing_abandons(self):
        def cancel():
            if any("install-create" in x for x in self.calls):
                raise app.TaskStopped()
        with self.assertRaises(app.TaskStopped):
            self.prepare(cancel=cancel)
        self.assertEqual(self.calls[-1], "pm install-abandon 123")

    def test_selection_key_binds_device_build_and_tool(self):
        with patch.dict("os.environ", LOCALAPPDATA=str(self.folder)):
            path = self.folder / "app.apks"
            def make(content):
                with ZipFile(path, "w") as a:
                    a.writestr("toc.pb", b"toc")
                    a.writestr("splits/base.apk", content)
            make(b"one")
            with ZipFile(path) as a:
                key = apk_cache.selection_index(path, a, {"sdk": 30}, self.file)
                apk_cache.save_selection(key, [a.getinfo("splits/base.apk")])
                self.assertEqual([i.filename for i in apk_cache.read_selection(key, a)], ["splits/base.apk"])
                self.assertNotEqual(key, apk_cache.selection_index(path, a, {"sdk": 31}, self.file))
                self.file.write_bytes(b"other-tool")
                self.assertNotEqual(key, apk_cache.selection_index(path, a, {"sdk": 30}, self.file))
                self.file.write_bytes(b"package")
                doc=json.loads(key.read_text())
                doc["members"]=[]
                key.write_text(json.dumps(doc))
                self.assertEqual(apk_cache.read_selection(key, a), [])
            make(b"two")
            with ZipFile(path) as a:
                self.assertNotEqual(key, apk_cache.selection_index(path, a, {"sdk": 30}, self.file))

    def test_diagnosis_reports_auth_conflict_and_nas_access_failure(self):
        def probe(platform):
            if platform == "Android":
                return [("test", "test", "unauthorized")]
            raise RuntimeError("调试端口冲突")
        with patch.object(app, "probe", side_effect=probe), patch.object(app, "nas_query", side_effect=RuntimeError("没有权限")), patch.object(app, "command", return_value=(0, '{"debug":0,"bad":0,"usbBad":1}')):
            app.diagnose_connections("NAS", self.logs.append)
        lines="\n".join(self.logs)
        for expected in ("待授权", "调试端口冲突", "NAS · 没有权限", "USB 设备报告错误"):
            self.assertIn(expected, lines)
