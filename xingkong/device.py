"""HDC 设备与截图/点击封装。"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .config import BIN_DIR, SHOTS_DIR, STAR_BUNDLE


class HdcError(RuntimeError):
    pass


class HdcDevice:
    def __init__(self, hdc_path: str | Path, target: str = "", timeout: float = 15.0):
        self.hdc = str(hdc_path)
        self.target = target.strip()
        self.timeout = timeout
        self.last_shot_path: Path | None = None

    # ---------- 进程与设备 ----------
    def _base(self) -> list[str]:
        cmd = [self.hdc]
        if self.target:
            cmd += ["-t", self.target]
        return cmd

    def _run(self, args: list[str], timeout: float | None = None, binary: bool = False):
        cmd = self._base() + args
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout or self.timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise HdcError(f"HDC 命令超时：{' '.join(args)}") from exc
        except OSError as exc:
            raise HdcError(f"无法执行 HDC：{exc}") from exc
        out = proc.stdout if binary else proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr if binary else proc.stderr.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            msg = (err or out if isinstance(out, str) else err.decode("utf-8", "replace")).strip()
            raise HdcError(msg or f"HDC 命令失败（退出码 {proc.returncode}）")
        return out

    def list_targets(self) -> list[dict]:
        """返回 [{serial, mode, state}]，自动过滤离线 TCP 目标。"""
        try:
            out = self._run(["list", "targets", "-v"], timeout=10)
        except HdcError:
            return []
        rows = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("[") or "\t" not in line:
                continue
            parts = re.split(r"\s+", line)
            if len(parts) < 3:
                continue
            serial, mode, state = parts[0], parts[1], parts[2]
            rows.append({"serial": serial, "mode": mode, "state": state})
        return rows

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
        if not Path(self.hdc).exists():
            found = shutil.which("hdc.exe") or shutil.which("hdc")
            if not found:
                raise HdcError(f"找不到 hdc.exe：{self.hdc}")
            self.hdc = found
