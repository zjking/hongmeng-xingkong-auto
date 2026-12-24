"""HDC 设备与截图/点击封装。"""
from __future__ import annotations

import math
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .config import (
    DEFAULT_KEEP_AWAKE_INTERVAL,
    DEFAULT_SCREEN,
    MAX_KEEP_AWAKE_INTERVAL,
    MIN_KEEP_AWAKE_INTERVAL,
    SHOTS_DIR,
    STAR_BUNDLE,
)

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
    pass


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


def _valid_screen_dims(w: int, h: int) -> bool:
    return 100 <= w <= 16384 and 100 <= h <= 16384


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
    def __init__(self, hdc_path: str | Path, target: str = "", timeout: float = 15.0):
        self.hdc = "" if hdc_path is None else str(hdc_path).strip()
        self.target = "" if target is None else str(target).strip()
        self.timeout = timeout
        self.last_shot_path: Path | None = None

    # ---------- 进程与设备 ----------
    def _base(self) -> list[str]:
        cmd = [self.hdc]
        if self.target:
            cmd += ["-t", self.target]
        return cmd

    def _exec(self, cmd: list[str], timeout: float, binary: bool = False) -> tuple[int, str | bytes, str | bytes]:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise HdcError(f"HDC 命令超时：{' '.join(cmd[1:])}") from exc
        except OSError as exc:
            raise HdcError(f"无法执行 HDC：{exc}") from exc
        out = proc.stdout if binary else proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr if binary else proc.stderr.decode("utf-8", errors="replace")
        return proc.returncode, out, err

    def _run_raw(self, args: list[str], timeout: float | None = None, binary: bool = False):
        cmd = [self.hdc] + args
        rc, out, err = self._exec(cmd, timeout=timeout or self.timeout, binary=binary)
        if rc != 0:
            if isinstance(out, str):
                msg = (err or out).strip()
            else:
                msg = err.decode("utf-8", "replace").strip()
            raise HdcError(msg or f"HDC 命令失败（退出码 {rc}）")
        return out

    def _run(self, args: list[str], timeout: float | None = None, binary: bool = False):
        cmd = self._base() + args
        rc, out, err = self._exec(cmd, timeout=timeout or self.timeout, binary=binary)
        if rc != 0:
            if isinstance(out, str):
                msg = (err or out).strip()
            else:
                msg = err.decode("utf-8", "replace").strip()
            raise HdcError(msg or f"HDC 命令失败（退出码 {rc}）")
        return out

    def list_targets(self) -> list[dict]:
        """返回 [{serial, mode, state}]。"""
        try:
            out = self._run_raw(["list", "targets", "-v"], timeout=10)
        except HdcError:
            return []
        return parse_targets_output(out)

    def check_connection(self, prefer: str = "", timeout: float = 4.0) -> HdcCheckResult:
        """结构化检测 HDC 连接状态（区分 正常连接 / 未检测到设备 / 离线或未授权 / HDC 执行异常）。"""
        try:
            self.ensure_hdc()
        except HdcError as exc:
            return HdcCheckResult(
                status=HdcStatus.HDC_ERROR,
                ok=False,
                message="HDC 执行异常：找不到 hdc.exe",
                detail=str(exc),
            )

        try:
            rc, out, err = self._exec([self.hdc, "list", "targets", "-v"], timeout=timeout)
        except HdcError as exc:
            return HdcCheckResult(
                status=HdcStatus.HDC_ERROR,
                ok=False,
                message="HDC 执行异常：检测超时或无法运行",
                detail=str(exc),
            )

        out_str = out if isinstance(out, str) else out.decode("utf-8", errors="replace")
        err_str = err if isinstance(err, str) else err.decode("utf-8", errors="replace")
        combined = "\n".join(p.strip() for p in (err_str, out_str) if p.strip()).strip()
        if rc != 0 or "[fail]" in combined.lower():
            return HdcCheckResult(
                status=HdcStatus.HDC_ERROR,
                ok=False,
                message="HDC 执行异常：服务无响应或命令失败",
                detail=combined or f"退出码 {rc}",
            )

        rows = parse_targets_output(out_str)
        target_prefer = (prefer or self.target).strip()

        if not rows:
            non_empty = [ln.strip() for ln in out_str.splitlines() if ln.strip()]
            is_empty_output = not non_empty or all(ln.lower() == "[empty]" for ln in non_empty)
            if not is_empty_output:
                return HdcCheckResult(
                    status=HdcStatus.HDC_ERROR,
                    ok=False,
                    serial=target_prefer,
                    message="HDC 执行异常：无法解析设备列表输出",
                    detail=combined,
                    targets=[],
                )
            return HdcCheckResult(
                status=HdcStatus.NO_DEVICE,
                ok=False,
                serial=target_prefer,
                message="未检测到设备：请检查 USB 数据线或无线调试",
                detail=out_str.strip() or "[Empty]",
                targets=[],
            )

        candidates: list[dict] = []
        if target_prefer:
            matched = [r for r in rows if r["serial"] == target_prefer]
            if not matched:
                return HdcCheckResult(
                    status=HdcStatus.NO_DEVICE,
                    ok=False,
                    serial=target_prefer,
                    message=f"未检测到指定设备：{target_prefer}（当前可见 {len(rows)} 台其他设备）",
                    detail=f"可见设备：{', '.join(r['serial'] for r in rows)}",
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
                    detail=f"{chosen['serial']} ({chosen['mode']}, {chosen['state']})",
                    targets=rows,
                )
            candidates = [chosen]
        else:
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
                    detail=f"{first['serial']} ({first['mode']}, {first['state']})",
                    targets=rows,
                )
            connected.sort(key=lambda r: 0 if r["mode"] == "USB" else 1)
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
                            f"前 {idx} 台探活失败，已自动顺延选用 {serial}（{mode}）且通讯正常"
                        )
                    else:
                        detail = (
                            f"共检测到 {len(rows)} 台设备（{len(candidates)} 台在线），"
                            f"已优先选用 {serial}（{mode}）且通讯正常"
                        )
                else:
                    detail = f"设备 {serial} 通讯正常"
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

    def connect(self, prefer: str = "") -> str:
        """选择一个 Connected 的 USB/TCP 目标。"""
        rows = self.list_targets()
        connected = [r for r in rows if r["state"].lower() == "connected"]
        if prefer:
            for r in connected:
                if r["serial"] == prefer:
                    self.target = prefer
                    return prefer
            if any(r["serial"] == prefer for r in rows):
                raise HdcError(f"设备 {prefer} 未授权或离线，请解锁手机并确认 USB 调试授权。")
            raise HdcError(f"未找到指定设备：{prefer}")
        if not connected:
            unauthorized = [r for r in rows if r["state"].lower() == "unauthorized"]
            if unauthorized:
                raise HdcError("手机未授权 HDC 调试：请解锁手机，在弹窗点击“允许”。")
            raise HdcError("未检测到已连接的手机：请用 USB 连接或先开启 HDC 无线调试。")
        # 优先 USB
        connected.sort(key=lambda r: 0 if r["mode"].upper() == "USB" else 1)
        self.target = connected[0]["serial"]
        return self.target

    # ---------- 输入 ----------
    def click(self, x: int, y: int) -> None:
        self._run(["shell", "uitest", "uiInput", "click", str(int(x)), str(int(y))], timeout=8)

    def key_event(self, key: str) -> None:
        self._run(["shell", "uitest", "uiInput", "keyEvent", key], timeout=8)

    def press_back(self) -> None:
        """发送一次系统返回键（鸿蒙 uitest uiInput keyEvent Back）。"""
        self.key_event("Back")

    def swipe(self, x1: int, y1: int, x2: int, y2: int, velocity: int = 1000) -> None:
        self._run(
            ["shell", "uitest", "uiInput", "swipe", str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)), str(int(velocity))],
            timeout=10,
        )

    def start_star(self) -> None:
        """尝试启动 / 切回鸿蒙星空元服务。"""
        self._run(["shell", "aa", "start", "-a", "EntryAbility", "-b", STAR_BUNDLE], timeout=12)

    def foreground_bundle(self) -> str:
        """通过 uitest dumpLayout 读取当前前台窗口包名（失败返回空串）。"""
        remote = "/data/local/tmp/xk_layout.json"
        try:
            out = self._run(
                ["shell", f"uitest dumpLayout -p {remote} >/dev/null 2>&1; cat {remote}; rm -f {remote}"],
                timeout=10,
            )
            # 只做轻量正则，不解析整个树
            m = re.search(r'"bundleName"\s*:\s*"([^"]+)"', out)
            return m.group(1) if m else ""
        except HdcError:
            return ""

    # ---------- 截图 ----------
    def screenshot(self, name: str = "shot") -> Path:
        SHOTS_DIR.mkdir(parents=True, exist_ok=True)
        remote = f"/data/local/tmp/xk_{name}.jpeg"
        local = SHOTS_DIR / f"{name}_{int(time.time() * 1000) % 100000}.jpeg"
        self._run(["shell", "snapshot_display", "-f", remote], timeout=12)
        self._run(["file", "recv", remote, str(local)], timeout=15)
        if not local.exists() or local.stat().st_size < 1000:
            raise HdcError("截图失败：未收到图片文件。")
        self.last_shot_path = local
        # 清理设备端临时文件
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

    def ensure_hdc(self) -> None:
        hdc_str = (self.hdc or "").strip()
        if not hdc_str or not Path(hdc_str).is_file():
            found = shutil.which("hdc.exe") or shutil.which("hdc")
            if not found:
                raise HdcError(f"找不到 hdc.exe：{self.hdc or '<未配置>'}")
            self.hdc = found
