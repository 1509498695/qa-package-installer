"""Resolve Android emulator ADB endpoints on the current Windows computer."""
import json
import os
from pathlib import Path
import re
import socket
import winreg


def endpoint(value):
    match = re.fullmatch(r"(?:(?:127\.0\.0\.1|localhost):)?([0-9]{1,5})", str(value).strip(), re.I)
    if not match or not 1 <= int(match[1]) <= 65535 or int(match[1]) == 5037:
        raise ValueError("请输入模拟器的本机 ADB 调试端口（1–65535，5037 是电脑端服务端口）")
    return f"127.0.0.1:{int(match[1])}"


def is_local_serial(serial):
    match = re.fullmatch(r"(?:localhost|127\.0\.0\.1):([0-9]{1,5})", serial, re.I)
    return bool(match and 0 < int(match[1]) <= 65535 and int(match[1]) != 5037)


def canonical_serial(serial):
    return endpoint(serial) if is_local_serial(serial) else serial


def mumu_roots():
    roots = set()
    key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer"
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as entry:
                    location = winreg.QueryValueEx(entry, "InstallLocation")[0]
                    if location:
                        roots.add(Path(location))
            except OSError:
                pass
    if os.environ.get("ProgramFiles"):
        roots.add(Path(os.environ["ProgramFiles"]) / "Netease" / "MuMu Player 12")
    return roots


def configured_endpoints(saved, roots):
    addresses = set()
    if saved:
        try:
            addresses.add(endpoint(saved))
        except ValueError:
            pass
    for root in roots:
        for config in (root / "vms").glob("*/configs/vm_config.json"):
            try:
                vm = json.loads(config.read_text(encoding="utf-8-sig"))["vm"]
                addresses.add(endpoint(vm["nat"]["port_forward"]["adb"]["host_port"]))
            except (KeyError, ValueError, TypeError, OSError):
                continue
    return sorted(addresses)


def target_for(address, devices):
    port = int(address.rsplit(":", 1)[1])
    aliases = {address, f"localhost:{port}"}
    if 5555 <= port <= 5683 and port % 2:
        aliases.add(f"emulator-{port - 1}")
    return next((serial for serial, _, state in devices if serial in aliases and state == "device"), None)


def listening(address):
    try:
        with socket.create_connection(("127.0.0.1", int(address.rsplit(":", 1)[1])), timeout=0.15):
            return True
    except OSError:
        return False


def target_label(serial, model):
    if re.fullmatch(r"(?:127\.0\.0\.1:|localhost:|emulator-)[0-9]+", serial):
        return "模拟器 · " + (f"{model} · " if model != serial else "") + serial
    return model if model == serial else f"{model} · {serial[-6:]}"
