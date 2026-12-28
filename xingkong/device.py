"""HDC 设备与截图/点击封装。"""
from __future__ import annotations

import ipaddress
import math
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from .config import (
    DEFAULT_CONNECTION_MODE,
    DEFAULT_KEEP_AWAKE_INTERVAL,
    DEFAULT_SCREEN,
    MAX_CLICK_INTERVAL_MS,
    MAX_KEEP_AWAKE_INTERVAL,
    MAX_WIRELESS_PORT,
    MIN_CLICK_INTERVAL_MS,
    MIN_KEEP_AWAKE_INTERVAL,
    MIN_WIRELESS_PORT,
    SHOTS_DIR,
    STAR_BUNDLE,
    coerce_connection_mode,
    coerce_wireless_port,
    is_valid_wireless_host,
    parse_wireless_port_strict,
)

from .metrics import Anchor, BASE_METRICS, ScreenMetrics

if TYPE_CHECKING:
    from PIL import Image

# 元服务右上角关闭胶囊按钮实测区域 [1130, 164][1265, 286] 中心 (1198, 225) 对应 top-right 比例锚点
STAR_CAPSULE_CLOSE_ANCHOR = Anchor.from_px(1198, 225, BASE_METRICS, corner="top-right")

NEVER_SLEEP_RECOMMENDED_INTERVAL = 300
NEVER_SLEEP_THRESHOLD_SECONDS = 86400  # >= 24 小时视为常亮/永不休眠

_RS_RENDER_RES_RE = re.compile(r"render\s+resolution\s*=\s*(\d+)\s*x\s*(\d+)", re.IGNORECASE)
_RS_PHYSICAL_RES_RE = re.compile(r"physical\s+resolution\s*=\s*(\d+)\s*x\s*(\d+)", re.IGNORECASE)
_RS_ACTIVE_MODE_RE = re.compile(r"activeMode\s*:\s*(\d+)\s*x\s*(\d+)", re.IGNORECASE)
_DMS_DISPLAY_INFO_RE = re.compile(
    r"\[DISPLAY\s+INFO\].*?Width\s*:\s*(\d+).*?Height\s*:\s*(\d+)",
    re.IGNORECASE | re.DOTALL,
)
_DMS_BOUNDS_RE = re.compile(
    r"(?:Phy)?Bounds<L,T,W,H>\s*:\s*-?\d+\s*,\s*-?\d+\s*,\s*(\d+)\s*,\s*(\d+)",
    re.IGNORECASE,
)
_DMS_ACTIVE_MODES_RE = re.compile(
    r"activeModes<id,\s*W,\s*H,\s*RS>\s*:\s*\d+\s*,\s*(\d+)\s*,\s*(\d+)\s*,",
    re.IGNORECASE,
)

_SCREEN_OFF_RE = re.compile(
    r"ScreenOffTime\s*:\s*Timeout\s*=\s*(-?\d+)\s*(ms|s)?\b",
    re.IGNORECASE,
)
_POWER_STATE_RE = re.compile(r"Current\s+State\s*:\s*([A-Za-z_]+)", re.IGNORECASE)
_OFFLINE_KEYWORDS = (
    "unauthorized",
    "unauth",
    "offline",
    "not found",
    "need connect-key",
    "connect failed",
    "device not",
    "no device",
    "permission denied",
)
_VALID_TARGET_MODES = {"USB", "TCP", "UART", "WIFI", "IP", "UNKNOWN"}
_VALID_TARGET_STATES = {
    "connected",
    "offline",
    "unauthorized",
    "unauth",
    "unknown",
    "disconnect",
    "disconnected",
    "ready",
}


class HdcError(RuntimeError):
    def __init__(self, message: str, *, output: str = "") -> None:
        super().__init__(message)
        self.output = output


class HdcTimeoutError(HdcError):
    """HDC 命令执行超时异常（无法确认远端是否已部分执行）。"""


class HdcStoppedError(HdcError):
    """收到用户停止信号后立即中止 HDC 命令抛出的轻量异常。"""


class HdcStatus(str, Enum):
    CONNECTED = "connected"
    NO_DEVICE = "no_device"
    OFFLINE_OR_UNAUTHORIZED = "offline_or_unauthorized"
    HDC_ERROR = "hdc_error"


@dataclass
class HdcCheckResult:
    status: HdcStatus
    ok: bool
    serial: str = ""
    mode: str = ""
    message: str = ""
    detail: str = ""
    targets: list[dict] = field(default_factory=list)


@dataclass
class SleepTimeoutInfo:
    ok: bool
    timeout_seconds: int | None = None
    never_sleep: bool = False
    recommended_interval: int = DEFAULT_KEEP_AWAKE_INTERVAL
    source: str = ""
    raw_value: str = ""
    power_state: str = ""
    message: str = ""


@dataclass
class ScreenSizeInfo:
    ok: bool
    width: int = DEFAULT_SCREEN[0]
    height: int = DEFAULT_SCREEN[1]
    source: str = ""
    raw_value: str = ""
    message: str = ""


@dataclass
class WirelessActionResult:
    ok: bool
    endpoint: str = ""
    message: str = ""
    detail: str = ""


def mask_serial(serial: str | None) -> str:
    """对 USB 序列号或无线调试 `ip:port` / `host:port` 做脱敏，避免日志或档案泄露明文。"""
    raw = "" if serial is None else str(serial).strip()
    if not raw:
        return "未知"
    host_part = raw
    port_suffix = ""
    if ":" in raw:
        maybe_host, maybe_port = raw.rsplit(":", 1)
        if maybe_port.isascii() and maybe_port.isdigit():
            host_part = maybe_host
            port_suffix = f":{maybe_port}"
    # IPv4 掩码隐藏中间两段（例如 192.168.x.y:5555 -> 192.***.***.y:5555）
    try:
        ipaddress.IPv4Address(host_part)
        octets = host_part.split(".")
        return f"{octets[0]}.***.***.{octets[3]}{port_suffix}"
    except ValueError:
        pass
    if port_suffix:
        if len(host_part) <= 6:
            return f"***{port_suffix}"
        return f"{host_part[:3]}***{host_part[-3:]}{port_suffix}"
    if len(raw) <= 6:
        return "***"
    return f"{raw[:3]}***{raw[-3:]}"


def validate_wireless_endpoint(host: object, port: object) -> tuple[str, int]:
    """严格校验无线调试主机与端口，防止命令注入、前导 `-` 参数注入及越界端口。"""
    if not isinstance(host, str) or not host:
        raise ValueError("请输入无线调试 IP 地址或主机名")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in host):
        raise ValueError("无线调试主机地址不能包含空格或控制字符")
    if host.startswith("-"):
        raise ValueError("无线调试主机地址不能以 '-' 开头")
    if not is_valid_wireless_host(host):
        raise ValueError("无线调试主机地址格式无效，仅允许合法 IPv4 地址或主机名")
    parsed_port = parse_wireless_port_strict(port)
    if parsed_port is None:
        raise ValueError(f"无线调试端口无效，必须是 {MIN_WIRELESS_PORT}~{MAX_WIRELESS_PORT} 之间的整数")
    return host, parsed_port


def parse_wireless_endpoint(spec: object) -> tuple[str, int]:
    """严格解析 `HOST:PORT` 字符串，返回 `(host, port)`；非法时抛出 ValueError。"""
    if not isinstance(spec, str) or not spec:
        raise ValueError("无线调试地址不能为空，格式应为 HOST:PORT（如 192.168.x.x:5555）")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in spec):
        raise ValueError("无线调试地址不能包含空格或控制字符")
    if spec.count(":") != 1:
        raise ValueError("无线调试地址格式无效，应为 HOST:PORT（如 192.168.x.x:5555）")
    host, port_str = spec.split(":", 1)
    return validate_wireless_endpoint(host, port_str)


def _valid_screen_dims(w: int, h: int) -> bool:
    return 100 <= w <= 16384 and 100 <= h <= 16384


def _validate_strict_int(value: object, name: str, *, min_val: int, max_val: int) -> int:
    """严格校验整数参数并归一为原生 int，拒绝 bool/None/NaN/Inf/非整数浮点/非数字串/越界与重写 __format__ 的子类。"""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} 必须是整数，当前为：{value!r}")
    if isinstance(value, int):
        val = int(value)
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{name} 必须是整数，当前为：{value!r}")
        val = int(value)
    elif isinstance(value, str):
        if not value or not value.isascii() or not value.isdigit():
            raise ValueError(f"{name} 必须是非负整数，当前为：{value!r}")
        val = int(value)
    else:
        raise ValueError(f"{name} 必须是整数，当前为：{value!r}")
    if not (min_val <= val <= max_val):
        raise ValueError(f"{name} 超出允许范围 [{min_val}, {max_val}]：{val}")
    return int(val)


