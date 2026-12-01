import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

import app
import emulators


class EmulatorTests(unittest.TestCase):
    def test_ports_from_multiple_instances_and_saved_endpoint(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for index, port in enumerate(("16384", 16416, 5037)):
                config = root / "vms" / str(index) / "configs" / "vm_config.json"
                config.parent.mkdir(parents=True)
                config.write_text(json.dumps({"vm": {"nat": {"port_forward": {"adb": {"host_port": port}}}}}))
            self.assertEqual(emulators.configured_endpoints("localhost:16384", [root]),
                             ["127.0.0.1:16384", "127.0.0.1:16416"])
        for invalid in ["0", "65536", "5037", "192.168.1.2:5555", "5555 extra"]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                emulators.endpoint(invalid)

    def test_discovery_preserves_phone_and_already_registered_emulator(self):
        initial = [("usb-1", "Phone", "device"), ("emulator-5554", "SDK", "device")]
        address = "127.0.0.1:16416"
        ready = initial + [(address, "Guest", "device")]
        with patch.object(app, "probe", side_effect=[initial, ready]), patch.object(emulators, "mumu_roots"), \
                patch.object(emulators, "configured_endpoints", return_value=["127.0.0.1:5555", address]), \
                patch.object(emulators, "listening", return_value=True) as listening, patch.object(app, "command") as cmd:
            self.assertEqual(app.discover_android(), ready)
            cmd.assert_called_once_with([app.core.ADB, "connect", address], 3500)
            listening.assert_called_once_with(address)

    def test_manual_connection_requires_online_matching_target(self):
        address = "127.0.0.1:16416"
        usb = [("other", "Phone", "device")]
        with patch.object(app, "probe", return_value=usb), patch.object(app, "command", return_value=(0, "cannot connect")):
            with self.assertRaisesRegex(RuntimeError, "未就绪"):
                app.discover_android(requested="16416")
        with patch.object(app, "probe", side_effect=[usb, [(address, "Guest", "unauthorized")]]), \
                patch.object(app, "command", return_value=(0, "connected")):
            with self.assertRaisesRegex(RuntimeError, "待授权"):
                app.discover_android(requested="16416")
        online = usb + [(address, "Guest", "device")]
        with patch.object(app, "probe", return_value=online), patch.object(app, "command") as cmd, \
                patch.object(app.emulator_adb.server, "inventory", return_value=({address}, 55001)):
            self.assertEqual(app.discover_android(requested="16416"), online)
            cmd.assert_not_called()

    def test_adb_conflict_allows_private_manual_connection(self):
        addr = "127.0.0.1:62001"
        ready = [(addr, "Nox", "device")]
        with patch.object(app, "probe", side_effect=[app.SharedAdbError("protocol 36"), ready]), \
                patch.object(app, "command", return_value=(0, "connected")) as cmd:
            self.assertEqual(app.discover_android(requested="62001"), ready)
            cmd.assert_called_once_with([app.core.ADB, "connect", addr], 5000)

    def test_private_serial_routes_adb_and_bundletool_together(self):
        addr = "127.0.0.1:62001"
        env = {}
        with patch.object(app.emulator_adb.server, "target_port", side_effect=lambda s: 54545 if s == addr else None):
            adb = [app.core.ADB, "-s", addr, "shell", "pm", "path", "qa.test"]
            self.assertEqual(app.emulator_adb.route(adb, env), [adb[0], "-P", "54545", *adb[1:]])
            phone = [app.core.ADB, "-s", "usb-phone", "get-state"]
            self.assertEqual(app.emulator_adb.route(phone, env), phone)
            java = [app.core.JAVA, "-jar", app.core.BUNDLE, "get-device-spec", "--device-id=" + addr]
            self.assertEqual(app.emulator_adb.route(java, env), java)
            self.assertEqual(env, {"ANDROID_ADB_SERVER_PORT": "54545", "ADB_SERVER_SOCKET": "tcp:localhost:54545"})

    def test_readback_retries_without_resubmitting_install_or_accepting_wrong_version(self):
        addr = "127.0.0.1:62001"
        args = [app.core.ADB, "-s", addr, "shell", "dumpsys", "package", "qa.test"]
        stop = Mock()
        stop.wait.return_value = False
        replies = [(1, f"device '{addr}' not found"), (0, "connected"), (0, "versionCode=6"), (0, "versionCode=7")]
        with patch.object(app, "command", side_effect=replies) as cmd:
            self.assertEqual(app.read_installed_version(args, "Android", "7", stop, lambda _: None), replies[-1])
            self.assertEqual([c.args[0] for c in cmd.call_args_list], [args, [app.core.ADB, "connect", addr], args, args])
        with patch.object(app, "command", return_value=(0, "versionCode=71")) as cmd:
            rc, data = app.read_installed_version(args, "Android", "7", stop, lambda _: None)
            self.assertFalse(app.core.verified("Android", data, "7"))
            self.assertEqual(cmd.call_count, 4)

    def test_two_instances_are_distinguishable_and_hap_uses_its_own_target(self):
        gui = QApplication.instance() or QApplication([])
        with patch.object(app.Window, "read_channels"), patch.object(app.Window, "refresh"):
            window = app.Window()
            try:
                gui.processEvents()
                window.tabs.setCurrentIndex(1)
                window.local = Path("local.apks")
                for port in (16384, 16416):
                    window.devices["Android"].append((f"127.0.0.1:{port}", "Test", "device"))
                window.update_target()
                self.assertEqual(window.target.count(), 2)
                self.assertEqual(window.target.currentIndex(), -1)
                self.assertIn("16416", window.target.itemText(1))
                window.target.setCurrentIndex(1)
                self.assertEqual(window.target.currentData(), "127.0.0.1:16416")
                self.assertTrue(window.install.isEnabled())
                window.local = Path("local.hap")
                window.update_target()
                self.assertEqual(window.target.count(), 0)
                self.assertFalse(window.install.isEnabled())
                self.assertFalse(window.emulator_button.isEnabled())
            finally:
                window.close()
                window.deleteLater()
