"""连续失败分级自愈状态机（L0 -> L1 -> L2 -> L3 重启兜底 -> L4 安全退避）与二级弹层关闭。"""
from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from .config import (
    DEFAULT_RECOVERY_BACKOFF_SECONDS,
    DEFAULT_RECOVERY_MAX_FAILURES,
    DEFAULT_RELAUNCH_MAX_RETRIES,
    DEFAULT_RELAUNCH_TIMEOUT_SEC,
    MAX_RELAUNCH_MAX_RETRIES,
    MAX_RELAUNCH_TIMEOUT_SEC,
    MIN_RELAUNCH_MAX_RETRIES,
    MIN_RELAUNCH_TIMEOUT_SEC,
    STAR_BUNDLE,
    _coerce_float,
    _coerce_int,
)
from .device import HdcError, HdcStoppedError
from .metrics import ScreenMetrics


class RecoveryLevel(str, Enum):
    L0 = "L0"  # 重截重测（过滤瞬时动画/模糊帧）
    L1 = "L1"  # 点击安全天空点（经 ScreenMetrics 避让校验）
    L2 = "L2"  # 匹配 popup_close_* 关闭，未命中仅发送 1 次 BACK 键
    L3 = "L3"  # 关闭并重新拉起鸿蒙星空元服务，超时未入花园再次重启直至成功或达上限
    L4 = "L4"  # 达到连续失败/重启上限：中止本轮、安全退避、人工介入提示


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
    recovered: bool = False
    stopped: bool = False
    message: str = ""


