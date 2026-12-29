"""自动化引擎：分辨率自适应 + 多模板换皮降级 + 分级自愈状态机。"""
from __future__ import annotations

import logging
import math
import threading
import time
from pathlib import Path

import cv2
from PIL import Image

from . import crops
from .config import Config, DEFAULT_SCREEN, LOGS_DIR, MIN_KEEP_AWAKE_INTERVAL, STAR_BUNDLE
from .device import HdcDevice, HdcError, HdcStoppedError, mask_serial
from .metrics import BASE_METRICS, ScreenMetrics
from .profiles import DeviceProfile, device_profile_id
from .recovery import RecoveryLevel, RecoveryManager
from .vision import MatchResult, Vision, imread


def setup_logger() -> logging.Logger:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("xingkong")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s  %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(LOGS_DIR / "assistant.log", encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


class AutomationEngine:
    def __init__(
        self,
        cfg: Config,
        log=None,
        on_status=None,
        *,
        profile: DeviceProfile | None = None,
        profiles_dir: Path | None = None,
        profile_path: Path | None = None,
    ):
        self.cfg = cfg
        self.log = log or (lambda msg: None)
        self.logger = setup_logger()
        self.on_status = on_status or (lambda text: None)
        self.stop_event = threading.Event()
        self.device = HdcDevice(
            cfg.hdc_path,
            cfg.effective_prefer_device(),
            connection_mode=cfg.connection_mode,
            wireless_host=cfg.wireless_host,
            wireless_port=cfg.wireless_port,
            stop_event=self.stop_event,
        )
        self.vision = Vision(cfg=cfg)
        self._profiles_dir = profiles_dir
        self._profile_path = profile_path
        self._custom_profile = profile is not None
        self.profile: DeviceProfile = profile or self._init_profile()
        self.metrics: ScreenMetrics = self._init_metrics()
        self.recovery = RecoveryManager(
            max_failures=cfg.recovery_max_failures,
            backoff_seconds=cfg.recovery_backoff_seconds,
            relaunch_timeout_sec=cfg.relaunch_timeout_sec,
            relaunch_max_retries=cfg.relaunch_max_retries,
        )
        self.unlocked_count = 20
        self.use_visual = crops.has_mature_template(cfg.crop_name)
        self._last_keep_awake_mono: float = time.monotonic()
        self.keep_awake_clicks: int = 0
        self._wait_slice_seconds: float = 0.25
        self._load_calibration()

    def _init_profile(self) -> DeviceProfile:
        if self._profile_path is not None:
            prof = DeviceProfile.load(profile_path=self._profile_path)
        elif self.cfg.profile_id:
            prof = DeviceProfile.load(
                self.cfg.profile_id,
                profiles_dir=self._profiles_dir,
                is_profile_id=True,
            )
        else:
            prof = DeviceProfile.load(
                self.cfg.device,
                profiles_dir=self._profiles_dir,
                is_profile_id=False,
            )
        # 若调用方在 Config 中显式指定了非默认 background_point 且档案未单独校准，则同步到档案
        self._sync_cfg_background_point(prof)
        return prof

    def _sync_cfg_background_point(self, prof: DeviceProfile) -> None:
        if "background_point" not in prof.calibrated_keys and self.cfg.background_point != (1000, 700):
            prof.set_point_from_px(
                "background_point",
                self.cfg.background_point[0],
                self.cfg.background_point[1],
                BASE_METRICS,
                mark_calibrated=False,
            )

    def _init_metrics(self) -> ScreenMetrics:
        try:
            if self.cfg.screen_size != DEFAULT_SCREEN:
                return ScreenMetrics(*self.cfg.screen_size)
            return self.profile.metrics()
        except ValueError:
            return ScreenMetrics(*DEFAULT_SCREEN)

    # ---------- 坐标与分辨率自适应 ----------
    def refresh_metrics_from_image(self, path_or_img) -> ScreenMetrics:
        """运行期直接从截图 PIL.Image.size 刷新当前屏幕尺寸（零额外 HDC 成本）。"""
        width = height = 0
        if isinstance(path_or_img, (str, Path)):
            try:
                with Image.open(path_or_img) as pil_img:
                    width, height = pil_img.size
            except OSError:
                return self.metrics
        elif hasattr(path_or_img, "size") and isinstance(path_or_img.size, tuple) and len(path_or_img.size) == 2:
            width, height = path_or_img.size
        elif hasattr(path_or_img, "shape") and len(path_or_img.shape) >= 2:
            height, width = int(path_or_img.shape[0]), int(path_or_img.shape[1])
        else:
            return self.metrics

        if width <= 0 or height <= 0:
            return self.metrics
        if width != self.metrics.width or height != self.metrics.height:
            old = self.metrics.size
            self.metrics = ScreenMetrics(width, height)
            self.cfg.screen_size = self.metrics.size
            self.profile.update_screen_size(width, height)
            self._log(f"屏幕分辨率已从截图自动刷新：{old[0]}×{old[1]} -> {width}×{height}（缩放因子 {self.metrics.scale:.3f}）")
        return self.metrics

    def _safe_sky_point(self) -> tuple[int, int]:
        """解析安全天空点并强制经过胶囊/状态栏/手势避让区校验。"""
        pt = self.profile.resolve_point("background_point", self.metrics, safe=True)
        return self.metrics.clamp_safe_point(pt[0], pt[1])

    def _friends_button_point(self, img=None) -> tuple[int, int]:
        if img is not None:
            st = self.vision.detect_state(img)
            if st["garden"] and st["go_center"] is not None:
                return self.metrics.clamp_point(*st["go_center"])
        return self.profile.resolve_point("friends_button", self.metrics)

    def _first_visit_point(self) -> tuple[int, int]:
        return self.profile.resolve_point("first_visit_button", self.metrics)

    def _go_home_point(self, img=None) -> tuple[int, int]:
        if img is not None:
            hit = self.vision.find_go_home(img)
            if hit.found and hit.center is not None:
                if hit.mode in ("gray", "edge"):
                    self._log(f"回家按钮命中换皮降级（mode={hit.mode}, score={hit.score:.2f}, tpl={hit.template_name}）")
                return self.metrics.clamp_point(*hit.center)
        return self.profile.resolve_point("go_home_button", self.metrics)

    def _friend_card_y(self) -> int:
        return self.profile.resolve_point("friend_card_point", self.metrics)[1]

    def _friend_card_step(self) -> int:
        return self.profile.resolve_friend_card_step(self.metrics)

    def _log_fallback_modes(self, state: dict) -> None:
        for key, label in (
            ("garden_mode", "好友按钮"),
            ("basket_mode", "收获篮"),
            ("seedbar_mode", "种子栏"),
        ):
            mode = state.get(key)
            if mode in ("gray", "edge"):
                self._log(f"视觉识别降级命中：{label}（mode={mode}）")

    # ---------- 基础 ----------
    def _log(self, msg: str) -> None:
        self.logger.info(msg)
        self.log(msg)

    def _status(self, text: str) -> None:
        self.logger.info("状态：" + text)
        self.on_status(text)

    def _load_calibration(self) -> None:
        try:
            import json

            data = json.loads(Path(self.cfg.grid_path).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw = data.get("unlocked_count")
                if isinstance(raw, int) and not isinstance(raw, bool):
                    self.unlocked_count = max(1, min(24, raw))
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def sleep(self, seconds: float) -> bool:
        """分段可中断睡眠（每段 <=0.5s）；返回 True 表示收到停止信号。"""
        duration = max(0.0, float(seconds))
        if duration <= 0.0:
            return self.stop_event.is_set()
        deadline = time.monotonic() + duration
        slice_sec = max(0.05, min(0.5, self._wait_slice_seconds))
        while not self.stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return False
            if self.stop_event.wait(min(slice_sec, remaining)):
                return True
        return True

    def mark_user_activity(self) -> None:
        """记录最近一次真实触控交互时间（单调时钟）。"""
        self._last_keep_awake_mono = time.monotonic()

    def _keep_awake_tap(self) -> bool:
        """防休眠保活：点击经安全区校验的天空点并做好单次 HDC 容错与日志记录。"""
        x, y = self._safe_sky_point()
        interval = max(MIN_KEEP_AWAKE_INTERVAL, int(self.cfg.keep_awake_interval))
        try:
            self.device.click(x, y)
            self.keep_awake_clicks += 1
            self._last_keep_awake_mono = time.monotonic()
            self._log(
                f"防休眠保活：点击安全天空点 ({x}, {y})（第 {self.keep_awake_clicks} 次，间隔 {interval} 秒）"
            )
            return True
        except HdcStoppedError:
            raise
        except HdcError as exc:
            self._last_keep_awake_mono = time.monotonic()
            self._log(f"防休眠保活点击失败（已容错跳过，将在下周期重试）：{exc}")
            return False
        except Exception as exc:
            self._last_keep_awake_mono = time.monotonic()
            self._log(f"防休眠保活点击异常（已容错跳过，将在下周期重试）：{type(exc).__name__}: {exc}")
            return False

    def wait_with_keep_awake(self, seconds: float) -> bool:
        """在等待期间分段 sleep，并按防休眠间隔定时点击安全天空点；返回 True 表示收到停止信号。"""
        duration = max(0.0, float(seconds))
        if duration <= 0.0:
            return self.stop_event.is_set()
        deadline = time.monotonic() + duration
        slice_sec = max(0.05, min(0.5, self._wait_slice_seconds))
        while not self.stop_event.is_set():
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0.0:
                return False
            step = min(slice_sec, remaining)
            if self.cfg.keep_awake_enabled:
                interval = max(MIN_KEEP_AWAKE_INTERVAL, int(self.cfg.keep_awake_interval))
                due_in = interval - (now - self._last_keep_awake_mono)
                if due_in <= 0.0:
                    self._keep_awake_tap()
                    continue
                step = min(step, due_in)
            if self.stop_event.wait(max(0.01, step)):
                return True
        return True

    def stop(self) -> None:
        self.stop_event.set()
        if hasattr(self.device, "set_stop_event"):
            self.device.set_stop_event(self.stop_event)

    def connect(self) -> str:
        self.device.ensure_hdc()
        prefer = self.cfg.effective_prefer_device()
        self.device.target = prefer
        target = self.device.connect(
            prefer,
            connection_mode=self.cfg.connection_mode,
            wireless_host=self.cfg.wireless_host,
            wireless_port=self.cfg.wireless_port,
            auto_connect=True,
        )
        # 仅在显式 usb 模式下才自动记忆非 TCP 的 USB 序列号；使用加锁合并原子写盘，杜绝覆盖 GUI 自动保存的新配置
        if not self.cfg.device and self.cfg.connection_mode == "usb" and ":" not in target:
            self.cfg.device = target
            try:
                Config.update_fields({"device": target})
            except OSError:
                pass
        # 按设备脱敏哈希加载档案（若未显式指定自定义档案）
        if not self._custom_profile and self._profile_path is None and not self.cfg.profile_id:
            self.profile = DeviceProfile.load(target, profiles_dir=self._profiles_dir, is_profile_id=False)
            self._sync_cfg_background_point(self.profile)
        # 启动预检一次分辨率（运行期由截图直接刷新，不重复调用 HDC 查分辨率）
        size_info = self.device.get_screen_size(
            verified_serial=target,
            fallback=self.profile.metrics().size,
        )
        self.metrics = ScreenMetrics(size_info.width, size_info.height)
        self.cfg.screen_size = self.metrics.size
        self.profile.update_screen_size(size_info.width, size_info.height)
        pid = self.profile.profile_id or device_profile_id(target)
        self._log(
            f"HDC 已连接（模式：{self.cfg.connection_mode}，档案：{pid}，设备：{mask_serial(target)}，"
            f"屏幕：{self.metrics.width}×{self.metrics.height}，来源：{size_info.source or 'fallback'}）"
        )
        return target

    def screenshot_state(self):
        path = self.device.screenshot("now")
        self.refresh_metrics_from_image(path)
        img = imread(path)
        self.refresh_metrics_from_image(img)
        state = self.vision.detect_state(img)
        self._log_fallback_modes(state)
        return img, state, path

    def _capture_image(self, name: str = "friend"):
        path = self.device.screenshot(name)
        self.refresh_metrics_from_image(path)
        img = imread(path)
        self.refresh_metrics_from_image(img)
        return img

    # ---------- 页面准备（二级弹层自动关闭 + L0-L4 分级自愈与重启兜底） ----------
    def _find_popup_close_fast(self, img) -> MatchResult | None:
        """安全执行原生尺度快速弹窗关闭按钮检测（兼容仅接收单参数的 mock）。"""
        if img is None:
            return None
        try:
            hit = self.vision.find_popup_close(img, fast_only=True)
        except TypeError:
            try:
                hit = self.vision.find_popup_close(img)
            except Exception:
                return None
        except Exception:
            return None
        if (
            hit is not None
            and getattr(hit, "found", False)
            and getattr(hit, "center", None) is not None
            and not self.metrics.is_in_avoidance_zone(*hit.center)
        ):
            return hit
        return None

    def _extract_popup_hit(self, img, state: dict | None, *, scan_if_missing: bool = False) -> MatchResult | None:
        """优先复用 `detect_state()` 已记录的弹窗关闭命中信息，避免重复全屏扫图。"""
        if isinstance(state, dict):
            matches = state.get("matches")
            if isinstance(matches, dict):
                cand = matches.get("popup_close")
                if (
                    cand is not None
                    and getattr(cand, "found", False)
                    and getattr(cand, "center", None) is not None
                    and not self.metrics.is_in_avoidance_zone(*cand.center)
                ):
                    return cand
            if state.get("popup_close") and state.get("popup_close_center") is not None:
                center = state["popup_close_center"]
                if not self.metrics.is_in_avoidance_zone(*center):
                    return MatchResult(
                        found=True,
                        center=center,
                        score=float(state.get("popup_close_score", 0.0)),
                        mode=str(state.get("popup_close_mode", "color")),
                        template_name=str(state.get("popup_close_template", "popup_close")),
                    )
            if scan_if_missing and "popup_close" not in state:
                return self._find_popup_close_fast(img)
        elif scan_if_missing:
            return self._find_popup_close_fast(img)
        return None

    @staticmethod
    def _parse_finite_float(value: object) -> float | None:
        """安全解析有限浮点数，拒绝 None / bool / NaN / Inf / 非法类型。"""
        if isinstance(value, bool) or value is None:
            return None
        try:
            num = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            return None
        return num if math.isfinite(num) else None

    def _is_trusted_clean_garden(self, img, state: dict | None) -> tuple[bool, MatchResult | None, str]:
        """双保险核验干净花园判定：拦截弹窗关闭按钮命中、弹层遮挡以及低置信/非法 `mode=edge` 降级误判。"""
        if not isinstance(state, dict):
            return False, None, "状态无效"
        # 仅当 state 声称已进入花园/干净状态且未携带 popup_close 检测结果时补跑快速弹窗核验
        popup_hit = self._extract_popup_hit(
            img,
            state,
            scan_if_missing=bool(state.get("garden") or state.get("clean")),
        )
        if popup_hit is not None or bool(state.get("popup_close")):
            tpl_name = getattr(popup_hit, "template_name", "") or str(state.get("popup_close_template", "popup_close"))
            return False, popup_hit, f"检测到弹窗关闭按钮 {tpl_name}"
        if state.get("seedbar") or state.get("basket"):
            return False, None, "存在种子栏或收获篮弹层"
        if not state.get("clean"):
            return False, None, ""
        if "garden" in state and not state.get("garden"):
            return False, None, ""
        if state.get("garden_mode") == "edge":
            raw_min = getattr(self.vision, "FRIEND_EDGE_MIN_SCORE", 0.72)
            min_edge = (
                float(raw_min)
                if isinstance(raw_min, (int, float)) and not isinstance(raw_min, bool) and math.isfinite(raw_min)
                else 0.72
            )
            raw_edge_thr = getattr(self.vision, "edge_threshold", None)
            if (
                isinstance(raw_edge_thr, (int, float))
                and not isinstance(raw_edge_thr, bool)
                and math.isfinite(raw_edge_thr)
            ):
                min_edge = max(min_edge, float(raw_edge_thr))
            min_edge = max(min_edge, 0.72)

            score = self._parse_finite_float(state.get("go_score"))
            if score is None:
                return (
                    False,
                    None,
                    f"低置信边缘降级命中（mode=edge, score={state.get('go_score')!r} 无效）",
                )
            if score < min_edge:
                return (
                    False,
                    None,
                    f"低置信边缘降级命中（mode=edge, score={score:.3f} < {min_edge:.3f}）",
                )
        return True, None, ""

    def _check_and_handle_external_app(self) -> str:
        """检查前台是否为已知外部应用；若是则直接触发拉起/重启或进入 L4 安全退避，绝不在外部应用内误点或发 BACK。

        返回值："not_external" | "recovered" | "abort" | "continue"
        """
        try:
            fg = self.device.foreground_bundle() or ""
        except HdcStoppedError:
            raise
        except HdcError:
            fg = ""
        if not fg or fg == STAR_BUNDLE:
            return "not_external"
        if self.cfg.auto_launch:
            self._log(
                f"检测到当前前台为外部应用（{fg}），跳过返回键与天空点击，直接触发鸿蒙星空拉起/重启链路"
            )
            rec_ext = self.recovery.relaunch_star_and_wait(
                device=self.device,
                metrics=self.metrics,
                check_garden_fn=self._check_clean_garden_once,
                sleep_fn=self.sleep,
                log_fn=self._log,
                stop_event=self.stop_event,
            )
            if rec_ext.stopped or self.stop_event.is_set():
                return "abort"
            if rec_ext.recovered:
                return "recovered"
            if rec_ext.should_abort_round:
                self._status("连续失败，安全退避中（需人工检查）")
                return "abort"
            return "continue"
        self.recovery.consecutive_failures = self.recovery.max_failures
        self.recovery.last_level = RecoveryLevel.L4
        self.recovery.in_l4_backoff = True
        self._log(
            f"检测到当前前台为外部应用（{fg}），已关闭自动拉起，不执行外部误操作并进入安全退避"
        )
        self._status("前台非鸿蒙星空，安全退避中")
        return "abort"

    def _check_clean_garden_after_dismiss(self) -> bool:
        """关闭二级弹层后的快速干净花园复查。"""
        if self.stop_event.is_set():
            return False
        img, st, _ = self.screenshot_state()
        ok, _pop, _reason = self._is_trusted_clean_garden(img, st)
        return ok

    def _check_clean_garden_once(self) -> bool:
        """重启轮询期间检查是否已进入干净花园；若遇到普通弹层或启动公告弹窗则尝试顺手关闭一次。"""
        if self.stop_event.is_set():
            return False
        img, state, _ = self.screenshot_state()
        ok, cached_pop, reject_reason = self._is_trusted_clean_garden(img, state)
        if ok:
            return True
        if reject_reason and state.get("garden"):
            self._log(f"重启轮询 [检测花园]：拒绝误判为干净花园（{reject_reason}）")
        if state.get("seedbar") or state.get("basket"):
            self._tap_background()
            if self.sleep(0.6):
                return False
            img2, st2, _ = self.screenshot_state()
            ok2, _p2, _r2 = self._is_trusted_clean_garden(img2, st2)
            return ok2
        # 重启刚进入时可能弹出公告/活动弹窗：优先复用 detect_state() 命中坐标，未检查过时再执行原生尺度快路径
        hit = cached_pop
        if hit is None and img is not None and (not isinstance(state, dict) or "popup_close" not in state):
            hit = self._find_popup_close_fast(img)
        if hit is not None and hit.found and hit.center is not None:
            px, py = self.metrics.clamp_point(*hit.center)
            self._log(
                f"重启加载期间检测到弹窗关闭按钮 {hit.template_name}"
                f"（score={hit.score:.2f}），点击 ({px}, {py})"
            )
            self.device.click(px, py)
            if self.sleep(0.8):
                return False
            img3, st3, _ = self.screenshot_state()
            ok3, _p3, _r3 = self._is_trusted_clean_garden(img3, st3)
            return ok3
        return False

    def ensure_garden(self) -> bool:
        """确保手机停在干净的花园主页（无弹层），支持二级页面自动关闭、外部 App 零误触保护与 L0-L4 分级自愈/重启兜底。"""
        pre_recovery_budget = 3
        max_attempts = max(4, self.recovery.max_failures + pre_recovery_budget + 1)
        pre_recovery_steps = 0
        overlay_dismiss_total = 0
        popup_dismiss_attempted = False
        popup_click_total = 0
        for _attempt in range(max_attempts):
            if self.stop_event.is_set():
                return False
            t0 = time.perf_counter()
            img, state, _ = self.screenshot_state()
            dt_ms = (time.perf_counter() - t0) * 1000.0
            if self.stop_event.is_set():
                return False
            if state["seedbar"] or state["basket"]:
                if overlay_dismiss_total < 2 and pre_recovery_steps < pre_recovery_budget:
                    overlay_dismiss_total += 1
                    pre_recovery_steps += 1
                    self._log(
                        f"阶段 [检测花园]：关闭当前弹层（seed={state['seedbar_score']:.2f}, "
                        f"basket={state['basket_score']:.2f}，第 {overlay_dismiss_total}/2 次，耗时 {dt_ms:.0f} ms）"
                    )
                    self._tap_background()
                    if self.sleep(0.8):
                        return False
                    continue
                self._log("弹层预清理预算已耗尽且仍未关闭弹层，转入 L0-L4 分级自愈状态机")
                cached_pop = None
            else:
                is_clean, cached_pop, reject_reason = self._is_trusted_clean_garden(img, state)
                if is_clean:
                    self.recovery.record_success()
                    self._log(
                        f"阶段 [检测花园]：已确认干净花园（score={state['go_score']:.2f}, "
                        f"mode={state.get('garden_mode', 'color')}，耗时 {dt_ms:.0f} ms）"
                    )
                    return True
                if reject_reason and state.get("garden"):
                    self._log(
                        f"阶段 [检测花园]：拒绝误判为干净花园（{reject_reason}，耗时 {dt_ms:.0f} ms），转入弹窗/场景核验"
                    )
                # 非花园且非种子栏/收获篮（或被拦截的低置信 edge / 弹窗画面）：
                # 1) 在本轮统一预清理预算（pre_recovery_budget=3）内，优先复用 detect_state() 已检出的 popup_close_* 坐标
                #    直接点击关闭按钮并复检（最多 2 次弹窗点击以支持嵌套弹窗，且预算绝不因弹层/弹窗交替被重置）；
                # 2) 若模板未命中，短暂重截过滤瞬时帧并核查前台应用（外部 App 零误触保护），确认仍在鸿蒙星空内才执行 dismiss_popup。
                can_direct_popup = (
                    cached_pop is not None
                    and popup_click_total < 2
                    and pre_recovery_steps < pre_recovery_budget
                )
                can_first_dismiss = (not popup_dismiss_attempted) and pre_recovery_steps < pre_recovery_budget
                if can_first_dismiss or can_direct_popup:
                    popup_dismiss_attempted = True
                    popup_hit = cached_pop
                    if popup_hit is None and img is not None:
                        try:
                            popup_hit = self.vision.find_popup_close(img)
                        except Exception:
                            popup_hit = None
                    if (
                        popup_hit is not None
                        and popup_hit.found
                        and popup_hit.center is not None
                        and not self.metrics.is_in_avoidance_zone(*popup_hit.center)
                    ):
                        popup_click_total += 1
                        pre_recovery_steps += 1
                        px, py = self.metrics.clamp_point(*popup_hit.center)
                        self._log(
                            f"阶段 [关闭二级弹层]：命中关闭按钮 {popup_hit.template_name}"
                            f"（mode={popup_hit.mode}, score={popup_hit.score:.2f}），点击 ({px}, {py})"
                        )
                        self.device.click(px, py)
                        if self.sleep(0.8) or self.stop_event.is_set():
                            return False
                        if self._check_clean_garden_after_dismiss():
                            self.recovery.record_success()
                            self._log("检测到非花园弹层/二级页面，已自动关闭并返回花园继续执行")
                            return True
                        continue

                    # 模板未命中：先短暂重截过滤 1 帧瞬时动画/模糊
                    self._log(
                        f"阶段 [检测花园]：未检出花园且未命中关闭按钮（go_score={state['go_score']:.2f}，"
                        f"耗时 {dt_ms:.0f} ms），短暂重截并核查前台应用"
                    )
                    if self.sleep(0.45) or self.stop_event.is_set():
                        return False
                    img, state, _ = self.screenshot_state()
                    if self.stop_event.is_set():
                        return False
                    ok_retry, pop_retry, _reason_retry = self._is_trusted_clean_garden(img, state)
                    if ok_retry:
                        self.recovery.record_success()
                        return True
                    if state["seedbar"] or state["basket"]:
                        pre_recovery_steps += 1
                        continue

                    ext_action = self._check_and_handle_external_app()
                    if ext_action == "recovered":
                        return True
                    if ext_action == "abort":
                        return False
                    if ext_action == "continue":
                        continue

                    # 确认仍在鸿蒙星空内（或包名未知）：执行二级弹层关闭序列，消耗 1 点预清理预算并 continue 刷新截图
                    pre_recovery_steps += 1
                    self._log("阶段 [关闭二级弹层]：确认位于鸿蒙星空内，依次尝试关闭按钮/返回键/安全天空点")
                    closed, _method = self.recovery.dismiss_popup(
                        img_bgr=img,
                        device=self.device,
                        vision=self.vision,
                        metrics=self.metrics,
                        safe_point=self._safe_sky_point(),
                        check_clean_fn=self._check_clean_garden_after_dismiss,
                        sleep_fn=self.sleep,
                        log_fn=self._log,
                        stop_event=self.stop_event,
                        popup_hit=pop_retry,
                    )
                    if self.stop_event.is_set():
                        return False
                    if closed:
                        return True
                    continue

                # [M-3] 解耦外部应用零误触守卫：进入 L0-L4 恢复前，任何非花园、非弹层、非弹窗关闭命中路径
                # 均必须先核查 foreground_bundle()，杜绝首帧关闭弹窗后切至外部 App 时在外部 App 内误点或发 BACK
                if cached_pop is None:
                    ext_action = self._check_and_handle_external_app()
                    if ext_action == "recovered":
                        return True
                    if ext_action == "abort":
                        return False
                    if ext_action == "continue":
                        continue

            # 非花园，或预清理预算已耗尽仍未回到干净花园：统一交由 L0-L4 分级自愈状态机（含 L3 重启兜底与 L4 安全退避）
            rec = self.recovery.recover(
                img_bgr=img,
                device=self.device,
                vision=self.vision,
                metrics=self.metrics,
                safe_point=self._safe_sky_point(),
                auto_launch=self.cfg.auto_launch,
                sleep_fn=self.sleep,
                log_fn=self._log,
                check_garden_fn=self._check_clean_garden_once,
                stop_event=self.stop_event,
                popup_hit=cached_pop,
            )
            if rec.stopped or self.stop_event.is_set():
                return False
            if rec.recovered:
                return True
            if rec.should_abort_round:
                self._status("连续失败，安全退避中（需人工检查）")
                return False
        if self.stop_event.is_set():
            return False
        img, state, _ = self.screenshot_state()
        ok_tail, _, _ = self._is_trusted_clean_garden(img, state)
        if ok_tail:
            self.recovery.record_success()
            return True
        return False

    def _tap_background(self) -> None:
        x, y = self._safe_sky_point()
        self.device.click(x, y)
        self.mark_user_activity()

    def _dismiss_overlay(self) -> None:
        for _ in range(3):
            if self.stop_event.is_set():
                return
            try:
                img, state, _ = self.screenshot_state()
            except HdcStoppedError:
                raise
            except HdcError:
                return
            ok_clean, cached_pop, _ = self._is_trusted_clean_garden(img, state)
            if ok_clean:
                return
            if not (state["seedbar"] or state["basket"]):
                fg = self.device.foreground_bundle() or ""
                if fg and fg != STAR_BUNDLE:
                    self._log(f"关闭弹层跳过外部应用（{fg}），交由花园检测自愈处理")
                    return
                closed, _method = self.recovery.dismiss_popup(
                    img_bgr=img,
                    device=self.device,
                    vision=self.vision,
                    metrics=self.metrics,
                    safe_point=self._safe_sky_point(),
                    check_clean_fn=self._check_clean_garden_after_dismiss,
                    sleep_fn=self.sleep,
                    log_fn=self._log,
                    stop_event=self.stop_event,
                    popup_hit=cached_pop,
                )
                if closed or self.stop_event.is_set():
                    return
            self._tap_background()
            if self.sleep(0.7):
                return

    # ---------- 收获 ----------
    def _click_basket_until_closed(self) -> int:
        """不断点击底部收获篮，直到面板自动关闭（高速模式采用分批批量连点并在每批后复检状态）。"""
        clicks = 0
        limit = max(26, self.unlocked_count + 6)
        interval_ms = int(self.cfg.click_interval_ms)
        batch_size = 5 if interval_ms <= 500 else 1
        while clicks < limit and not self.stop_event.is_set():
            _img, state, _ = self.screenshot_state()
            if not state["basket"] or state["basket_center"] is None:
                break
            chunk = min(batch_size, limit - clicks)
            bx, by = state["basket_center"]
            if chunk > 1 and hasattr(self.device, "tap_batch"):
                done = self.device.tap_batch(
                    bx,
                    by,
                    chunk,
                    interval_ms,
                    stop_event=self.stop_event,
                    batch_size=chunk,
                )
                clicks += done
                self.mark_user_activity()
                if done <= 0 or self.stop_event.is_set():
                    break
                self.sleep(0.25)
            else:
                self.device.click(bx, by)
                clicks += 1
                self.mark_user_activity()
                self.sleep(max(0.20, interval_ms / 1000.0 - 0.30))
        if self.stop_event.is_set():
            return clicks
        self.sleep(0.45)
        if self.stop_event.is_set():
            return clicks
        _img, state, _ = self.screenshot_state()
        if state["basket"]:
            self._tap_background()
            self.sleep(0.6)
        return clicks

    def harvest_all(self, img, flowers: list[dict]) -> bool:
        """点击成熟花盘打开收获篮，然后逐次点击直到全部收完。"""
        if not flowers:
            return True
        total = len(flowers)
        modes = sorted({str(f.get("mode", "color")) for f in flowers})
        self._status(f"发现 {total} 块成熟作物，开始收获")
        self._log(f"成熟作物 {total} 块（mode={','.join(modes)}）：{[(f['x'], f['y']) for f in flowers][:6]} ...")

        opened = False
        for f in sorted(flowers, key=lambda it: -it["score"])[:4]:
            if self.stop_event.is_set():
                return False
            self.device.click(f["x"], f["y"])
            if self.sleep(0.75):
                return False
            _img, state, _ = self.screenshot_state()
            if state["basket"]:
                opened = True
                break
            self._tap_background()
            if self.sleep(0.55):
                return False
        if not opened:
            self._log("点击成熟地块后未出现收获篮，稍后重试")
            self._dismiss_overlay()
            return False

        t_h = time.perf_counter()
        clicks = self._click_basket_until_closed()
        if self.stop_event.is_set():
            return False
        if clicks <= 0:
            self._log("收获篮未能生效（点击 0 次）")
            return False
        self.recovery.record_success()
        self._status("收获完成")
        self._log(f"收获完成：连点收获篮 {clicks} 次（耗时 {(time.perf_counter() - t_h):.1f}s）")
        return True

    # ---------- 通用（不依赖作物外观）：点地块看反应 ----------
    def _plot_candidates(self, img) -> list[tuple[int, int]]:
        pts: list[tuple[int, int]] = []
        if hasattr(self.vision, "find_plot_candidates"):
            try:
                pts = list(self.vision.find_plot_candidates(img, max_points=10))
            except Exception:
                pts = []
        g = self.vision.guess_plot_point(img)
        if not g:
            return pts
        gx, gy = g
        h, w = img.shape[:2]
        m = ScreenMetrics(w, h)
        s = m.scale
        offsets = [
            (0, 0),
            (-45, -18),
            (45, 18),
            (-80, 40),
            (80, -40),
            (0, -45),
            (0, 45),
        ]
        margin = max(12, int(round(20 * s)))
        min_d2 = max(16.0, 28.0 * s) ** 2
        for dx, dy in offsets:
            px = int(round(gx + dx * s))
            py = int(round(gy + dy * s))
            if margin < px < w - margin and m.top_safe_y < py < m.bottom_safe_y - margin:
                if all((px - ex) ** 2 + (py - ey) ** 2 >= min_d2 for ex, ey in pts):
                    pts.append((px, py))
        return pts

    @staticmethod
    def _seedbar_roi_changed(before, after) -> bool:
        if before is None or after is None or before.shape != after.shape:
            return True
        h, w = before.shape[:2]
        m = ScreenMetrics(w, h)
        x0, y0, x1, y1 = m.bottom_band_roi(0.08, 0.92, top_dist_from_bottom_base=460, bottom_dist_from_bottom_base=170)
        if x1 <= x0 or y1 <= y0:
            return True
        a = before[y0:y1, x0:x1].astype("float32")
        b = after[y0:y1, x0:x1].astype("float32")
        mad = float(cv2.absdiff(a, b).mean())
        return mad >= 2.0

    @staticmethod
    def _local_changed(before, after, x: int, y: int) -> bool:
        h, w = before.shape[:2]
        m = ScreenMetrics(w, h)
        s = m.scale
        x0, x1 = max(0, int(round(x - 420 * s))), min(w, int(round(x + 420 * s)))
        y0, y1 = max(0, int(round(y - 480 * s))), min(h, int(round(y + 180 * s)))
        if x1 <= x0 or y1 <= y0:
            return False
        diff = cv2.absdiff(before[y0:y1, x0:x1], after[y0:y1, x0:x1]).max(axis=2)
        min_pixels = max(300, int(round(2500 * s * m.height_scale)))
        return int((diff > 45).sum()) > min_pixels

    def probe_state(self) -> str:
        """点击一块地看游戏反应：basket=成熟，seedbar=空地，其它弹层=生长中。"""
        if self.stop_event.is_set():
            return "unknown"
        t0 = time.perf_counter()
        img, state, _ = self.screenshot_state()
        if not state["clean"]:
            return "unknown"
        cands = self._plot_candidates(img)
        self._log(f"阶段 [探测地块]：检出 {len(cands)} 个候选地块点，开始探测...")
        for idx, (x, y) in enumerate(cands, start=1):
            if self.stop_event.is_set():
                return "unknown"
            self.device.click(x, y)
            if self.sleep(0.75):
                return "unknown"
            img2, st, _ = self.screenshot_state()
            if st["basket"]:
                self._tap_background()
                self.sleep(0.55)
                self.recovery.record_success()
                self._log(
                    f"阶段 [探测地块]：第 {idx} 个候选点 ({x}, {y}) 命中成熟收获篮"
                    f"（score={st['basket_score']:.2f}，耗时 {(time.perf_counter() - t0) * 1000:.0f} ms）"
                )
                return "mature"
            if st["seedbar"]:
                self._tap_background()
                self.sleep(0.55)
                self.recovery.record_success()
                self._log(
                    f"阶段 [探测地块]：第 {idx} 个候选点 ({x}, {y}) 打开种子栏（空地，"
                    f"mode={st.get('seedbar_mode', 'color')} score={st['seedbar_score']:.2f}，"
                    f"耗时 {(time.perf_counter() - t0) * 1000:.0f} ms）"
                )
                return "empty"
            if self._local_changed(img, img2, x, y):
                self._tap_background()
                self.sleep(0.55)
                self.recovery.record_success()
                self._log(
                    f"阶段 [探测地块]：第 {idx} 个候选点 ({x}, {y}) 弹出生长倒计时（生长中，"
                    f"耗时 {(time.perf_counter() - t0) * 1000:.0f} ms）"
                )
                return "growing"
        self._log(f"阶段 [探测地块]：未确认明确地块状态（耗时 {(time.perf_counter() - t0) * 1000:.0f} ms）")
        return "unknown"

    def harvest_generic(self) -> bool:
        """不依赖作物外观的收获：点地块打开收获篮，逐次点篮子直到面板自动关闭。"""
        img, state, _ = self.screenshot_state()
        if not state["clean"]:
            return False
        for x, y in self._plot_candidates(img):
            if self.stop_event.is_set():
                return False
            self.device.click(x, y)
            self.sleep(0.75)
            img2, st, _ = self.screenshot_state()
            if st["basket"]:
                break
            if st["seedbar"]:
                self._tap_background()
                self.sleep(0.55)
                return False
            if self._local_changed(img, img2, x, y):
                self._tap_background()
                self.sleep(0.55)
                return False
        else:
            return False
        self._status("发现成熟作物，开始收获")
        clicks = self._click_basket_until_closed()
        if clicks <= 0:
            self._log("通用收获：收获篮未能生效（点击 0 次）")
            return False
        self.recovery.record_success()
        self._status("收获完成")
        self._log(f"通用收获完成：连点收获篮 {clicks} 次")
        return True

    # ---------- 播种 ----------
    def plant_all(self) -> bool:
        """点击空地打开种子栏，按分批高速连点目标作物图标并每批复检面板状态完成播种。"""
        self._dismiss_overlay()
        base_img, state, _ = self.screenshot_state()
        ok_plant_start, _, _ = self._is_trusted_clean_garden(base_img, state)
        if not ok_plant_start:
            self._log("播种前不在干净花园页面")
            return False
        if self.use_visual and self.vision.find_mature_flowers(base_img):
            self._log("播种前仍有成熟作物，跳过播种")
            return False
        candidates = self._plot_candidates(base_img)
        if not candidates:
            self._log("无法定位空地（未找到土壤区域）")
            return False

        opened = False
        img = base_img
        for cx, cy in candidates:
            if self.stop_event.is_set():
                return False
            self.device.click(cx, cy)
            self.mark_user_activity()
            self.sleep(0.75)
            img, state, _ = self.screenshot_state()
            if state["seedbar"]:
                opened = True
                break
            if state["basket"]:
                self._log("空地候选点实际是成熟作物，先关闭")
                self._tap_background()
                self.sleep(0.5)
                continue
            if self._local_changed(base_img, img, cx, cy):
                # 点到了生长中作物（弹出倒计时提示），先关闭弹层再试下一个候选空地
                self._tap_background()
                self.sleep(0.45)
        if not opened:
            self._log("点击空地后未打开种子栏")
            self._dismiss_overlay()
            return False

        count = max(1, int(self.unlocked_count))
        seed_xy, seed_score = self.vision.find_seed_icon(img, self.cfg.crop_name)
        if seed_xy is None:
            if not crops.seed_template_exists(self.cfg.crop_name):
                self._log(
                    f"作物「{self.cfg.crop_name}」尚未配置种子图标：请在图形界面点击「采集种子图标」完成校准"
                )
                self._dismiss_overlay()
                return False
            self._log(
                f"阶段 [翻页查找种子]：当前页未找到「{self.cfg.crop_name}」（匹配度 {seed_score:.2f}），开始滑动种子栏查找"
            )
            seed_hint_y = self.profile.resolve_point("seed_icon_hint", self.metrics)[1]
            sx_right = int(round(self.metrics.width * 0.74))
            sx_left = int(round(self.metrics.width * 0.22))
            prev_img = img
            swipe_step = 0
            for direction in (-1, 1):
                for _ in range(6):
                    if self.stop_event.is_set():
                        return False
                    swipe_step += 1
                    t_sw = time.perf_counter()
                    if direction < 0:
                        self.device.swipe(sx_right, seed_hint_y, sx_left, seed_hint_y, 650)
                    else:
                        self.device.swipe(sx_left, seed_hint_y, sx_right, seed_hint_y, 650)
                    self.mark_user_activity()
                    if self.sleep(0.55):
                        return False
                    img = self._capture_image("seed")
                    seed_xy, seed_score = self.vision.find_seed_icon(img, self.cfg.crop_name)
                    dt_sw = (time.perf_counter() - t_sw) * 1000.0
                    self._log(
                        f"阶段 [翻页查找种子]：第 {swipe_step} 次向{'右' if direction < 0 else '左'}翻页"
                        f"（耗时 {dt_sw:.0f} ms，匹配度 {seed_score:.2f}，{'命中' if seed_xy is not None else '未命中'}）"
                    )
                    if seed_xy is not None:
                        break
                    # 借助 <3ms 的 detect_seedbar_dock 快速确认种子栏未在滑动中意外关闭
                    if hasattr(self.vision, "detect_seedbar_dock") and not self.vision.detect_seedbar_dock(img).found:
                        st_chk = self.vision.detect_state(img)
                        if not st_chk["seedbar"]:
                            self._log("滑动查找期间检测到种子栏已意外关闭，中止翻页")
                            return False
                    if not self._seedbar_roi_changed(prev_img, img):
                        # 已滑到当前方向尽头，立即转向另一方向
                        self._log("阶段 [翻页查找种子]：已滑动到当前方向尽头，切换反方向继续查找")
                        prev_img = img
                        break
                    prev_img = img
                if seed_xy is not None:
                    break
        if seed_xy is None:
            self._log(f"在当前种子栏未找到「{self.cfg.crop_name}」图标（匹配度 {seed_score:.2f}）")
            self._dismiss_overlay()
            return False

        interval_ms = int(self.cfg.click_interval_ms)
        # 与收获逻辑对齐：仅 <=500ms 高速模式合批（5 连点），慢速/默认间隔逐击执行以便即时响应 stop_event 与面板收起
        batch_size = 5 if interval_ms <= 500 else 1
        self._status(f"开始播种 {count} 块地")
        self._log(
            f"阶段 [批量播种进度]：种子栏已打开，{'分批' if batch_size > 1 else '逐击'}连点 {self.cfg.crop_name} 图标"
            f"（上限 {count} 次，每批 {batch_size} 次，间隔 {interval_ms} ms）@ {seed_xy}（匹配度 {seed_score:.2f}）"
        )
        t_plant_start = time.perf_counter()
        planted = 0
        zero_progress_streak = 0
        while planted < count and not self.stop_event.is_set():
            t_batch = time.perf_counter()
            chunk = min(batch_size, count - planted)
            if chunk > 1 and hasattr(self.device, "tap_batch"):
                done = self.device.tap_batch(
                    seed_xy[0],
                    seed_xy[1],
                    chunk,
                    interval_ms,
                    stop_event=self.stop_event,
                    batch_size=chunk,
                )
            else:
                self.device.click(*seed_xy)
                done = 1

            self.mark_user_activity()
            if self.stop_event.is_set():
                return False

            if done > 0:
                planted += done
                zero_progress_streak = 0
                self._log(
                    f"阶段 [批量播种进度]：已连点 {planted}/{count} 次（本批 {done} 次，"
                    f"耗时 {(time.perf_counter() - t_batch) * 1000:.0f} ms）"
                )
            else:
                zero_progress_streak += 1

            if planted >= count or self.stop_event.is_set():
                break
            # 每批/每次点击后复检种子栏状态：若全部空地已播满导致种子栏自动关闭，立即停播避免误触底部按钮
            wait_before_check = 0.25 if batch_size > 1 else max(0.20, interval_ms / 1000.0 - 0.50)
            if self.sleep(wait_before_check):
                return False
            img_chk, st_chk, _ = self.screenshot_state()
            if not st_chk["seedbar"]:
                self._log(f"种子栏已自动关闭（已连点 {planted} 次），空地应已全部播完")
                break
            if zero_progress_streak >= 2:
                self._log("批量播种连续超时无进展，中止本轮播种")
                if not self.stop_event.is_set():
                    self._dismiss_overlay()
                return False
            new_xy, _new_sc = self.vision.find_seed_icon(img_chk, self.cfg.crop_name)
            if new_xy is not None:
                seed_xy = new_xy

        if self.stop_event.is_set():
            return False
        self.sleep(0.8)
        if self.stop_event.is_set():
            return False
        self._dismiss_overlay()
        if self.stop_event.is_set():
            return False
        img_end, state, _ = self.screenshot_state()
        ok_plant_end, _, _ = self._is_trusted_clean_garden(img_end, state)
        if ok_plant_end:
            self.recovery.record_success()
            self._status("播种完成，等待成熟")
            self._log(f"播种完成（实际连点 {planted} 次，总耗时 {(time.perf_counter() - t_plant_start):.1f}s）")
            return True
        self._log("播种后未回到干净花园")
        return False

    # ---------- 好友花园采集 ----------
    def _panel_open(self, tries: int = 2):
        """检测大剪刀面板：返回 (是否打开, 按钮中心, 截图)。"""
        img = None
        for i in range(max(1, tries)):
            img = self._capture_image("friend")
            res = self.vision.match_big_scissors(img)
            if res.found and res.center is not None:
                if res.mode in ("gray", "edge"):
                    self._log(f"大剪刀命中换皮降级（mode={res.mode}, score={res.score:.2f}）")
                return True, res.center, img
            if i + 1 < tries:
                self.sleep(0.45)
        return False, None, img

    def collect_current_friend(self, *, reset_stop: bool = True) -> int:
        """采集当前所在好友花园里所有可采集的成熟花（巡游循环内传入 reset_stop=False 避免擦除停止信号）。"""
        if reset_stop:
            self.stop_event.clear()
        if hasattr(self.device, "set_stop_event"):
            self.device.set_stop_event(self.stop_event)
        total = 0
        try:
            if self.stop_event.is_set():
                return total
            opened, _, img = self._panel_open(2)
            if opened:
                self._tap_background()
                if self.sleep(0.6):
                    return total
                img = self._capture_image("friend")
            state = self.vision.detect_state(img)
            if not self.vision.is_friend_garden(img, state):
                self._log("当前不在好友花园，无法采集")
                return 0
            self._status("采集当前好友花园")
            for round_no in range(12):
                if self.stop_event.is_set():
                    return total
                opened, bcenter, img = self._panel_open(1)
                markers = self.vision.find_friend_markers(img)
                if not opened:
                    if not markers:
                        if round_no == 0:
                            self._log("当前好友花园没有可采集的剪刀标记")
                        break
                    self._log(f"好友花园检测到 {len(markers)} 个剪刀标记，打开大剪刀面板")
                    for m in sorted(markers, key=lambda it: -it["score"])[:5]:
                        if self.stop_event.is_set():
                            return total
                        self.device.click(m["x"], m["y"])
                        if self.sleep(0.7):
                            return total
                        opened, bcenter, img = self._panel_open(2)
                        if opened:
                            break
                        self._tap_background()
                        if self.sleep(0.45):
                            return total
                if not opened or bcenter is None:
                    self._log("点击小剪刀后未出现大剪刀面板")
                    break
                clicks = 0
                self._log(f"逐次点击大剪刀 @ {bcenter}（面板消失即停）")
                while clicks < 26 and not self.stop_event.is_set():
                    img_now = self._capture_image("friend")
                    res_now = self.vision.match_big_scissors(img_now)
                    if not res_now.found or res_now.center is None:
                        if self.sleep(0.5):
                            break
                        img_now = self._capture_image("friend")
                        res_now = self.vision.match_big_scissors(img_now)
                        if not res_now.found or res_now.center is None:
                            break
                    self.device.click(*res_now.center)
                    clicks += 1
                    if self.sleep(0.55):
                        break
                total += clicks
                self._log(f"本轮有效点击 {clicks} 次，累计 {total} 次")
                if self.stop_event.is_set():
                    return total
                if self.sleep(0.5):
                    return total
                opened, _, img = self._panel_open(1)
                if opened:
                    self._tap_background()
                    if self.sleep(0.7):
                        return total
                    img = self._capture_image("friend")
                left = self.vision.find_friend_markers(img)
                self._log(f"本轮后剩余剪刀标记 {len(left)} 个")
                if not left or clicks == 0:
                    break
            if not self.stop_event.is_set():
                opened, _, _ = self._panel_open(1)
                if opened:
                    self._tap_background()
                    self.sleep(0.6)
            self._status(f"好友采集完成（约 {total} 朵）")
            self._log(f"当前好友采集结束，约 {total} 朵")
            return total
        except HdcStoppedError:
            self._log("收到停止指令，已立即中止")
            self._status("已停止")
            return total

    def switch_next_friend(self) -> bool:
        """切换到好友花园底部卡片条中的下一位好友（分辨率自适应）。"""
        self._tap_background()
        self.sleep(0.5)
        img = self._capture_image("friend")
        active = self.vision.detect_active_card_center(img)
        if active is None:
            self._tap_background()
            self.sleep(0.5)
            img = self._capture_image("friend")
            active = self.vision.detect_active_card_center(img)
        if active is None:
            return False

        card_y = self._friend_card_y()
        card_step = self._friend_card_step()
        max_visible_x = int(round(self.metrics.width * 0.894))
        clamp_max_x = int(round(self.metrics.width * 0.917))

        next_x = active + card_step
        if next_x > max_visible_x:
            self._log("滑动底部好友卡片条，寻找下一位好友")
            swipe_x1 = int(round(self.metrics.width * 0.818))
            swipe_x2 = int(round(self.metrics.width * 0.576))
            self.device.swipe(swipe_x1, card_y, swipe_x2, card_y, 900)
            self.sleep(0.9)
            img = self._capture_image("friend")
            active = self.vision.detect_active_card_center(img)
            if active is None:
                return False
            next_x = min(clamp_max_x, active + card_step)
        self._log(f"切换下一位好友：当前卡片中心 x={active}，点击 x={next_x}")
        self.device.click(int(next_x), int(card_y))
        self.sleep(2.2)
        img = self._capture_image("friend")
        new_active = self.vision.detect_active_card_center(img)
        if new_active is None:
            return False
        self._log(f"切换后卡片中心 x={new_active}")
        return True

    def ensure_friend_garden(self) -> bool:
        img = self._capture_image("friend")
        state = self.vision.detect_state(img)
        if self.vision.is_friend_garden(img, state):
            return True
        if not self.ensure_garden():
            return False
        img = self._capture_image("friend")
        self._log("从本家花园进入好友列表，拜访第一位好友")
        self.device.click(*self._friends_button_point(img))
        self.sleep(1.3)
        self.device.click(*self._first_visit_point())
        self.sleep(2.6)
        img = self._capture_image("friend")
        state = self.vision.detect_state(img)
        return self.vision.is_friend_garden(img, state)

    def tour_friends(self, limit: int | None = None) -> int:
        """从当前或本家花园开始，依次切换好友并自动采集。"""
        self.stop_event.clear()
        if hasattr(self.device, "set_stop_event"):
            self.device.set_stop_event(self.stop_event)
        total = 0
        try:
            self.connect()
            limit = max(1, int(limit or self.cfg.friend_tour_limit))
            if not self.ensure_friend_garden():
                if self.stop_event.is_set():
                    self._log("收到停止指令，已立即中止")
                    self._status("已停止")
                    return 0
                self._log("未能进入好友花园")
                return 0
            visited = 0
            while visited < limit and not self.stop_event.is_set():
                visited += 1
                self._log(f"—— 好友巡游 {visited}/{limit} ——")
                total += self.collect_current_friend(reset_stop=False)
                if visited >= limit or self.stop_event.is_set():
                    break
                if not self.switch_next_friend():
                    self._log("没有更多可见好友或切换失败，结束巡游")
                    break
                if self.sleep(1.2):
                    break
            if not self.stop_event.is_set():
                try:
                    opened, _, img = self._panel_open(1)
                    if opened:
                        self._tap_background()
                        self.sleep(0.6)
                        img = self._capture_image("friend")
                    for _ in range(3):
                        if self.stop_event.is_set():
                            break
                        self.device.click(*self._go_home_point(img))
                        if self.sleep(1.5):
                            break
                        img = self._capture_image("friend")
                        st = self.vision.detect_state(img)
                        if st["garden"]:
                            break
                except HdcStoppedError:
                    raise
                except HdcError:
                    pass
            if self.stop_event.is_set():
                self._log("收到停止指令，已立即中止")
                self._status("已停止")
                return total
            self._status(f"好友巡游完成：共采集约 {total} 朵")
            self._log(f"好友巡游结束，共采集约 {total} 朵")
            return total
        except HdcStoppedError:
            self._log("收到停止指令，已立即中止")
            self._status("已停止")
            return total

    # ---------- 主循环 ----------
    def _after_harvest_plant(self) -> bool:
        if not self.ensure_garden():
            return False
        return self.plant_all()

    def run_forever(self) -> None:
        """自动种植主循环：收获成熟 -> 播种 -> 等待成熟，严守 M1 保活守卫、二级弹层关闭、重启兜底与秒停响应。"""
        self.stop_event.clear()
        if hasattr(self.device, "set_stop_event"):
            self.device.set_stop_event(self.stop_event)
        try:
            self.connect()
        except HdcStoppedError:
            self._log("收到停止指令，已立即中止")
            self._status("已停止")
            return
        except HdcError as exc:
            self._status("连接失败")
            self._log(f"连接失败：{exc}")
            return

        self.use_visual = crops.has_mature_template(self.cfg.crop_name)
        self.keep_awake_clicks = 0
        self.recovery.reset()
        self.mark_user_activity()
        next_check = 0.0
        waiting_since: float | None = None
        allow_keep_awake = False
        round_no = 0
        safe_pt = self._safe_sky_point()
        keep_awake_desc = (
            f"开启（每 {self.cfg.keep_awake_interval} 秒点击安全天空点 {safe_pt}）"
            if self.cfg.keep_awake_enabled
            else "关闭"
        )
        self._status("运行中")
        self._log(
            f"自动循环启动：{self.cfg.crop_name}，成熟 {self.cfg.maturity_seconds} 秒，"
            f"识别方式：{'视觉模板' if self.use_visual else '点地块探测'}，"
            f"屏幕：{self.metrics.width}×{self.metrics.height}，档案：{self.profile.profile_id}，"
            f"点击间隔 {self.cfg.click_interval_ms} ms，已解锁地块 {self.unlocked_count} 块，"
            f"重启兜底：超时 {self.cfg.relaunch_timeout_sec} 秒 / 最多 {self.cfg.relaunch_max_retries} 次，"
            f"防休眠保活：{keep_awake_desc}"
        )
        while not self.stop_event.is_set():
            now = time.monotonic()
            if now < next_check:
                wait_sec = next_check - now
                use_keep_awake = allow_keep_awake and not self.recovery.in_l4_backoff
                if wait_sec >= 2.0:
                    stage_name = "安全退避" if self.recovery.in_l4_backoff else "等待成熟"
                    self._log(
                        f"阶段 [{stage_name}]：剩余 {wait_sec:.0f} 秒进入下一轮检测"
                        f"（防休眠保活：{'开启' if use_keep_awake else '暂停'}）"
                    )
                try:
                    interrupted = (
                        self.wait_with_keep_awake(wait_sec)
                        if use_keep_awake
                        else self.sleep(wait_sec)
                    )
                except HdcStoppedError:
                    self._log("收到停止指令，已立即中止")
                    break
                if interrupted:
                    break
                continue
            allow_keep_awake = False
            round_no += 1
            self._log(f"—— 第 {round_no} 轮自动循环开始 ——")
            try:
                if not self.ensure_garden():
                    if self.stop_event.is_set():
                        self._log("收到停止指令，已立即中止")
                        break
                    allow_keep_awake = False
                    if self.recovery.last_level == RecoveryLevel.L4:
                        backoff = float(self.recovery.backoff_seconds)
                        next_check = time.monotonic() + backoff
                    else:
                        next_check = time.monotonic() + 5
                    continue
                if self.stop_event.is_set():
                    self._log("收到停止指令，已立即中止")
                    break
                img, state, _ = self.screenshot_state()
                ok_clean, _, _ = self._is_trusted_clean_garden(img, state)
                if not ok_clean:
                    self._dismiss_overlay()
                    if self.stop_event.is_set():
                        self._log("收到停止指令，已立即中止")
                        break
                    img, state, _ = self.screenshot_state()
                    ok_clean, _, _ = self._is_trusted_clean_garden(img, state)
                if not ok_clean:
                    self._log("花园画面未处于可操作状态，稍后重试")
                    allow_keep_awake = False
                    next_check = time.monotonic() + 5
                    continue
                self.recovery.record_success()

                if self.use_visual:
                    flowers = self.vision.find_mature_flowers(img)
                    if flowers:
                        waiting_since = None
                        self._log(f"第 {round_no} 轮：检测到 {len(flowers)} 朵成熟{self.cfg.crop_name}")
                        if not self.harvest_all(img, flowers):
                            self.mark_user_activity()
                            if self.stop_event.is_set():
                                self._log("收到停止指令，已立即中止")
                                break
                            allow_keep_awake = False
                            next_check = time.monotonic() + max(8, self.cfg.check_interval)
                            continue
                        self.mark_user_activity()
                        if self.stop_event.is_set():
                            self._log("收到停止指令，已立即中止")
                            break
                        if self._after_harvest_plant():
                            self.mark_user_activity()
                            waiting_since = time.monotonic()
                            allow_keep_awake = True
                            next_check = waiting_since + self.cfg.maturity_seconds + 2
                        else:
                            allow_keep_awake = False
                            next_check = time.monotonic() + max(8, self.cfg.check_interval)
                        continue
                    if waiting_since is not None and now < waiting_since + self.cfg.maturity_seconds + 90:
                        allow_keep_awake = True
                        next_check = time.monotonic() + self.cfg.check_interval
                        self._status("等待作物成熟")
                        continue
                else:
                    if waiting_since is not None and now < waiting_since + self.cfg.maturity_seconds:
                        allow_keep_awake = True
                        next_check = waiting_since + self.cfg.maturity_seconds + 2
                        self._status("等待作物成熟")
                        continue

                self._status("探查花园状态")
                probe = self.probe_state()
                if self.stop_event.is_set():
                    self._log("收到停止指令，已立即中止")
                    break
                self.mark_user_activity()
                self._log(f"第 {round_no} 轮花园探测结果：{probe}")
                if probe == "mature":
                    waiting_since = None
                    ok = self.harvest_generic()
                    if self.stop_event.is_set():
                        self._log("收到停止指令，已立即中止")
                        break
                    if not ok and self.use_visual:
                        img2, st2, _ = self.screenshot_state()
                        ok_harvest_check, _, _ = self._is_trusted_clean_garden(img2, st2)
                        if ok_harvest_check:
                            fl = self.vision.find_mature_flowers(img2)
                            ok = bool(fl) and self.harvest_all(img2, fl)
                    self.mark_user_activity()
                    if self.stop_event.is_set():
                        self._log("收到停止指令，已立即中止")
                        break
                    if ok and self._after_harvest_plant():
                        self.mark_user_activity()
                        waiting_since = time.monotonic()
                        allow_keep_awake = True
                        next_check = waiting_since + self.cfg.maturity_seconds + 2
                    else:
                        allow_keep_awake = False
                        next_check = time.monotonic() + max(8, self.cfg.check_interval)
                elif probe == "empty":
                    if self.plant_all():
                        self.mark_user_activity()
                        waiting_since = time.monotonic()
                        allow_keep_awake = True
                        next_check = waiting_since + self.cfg.maturity_seconds + 2
                    else:
                        allow_keep_awake = False
                        next_check = time.monotonic() + max(8, self.cfg.check_interval)
                elif probe == "growing":
                    waiting_since = waiting_since or time.monotonic()
                    allow_keep_awake = True
                    next_check = time.monotonic() + self.cfg.check_interval
                    self._status("等待作物成熟")
                else:
                    waiting_since = waiting_since or time.monotonic()
                    allow_keep_awake = False
                    next_check = time.monotonic() + self.cfg.check_interval
                    self._status("等待作物成熟")
            except HdcStoppedError:
                self._log("收到停止指令，已立即中止")
                break
            except HdcError as exc:
                if self.stop_event.is_set():
                    self._log("收到停止指令，已立即中止")
                    break
                self._log(f"HDC 错误：{exc}")
                self._status("连接异常，重试中")
                try:
                    self.connect()
                except HdcStoppedError:
                    self._log("收到停止指令，已立即中止")
                    break
                except HdcError:
                    pass
                allow_keep_awake = False
                next_check = time.monotonic() + 5
            except Exception as exc:
                self._log(f"运行异常：{type(exc).__name__}: {exc}")
                allow_keep_awake = False
                next_check = time.monotonic() + 5
        self._status("已停止")
        self._log("自动循环已停止")

    def run_once(self) -> bool:
        """手动执行一轮：有成熟就收+种，没有就探测空地并播种。"""
        self.stop_event.clear()
        if hasattr(self.device, "set_stop_event"):
            self.device.set_stop_event(self.stop_event)
        try:
            self.connect()
            if not self.ensure_garden():
                if self.stop_event.is_set():
                    self._log("收到停止指令，已立即中止")
                return False
            self.use_visual = crops.has_mature_template(self.cfg.crop_name)
            img, state, _ = self.screenshot_state()
            ok_once, _, _ = self._is_trusted_clean_garden(img, state)
            if not ok_once:
                self._dismiss_overlay()
                if self.stop_event.is_set():
                    self._log("收到停止指令，已立即中止")
                    return False
                img, state, _ = self.screenshot_state()
                ok_once, _, _ = self._is_trusted_clean_garden(img, state)
                if not ok_once:
                    self._log("花园画面未处于可操作状态，中止本轮")
                    return False
            if self.use_visual:
                flowers = self.vision.find_mature_flowers(img)
                if flowers:
                    if not self.harvest_all(img, flowers):
                        return False
                    return self._after_harvest_plant()
            probe = self.probe_state()
            if self.stop_event.is_set():
                self._log("收到停止指令，已立即中止")
                return False
            self._log(f"花园探测结果：{probe}")
            if probe == "mature":
                if not self.harvest_generic():
                    return False
                return self._after_harvest_plant()
            if probe == "empty":
                return self.plant_all()
            self._log(f"当前花园无需操作（probe={probe}）")
            return True
        except HdcStoppedError:
            self._log("收到停止指令，已立即中止")
            self._status("已停止")
            return False
