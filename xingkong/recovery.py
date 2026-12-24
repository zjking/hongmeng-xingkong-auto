"""连续失败分级自愈状态机（L0 -> L1 -> L2 -> L3 -> L4）。"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Callable

from .config import (
    DEFAULT_RECOVERY_BACKOFF_SECONDS,
    DEFAULT_RECOVERY_MAX_FAILURES,
    STAR_BUNDLE,
)
from .device import HdcError
from .metrics import ScreenMetrics


class RecoveryLevel(str, Enum):
    L0 = "L0"  # 重截重测（过滤瞬时动画/模糊帧）
    L1 = "L1"  # 点击安全天空点（经 ScreenMetrics 避让校验）
    L2 = "L2"  # 匹配 popup_close_* 关闭，未命中仅发送 1 次 BACK 键
    L3 = "L3"  # 检查前台包名，偏离鸿蒙星空则重新拉起
    L4 = "L4"  # 达到连续失败上限：中止本轮、安全退避、人工介入提示


@dataclass
class RecoveryResult:
    level: RecoveryLevel
    action: str
    consecutive_failures: int
    should_abort_round: bool = False
    backoff_seconds: float = 0.0
    back_sent: bool = False
    relaunched: bool = False
    popup_closed: bool = False
    message: str = ""


class RecoveryManager:
    """连续失败分级恢复控制器。

    任意一轮正常识别或操作成功后必须调用 `record_success()` 清零失败计数。
    """

    def __init__(
        self,
        max_failures: int = DEFAULT_RECOVERY_MAX_FAILURES,
        backoff_seconds: int = DEFAULT_RECOVERY_BACKOFF_SECONDS,
    ) -> None:
        self.max_failures = max(2, int(max_failures))
        self.backoff_seconds = max(3, int(backoff_seconds))
        self.consecutive_failures: int = 0
        self.last_level: RecoveryLevel | None = None
        self.in_l4_backoff: bool = False

    def record_success(self) -> None:
        """正常识别或操作成功后自动清零连续失败计数。"""
        self.consecutive_failures = 0
        self.last_level = None
        self.in_l4_backoff = False

    def reset(self) -> None:
        self.record_success()

    def level_for_count(self, failure_count: int) -> RecoveryLevel:
        if failure_count >= self.max_failures:
            return RecoveryLevel.L4
        if failure_count <= 1:
            return RecoveryLevel.L0
        if failure_count == 2:
            return RecoveryLevel.L1
        if failure_count == 3:
            return RecoveryLevel.L2
        return RecoveryLevel.L3

    def recover(
        self,
        *,
        img_bgr=None,
        device=None,
        vision=None,
        metrics: ScreenMetrics | None = None,
        safe_point: tuple[int, int] = (1000, 700),
        auto_launch: bool = True,
        sleep_fn: Callable[[float], object] | None = None,
        log_fn: Callable[[str], None] | None = None,
    ) -> RecoveryResult:
        """推进一次失败计数并执行对应层级的自愈动作。"""
        self.consecutive_failures += 1
        level = self.level_for_count(self.consecutive_failures)
        self.last_level = level
        m = metrics or ScreenMetrics()
        log = log_fn or (lambda _msg: None)
        wait = sleep_fn or (lambda _sec: None)

        if level == RecoveryLevel.L0:
            self.in_l4_backoff = False
            msg = f"自愈 [L0]（第 {self.consecutive_failures}/{self.max_failures} 次）：短暂等待后重截重测，过滤瞬时动画/模糊帧"
            log(msg)
            wait(0.45)
            return RecoveryResult(
                level=level,
                action="recapture",
                consecutive_failures=self.consecutive_failures,
                message=msg,
            )

        if level == RecoveryLevel.L1:
            self.in_l4_backoff = False
            sx, sy = m.clamp_safe_point(safe_point[0], safe_point[1])
            msg = f"自愈 [L1]（第 {self.consecutive_failures}/{self.max_failures} 次）：点击安全天空点 ({sx}, {sy}) 关闭遮挡"
            log(msg)
            if device is not None:
                try:
                    device.click(sx, sy)
                except HdcError as exc:
                    log(f"自愈 [L1] 点击失败（已容错）：{exc}")
            wait(0.8)
            return RecoveryResult(
                level=level,
                action="tap_safe_sky",
                consecutive_failures=self.consecutive_failures,
                message=msg,
            )

        if level == RecoveryLevel.L2:
            self.in_l4_backoff = False
            popup_hit = None
            if img_bgr is not None and vision is not None:
                try:
                    popup_hit = vision.find_popup_close(img_bgr)
                except Exception:
                    popup_hit = None
            if (
                popup_hit is not None
                and popup_hit.found
                and popup_hit.center is not None
                and not m.is_in_avoidance_zone(*popup_hit.center)
            ):
                px, py = m.clamp_point(*popup_hit.center)
                msg = (
                    f"自愈 [L2]（第 {self.consecutive_failures}/{self.max_failures} 次）："
                    f"命中弹窗关闭模板 {popup_hit.template_name}（mode={popup_hit.mode}, score={popup_hit.score:.2f}），点击 ({px}, {py})"
                )
                log(msg)
                if device is not None:
                    try:
                        device.click(px, py)
                    except HdcError as exc:
                        log(f"自愈 [L2] 点击弹窗关闭失败（已容错）：{exc}")
                wait(0.9)
                return RecoveryResult(
                    level=level,
                    action="tap_popup_close",
                    consecutive_failures=self.consecutive_failures,
                    popup_closed=True,
                    message=msg,
                )

            # 未命中弹窗关闭模板：仅发送 1 次安全 BACK 键，严禁连按退出元服务
            msg = (
                f"自愈 [L2]（第 {self.consecutive_failures}/{self.max_failures} 次）："
                "未命中 popup_close 模板，发送 1 次安全 BACK 返回键"
            )
            log(msg)
            back_sent = False
            if device is not None:
                try:
                    if hasattr(device, "press_back"):
                        device.press_back()
                    else:
                        device.key_event("Back")
                    back_sent = True
                except HdcError as exc:
                    log(f"自愈 [L2] 发送 BACK 键失败（已容错）：{exc}")
            wait(1.0)
            return RecoveryResult(
                level=level,
                action="press_back_once",
                consecutive_failures=self.consecutive_failures,
                back_sent=back_sent,
                message=msg,
            )

        if level == RecoveryLevel.L3:
            self.in_l4_backoff = False
            bundle = ""
            if device is not None:
                try:
                    bundle = device.foreground_bundle() or ""
                except HdcError:
                    bundle = ""
            relaunched = False
            if bundle != STAR_BUNDLE:
                if auto_launch and device is not None:
                    msg = (
                        f"自愈 [L3]（第 {self.consecutive_failures}/{self.max_failures} 次）："
                        f"检测到前台包名偏离（当前：{bundle or '未知'}），尝试重新拉起鸿蒙星空元服务"
                    )
                    log(msg)
                    try:
                        device.start_star()
                        relaunched = True
                    except HdcError as exc:
                        log(f"自愈 [L3] 拉起鸿蒙星空失败：{exc}")
                    wait(2.5)
                else:
                    msg = (
                        f"自愈 [L3]（第 {self.consecutive_failures}/{self.max_failures} 次）："
                        f"检测到前台包名偏离（当前：{bundle or '未知'}），已关闭自动拉起，请手动切回鸿蒙星空"
                    )
                    log(msg)
                    wait(1.5)
            else:
                sx, sy = m.clamp_safe_point(safe_point[0], safe_point[1])
                msg = (
                    f"自愈 [L3]（第 {self.consecutive_failures}/{self.max_failures} 次）："
                    f"前台仍在鸿蒙星空内，尝试轻点安全天空点 ({sx}, {sy}) 恢复界面"
                )
                log(msg)
                if device is not None:
                    try:
                        device.click(sx, sy)
                    except HdcError as exc:
                        log(f"自愈 [L3] 点击失败：{exc}")
                wait(1.2)
            return RecoveryResult(
                level=level,
                action="relaunch_star" if relaunched else "check_foreground",
                consecutive_failures=self.consecutive_failures,
                relaunched=relaunched,
                message=msg,
            )

        # L4：达到连续失败上限，中止本轮并进入安全退避，提示人工介入
        self.in_l4_backoff = True
        msg = (
            f"自愈 [L4]：连续失败已达上限（{self.consecutive_failures}/{self.max_failures} 次），"
            f"已中止本轮并进入 {self.backoff_seconds} 秒安全退避（期间不执行保活点击）。"
            "请人工检查手机画面是否出现未收录弹窗、换皮、登录失效或网络异常，"
            "必要时可在界面使用「一键校准向导」或「采图补模板」更新适配。"
        )
        log(msg)
        return RecoveryResult(
            level=RecoveryLevel.L4,
            action="abort_and_backoff",
            consecutive_failures=self.consecutive_failures,
            should_abort_round=True,
            backoff_seconds=float(self.backoff_seconds),
            message=msg,
        )