class RecoveryManager:
    """连续失败分级恢复控制器。

    任意一轮正常识别或操作成功后必须调用 `record_success()` 清零失败计数。
    """

    def __init__(
        self,
        max_failures: int = DEFAULT_RECOVERY_MAX_FAILURES,
        backoff_seconds: int = DEFAULT_RECOVERY_BACKOFF_SECONDS,
        *,
        relaunch_timeout_sec: int = DEFAULT_RELAUNCH_TIMEOUT_SEC,
        relaunch_max_retries: int = DEFAULT_RELAUNCH_MAX_RETRIES,
    ) -> None:
        self.max_failures = _coerce_int(max_failures, DEFAULT_RECOVERY_MAX_FAILURES, 2, 20)
        self.backoff_seconds = _coerce_int(backoff_seconds, DEFAULT_RECOVERY_BACKOFF_SECONDS, 3, 600)
        self.relaunch_timeout_sec = _coerce_int(
            relaunch_timeout_sec,
            DEFAULT_RELAUNCH_TIMEOUT_SEC,
            MIN_RELAUNCH_TIMEOUT_SEC,
            MAX_RELAUNCH_TIMEOUT_SEC,
        )
        self.relaunch_max_retries = _coerce_int(
            relaunch_max_retries,
            DEFAULT_RELAUNCH_MAX_RETRIES,
            MIN_RELAUNCH_MAX_RETRIES,
            MAX_RELAUNCH_MAX_RETRIES,
        )
        self.consecutive_failures: int = 0
        self.last_level: RecoveryLevel | None = None
        self.in_l4_backoff: bool = False
        self._back_sent_this_streak: bool = False

    def record_success(self) -> None:
        """正常识别或操作成功后自动清零连续失败计数。"""
        self.consecutive_failures = 0
        self.last_level = None
        self.in_l4_backoff = False
        self._back_sent_this_streak = False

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

    def dismiss_popup(
        self,
        *,
        img_bgr=None,
        device=None,
        vision=None,
        metrics: ScreenMetrics | None = None,
        safe_point: tuple[int, int] = (1000, 700),
        check_clean_fn: Callable[[], bool] | None = None,
        sleep_fn: Callable[[float], object] | None = None,
        log_fn: Callable[[str], None] | None = None,
        stop_event=None,
        popup_hit=None,
    ) -> tuple[bool, str]:
        """按顺序尝试关闭误点弹出的探索日志/图鉴/背包等二级弹层：① popup_close_* ② press_back ③ 安全天空点。"""
        m = metrics or ScreenMetrics()
        log = log_fn or (lambda _msg: None)
        wait = sleep_fn or (lambda _sec: False)

        def _is_stopped() -> bool:
            return bool(stop_event is not None and stop_event.is_set())

        if _is_stopped():
            return False, "stopped"

        # ① 优先复用已命中的 popup_close_* 结果，未提供时再现场匹配关闭按钮
        if popup_hit is None and img_bgr is not None and vision is not None:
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
            log(
                f"关闭二级弹层：命中关闭按钮 {popup_hit.template_name}"
                f"（mode={popup_hit.mode}, score={popup_hit.score:.2f}），点击 ({px}, {py})"
            )
            if device is not None:
                try:
                    device.click(px, py)
                except HdcStoppedError:
                    raise
                except HdcError as exc:
                    log(f"关闭二级弹层：点击关闭按钮失败（已容错）：{exc}")
            if wait(0.8) or _is_stopped():
                return False, "stopped"
            if check_clean_fn is not None and check_clean_fn():
                self.record_success()
                log("检测到非花园弹层/二级页面，已自动关闭并返回花园继续执行")
                return True, "popup_close"

        if _is_stopped():
            return False, "stopped"

        # ② 发送 1 次系统 BACK 返回键
        if device is not None and not self._back_sent_this_streak:
            log("关闭二级弹层：尝试发送 1 次系统 BACK 返回键")
            try:
                if hasattr(device, "press_back"):
                    device.press_back()
                else:
                    device.key_event("Back")
                self._back_sent_this_streak = True
            except HdcStoppedError:
                raise
            except HdcError as exc:
                log(f"关闭二级弹层：发送 BACK 键失败（已容错）：{exc}")
            if wait(0.9) or _is_stopped():
                return False, "stopped"
            if check_clean_fn is not None and check_clean_fn():
                self.record_success()
                log("检测到非花园弹层/二级页面，已自动关闭并返回花园继续执行")
                return True, "press_back"

        if _is_stopped():
            return False, "stopped"

        # ③ 点击安全天空点
        sx, sy = m.clamp_safe_point(safe_point[0], safe_point[1])
        log(f"关闭二级弹层：尝试点击安全天空点 ({sx}, {sy})")
        if device is not None:
            try:
                device.click(sx, sy)
            except HdcStoppedError:
                raise
            except HdcError as exc:
                log(f"关闭二级弹层：点击安全天空点失败（已容错）：{exc}")
        if wait(0.8) or _is_stopped():
            return False, "stopped"
        if check_clean_fn is not None and check_clean_fn():
            self.record_success()
            log("检测到非花园弹层/二级页面，已自动关闭并返回花园继续执行")
            return True, "safe_sky"

        return False, "failed"

    def relaunch_star_and_wait(
        self,
        *,
        device,
        metrics: ScreenMetrics | None = None,
        check_garden_fn: Callable[[], bool],
        sleep_fn: Callable[[float], object] | None = None,
        log_fn: Callable[[str], None] | None = None,
        stop_event=None,
        timeout_sec: int | None = None,
        max_retries: int | None = None,
        poll_interval: float = 2.0,
    ) -> RecoveryResult:
        """重启兜底流程：关闭鸿蒙星空 -> 等待 1.5s -> 重新打开 -> 每 2s 轮询直至进入干净花园或超时重试至上限。"""
        m = metrics or ScreenMetrics()
        log = log_fn or (lambda _msg: None)
        wait = sleep_fn or (lambda _sec: False)
        eff_timeout = _coerce_int(
            timeout_sec,
            self.relaunch_timeout_sec,
            MIN_RELAUNCH_TIMEOUT_SEC,
            MAX_RELAUNCH_TIMEOUT_SEC,
        )
        eff_retries = _coerce_int(
            max_retries,
            self.relaunch_max_retries,
            MIN_RELAUNCH_MAX_RETRIES,
            MAX_RELAUNCH_MAX_RETRIES,
        )
        eff_poll = _coerce_float(poll_interval, 2.0, 0.5, float(eff_timeout))

        def _is_stopped() -> bool:
            return bool(stop_event is not None and stop_event.is_set())

        def _stopped_result() -> RecoveryResult:
            return RecoveryResult(
                level=RecoveryLevel.L3,
                action="stopped",
                consecutive_failures=self.consecutive_failures,
                stopped=True,
                message="收到停止指令，已立即中止重启流程",
            )

        for attempt in range(1, eff_retries + 1):
            if _is_stopped():
                return _stopped_result()

            log(f"第 {attempt}/{eff_retries} 次重启鸿蒙星空：正在关闭鸿蒙星空...")
            try:
                if hasattr(device, "stop_star"):
                    device.stop_star(metrics=m, stop_event=stop_event)
                elif hasattr(device, "press_home"):
                    device.press_home()
            except HdcStoppedError:
                raise
            except HdcError as exc:
                log(f"第 {attempt}/{eff_retries} 次重启鸿蒙星空：关闭阶段出现异常（已容错继续）：{exc}")

            if wait(1.5) or _is_stopped():
                return _stopped_result()

            log(f"第 {attempt}/{eff_retries} 次重启鸿蒙星空：正在重新打开鸿蒙星空...")
            try:
                device.start_star()
            except HdcStoppedError:
                raise
            except HdcError as exc:
                log(f"第 {attempt}/{eff_retries} 次重启鸿蒙星空：拉起失败（已容错继续等待/重试）：{exc}")

            start_mono = time.monotonic()
            simulated_elapsed = 0.0
            while True:
                if _is_stopped():
                    return _stopped_result()
                cur_elapsed = max(time.monotonic() - start_mono, simulated_elapsed)
                remaining = eff_timeout - cur_elapsed
                if remaining <= 0.0:
                    log(
                        f"第 {attempt}/{eff_retries} 次重启超时（已过 {eff_timeout}s / {eff_timeout}s 仍未进入干净花园）"
                    )
                    break
                step = min(eff_poll, remaining)
                if wait(step) or _is_stopped():
                    return _stopped_result()
                simulated_elapsed += step
                elapsed = max(time.monotonic() - start_mono, simulated_elapsed)
                log(f"等待花园加载（已过 {int(round(elapsed))}s / {eff_timeout}s，第 {attempt}/{eff_retries} 次重启）")
                try:
                    if check_garden_fn():
                        self.record_success()
                        msg = f"重启成功已返回花园（第 {attempt}/{eff_retries} 次重启，耗时 {elapsed:.1f}s）"
                        log(msg)
                        return RecoveryResult(
                            level=RecoveryLevel.L3,
                            action="relaunch_star_success",
                            consecutive_failures=0,
                            relaunched=True,
                            recovered=True,
                            message=msg,
                        )
                except HdcStoppedError:
                    raise
                except HdcError as exc:
                    log(f"等待花园加载期间检测异常（已容错继续轮询）：{exc}")

                if elapsed >= eff_timeout:
                    log(
                        f"第 {attempt}/{eff_retries} 次重启超时（已过 {int(round(elapsed))}s / {eff_timeout}s 仍未进入干净花园）"
                    )
                    break

        # 全部重启重试耗尽，升级至 L4 安全退避
        self.consecutive_failures = max(self.consecutive_failures, self.max_failures)
        self.last_level = RecoveryLevel.L4
        self.in_l4_backoff = True
        msg = (
            f"达到重启上限（连续 {eff_retries} 次重启鸿蒙星空仍未进入花园），"
            f"进入 {self.backoff_seconds} 秒安全退避（期间不执行保活点击）。"
            "请人工检查手机画面是否出现异常弹窗、换皮、登录失效或网络异常。"
        )
        log(msg)
        return RecoveryResult(
            level=RecoveryLevel.L4,
            action="abort_and_backoff",
            consecutive_failures=self.consecutive_failures,
            should_abort_round=True,
            backoff_seconds=float(self.backoff_seconds),
            relaunched=True,
            message=msg,
        )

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
        check_garden_fn: Callable[[], bool] | None = None,
        stop_event=None,
        popup_hit=None,
    ) -> RecoveryResult:
        """推进一次失败计数并执行对应层级的自愈动作。"""
        self.consecutive_failures += 1
        level = self.level_for_count(self.consecutive_failures)
        self.last_level = level
        m = metrics or ScreenMetrics()
        log = log_fn or (lambda _msg: None)
        wait = sleep_fn or (lambda _sec: False)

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
                except HdcStoppedError:
                    raise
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
            if popup_hit is None and img_bgr is not None and vision is not None:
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
                    except HdcStoppedError:
                        raise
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

            if self._back_sent_this_streak:
                msg = (
                    f"自愈 [L2]（第 {self.consecutive_failures}/{self.max_failures} 次）："
                    "本轮已尝试过系统 BACK 返回键，跳过重复发送以防退出元服务"
                )
                log(msg)
                wait(0.8)
                return RecoveryResult(
                    level=level,
                    action="skip_duplicate_back",
                    consecutive_failures=self.consecutive_failures,
                    back_sent=False,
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
                    self._back_sent_this_streak = True
                except HdcStoppedError:
                    raise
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
            if auto_launch and device is not None and check_garden_fn is not None:
                log(
                    f"自愈 [L3]（第 {self.consecutive_failures}/{self.max_failures} 次）："
                    f"连续检测不到花园，触发关闭并重新打开鸿蒙星空兜底（超时 {self.relaunch_timeout_sec}s，最多 {self.relaunch_max_retries} 次）"
                )
                return self.relaunch_star_and_wait(
                    device=device,
                    metrics=m,
                    check_garden_fn=check_garden_fn,
                    sleep_fn=wait,
                    log_fn=log,
                    stop_event=stop_event,
                )

            bundle = ""
            if device is not None:
                try:
                    bundle = device.foreground_bundle() or ""
                except HdcStoppedError:
                    raise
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
                    except HdcStoppedError:
                        raise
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
                    except HdcStoppedError:
                        raise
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
