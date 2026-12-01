"""App-owned loopback ADB server for emulator transports."""
import atexit
import os
import socket
import subprocess
from threading import Lock
import time

import core


def host_query(port, service):
    with socket.create_connection(("127.0.0.1", port), timeout=0.6) as sock, sock.makefile("rb") as stream:
        data = service.encode("ascii")
        sock.sendall(f"{len(data):04x}".encode() + data)
        status = stream.read(4)
        if status not in (b"OKAY", b"FAIL"):
            raise ValueError("ADB 服务响应无效")
        length = int(stream.read(4), 16)
        reply = stream.read(length)
        if len(reply) != length or status == b"FAIL":
            raise ValueError("ADB 服务查询失败")
        return reply.decode("utf-8", errors="replace")


class EmulatorServer:
    def __init__(self):
        self.lock = Lock()
        self.process = None
        self.port = None
        self.targets = set()

    def _running(self):
        return self.process is not None and self.process.poll() is None

    def _start(self):
        env = os.environ.copy()
        for key in ("ADB_SERVER_SOCKET", "ADB_SERVER_PORT", "ANDROID_ADB_SERVER_PORT", "ANDROID_SERIAL"):
            env.pop(key, None)
        env["ADB_LOCAL_TRANSPORT_MAX_PORT"] = "0"
        for _ in range(2):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            # Keep ownership of this process and leave USB transports to the shared server.
            proc = subprocess.Popen(
                [core.ADB, "-L", f"tcp:localhost:{port}", "--one-device", "__qa_emulator_tcp_only__",
                 "server", "nodaemon"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                until = time.monotonic() + 5
                while proc.poll() is None and time.monotonic() < until:
                    try:
                        host_query(port, "host:version")
                    except (OSError, ValueError):
                        time.sleep(0.05)
                        continue
                    if proc.poll() is None:
                        self.process, self.port = proc, port
                        return
            finally:
                if self.process is not proc and proc.poll() is None:
                    proc.terminate()
                    proc.wait()
        raise RuntimeError("模拟器独立 ADB 服务未能启动，请刷新设备重试")

    def connect_port(self, target):
        with self.lock:
            if not self._running():
                self._start()
            self.targets.add(target)
            return self.port

    def target_port(self, target):
        with self.lock:
            if target not in self.targets:
                return None
            if not self._running():
                raise RuntimeError("模拟器独立 ADB 服务已退出，请重新连接该实例")
            return self.port

    def inventory(self):
        with self.lock:
            return self.targets.copy(), self.port if self._running() else None

    def close(self):
        with self.lock:
            if self._running():
                self.process.terminate()
                self.process.wait()
            self.process = self.port = None
            self.targets.clear()


server = EmulatorServer()
atexit.register(server.close)


def route(args, env):
    if args[0] == core.ADB and len(args) >= 3:
        if args[1] == "connect":
            port = server.connect_port(args[2])
        elif args[1] == "-s":
            port = server.target_port(args[2])
        else:
            return args
        if port is not None:
            return [args[0], "-P", str(port), *args[1:]]
    elif args[0] == core.JAVA and "get-device-spec" in args:
        target = next((arg.partition("=")[2] for arg in args if str(arg).startswith("--device-id=")), None)
        port = server.target_port(target)
        if port is not None:
            # ddmlib reads the port; any adb.exe it launches reads the socket.
            env["ANDROID_ADB_SERVER_PORT"] = str(port)
            env["ADB_SERVER_SOCKET"] = f"tcp:localhost:{port}"
    return args
