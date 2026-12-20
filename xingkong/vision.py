"""截图识别：花园状态、弹层、成熟作物检测。"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

import cv2
import numpy as np

from .config import TEMPLATES_DIR
from .crops import all_seed_template_paths, seed_template_path


def imread(path: str | Path):
    img = cv2.imread(str(path))
    if img is None:
        raise ValueError(f"无法读取图片：{path}")
    return img


def load_template(name: str):
    path = TEMPLATES_DIR / name
    tpl = cv2.imread(str(path))
    if tpl is None:
        raise FileNotFoundError(f"缺少模板：{path}")
    return tpl


class Vision:
    # 场景相机可缩放，向日葵成熟模板用多尺度覆盖常见缩放范围
    FLOWER_SCALES = (0.75, 0.85, 0.95, 1.05, 1.15, 1.25, 1.35, 1.45, 1.55)
    FLOWER_THRESHOLD = 0.60
    FLOWER_MIN_DIST = 68

    def __init__(self, templates_dir: str | Path = TEMPLATES_DIR):
        self.dir = Path(templates_dir)
        self.flower = load_template("flower_head.png")
        self.go_space = load_template("go_space.png")
        self.friend_button = load_template("friend_button.png")
        # 兼容多套环境皮肤：friend_button.png / friend_button_skin.png / 以后新增的 friend_button_*.png
        self.friend_buttons = []
        for path in sorted(self.dir.glob("friend_button*.png")):
            tpl = cv2.imread(str(path))
            if tpl is not None:
                self.friend_buttons.append(tpl)
        self.basket = load_template("basket.png")
        self.seedbar = load_template("seedbar_sunflower.png")
        self.scissors_mask = cv2.imread(str(self.dir / "scissors_mask.png"), cv2.IMREAD_GRAYSCALE)
        if self.scissors_mask is None:
            raise FileNotFoundError("缺少模板：scissors_mask.png")
        self.big_scissors = load_template("big_scissors.png")
        self._seed_cache: dict[Path, tuple[float, object]] = {}

    def _load_seed(self, path: Path):
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            return None
        cached = self._seed_cache.get(path)
        if cached and cached[0] == stamp:
            return cached[1]
        tpl = cv2.imread(str(path))
        if tpl is None:
            return None
        self._seed_cache[path] = (stamp, tpl)
        return tpl

    # ---------- 基础 ----------
    @staticmethod
    def match(img_bgr, tpl, region: tuple[int, int, int, int] | None = None):
        """在区域中做模板匹配，返回 (score, center_x, center_y) 或 (0.0, None, None)。"""
        h, w = img_bgr.shape[:2]
        x0, y0, x1, y1 = region if region else (0, 0, w, h)
        x0, y0 = max(0, int(x0)), max(0, int(y0))
        x1, y1 = min(w, int(x1)), min(h, int(y1))
        crop = img_bgr[y0:y1, x0:x1]
        th, tw = tpl.shape[:2]
        if crop.shape[0] < th or crop.shape[1] < tw:
            return 0.0, None, None
        res = cv2.matchTemplate(crop, tpl, cv2.TM_CCOEFF_NORMED)
        _, mx, _, loc = cv2.minMaxLoc(res)
        return float(mx), x0 + loc[0] + tw // 2, y0 + loc[1] + th // 2

    # ---------- 页面 / 弹层 ----------
    def detect_state(self, img_bgr) -> dict:
        h, w = img_bgr.shape[:2]
        basket_score, bx, by = self.match(
            img_bgr, self.basket, (int(w * 0.20), int(h * 0.80), int(w * 0.80), h)
        )
        # 种子栏是屏幕固定 UI：只要任意一种已保存的作物种子图标出现在底部区域，即认为种子栏打开
        seed_score, sx, sy = 0.0, None, None
        region = (int(w * 0.03), int(h * 0.82), int(w * 0.97), h)
        for path in all_seed_template_paths():
            tpl = self._load_seed(path)
            if tpl is None:
                continue
            sc, cx, cy = self.match(img_bgr, tpl, region)
            if sc > seed_score:
                seed_score, sx, sy = sc, cx, cy
        if seed_score < 0.5:
            sc, cx, cy = self.match(img_bgr, self.seedbar, region)
            if sc > seed_score:
                seed_score, sx, sy = sc, cx, cy
        # 自家花园用屏幕固定的“好友”按钮模板判断（支持多套环境皮肤），不受场景缩放/平移和皮肤变化影响
        garden_score, gx, gy = 0.0, None, None
        region = (int(w * 0.78), int(h * 0.80), w, int(h * 0.98))
        for tpl in self.friend_buttons:
            sc, cx, cy = self.match(img_bgr, tpl, region)
            if sc > garden_score:
                garden_score, gx, gy = sc, cx, cy
        garden = garden_score >= 0.72
        return {
            "garden": garden,
            "go_score": garden_score,
            "go_center": (gx, gy) if gx is not None else None,
            "basket": basket_score >= 0.75,
            "basket_score": basket_score,
            "basket_center": (bx, by) if bx is not None else None,
            "seedbar": seed_score >= 0.75,
            "seedbar_score": seed_score,
            "seedbar_center": (sx, sy) if sx is not None else None,
            "clean": garden and basket_score < 0.75 and seed_score < 0.75,
        }

    def find_seed_icon(self, img_bgr, crop_name: str):
        """在底部种子栏区域查找指定作物的种子图标，返回 ((x, y), score)。"""
        path = seed_template_path(crop_name)
        tpl = self._load_seed(path)
        if tpl is None:
            return None, 0.0
        h, w = img_bgr.shape[:2]
        sc, cx, cy = self.match(img_bgr, tpl, (int(w * 0.02), int(h * 0.80), int(w * 0.98), h))
        if sc >= 0.72 and cx is not None:
            return (cx, cy), sc
        return None, sc

    # ---------- 成熟向日葵检测 ----------
    @staticmethod
    def _nms(points: list[tuple[float, float, float]], min_dist: float) -> list[tuple[float, float, float]]:
        """points: (score, x, y)；按分数贪心去重。"""
        kept: list[tuple[float, float, float]] = []
        for score, x, y in sorted(points, reverse=True):
            if all((x - kx) ** 2 + (y - ky) ** 2 >= min_dist ** 2 for _, kx, ky in kept):
                kept.append((score, x, y))
        return kept

    def find_mature_flowers(self, img_bgr) -> list[dict]:
        """在整个花园区域多尺度匹配成熟向日葵花盘，返回去重后的中心点。"""
        h, w = img_bgr.shape[:2]
        x0, y0, x1, y1 = int(w * 0.03), int(h * 0.46), int(w * 0.97), int(h * 0.80)
        roi = img_bgr[y0:y1, x0:x1]
        candidates: list[tuple[float, float, float]] = []
        th0, tw0 = self.flower.shape[:2]
        for scale in self.FLOWER_SCALES:
            tpl = cv2.resize(self.flower, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            if roi.shape[0] < tpl.shape[0] or roi.shape[1] < tpl.shape[1]:
                continue
            res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
            work = res.copy()
            radius = max(30, int(42 * scale))
            while True:
                _, mx, _, loc = cv2.minMaxLoc(work)
                if mx < self.FLOWER_THRESHOLD:
                    break
                cx = x0 + loc[0] + tpl.shape[1] // 2
                cy = y0 + loc[1] + tpl.shape[0] // 2
                candidates.append((float(mx), float(cx), float(cy)))
                cv2.circle(work, loc, radius, 0.0, -1)
        merged = self._nms(candidates, self.FLOWER_MIN_DIST)
        return [{"score": s, "x": int(round(x)), "y": int(round(y))} for s, x, y in merged]

    # ---------- 空地块点击点 ----------
    @staticmethod
    def soil_mask(img_bgr):
        hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
        h, s, v = cv2.split(hsv)
        mask = ((h >= 6) & (h < 28) & (s > 65) & (v >= 35) & (v < 210)).astype(np.uint8) * 255
        H = img_bgr.shape[0]
        mask[: int(H * 0.30)] = 0
        mask[int(H * 0.86):] = 0
        return mask

    def guess_plot_point(self, img_bgr) -> tuple[int, int] | None:
        """给一个大概率落在已解锁地块内的点（用于点击空地打开种子栏）。"""
        mask = self.soil_mask(img_bgr)
        closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        n, labels, stats, _ = cv2.connectedComponentsWithStats(closed, 8)
        if n <= 1:
            return None
        idx = max(range(1, n), key=lambda i: stats[i, cv2.CC_STAT_AREA])
        if stats[idx, cv2.CC_STAT_AREA] < 30000:
            return None
        blob = (labels == idx).astype(np.uint8)
        ys, xs = np.nonzero(blob)
        cx, cy = float(xs.mean()), float(ys.mean())
        # 若质心恰好落在非土壤区域（作物遮挡），取距离变换峰值附近
        if not blob[int(round(cy)), int(round(cx))]:
            dist = cv2.distanceTransform(blob, cv2.DIST_L2, 5)
            # 在质心周围 200px 内找距离最大的土壤像素
            yy0, yy1 = max(0, int(cy - 200)), min(blob.shape[0], int(cy + 200))
            xx0, xx1 = max(0, int(cx - 200)), min(blob.shape[1], int(cx + 200))
            sub = dist[yy0:yy1, xx0:xx1]
            _, _, _, loc = cv2.minMaxLoc(sub)
            cx, cy = xx0 + loc[0], yy0 + loc[1]
        return int(round(cx)), int(round(cy))

    # ---------- 好友花园 ----------
    @staticmethod
    def white_mask(img_bgr):
        hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
        _, s, v = cv2.split(hsv)
        return ((v >= 195) & (s <= 70)).astype(np.uint8) * 255

    def find_friend_markers(self, img_bgr, threshold: float = 0.54) -> list[dict]:
        """检测好友花园里花朵上方的白色小剪刀标记。"""
        h, w = img_bgr.shape[:2]
        x0, y0, x1, y1 = int(w * 0.03), int(h * 0.455), int(w * 0.97), int(h * 0.72)
        roi = self.white_mask(img_bgr)[y0:y1, x0:x1]
        th, tw = self.scissors_mask.shape[:2]
        if roi.shape[0] < th or roi.shape[1] < tw:
            return []
        res = cv2.matchTemplate(roi, self.scissors_mask, cv2.TM_CCOEFF_NORMED)
        work = res.copy()
        raw: list[tuple[float, float, float]] = []
        while True:
            _, mx, _, loc = cv2.minMaxLoc(work)
            if mx < threshold:
                break
            cx = x0 + loc[0] + tw // 2
            cy = y0 + loc[1] + th // 2
            raw.append((float(mx), float(cx), float(cy)))
            cv2.circle(work, loc, 36, 0.0, -1)
        merged = self._nms(raw, 45)
        return [{"score": s, "x": int(round(x)), "y": int(round(y))} for s, x, y in merged if s >= threshold]

    def detect_big_scissors(self, img_bgr):
        """检测好友花园底部的大剪刀按钮，返回 (score, center)。"""
        h, w = img_bgr.shape[:2]
        score, cx, cy = self.match(
            img_bgr, self.big_scissors, (int(w * 0.20), int(h * 0.80), int(w * 0.80), h)
        )
        return score, (cx, cy) if cx is not None else None

    def detect_active_card_center(self, img_bgr) -> int | None:
        """底部好友卡片条中，当前选中卡片（暖色高亮）的水平中心。"""
        h, w = img_bgr.shape[:2]
        band = img_bgr[int(h * 0.86):int(h * 0.965), :, :].astype(np.float32)
        b, g, r = band[..., 0], band[..., 1], band[..., 2]
        warm = (r - b).mean(axis=0)
        warm = np.convolve(warm, np.ones(31) / 31, mode="same")
        cols = np.flatnonzero(warm > 12)
        if cols.size == 0:
            return None
        # 合并卡片内部头像造成的间隙，取宽度合理的最长段
        breaks = np.flatnonzero(np.diff(cols) > 80)
        runs = np.split(cols, breaks + 1)
        runs = [run for run in runs if 140 <= (run[-1] - run[0]) <= 460]
        if not runs:
            return None
        run = max(runs, key=lambda item: item[-1] - item[0])
        return int((run[0] + run[-1]) / 2)

    def is_friend_garden(self, img_bgr, state: dict | None = None) -> bool:
        state = state or self.detect_state(img_bgr)
        if state["garden"] or state["seedbar"] or state["basket"]:
            return False
        return self.detect_active_card_center(img_bgr) is not None
