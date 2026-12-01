"""Run the same window actions a QA user performs against connected test phones."""
import argparse
from pathlib import Path
import time

from PySide6.QtWidgets import QApplication
from app import Window


def wait_until(application, test, limit):
    deadline = time.monotonic() + limit
    while not test():
        application.processEvents()
        if time.monotonic() >= deadline:
            raise TimeoutError("等待验收条件超时")
        time.sleep(0.05)


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", required=True)
    parser.add_argument("--version", default="1.2.3.4")
    parser.add_argument("--file", required=True)
    parser.add_argument("--local", type=Path)
    parser.add_argument("--log", type=Path, required=True)
    args = parser.parse_args()
    application = QApplication([])
    window = Window()
    window.show()
    try:
        if args.local:
            window.set_file(str(args.local))
        else:
            wait_until(application, lambda: window.channel.findText(args.channel) >= 0, 35)
            window.channel.setCurrentText(args.channel)
            window.version.setText(args.version)
            fetch_started = time.monotonic()
            window.fetch.click()
            wait_until(application, lambda: bool(window.packages.count()), 35)
            window.add_log(f"NAS 查询耗时 {time.monotonic() - fetch_started:.1f} 秒")
            for i in range(window.packages.count()):
                if Path(window.packages.itemData(i)).name == args.file:
                    window.packages.setCurrentIndex(i)
                    break
            else:
                raise ValueError("NAS 未返回指定包")
        wait_until(application, lambda: window.install.isEnabled(), 35)
        if window.target.count() != 1:
            raise ValueError("真机验收要求只有一台匹配测试机")
        window.install.click()
        wait_until(application, lambda: not window.busy, 1800)
        print(window.status.text())
        return 0 if window.status.text().startswith("安装成功") else 2
    finally:
        window.discovery.stop()
        window.pool.waitForDone(15000)
        args.log.write_text(window.log.toPlainText() + "\n" + window.status.text(), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(run())
