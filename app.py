from pathlib import Path
from collections import Counter
import codecs
import json
import os
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from zipfile import ZipFile

import core

# NAS helpers exit before loading the GUI and Android manifest parser.
if __name__ == "__main__" and sys.argv[1:2] == ["--nas-query"]:
    sys.exit(core.nas_main(*sys.argv[2:]))

from contextlib import ExitStack
import apk_cache
import android_repeat
import emulators
import emulator_adb

from PySide6.QtCore import QEvent, QPoint, QObject, QRunnable, QSettings, QSize, QThreadPool, QTimer, Qt, Signal
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QLabel, QListView,
    QInputDialog, QLineEdit, QPlainTextEdit, QProgressBar, QPushButton, QSizePolicy, QTabWidget,
    QVBoxLayout, QWidget,
)

TOOLS_BY_FORMAT = {".apk": (core.ADB,), ".apks": (core.ADB, core.JAVA, core.BUNDLE), ".hap": (core.HDC,)}


def missing_tools():
    return {path for path in (core.ADB, core.HDC, core.JAVA, core.BUNDLE) if not path.is_file()}


class TaskStopped(Exception):
    pass


def check_stop(stop):
    if stop is not None and stop.is_set():
        raise TaskStopped()


def command(args, timeout=12000, report=None, *, stop=None, on_started=None):
    check_stop(stop)
    environment = os.environ.copy()
    for name in ("ADB_SERVER_SOCKET", "ADB_SERVER_PORT", "ANDROID_ADB_SERVER_PORT", "ANDROID_SERIAL"):
        environment.pop(name, None)
    args = emulator_adb.route(args, environment)
    try:
        process = subprocess.Popen([str(arg) for arg in args], env=environment,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as exc:
        raise RuntimeError(f"{Path(args[0]).name} 启动失败：{exc}") from exc
    with process:
        try:
            if on_started:
                on_started()
            # A blocking Qt wait in the worker also stalls Python slots in the GUI.
            os.set_blocking(process.stdout.fileno(), False)
            output = bytearray()
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace") if report else None
            started = time.monotonic()
            while True:
                exited = process.poll() is not None
                if not exited:
                    check_stop(stop)
                    if timeout and (time.monotonic() - started) * 1000 > timeout:
                        raise RuntimeError(f"{Path(args[0]).name} 响应超时")
                chunk = process.stdout.read(65536)
                if chunk:
                    output.extend(chunk)
                    if decoder and (message := decoder.decode(chunk)):
                        report(message)
                elif exited:
                    if decoder and (message := decoder.decode(b"", final=True)):
                        report(message)
                    return process.returncode, output.decode("utf-8", errors="replace")
                else:
                    try:
                        process.wait(timeout=0.025)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            if process.poll() is None:
                process.kill()


class SharedAdbError(RuntimeError):
    pass


def check_adb_server(stop=None):
    try:
        version = int(emulator_adb.host_query(5037, "host:version"), 16)
    except ConnectionRefusedError:
        return False
    except (ValueError, OSError) as exc:
        raise SharedAdbError("5037 端口的 ADB 服务不可用") from exc
    _, info = command([core.ADB, "version"], stop=stop)
    client = re.search(r"Android Debug Bridge version 1\.0\.(\d+)", info)
    if not client or version != int(client[1]):
        raise SharedAdbError(f"共享 ADB 协议冲突（5037，服务协议 {version}）；本机模拟器可通过「连接模拟器」连接")
    return True


def nas_query(*args):
    entry = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, __file__]
    with TemporaryDirectory(prefix="qa-nas-") as work:
        output = Path(work) / "result.json"
        code, _ = command([*entry, "--nas-query", output, *args], 15000)
        if code or not output.is_file():
            raise RuntimeError(f"NAS 查询子进程没有结果（退出码 {code}）")
        result = json.loads(output.read_text(encoding="utf-8"))
    if "error" in result:
        raise RuntimeError(result["error"])
    return result["items"]


def probe(platform, known_models=None, *, stop=None):
    check_stop(stop)
    args = [core.ADB, "devices", "-l"] if platform == "Android" else [
        core.HDC, "-s", core.HDC_PORT, "list", "targets"]
    if not args[0].is_file():
        raise RuntimeError(f"缺少 {args[0].name}")
    if platform == "Android":
        owned, port = emulator_adb.server.inventory()
        try:
            private = core.parse_devices(platform, emulator_adb.host_query(port, "host:devices-l")) if port else []
        except (OSError, ValueError):
            private = []
        try:
            if check_adb_server(stop):
                public = emulator_adb.host_query(5037, "host:devices-l")
            else:
                code, public = command(args, stop=stop)
                if code:
                    raise SharedAdbError(public.strip() or "共享 ADB 未能启动")
        except (SharedAdbError, OSError, ValueError):
            if not owned:
                raise
            public = ""
        return ([row for row in core.parse_devices(platform, public) if emulators.canonical_serial(row[0]) not in owned]
                + [row for row in private if row[0] in owned])
    code, output = command(args, stop=stop)
    if code or any(flag in output.lower() for flag in ("[fail]", "cannot bind", "cannot connect", "version mismatch")):
        raise RuntimeError(output.strip() or f"设备探测退出码 {code}")
    devices = core.parse_devices(platform, output)
    if platform == "鸿蒙" and known_models is not None:
        resolved = []
        for target, label, status in devices:
            model = known_models.get(target)
            if not model:
                try:
                    code, model = command([core.HDC, "-s", core.HDC_PORT, "-t", target,
                                           "shell", "param", "get", "const.product.model"], 2500)
                    model = model.strip() if not code else ""
                    if not re.fullmatch(r"[\w .+()/\-]{1,60}", model):
                        model = ""
                except RuntimeError:
                    model = ""
            resolved.append((target, model or label, status))
        return resolved
    return devices


def discover_android(saved="", requested=""):
    conflict = None
    try:
        devices = probe("Android")
    except (SharedAdbError, OSError, ValueError) as exc:
        devices, conflict = [], exc
    owned, _ = emulator_adb.server.inventory()
    if requested:
        address = emulators.endpoint(requested)
        if address in owned and emulators.target_for(address, devices):
            return devices
        _, output = command([core.ADB, "connect", address], 5000)
        # A successful handshake can precede the transport reaching 'device'.
        for attempt in range(6):
            devices = probe("Android")
            if emulators.target_for(address, devices):
                return devices
            state = next((s for serial, _, s in devices if serial == address), "")
            if state == "unauthorized":
                raise RuntimeError("模拟器待授权，请在模拟器中允许 ADB 调试，再点连接")
            if not state and "connected to " not in output.lower():
                break
            if attempt < 5:
                time.sleep(0.2)
        raise RuntimeError(f"{address} 未就绪，请确认实例已启动、已开启本地 ADB 调试，端口与实例设置一致。{output.strip()}")

    attempted = False
    addresses = set(emulators.configured_endpoints(saved, emulators.mumu_roots()))
    addresses.update(emulators.canonical_serial(serial) for serial, _, state in devices
                     if emulators.is_local_serial(serial) and state == "device")
    for address in sorted(addresses):
        listed = emulators.target_for(address, devices)
        if (listed and (address in owned or listed.startswith("emulator-"))) or any(
                row[0] == address and row[2] == "unauthorized" for row in devices):
            continue
        if emulators.listening(address):
            try:
                command([core.ADB, "connect", address], 3500)
                attempted = True
            except RuntimeError:
                continue
    if conflict and not attempted:
        raise conflict
    return probe("Android") if attempted else devices


