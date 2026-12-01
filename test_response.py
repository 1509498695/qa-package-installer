from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import app


class CommandTests(unittest.TestCase):
    def test_large_output_and_split_utf8_reach_final_result_and_log(self):
        script = ("import os, time; "
                  "os.write(1, b'x' * 200000 + b'\\xe5'); time.sleep(.1); "
                  "os.write(2, b'\\xae\\x89'); raise SystemExit(3)")
        log = []
        code, output = app.command([sys.executable, "-c", script], report=log.append)
        self.assertEqual(code, 3)
        self.assertEqual(output, "x" * 200000 + "安")
        self.assertEqual("".join(log), output)

    def test_timeout_and_failed_launch(self):
        with self.assertRaisesRegex(RuntimeError, "响应超时"):
            app.command([sys.executable, "-c", "import time; time.sleep(5)"], 100)
        with self.assertRaisesRegex(RuntimeError, "启动失败"):
            app.command([Path("not-a-real-test-command.exe")])


class DropdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gui = QApplication.instance() or QApplication([])

    def setUp(self):
        self.enterContext(patch.object(app.Window, "read_channels"))
        self.enterContext(patch.object(app.Window, "refresh"))
        self.window = app.Window()
        self.window.show()
        self.gui.processEvents()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()

    def test_version_allows_typing_and_keyboard_selection(self):
        combo = self.window.version_selector
        self.window.set_version_choices(["1.2.3.5", "1.2.3.4"])
        combo.lineEdit().setFocus()
        QTest.keyClicks(combo.lineEdit(), "9.8.7")
        self.assertEqual(combo.currentText(), "9.8.7")
        combo.showPopup()
        QTest.keyClick(combo.package_list, Qt.Key.Key_Down)
        QTest.keyClick(combo.package_list, Qt.Key.Key_Return)
        self.assertEqual(combo.currentText(), "1.2.3.4")
        self.assertFalse(combo.panel.isVisible())
        combo.showPopup()
        QTest.mouseClick(combo.lineEdit(), Qt.MouseButton.LeftButton)
        self.assertFalse(combo.panel.isVisible())

    def test_switch_dropdown_or_tab_dismisses_previous_list(self):
        w = self.window
        w.set_version_choices(["1.0"])
        w.packages.addItem("sample.apk", "sample.apk")
        w.version_selector.showPopup()
        QTest.mouseClick(w.packages, Qt.MouseButton.LeftButton)
        self.assertFalse(w.version_selector.panel.isVisible())
        self.assertTrue(w.packages.panel.isVisible())
        w.tabs.setCurrentIndex(1)
        self.assertFalse(w.packages.panel.isVisible())


if __name__ == "__main__":
    unittest.main()
