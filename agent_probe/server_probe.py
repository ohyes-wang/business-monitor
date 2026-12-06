#!/usr/bin/env python3
"""极简服务器轻探针（零第三方依赖，仅使用 Python 3 标准库）。"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import platform
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional


def parse_proc_stat(content: str) -> tuple[int, int]:
    """解析 /proc/stat 首行 cpu 总时间片与空闲时间片。"""
    for line in content.splitlines():
        if line.startswith("cpu "):
            parts = line.split()
            nums = [int(x) for x in parts[1:] if x.isdigit()]
            if len(nums) >= 4:
                idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
                total = sum(nums)
                return total, idle
    return 0, 0


def compute_cpu_percent(prev: tuple[int, int], curr: tuple[int, int]) -> float:
    """根据两次 /proc/stat 快照计算 CPU 使用率（0~100）。"""
    delta_total = curr[0] - prev[0]
    delta_idle = curr[1] - prev[1]
    if delta_total <= 0:
        return 0.0
    busy = max(0, delta_total - max(0, delta_idle))
    pct = (busy / delta_total) * 100.0
    return round(max(0.0, min(100.0, pct)), 1)


def parse_proc_meminfo(content: str) -> float:
    """解析 /proc/meminfo 计算内存使用率百分比。"""
    values: dict[str, int] = {}
    for line in content.splitlines():
        if ":" not in line:
            continue
        k, rest = line.split(":", 1)
        tokens = rest.strip().split()
        if tokens and tokens[0].isdigit():
            values[k.strip()] = int(tokens[0])

    total = values.get("MemTotal", 0)
    if total <= 0:
        return 0.0
    avail = values.get("MemAvailable")
    if avail is None:
        avail = values.get("MemFree", 0) + values.get("Buffers", 0) + values.get("Cached", 0)
    used = max(0, total - max(0, avail))
    return round(min(100.0, (used / total) * 100.0), 1)


def parse_proc_loadavg(content: str) -> float:
    """解析 /proc/loadavg 返回 1 分钟系统负载。"""
    parts = content.strip().split()
    if not parts:
        return 0.0
    try:
        return round(float(parts[0]), 2)
    except ValueError:
        return 0.0


def parse_proc_net_dev(content: str, iface: Optional[str] = None) -> tuple[int, int]:
    """解析 /proc/net/dev 累计收发字节数；默认排除 lo 回环接口。"""
    rx_total = 0
    tx_total = 0
    target_iface = iface.strip() if iface else None

    for line in content.splitlines()[2:]:
        if ":" not in line:
            continue
        name_part, data_part = line.split(":", 1)
        dev = name_part.strip()
        if target_iface:
            if dev != target_iface:
                continue
        elif dev == "lo":
            continue

        cols = data_part.split()
        if len(cols) >= 9:
            try:
                rx_total += int(cols[0])
                tx_total += int(cols[8])
            except ValueError:
                continue
    return rx_total, tx_total


def compute_net_kbps(
    prev: tuple[int, int], curr: tuple[int, int], elapsed_sec: float
) -> tuple[float, float]:
    """计算上下行速率（KB/s），防止计数器重置导致负数。"""
    if elapsed_sec <= 0:
        return 0.0, 0.0
    rx_delta = max(0, curr[0] - prev[0])
    tx_delta = max(0, curr[1] - prev[1])
    rx_kbps = round((rx_delta / 1024.0) / elapsed_sec, 2)
    tx_kbps = round((tx_delta / 1024.0) / elapsed_sec, 2)
    return rx_kbps, tx_kbps


def check_services_in_proc(
    services: list[str],
    proc_root: Path = Path("/proc"),
    self_pid: Optional[int] = None,
) -> dict[str, bool]:
    """扫描 /proc/<pid>/cmdline 检查守护进程存活；显式跳过探针自身 PID 并替换 NUL。"""
    result = {svc: False for svc in services if svc}
    if not result or not proc_root.exists():
        return result

    own_pid = os.getpid() if self_pid is None else self_pid
    cmdlines: list[str] = []

    try:
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            if int(entry.name) == own_pid:
                continue
            cmdline_file = entry / "cmdline"
            try:
                raw = cmdline_file.read_bytes()
            except OSError:
                continue
            if not raw:
                continue
            text = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
            if text:
                cmdlines.append(text)
    except OSError:
        return result

    for svc in result:
        result[svc] = any(svc in cmd for cmd in cmdlines)
    return result


class SystemMetricsCollector:
    """后台守护线程定时采样系统指标并缓存差值，避免 HTTP 请求阻塞。"""

    def __init__(
        self,
        interval_sec: float = 2.0,
        disk_path: str = "/",
        iface: Optional[str] = None,
        services: Optional[list[str]] = None,
        sample_fn: Optional[Callable[[], dict[str, Any]]] = None,
    ) -> None:
        self.interval_sec = max(0.2, float(interval_sec))
        self.disk_path = disk_path
        self.iface = iface
        self.services = [s.strip() for s in (services or []) if s.strip()]
        self._sample_fn = sample_fn
        self._is_linux = platform.system().lower() == "linux"

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._prev_cpu: Optional[tuple[int, int]] = None
        self._prev_net: Optional[tuple[int, int]] = None
        self._prev_net_ts: Optional[float] = None
        self._cached: dict[str, Any] = self._collect_once()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="probe-sampler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._cached)
            snap["services"] = dict(self._cached.get("services", {}))
            return snap

    def _loop(self) -> None:
        while not self._stop_event.wait(self.interval_sec):
            data = self._collect_once()
            with self._lock:
                self._cached = data

    def _collect_once(self) -> dict[str, Any]:
        if self._sample_fn is not None:
            return self._sample_fn()

        if self._is_linux:
            return self._collect_linux()
        return self._collect_non_linux()

    def _collect_linux(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        cpu_pct = 0.0
        try:
            stat_text = Path("/proc/stat").read_text(encoding="utf-8", errors="replace")
            curr_cpu = parse_proc_stat(stat_text)
            if self._prev_cpu is not None:
                cpu_pct = compute_cpu_percent(self._prev_cpu, curr_cpu)
            self._prev_cpu = curr_cpu
        except OSError:
            pass

        mem_pct = 0.0
        try:
            mem_text = Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace")
            mem_pct = parse_proc_meminfo(mem_text)
        except OSError:
            pass

        load_1m = 0.0
        try:
            load_text = Path("/proc/loadavg").read_text(encoding="utf-8", errors="replace")
            load_1m = parse_proc_loadavg(load_text)
        except OSError:
            pass

        disk_pct = 0.0
        try:
            usage = shutil.disk_usage(self.disk_path)
            if usage.total > 0:
                disk_pct = round((usage.used / usage.total) * 100.0, 1)
        except OSError:
            pass

        rx_kbps, tx_kbps = 0.0, 0.0
        try:
            net_text = Path("/proc/net/dev").read_text(encoding="utf-8", errors="replace")
            curr_net = parse_proc_net_dev(net_text, self.iface)
            if self._prev_net is not None and self._prev_net_ts is not None:
                rx_kbps, tx_kbps = compute_net_kbps(
                    self._prev_net, curr_net, now_mono - self._prev_net_ts
                )
            self._prev_net = curr_net
            self._prev_net_ts = now_mono
        except OSError:
            pass

        svc_status = check_services_in_proc(self.services)

        return {
            "cpu_percent": cpu_pct,
            "mem_percent": mem_pct,
            "disk_percent": disk_pct,
            "load_1m": load_1m,
            "net_rx_kbps": rx_kbps,
            "net_tx_kbps": tx_kbps,
            "services": svc_status,
            "collected_at": int(time.time()),
            "platform": "linux",
        }

    def _collect_non_linux(self) -> dict[str, Any]:
        disk_pct = 0.0
        try:
            target = self.disk_path if Path(self.disk_path).exists() else "."
            usage = shutil.disk_usage(target)
            if usage.total > 0:
                disk_pct = round((usage.used / usage.total) * 100.0, 1)
        except OSError:
            pass
        return {
            "cpu_percent": 0.0,
            "mem_percent": 0.0,
            "disk_percent": disk_pct,
            "load_1m": 0.0,
            "net_rx_kbps": 0.0,
            "net_tx_kbps": 0.0,
            "services": {svc: True for svc in self.services},
            "collected_at": int(time.time()),
            "platform": platform.system().lower(),
        }


class ProbeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        token: str,
        collector: SystemMetricsCollector,
        verbose: bool = False,
        socket_timeout: float = 5.0,
    ) -> None:
        if not token.strip():
            raise ValueError("A probe token is required")
        self.expected_token = token
        self.collector = collector
        self.verbose = verbose
        self.socket_timeout = socket_timeout
        super().__init__(server_address, _ProbeRequestHandler)


class _ProbeRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        srv: ProbeHTTPServer = self.server  # type: ignore[assignment]
        self.request.settimeout(srv.socket_timeout)
        super().setup()

    def log_message(self, format: str, *args: Any) -> None:
        srv: ProbeHTTPServer = self.server  # type: ignore[assignment]
        if srv.verbose:
            super().log_message(format, *args)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        self.log_message("Probe request status=%s bytes=%s", code, size)

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        srv: ProbeHTTPServer = self.server  # type: ignore[assignment]
        auth = self.headers.get("Authorization")
        if not auth or not auth.startswith("Bearer "):
            super().log_message("Unauthorized metrics request (missing Bearer)")
            self._send_json(401, {"error": "Unauthorized"})
            return False

        provided = auth[len("Bearer ") :].strip()
        if not provided or not hmac.compare_digest(provided, srv.expected_token):
            super().log_message("Forbidden metrics request (invalid token)")
            self._send_json(403, {"error": "Forbidden"})
            return False
        return True

    def do_GET(self) -> None:
        srv: ProbeHTTPServer = self.server  # type: ignore[assignment]
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return

        if path == "/metrics":
            if not self._check_auth():
                return
            self._send_json(200, srv.collector.get_snapshot())
            return

        self._send_json(404, {"error": "Not found"})


def create_probe_server(
    host: str,
    port: int,
    token: str,
    interval_sec: float = 2.0,
    disk_path: str = "/",
    iface: Optional[str] = None,
    services: Optional[list[str]] = None,
    verbose: bool = False,
    sample_fn: Optional[Callable[[], dict[str, Any]]] = None,
) -> tuple[ProbeHTTPServer, SystemMetricsCollector]:
    collector = SystemMetricsCollector(
        interval_sec=interval_sec,
        disk_path=disk_path,
        iface=iface,
        services=services,
        sample_fn=sample_fn,
    )
    server = ProbeHTTPServer(
        (host, port),
        token=token,
        collector=collector,
        verbose=verbose,
    )
    collector.start()
    return server, collector


def main() -> None:
    parser = argparse.ArgumentParser(description="轻量服务器状态探针")
    parser.add_argument("--host", default=os.environ.get("PROBE_HOST", "").strip() or "127.0.0.1",
                        help="绑定地址，默认仅监听 127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PROBE_PORT", "9100")))
    parser.add_argument("--token", default=os.environ.get("PROBE_TOKEN", ""),
                        help="探针鉴权令牌，推荐通过 PROBE_TOKEN 配置")
    parser.add_argument("--interval", type=float, default=float(os.environ.get("PROBE_INTERVAL", "2.0")))
    parser.add_argument("--disk-path", default=os.environ.get("PROBE_DISK_PATH", "/"))
    parser.add_argument("--iface", default=os.environ.get("PROBE_IFACE", ""))
    parser.add_argument("--services", default=os.environ.get("PROBE_SERVICES", ""))
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    if not args.host.strip():
        parser.error("监听地址不能为空。")
    token = args.token.strip()
    if not token:
        parser.error("请通过 PROBE_TOKEN 或 --token 设置探针令牌。")

    services = [s.strip() for s in args.services.split(",") if s.strip()]
    iface = args.iface.strip() or None
    server, collector = create_probe_server(
        host=args.host,
        port=args.port,
        token=token,
        interval_sec=args.interval,
        disk_path=args.disk_path,
        iface=iface,
        services=services,
        verbose=args.verbose,
    )
    print(f"[server_probe] listening on http://{args.host}:{args.port}/metrics", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        collector.stop()


if __name__ == "__main__":
    main()