def read_installed_version(args, platform, expected, stop, report):
    if platform != "Android":
        return command(args, 20000, stop=stop)
    result = (1, "")
    for attempt, delay in enumerate((0, 0.3, 0.8, 1.5), 1):
        if stop.wait(delay):
            raise TaskStopped()
        try:
            result = command(args, 4000, stop=stop)
        except RuntimeError as exc:
            result = (1, str(exc))
        code, output = result
        if not code and core.verified(platform, output, expected):
            return result
        observed = re.search(r"\bversionCode=(\d+)", output)
        reason = (f"读到版本码 {observed[1]}，预期 {expected}" if observed else
                  (output.strip().splitlines() or ["尚未读到应用版本"])[0][:180])
        report(f"第 {attempt} 次回读未核对 · {reason}")
        if "unauthorized" in output.lower():
            break
        target = args[2]
        if (attempt < 4 and emulators.is_local_serial(target) and
                re.search(r"device.*(?:not found|offline)", output, re.I)):
            try:
                command([core.ADB, "connect", target], 2500, stop=stop)
            except RuntimeError as exc:
                report(f"模拟器重连失败 · {exc}")
    return result



def diagnose_connections(nas_root, report):
    report("连接诊断 · 开始")
    for label, args in (("ADB", [core.ADB, "version"]), ("HDC", [core.HDC, "-v"]),
                        ("Java / bundletool", [core.JAVA, "-jar", core.BUNDLE, "version"])):
        try:
            code, _ = command(args, 12000)
            if code:
                raise RuntimeError(f"退出码 {code}")
            report(f"随包 {label} · 可启动")
        except (RuntimeError, OSError) as exc:
            report(f"随包 {label} · {exc}。请重新完整解压 ZIP，保留 tools 目录")

    for platform in ("Android", "鸿蒙"):
        try:
            devices = probe(platform)
            if not devices:
                report(f"{platform} · 未发现调试设备。请解锁手机，开启 USB 调试，并确认使用数据线")
                if platform == "Android":
                    report("安卓模拟器 · 启动实例并开启本地 ADB 调试，点「刷新设备」或「连接模拟器」输入端口")
            for target, label, status in devices:
                advice = {"device": "已连接，可通信", "unauthorized": "待授权，请在手机确认 USB 调试",
                          "offline": "离线，请重新连接数据线并刷新设备"}
                if platform == "Android" and emulators.target_label(target, label).startswith("模拟器 · "):
                    state = {"offline": "离线，请检查实例和调试端口", "unauthorized": "待授权，请在模拟器中允许调试"}
                    report(f"安卓模拟器 · {target} · {state.get(status, advice.get(status, status))}")
                else:
                    report(f"{platform} · {advice.get(status, status)}")
        except (RuntimeError, OSError, ValueError) as exc:
            report(f"{platform} · {exc}。请检查调试工具是否占用端口，再点刷新设备")

    ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    query = (
        "$ErrorActionPreference='Stop';"
        "$usb=@(Get-CimInstance Win32_PnPEntity -Filter \"Present=True\" | "
        "Where-Object {$_.PNPDeviceID -like 'USB\\*'});"
        "$dbg=@($usb|Where-Object {$_.Name -match 'ADB|Android Debug|Harmony.*Debug|HDB|HDC' "
        "-or $_.CompatibleID -match 'Class_FF&SubClass_42&Prot_01'});"
        "@{debug=$dbg.Count;bad=@($dbg|Where-Object ConfigManagerErrorCode -ne 0).Count;"
        "usbBad=@($usb|Where-Object ConfigManagerErrorCode -ne 0).Count}|ConvertTo-Json -Compress"
    )
    try:
        code, result = command([ps, "-NoProfile", "-NonInteractive", "-Command", query], 12000)
        if code:
            raise ValueError("PnP query failed")
        counts = json.loads(result)
        if counts["bad"]:
            report("Windows USB · 调试接口报告设备错误。请在设备管理器查看错误码并检查手机厂商驱动")
        elif counts["debug"]:
            report(f"Windows USB · 识别到 {counts['debug']} 个正常的调试接口")
        else:
            report("Windows USB · 未识别到带调试标识的接口。请结合上方工具结果，检查数据线、调试开关和驱动")
        if counts["usbBad"] > counts["bad"]:
            report("Windows USB · 另有 USB 设备报告错误，需在设备管理器确认是否属于手机")
    except (OSError, RuntimeError, ValueError, KeyError):
        report("Windows USB · 未能读取设备管理器状态，可手动查看手机调试接口")
    try:
        channels = nas_query("--root", str(nas_root))
        report(f"NAS · 可访问，找到 {len(channels)} 个渠道" if channels else "NAS · 可访问，未找到符合目录规则的渠道")
    except (RuntimeError, OSError, ValueError) as exc:
        report(f"NAS · {exc}。请在资源管理器打开已配置的共享地址，确认网络和读取权限")


class InstallTask:
    def __init__(self, platform, target):
        self.platform = platform
        self.target = target
        self.stop = Event()
        self.submitted = False
        self.acknowledged = False
        self.readback = None
        self.repeat_hint = None

    def expect(self, metadata):
        if metadata:
            package, version, _ = metadata
            args = ([core.HDC, "-s", core.HDC_PORT, "-t", self.target, "shell", "bm", "dump", "-n", package]
                    if self.platform == "鸿蒙" else
                    [core.ADB, "-s", self.target, "shell", "dumpsys", "package", package])
            self.readback = args, self.platform, version

    def send(self, args, report):
        def started():
            self.submitted = True

        return command(args, timeout=0, report=report, stop=self.stop, on_started=started)

    def install_android(self, source, files, report):
        adb = [core.ADB, "-s", self.target]
        if self.readback:
            package = self.readback[0][-1]
            self.repeat_hint = android_repeat.hint(source, self.target, package)
            if android_repeat.recorded(self.repeat_hint):
                def shell(script, timeout):
                    return command([*adb, "shell", script], timeout, stop=self.stop)

                def control(script):
                    return command([*adb, "shell", script], 10000)

                session = android_repeat.prepare_session(package, files, shell, control,
                                                         lambda: check_stop(self.stop), report)
                if session is not None:
                    try:
                        return self.send([*adb, "shell", "pm install-commit " + session], report)
                    finally:
                        if not self.submitted:
                            android_repeat.abandon(session, control, report)
        operation = "install" if len(files) == 1 else "install-multiple"
        return self.send([*adb, operation, "-r", *files], report)


