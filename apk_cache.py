"""Per-user Windows cache for the universal APK in a bundletool archive."""
from contextlib import contextmanager, ExitStack
import errno
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import zlib


CAPACITY = 8 * 1024**3
CHUNK = 8 * 1024**2


def fingerprint(path, archive, item):
    stat = os.fstat(archive.fp.fileno())
    identity = [os.path.normcase(os.path.abspath(path)), stat.st_size, stat.st_mtime_ns,
                item.file_size, item.CRC, archive.getinfo("toc.pb").CRC]
    if item.filename != "universal.apk":
        identity.append(item.filename)
    return hashlib.sha256(json.dumps(identity).encode("ascii")).hexdigest()


@contextmanager
def writer_lock(root, cancel):
    # Windows releases this byte-range lock when the owner exits, including after a crash.
    with (root / "prepare.lock").open("a+b") as lock:
        lock.seek(0)
        deadline = time.monotonic() + 90
        while True:
            cancel()
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno != errno.EACCES or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def make_room(root, size, capacity):
    entries = []
    for path in root.iterdir():
        if re.fullmatch(r"[0-9a-f]{64}\.part", path.name):
            path.unlink(missing_ok=True)
        elif re.fullmatch(r"[0-9a-f]{64}\.apk", path.name):
            stat = path.stat()
            entries.append((stat.st_mtime_ns, path, stat.st_size))
    used = sum(e[2] for e in entries)
    free = shutil.disk_usage(root).free
    for _, path, length in sorted(entries):
        if used + size <= capacity and free >= size:
            break
        try:
            path.unlink()
        except PermissionError:
            # A file opened by another install has no FILE_SHARE_DELETE on Windows.
            continue
        used -= length
        free = shutil.disk_usage(root).free
    if used + size > capacity or free < size:
        raise OSError("缓存空间不足或条目正在使用")


def copy_member(archive, item, dest, cancel):
    with archive.open(item) as src, dest.open("xb") as out:
        while True:
            cancel()
            chunk = src.read(CHUNK)
            if not chunk:
                break
            out.write(chunk)
    if dest.stat().st_size != item.file_size:
        raise ValueError("通用 APK 长度与归档不符")
    cancel()


def valid(file, item, cancel):
    if os.fstat(file.fileno()).st_size != item.file_size:
        return False
    crc = 0
    while True:
        cancel()
        chunk = file.read(CHUNK)
        if not chunk:
            return crc == item.CRC
        crc = zlib.crc32(chunk, crc)


@contextmanager
def universal(path, archive, item, temp, cancel, report, *, root=None, capacity=CAPACITY, prepared=None):
    started = time.monotonic()
    with ExitStack() as use:
        try:
            if root is None:
                local = os.environ.get("LOCALAPPDATA")
                if not local:
                    raise OSError("用户缓存目录不可用")
                root = Path(local) / "QA Tools" / "Package Installer" / "universal-v1"
            if item.file_size > capacity:
                raise OSError("单包超过缓存容量")
            root.mkdir(parents=True, exist_ok=True)
            key = fingerprint(path, archive, item)
            apk = root / (key + ".apk")
            with writer_lock(root, cancel):
                hit = False
                if apk.exists():
                    lease = use.enter_context(apk.open("rb"))
                    hit = valid(lease, item, cancel)
                    if not hit:
                        lease.close()
                        apk.unlink()
                        report("本地缓存校验失败，重新提取")
                if item.filename == "universal.apk":
                    report(f"缓存查找与校验耗时 {time.monotonic()-started:.2f} 秒")
                if hit:
                    os.utime(apk, None)
                    if item.filename == "universal.apk":
                        report("复用本地 APK · 长度与 CRC 已核对")
                else:
                    if item.filename == "universal.apk":
                        report("首次准备 · 提取通用 APK")
                    stage = time.monotonic()
                    make_room(root, item.file_size, capacity)
                    part = apk.with_suffix(".part")
                    try:
                        if prepared is not None:
                            with prepared.open("rb") as source:
                                if not valid(source, item, cancel):
                                    raise ValueError("提取的分包与归档校验不一致")
                            # Keep the staged output intact for fallback on another volume.
                            try:
                                os.replace(prepared, part)
                            except OSError as exc:
                                if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
                                    raise
                                copy_member(archive, item, part, cancel)
                        else:
                            copy_member(archive, item, part, cancel)
                        cancel()
                        os.replace(part, apk)
                    finally:
                        part.unlink(missing_ok=True)
                    use.enter_context(apk.open("rb"))
                    if item.filename == "universal.apk":
                        report(f"提取与缓存写入耗时 {time.monotonic()-stage:.2f} 秒")
        except OSError as exc:
            report(f"使用临时目录准备 APK · {exc.strerror or str(exc)}")
            if prepared is not None and prepared.is_file():
                apk = prepared
            else:
                if shutil.disk_usage(temp).free < item.file_size:
                    raise RuntimeError("电脑临时目录空间不足，无法准备 APKS") from exc
                name = "universal.apk" if item.filename == "universal.apk" else fingerprint(path, archive, item) + ".apk"
                apk = temp / name
                stage = time.monotonic()
                copy_member(archive, item, apk, cancel)
                report(f"临时提取耗时 {time.monotonic()-stage:.2f} 秒")
        yield apk


def selection_index(path, archive, spec, bundletool):
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return None
    with bundletool.open("rb") as jar:
        tool_hash = hashlib.file_digest(jar, "sha256").hexdigest()
    members = [(i.filename, i.file_size, i.CRC) for i in archive.infolist() if i.filename.endswith(".apk")]
    identity = [fingerprint(path, archive, archive.getinfo("toc.pb")), spec, tool_hash, members]
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode("ascii")).hexdigest()
    return Path(local) / "QA Tools" / "Package Installer" / "selections-v1" / (key + ".json")


def selection_hash(index, names):
    return hashlib.sha256(json.dumps([index.stem, names]).encode("ascii")).hexdigest()


def read_selection(index, archive):
    if index is None:
        return []
    try:
        with index.open("rb") as stream:
            record = json.loads(stream.read(1024 * 1024))
        names = record["members"]
        if (not isinstance(names, list) or not names or len(set(names)) != len(names)
                or any(not isinstance(n, str) or not n.endswith(".apk") for n in names)
                or record["checksum"] != selection_hash(index, names)):
            return []
        return [archive.getinfo(n) for n in names]
    except (OSError, ValueError, TypeError, KeyError):
        return []


def save_selection(index, members):
    if index is None:
        return
    staging = None
    try:
        index.parent.mkdir(parents=True, exist_ok=True)
        names = [member.filename for member in members]
        with tempfile.NamedTemporaryFile(dir=index.parent, delete=False) as stream:
            staging = Path(stream.name)
            stream.write(json.dumps(dict(members=names, checksum=selection_hash(index, names))).encode("ascii"))
        os.replace(staging, index)
        entries = sorted(index.parent.glob("*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for obsolete in entries[256:]:
            if re.fullmatch(r"[0-9a-f]{64}\.json", obsolete.name):
                obsolete.unlink(missing_ok=True)
    except OSError:
        pass  # Index persistence is optional. The selected APKs can still be installed.
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)
