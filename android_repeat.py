"""Repeat a real Android installation without retransmitting byte-identical APKs."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
from tempfile import NamedTemporaryFile


def hint(path, target, package):
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    key = hashlib.sha256(json.dumps([target, package]).encode("ascii")).hexdigest()
    identity = [os.path.normcase(str(path.absolute())), stat.st_size, stat.st_mtime_ns]
    stamp = hashlib.sha256(json.dumps(identity).encode("ascii")).hexdigest()
    return Path(local) / "QA Tools/Package Installer/repeats" / key, stamp


def recorded(entry):
    try:
        return entry is not None and entry[0].read_bytes() == entry[1].encode("ascii")
    except OSError:
        return False


def remember(entry):
    if entry is None:
        return
    path, stamp = entry
    staging = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as file:
            staging = Path(file.name)
            file.write(stamp.encode("ascii"))
        os.replace(staging, path)
    except OSError:
        pass
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def verified_payloads(package, files, shell, cancel):
    code, output = shell("pm path " + shlex.quote(package), 8000)
    lines = output.splitlines()
    if code or len(lines) != len(files):
        return []
    paths = [line.removeprefix("package:").strip() for line in lines]
    if len(set(paths)) != len(paths) or any(not re.fullmatch(r"/data/app/[\w./+=~-]+\.apk", p) for p in paths):
        return []
    code, output = shell("sha256sum " + " ".join(map(shlex.quote, paths)), 60000)
    if code:
        return []
    by_hash = {}
    for line in output.splitlines():
        digest, sep, name = line.partition(" ")
        name = name.strip()
        if not sep or name not in paths or not re.fullmatch("[0-9a-f]{64}", digest) or digest in by_hash:
            return []
        by_hash[digest] = name
    if set(by_hash.values()) != set(paths):
        return []
    result = []
    for file in files:
        digest = hashlib.sha256()
        with file.open("rb") as stream:
            while True:
                cancel()
                chunk = stream.read(8 * 1024**2)
                if not chunk:
                    break
                digest.update(chunk)
        match = by_hash.pop(digest.hexdigest(), None)
        if match is None:
            return []
        result.append((match, file.stat().st_size))
    return result


def prepare_session(package, files, shell, control, cancel, report):
    """Return an uncommitted session only after all matching payloads were staged."""
    session = None
    keep = False
    try:
        matches = verified_payloads(package, files, shell, cancel)
        if not matches:
            report("手机端文件与本次选包未能完全匹配，使用常规传输")
            return None
        cancel()
        size = sum(length for _, length in matches)
        code, output = control(f"pm install-create -r -S {size}")
        created = re.fullmatch(r"Success: created install session \[(\d+)\]", output.strip())
        if code or not created:
            report("设备未提供可用的安装会话，使用常规传输")
            return None
        session = created[1]
        report(f"手机端 {len(matches)} 个 APK 的 SHA-256 全部匹配，正在准备覆盖安装")
        for i, (remote, length) in enumerate(matches):
            cancel()
            code, output = shell(f"pm install-write -S {length} {session} part{i}.apk - < {shlex.quote(remote)}", 120000)
            if code or not output.strip().startswith("Success"):
                report("手机端安装会话不支持本地写入，使用常规传输")
                return None
        cancel()
        keep = True
        return session
    except (OSError, RuntimeError):
        report("手机端读取或校验失败，使用常规传输")
        return None
    finally:
        if session is not None and not keep:
            abandon(session, control, report)


def abandon(session, control, report):
    try:
        code, _ = control("pm install-abandon " + session)
        if code:
            report("手机端未确认临时安装会话已回收")
    except (OSError, RuntimeError):
        report("手机端临时安装会话回收状态待确认")
