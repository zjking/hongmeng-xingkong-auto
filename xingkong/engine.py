"""自动化引擎：一轮完整的 检测 -> 收获 -> 播种 流程。"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from . import crops
from .config import Config, LOGS_DIR, MIN_KEEP_AWAKE_INTERVAL, STAR_BUNDLE
from .device import HdcDevice, HdcError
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
    def __init__(self, cfg: Config, log=None, on_status=None):
        self.cfg = cfg
        self.log = log or (lambda msg: None)
        self.logger = setup_logger()
        self.on_status = on_status or (lambda text: None)
        self.stop_event = threading.Event()
        self.device = HdcDevice(cfg.hdc_path, cfg.device)
        self.vision = Vision()
        self.unlocked_count = 20
        self.use_visual = crops.has_mature_template(cfg.crop_name)
        self._last_keep_awake_mono: float = time.monotonic()
        self.keep_awake_clicks: int = 0
        self._wait_slice_seconds: float = 0.25
        self._load_calibration()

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
        """防休眠保活：点击安全天空点并做好单次 HDC 容错与日志记录。"""
        x, y = self.cfg.background_point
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
        target = self.device.connect(self.cfg.device)
        if not self.cfg.device:
            self.cfg.device = target
            try:
                self.cfg.save()
            except OSError:
                pass
        self._log(f"HDC 已连接：{target}")
        return target

    def screenshot_state(self):
        path = self.device.screenshot("now")
        img = imread(path)
        state = self.vision.detect_state(img)
        return img, state, path

    # ---------- 页面准备 ----------
    def ensure_garden(self) -> bool:
        """确保手机停在干净的花园主页（无弹层）。"""
        for attempt in range(6):
            if self.stop_event.is_set():
                return False
            img, state, _ = self.screenshot_state()
            if state["seedbar"] or state["basket"]:
                self._log(f"关闭当前弹层（seed={state['seedbar_score']:.2f}, basket={state['basket_score']:.2f}）")
                self._tap_background()
                self.sleep(0.8)
                continue
            if state["garden"]:
                return True
            # 可能是被弹层压暗的页面，或其它页面
            if state["go_score"] >= 0.52:
                self._log("页面疑似有遮挡/弹层，点击空白处关闭")
                self._tap_background()
                self.sleep(0.8)
                continue
            if self.cfg.auto_launch and attempt in (0, 3):
                self._log("鸿蒙星空不在前台，尝试拉起")
                try:
                    self.device.start_star()
                except HdcError as exc:
                    self._log(f"拉起失败：{exc}")
                self.sleep(2.5)
                continue
            self._log("当前不在鸿蒙星空花园页面，请解锁手机并停留在自己的花园")
            self.sleep(2.0)
        img, state, _ = self.screenshot_state()
        return bool(state["garden"])

    def _tap_background(self) -> None:
        x, y = self.cfg.background_point
        self.device.click(x, y)
        self.mark_user_activity()

    def _dismiss_overlay(self) -> None:
        for _ in range(3):
            try:
                img, state, _ = self.screenshot_state()
            except HdcError:
                return
            if not (state["seedbar"] or state["basket"]) and state["garden"]:
                return
            self._tap_background()
            self.sleep(0.7)

    # ---------- 收获 ----------
    def _click_basket_until_closed(self) -> int:
        """不断点击底部收获篮，直到面板自动关闭（游戏在最后一块收完后面板会关闭）。"""
        clicks = 0
        limit = max(26, self.unlocked_count + 6)
        while clicks < limit and not self.stop_event.is_set():
            img, state, _ = self.screenshot_state()
            if not state["basket"] or state["basket_center"] is None:
                break
            self.device.click(*state["basket_center"])
            clicks += 1
            self.sleep(max(0.40, self.cfg.click_interval_ms / 1000 - 0.30))
        self.sleep(0.5)
        img, state, _ = self.screenshot_state()
        if state["basket"]:
            self._tap_background()
            self.sleep(0.6)
        return clicks

    def harvest_all(self, img, flowers: list[dict]) -> bool:
        """点击成熟花盘打开收获篮，然后逐次点击直到全部收完。"""
        if not flowers:
            return True
        total = len(flowers)
        self._status(f"发现 {total} 块成熟作物，开始收获")
        self._log(f"成熟作物 {total} 块：{[ (f['x'], f['y']) for f in flowers][:6]} ...")

        opened = False
        for f in sorted(flowers, key=lambda it: -it["score"])[:4]:
            self.device.click(f["x"], f["y"])
            self.sleep(0.75)
            img, state, _ = self.screenshot_state()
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
        raw = [
            (gx, gy),
            (gx - 45, gy - 18),
            (gx + 45, gy + 18),
            (gx - 80, gy + 40),
            (gx + 80, gy - 40),
            (gx, gy - 45),
            (gx, gy + 45),
        ]
        return [(x, y) for x, y in raw if 20 < x < w - 20 and 20 < y < h - 20]

    @staticmethod
    def _local_changed(before, after, x: int, y: int) -> bool:
        h, w = before.shape[:2]
        x0, x1 = max(0, x - 420), min(w, x + 420)
        y0, y1 = max(0, y - 480), min(h, y + 180)
        if x1 <= x0 or y1 <= y0:
            return False
        diff = cv2.absdiff(before[y0:y1, x0:x1], after[y0:y1, x0:x1]).max(axis=2)
        return int((diff > 45).sum()) > 2500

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
                return "mature"
            if st["seedbar"]:
                self._tap_background()
                self.sleep(0.55)
                return "empty"
            if self._local_changed(img, img2, x, y):
                # 打开了倒计时/其它弹层，点空白关闭
                self._tap_background()
                self.sleep(0.55)
                return "growing"
            # 画面没变化：可能点到了空地外的缝隙，换下一个候选点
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
        self._status("收获完成")
        self._log(f"通用收获完成：连点收获篮 {clicks} 次")
        return True

    # ---------- 播种 ----------
    def plant_all(self) -> bool:
        """点击空地打开种子栏，连点向日葵图标完成播种。"""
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
        # 打开种子栏：用土壤质心，必要时在附近微调
        opened = False
        gx, gy = guess
        candidates = [
            (gx, gy),
            (gx - 45, gy),
            (gx + 45, gy),
            (gx, gy - 30),
            (gx, gy + 30),
            (gx - 90, gy - 30),
            (gx + 90, gy + 30),
        ]
        for cx, cy in candidates:
            if self.stop_event.is_set():
                return False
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
            y = int(img.shape[0] * 0.877)
            for direction in (-1, 1):
                for _ in range(4):
                    if direction < 0:
                        self.device.swipe(980, y, 480, y, 900)
                    else:
                        self.device.swipe(480, y, 980, y, 900)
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
        img, state, _ = self.screenshot_state()
        if state["garden"]:
            self._status("播种完成，等待成熟")
            self._log("播种完成")
            return True
        self._log("播种后未回到干净花园")
        return False

    # ---------- 好友花园采集 ----------
    def _panel_open(self, tries: int = 2):
        """检测大剪刀面板：返回 (是否打开, 按钮中心, 截图)。连续低分才判关闭，避免动画误判。"""
        img = None
        for i in range(max(1, tries)):
            img = imread(self.device.screenshot("friend"))
            score, center = self.vision.detect_big_scissors(img)
            if score >= 0.75 and center is not None:
                return True, center, img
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
            img = imread(self.device.screenshot("friend"))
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
                img_now = imread(self.device.screenshot("friend"))
                bscore_now, bcenter_now = self.vision.detect_big_scissors(img_now)
                if bscore_now < 0.75 or bcenter_now is None:
                    # 收花动画可能让面板短暂消失，再取一张确认
                    self.sleep(0.5)
                    img_now = imread(self.device.screenshot("friend"))
                    bscore_now, bcenter_now = self.vision.detect_big_scissors(img_now)
                    if bscore_now < 0.75 or bcenter_now is None:
                        break
                self.device.click(*bcenter_now)
                clicks += 1
                self.sleep(0.55)
            total += clicks
            self._log(f"本轮有效点击 {clicks} 次，累计 {total} 次")
            self.sleep(0.5)
            opened, _, img = self._panel_open(1)
            if opened:
                self._tap_background()
                self.sleep(0.7)
                img = imread(self.device.screenshot("friend"))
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
        """切换到好友花园底部卡片条中的下一位好友。"""
        self._tap_background()
        self.sleep(0.5)
        img = imread(self.device.screenshot("friend"))
        active = self.vision.detect_active_card_center(img)
        if active is None:
            self._tap_background()
            self.sleep(0.5)
            img = imread(self.device.screenshot("friend"))
            active = self.vision.detect_active_card_center(img)
        if active is None:
            return False
        next_x = active + self.cfg.friend_card_step
        if next_x > 1180:
            self._log("滑动底部好友卡片条，寻找下一位好友")
            self.device.swipe(1080, self.cfg.friend_card_y, 760, self.cfg.friend_card_y, 900)
            self.sleep(0.9)
            img = imread(self.device.screenshot("friend"))
            active = self.vision.detect_active_card_center(img)
            if active is None:
                return False
            next_x = min(1210, active + self.cfg.friend_card_step)
        self._log(f"切换下一位好友：当前卡片中心 x={active}，点击 x={next_x}")
        self.device.click(int(next_x), self.cfg.friend_card_y)
        self.sleep(2.2)
        img = imread(self.device.screenshot("friend"))
        new_active = self.vision.detect_active_card_center(img)
        if new_active is None:
            return False
        self._log(f"切换后卡片中心 x={new_active}")
        return True

    def ensure_friend_garden(self) -> bool:
        img = imread(self.device.screenshot("friend"))
        state = self.vision.detect_state(img)
        if self.vision.is_friend_garden(img, state):
            return True
        if not self.ensure_garden():
            return False
        self._log("从本家花园进入好友列表，拜访第一位好友")
        self.device.click(*self.cfg.friends_button)
        self.sleep(1.3)
        self.device.click(*self.cfg.first_visit_button)
        self.sleep(2.6)
        img = imread(self.device.screenshot("friend"))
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
            opened, _, _ = self._panel_open(1)
            if opened:
                self._tap_background()
                self.sleep(0.6)
            for _ in range(3):
                self.device.click(*self.cfg.go_home_button)
                self.sleep(1.5)
                img = imread(self.device.screenshot("friend"))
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
        """收获或空地确认后：清理页面并执行播种，返回是否成功。"""
        if not self.ensure_garden():
            return False
        return self.plant_all()

    def run_forever(self) -> None:
        """自动种植主循环：收获成熟 -> 播种 -> 等待成熟，循环往复。"""
        self.stop_event.clear()
        try:
            self.connect()
        except HdcError as exc:
            self._status("连接失败")
            self._log(f"连接失败：{exc}")
            return

        self.use_visual = crops.has_mature_template(self.cfg.crop_name)
        self.keep_awake_clicks = 0
        self.mark_user_activity()
        next_check = 0.0
        waiting_since: float | None = None
        allow_keep_awake = False
        keep_awake_desc = (
            f"开启（每 {self.cfg.keep_awake_interval} 秒点击安全天空点 {self.cfg.background_point}）"
            if self.cfg.keep_awake_enabled
            else "关闭"
        )
        self._status("运行中")
        self._log(
            f"自动循环启动：{self.cfg.crop_name}，成熟 {self.cfg.maturity_seconds} 秒，"
            f"识别方式：{'视觉模板' if self.use_visual else '点地块探测'}，"
            f"点击间隔 {self.cfg.click_interval_ms} ms，已解锁地块 {self.unlocked_count} 块，"
            f"防休眠保活：{keep_awake_desc}"
        )
        while not self.stop_event.is_set():
            now = time.monotonic()
            if now < next_check:
                interrupted = (
                    self.wait_with_keep_awake(next_check - now)
                    if allow_keep_awake
                    else self.sleep(next_check - now)
                )
                if interrupted:
                    break
                continue
            allow_keep_awake = False
            try:
                if not self.ensure_garden():
                    allow_keep_awake = False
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
                    # 视觉路径下：确认处于干净花园的等待期内启用保活
                    if waiting_since is not None and now < waiting_since + self.cfg.maturity_seconds + 90:
                        allow_keep_awake = True
                        next_check = time.monotonic() + self.cfg.check_interval
                        self._status("等待作物成熟")
                        continue
                else:
                    # 非向日葵等无外观模板作物：确认处于干净花园后按成熟时间等待并启用保活
                    if waiting_since is not None and now < waiting_since + self.cfg.maturity_seconds:
                        allow_keep_awake = True
                        next_check = waiting_since + self.cfg.maturity_seconds + 2
                        self._status("等待作物成熟")
                        continue

                # 到了检查时间或刚启动：点地块探测成熟/空地/生长中
                self._status("探查花园状态")
                probe = self.probe_state()
                self.mark_user_activity()
                self._log(f"花园探测结果：{probe}")
                if probe == "mature":
                    waiting_since = None
                    ok = self.harvest_generic()
                    if not ok and self.use_visual:
                        # 兜底：视觉模板再试一次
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
                    # 确认处于干净花园且作物生长中：等待成熟期间启用保活
                    waiting_since = waiting_since or time.monotonic()
                    allow_keep_awake = True
                    next_check = time.monotonic() + self.cfg.check_interval
                    self._status("等待作物成熟")
                else:
                    # unknown：状态未明时不盲点，仅纯退避等待后重查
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
            except Exception as exc:  # 不让未预期异常打断循环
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
