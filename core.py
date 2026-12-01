from pathlib import Path
from zipfile import ZIP_STORED, ZipFile
import io
import json
import os
import re
import stat
import struct
import sys

NAS = Path(r"\\nas.example.invalid\packages")
FORMATS = {".apk", ".apks", ".hap"}
ROOT = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
TOOLS = ROOT / "tools"
ADB = TOOLS / "adb" / "adb.exe"
HDC = TOOLS / "hdc" / "hdc.exe"
JAVA = TOOLS / "java" / "bin" / "java.exe"
BUNDLE = TOOLS / "bundletool.jar"
HDC_PORT = "8710"


def nas_path(value):
    text = value.strip().replace("/", "\\").rstrip("\\")
    parts = text[2:].split("\\") if text.startswith("\\\\") else []
    if (len(parts) < 2 or not all(part and part not in {".", ".."} for part in parts)
            or any(c in text for c in '<>:"|?*') or any(ord(c) < 32 for c in text)):
        raise ValueError("请输入 NAS 共享路径，例如 " + str(NAS))
    return Path(text)


def channels(root=NAS):
    with os.scandir(root) as entries:
        return sorted(p.name for p in entries if (
            p.name == "qa_android" or p.name.startswith(("qa_android_", "qa_harmony_"))
        ) and p.name != "qa_android_debug" and p.is_dir())


def channel_path(channel, root):
    if not re.fullmatch(r"qa_(?:android|harmony)(?:_[A-Za-z0-9]+)*", channel):
        raise ValueError("渠道格式无效")
    return root / channel


def versions(channel, root=NAS):
    entries = []
    with os.scandir(channel_path(channel, root)) as children:
        for path in children:
            match = re.fullmatch(r"(\d+(?:\.\d+)+)([-_][A-Za-z0-9._-]+)?", path.name)
            if match and path.is_dir():
                number, suffix = match.groups()
                entries.append((tuple(map(int, number.split("."))), not suffix, path.name))
    return [name for _, _, name in sorted(entries, reverse=True)]


def packages(channel, version, root=NAS):
    channel_root = channel_path(channel, root)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", version):
        raise ValueError("请输入有效版本号")
    folder = channel_root / version
    try:
        with os.scandir(folder) as children:
            entries = list(children)
    except FileNotFoundError:
        with os.scandir(folder.parent) as children:
            matches = sorted(p.name for p in children if p.name.startswith(version) and p.is_dir())
        suffix = "；可选：" + "、".join(matches[:10]) if matches else ""
        raise ValueError("未找到版本目录 " + version + suffix) from None

    candidates = []
    denied = []

    def collect(children, depth):
        files, directories = [], []
        for entry in children:
            try:
                if os.path.splitext(entry.name)[1].lower() in FORMATS and entry.is_file():
                    files.append((Path(entry.path), entry.stat().st_size))
                elif depth < 2 and entry.is_dir(follow_symlinks=False):
                    attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
                    if not attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        directories.append(entry)
            except FileNotFoundError:
                continue
            except PermissionError as exc:
                denied.append(exc)
        candidates.extend(sorted(files))
        if depth == 0:
            directories.sort(key=lambda d: (d.name.isdecimal(), int(d.name) if d.name.isdecimal() else d.name),
                             reverse=True)
        else:
            directories.sort(key=lambda d: d.name.casefold())
        for directory in directories:
            try:
                with os.scandir(directory.path) as contents:
                    collect(contents, depth + 1)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except PermissionError as exc:
                denied.append(exc)

    collect(entries, 0)
    if denied and not candidates:
        raise denied[0]
    return candidates


def nas_main(output, *args):
    try:
        root = NAS
        if args[:1] == ("--root",):
            root = nas_path(args[1])
            args = args[2:]
        if not args:
            values = channels(root)
        elif len(args) == 2 and args[0] == "--versions":
            values = versions(args[1], root)
        else:
            values = [(str(path), size) for path, size in packages(*args, root=root)]
        result = {"items": values}
    except PermissionError:
        result = {"error": "没有 NAS 读取权限，请在资源管理器确认当前 Windows 账号可访问共享"}
    except ValueError as error:
        result = {"error": str(error)}
    except OSError as error:
        result = {"error": f"NAS 共享或渠道目录不可访问：{error}"}
    Path(output).write_text(json.dumps(result, ensure_ascii=True), encoding="utf-8")
    return 0


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*", value):
        raise ValueError("安装包中的应用标识无效")
    return value


