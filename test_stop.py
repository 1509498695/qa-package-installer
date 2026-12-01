from pathlib import Path
import sys
import time
import unittest
from threading import Event
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

import app


class StopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gui = QApplication.instance() or QApplication([])

    def setUp(self):
        self.enterContext(patch.object(app.Window, "read_channels"))
        self.enterContext(patch.object(app.Window, "refresh"))
        self.enterContext(patch.object(app.core, "metadata", return_value=("test.app", "12", "1.2")))
        device = [("test-phone", "Test phone", "device")]
        self.enterContext(patch.object(app, "probe", return_value=device))
        self.window = app.Window()
        self.window.devices["鸿蒙"] = device
        self.window.local = Path("test.hap")
        self.window.tabs.setCurrentIndex(1)
        self.window.update_target()

    def tearDown(self):
        if self.window.stop_event:
            self.window.stop_event.set()
        self.window.pool.waitForDone(5000)
        self.gui.processEvents()
        self.window.close()
        self.window.deleteLater()

    def wait_for(self, predicate):
        until = time.monotonic() + 5
        while time.monotonic() < until:
            self.gui.processEvents()
            if predicate():
                return
            time.sleep(0.005)
        self.fail("Timed out: " + self.window.status.text())

    def stop_slow_command(self, phase):
        real_command = app.command
        entered = Event()

        def command(args, *options, on_started=None, **kwargs):
            if phase in args:
                def started():
                    if on_started:
                        on_started()
                    entered.set()

                return real_command([sys.executable, "-c", "import time; time.sleep(20)"],
                                    *options, on_started=started, **kwargs)
            if "install" in args:
                if on_started:
                    on_started()
                return 0, "install bundle successfully"
            self.fail(f"Unexpected command {args}")

        with patch.object(app, "command", side_effect=command):
            button = self.window.recheck if self.window.saved_readback else self.window.install
            button.click()
            self.wait_for(entered.is_set)
            self.window.tabs.setCurrentIndex(0)
            self.assertTrue(self.window.install.isEnabled())
            self.window.install.click()
            self.assertFalse(self.window.install.isEnabled())
            self.assertIn("停止", self.window.install.text())
            self.wait_for(lambda: not self.window.busy)
            self.window.tabs.setCurrentIndex(1)
            self.assertEqual(self.window.install.text(), "安装")

    def test_interrupted_submission_preserves_original_readback_target(self):
        self.stop_slow_command("install")
        self.assertIn("手机端安装结果待确认", self.window.status.text())
        self.assertIsNone(self.window.verified_install)
        with patch.object(app, "command", return_value=(0, '{"versionCode": 12}')) as read:
            self.window.recheck.click()
            self.wait_for(lambda: not self.window.busy)
        self.assertIn("test-phone", read.call_args.args[0])
        self.assertIn("手机当前版本已核对", self.window.status.text())
        self.assertIsNone(self.window.verified_install)

    def test_interrupted_readback_can_be_stopped_and_retried(self):
        self.stop_slow_command("dump")
        self.assertIn("安装命令已成功", self.window.status.text())
        self.assertIsNone(self.window.verified_install)
        self.stop_slow_command("dump")
        self.assertIn("可重新回读", self.window.status.text())
        with patch.object(app, "command", return_value=(0, '{"versionCode": 12}')):
            self.window.recheck.click()
            self.wait_for(lambda: not self.window.busy)
        self.assertEqual(self.window.install.text(), "已安装")
        self.assertFalse(self.window.install.isEnabled())
        self.assertFalse(self.window.reinstall.isHidden())


if __name__ == "__main__":
    unittest.main()
