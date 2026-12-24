"""自动化引擎：分辨率自适应 + 多模板换皮降级 + 分级自愈状态机。"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import cv2
from PIL import Image

from . import crops
from .config import Config, DEFAULT_SCREEN, LOGS_DIR, MIN_KEEP_AWAKE_INTERVAL
from .device import HdcDevice, HdcError, mask_serial
from .metrics import BASE_METRICS, ScreenMetrics
from .profiles import DeviceProfile, device_profile_id
from .recovery import RecoveryLevel, RecoveryManager
from .vision import Vision, imread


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
            if isinstance(data.get("unlocked_count"), int):
                self.unlocked_count = max(1, min(24, data["unlocked_count"]))
        except (OSError, ValueError, TypeError):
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
        # 仅在显式 usb 模式下才自动记忆非 TCP 的 USB 序列号；auto / wireless 模式不把动态设备钉死写入 config.json
        if not self.cfg.device and self.cfg.connection_mode == "usb" and ":" not in target:
            self.cfg.device = target
            try:
                self.cfg.save()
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

    # ---------- 页面准备（接入自愈状态机 L0-L4） ----------
    def ensure_garden(self) -> bool:
        """确保手机停在干净的花园主页（无弹层），连续异常时走 L0-L4 分级自愈。"""
        max_attempts = max(4, self.recovery.max_failures + 1)
        for _attempt in range(max_attempts):
            if self.stop_event.is_set():
                return False
            img, state, _ = self.screenshot_state()
            if state["seedbar"] or state["basket"]:
                self._log(f"关闭当前弹层（seed={state['seedbar_score']:.2f}, basket={state['basket_score']:.2f}）")
                self._tap_background()
                self.sleep(0.8)
                continue
            if state["garden"]:
                self.recovery.record_success()
                return True

            # 非花园且非已知种子栏/收获篮弹层：统一交由 L0-L4 分级自愈状态机处理，绝不绕过或饿死自愈
            rec = self.recovery.recover(
                img_bgr=img,
                device=self.device,
                vision=self.vision,
                metrics=self.metrics,
                safe_point=self._safe_sky_point(),
                auto_launch=self.cfg.auto_launch,
                sleep_fn=self.sleep,
                log_fn=self._log,
            )
            if rec.should_abort_round:
                self._status("连续失败，安全退避中（需人工检查）")
                return False
            if self.stop_event.is_set():
                return False
        img, state, _ = self.screenshot_state()
        if state["garden"]:
            self.recovery.record_success()
            return True
        return False

    def _tap_background(self) -> None:
        x, y = self._safe_sky_point()
        self.device.click(x, y)
        self.mark_user_activity()

    def _dismiss_overlay(self) -> None:
        for _ in range(3):
            try:
                _img, state, _ = self.screenshot_state()
            except HdcError:
                return
            if not (state["seedbar"] or state["basket"]) and state["garden"]:
                return
            self._tap_background()
            self.sleep(0.7)

    # ---------- 收获 ----------
    def _click_basket_until_closed(self) -> int:
        """不断点击底部收获篮，直到面板自动关闭。"""
        clicks = 0
        limit = max(26, self.unlocked_count + 6)
        while clicks < limit and not self.stop_event.is_set():
            _img, state, _ = self.screenshot_state()
            if not state["basket"] or state["basket_center"] is None:
                break
            self.device.click(*state["basket_center"])
            clicks += 1
            self.sleep(max(0.40, self.cfg.click_interval_ms / 1000 - 0.30))
        self.sleep(0.5)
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
            self.device.click(f["x"], f["y"])
            self.sleep(0.75)
            _img, state, _ = self.screenshot_state()
            if state["basket"]:
                opened = True
                break
            self._tap_background()
            self.sleep(0.55)
        if not opened:
            self._log("点击成熟地块后未出现收获篮，稍后重试")
            self._dismiss_overlay()
            return False

        clicks = self._click_basket_until_closed()
        if clicks <= 0:
            self._log("收获篮未能生效（点击 0 次）")
            return False
        self.recovery.record_success()
        self._status("收获完成")
        self._log(f"收获完成：连点收获篮 {clicks} 次")
        return True

    # ---------- 通用（不依赖作物外观）：点地块看反应 ----------
    def _plot_candidates(self, img) -> list[tuple[int, int]]:
        g = self.vision.guess_plot_point(img)
        if not g:
            return []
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
        pts: list[tuple[int, int]] = []
        for dx, dy in offsets:
            px = int(round(gx + dx * s))
            py = int(round(gy + dy * s))
            if margin < px < w - margin and m.top_safe_y < py < m.bottom_safe_y - margin:
                pts.append((px, py))
        return pts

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
        img, state, _ = self.screenshot_state()
        if not state["clean"]:
            return "unknown"
        for x, y in self._plot_candidates(img):
            if self.stop_event.is_set():
                return "unknown"
            self.device.click(x, y)
            self.sleep(0.75)
            img2, st, _ = self.screenshot_state()
            if st["basket"]:
                self._tap_background()
                self.sleep(0.55)
                self.recovery.record_success()
                return "mature"
            if st["seedbar"]:
                self._tap_background()
                self.sleep(0.55)
                self.recovery.record_success()
                return "empty"
            if self._local_changed(img, img2, x, y):
                self._tap_background()
                self.sleep(0.55)
                self.recovery.record_success()
                return "growing"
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
        """点击空地打开种子栏，连点目标作物图标完成播种。"""
        self._dismiss_overlay()
        img, state, _ = self.screenshot_state()
        if not state["garden"]:
            self._log("播种前不在干净花园页面")
            return False
        if self.vision.find_mature_flowers(img):
            self._log("播种前仍有成熟作物，跳过播种")
            return False
        guess = self.vision.guess_plot_point(img)
        if guess is None:
            self._log("无法定位空地（未找到土壤区域）")
            return False
        opened = False
        gx, gy = guess
        s = self.metrics.scale
        offsets = [(0, 0), (-45, 0), (45, 0), (0, -30), (0, 30), (-90, -30), (90, 30)]
        for dx, dy in offsets:
            if self.stop_event.is_set():
                return False
            cx, cy = self.metrics.clamp_point(gx + dx * s, gy + dy * s)
            self.device.click(cx, cy)
            self.sleep(0.75)
            img, state, _ = self.screenshot_state()
            if state["seedbar"]:
                opened = True
                break
            if state["basket"]:
                self._log("空地候选点实际是成熟作物，先关闭")
                self._tap_background()
                self.sleep(0.5)
        if not opened:
            self._log("点击空地后未打开种子栏")
            self._dismiss_overlay()
            return False

        count = self.unlocked_count
        img, state, _ = self.screenshot_state()
        seed_xy, seed_score = self.vision.find_seed_icon(img, self.cfg.crop_name)
        if seed_xy is None:
            self._log(
                f"种子栏中暂未找到「{self.cfg.crop_name}」图标（匹配度 {seed_score:.2f}），尝试滑动种子栏"
            )
            seed_hint_y = self.profile.resolve_point("seed_icon_hint", self.metrics)[1]
            sx_right = int(round(self.metrics.width * 0.74))
            sx_left = int(round(self.metrics.width * 0.36))
            for direction in (-1, 1):
                for _ in range(4):
                    if direction < 0:
                        self.device.swipe(sx_right, seed_hint_y, sx_left, seed_hint_y, 900)
                    else:
                        self.device.swipe(sx_left, seed_hint_y, sx_right, seed_hint_y, 900)
                    self.sleep(0.6)
                    img, state, _ = self.screenshot_state()
                    seed_xy, seed_score = self.vision.find_seed_icon(img, self.cfg.crop_name)
                    if seed_xy is not None:
                        break
                if seed_xy is not None:
                    break
        if seed_xy is None:
            if not crops.seed_template_exists(self.cfg.crop_name):
                self._log(
                    f"作物「{self.cfg.crop_name}」尚未配置种子图标：请在图形界面点击「采集种子图标」完成校准"
                )
            else:
                self._log(f"在当前种子栏未找到「{self.cfg.crop_name}」图标（匹配度 {seed_score:.2f}）")
            self._dismiss_overlay()
            return False
        self._status(f"开始播种 {count} 块地")
        self._log(
            f"种子栏已打开：连点 {self.cfg.crop_name} 图标 {count} 次 @ {seed_xy}（匹配度 {seed_score:.2f}）"
        )
        for i in range(count):
            if self.stop_event.is_set():
                return False
            self.device.click(*seed_xy)
            if i + 1 < count and self.sleep(self.cfg.click_interval_ms / 1000):
                return False
        self.sleep(1.2)
        self._dismiss_overlay()
        _img, state, _ = self.screenshot_state()
        if state["garden"]:
            self.recovery.record_success()
            self._status("播种完成，等待成熟")
            self._log("播种完成")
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

    def collect_current_friend(self) -> int:
        """采集当前所在好友花园里所有可采集的成熟花。"""
        self.stop_event.clear()
        opened, _, img = self._panel_open(2)
        if opened:
            self._tap_background()
            self.sleep(0.6)
            img = self._capture_image("friend")
        state = self.vision.detect_state(img)
        if not self.vision.is_friend_garden(img, state):
            self._log("当前不在好友花园，无法采集")
            return 0
        total = 0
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
                    self.device.click(m["x"], m["y"])
                    self.sleep(0.7)
                    opened, bcenter, img = self._panel_open(2)
                    if opened:
                        break
                    self._tap_background()
                    self.sleep(0.45)
            if not opened or bcenter is None:
                self._log("点击小剪刀后未出现大剪刀面板")
                break
            clicks = 0
            self._log(f"逐次点击大剪刀 @ {bcenter}（面板消失即停）")
            while clicks < 26 and not self.stop_event.is_set():
                img_now = self._capture_image("friend")
                res_now = self.vision.match_big_scissors(img_now)
                if not res_now.found or res_now.center is None:
                    self.sleep(0.5)
                    img_now = self._capture_image("friend")
                    res_now = self.vision.match_big_scissors(img_now)
                    if not res_now.found or res_now.center is None:
                        break
                self.device.click(*res_now.center)
                clicks += 1
                self.sleep(0.55)
            total += clicks
            self._log(f"本轮有效点击 {clicks} 次，累计 {total} 次")
            self.sleep(0.5)
            opened, _, img = self._panel_open(1)
            if opened:
                self._tap_background()
                self.sleep(0.7)
                img = self._capture_image("friend")
            left = self.vision.find_friend_markers(img)
            self._log(f"本轮后剩余剪刀标记 {len(left)} 个")
            if not left or clicks == 0:
                break
        opened, _, _ = self._panel_open(1)
        if opened:
            self._tap_background()
            self.sleep(0.6)
        self._status(f"好友采集完成（约 {total} 朵）")
        self._log(f"当前好友采集结束，约 {total} 朵")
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
        self.connect()
        limit = max(1, int(limit or self.cfg.friend_tour_limit))
        if not self.ensure_friend_garden():
            self._log("未能进入好友花园")
            return 0
        total = 0
        visited = 0
        while visited < limit and not self.stop_event.is_set():
            visited += 1
            self._log(f"—— 好友巡游 {visited}/{limit} ——")
            total += self.collect_current_friend()
            if visited >= limit or self.stop_event.is_set():
                break
            if not self.switch_next_friend():
                self._log("没有更多可见好友或切换失败，结束巡游")
                break
            self.sleep(1.2)
        try:
            opened, _, img = self._panel_open(1)
            if opened:
                self._tap_background()
                self.sleep(0.6)
                img = self._capture_image("friend")
            for _ in range(3):
                self.device.click(*self._go_home_point(img))
                self.sleep(1.5)
                img = self._capture_image("friend")
                st = self.vision.detect_state(img)
                if st["garden"]:
                    break
        except HdcError:
            pass
        self._status(f"好友巡游完成：共采集约 {total} 朵")
        self._log(f"好友巡游结束，共采集约 {total} 朵")
        return total

    # ---------- 主循环 ----------
    def _after_harvest_plant(self) -> bool:
        if not self.ensure_garden():
            return False
        return self.plant_all()

    def run_forever(self) -> None:
        """自动种植主循环：收获成熟 -> 播种 -> 等待成熟，严守 M1 保活守卫与 L4 安全退避。"""
        self.stop_event.clear()
        try:
            self.connect()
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
            f"防休眠保活：{keep_awake_desc}"
        )
        while not self.stop_event.is_set():
            now = time.monotonic()
            if now < next_check:
                interrupted = (
                    self.wait_with_keep_awake(next_check - now)
                    if allow_keep_awake and not self.recovery.in_l4_backoff
                    else self.sleep(next_check - now)
                )
                if interrupted:
                    break
                continue
            allow_keep_awake = False
            try:
                if not self.ensure_garden():
                    allow_keep_awake = False
                    if self.recovery.last_level == RecoveryLevel.L4:
                        backoff = float(self.recovery.backoff_seconds)
                        next_check = time.monotonic() + backoff
                    else:
                        next_check = time.monotonic() + 5
                    continue
                img, state, _ = self.screenshot_state()
                if not state["clean"]:
                    self._dismiss_overlay()
                    img, state, _ = self.screenshot_state()
                if not state["clean"]:
                    self._log("花园画面未处于可操作状态，稍后重试")
                    allow_keep_awake = False
                    next_check = time.monotonic() + 5
                    continue
                self.recovery.record_success()

                if self.use_visual:
                    flowers = self.vision.find_mature_flowers(img)
                    if flowers:
                        waiting_since = None
                        self._log(f"检测到 {len(flowers)} 朵成熟{self.cfg.crop_name}")
                        if not self.harvest_all(img, flowers):
                            self.mark_user_activity()
                            if self.stop_event.is_set():
                                break
                            allow_keep_awake = False
                            next_check = time.monotonic() + max(8, self.cfg.check_interval)
                            continue
                        self.mark_user_activity()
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
                self.mark_user_activity()
                self._log(f"花园探测结果：{probe}")
                if probe == "mature":
                    waiting_since = None
                    ok = self.harvest_generic()
                    if not ok and self.use_visual:
                        img2, st2, _ = self.screenshot_state()
                        if st2["clean"]:
                            fl = self.vision.find_mature_flowers(img2)
                            ok = bool(fl) and self.harvest_all(img2, fl)
                    self.mark_user_activity()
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
            except HdcError as exc:
                self._log(f"HDC 错误：{exc}")
                self._status("连接异常，重试中")
                try:
                    self.connect()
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
        self.connect()
        if not self.ensure_garden():
            return False
        self.use_visual = crops.has_mature_template(self.cfg.crop_name)
        img, state, _ = self.screenshot_state()
        if not state["clean"]:
            self._dismiss_overlay()
            img, state, _ = self.screenshot_state()
        if self.use_visual:
            flowers = self.vision.find_mature_flowers(img)
            if flowers:
                if not self.harvest_all(img, flowers):
                    return False
                return self._after_harvest_plant()
        probe = self.probe_state()
        self._log(f"花园探测结果：{probe}")
        if probe == "mature":
            if not self.harvest_generic():
                return False
            return self._after_harvest_plant()
        if probe == "empty":
            return self.plant_all()
        self._log(f"当前花园无需操作（probe={probe}）")
        return True