def apk_metadata(archive):
    from androguard.core.axml import AXMLPrinter
    from loguru import logger
    logger.disable("androguard")
    manifest = AXMLPrinter(archive.read("AndroidManifest.xml")).get_xml_obj()
    prefix = "{http://schemas.android.com/apk/res/android}"
    minor = int(manifest.get(prefix + "versionCode"))
    major = int(manifest.get(prefix + "versionCodeMajor", "0"))
    return identifier(manifest.get("package")), str((major << 32) | minor), manifest.get(prefix + "versionName", "")



class StoredMember:
    """Seek inside an uncompressed ZIP member without reading the APK payload."""
    def __init__(self, source, member):
        self.source = source
        self.length = member.file_size
        self.position = 0
        source.seek(member.header_offset)
        header = source.read(30)
        if len(header) != 30 or header[:4] != b"PK\x03\x04":
            raise ValueError("APKS 子包文件头无效")
        name_length, extra_length = struct.unpack_from("<HH", header, 26)
        self.start = member.header_offset + 30 + name_length + extra_length

    def tell(self):
        return self.position

    def seek(self, offset, origin=0):
        anchor = (0, self.position, self.length)[origin]
        if anchor + offset < 0:
            raise OSError("invalid ZIP offset")
        self.position = anchor + offset
        return self.position

    def read(self, size=-1):
        remaining = max(0, self.length - self.position)
        size = remaining if size < 0 else min(size, remaining)
        self.source.seek(self.start + self.position)
        value = self.source.read(size)
        self.position += len(value)
        return value

    def seekable(self):
        return True


def metadata(path):
    with ZipFile(path) as archive:
        if path.suffix.lower() == ".apk":
            return apk_metadata(archive)
        if path.suffix.lower() == ".hap":
            app = json.loads(archive.read("module.json"))["app"]
            return identifier(app["bundleName"]), str(app["versionCode"]), app.get("versionName", "")
        names = set(archive.namelist())
        if "toc.pb" not in names:
            raise ValueError("APKS 必须是 bundletool 生成的 APK Set")
        base = sorted(name for name in names if name.endswith(".apk") and (
            Path(name).name in {"universal.apk", "base-master.apk", "base.apk"}
            or Path(name).name.startswith(("standalone-", "base-master_"))
        ))
        versions = set()
        for name in base:
            info = archive.getinfo(name)
            if info.compress_type == ZIP_STORED and not info.flag_bits & 1:
                with path.open("rb") as source, ZipFile(StoredMember(source, info)) as apk:
                    versions.add(apk_metadata(apk))
            elif info.file_size <= 32 * 1024 * 1024:
                with archive.open(name) as member, ZipFile(member) as apk:
                    versions.add(apk_metadata(apk))
            else:
                return None
        return versions.pop() if len(versions) == 1 else None


def parse_devices(platform, output):
    devices = []
    for line in output.splitlines():
        if platform == "Android":
            match = re.fullmatch(r"(\S+)\s+(device|offline|unauthorized)(?:\s+(.*))?", line)
            if match:
                target, status, details = match.groups()
                model = re.search(r"\bmodel:(\S+)", details or "")
                devices.append((target, model[1].replace("_", " ") if model else target, status))
        else:
            target = line.strip()
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:\-]*", target):
                devices.append((target, target, "device"))
    return devices


def install_command(path, target):
    kind = path.suffix.lower()
    if kind == ".apk":
        return [ADB, "-s", target, "install", "-r", path]
    if kind == ".hap":
        return [HDC, "-s", HDC_PORT, "-t", target, "install", path]
    raise ValueError("不支持的安装包格式")


def verified(platform, output, expected):
    if platform == "鸿蒙":
        return bool(re.search(r'"versionCode"\s*:\s*' + re.escape(expected) + r'\b', output))
    return bool(re.search(r"\bversionCode=" + re.escape(expected) + r"\b", output))