def build_tap_batch_shell_cmd(x: int, y: int, count: int, interval_ms: int) -> str:
    """构造单次 `hdc shell` 批量连点 POSIX `/bin/sh` 命令（每步合并 stderr、校验退出码并回显完成标记）。

    HarmonyOS toybox `/bin/sh` 实测不支持 `usleep`，支持浮点 `sleep 0.100`。
    """
    ix = _validate_strict_int(x, "x", min_val=0, max_val=16384)
    iy = _validate_strict_int(y, "y", min_val=0, max_val=16384)
    icount = _validate_strict_int(count, "count", min_val=1, max_val=200)
    ims = _validate_strict_int(interval_ms, "interval_ms", min_val=MIN_CLICK_INTERVAL_MS, max_val=MAX_CLICK_INTERVAL_MS)
    if icount == 1:
        return f"uitest uiInput click {ix} {iy} 2>&1 && echo __XK_OK__ || exit 1"
    delay = f"{ims / 1000.0:.3f}"
    return (
        f"i=0; while [ $i -lt {icount} ]; do "
        f"uitest uiInput click {ix} {iy} 2>&1 && echo __XK_OK__ || exit 1; "
        f"i=$((i+1)); "
        f"if [ $i -lt {icount} ]; then sleep {delay} 2>&1 || exit 1; fi; "
        f"done"
    )


def _coerce_fallback_screen(fallback: object) -> tuple[int, int]:
    """安全校验 fallback 屏幕尺寸，拒绝 bool/NaN/Inf/非正/非二元组并回退默认尺寸。"""
    if not isinstance(fallback, (tuple, list)) or len(fallback) != 2:
        return DEFAULT_SCREEN
    fw, fh = fallback
    if isinstance(fw, bool) or isinstance(fh, bool) or fw is None or fh is None:
        return DEFAULT_SCREEN
    try:
        nw, nh = float(fw), float(fh)
        if not (math.isfinite(nw) and math.isfinite(nh)):
            return DEFAULT_SCREEN
        iw, ih = int(round(nw)), int(round(nh))
    except (ValueError, TypeError, OverflowError):
        return DEFAULT_SCREEN
    if not _valid_screen_dims(iw, ih):
        return DEFAULT_SCREEN
    return (iw, ih)


def parse_render_service_screen(
    output: str,
    source: str = "hidumper -s RenderService -a screen",
    fallback: tuple[int, int] = DEFAULT_SCREEN,
) -> ScreenSizeInfo:
    """解析 `hidumper -s RenderService -a screen` 输出中的屏幕分辨率。"""
    text = output or ""
    if "[fail]" in text.lower():
        return ScreenSizeInfo(
            ok=False,
            width=fallback[0],
            height=fallback[1],
            source=source,
            message=f"RenderService 返回失败，已回退 {fallback[0]}x{fallback[1]}",
        )
    for label, pattern in (
        ("render", _RS_RENDER_RES_RE),
        ("physical", _RS_PHYSICAL_RES_RE),
        ("activeMode", _RS_ACTIVE_MODE_RE),
    ):
        m = pattern.search(text)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            if _valid_screen_dims(w, h):
                return ScreenSizeInfo(
                    ok=True,
                    width=w,
                    height=h,
                    source=source,
                    raw_value=f"{label}={w}x{h}",
                    message=f"已检测到屏幕分辨率：{w}×{h}（来源：{source}）",
                )
    return ScreenSizeInfo(
        ok=False,
        width=fallback[0],
        height=fallback[1],
        source=source,
        message=f"未能从 RenderService 输出解析分辨率，已回退 {fallback[0]}x{fallback[1]}",
    )


def parse_display_manager_screen(
    output: str,
    source: str = "hidumper -s DisplayManagerService -a -a",
    fallback: tuple[int, int] = DEFAULT_SCREEN,
) -> ScreenSizeInfo:
    """解析 `hidumper -s DisplayManagerService -a -a` 输出中的屏幕分辨率。"""
    text = output or ""
    if "[fail]" in text.lower():
        return ScreenSizeInfo(
            ok=False,
            width=fallback[0],
            height=fallback[1],
            source=source,
            message=f"DisplayManagerService 返回失败，已回退 {fallback[0]}x{fallback[1]}",
        )
    for label, pattern in (
        ("DISPLAY_INFO", _DMS_DISPLAY_INFO_RE),
        ("Bounds", _DMS_BOUNDS_RE),
        ("activeModes", _DMS_ACTIVE_MODES_RE),
    ):
        m = pattern.search(text)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            if _valid_screen_dims(w, h):
                return ScreenSizeInfo(
                    ok=True,
                    width=w,
                    height=h,
                    source=source,
                    raw_value=f"{label}={w}x{h}",
                    message=f"已检测到屏幕分辨率：{w}×{h}（来源：{source}）",
                )
    return ScreenSizeInfo(
        ok=False,
        width=fallback[0],
        height=fallback[1],
        source=source,
        message=f"未能从 DisplayManagerService 输出解析分辨率，已回退 {fallback[0]}x{fallback[1]}",
    )


def normalize_connection_mode(mode: str, serial: str = "") -> str:
    raw = (mode or "").strip().upper()
    if raw == "USB":
        return "USB"
    if raw in ("TCP", "WIFI", "IP"):
        return "TCP"
    if raw == "UART":
        return "UART"
    if serial and ":" in serial:
        return "TCP"
    return "未知"


def parse_targets_output(output: str) -> list[dict]:
    """解析 `hdc list targets -v` 输出，返回 [{serial, mode, state}]。

    仅接受符合 HDC 目标列表列结构（制表符分隔或 >=4 列，且 mode/state 合法）的行，
    避免把守护进程启动提示或错误日志误解析为设备。
    """
    rows: list[dict] = []
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("["):
            continue
        has_tab = "\t" in raw_line
        parts = re.split(r"\s+", line)
        if len(parts) < 3:
            continue
        if not has_tab and len(parts) < 4:
            continue
        serial, raw_mode, state = parts[0], parts[1], parts[2]
        if serial.endswith(":"):
            continue
        if raw_mode.upper() not in _VALID_TARGET_MODES:
            continue
        if state.lower() not in _VALID_TARGET_STATES:
            continue
        rows.append(
            {
                "serial": serial,
                "mode": normalize_connection_mode(raw_mode, serial),
                "raw_mode": raw_mode,
                "state": state,
            }
        )
    return rows


def format_duration_cn(seconds: int) -> str:
    secs = int(seconds)
    if secs < 60:
        return f"{secs} 秒"
    mins, rem = divmod(secs, 60)
    if rem == 0:
        return f"{secs} 秒（{mins} 分钟）"
    return f"{secs} 秒（{mins} 分 {rem} 秒）"


def compute_keep_awake_interval(timeout_seconds: int | None, never_sleep: bool = False) -> int:
    """根据手机休眠秒数计算安全保活点击间隔（尽量严格小于休眠时间并留出安全余量，且不低于全局下限）。"""
    if never_sleep:
        return NEVER_SLEEP_RECOMMENDED_INTERVAL
    if timeout_seconds is None or timeout_seconds <= 0:
        return DEFAULT_KEEP_AWAKE_INTERVAL
    t = int(timeout_seconds)
    if t <= MIN_KEEP_AWAKE_INTERVAL:
        rec = MIN_KEEP_AWAKE_INTERVAL
    elif t <= 10:
        # 极短超时留出至少 3 秒余量，且不低于全局下限 MIN_KEEP_AWAKE_INTERVAL（3 秒）
        rec = max(MIN_KEEP_AWAKE_INTERVAL, t - 3)
    elif t <= 20:
        rec = max(7, t - 5)          # 15s -> 10s
    elif t <= 45:
        rec = max(15, t - 10)        # 30s -> 20s
    elif t <= 90:
        rec = max(35, t - 15)        # 60s -> 45s
    elif t <= 180:
        rec = max(75, t - 30)        # 120s -> 90s
    else:
        rec = min(NEVER_SLEEP_RECOMMENDED_INTERVAL, max(150, t - 60))  # 300s -> 240s, 600s -> 300s
    return max(MIN_KEEP_AWAKE_INTERVAL, min(MAX_KEEP_AWAKE_INTERVAL, rec))