def apks_install(path, task, report):
    target = task.target
    check_stop(task.stop)
    report("@准备 APKS")
    started = time.monotonic()
    with TemporaryDirectory(prefix="qa-apks-") as work, ExitStack() as leases:
        root = Path(work)
        with ZipFile(path) as archive:
            if not archive.getinfo("toc.pb").file_size:
                raise ValueError("APKS 目录索引无效")
            apk_names = [name for name in archive.namelist() if name.endswith(".apk")]
            if apk_names == ["universal.apk"]:
                item = archive.getinfo("universal.apk")
                apk = leases.enter_context(apk_cache.universal(
                    path, archive, item, root, lambda: check_stop(task.stop), report))
                files = [apk]
                base = apk
            else:
                named = extract_for_device(path, archive, target, root, leases, report, task.stop)
                files = [file for _, file in named]
                base = next((file for name, file in named if re.fullmatch(r"base(?:-master(?:_\d+)?)?\.apk", name)), None)
        check_stop(task.stop)
        if not files:
            raise RuntimeError("APKS 没有适用于目标设备的 APK")
        if len(files) == 1:
            base = files[0]
        expected = core.metadata(base) if base else None
        task.expect(expected)
        report(f"APKS 准备耗时 {time.monotonic() - started:.1f} 秒 · {len(files)} 个 APK")
        if not any(d[0] == target and d[2] == "device" for d in probe("Android", stop=task.stop)):
            raise RuntimeError("选中的 Android 设备已断开或未授权")
        report("@安装到手机")
        started = time.monotonic()
        code, output = task.install_android(path, files, report)
        report(f"安装命令耗时 {time.monotonic() - started:.1f} 秒（校验、传输与手机处理合计）")
        return code, output, expected


def require_space(folder, size):
    if shutil.disk_usage(folder).free < size:
        raise RuntimeError("电脑临时目录空间不足，无法准备 APKS")


def extract_for_device(path, archive, target, root, leases, report, stop):
    spec = root / "device.json"
    output = root / "selected"
    output.mkdir()
    prefix = [core.JAVA, "-jar", core.BUNDLE]
    def run_step(*step):
        args = [*prefix, *step]
        started = time.monotonic()
        code, details = command(args, timeout=300000, report=report, stop=stop)
        if code:
            raise RuntimeError(details.strip() or f"{args[3]} 退出码 {code}")
        report(f"{args[3]} 耗时 {time.monotonic()-started:.2f} 秒")

    run_step("get-device-spec", f"--output={spec}", f"--adb={core.ADB}", f"--device-id={target}")
    index = apk_cache.selection_index(path, archive, json.loads(spec.read_text(encoding="utf-8-sig")), core.BUNDLE)
    members = apk_cache.read_selection(index, archive)
    prepared = {}
    if members:
        report("复用分包选择 · 已核对当前设备规格")
    else:
        entries = [i for i in archive.infolist() if i.filename.endswith(".apk")]
        require_space(root, sum(i.file_size for i in entries))
        run_step("extract-apks", f"--apks={path}", f"--device-spec={spec}", f"--output-dir={output}")
        files = sorted(output.rglob("*.apk"))
        for file in files:
            matches = [i for i in entries if Path(i.filename).name == file.name and i.file_size == file.stat().st_size]
            if len(matches) != 1 or matches[0].filename in prepared:
                report("分包映射不唯一，使用本次设备提取结果")
                return [(f.name, f) for f in files]
            members.append(matches[0])
            prepared[matches[0].filename] = file
    selected = []
    for item in members:
        apk = leases.enter_context(apk_cache.universal(path, archive, item, root, lambda: check_stop(stop),
                                                       report, prepared=prepared.get(item.filename)))
        selected.append((Path(item.filename).name, apk))
    if prepared:
        apk_cache.save_selection(index, members)
    return selected

class Signals(QObject):
    done = Signal(object)
    fail = Signal(str)
    progress = Signal(str)


class Job(QRunnable):
    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.signals = Signals()

    def run(self):
        try:
            self.signals.done.emit(self.fn(self.signals.progress.emit))
        except Exception as exc:
            self.signals.fail.emit(str(exc) or type(exc).__name__)


