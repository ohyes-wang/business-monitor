from __future__ import annotations

import asyncio
import math
import os
import re
import subprocess
from pathlib import Path


_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_START_MARKER = "JKXT_SERVER_METRICS_V1"
_END_MARKER = "JKXT_SERVER_METRICS_END"
_SAMPLER = rb"""export LC_ALL=C
printf 'JKXT_SERVER_METRICS_V1\n'
iface=$(awk '$2 == "00000000" && $1 != "lo" && (!seen || $7 < metric) {
    dev=$1; metric=$7; seen=1
} END {if (seen) print dev}' /proc/net/route)
sample() {
    awk -v label="cpu_$1" '$1 == "cpu" {
        printf "%s", label
        for (i=2; i<=9; i++) printf " %s", $i
        print ""
        exit
    }' /proc/stat
    awk -v label="uptime_$1" 'NR==1 {print label, $1; exit}' /proc/uptime
    if [ -n "$iface" ]; then
        awk -F '[:[:space:]]+' -v dev="$iface" -v label="net_$1" '
            $2 == dev {print label, $3, $11; exit}
            $1 == dev {print label, $2, $10; exit}
        ' /proc/net/dev
    fi
}
sample first
sleep 1
sample second
awk '/^MemTotal:/ {total=$2} /^MemAvailable:/ {available=$2; found=1}
     END {if (total && found) print "memory", total, available}' /proc/meminfo
df -Pk / | awk 'NR==2 {gsub(/%/, "", $5); print "disk", $5; exit}'
awk 'NR==1 {print "load", $1; exit}' /proc/loadavg
printf 'JKXT_SERVER_METRICS_END\n'
"""


class SshProbeError(Exception):
    """只返回可用于告警的固定文案。"""

    def __init__(self, fingerprint: str, message: str):
        self.fingerprint = fingerprint
        self.message = message
        super().__init__(message)


def _number_list(rows: dict[str, list[str]], key: str, size: int) -> list[float] | None:
    parts = rows.get(key, ())
    if len(parts) != size:
        return None
    try:
        numbers = [float(value) for value in parts]
    except (ValueError, OverflowError):
        return None
    return numbers if all(math.isfinite(n) and n >= 0 for n in numbers) else None


def _parse_sample(data: bytes) -> dict[str, float]:
    lines = data.decode("ascii", errors="replace").splitlines()
    try:
        start = lines.index(_START_MARKER)
        end = lines.index(_END_MARKER, start + 1)
    except ValueError:
        raise SshProbeError("ssh_invalid_data", "SSH 指标响应格式异常") from None
    rows: dict[str, list[str]] = {}
    for line in lines[start + 1 : end]:
        key, _, values = line.partition(" ")
        if key in rows:
            raise SshProbeError("ssh_invalid_data", "SSH 指标响应格式异常")
        rows[key] = values.split()

    result: dict[str, float] = {}
    cpu_first = _number_list(rows, "cpu_first", 8)
    cpu_second = _number_list(rows, "cpu_second", 8)
    if cpu_first and cpu_second:
        differences = [second - first for first, second in zip(cpu_first, cpu_second, strict=True)]
        total = sum(differences)
        if total > 0 and all(delta >= 0 for delta in differences):
            idle = differences[3] + differences[4]
            result["cpu_percent"] = 100 * (total - idle) / total

    memory = _number_list(rows, "memory", 2)
    if memory and 0 <= memory[1] <= memory[0] and memory[0] > 0:
        result["mem_percent"] = 100 * (memory[0] - memory[1]) / memory[0]
    disk = _number_list(rows, "disk", 1)
    if disk:
        result["disk_percent"] = disk[0]
    if not result:
        raise SshProbeError("ssh_invalid_data", "SSH 响应缺少有效的资源指标")

    load = _number_list(rows, "load", 1)
    if load:
        result["load_1m"] = load[0]
    net_first = _number_list(rows, "net_first", 2)
    net_second = _number_list(rows, "net_second", 2)
    time_first = _number_list(rows, "uptime_first", 1)
    time_second = _number_list(rows, "uptime_second", 1)
    if net_first and net_second and time_first and time_second:
        elapsed = time_second[0] - time_first[0]
        rx_delta = net_second[0] - net_first[0]
        tx_delta = net_second[1] - net_first[1]
        if elapsed > 0 and rx_delta >= 0 and tx_delta >= 0:
            result["net_rx_kbps"] = rx_delta / elapsed / 1024
            result["net_tx_kbps"] = tx_delta / elapsed / 1024
    return result


def _ssh_error(stderr: bytes) -> SshProbeError:
    message = stderr.lower()
    if b"host key verification failed" in message or b"host identification has changed" in message:
        return SshProbeError("ssh_host_key", "SSH 主机密钥校验失败")
    if b"permission denied" in message or b"authentication failed" in message:
        return SshProbeError("ssh_auth_failed", "SSH 非交互认证失败")
    if b"timed out" in message:
        return SshProbeError("ssh_timeout", "SSH 连接超时")
    return SshProbeError("ssh_failed", "SSH 连接或采样失败")


async def collect_ssh_resources(alias: str, timeout_sec: float) -> dict[str, float]:
    if not _ALIAS.fullmatch(alias):
        raise SshProbeError("ssh_invalid_alias", "SSH 别名格式无效")

    windows = os.name == "nt"
    executable = str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/OpenSSH/ssh.exe") if windows else "ssh"
    process: asyncio.subprocess.Process | None = None
    try:
        async with asyncio.timeout(timeout_sec):
            process = await asyncio.create_subprocess_exec(
                executable,
                "-T",
                "-oBatchMode=yes",
                "-oStrictHostKeyChecking=yes",
                "-oUpdateHostKeys=no",
                "-oConnectionAttempts=1",
                "-oConnectTimeout=4",
                "-oServerAliveInterval=3",
                "-oServerAliveCountMax=1",
                "-oClearAllForwardings=yes",
                "-oForwardAgent=no",
                "-oForwardX11=no",
                "-oPermitLocalCommand=no",
                "-oControlMaster=no",
                "-oControlPath=none",
                "--",
                alias,
                "sh -s",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **({"creationflags": subprocess.DETACHED_PROCESS} if windows else {}),
            )
            stdout, stderr = await process.communicate(_SAMPLER)
    except TimeoutError:
        raise SshProbeError("ssh_timeout", "SSH 采样超时") from None
    except OSError:
        raise SshProbeError("ssh_unavailable", "本机 OpenSSH 客户端无法启动或通信") from None
    finally:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            # 收尾时让管道读到 EOF，避免 Windows 上仅等待退出留下传输对象。
            await process.communicate()

    if process.returncode != 0:
        raise _ssh_error(stderr)
    if len(stdout) > 8192:
        raise SshProbeError("ssh_invalid_data", "SSH 指标响应过大")
    return _parse_sample(stdout)