def parse_screen_off_timeout(output: str, source: str = "") -> SleepTimeoutInfo:
    """解析 HarmonyOS PowerManagerService dump 中的 ScreenOffTime: Timeout=xxxms。"""
    text = output or ""
    state_m = _POWER_STATE_RE.search(text)
    power_state = state_m.group(1).upper() if state_m else ""

    m = _SCREEN_OFF_RE.search(text)
    if not m:
        return SleepTimeoutInfo(
            ok=False,
            timeout_seconds=None,
            never_sleep=False,
            recommended_interval=DEFAULT_KEEP_AWAKE_INTERVAL,
            source=source,
            raw_value="",
            power_state=power_state,
            message=f"未能解析手机休眠时间，已回退默认保活间隔 {DEFAULT_KEEP_AWAKE_INTERVAL} 秒",
        )

    raw_num = int(m.group(1))
    unit = (m.group(2) or "ms").lower()
    raw_value = f"{raw_num}{unit}"

    if raw_num <= 0:
        rec = compute_keep_awake_interval(None, never_sleep=True)
        return SleepTimeoutInfo(
            ok=True,
            timeout_seconds=None,
            never_sleep=True,
            recommended_interval=rec,
            source=source,
            raw_value=raw_value,
            power_state=power_state,
            message=f"检测到手机休眠设置：永不休眠/常亮（{raw_value}），推荐保活间隔 {rec} 秒",
        )

    if unit == "s":
        seconds = raw_num
    else:
        seconds = max(1, int(round(raw_num / 1000.0)))

    if seconds >= NEVER_SLEEP_THRESHOLD_SECONDS:
        rec = compute_keep_awake_interval(seconds, never_sleep=True)
        return SleepTimeoutInfo(
            ok=True,
            timeout_seconds=seconds,
            never_sleep=True,
            recommended_interval=rec,
            source=source,
            raw_value=raw_value,
            power_state=power_state,
            message=f"检测到手机休眠设置：常亮/超长休眠（≥24 小时），推荐保活间隔 {rec} 秒",
        )

    rec = compute_keep_awake_interval(seconds, never_sleep=False)
    if seconds <= MIN_KEEP_AWAKE_INTERVAL:
        msg = (
            f"手机当前休眠时间过短（{format_duration_cn(seconds)}），"
            f"推荐保活间隔已按最低下限设为 {rec} 秒，建议调长系统休眠时间"
        )
    else:
        msg = f"手机当前休眠时间：{format_duration_cn(seconds)}，推荐保活间隔：{rec} 秒"
    return SleepTimeoutInfo(
        ok=True,
        timeout_seconds=seconds,
        never_sleep=False,
        recommended_interval=rec,
        source=source,
        raw_value=raw_value,
        power_state=power_state,
        message=msg,
    )