class InlineCombo(QComboBox):
    """Show a reusable list within the current window."""
    def __init__(self, window, label):
        super().__init__(window)
        self.setAccessibleName(label)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.panel = QFrame(window)
        self.panel.setObjectName("packagePopup")
        self.panel.hide()
        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(1, 1, 1, 1)
        self.package_list = QListView(self.panel)
        self.package_list.setObjectName("packagePopupList")
        self.package_list.setAccessibleName(label + "列表")
        self.package_list.setModel(self.model())
        self.package_list.setUniformItemSizes(True)
        self.package_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.package_list.verticalScrollBar().setSingleStep(24)
        self.package_list.clicked.connect(self.choose)
        self.package_list.activated.connect(self.choose)
        layout.addWidget(self.package_list)
        self.model().rowsRemoved.connect(self.hidePopup)
        self.model().modelReset.connect(self.hidePopup)

    def showPopup(self):
        if not self.count() or not self.isVisible() or self.panel.isVisible():
            return
        window = self.window()
        if window.open_combo is not None:
            window.open_combo.hidePopup()
        window.open_combo = self
        point = self.mapTo(self.window(), QPoint(0, self.height()))
        top = point.y()
        row_height = max(28, self.package_list.sizeHintForRow(0))
        height = min(10, self.count()) * row_height + 4
        below = self.window().height() - top - 8
        above = top - self.height() - 8
        if height > below and above > below:
            height = min(height, above)
            top -= self.height() + height
        else:
            height = min(height, below)
        self.panel.setGeometry(point.x(), top, self.width(), height)
        self.panel.show()
        self.panel.raise_()
        selected = self.model().index(max(0, self.currentIndex()), 0)
        self.package_list.setCurrentIndex(selected)
        self.package_list.scrollTo(selected)
        self.package_list.setFocus(Qt.FocusReason.PopupFocusReason)
        QApplication.instance().installEventFilter(self)

    def hidePopup(self):
        if self.panel.isHidden():
            return
        QApplication.instance().removeEventFilter(self)
        self.panel.hide()
        if self.window().open_combo is self:
            self.window().open_combo = None

    def choose(self, index):
        if index.isValid() and not self.panel.isHidden():
            self.hidePopup()
            self.setCurrentIndex(index.row())
            if self.isEditable():
                self.setEditText(self.itemText(index.row()))
            self.activated.emit(index.row())
            self.textActivated.emit(self.currentText())
            self.setFocus(Qt.FocusReason.PopupFocusReason)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.panel.isHidden():
                self.showPopup()
            else:
                self.hidePopup()
                self.setFocus()
            event.accept()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_F4 or (not self.isEditable() and
                event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter)) or (
                event.key() == Qt.Key.Key_Down and event.modifiers() & Qt.KeyboardModifier.AltModifier):
            self.showPopup()
            event.accept()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event):
        self.hidePopup()
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        if self.panel.isHidden():
            return False
        kind = event.type()
        if kind == QEvent.Type.MouseButtonPress and isinstance(watched, QWidget):
            if watched is not self and watched is not self.panel and not self.panel.isAncestorOf(watched):
                self.hidePopup()
        elif kind == QEvent.Type.KeyPress and watched is self.package_list:
            key = event.key()
            if key in (Qt.Key.Key_Escape, Qt.Key.Key_F4) or (
                    key == Qt.Key.Key_Up and event.modifiers() & Qt.KeyboardModifier.AltModifier):
                self.hidePopup()
                self.setFocus(Qt.FocusReason.PopupFocusReason)
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.choose(self.package_list.currentIndex())
                return True
            if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                self.hidePopup()
                self.setFocus()
                self.focusNextPrevChild(key == Qt.Key.Key_Tab and not
                                        event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
                return True
        elif watched is self.window() and kind in (QEvent.Type.WindowDeactivate, QEvent.Type.Resize):
            self.hidePopup()
        return False


class SourceTabs(QTabWidget):
    def sizeHint(self):
        hint = super().sizeHint()
        page = self.currentWidget()
        if page:
            return QSize(hint.width(), page.sizeHint().height() + self.tabBar().sizeHint().height() + 6)
        return hint

    def minimumSizeHint(self):
        return self.sizeHint()


class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("QA 安装包助手")
        self.open_combo = None
        self.resize(900, 770)
        self.setMinimumSize(660, 710)
        self.setObjectName("workspace")
        self.wallpaper = QPixmap(str(core.ROOT / "wallpaper.png"))
        self.wallpaper_cache = QPixmap()
        self.wallpaper_cache_key = None
        self.settings = QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                                  "QA Tools", "Package Installer")
        try:
            self.nas_root = core.nas_path(self.settings.value("nas/root", str(core.NAS), str))
        except ValueError:
            self.nas_root = core.NAS
        self.channel_request = 0
        self.version_request = 0
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(8)
        self.active = set()
        self.devices = {"Android": [], "鸿蒙": []}
        self.missing_tools = missing_tools()
        self.probe_status = {"Android": "等待探测", "鸿蒙": "等待探测"}
        self.scanning = set()
        self.saved_emulator = self.settings.value("android/emulator", "", str)
        self.emulator_request = ""
        self.next_emulator_scan = 0
        self.local = None
        self.generation = 0
        self.busy = False
        self.stop_event = None
        self.started = 0
        self.verified_install = None
        self.readback_install = None
        self.last_elapsed = None
        self.setAcceptDrops(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(11)
        masthead = QFrame()
        masthead.setObjectName("masthead")
        header = QHBoxLayout(masthead)
        header.setContentsMargins(18, 11, 18, 11)
        title = QLabel("QA 安装包助手")
        title.setObjectName("appTitle")
        header.addWidget(title)
        header.addStretch(1)
        formats = QLabel("APK  /  APKS  /  HAP")
        formats.setObjectName("formats")
        header.addWidget(formats)
        layout.addWidget(masthead)
        self.tabs = SourceTabs()
        self.tabs.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.tabs.currentChanged.connect(self.layout_source_page)
        layout.addWidget(self.tabs)

        nas = QWidget()
        form = QFormLayout(nas)
        self.configure_form(form)
        form.setSpacing(9)
        self.nas_address = QLineEdit(str(self.nas_root))
        self.nas_address.setAccessibleName("NAS 地址")
        self.nas_address.setPlaceholderText(str(core.NAS))
        self.nas_address.setObjectName("nasAddress")
        self.apply_nas = QPushButton("应用地址")
        self.apply_nas.clicked.connect(self.apply_nas_address)
        self.nas_address.returnPressed.connect(self.apply_nas_address)
        form.addRow("NAS 地址", self.row(self.nas_address, self.apply_nas))
        self.channel = InlineCombo(self, "渠道")
        self.channel.setEditable(False)
        self.load_channels = QPushButton("刷新渠道")
        self.load_channels.clicked.connect(self.read_channels)
        form.addRow("渠道", self.row(self.channel, self.load_channels))
        self.version_selector = InlineCombo(self, "版本号")
        self.version_selector.setEditable(True)
        self.version_selector.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.version = self.version_selector.lineEdit()
        self.version.setPlaceholderText("选择或输入版本号")
        self.fetch = QPushButton("获取列表")
        self.fetch.clicked.connect(self.read_packages)
        self.version.returnPressed.connect(self.read_packages)
        form.addRow("版本号", self.row(self.version_selector, self.fetch))
        self.packages = InlineCombo(self, "安装包")
        form.addRow("安装包", self.packages)
        self.nas_status = QLabel("等待加载渠道")
        self.nas_status.setWordWrap(True)
        self.nas_status.setObjectName("hint")
        form.addRow("", self.nas_status)
        self.tabs.addTab(nas, "NAS 安装")
        form.itemAt(0, QFormLayout.ItemRole.LabelRole).widget().setMinimumWidth(74)

        local = QWidget()
        local_layout = QVBoxLayout(local)
        local_layout.setContentsMargins(16, 14, 16, 14)
        self.file_label = QLabel("拖入一个 APK、APKS 或 HAP 文件")
        self.file_label.setWordWrap(True)
        self.file_label.setMinimumHeight(84)
        self.file_label.setObjectName("dropZone")
        picker = QPushButton("选择文件")
        picker.clicked.connect(self.choose_file)
        local_layout.addLayout(self.row(self.file_label, picker))
        self.tabs.addTab(local, "本地安装")

        device_panel = QFrame()
        device_panel.setObjectName("devicePanel")
        shared = QFormLayout(device_panel)
        self.configure_form(shared)
        shared.setSpacing(6)
        self.target = InlineCombo(self, "移动设备")
        self.refresh_device_button = QPushButton("刷新设备")
        self.refresh_device_button.clicked.connect(self.refresh_manually)
        device_row = self.row(self.target, self.refresh_device_button)
        self.connection_status = QLabel("已连接")
        self.connection_status.setObjectName("connected")
        self.connection_status.hide()
        device_row.insertWidget(1, self.connection_status)
        self.diagnose = QPushButton("连接诊断")
        self.diagnose.clicked.connect(self.start_diagnosis)
        device_row.addWidget(self.diagnose)
        self.emulator_button = QPushButton("连接模拟器")
        self.emulator_button.clicked.connect(self.ask_emulator)
        device_row.addWidget(self.emulator_button)
        shared.addRow("移动设备", device_row)
        self.device_status = QLabel()
        self.device_status.setWordWrap(True)
        self.device_status.setObjectName("hint")
        shared.addRow("", self.device_status)
        self.kind = QLabel("请先选择安装包")
        self.kind.setObjectName("installKind")
        shared.addRow("安装方式", self.kind)
        shared.itemAt(0, QFormLayout.ItemRole.LabelRole).widget().setMinimumWidth(74)
        layout.addWidget(device_panel)

        footer = QFrame()
        footer.setObjectName("actionPanel")
        footer_layout = QVBoxLayout(footer)
        footer_layout.setContentsMargins(15, 10, 15, 10)
        footer_layout.setSpacing(6)
        self.status = QLabel("等待安装")
        self.status.setObjectName("installStatus")
        self.status.setWordWrap(True)
        self.bar = QProgressBar()
        self.bar.setRange(0, 3)
        self.bar.setTextVisible(False)
        self.bar.hide()
        footer_layout.addWidget(self.bar)
        self.steps = QLabel()
        self.update_steps()
        log_header = QLabel("任务日志")
        log_header.setObjectName("logTitle")
        copy = QPushButton("复制日志")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(self.log.toPlainText()))
        layout.addLayout(self.row(log_header, copy))
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        layout.addWidget(self.log, 1)
        self.install = QPushButton("安装")
        self.install.setObjectName("primary")
        self.install.setMinimumWidth(126)
        self.install.clicked.connect(self.primary_action)
        self.reinstall = QPushButton("重新安装")
        self.reinstall.clicked.connect(self.begin)
        self.reinstall.hide()
        self.recheck = QPushButton("重新回读")
        self.recheck.clicked.connect(self.recheck_version)
        self.recheck.hide()
        self.saved_readback = None
        buttons = QHBoxLayout()
        state = QVBoxLayout()
        state.setSpacing(2)
        state.addWidget(self.status)
        state.addWidget(self.steps)
        buttons.addLayout(state, 1)
        buttons.addWidget(self.recheck)
        buttons.addWidget(self.reinstall)
        buttons.addWidget(self.install)
        footer_layout.addLayout(buttons)
        layout.addWidget(footer)

        self.nas_address.textChanged.connect(self.address_edited)
        self.channel.currentIndexChanged.connect(self.read_versions)
        self.version.textChanged.connect(self.invalidate)
        self.packages.currentIndexChanged.connect(self.update_target)
        self.tabs.currentChanged.connect(self.update_target)
        self.target.currentIndexChanged.connect(self.update_button)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(250)
        self.discovery = QTimer(self)
        self.discovery.timeout.connect(self.refresh)
        self.discovery.start(4000)
        self.update_target()
        QTimer.singleShot(0, self.read_channels)
        QTimer.singleShot(0, self.refresh)

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.wallpaper.isNull():
            ratio = self.devicePixelRatioF()
            key = self.size(), ratio
            if self.wallpaper_cache_key != key:
                self.wallpaper_cache = self.wallpaper.scaled(
                    self.size() * ratio,
                    Qt.AspectRatioMode.IgnoreAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                self.wallpaper_cache.setDevicePixelRatio(ratio)
                self.wallpaper_cache_key = key
            with QPainter(self) as painter:
                painter.drawPixmap(0, 0, self.wallpaper_cache)

    def layout_source_page(self):
        if self.tabs.currentIndex() == 1:
            self.tabs.setFixedHeight(self.tabs.sizeHint().height())
        else:
            self.tabs.setMinimumHeight(0)
            self.tabs.setMaximumHeight(16777215)
            self.tabs.updateGeometry()

    @staticmethod
    def configure_form(form):
        form.setContentsMargins(16, 13, 16, 13)
        form.setHorizontalSpacing(14)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

    @staticmethod
    def row(main, button):
        row = QHBoxLayout()
        row.addWidget(main, 1)
        button.setMinimumWidth(88)
        row.addWidget(button)
        return row

    def run(self, fn, done, fail, progress=None):
        job = Job(fn)
        self.active.add(job)

        def finished(callback, value):
            self.active.discard(job)
            callback(value)

        job.signals.done.connect(lambda value: finished(done, value), Qt.ConnectionType.QueuedConnection)
        job.signals.fail.connect(lambda message: finished(fail, message), Qt.ConnectionType.QueuedConnection)
        if progress:
            job.signals.progress.connect(progress, Qt.ConnectionType.QueuedConnection)
        self.pool.start(job)

    def add_log(self, message):
        self.log.appendPlainText(time.strftime("%H:%M:%S") + "  " + message.strip())

    def address_edited(self):
        self.channel_request += 1
        self.channel.clear()
        self.read_versions()
        self.fetch.setEnabled(False)
        self.load_channels.setEnabled(False)
        self.nas_status.setText("点击「应用地址」加载该共享的渠道")

    def apply_nas_address(self):
        try:
            root = core.nas_path(self.nas_address.text())
        except ValueError as exc:
            self.nas_status.setText(str(exc))
            return
        self.nas_address.blockSignals(True)
        self.nas_address.setText(str(root))
        self.nas_address.blockSignals(False)
        self.nas_root = root
        self.settings.setValue("nas/root", str(root))
        self.settings.sync()
        if self.settings.status() != QSettings.Status.NoError:
            self.add_log("NAS 地址已应用，当前 Windows 用户的设置保存失败")
        self.read_channels()

    def read_channels(self):
        self.channel_request += 1
        request = self.channel_request
        if self.nas_root == core.NAS:
            self.load_channels.setEnabled(False)
            self.fetch.setEnabled(False)
            self.nas_status.setText("请填写实际 NAS 共享路径并点击「应用地址」")
            return
        root = str(self.nas_root)
        self.load_channels.setEnabled(False)
        self.fetch.setEnabled(False)
        self.nas_status.setText("正在读取 NAS 渠道…")

        def finish(items):
            if request != self.channel_request:
                return
            self.load_channels.setEnabled(True)
            current = self.channel.currentText()
            self.channel.blockSignals(True)
            self.channel.clear()
            self.channel.addItems(items)
            if current in items:
                self.channel.setCurrentText(current)
            self.channel.blockSignals(False)
            self.read_versions(preserve=current == self.channel.currentText())
            if not items:
                self.nas_status.setText("共享目录没有可用渠道")

        def fail(message):
            if request != self.channel_request:
                return
            self.load_channels.setEnabled(True)
            self.nas_status.setText(message)
            self.add_log(message)

        self.run(lambda _: nas_query("--root", root), finish, fail)

    def set_version_choices(self, items, text=""):
        self.version_selector.blockSignals(True)
        self.version.blockSignals(True)
        self.version_selector.clear()
        self.version_selector.addItems(items)
        self.version_selector.setCurrentIndex(self.version_selector.findText(text) if text else -1)
        self.version.setText(text)
        self.version.blockSignals(False)
        self.version_selector.blockSignals(False)

    def read_versions(self, _index=None, *, preserve=False):
        self.version_request += 1
        request = self.version_request
        channel, root = self.channel.currentText(), str(self.nas_root)
        text = self.version.text() if preserve else ""
        self.set_version_choices([], text)
        self.invalidate()
        if not channel:
            self.nas_status.setText("请选择渠道")
            return
        generation = self.generation
        self.nas_status.setText("正在读取已有版本…")

        def finish(items):
            if request != self.version_request:
                return
            self.set_version_choices(items, self.version.text())
            if generation == self.generation:
                self.nas_status.setText(f"找到 {len(items)} 个版本，可选择或手动输入"
                                        if items else "未找到版本目录，可手动输入版本号")

        def fail(message):
            if request == self.version_request and generation == self.generation:
                self.nas_status.setText(f"版本列表读取失败，可手动输入。{message}")

        self.run(lambda _: nas_query("--root", root, "--versions", channel), finish, fail)

    def invalidate(self):
        self.generation += 1
        if self.packages.count():
            self.packages.clear()
        self.fetch.setEnabled(bool(self.channel.currentText() and self.version.text().strip()))
        self.nas_status.setText("点击获取列表" if self.fetch.isEnabled() else "请选择或输入版本号")

    def read_packages(self):
        channel, version = self.channel.currentText(), self.version.text().strip()
        if not channel or not version:
            self.nas_status.setText("请选择渠道并输入版本号")
            return
        self.invalidate()
        generation = self.generation
        root = str(self.nas_root)
        self.fetch.setEnabled(False)
        self.nas_status.setText("正在获取安装包列表…")

        def finish(items):
            if generation != self.generation:
                return
            names = Counter(Path(path).name.casefold() for path, _ in items)
            for path, size in items:
                file = Path(path)
                label = file.name if names[file.name.casefold()] == 1 else str(file.relative_to(Path(root) / channel / version))
                self.packages.addItem(f"{label}  ·  {size / 1e9:.2f} GB", str(file))
            self.fetch.setEnabled(True)
            self.nas_status.setText(f"找到 {len(items)} 个安装包" if items else "版本目录下没有可用安装包")

        def fail(message):
            if generation == self.generation:
                self.fetch.setEnabled(True)
                self.nas_status.setText(message)

        self.run(lambda _: nas_query("--root", root, channel, version), finish, fail)

    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择安装包", "", "安装包 (*.apk *.apks *.hap)")
        if path:
            self.set_file(path)

    def set_file(self, path):
        file = Path(path)
        if file.suffix.lower() not in core.FORMATS:
            self.add_log("请选择 APK、APKS 或 HAP")
            return
        self.local = file
        self.file_label.setText(file.name)

        def describe(_):
            expected = core.metadata(file) if not str(file).startswith(chr(92) * 2) else None
            return file.stat().st_size, expected

        def show_info(details):
            if self.local == file:
                size, expected = details
                version = f" · 版本 {expected[2] or expected[1]}" if expected else ""
                self.file_label.setText(f"{file.name}\n{size / 1e9:.2f} GB{version}")

        self.run(describe, show_info, self.add_log)
        if self.tabs.currentIndex() == 1:
            self.update_target()
        else:
            self.tabs.setCurrentIndex(1)

    def dragEnterEvent(self, event):
        if not self.busy and event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile():
            self.set_file(urls[0].toLocalFile())
            event.acceptProposedAction()
        else:
            self.add_log("每次请选择一个本地安装包")

    def selected(self):
        if self.tabs.currentIndex():
            return self.local
        value = self.packages.currentData()
        return Path(value) if value else None

    def platform(self):
        path = self.selected()
        return ("鸿蒙" if path.suffix.lower() == ".hap" else "Android") if path else None

    def start_diagnosis(self):
        root = self.nas_root
        self.diagnose.setEnabled(False)
        self.diagnose.setText("诊断中…")

        def finish(message):
            self.add_log(message)
            self.diagnose.setText("连接诊断")
            self.diagnose.setEnabled(True)

        self.run(lambda emit: diagnose_connections(root, emit), lambda _: finish("连接诊断 · 完成"),
                 lambda err: finish(f"连接诊断 · {err}"), self.add_log)

    def refresh_manually(self):
        def finish(missing):
            if missing != self.missing_tools:
                self.missing_tools = missing
                self.update_button()

        self.run(lambda _: missing_tools(), finish, self.add_log)
        self.next_emulator_scan = 0
        self.refresh()

    def ask_emulator(self):
        if self.busy or self.emulator_request:
            return
        value, ok = QInputDialog.getText(self, "连接安卓模拟器", "本机模拟器的 ADB 调试端口（例如 16384）",
                                         text=self.saved_emulator)
        if not ok:
            return
        try:
            self.emulator_request = emulators.endpoint(value)
        except ValueError as exc:
            self.add_log(str(exc))
            return
        self.add_log(f"正在连接模拟器 · {self.emulator_request}")
        self.update_button()
        self.refresh()

    def refresh(self):
        if self.busy:
            return
        for platform in self.devices:
            if platform in self.scanning:
                continue
            self.scanning.add(platform)
            request = self.emulator_request if platform == "Android" else ""

            def finish(items, platform=platform, request=request):
                self.scanning.discard(platform)
                if platform == "Android" and not request and self.emulator_request:
                    self.refresh()
                    return
                if request:
                    self.emulator_request = ""
                    self.saved_emulator = request
                    self.settings.setValue("android/emulator", request)
                states = {"device": "已连接", "offline": "离线", "unauthorized": "手机待授权"}
                status = "、".join(sorted({states[item[2]] for item in items})) or "未发现设备"
                self.apply_device_probe(platform, items, status)
                if request:
                    if self.platform() != "鸿蒙":
                        self.target.setCurrentIndex(self.target.findData(emulators.target_for(request, items)))
                    self.add_log(f"模拟器已连接 · {request}")
                    self.update_button()

            def fail(message, platform=platform, request=request):
                self.scanning.discard(platform)
                if request:
                    self.emulator_request = ""
                    self.add_log(f"模拟器连接失败 · {message}")
                    self.update_button()
                    return
                if platform == "Android" and self.emulator_request:
                    self.refresh()
                    return
                self.apply_device_probe(platform, [], message)

            models = {target: label for target, label, _ in self.devices[platform] if label != target}
            if platform == "Android" and (request or time.monotonic() >= self.next_emulator_scan):
                self.next_emulator_scan = time.monotonic() + 20
                self.run(lambda _, saved=self.saved_emulator, request=request: discover_android(saved, request), finish, fail)
            else:
                self.run(lambda _, platform=platform, models=models: probe(platform, models), finish, fail)

    def apply_device_probe(self, platform, items, status):
        changed = items != self.devices[platform]
        status_changed = status != self.probe_status[platform]
        self.devices[platform] = items
        self.probe_status[platform] = status
        if changed and platform == (self.platform() or "Android"):
            self.update_target()
        elif status_changed:
            self.update_button()

    def update_target(self):
        path, platform = self.selected(), self.platform() or "Android"
        old = self.target.currentData()
        if getattr(self, "last_platform", None) != platform:
            old = None
        elif old and not self.busy:
            self.preferred_target = old
        if getattr(self, "last_platform", None) != platform:
            self.preferred_target = None
        self.last_platform = platform
        choices = [(target, emulators.target_label(target, label) if platform == "Android" else
                    (label if label == target else f"{label} · {target[-6:]}"))
                   for target, label, status in self.devices.get(platform, []) if status == "device"]
        shown = [(self.target.itemData(i), self.target.itemText(i)) for i in range(self.target.count())]
        if choices != shown:
            desired = old or getattr(self, "preferred_target", None)
            self.target.blockSignals(True)
            self.target.clear()
            for target, label in choices:
                self.target.addItem(label, target)
            index = self.target.findData(desired) if desired else -1
            if index < 0 and not desired and self.target.count() == 1:
                index = 0
            self.target.setCurrentIndex(index)
            self.target.blockSignals(False)
        self.kind.setText(path.suffix[1:].upper() + " · 自动识别" if path else "请先选择安装包")
        self.update_button()

    def update_button(self):
        path = self.selected()
        required = TOOLS_BY_FORMAT.get(path.suffix.lower(), ()) if path else ()
        missing = [p.name for p in required if p in self.missing_tools]
        status = "  |  ".join(f"{p}：{s}" for p, s in self.probe_status.items())
        connected = bool(self.target.currentData())
        self.connection_status.setText("已连接" if connected else "")
        self.connection_status.setVisible(connected)
        self.device_status.setText(status + ("  |  缺少 " + "、".join(missing) if missing else ""))
        target = self.target.currentData()
        ready = bool(path and target and not missing and not self.busy and not self.emulator_request)
        verified = bool(path and target and (path, target) == self.verified_install)
        stopping = self.stop_event is not None and self.stop_event.is_set()
        if self.busy:
            caption = "正在停止…" if stopping else "停止回读" if self.saved_readback else "停止安装"
        else:
            caption = "已安装" if verified else "安装"
        if self.install.text() != caption:
            self.install.setText(caption)
        self.install.setEnabled((self.busy and not stopping) or (ready and not verified))
        self.reinstall.setVisible(ready and verified)
        self.refresh_device_button.setEnabled(not self.busy)
        self.emulator_button.setEnabled(not self.busy and not self.emulator_request and self.platform() != "鸿蒙")

    def update_steps(self, phase=None, completed=False):
        names = ("检查安装包", "安装到手机", "回读版本")
        active = names.index(phase) if phase in names else (0 if phase else -1)
        parts = []
        for index, name in enumerate(names):
            color = "#0866d9" if completed or index <= active else "#52647b"
            weight = "600" if index == active else "400"
            parts.append(f'<span style="color:{color}; font-weight:{weight}">{name}</span>')
        self.steps.setText(" &nbsp;→&nbsp; ".join(parts))
        self.bar.setValue(len(names) if completed else max(0, active))

    def set_phase(self, phase):
        self.phase = phase
        self.last_elapsed = None
        self.update_steps(phase)
        self.tick()

    def tick(self):
        if self.busy:
            elapsed = int(time.monotonic() - self.started)
            if elapsed != self.last_elapsed:
                self.last_elapsed = elapsed
                self.status.setText(f"{self.phase} · 已耗时 {elapsed // 60:02d}:{elapsed % 60:02d}")

    def primary_action(self):
        if not self.busy:
            self.begin()
        elif self.stop_event is not None and not self.stop_event.is_set():
            self.stop_event.set()
            self.phase = "正在停止"
            self.last_elapsed = None
            self.tick()
            self.add_log("已请求停止，正在结束当前任务")
            self.update_button()

    def recheck_version(self):
        if self.busy or not self.saved_readback:
            return
        args, platform, expected = self.saved_readback
        self.recheck.setEnabled(False)
        stop = self.stop_event = Event()
        self.busy = True
        self.started = time.monotonic()
        self.set_phase("回读版本")
        self.bar.show()
        self.update_button()

        def finish(result):
            self.busy = False
            self.stop_event = None
            if result is None:
                self.update_steps()
                self.bar.hide()
                self.status.setText("回读已停止 · 可重新回读")
                self.add_log(self.status.text())
                self.recheck.setEnabled(True)
                self.update_button()
                return
            code, output = result
            success = not code and core.verified(platform, output, expected)
            if success and self.readback_install:
                self.verified_install = self.readback_install
            self.update_steps(completed=success)
            self.bar.setVisible(success)
            if success:
                self.status.setText("安装成功 · 版本已核对" if self.readback_install else f"手机当前版本已核对（{expected}）")
            else:
                self.status.setText("版本待核验 · 原设备或版本未确认")
            self.add_log(self.status.text())
            self.recheck.setEnabled(True)
            self.recheck.setVisible(not success)
            self.update_button()

        def fail(message):
            self.busy = False
            self.stop_event = None
            self.add_log(message)
            self.bar.hide()
            self.status.setText("版本待核验 · 重新回读失败")
            self.recheck.setEnabled(True)
            self.update_button()

        def read(emit):
            try:
                return read_installed_version(args, platform, expected, stop, emit)
            except TaskStopped:
                return None

        self.run(read, finish, fail, self.add_log)

    def begin(self):
        path, target, platform = self.selected(), self.target.currentData(), self.platform()
        if self.busy or self.emulator_request or not path or not target:
            return
        task = path, target
        if platform == "Android":
            target = emulators.canonical_serial(target)
        operation = InstallTask(platform, target)
        self.stop_event = operation.stop
        self.busy = True
        self.saved_readback = None
        self.readback_install = None
        if self.verified_install == task:
            self.verified_install = None
        self.recheck.hide()
        self.recheck.setEnabled(True)
        self.started = time.monotonic()
        self.set_phase("检查安装包")
        self.update_button()
        self.bar.show()
        self.add_log(f"开始任务 · {path.name}")

        def progress(message):
            if self.stop_event is not operation.stop or operation.stop.is_set():
                return
            if message.startswith("@"):
                phase = message[1:]
                self.set_phase(phase)
                self.add_log(phase)
            elif message.strip():
                self.add_log(message)

        def install_and_verify(emit):
            stage = time.monotonic()
            check_stop(operation.stop)
            if platform == "Android" and emulators.is_local_serial(target):
                owned, port = emulator_adb.server.inventory()
                if not port or target not in owned:
                    command([core.ADB, "connect", target], 5000, stop=operation.stop)
                emit(f"模拟器 · 独立 ADB 连接 {target}")
            expected = core.metadata(path)
            operation.expect(expected)
            if not any(d[0] == target and d[2] == "device" for d in probe(platform, stop=operation.stop)):
                raise RuntimeError("选中的设备已断开或未授权")
            emit(f"预检耗时 {time.monotonic() - stage:.1f} 秒")
            if path.suffix.lower() == ".apks":
                code, result, selected = apks_install(path, operation, emit)
                expected = selected or expected
            else:
                emit("@安装到手机")
                stage = time.monotonic()
                if platform == "Android":
                    code, result = operation.install_android(path, [path], emit)
                else:
                    code, result = operation.send(core.install_command(path, target), emit)
                emit(f"安装命令耗时 {time.monotonic() - stage:.1f} 秒（传输与手机处理合计）")
            lower = result.lower()
            if code or "failure [" in lower or "[fail]" in lower:
                raise RuntimeError(result.strip() or f"安装命令退出码 {code}")
            if platform == "鸿蒙" and "install bundle successfully" not in lower:
                return "安装结果未知 · 请检查手机", None
            if platform == "Android" and not any(line.strip() == "Success" for line in result.splitlines()):
                return "安装结果未知 · 请检查手机", None
            operation.acknowledged = True
            emit("@回读版本")
            stage = time.monotonic()
            if operation.readback:
                args, _, version = operation.readback
                name = expected[2]
                try:
                    code, output = read_installed_version(args, platform, version, operation.stop, emit)
                    emit(f"回读耗时 {time.monotonic() - stage:.1f} 秒")
                    if not code and core.verified(platform, output, version):
                        if platform == "Android":
                            android_repeat.remember(operation.repeat_hint)
                        return f"安装成功 · {name or version}（{version}）已核对", None
                except RuntimeError as exc:
                    emit(str(exc))
            return "安装命令成功 · 版本待核验", operation.readback

        def work(emit):
            try:
                return install_and_verify(emit)
            except TaskStopped:
                if operation.acknowledged:
                    return "回读已停止 · 安装命令已成功", operation.readback
                if operation.submitted:
                    return "任务已停止 · 手机端安装结果待确认", operation.readback
                return "已停止 · 尚未向手机发送安装命令", None

        def finish(outcome):
            result, self.saved_readback = outcome
            self.recheck.setVisible(bool(self.saved_readback))
            elapsed = int(time.monotonic() - self.started)
            self.busy = False
            self.stop_event = None
            self.readback_install = task if self.saved_readback and operation.acknowledged else None
            verified = result.startswith("安装成功")
            if verified:
                self.verified_install = task
            self.update_steps(completed=verified)
            self.bar.setVisible(verified)
            self.status.setText(f"{result} · {elapsed // 60:02d}:{elapsed % 60:02d}")
            self.add_log(result)
            self.add_log(f"任务总耗时 {time.monotonic()-self.started:.2f} 秒")
            self.update_button()
            self.refresh()

        def fail(message):
            self.add_log(message)
            finish(("安装失败 · 查看任务日志", None))

        self.run(work, finish, fail, progress)

    def closeEvent(self, event):
        if self.active:
            self.add_log("正在处理后台任务，请等待完成后关闭")
            event.ignore()
        else:
            event.accept()


def main():
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(core.ROOT / "QA安装包助手-图标.ico")))
    app.setStyle("Fusion")
    app.setEffectEnabled(Qt.UIEffect.UI_AnimateCombo, False)
    stylesheet = """
        QWidget { font-family: 'Microsoft YaHei UI'; font-size: 13px; color: #173142; }
        #workspace { background: #f5f7fb; }
        #masthead { background: rgba(237, 242, 248, 182); border: 1px solid #d6e0ed; border-radius: 9px; }
        #appTitle { color: #14243a; font-size: 23px; font-weight: bold; }
        #formats { color: #4c607b; font-family: Consolas; font-size: 13px; }
        #actionPanel { background: #edf4ff; border: 1px solid #cadcf6; border-radius: 8px; }
        #devicePanel, QTabWidget::pane { background: rgba(255, 255, 255, 241); border: 1px solid #ccd7e6; border-radius: 8px; }
        QTabBar::tab { padding: 8px 24px; color: #52647b; background: #e7edf6;
                       margin-right: 3px; border-top-left-radius: 6px; border-top-right-radius: 6px; }
        QTabBar::tab:selected { background: #0866d9; color: #ffffff; font-weight: bold; }
        QPushButton { background: white; border: 1px solid #aab9ce; border-radius: 6px;
                      padding: 6px 13px; min-height: 18px; }
        QPushButton:hover { background: #eaf2ff; border-color: #0866d9; }
        QPushButton:disabled { color: #667487; background: #e6ebf3; border-color: #cfd8e5; }
        QPushButton:focus, QLineEdit:focus, QComboBox:focus { border-color: #0866d9; }
        #primary:enabled { background: #0866d9; border-color: #0866d9; color: white; font-weight: bold; }
        #primary:hover:enabled { background: #0757b9; }
        QLineEdit, QComboBox { min-height: 28px; padding-left: 8px; background: #ffffff;
                             border: 1px solid #aabbd1; border-radius: 5px; }
        QComboBox { combobox-popup: 0; }
        QComboBox QAbstractItemView { background: #ffffff; border: 1px solid #aabbd1;
                                      selection-background-color: #e4efff; selection-color: #14365e;
                                      outline: none; }
        QComboBox QAbstractItemView::item { min-height: 28px; padding: 0 8px; }
        QComboBox QAbstractItemView::item:hover { background: #edf4ff; }
        #packagePopup { background: #ffffff; border: 1px solid #aabbd1; }
        #packagePopupList { background: #ffffff; border: none; outline: none;
                           selection-background-color: #e4efff; selection-color: #14365e; }
        #packagePopupList::item { min-height: 28px; padding: 0 8px; }
        #packagePopupList::item:hover { background: #edf4ff; }
        #nasAddress { color: #0757b9; }
        #dropZone { border: 1px dashed #95aac8; border-radius: 8px; padding: 14px; background: #f4f8fe; }
        #installStatus { font-size: 17px; font-weight: bold; color: #0757b9; }
        #hint { color: #52647b; }
        #connected { color: #197039; font-weight: bold; background: #e8f6ec; border-radius: 4px; padding: 4px 8px; }
        #installKind { color: #52647b; }
        #logTitle { font-weight: bold; }
        QPlainTextEdit { color: #23364f; background: rgba(247, 249, 252, 242); border: 1px solid #ccd7e6;
                         border-radius: 8px; padding: 5px; }
        QProgressBar { max-height: 6px; border: none; border-radius: 3px; background: #dce7f6; }
        QProgressBar::chunk { background: #0866d9; }
    """
    app.setStyleSheet(stylesheet)
    window = Window()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())



