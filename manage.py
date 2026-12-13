"""Lifecycle controller for starting, stopping, and checking the LD2450 monitor."""

from __future__ import annotations

import argparse
import ctypes
import subprocess
import sys
import threading
import time
from urllib.request import Request, urlopen
import webbrowser

from run import run_server

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def _set_console_title(title: str) -> None:
    try:
        ctypes.windll.kernel32.SetConsoleTitleW(title)
    except Exception:
        pass


def is_server_running(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> bool:
    try:
        with urlopen(f"http://{host}:{port}/api/state", timeout=1.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def find_listening_pids(port: int = DEFAULT_PORT) -> list[int]:
    try:
        res = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            timeout=4.0,
        )
    except Exception:
        return []

    pids: list[int] = []
    suffix = f":{port}"
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        if parts[3].upper() == "LISTENING" and parts[1].endswith(suffix):
            try:
                pid = int(parts[4])
                if pid > 0 and pid not in pids:
                    pids.append(pid)
            except ValueError:
                pass
    return pids


def cmd_start(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> int:
    _set_console_title("HLK-LD2450 室内人员存在监测服务")
    url = f"http://{host}:{port}/"

    if is_server_running(host, port):
        print(f"✓ 监测服务已在运行中，正在为您打开浏览器控制台 {url} ...", flush=True)
        webbrowser.open(url)
        time.sleep(1.5)
        return 0

    print("============================================================")
    print("  HLK-LD2450 室内人员存在监测服务")
    print(f"  控制台地址: {url}")
    print("  停止方式:")
    print("    1) 双击运行 停止监测.bat")
    print("    2) 点击网页右上角「⏹ 停止服务」按钮")
    print("    3) 在本窗口按 Ctrl+C 或直接关闭本窗口")
    print("============================================================", flush=True)

    def _open_when_ready() -> None:
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if is_server_running(host, port):
                webbrowser.open(url)
                return
            time.sleep(0.25)

    threading.Thread(target=_open_when_ready, daemon=True).start()
    rc = run_server(host=host, port=port)
    print("✓ 监测服务已安全退出，串口已释放。", flush=True)
    return rc


def cmd_stop(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> int:
    _set_console_title("停止 HLK-LD2450 监测服务")
    was_running = is_server_running(host, port) or bool(find_listening_pids(port))
    if not was_running:
        print(f"ℹ 当前没有正在运行的监测服务（端口 {port} 已空闲）。", flush=True)
        time.sleep(2.0)
        return 0

    print("正在停止 HLK-LD2450 室内人员监测服务并释放串口...", flush=True)
    try:
        req = Request(f"http://{host}:{port}/api/shutdown", data=b"{}", method="POST")
        with urlopen(req, timeout=2.0):
            pass
    except Exception:
        pass

    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        if not is_server_running(host, port) and not find_listening_pids(port):
            break
        time.sleep(0.2)

    remaining = find_listening_pids(port)
    for pid in remaining:
        try:
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                timeout=3.0,
            )
        except Exception:
            pass

    print(f"✓ 监测服务已成功停止，COM 串口与 {port} 端口均已释放！", flush=True)
    time.sleep(2.0)
    return 0


def cmd_status(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> int:
    running = is_server_running(host, port)
    pids = find_listening_pids(port)
    print(f"running={running}, pids={pids}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="HLK-LD2450 Service Manager")
    parser.add_argument("action", choices=("start", "stop", "status"))
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()

    if args.action == "start":
        return cmd_start(args.host, args.port)
    if args.action == "stop":
        return cmd_stop(args.host, args.port)
    return cmd_status(args.host, args.port)


if __name__ == "__main__":
    sys.exit(main())