class HdcDevice:
    def __init__(
        self,
        hdc_path: str | Path,
        target: str = "",
        timeout: float = 15.0,
        *,
        connection_mode: str = DEFAULT_CONNECTION_MODE,
        wireless_host: str = "",
        wireless_port: int = 0,
        stop_event: threading.Event | None = None,
    ):
        self.hdc = "" if hdc_path is None else str(hdc_path).strip()
        self.target = "" if target is None else str(target).strip()
        self.timeout = timeout
        self.connection_mode = coerce_connection_mode(connection_mode, DEFAULT_CONNECTION_MODE)
        raw_host = "" if wireless_host is None else str(wireless_host)
        self.wireless_host = raw_host if is_valid_wireless_host(raw_host) else ""
        self.wireless_port = coerce_wireless_port(wireless_port, default=0)
        self.stop_event: threading.Event | None = stop_event
        self._thread_local = threading.local()
        self.last_shot_path: Path | None = None

    def set_stop_event(self, stop_event: threading.Event | None) -> None:
        """绑定或解绑可中断停止事件（用于秒级响应停止指令）。"""
        self.stop_event = stop_event

    @contextmanager
    def _use_stop_event(self, stop_event: threading.Event | None):
        """在当前线程作用域内透传局部 stop_event 至底层 _exec，兼容既有 _run/click 签名。"""
        if stop_event is None:
            yield
            return
        prev = getattr(self._thread_local, "stop_event", None)
        self._thread_local.stop_event = stop_event
        try:
            yield
        finally:
            self._thread_local.stop_event = prev

    def _effective_stop_event(self, stop_event: threading.Event | None = None) -> threading.Event | None:
        if stop_event is not None:
            return stop_event
        scoped = getattr(self._thread_local, "stop_event", None)
        return scoped if scoped is not None else self.stop_event

    def _resolve_connection_opts(
        self,
        connection_mode: str | None = None,
        wireless_host: str | None = None,
        wireless_port: int | None = None,
    ) -> tuple[str, str, int, str]:
        mode = coerce_connection_mode(
            self.connection_mode if connection_mode is None else connection_mode,
            DEFAULT_CONNECTION_MODE,
        )
        raw_host = self.wireless_host if wireless_host is None else ("" if wireless_host is None else str(wireless_host))
        host = raw_host if is_valid_wireless_host(raw_host) else ""
        port = coerce_wireless_port(self.wireless_port if wireless_port is None else wireless_port, default=0)
        endpoint = f"{host}:{port}" if host and MIN_WIRELESS_PORT <= port <= MAX_WIRELESS_PORT else ""
        return mode, host, port, endpoint

    # ---------- 进程与设备 ----------
    def _base(self) -> list[str]:
        cmd = [self.hdc]
        if self.target:
            cmd += ["-t", self.target]
        return cmd

    @staticmethod
    def _sanitize_cmd_for_log(cmd: list[str]) -> str:
        """脱敏命令行参数中的设备序列号与无线调试地址，杜绝日志泄露明文。"""
        args = list(cmd[1:]) if len(cmd) > 1 else list(cmd)
        out: list[str] = []
        i = 0
        while i < len(args):
            tok = str(args[i])
            if tok in ("-t", "tconn") and i + 1 < len(args):
                out.append(tok)
                out.append(mask_serial(str(args[i + 1])))
                i += 2
                continue
            out.append(tok)
            i += 1
        return " ".join(out)

    @staticmethod
    def _terminate_process(proc: subprocess.Popen) -> None:
        """安全终止并回收子进程及管道，防止孤儿进程或句柄泄漏。"""
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=0.35)
                    except subprocess.TimeoutExpired:
                        pass
            try:
                proc.communicate(timeout=0.2)
            except (subprocess.TimeoutExpired, OSError, ValueError):
                pass
        except OSError:
            pass
        finally:
            for stream in (proc.stdout, proc.stderr, proc.stdin):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def _exec(
        self,
        cmd: list[str],
        timeout: float,
        binary: bool = False,
        *,
        stop_event: threading.Event | None = None,
    ) -> tuple[int, str | bytes, str | bytes]:
        active_stop = self._effective_stop_event(stop_event)
        if active_stop is not None and active_stop.is_set():
            raise HdcStoppedError("收到停止指令，已立即中止 HDC 命令")
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise HdcError(f"无法执行 HDC：{exc}") from exc

        eff_timeout = max(0.05, float(timeout))
        deadline = time.monotonic() + eff_timeout
        out_b = b""
        err_b = b""
        try:
            while True:
                if active_stop is not None and active_stop.is_set():
                    self._terminate_process(proc)
                    raise HdcStoppedError("收到停止指令，已立即中止 HDC 命令")
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    self._terminate_process(proc)
                    raise HdcTimeoutError(f"HDC 命令超时：{self._sanitize_cmd_for_log(cmd)}")
                step = min(0.1, remaining)
                try:
                    out_b, err_b = proc.communicate(timeout=step)
                    break
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            self._terminate_process(proc)
            raise

        out_b = out_b or b""
        err_b = err_b or b""
        out = out_b if binary else out_b.decode("utf-8", errors="replace")
        err = err_b if binary else err_b.decode("utf-8", errors="replace")
        return int(proc.returncode if proc.returncode is not None else 0), out, err

    def _run_raw(
        self,
        args: list[str],
        timeout: float | None = None,
        binary: bool = False,
        *,
        stop_event: threading.Event | None = None,
    ):
        cmd = [self.hdc] + args
        if stop_event is not None:
            rc, out, err = self._exec(cmd, timeout=timeout or self.timeout, binary=binary, stop_event=stop_event)
        else:
            rc, out, err = self._exec(cmd, timeout=timeout or self.timeout, binary=binary)
        if rc != 0:
            if isinstance(out, str):
                combined = "\n".join(p for p in (out, err) if p).strip()
                msg = (err or out).strip()
            else:
                err_s = err.decode("utf-8", "replace")
                combined = err_s.strip()
                msg = combined
            raise HdcError(msg or f"HDC 命令失败（退出码 {rc}）", output=combined)
        return out

    def _run(
        self,
        args: list[str],
        timeout: float | None = None,
        binary: bool = False,
        *,
        stop_event: threading.Event | None = None,
    ):
        cmd = self._base() + args
        if stop_event is not None:
            rc, out, err = self._exec(cmd, timeout=timeout or self.timeout, binary=binary, stop_event=stop_event)
        else:
            rc, out, err = self._exec(cmd, timeout=timeout or self.timeout, binary=binary)
        if rc != 0:
            if isinstance(out, str):
                combined = "\n".join(p for p in (out, err) if p).strip()
                msg = (err or out).strip()
            else:
                err_s = err.decode("utf-8", "replace")
                combined = err_s.strip()
                msg = combined
            raise HdcError(msg or f"HDC 命令失败（退出码 {rc}）", output=combined)
        return out

    def connect_wireless(self, host: str, port: int, timeout: float = 10.0) -> WirelessActionResult:
        """通过 `hdc tconn host:port` 建立无线调试连接（同时校验 rc 与 `[Fail]`/`Connect OK` 输出）。"""
        try:
            clean_host, clean_port = validate_wireless_endpoint(host, port)
        except ValueError as exc:
            return WirelessActionResult(ok=False, endpoint="", message=str(exc), detail=str(exc))

        endpoint = f"{clean_host}:{clean_port}"
        try:
            self.ensure_hdc()
        except HdcStoppedError:
            raise
        except HdcError as exc:
            return WirelessActionResult(
                ok=False,
                endpoint=endpoint,
                message="HDC 执行异常：找不到 hdc.exe",
                detail=str(exc),
            )

        try:
            rc, out, err = self._exec([self.hdc, "tconn", endpoint], timeout=timeout)
        except HdcStoppedError:
            raise
        except HdcError as exc:
            return WirelessActionResult(
                ok=False,
                endpoint=endpoint,
                message="无线连接超时或 HDC 执行异常",
                detail=str(exc),
            )

        out_str = out if isinstance(out, str) else out.decode("utf-8", errors="replace")
        err_str = err if isinstance(err, str) else err.decode("utf-8", errors="replace")
        combined = "\n".join(p.strip() for p in (err_str, out_str) if p.strip()).strip()
        low = combined.lower()

        if rc != 0 or "[fail]" in low:
            if "createconnect" in low:
                msg = "无线连接失败：地址格式不被 HDC 接受"
            else:
                msg = "无线连接失败：目标不可达或手机未开启无线调试"
            return WirelessActionResult(
                ok=False,
                endpoint=endpoint,
                message=msg,
                detail=combined or f"退出码 {rc}",
            )

        if "connect ok" in low:
            return WirelessActionResult(
                ok=True,
                endpoint=endpoint,
                message=f"无线调试已连接（{mask_serial(endpoint)}）",
                detail=combined,
            )
        if "target is connected" in low or "repeat operation" in low:
            return WirelessActionResult(
                ok=True,
                endpoint=endpoint,
                message=f"无线调试已处于连接状态（{mask_serial(endpoint)}）",
                detail=combined,
            )

        return WirelessActionResult(
            ok=False,
            endpoint=endpoint,
            message="无线连接未确认成功，请检查手机无线调试状态与网络",
            detail=combined or f"退出码 {rc}",
        )

    def disconnect_wireless(self, host: str, port: int, timeout: float = 8.0) -> WirelessActionResult:
        """通过 `hdc tconn host:port -remove` 断开无线调试连接，不影响既有 USB 连接。"""
        try:
            clean_host, clean_port = validate_wireless_endpoint(host, port)
        except ValueError as exc:
            return WirelessActionResult(ok=False, endpoint="", message=str(exc), detail=str(exc))

        endpoint = f"{clean_host}:{clean_port}"
        try:
            self.ensure_hdc()
        except HdcStoppedError:
            raise
        except HdcError as exc:
            return WirelessActionResult(
                ok=False,
                endpoint=endpoint,
                message="HDC 执行异常：找不到 hdc.exe",
                detail=str(exc),
            )

        try:
            rc, out, err = self._exec([self.hdc, "tconn", endpoint, "-remove"], timeout=timeout)
        except HdcStoppedError:
            raise
        except HdcError as exc:
            return WirelessActionResult(
                ok=False,
                endpoint=endpoint,
                message="断开无线调试超时或 HDC 执行异常",
                detail=str(exc),
            )

        out_str = out if isinstance(out, str) else out.decode("utf-8", errors="replace")
        err_str = err if isinstance(err, str) else err.decode("utf-8", errors="replace")
        combined = "\n".join(p.strip() for p in (err_str, out_str) if p.strip()).strip()
        low = combined.lower()

        if rc != 0 or "[fail]" in low:
            if "no target" in low:
                msg = f"无线设备未连接或已断开（{mask_serial(endpoint)}）"
            else:
                msg = "断开无线调试失败"
            return WirelessActionResult(
                ok=False,
                endpoint=endpoint,
                message=msg,
                detail=combined or f"退出码 {rc}",
            )

        if self.target == endpoint:
            self.target = ""
        return WirelessActionResult(
            ok=True,
            endpoint=endpoint,
            message=f"已断开无线调试（{mask_serial(endpoint)}）",
            detail=combined or "tconn -remove 完成",
        )

    def list_targets(self) -> list[dict]:
        """返回 [{serial, mode, state}]。"""
        try:
            out = self._run_raw(["list", "targets", "-v"], timeout=10)
        except HdcStoppedError:
            raise
        except HdcError:
            return []
        return parse_targets_output(out)

    def _list_targets_checked(self, timeout: float = 4.0) -> tuple[list[dict] | None, str, str, HdcCheckResult | None]:
        """执行 `hdc list targets -v` 并校验错误与空列表；异常时返回 HdcCheckResult。"""
        try:
            rc, out, err = self._exec([self.hdc, "list", "targets", "-v"], timeout=timeout)
        except HdcStoppedError:
            raise
        except HdcError as exc:
            return (
                None,
                "",
                "",
                HdcCheckResult(
                    status=HdcStatus.HDC_ERROR,
                    ok=False,
                    message="HDC 执行异常：检测超时或无法运行",
                    detail=str(exc),
                ),
            )

        out_str = out if isinstance(out, str) else out.decode("utf-8", errors="replace")
        err_str = err if isinstance(err, str) else err.decode("utf-8", errors="replace")
        combined = "\n".join(p.strip() for p in (err_str, out_str) if p.strip()).strip()
        if rc != 0 or "[fail]" in combined.lower():
            return (
                None,
                out_str,
                combined,
                HdcCheckResult(
                    status=HdcStatus.HDC_ERROR,
                    ok=False,
                    message="HDC 执行异常：服务无响应或命令失败",
                    detail=combined or f"退出码 {rc}",
                ),
            )

        rows = parse_targets_output(out_str)
        if not rows:
            non_empty = [ln.strip() for ln in out_str.splitlines() if ln.strip()]
            is_empty_output = not non_empty or all(ln.lower() == "[empty]" for ln in non_empty)
            if not is_empty_output:
                return (
                    None,
                    out_str,
                    combined,
                    HdcCheckResult(
                        status=HdcStatus.HDC_ERROR,
                        ok=False,
                        message="HDC 执行异常：无法解析设备列表输出",
                        detail=combined,
                        targets=[],
                    ),
                )
        return rows, out_str, combined, None

    def check_connection(
        self,
        prefer: str = "",
        timeout: float = 4.0,
        *,
        connection_mode: str | None = None,
        wireless_host: str | None = None,
        wireless_port: int | None = None,
        auto_connect: bool = False,
    ) -> HdcCheckResult:
        """结构化检测 HDC 连接状态（支持 auto / usb / wireless 三模式，区分正常/无设备/离线未授权/HDC 异常）。"""
        try:
            self.ensure_hdc()
        except HdcStoppedError:
            raise
        except HdcError as exc:
            return HdcCheckResult(
                status=HdcStatus.HDC_ERROR,
                ok=False,
                message="HDC 执行异常：找不到 hdc.exe",
                detail=str(exc),
            )

        mode_opt, w_host, w_port, wireless_ep = self._resolve_connection_opts(
            connection_mode=connection_mode,
            wireless_host=wireless_host,
            wireless_port=wireless_port,
        )
        rows, out_str, _combined, err_res = self._list_targets_checked(timeout=timeout)
        if err_res is not None or rows is None:
            return err_res or HdcCheckResult(
                status=HdcStatus.HDC_ERROR,
                ok=False,
                message="HDC 执行异常",
            )

        target_prefer = (prefer or self.target).strip()
        candidates: list[dict] = []

        if mode_opt == "wireless":
            desired_ep = wireless_ep
            if not desired_ep and target_prefer:
                try:
                    dh, dp = parse_wireless_endpoint(target_prefer)
                    desired_ep = f"{dh}:{dp}"
                    w_host, w_port = dh, dp
                except ValueError:
                    desired_ep = ""

            tcp_rows = [r for r in rows if r["mode"] == "TCP"]
            if desired_ep:
                matched_connected = [
                    r for r in tcp_rows if r["serial"] == desired_ep and r["state"].lower() == "connected"
                ]
                if not matched_connected and auto_connect and w_host and w_port:
                    conn_res = self.connect_wireless(w_host, w_port, timeout=max(timeout, 8.0))
                    if not conn_res.ok:
                        return HdcCheckResult(
                            status=HdcStatus.NO_DEVICE,
                            ok=False,
                            serial=desired_ep,
                            mode="TCP",
                            message=conn_res.message,
                            detail=conn_res.detail,
                            targets=rows,
                        )
                    rows2, _out2, _comb2, err_res2 = self._list_targets_checked(timeout=timeout)
                    if err_res2 is not None or rows2 is None:
                        return err_res2 or HdcCheckResult(
                            status=HdcStatus.HDC_ERROR,
                            ok=False,
                            serial=desired_ep,
                            mode="TCP",
                            message="HDC 执行异常：无线建连后无法刷新设备列表",
                        )
                    rows = rows2
                    tcp_rows = [r for r in rows if r["mode"] == "TCP"]

                matched = [r for r in tcp_rows if r["serial"] == desired_ep]
                if not matched:
                    return HdcCheckResult(
                        status=HdcStatus.NO_DEVICE,
                        ok=False,
                        serial=desired_ep,
                        mode="TCP",
                        message=f"未连接到无线设备：{mask_serial(desired_ep)}（请点击「连接无线」或在手机开启无线调试）",
                        detail=f"当前可见设备：{len(rows)} 台",
                        targets=rows,
                    )
                chosen = matched[0]
                if chosen["state"].lower() != "connected":
                    if "unauth" in chosen["state"].lower():
                        msg = "无线设备未授权：请解锁手机并在弹窗点击「允许」"
                    else:
                        msg = f"无线设备离线（{chosen['state']}）：请检查手机无线调试开关并点击「连接无线」"
                    return HdcCheckResult(
                        status=HdcStatus.OFFLINE_OR_UNAUTHORIZED,
                        ok=False,
                        serial=chosen["serial"],
                        mode=chosen["mode"],
                        message=msg,
                        detail=f"{mask_serial(chosen['serial'])} ({chosen['mode']}, {chosen['state']})",
                        targets=rows,
                    )
                candidates = [chosen]
            else:
                connected_tcp = [r for r in tcp_rows if r["state"].lower() == "connected"]
                if connected_tcp:
                    candidates = connected_tcp
                elif tcp_rows:
                    first = tcp_rows[0]
                    if "unauth" in first["state"].lower():
                        msg = "无线设备未授权：请解锁手机并在弹窗点击「允许」"
                    else:
                        msg = f"无线设备离线（{first['state']}）：请检查手机无线调试开关并重新连接"
                    return HdcCheckResult(
                        status=HdcStatus.OFFLINE_OR_UNAUTHORIZED,
                        ok=False,
                        serial=first["serial"],
                        mode=first["mode"],
                        message=msg,
                        detail=f"{mask_serial(first['serial'])} ({first['mode']}, {first['state']})",
                        targets=rows,
                    )
                else:
                    usb_online = [r for r in rows if r["mode"] == "USB" and r["state"].lower() == "connected"]
                    if usb_online:
                        msg = "当前为无线调试模式，未检测到已连接的无线设备（检测到 USB 设备在线，请填写 IP/端口并点击「连接无线」或切换为「USB/自动」）"
                    else:
                        msg = "未检测到已连接的无线调试设备：请填写 IP 与端口并点击「连接无线」"
                    return HdcCheckResult(
                        status=HdcStatus.NO_DEVICE,
                        ok=False,
                        mode="TCP",
                        message=msg,
                        detail=out_str.strip() or "[Empty]",
                        targets=rows,
                    )

        elif mode_opt == "usb":
            usb_rows = [r for r in rows if r["mode"] == "USB"]
            tcp_connected = [r for r in rows if r["mode"] == "TCP" and r["state"].lower() == "connected"]
            if target_prefer:
                matched_usb = [r for r in usb_rows if r["serial"] == target_prefer]
                if not matched_usb:
                    is_tcp_target = any(r["serial"] == target_prefer and r["mode"] == "TCP" for r in rows)
                    if is_tcp_target:
                        msg = "当前为仅 USB 模式，指定目标为无线设备，请切换为「无线调试」或「自动」模式"
                    else:
                        msg = f"未检测到指定 USB 设备：{mask_serial(target_prefer)}"
                    return HdcCheckResult(
                        status=HdcStatus.NO_DEVICE,
                        ok=False,
                        serial=target_prefer,
                        mode="USB",
                        message=msg,
                        detail=f"当前可见 USB 设备：{len(usb_rows)} 台",
                        targets=rows,
                    )
                chosen = matched_usb[0]
                if chosen["state"].lower() != "connected":
                    if "unauth" in chosen["state"].lower():
                        msg = "USB 设备未授权：请解锁手机并在弹窗点击「允许」"
                    else:
                        msg = f"USB 设备离线（{chosen['state']}）：请检查数据线并解锁手机"
                    return HdcCheckResult(
                        status=HdcStatus.OFFLINE_OR_UNAUTHORIZED,
                        ok=False,
                        serial=chosen["serial"],
                        mode=chosen["mode"],
                        message=msg,
                        detail=f"{mask_serial(chosen['serial'])} ({chosen['mode']}, {chosen['state']})",
                        targets=rows,
                    )
                candidates = [chosen]
            else:
                if not usb_rows:
                    if tcp_connected:
                        msg = "当前为仅 USB 模式，未检测到 USB 设备（检测到已连接的无线设备，可切换为「无线调试」或「自动」模式）"
                    else:
                        msg = "未检测到 USB 设备：请检查 USB 数据线连接"
                    return HdcCheckResult(
                        status=HdcStatus.NO_DEVICE,
                        ok=False,
                        mode="USB",
                        message=msg,
                        detail=out_str.strip() or "[Empty]",
                        targets=rows,
                    )
                connected_usb = [r for r in usb_rows if r["state"].lower() == "connected"]
                if not connected_usb:
                    unauth = [r for r in usb_rows if "unauth" in r["state"].lower()]
                    first = unauth[0] if unauth else usb_rows[0]
                    if unauth:
                        msg = "USB 设备未授权：请解锁手机并在弹窗点击「允许」"
                    else:
                        msg = f"USB 设备离线（{first['state']}）：请检查数据线并解锁手机"
                    return HdcCheckResult(
                        status=HdcStatus.OFFLINE_OR_UNAUTHORIZED,
                        ok=False,
                        serial=first["serial"],
                        mode=first["mode"],
                        message=msg,
                        detail=f"{mask_serial(first['serial'])} ({first['mode']}, {first['state']})",
                        targets=rows,
                    )
                candidates = connected_usb

        else:
            # auto 模式：优先 USB Connected，无可用 USB 时自动使用已连接的 TCP 无线设备
            if not rows:
                if auto_connect and wireless_ep and w_host and w_port:
                    conn_res = self.connect_wireless(w_host, w_port, timeout=max(timeout, 8.0))
                    if conn_res.ok:
                        rows2, out2, _comb2, err_res2 = self._list_targets_checked(timeout=timeout)
                        if err_res2 is None and rows2 is not None:
                            rows, out_str = rows2, out2
                if not rows:
                    return HdcCheckResult(
                        status=HdcStatus.NO_DEVICE,
                        ok=False,
                        serial=target_prefer,
                        message="未检测到设备：请检查 USB 数据线或无线调试",
                        detail=out_str.strip() or "[Empty]",
                        targets=[],
                    )

            if target_prefer:
                matched = [r for r in rows if r["serial"] == target_prefer]
                if not matched:
                    shown_prefer = mask_serial(target_prefer) if ":" in target_prefer else target_prefer
                    return HdcCheckResult(
                        status=HdcStatus.NO_DEVICE,
                        ok=False,
                        serial=target_prefer,
                        message=f"未检测到指定设备：{shown_prefer}（当前可见 {len(rows)} 台其他设备）",
                        detail=f"可见设备：{', '.join(mask_serial(r['serial']) for r in rows)}",
                        targets=rows,
                    )
                chosen = matched[0]
                state_low = chosen["state"].lower()
                if state_low != "connected":
                    if "unauth" in state_low:
                        msg = "设备未授权：请解锁手机并在弹窗点击「允许」"
                    else:
                        msg = f"设备离线（{chosen['state']}）：请检查连接并解锁手机"
                    return HdcCheckResult(
                        status=HdcStatus.OFFLINE_OR_UNAUTHORIZED,
                        ok=False,
                        serial=chosen["serial"],
                        mode=chosen["mode"],
                        message=msg,
                        detail=f"{mask_serial(chosen['serial'])} ({chosen['mode']}, {chosen['state']})",
                        targets=rows,
                    )
                candidates = [chosen]
            else:
                connected = [r for r in rows if r["state"].lower() == "connected"]
                if not connected and auto_connect and wireless_ep and w_host and w_port:
                    conn_res = self.connect_wireless(w_host, w_port, timeout=max(timeout, 8.0))
                    if conn_res.ok:
                        rows2, _out2, _comb2, err_res2 = self._list_targets_checked(timeout=timeout)
                        if err_res2 is None and rows2 is not None:
                            rows = rows2
                            connected = [r for r in rows if r["state"].lower() == "connected"]
                if not connected:
                    unauth = [r for r in rows if "unauth" in r["state"].lower()]
                    first = unauth[0] if unauth else rows[0]
                    if unauth:
                        msg = "设备未授权：请解锁手机并在弹窗点击「允许」"
                    else:
                        msg = f"设备离线（{first['state']}）：请检查连接并解锁手机"
                    return HdcCheckResult(
                        status=HdcStatus.OFFLINE_OR_UNAUTHORIZED,
                        ok=False,
                        serial=first["serial"],
                        mode=first["mode"],
                        message=msg,
                        detail=f"{mask_serial(first['serial'])} ({first['mode']}, {first['state']})",
                        targets=rows,
                    )
                connected.sort(
                    key=lambda r: (
                        0 if r["mode"] == "USB" else 1,
                        0 if wireless_ep and r["serial"] == wireless_ep else 1,
                    )
                )
                candidates = connected

        # 轻量 shell 通讯验证（多台 Connected 且未指定设备时，首台失败可顺延尝试下一台）
        failures: list[HdcCheckResult] = []
        for idx, cand in enumerate(candidates):
            serial = cand["serial"]
            mode = cand["mode"]
            try:
                s_rc, s_out, s_err = self._exec(
                    [self.hdc, "-t", serial, "shell", "echo", "xk_ok"],
                    timeout=timeout,
                )
            except HdcStoppedError:
                raise
            except HdcError as exc:
                failures.append(
                    HdcCheckResult(
                        status=HdcStatus.HDC_ERROR,
                        ok=False,
                        serial=serial,
                        mode=mode,
                        message="HDC 执行异常：设备通讯检测超时",
                        detail=str(exc),
                        targets=rows,
                    )
                )
                continue

            s_out_str = s_out if isinstance(s_out, str) else s_out.decode("utf-8", errors="replace")
            s_err_str = s_err if isinstance(s_err, str) else s_err.decode("utf-8", errors="replace")
            s_combined = "\n".join(p.strip() for p in (s_err_str, s_out_str) if p.strip()).strip()
            shell_ok = (
                s_rc == 0
                and "[fail]" not in s_combined.lower()
                and any(line.strip() == "xk_ok" for line in s_out_str.splitlines())
            )
            if shell_ok:
                if not target_prefer and len(candidates) > 1:
                    if idx > 0:
                        detail = (
                            f"共检测到 {len(rows)} 台设备（{len(candidates)} 台在线），"
                            f"前 {idx} 台探活失败，已自动顺延选用 {mask_serial(serial)}（{mode}）且通讯正常"
                        )
                    else:
                        detail = (
                            f"共检测到 {len(rows)} 台设备（{len(candidates)} 台在线），"
                            f"已优先选用 {mask_serial(serial)}（{mode}）且通讯正常"
                        )
                else:
                    detail = f"设备 {mask_serial(serial)} 通讯正常"
                return HdcCheckResult(
                    status=HdcStatus.CONNECTED,
                    ok=True,
                    serial=serial,
                    mode=mode,
                    message=f"已连接（{mode}）",
                    detail=detail,
                    targets=rows,
                )

            low_err = s_combined.lower()
            if any(k in low_err for k in _OFFLINE_KEYWORDS):
                failures.append(
                    HdcCheckResult(
                        status=HdcStatus.OFFLINE_OR_UNAUTHORIZED,
                        ok=False,
                        serial=serial,
                        mode=mode,
                        message="设备离线或未授权：轻量通讯失败，请解锁手机并确认调试授权",
                        detail=s_combined or f"退出码 {s_rc}",
                        targets=rows,
                    )
                )
            else:
                failures.append(
                    HdcCheckResult(
                        status=HdcStatus.HDC_ERROR,
                        ok=False,
                        serial=serial,
                        mode=mode,
                        message="HDC 执行异常：shell 通讯验证失败",
                        detail=s_combined or f"退出码 {s_rc}",
                        targets=rows,
                    )
                )

        # 所有候选设备均探活失败：优先返回离线/未授权，其次返回首个 HDC 错误
        for fail in failures:
            if fail.status == HdcStatus.OFFLINE_OR_UNAUTHORIZED:
                return fail
        return failures[0]

    def get_sleep_timeout(
        self,
        prefer: str = "",
        timeout: float = 5.0,
        *,
        verified_serial: str = "",
    ) -> SleepTimeoutInfo:
        """只读探测手机系统屏幕休眠时间，并计算推荐保活点击间隔。"""
        serial = verified_serial.strip()
        if serial:
            try:
                self.ensure_hdc()
            except HdcStoppedError:
                raise
            except HdcError as exc:
                return SleepTimeoutInfo(
                    ok=False,
                    timeout_seconds=None,
                    never_sleep=False,
                    recommended_interval=DEFAULT_KEEP_AWAKE_INTERVAL,
                    message=f"未能读取手机休眠时间（{exc}），已回退默认 {DEFAULT_KEEP_AWAKE_INTERVAL} 秒",
                )
        else:
            conn = self.check_connection(prefer=prefer, timeout=min(timeout, 4.0))
            if not conn.ok or not conn.serial:
                return SleepTimeoutInfo(
                    ok=False,
                    timeout_seconds=None,
                    never_sleep=False,
                    recommended_interval=DEFAULT_KEEP_AWAKE_INTERVAL,
                    message=f"未能读取手机休眠时间（{conn.message}），已回退默认 {DEFAULT_KEEP_AWAKE_INTERVAL} 秒",
                )
            serial = conn.serial

        probes = [
            ("hidumper -s 3301 -a -s", ["-t", serial, "shell", "hidumper", "-s", "3301", "-a", "-s"]),
            (
                "hidumper -s PowerManagerService -a -s",
                ["-t", serial, "shell", "hidumper", "-s", "PowerManagerService", "-a", "-s"],
            ),
        ]
        last_error = ""
        for source, args in probes:
            try:
                rc, out, err = self._exec([self.hdc] + args, timeout=timeout)
            except HdcStoppedError:
                raise
            except HdcError as exc:
                last_error = str(exc)
                continue
            out_str = out if isinstance(out, str) else out.decode("utf-8", errors="replace")
            err_str = err if isinstance(err, str) else err.decode("utf-8", errors="replace")
            combined = "\n".join(p.strip() for p in (err_str, out_str) if p.strip()).strip()
            if rc != 0 or "[fail]" in combined.lower():
                last_error = combined or f"退出码 {rc}"
                continue
            info = parse_screen_off_timeout(out_str, source=source)
            if info.ok:
                return info
            last_error = "输出中未包含 ScreenOffTime 字段"

        reason = f"（{last_error}）" if last_error else ""
        return SleepTimeoutInfo(
            ok=False,
            timeout_seconds=None,
            never_sleep=False,
            recommended_interval=DEFAULT_KEEP_AWAKE_INTERVAL,
            message=f"读取手机休眠时间失败{reason}，已回退默认 {DEFAULT_KEEP_AWAKE_INTERVAL} 秒",
        )

    def get_screen_size(
        self,
        prefer: str = "",
        timeout: float = 5.0,
        *,
        verified_serial: str = "",
        fallback: tuple[int, int] = DEFAULT_SCREEN,
    ) -> ScreenSizeInfo:
        """启动预检读取手机物理/渲染分辨率：优先 RenderService，失败回退 DMS，再回退档案/默认值。"""
        fb = _coerce_fallback_screen(fallback)

        serial = verified_serial.strip()
        if serial:
            try:
                self.ensure_hdc()
            except HdcStoppedError:
                raise
            except HdcError as exc:
                return ScreenSizeInfo(
                    ok=False,
                    width=fb[0],
                    height=fb[1],
                    source="fallback",
                    message=f"未能读取屏幕分辨率（{exc}），已回退 {fb[0]}×{fb[1]}",
                )
        else:
            conn = self.check_connection(prefer=prefer, timeout=min(timeout, 4.0))
            if not conn.ok or not conn.serial:
                return ScreenSizeInfo(
                    ok=False,
                    width=fb[0],
                    height=fb[1],
                    source="fallback",
                    message=f"未能读取屏幕分辨率（{conn.message}），已回退 {fb[0]}×{fb[1]}",
                )
            serial = conn.serial

        probes = [
            (
                "hidumper -s RenderService -a screen",
                ["-t", serial, "shell", "hidumper", "-s", "RenderService", "-a", "screen"],
                parse_render_service_screen,
            ),
            (
                "hidumper -s DisplayManagerService -a -a",
                ["-t", serial, "shell", "hidumper", "-s", "DisplayManagerService", "-a", "-a"],
                parse_display_manager_screen,
            ),
        ]
        last_error = ""
        for source, args, parser in probes:
            try:
                rc, out, err = self._exec([self.hdc] + args, timeout=timeout)
            except HdcStoppedError:
                raise
            except HdcError as exc:
                last_error = str(exc)
                continue
            out_str = out if isinstance(out, str) else out.decode("utf-8", errors="replace")
            err_str = err if isinstance(err, str) else err.decode("utf-8", errors="replace")
            combined = "\n".join(p.strip() for p in (err_str, out_str) if p.strip()).strip()
            if rc != 0 or "[fail]" in combined.lower():
                last_error = combined or f"退出码 {rc}"
                continue
            info = parser(out_str, source=source, fallback=fb)
            if info.ok:
                return info
            last_error = info.message

        reason = f"（{last_error}）" if last_error else ""
        return ScreenSizeInfo(
            ok=False,
            width=fb[0],
            height=fb[1],
            source="fallback",
            message=f"读取屏幕分辨率失败{reason}，已回退档案/默认值 {fb[0]}×{fb[1]}",
        )

    def pick_device(
        self,
        prefer: str = "",
        *,
        connection_mode: str | None = None,
        wireless_host: str | None = None,
        wireless_port: int | None = None,
        auto_connect: bool = False,
        timeout: float = 5.0,
    ) -> str:
        """按连接模式（auto / usb / wireless）选择可用设备并设置 `self.target`；失败抛出 HdcError。"""
        res = self.check_connection(
            prefer=prefer,
            timeout=timeout,
            connection_mode=connection_mode,
            wireless_host=wireless_host,
            wireless_port=wireless_port,
            auto_connect=auto_connect,
        )
        if not res.ok or not res.serial:
            detail = f"（{res.detail}）" if res.detail and res.detail not in res.message else ""
            raise HdcError(f"{res.message}{detail}")
        self.target = res.serial
        return self.target

    def connect(
        self,
        prefer: str = "",
        *,
        connection_mode: str | None = None,
        wireless_host: str | None = None,
        wireless_port: int | None = None,
        auto_connect: bool = True,
    ) -> str:
        """选择一个可用的 USB/TCP 目标（wireless/auto 配置了无线地址时允许自动 `tconn` 建连）。"""
        return self.pick_device(
            prefer=prefer,
            connection_mode=connection_mode,
            wireless_host=wireless_host,
            wireless_port=wireless_port,
            auto_connect=auto_connect,
        )

    # ---------- 输入 ----------
    def click(self, x: int, y: int, *, stop_event: threading.Event | None = None) -> None:
        ix = _validate_strict_int(x, "x", min_val=0, max_val=16384)
        iy = _validate_strict_int(y, "y", min_val=0, max_val=16384)
        if stop_event is not None:
            self._run(["shell", "uitest", "uiInput", "click", str(ix), str(iy)], timeout=8, stop_event=stop_event)
        else:
            self._run(["shell", "uitest", "uiInput", "click", str(ix), str(iy)], timeout=8)

    def tap(self, x: int, y: int, *, stop_event: threading.Event | None = None) -> None:
        """click() 语义别名。"""
        if stop_event is not None:
            self.click(x, y, stop_event=stop_event)
        else:
            self.click(x, y)

    def _interruptible_sleep(self, seconds: float, stop_event: threading.Event | None) -> bool:
        dur = max(0.0, float(seconds))
        if dur <= 0.0:
            return bool(stop_event is not None and stop_event.is_set())
        if stop_event is not None:
            return bool(stop_event.wait(dur))
        time.sleep(dur)
        return False

    def tap_batch(
        self,
        x: int,
        y: int,
        count: int,
        interval_ms: int = 100,
        *,
        stop_event: threading.Event | None = None,
        batch_size: int = 5,
    ) -> int:
        """在单次 `hdc shell` 中执行分批高速连点（支持低至 50~100ms 间隔），分批响应 stop_event 并在异常时回退单次 click()。"""
        ix = _validate_strict_int(x, "x", min_val=0, max_val=16384)
        iy = _validate_strict_int(y, "y", min_val=0, max_val=16384)
        icount = _validate_strict_int(count, "count", min_val=0, max_val=500)
        ims = _validate_strict_int(
            interval_ms, "interval_ms", min_val=MIN_CLICK_INTERVAL_MS, max_val=MAX_CLICK_INTERVAL_MS
        )
        ibs = _validate_strict_int(batch_size, "batch_size", min_val=1, max_val=50)
        if icount == 0:
            return 0

        done = 0
        interval_sec = ims / 1000.0
        with self._use_stop_event(stop_event):
            while done < icount:
                if stop_event is not None and stop_event.is_set():
                    break
                chunk = min(ibs, icount - done)
                if chunk == 1:
                    self.click(ix, iy)
                    done += 1
                else:
                    shell_cmd = build_tap_batch_shell_cmd(ix, iy, chunk, ims)
                    chunk_timeout = max(8.0, chunk * (interval_sec + 0.45) + 6.0)
                    try:
                        out = self._run(["shell", shell_cmd], timeout=chunk_timeout)
                        out_str = out if isinstance(out, str) else out.decode("utf-8", errors="replace")
                        out_low = out_str.lower()
                        if "[fail]" in out_low or "syntax error" in out_low or "unknown command" in out_low:
                            raise HdcError(f"批量连点 shell 返回异常：{out_str.strip()}", output=out_str)
                        ok_count = out_str.count("__XK_OK__")
                        if 0 < ok_count < chunk:
                            raise HdcError(
                                f"批量连点仅部分完成（{ok_count}/{chunk}）",
                                output=out_str,
                            )
                        done += chunk
                    except HdcStoppedError:
                        raise
                    except HdcTimeoutError:
                        # 命令超时无法确定远端已点击次数，绝不盲目重放整批，保守返回交由上层复检画面状态
                        return done
                    except HdcError as exc:
                        # 非超时失败：按输出中的 __XK_OK__ 精确扣除已完成次数，仅补点剩余 chunk - completed 次
                        completed = min(chunk, (exc.output or "").count("__XK_OK__"))
                        done += completed
                        remaining_in_chunk = chunk - completed
                        for j in range(remaining_in_chunk):
                            if stop_event is not None and stop_event.is_set():
                                return done
                            self.click(ix, iy)
                            done += 1
                            if j + 1 < remaining_in_chunk and self._interruptible_sleep(interval_sec, stop_event):
                                return done
                if done < icount and self._interruptible_sleep(interval_sec, stop_event):
                    break
        return done

    def key_event(self, key: str, *, stop_event: threading.Event | None = None) -> None:
        if stop_event is not None:
            self._run(["shell", "uitest", "uiInput", "keyEvent", key], timeout=8, stop_event=stop_event)
        else:
            self._run(["shell", "uitest", "uiInput", "keyEvent", key], timeout=8)

    def press_back(self, *, stop_event: threading.Event | None = None) -> None:
        """发送一次系统返回键（鸿蒙 uitest uiInput keyEvent Back）。"""
        if stop_event is not None:
            self.key_event("Back", stop_event=stop_event)
        else:
            self.key_event("Back")

    def press_home(self, *, stop_event: threading.Event | None = None) -> None:
        """发送一次系统主页键（鸿蒙 uitest uiInput keyEvent Home）。"""
        if stop_event is not None:
            self.key_event("Home", stop_event=stop_event)
        else:
            self.key_event("Home")

    def swipe(self, x1: int, y1: int, x2: int, y2: int, velocity: int = 1000) -> None:
        self._run(
            ["shell", "uitest", "uiInput", "swipe", str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)), str(int(velocity))],
            timeout=10,
        )

    def start_star(self, *, stop_event: threading.Event | None = None) -> None:
        """尝试启动 / 切回鸿蒙星空元服务。"""
        if stop_event is not None:
            self._run(["shell", "aa", "start", "-a", "EntryAbility", "-b", STAR_BUNDLE], timeout=12, stop_event=stop_event)
        else:
            self._run(["shell", "aa", "start", "-a", "EntryAbility", "-b", STAR_BUNDLE], timeout=12)

    def stop_star(
        self,
        *,
        metrics: ScreenMetrics | None = None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        """关闭鸿蒙星空元服务：优先 `aa force-stop`，失败且仍在鸿蒙星空前台时辅以关闭胶囊点击或 Home 兜底。"""
        ev = self._effective_stop_event(stop_event)
        if ev is not None and ev.is_set():
            raise HdcStoppedError("收到停止指令，已中止关闭鸿蒙星空")

        with self._use_stop_event(ev):
            force_ok = False
            try:
                out = self._run(["shell", "aa", "force-stop", STAR_BUNDLE], timeout=10)
                out_str = out if isinstance(out, str) else out.decode("utf-8", errors="replace")
                low = out_str.lower()
                force_ok = ("[fail]" not in low) and ("error" not in low)
            except HdcStoppedError:
                raise
            except HdcError:
                force_ok = False

            if self._interruptible_sleep(0.5, ev):
                raise HdcStoppedError("收到停止指令，已中止关闭鸿蒙星空")

            fg = self.foreground_bundle()
            # 无论 aa force-stop 是否报错，只要前台已明确处于其他非空应用/桌面，直接返回 True，严禁误点右上角胶囊
            if (fg and fg != STAR_BUNDLE) or (force_ok and fg != STAR_BUNDLE):
                return True

            # 兜底 1：仅在仍停留在鸿蒙星空前台（或无法确认包名且 force-stop 失败）时点击右上角关闭胶囊
            m = metrics or BASE_METRICS
            cx, cy = STAR_CAPSULE_CLOSE_ANCHOR.to_px(m, clamp_safe=False)
            try:
                self.click(cx, cy)
                if self._interruptible_sleep(0.6, ev):
                    raise HdcStoppedError("收到停止指令，已中止关闭鸿蒙星空")
                if self.foreground_bundle() != STAR_BUNDLE:
                    return True
            except HdcStoppedError:
                raise
            except HdcError:
                pass

            # 兜底 2：发送 Home 键退回桌面
            try:
                self.press_home()
                if self._interruptible_sleep(0.5, ev):
                    raise HdcStoppedError("收到停止指令，已中止关闭鸿蒙星空")
                return self.foreground_bundle() != STAR_BUNDLE
            except HdcStoppedError:
                raise
            except HdcError:
                return force_ok

    def foreground_bundle(self, *, stop_event: threading.Event | None = None) -> str:
        """通过 uitest dumpLayout 读取当前前台窗口包名（失败返回空串）。"""
        remote = "/data/local/tmp/xk_layout.json"
        try:
            cmd_args = ["shell", f"uitest dumpLayout -p {remote} >/dev/null 2>&1; cat {remote}; rm -f {remote}"]
            if stop_event is not None:
                out = self._run(cmd_args, timeout=10, stop_event=stop_event)
            else:
                out = self._run(cmd_args, timeout=10)
            # 只做轻量正则，不解析整个树
            m = re.search(r'"bundleName"\s*:\s*"([^"]+)"', out)
            return m.group(1) if m else ""
        except HdcStoppedError:
            raise
        except HdcError:
            return ""

    # ---------- 截图 ----------
    def screenshot(self, name: str = "shot") -> Path:
        SHOTS_DIR.mkdir(parents=True, exist_ok=True)
        remote = f"/data/local/tmp/xk_{name}.jpeg"
        local = SHOTS_DIR / f"{name}_{int(time.time() * 1000) % 100000}.jpeg"
        try:
            snap_out = self._run(["shell", "snapshot_display", "-f", remote], timeout=12)
            if isinstance(snap_out, str) and "[fail]" in snap_out.lower():
                raise HdcError(f"截图失败：{snap_out.strip()}")
            recv_out = self._run(["file", "recv", remote, str(local)], timeout=15)
            if isinstance(recv_out, str) and "[fail]" in recv_out.lower():
                raise HdcError(f"接收截图失败：{recv_out.strip()}")
            if not local.exists() or local.stat().st_size < 1000:
                raise HdcError("截图失败：未收到图片文件。")
            self.last_shot_path = local
        finally:
            # 清理设备端临时文件（收到停止信号时跳过额外 HDC 清理以保证秒停）
            if not (self.stop_event is not None and self.stop_event.is_set()):
                try:
                    self._run(["shell", "rm", "-f", remote], timeout=5)
                except HdcError:
                    pass
        # 只保留最近 120 张截图，避免占满磁盘
        try:
            shots = sorted(SHOTS_DIR.glob("*.jpeg"), key=lambda p: p.stat().st_mtime)
            for old in shots[:-120]:
                old.unlink(missing_ok=True)
        except OSError:
            pass
        return local

    def capture_snapshot_image(
        self,
        prefer: str = "",
        *,
        connection_mode: str | None = None,
        wireless_host: str | None = None,
        wireless_port: int | None = None,
        auto_connect: bool = False,
        timeout: float = 15.0,
    ) -> tuple["Image.Image", str]:
        """抓取手机最新一帧画面并读入内存（PIL.Image），不向 `shots/` 落盘，始终清理远端与本地临时文件。"""
        from PIL import Image

        serial = self.pick_device(
            prefer=prefer,
            connection_mode=connection_mode,
            wireless_host=wireless_host,
            wireless_port=wireless_port,
            auto_connect=auto_connect,
            timeout=min(timeout, 5.0),
        )
        remote = f"/data/local/tmp/xk_live_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.jpeg"
        with tempfile.TemporaryDirectory(prefix="xk_live_") as tmpdir:
            local = Path(tmpdir) / "live.jpeg"
            try:
                snap_out = self._run(["shell", "snapshot_display", "-f", remote], timeout=min(timeout, 12.0))
                if isinstance(snap_out, str) and "[fail]" in snap_out.lower():
                    raise HdcError(f"截图失败：{snap_out.strip()}")
                recv_out = self._run(["file", "recv", remote, str(local)], timeout=timeout)
                if isinstance(recv_out, str) and "[fail]" in recv_out.lower():
                    raise HdcError(f"接收截图失败：{recv_out.strip()}")
                if not local.is_file() or local.stat().st_size < 1000:
                    raise HdcError("获取画面失败：未收到有效图片文件。")
                with Image.open(local) as pil_im:
                    copied = pil_im.convert("RGB").copy()
                return copied, serial
            except OSError as exc:
                raise HdcError(f"解析截图文件失败：{exc}") from exc
            finally:
                if not (self.stop_event is not None and self.stop_event.is_set()):
                    try:
                        self._run(["shell", "rm", "-f", remote], timeout=5)
                    except HdcError:
                        pass

    def ensure_hdc(self) -> None:
        hdc_str = (self.hdc or "").strip()
        if not hdc_str or not Path(hdc_str).is_file():
            found = shutil.which("hdc.exe") or shutil.which("hdc")
            if not found:
                raise HdcError(f"找不到 hdc.exe：{self.hdc or '<未配置>'}")
            self.hdc = found
