import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile
import json

import core


class CoreTests(unittest.TestCase):
    def test_nas_address(self):
        self.assertEqual(core.nas_path("//nas/QA Packages/子目录/"), Path("//nas/QA Packages/子目录"))
        for invalid in ("", "C:/temp", "//nas", "//nas/share/..", "//?/UNC/nas/share"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                core.nas_path(invalid)

    def test_versions_sort_existing_directories_numerically(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            channel = root / "qa_android"
            channel.mkdir()
            for name in ("1.0.9", "1.0.10_rc1", "1.0.10", "backup"):
                (channel / name).mkdir()
            (channel / "1.0.11").write_text("")
            self.assertEqual(core.versions("qa_android", root), ["1.0.10", "1.0.10_rc1", "1.0.9"])
            with self.assertRaises(ValueError):
                core.versions("../qa_android", root)

    def test_nas_directory_layout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for build in ("10", "9"):
                folder = root / "qa_harmony_CN" / "1.0" / build
                folder.mkdir(parents=True)
                (folder / f"QA {build}.hap").write_bytes(b"test")
                (folder / "unrelated.txt").write_text("ignored")
            (root / "qa_ios").mkdir()
            (root / "qa_android_debug").mkdir()
            self.assertEqual(core.channels(root), ["qa_harmony_CN"])
            self.assertEqual([p.parent.name for p, _ in core.packages("qa_harmony_CN", "1.0", root)], ["10", "9"])
            with self.assertRaisesRegex(ValueError, "未找到版本目录"):
                core.packages("qa_harmony_CN", "1.0.1", root)
            with self.assertRaisesRegex(ValueError, "版本号"):
                core.packages("qa_harmony_CN", "../outside", root)

    def test_packages_include_one_more_directory_and_keep_full_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / "qa_android_example" / "1.2.3.4"
            files = {
                "release.APK": 1,
                "102/direct.apks": 2,
                "102/example_102/demo-release.apk": 3,
                "101/other/demo-release.apk": 4,
                "101/other/example.HAP": 5,
            }
            for name, size in {**files, "102/assets/log.zip": 1,
                               "102/assets/deeper/unrelated.apk": 1}.items():
                dest = folder / name
                dest.parent.mkdir(exist_ok=True, parents=True)
                dest.write_bytes(b"x" * size)
            got = core.packages("qa_android_example", "1.2.3.4", root)
            self.assertEqual([(p.relative_to(folder).as_posix(), size) for p, size in got],
                             list(files.items()))

    def test_hap_and_invalid_apks(self):
        with tempfile.TemporaryDirectory() as temp:
            hap = Path(temp) / "QA test.hap"
            with ZipFile(hap, "w") as output:
                output.writestr("module.json", json.dumps({"app": {
                    "bundleName": "test.app", "versionCode": 12, "versionName": "1.2"}}))
            self.assertEqual(core.metadata(hap), ("test.app", "12", "1.2"))
            apks = hap.with_suffix(".apks")
            with ZipFile(apks, "w"):
                pass
            with self.assertRaisesRegex(ValueError, "APK Set"):
                core.metadata(apks)

    def test_multiple_devices_and_targeted_commands(self):
        result = core.parse_devices("Android", "List of devices attached\na device usb:1 model:QA_Phone\nb unauthorized\nc offline\n")
        self.assertEqual(result, [("a", "QA Phone", "device"), ("b", "b", "unauthorized"), ("c", "c", "offline")])
        self.assertEqual(core.parse_devices("鸿蒙", "[Empty]\n"), [])
        self.assertEqual(core.install_command(Path("目录/QA test.apk"), "a")[1:5], ["-s", "a", "install", "-r"])
        self.assertEqual(core.install_command(Path("QA test.hap"), "b")[3:6], ["-t", "b", "install"])

    def test_readback_matches_whole_version(self):
        self.assertTrue(core.verified("Android", "versionCode=12 minSdk=23", "12"))
        self.assertFalse(core.verified("Android", "versionCode=123", "12"))
        self.assertTrue(core.verified("鸿蒙", '"versionCode": 12,', "12"))
        self.assertFalse(core.verified("鸿蒙", '"minCompatibleVersionCode": 12,', "12"))


if __name__ == "__main__":
    unittest.main()
