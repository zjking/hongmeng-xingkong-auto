"""截图识别：多模板多尺度匹配、换皮三级降级（color -> gray -> edge）与花园状态检测。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import cv2
import numpy as np

from .config import (
    Config,
    DEFAULT_VISION_COLOR_THRESHOLD,
    DEFAULT_VISION_EDGE_THRESHOLD,
    DEFAULT_VISION_FALLBACK_MARGIN,
    DEFAULT_VISION_GRAY_THRESHOLD,
    DEFAULT_VISION_SCALES,
    TEMPLATES_DIR,
)
from .crops import all_seed_template_paths, seed_template_path
from .metrics import BASE_WIDTH, ScreenMetrics
from .templates import TemplatePool, _prepare_edge_map, imread_unicode


@dataclass
class MatchResult:
    """多模板多尺度三级降级匹配的结构化结果。

    - `score`：仅在 `found=True` 时为通过全部校验的有效匹配分；未命中时恒为 `0.0`。
    - `rejected_score`：未命中时记录三层中最高的被拒候选参考分，供诊断使用，避免误作有效匹配。
    - `color_score`：彩色层（Tier 1）的原始最高相关分参考。
    """

    found: bool
    center: tuple[int, int] | None = None
    bbox: tuple[int, int, int, int] | None = None
    score: float = 0.0
    second_score: float = 0.0
    margin: float = 0.0
    mode: str = "none"  # "color" | "gray" | "edge" | "none"
    scale: float = 1.0
    template_name: str = ""
    rejected_score: float = 0.0
    color_score: float = 0.0


def imread(path: str | Path):
    img = imread_unicode(path, grayscale=False)
    if img is None:
        raise ValueError(f"无法读取图片：{path}")
    return img


def load_template(name: str, templates_dir: str | Path = TEMPLATES_DIR):
    path = Path(templates_dir) / name
    tpl = imread_unicode(path, grayscale=False)
    if tpl is None:
        raise FileNotFoundError(f"缺少模板：{path}")
    return tpl


def _best_and_second_peak(res: np.ndarray, tpl_w: int, tpl_h: int) -> tuple[float, float, tuple[int, int]]:
    """从 TM_CCOEFF_NORMED 响应图中提取主峰与经邻域抑制后的次优独立峰分数。"""
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    if not math.isfinite(max_val):
        return 0.0, 0.0, (0, 0)

    rh, rw = res.shape[:2]
    mx, my = int(max_loc[0]), int(max_loc[1])
    # 按模板尺寸对主峰邻域做 NMS 抑制，避免相邻像素误杀合法匹配
    rx = max(4, tpl_w // 2)
    ry = max(4, tpl_h // 2)
    sx0 = max(0, mx - rx)
    sy0 = max(0, my - ry)
    sx1 = min(rw, mx + rx + 1)
    sy1 = min(rh, my + ry + 1)

    work = res.copy()
    work[sy0:sy1, sx0:sx1] = -2.0
    second_raw = float(work.max()) if work.size > 0 else -2.0
    if not math.isfinite(second_raw) or second_raw <= -1.5:
        second_score = 0.0
    else:
        second_score = max(0.0, second_raw)
    return float(max_val), second_score, (mx, my)


def _clamp_region(img_shape: tuple[int, ...], region: tuple[int, int, int, int] | None) -> tuple[int, int, int, int]:
    h, w = int(img_shape[0]), int(img_shape[1])
    if region is None:
        return (0, 0, w, h)
    x0, y0, x1, y1 = [int(round(v)) for v in region]
    x0 = max(0, min(w, x0))
    y0 = max(0, min(h, y0))
    x1 = max(0, min(w, x1))
    y1 = max(0, min(h, y1))
    return (x0, y0, x1, y1)


class Vision:
    # 场景相机可缩放，成熟花盘模板用多尺度覆盖常见缩放范围
    FLOWER_SCALES = (0.75, 0.85, 0.95, 1.00, 1.10, 1.25, 1.40, 1.50)
    # 固定 UI 相对屏宽基准缩放后的微调尺度（优先匹配 1.00，覆盖 0.8x~1.5x 缩放）
    UI_SCALES = (1.00, 0.80, 1.25, 1.50, 0.90, 1.12)
    FLOWER_THRESHOLD = 0.60
    FLOWER_MIN_DIST = 68

    @staticmethod
    def _order_scales_native_first(scales: tuple[float, ...]) -> tuple[float, ...]:
        out: list[float] = []
        for s in scales:
            if abs(s - 1.0) < 1e-4 and s not in out:
                out.append(s)
        for s in scales:
            if s not in out:
                out.append(s)
        return tuple(out) if out else (1.0,)

    def __init__(
        self,
        templates_dir: str | Path = TEMPLATES_DIR,
        cfg: Config | None = None,
    ):
        self.dir = Path(templates_dir)
        self.cfg = cfg
        self.pool = TemplatePool(self.dir)
        self.color_threshold = float(getattr(cfg, "vision_color_threshold", DEFAULT_VISION_COLOR_THRESHOLD))
        self.gray_threshold = float(getattr(cfg, "vision_gray_threshold", DEFAULT_VISION_GRAY_THRESHOLD))
        self.edge_threshold = float(getattr(cfg, "vision_edge_threshold", DEFAULT_VISION_EDGE_THRESHOLD))
        self.fallback_margin = float(getattr(cfg, "vision_fallback_margin", DEFAULT_VISION_FALLBACK_MARGIN))
        cfg_scales = getattr(cfg, "vision_scales", None) if cfg is not None else None
        if cfg_scales:
            ordered = self._order_scales_native_first(tuple(float(s) for s in cfg_scales))
            self.default_scales: tuple[float, ...] = ordered
            self.ui_scales: tuple[float, ...] = ordered
            self.flower_scales: tuple[float, ...] = ordered
        else:
            self.default_scales = self.UI_SCALES
            self.ui_scales = self.UI_SCALES
            self.flower_scales = self.FLOWER_SCALES

        # 保持向后兼容的模板属性（不强求非核心模板存在，避免单测自定义空目录失败）
        self.flower = imread_unicode(self.dir / "flower_head.png")
        self.go_space = imread_unicode(self.dir / "go_space.png")
        self.friend_button = imread_unicode(self.dir / "friend_button.png")
        self.friend_buttons = [
            tpl
            for p in self.pool.list_group_paths("friend_button")
            if (tpl := imread_unicode(p)) is not None
        ]
        self.basket = imread_unicode(self.dir / "basket.png")
        self.seedbar = imread_unicode(self.dir / "seedbar_sunflower.png")
        self.scissors_mask = imread_unicode(self.dir / "scissors_mask.png", grayscale=True)
        self.big_scissors = imread_unicode(self.dir / "big_scissors.png")

    def reload_templates(self) -> None:
        """清空缩放缓存并刷新模板属性（GUI 补采新模板后即时生效）。"""
        self.pool.clear_cache()
        self.flower = imread_unicode(self.dir / "flower_head.png")
        self.friend_button = imread_unicode(self.dir / "friend_button.png")
        self.friend_buttons = [
            tpl
            for p in self.pool.list_group_paths("friend_button")
            if (tpl := imread_unicode(p)) is not None
        ]
        self.basket = imread_unicode(self.dir / "basket.png")
        self.seedbar = imread_unicode(self.dir / "seedbar_sunflower.png")
        self.scissors_mask = imread_unicode(self.dir / "scissors_mask.png", grayscale=True)
        self.big_scissors = imread_unicode(self.dir / "big_scissors.png")

    # ---------- 基础单模板匹配（保留向后兼容） ----------
    @staticmethod
    def match(img_bgr, tpl, region: tuple[int, int, int, int] | None = None):
        """在区域中做单尺度模板匹配，返回 (score, center_x, center_y) 或 (0.0, None, None)。"""
        if img_bgr is None or tpl is None:
            return 0.0, None, None
        x0, y0, x1, y1 = _clamp_region(img_bgr.shape, region)
        if x1 <= x0 or y1 <= y0:
            return 0.0, None, None
        crop = img_bgr[y0:y1, x0:x1]
        th, tw = tpl.shape[:2]
        if crop.shape[0] < th or crop.shape[1] < tw:
            return 0.0, None, None
        res = cv2.matchTemplate(crop, tpl, cv2.TM_CCOEFF_NORMED)
        _, mx, _, loc = cv2.minMaxLoc(res)
        if not math.isfinite(mx):
            return 0.0, None, None
        return float(mx), x0 + loc[0] + tw // 2, y0 + loc[1] + th // 2

    # ---------- 统一多模板 + 多尺度 + 三级换皮降级匹配 ----------
    def _collect_template_paths(
        self,
        group: str | None = None,
        paths: Sequence[Path] | None = None,
    ) -> list[Path]:
        found: list[Path] = []
        seen: set[Path] = set()
        if group:
            for p in self.pool.list_group_paths(group):
                if p not in seen:
                    seen.add(p)
                    found.append(p)
        if paths:
            for p in paths:
                pp = Path(p)
                if pp.is_file() and pp not in seen:
                    seen.add(pp)
                    found.append(pp)
        return found

    def _run_tier(
        self,
        roi_img: np.ndarray,
        offset_xy: tuple[int, int],
        tpl_entries: list[tuple[str, float, np.ndarray]],
        *,
        mode: str,
        threshold: float,
        require_margin: float,
    ) -> tuple[MatchResult | None, MatchResult | None]:
        """在单个降级层级上遍历所有 (template, scale) 候选。

        返回 (通过阈值的最优 MatchResult, 全部候选中的最高分参考 MatchResult)。
        """
        x0, y0 = offset_xy
        rh, rw = roi_img.shape[:2]
        best_pass: MatchResult | None = None
        best_any: MatchResult | None = None

        if mode == "edge":
            if int(np.count_nonzero(roi_img > 10)) < 12:
                return None, None

        for tpl_name, sc, tpl in tpl_entries:
            if tpl is None:
                continue
            th, tw = tpl.shape[:2]
            # 严防缩放后模板大于 ROI 导致 OpenCV 抛异常
            if th < 4 or tw < 4 or th > rh or tw > rw:
                continue
            if mode == "edge" and int(np.count_nonzero(tpl > 10)) < 12:
                continue
            try:
                res = cv2.matchTemplate(roi_img, tpl, cv2.TM_CCOEFF_NORMED)
            except cv2.error:
                continue
            score, second_score, (lx, ly) = _best_and_second_peak(res, tw, th)
            margin = max(0.0, score - second_score)
            bx0 = x0 + lx
            by0 = y0 + ly
            bx1 = bx0 + tw
            by1 = by0 + th
            cand = MatchResult(
                found=False,
                center=(bx0 + tw // 2, by0 + th // 2),
                bbox=(bx0, by0, bx1, by1),
                score=score,
                second_score=second_score,
                margin=margin,
                mode=mode,
                scale=float(sc),
                template_name=tpl_name,
            )
            if best_any is None or cand.score > best_any.score:
                best_any = cand
            passed = cand.score >= threshold and (require_margin <= 0.0 or cand.margin >= require_margin)
            if passed and mode == "gray":
                # 灰度降级防模糊背景误检：确认命中区域具备真实轮廓边缘（过滤高斯模糊/纯色渐变误触发）
                patch = roi_img[ly : ly + th, lx : lx + tw]
                if int(cv2.countNonZero(cv2.Canny(patch, 40, 120))) < 12:
                    passed = False
            if passed:
                if best_pass is None or cand.score > best_pass.score:
                    best_pass = MatchResult(
                        found=True,
                        center=cand.center,
                        bbox=cand.bbox,
                        score=cand.score,
                        second_score=cand.second_score,
                        margin=cand.margin,
                        mode=mode,
                        scale=cand.scale,
                        template_name=cand.template_name,
                    )
                    if mode == "color" and best_pass.score >= 0.90:
                        return best_pass, best_any
        return best_pass, best_any

    def match_multi(
        self,
        img_bgr: np.ndarray,
        group: str | None = None,
        *,
        paths: Sequence[Path] | None = None,
        region: tuple[int, int, int, int] | None = None,
        scales: Sequence[float] | None = None,
        color_threshold: float | None = None,
        gray_threshold: float | None = None,
        edge_threshold: float | None = None,
        fallback_margin: float | None = None,
        edge_margin: float | None = None,
        allow_fallback: bool = True,
        screen_w: int | None = None,
    ) -> MatchResult:
        """多模板 + 多尺度 + 三级降级匹配（Color -> Gray+Margin -> Edge+Margin）。"""
        if img_bgr is None or img_bgr.size == 0:
            return MatchResult(found=False)

        tpl_paths = self._collect_template_paths(group=group, paths=paths)
        if not tpl_paths:
            return MatchResult(found=False)

        h, w = img_bgr.shape[:2]
        eff_screen_w = int(screen_w) if screen_w is not None else int(w)
        x0, y0, x1, y1 = _clamp_region(img_bgr.shape, region)
        if x1 <= x0 or y1 <= y0:
            return MatchResult(found=False)
        roi_bgr = img_bgr[y0:y1, x0:x1]

        use_scales = tuple(scales) if scales else self.default_scales
        c_thr = self.color_threshold if color_threshold is None else float(color_threshold)
        g_thr = self.gray_threshold if gray_threshold is None else float(gray_threshold)
        e_thr = self.edge_threshold if edge_threshold is None else float(edge_threshold)
        m_thr = self.fallback_margin if fallback_margin is None else float(fallback_margin)
        e_m_thr = m_thr if edge_margin is None else float(edge_margin)

        # Tier 1: Color (BGR)
        color_entries: list[tuple[str, float, np.ndarray]] = []
        for sc in use_scales:
            for p in tpl_paths:
                arr = self.pool.get_scaled_from_path(p, screen_w=eff_screen_w, scale=sc, mode="bgr")
                if arr is not None:
                    color_entries.append((p.name, float(sc), arr))
        passed_c, best_c = self._run_tier(
            roi_bgr, (x0, y0), color_entries, mode="color", threshold=c_thr, require_margin=0.0
        )
        raw_color_score = float(best_c.score) if best_c is not None else 0.0
        if passed_c is not None:
            passed_c.color_score = float(passed_c.score)
            return passed_c

        best_overall = best_c
        if not allow_fallback:
            return self._miss_from(best_overall, color_score=raw_color_score)

        # Tier 2: Gray + NMS Margin + 边缘轮廓守卫 + ROI 先验
        roi_gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY) if roi_bgr.ndim == 3 else roi_bgr
        gray_entries: list[tuple[str, float, np.ndarray]] = []
        for sc in use_scales:
            for p in tpl_paths:
                arr = self.pool.get_scaled_from_path(p, screen_w=eff_screen_w, scale=sc, mode="gray")
                if arr is not None:
                    gray_entries.append((p.name, float(sc), arr))
        passed_g, best_g = self._run_tier(
            roi_gray, (x0, y0), gray_entries, mode="gray", threshold=g_thr, require_margin=m_thr
        )
        if passed_g is not None:
            passed_g.color_score = raw_color_score
            return passed_g
        if best_g is not None and (best_overall is None or best_g.score > best_overall.score):
            best_overall = best_g

        # Tier 3: Edge (Canny) + NMS Margin + ROI 先验
        roi_edge = _prepare_edge_map(roi_gray)
        edge_entries: list[tuple[str, float, np.ndarray]] = []
        for sc in use_scales:
            for p in tpl_paths:
                arr = self.pool.get_scaled_from_path(p, screen_w=eff_screen_w, scale=sc, mode="edge")
                if arr is not None:
                    edge_entries.append((p.name, float(sc), arr))
        passed_e, best_e = self._run_tier(
            roi_edge, (x0, y0), edge_entries, mode="edge", threshold=e_thr, require_margin=e_m_thr
        )
        if passed_e is not None:
            passed_e.color_score = raw_color_score
            return passed_e
        if best_e is not None and (best_overall is None or best_e.score > best_overall.score):
            best_overall = best_e

        return self._miss_from(best_overall, color_score=raw_color_score)

    @staticmethod
    def _miss_from(best: MatchResult | None, *, color_score: float = 0.0) -> MatchResult:
        if best is None:
            return MatchResult(found=False, mode="none", score=0.0, rejected_score=0.0, color_score=color_score)
        return MatchResult(
            found=False,
            center=None,
            bbox=best.bbox,
            score=0.0,
            second_score=best.second_score,
            margin=best.margin,
            mode="none",
            scale=best.scale,
            template_name=best.template_name,
            rejected_score=float(best.score),
            color_score=float(color_score),
        )

    # ---------- 页面 / 弹层状态识别 ----------
    def detect_seedbar_dock(self, img_bgr: np.ndarray) -> MatchResult:
        """基于底部半透明圆角玻璃容器四边细边框、暗玻璃内外对比度与外围纹理的快速几何检测（<3ms）。

        同时守卫高纹理噪点（边框细度 + 峰/内带梯度比）、他 App 亮色/线框卡片（暗玻璃内外亮度差）
        与纯色底暗卡片（外围场景纹理标准差），避免非游戏界面误判 seedbar=True。
        """
        norm = self._coerce_bgr_uint8(img_bgr)
        if norm is None:
            return MatchResult(found=False)
        h, w = norm.shape[:2]
        if h < 200 or w < 200:
            return MatchResult(found=False)
        metrics = ScreenMetrics(w, h)
        x0, y0, x1, y1 = metrics.bottom_band_roi(
            0.11, 0.89, top_dist_from_bottom_base=465, bottom_dist_from_bottom_base=165
        )
        box = norm[y0:y1, x0:x1]
        if box.shape[0] < 36 or box.shape[1] < 60:
            return MatchResult(found=False)

        gray = cv2.cvtColor(box, cv2.COLOR_BGR2GRAY)
        if float(gray.std()) < 12.0:
            return MatchResult(found=False)

        # 内部明暗分布守卫：真实种子栏是暗玻璃底托（p30 <= 135）叠加亮图标/标签（p80 - p30 >= 25）
        p30 = float(np.percentile(gray, 30))
        p80 = float(np.percentile(gray, 80))
        if p30 > 135.0 or (p80 - p30) < 25.0:
            return MatchResult(found=False)

        band_h = max(8, min(gray.shape[0] // 3, int(round(40 * metrics.scale))))
        gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
        top_row_cov = (gy[:band_h, :] > 28.0).mean(axis=1)
        bot_row_cov = (gy[-band_h:, :] > 28.0).mean(axis=1)
        top_cov = float(top_row_cov.max())
        bot_cov = float(bot_row_cov.max())
        if top_cov < 0.78 or bot_cov < 0.78:
            return MatchResult(found=False, rejected_score=min(top_cov, bot_cov))

        # 边框线细度守卫：真实细边仅占极少数行，高纹理噪点会整带超阈值
        top_thick = float((top_row_cov > 0.55).mean())
        bot_thick = float((bot_row_cov > 0.55).mean())
        if top_thick > 0.45 or bot_thick > 0.45:
            return MatchResult(found=False, rejected_score=min(top_cov, bot_cov))

        top_peak_y = int(top_row_cov.argmax())
        bot_peak_y = gray.shape[0] - band_h + int(bot_row_cov.argmax())
        pad_in1 = max(4, int(round(8 * metrics.scale)))
        pad_in2 = max(pad_in1 + 4, int(round(24 * metrics.scale)))
        top_inner = gy[min(gray.shape[0] - 1, top_peak_y + pad_in1) : min(gray.shape[0], top_peak_y + pad_in2), :]
        # 顶边内侧为干净暗玻璃留白，峰/内带梯度比恒 >= 20（噪点图 ~1.0）；底边内侧紧贴数量角标，由 bot_thick 细度守卫
        top_ratio = float(gy[top_peak_y, :].mean()) / max(1.0, float(top_inner.mean()) if top_inner.size else 1.0)
        if top_ratio < 2.2:
            return MatchResult(found=False, rejected_score=min(top_cov, bot_cov))

        # 左右细边框覆盖率与细度守卫
        full_gray = cv2.cvtColor(norm, cv2.COLOR_BGR2GRAY)
        pad_v = max(6, int(round(30 * metrics.scale)))
        vy0 = min(y1 - 2, y0 + pad_v)
        vy1 = max(vy0 + 2, y1 - pad_v)
        gx = np.abs(cv2.Sobel(full_gray[vy0:vy1, :], cv2.CV_32F, 1, 0, ksize=3))
        lx0, lx1 = max(0, int(round(w * 0.07))), min(w, int(round(w * 0.11)))
        rx0, rx1 = max(0, int(round(w * 0.89))), min(w, int(round(w * 0.93)))
        if lx1 <= lx0 or rx1 <= rx0:
            return MatchResult(found=False)
        l_col_cov = (gx[:, lx0:lx1] > 24.0).mean(axis=0)
        r_col_cov = (gx[:, rx0:rx1] > 24.0).mean(axis=0)
        left_cov = float(l_col_cov.max())
        right_cov = float(r_col_cov.max())
        left_thick = float((l_col_cov > 0.55).mean())
        right_thick = float((r_col_cov > 0.55).mean())
        min_edge = min(top_cov, bot_cov, left_cov, right_cov)
        if left_cov < 0.72 or right_cov < 0.72 or left_thick > 0.50 or right_thick > 0.50:
            return MatchResult(found=False, rejected_score=float(min_edge))

        # 暗玻璃内外亮度对比 + 外围真实花园纹理守卫（过滤他 App 亮卡片/线框盒/纯色底暗卡片）
        ext_h = max(6, int(round(16 * metrics.scale)))
        gap = max(2, int(round(4 * metrics.scale)))
        y_top_abs = y0 + top_peak_y
        y_bot_abs = y0 + bot_peak_y
        ext_top = full_gray[max(0, y_top_abs - gap - ext_h) : max(1, y_top_abs - gap), x0:x1]
        in_top = full_gray[min(h - 1, y_top_abs + gap) : min(h, y_top_abs + gap + ext_h), x0:x1]
        in_bot = full_gray[max(0, y_bot_abs - gap - ext_h) : max(1, y_bot_abs - gap), x0:x1]
        ext_bot = full_gray[min(h - 1, y_bot_abs + gap) : min(h, y_bot_abs + gap + ext_h), x0:x1]
        if ext_top.size < 40 or in_top.size < 40 or in_bot.size < 40 or ext_bot.size < 40:
            return MatchResult(found=False, rejected_score=float(min_edge))

        top_diff = float(np.median(ext_top)) - float(np.median(in_top))
        bot_diff = float(np.median(ext_bot)) - float(np.median(in_bot))
        if top_diff < 15.0 or bot_diff < 15.0:
            return MatchResult(found=False, rejected_score=float(min_edge))
        if float(ext_top.std()) < 6.0 or float(ext_bot.std()) < 6.0:
            return MatchResult(found=False, rejected_score=float(min_edge))

        cx = (x0 + x1) // 2
        cy = (y0 + y1) // 2
        return MatchResult(
            found=True,
            center=(cx, cy),
            bbox=(x0, y0, x1, y1),
            score=float(min_edge),
            mode="dock",
            scale=1.0,
            template_name="seedbar_dock",
        )

    # 花园“好友”按钮降级与防弹窗暗遮罩交叉核验阈值：
    # 实测全部合法花园与 7 档换皮（含 720p~1440p、0.8x~1.5x 反色换皮）：
    #   edge>=0.846, margin>=0.72, grad_corr>=0.894, |gray_corr|>=0.865, lum_ratio>=0.62
    # 实测背包/图鉴暗遮罩弹窗（含 1.0x~1.5x 增亮对抗）：
    #   原图 edge<=0.518, lum_ratio<=0.39; 即使增亮至 edge=0.74~0.79，仍有 grad_corr<=0.631, |gray_corr|<=0.392
    FRIEND_EDGE_MIN_SCORE = 0.72
    FRIEND_EDGE_MIN_MARGIN = 0.15
    FRIEND_EDGE_MIN_GRAD_CORR = 0.72
    FRIEND_EDGE_MIN_ABS_GRAY_CORR = 0.55
    FRIEND_EDGE_MIN_LUM_RATIO = 0.48
    FRIEND_DIM_MIN_LUM_RATIO = 0.45
    FRIEND_DIM_MIN_PATCH_MEAN = 65.0
    FRIEND_DIM_REF_TPL_MEAN = 100.0

    @staticmethod
    def _coerce_gray_or_bgr_uint8(img: object) -> np.ndarray | None:
        """校验图像为非空 2D 灰度 uint8 或 3/4 通道 BGR/BGRA uint8（4 通道自动裁 Alpha），异常返回 None。"""
        if not isinstance(img, np.ndarray) or img.size == 0 or img.dtype != np.uint8:
            return None
        if img.ndim == 2:
            if img.shape[0] <= 0 or img.shape[1] <= 0:
                return None
            return img
        return Vision._coerce_bgr_uint8(img)

    @staticmethod
    def _safe_finite_float(value: object) -> float | None:
        """安全解析有限浮点数，拒绝 None / bool / NaN / Inf / 非法类型。"""
        if isinstance(value, bool) or value is None:
            return None
        try:
            num = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            return None
        return num if math.isfinite(num) else None

    def _verify_friend_button_not_dimmed(
        self,
        img_bgr: np.ndarray,
        res: MatchResult,
        tpl_paths: Sequence[Path],
    ) -> bool:
        """过滤模态弹窗暗色半透明遮罩下透出的极暗“好友”按钮（不拦截合法暗色皮肤或自定义暗色模板）。"""
        norm = self._coerce_gray_or_bgr_uint8(img_bgr)
        if norm is None or res is None or not res.found or res.bbox is None or not res.template_name:
            return False
        scale = self._safe_finite_float(res.scale)
        if scale is None or scale <= 0.0:
            return False
        h, w = norm.shape[:2]
        bx0, by0, bx1, by1 = _clamp_region(norm.shape, res.bbox)
        if bx1 <= bx0 or by1 <= by0:
            return False
        patch = norm[by0:by1, bx0:bx1]
        if patch.size == 0:
            return False
        tpl_p = next((p for p in tpl_paths if p.name == res.template_name), None)
        if tpl_p is None:
            return True
        tpl_gray = self.pool.get_scaled_from_path(tpl_p, screen_w=w, scale=scale, mode="gray")
        if tpl_gray is None or tpl_gray.size == 0:
            return True
        patch_gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY) if patch.ndim == 3 else patch
        tpl_mean = float(tpl_gray.mean())
        patch_mean = float(patch_gray.mean())
        if not (math.isfinite(tpl_mean) and math.isfinite(patch_mean)):
            return False
        # 暗遮罩亮度守卫（使用 and 联合判定）：
        # - 仅当模板本身为亮模板（tpl_mean >= 100）且命中区域同时满足绝对亮度偏暗（< 65）与相对亮度骤降（ratio < 0.45）时拦截；
        # - 使用 and 确保 0.45x~0.75x 暗色/夜间换皮及自定义暗模板不被误杀；
        # - 边界：对于无模糊且 dim >= 0.45 且未收录关闭按钮的极浅暗遮罩，可通过「采图补模板」补充关闭模板或暗模板适配。
        if tpl_mean >= self.FRIEND_DIM_REF_TPL_MEAN:
            if (
                patch_mean < self.FRIEND_DIM_MIN_PATCH_MEAN
                and (patch_mean / max(1.0, tpl_mean)) < self.FRIEND_DIM_MIN_LUM_RATIO
            ):
                return False
        return True

    def _verify_friend_button_edge(
        self,
        img_bgr: np.ndarray,
        res: MatchResult,
        tpl_paths: Sequence[Path],
    ) -> bool:
        """对 `friend_button` 的 `mode=edge` 降级命中执行双维度结构交叉核验与暗遮罩守卫。

        1. 边缘阈值与次优峰间隔：`score >= max(edge_threshold, 0.72)` 且 `margin >= max(fallback_margin, 0.15)`（拒绝 NaN/Inf/None/bool）；
        2. 暗遮罩亮度守卫（与 `_verify_friend_button_not_dimmed` 统一使用 `and` 联合判定）：拦截亮模板在暗遮罩下的极暗透底，同时放行 `invert_reskin * 0.75` 等合法暗色反色换皮；
        3. 绝对灰度相关性（允许正/负相关以兼容反色换皮，过滤模糊遮罩与随机线条）：`|gray_corr| >= 0.55`；
        4. Sobel 梯度幅值相关性（对换色与亮度反转均不变）：`grad_corr >= 0.72`。
        """
        norm = self._coerce_gray_or_bgr_uint8(img_bgr)
        if norm is None or res is None or not res.found or res.bbox is None or not res.template_name:
            return False
        score = self._safe_finite_float(res.score)
        margin = self._safe_finite_float(res.margin)
        scale = self._safe_finite_float(res.scale)
        if score is None or margin is None or scale is None or scale <= 0.0:
            return False
        min_score = max(self.edge_threshold, self.FRIEND_EDGE_MIN_SCORE)
        min_margin = max(self.fallback_margin, self.FRIEND_EDGE_MIN_MARGIN)
        if score < min_score or margin < min_margin:
            return False

        h, w = norm.shape[:2]
        bx0, by0, bx1, by1 = _clamp_region(norm.shape, res.bbox)
        if bx1 - bx0 < 4 or by1 - by0 < 4:
            return False
        patch = norm[by0:by1, bx0:bx1]
        tpl_p = next((p for p in tpl_paths if p.name == res.template_name), None)
        if tpl_p is None:
            return False
        tpl_gray = self.pool.get_scaled_from_path(tpl_p, screen_w=w, scale=scale, mode="gray")
        if tpl_gray is None or tpl_gray.shape[0] < 4 or tpl_gray.shape[1] < 4:
            return False

        patch_gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY) if patch.ndim == 3 else patch
        if patch_gray.shape != tpl_gray.shape:
            patch_gray = cv2.resize(
                patch_gray,
                (tpl_gray.shape[1], tpl_gray.shape[0]),
                interpolation=cv2.INTER_AREA,
            )

        # 暗遮罩亮度守卫（与 _verify_friend_button_not_dimmed 统一为 and 联合判定）：
        # - 允许 invert_reskin * 0.75（patch_mean≈72.2 >= 65, ratio≈0.468）等合法暗色反色换皮正常通过；
        # - 增亮对抗弹窗（gain 1.15~1.50）由下方 |gray_corr| >= 0.55 与 Sobel grad_corr >= 0.72 彻底拦截；
        # - 边界：对于无模糊且 dim >= 0.45 的未收录无 X 暗遮罩，需配合「采图补模板」补充关闭模板或暗模板适配。
        tpl_mean = float(tpl_gray.mean())
        patch_mean = float(patch_gray.mean())
        if not (math.isfinite(tpl_mean) and math.isfinite(patch_mean)):
            return False
        if tpl_mean >= self.FRIEND_DIM_REF_TPL_MEAN:
            if (
                patch_mean < self.FRIEND_DIM_MIN_PATCH_MEAN
                and (patch_mean / max(1.0, tpl_mean)) < self.FRIEND_EDGE_MIN_LUM_RATIO
            ):
                return False

        # 绝对灰度相关（正相关兼容普通换皮，负相关兼容反色换皮）
        try:
            raw_gray_corr = float(cv2.matchTemplate(patch_gray, tpl_gray, cv2.TM_CCOEFF_NORMED)[0, 0])
        except cv2.error:
            return False
        if not math.isfinite(raw_gray_corr) or abs(raw_gray_corr) < self.FRIEND_EDGE_MIN_ABS_GRAY_CORR:
            return False

        # Sobel 梯度幅值相关（对色相偏移与亮度翻转保持高相关，能稳定剔除模糊透底与线条误检）
        gx_p = cv2.Sobel(patch_gray, cv2.CV_32F, 1, 0, ksize=3)
        gy_p = cv2.Sobel(patch_gray, cv2.CV_32F, 0, 1, ksize=3)
        mag_p = cv2.magnitude(gx_p, gy_p)
        gx_t = cv2.Sobel(tpl_gray, cv2.CV_32F, 1, 0, ksize=3)
        gy_t = cv2.Sobel(tpl_gray, cv2.CV_32F, 0, 1, ksize=3)
        mag_t = cv2.magnitude(gx_t, gy_t)
        try:
            grad_corr = float(cv2.matchTemplate(mag_p, mag_t, cv2.TM_CCOEFF_NORMED)[0, 0])
        except cv2.error:
            return False
        if not math.isfinite(grad_corr) or grad_corr < self.FRIEND_EDGE_MIN_GRAD_CORR:
            return False
        return True

    def detect_state(self, img_bgr: np.ndarray) -> dict:
        norm = self._coerce_bgr_uint8(img_bgr)
        if norm is None:
            empty = MatchResult(found=False)
            return {
                "garden": False,
                "go_score": 0.0,
                "go_color_score": 0.0,
                "go_rejected_score": 0.0,
                "go_center": None,
                "garden_mode": "none",
                "garden_template": "",
                "basket": False,
                "basket_score": 0.0,
                "basket_rejected_score": 0.0,
                "basket_center": None,
                "basket_mode": "none",
                "seedbar": False,
                "seedbar_score": 0.0,
                "seedbar_rejected_score": 0.0,
                "seedbar_center": None,
                "seedbar_mode": "none",
                "popup_close": False,
                "popup_close_score": 0.0,
                "popup_close_center": None,
                "popup_close_mode": "none",
                "popup_close_template": "",
                "clean": False,
                "screen_size": (0, 0),
                "matches": {
                    "garden": empty,
                    "basket": empty,
                    "seedbar": empty,
                    "popup_close": empty,
                },
            }
        img_bgr = norm
        h, w = img_bgr.shape[:2]
        metrics = ScreenMetrics(w, h)

        # 修复 A（弹窗优先排除）：宣布干净花园前先执行原生尺度快速弹窗关闭按钮检测；
        # 一旦命中背包/图鉴/探索日志等弹窗关闭按钮，直接判为非干净花园并透传命中坐标供自动关闭复用，避免重复扫图。
        popup_res = self.find_popup_close(img_bgr, fast_only=True)
        if popup_res.found and (
            popup_res.center is None or metrics.is_in_avoidance_zone(*popup_res.center)
        ):
            popup_res = self._miss_from(popup_res, color_score=popup_res.color_score)
        if popup_res.found:
            empty = MatchResult(found=False)
            return {
                "garden": False,
                "go_score": 0.0,
                "go_color_score": 0.0,
                "go_rejected_score": 0.0,
                "go_center": None,
                "garden_mode": "none",
                "garden_template": "",
                "basket": False,
                "basket_score": 0.0,
                "basket_rejected_score": 0.0,
                "basket_center": None,
                "basket_mode": "none",
                "seedbar": False,
                "seedbar_score": 0.0,
                "seedbar_rejected_score": 0.0,
                "seedbar_center": None,
                "seedbar_mode": "none",
                "popup_close": True,
                "popup_close_score": float(popup_res.score),
                "popup_close_center": popup_res.center,
                "popup_close_mode": popup_res.mode,
                "popup_close_template": popup_res.template_name,
                "clean": False,
                "screen_size": (w, h),
                "matches": {
                    "garden": empty,
                    "basket": empty,
                    "seedbar": empty,
                    "popup_close": popup_res,
                },
            }

        # 自家花园：右下角“好友”按钮（支持多皮肤 + 收紧版换皮降级与暗遮罩/梯度结构交叉守卫）
        friend_roi = metrics.bottom_band_roi(0.74, 1.00, top_dist_from_bottom_base=650, bottom_dist_from_bottom_base=0)
        friend_paths = self._collect_template_paths(group="friend_button")
        garden_res = self.match_multi(
            img_bgr,
            paths=friend_paths,
            region=friend_roi,
            scales=self.ui_scales,
            edge_threshold=max(self.edge_threshold, self.FRIEND_EDGE_MIN_SCORE),
            edge_margin=max(self.fallback_margin, self.FRIEND_EDGE_MIN_MARGIN),
        )
        if garden_res.found:
            if garden_res.mode == "edge":
                if not self._verify_friend_button_edge(img_bgr, garden_res, friend_paths):
                    garden_res = self._miss_from(garden_res, color_score=garden_res.color_score)
            elif not self._verify_friend_button_not_dimmed(img_bgr, garden_res, friend_paths):
                garden_res = self._miss_from(garden_res, color_score=garden_res.color_score)

        # 使用底部等比 ROI，在 16:9 与 20:9 等异宽高比下均不截断底部按钮
        basket_roi = metrics.bottom_band_roi(0.18, 0.82, top_dist_from_bottom_base=650, bottom_dist_from_bottom_base=0)
        basket_res = self.match_multi(
            img_bgr,
            group="basket",
            region=basket_roi,
            scales=self.ui_scales,
            color_threshold=max(self.color_threshold, 0.74),
        )

        # 种子栏：优先原生尺度彩色匹配（杜绝 13 模板 x 8 尺度 x 3 级降级导致单次 detect_state 耗时 14~17 秒）
        # 当非花园且非收获篮时，叠加快速玻璃容器几何检测，确保滑到未解锁灰态页/新作物页也能准确识别 seedbar=True。
        seed_roi = metrics.bottom_band_roi(0.02, 0.98, top_dist_from_bottom_base=620, bottom_dist_from_bottom_base=0)
        seed_paths = self.pool.list_group_paths("crops") + self.pool.list_group_paths("seedbar")
        if not seed_paths:
            seed_paths = all_seed_template_paths(templates_dir=self.dir)
        seed_thr = max(self.color_threshold, 0.74)
        seed_res = self.match_multi(
            img_bgr,
            paths=seed_paths,
            region=seed_roi,
            scales=(1.0,),
            color_threshold=seed_thr,
            allow_fallback=False,
        )
        if seed_res.found and seed_res.bbox is not None and seed_res.template_name:
            # 叠加色彩保真复核，避免外部 App 暗底白圆/纯色图标与浅色种子模板产生高亮度伪相关
            matched_p = next((p for p in seed_paths if p.name == seed_res.template_name), None)
            if matched_p is not None:
                bx0, by0, bx1, by1 = seed_res.bbox
                patch = img_bgr[max(0, by0) : min(h, by1), max(0, bx0) : min(w, bx1)]
                tpl_bgr = self.pool.get_scaled_from_path(matched_p, screen_w=w, scale=seed_res.scale, mode="bgr")
                if tpl_bgr is not None:
                    cd, hsc = self._seed_color_fidelity(patch, tpl_bgr)
                    if cd > self.SEED_MAX_CHROMA_DIFF or hsc < self.SEED_MIN_HS_CORR:
                        seed_res = self._miss_from(seed_res, color_score=seed_res.color_score)
        if not seed_res.found and (not garden_res.found) and (not basket_res.found):
            dock_res = self.detect_seedbar_dock(img_bgr)
            if dock_res.found:
                seed_res = dock_res
            else:
                extra_scales = tuple(s for s in self.ui_scales if abs(s - 1.0) > 1e-4)
                if extra_scales:
                    quick_paths = self.pool.list_group_paths("seedbar")
                    if self.cfg is not None:
                        target_p = seed_template_path(self.cfg.crop_name, templates_dir=self.dir)
                        if target_p.is_file() and target_p not in quick_paths:
                            quick_paths = [target_p] + quick_paths
                    if not quick_paths and seed_paths:
                        quick_paths = seed_paths[:2]
                    if quick_paths:
                        extra_res = self.match_multi(
                            img_bgr,
                            paths=quick_paths,
                            region=seed_roi,
                            scales=extra_scales,
                            color_threshold=seed_thr,
                            allow_fallback=False,
                        )
                        if extra_res.found:
                            seed_res = extra_res

        garden = bool(garden_res.found)
        basket_open = bool(basket_res.found)
        seedbar_open = bool(seed_res.found)
        popup_open = bool(popup_res.found)
        return {
            "garden": garden,
            "go_score": float(garden_res.score),
            "go_color_score": float(garden_res.color_score),
            "go_rejected_score": float(garden_res.rejected_score),
            "go_center": garden_res.center,
            "garden_mode": garden_res.mode,
            "garden_template": garden_res.template_name,
            "basket": basket_open,
            "basket_score": float(basket_res.score),
            "basket_rejected_score": float(basket_res.rejected_score),
            "basket_center": basket_res.center,
            "basket_mode": basket_res.mode,
            "seedbar": seedbar_open,
            "seedbar_score": float(seed_res.score),
            "seedbar_rejected_score": float(seed_res.rejected_score),
            "seedbar_center": seed_res.center,
            "seedbar_mode": seed_res.mode,
            "popup_close": popup_open,
            "popup_close_score": float(popup_res.score),
            "popup_close_center": popup_res.center,
            "popup_close_mode": popup_res.mode,
            "popup_close_template": popup_res.template_name,
            "clean": garden and (not basket_open) and (not seedbar_open) and (not popup_open),
            "screen_size": (w, h),
            "matches": {
                "garden": garden_res,
                "basket": basket_res,
                "seedbar": seed_res,
                "popup_close": popup_res,
            },
        }

    # 种子图标同系双色防混淆色彩校验阈值（实测同种命中 chroma_diff <= 2.5 / hs_corr >= 0.99，
    # 6 组同系异色双胞胎 chroma_diff >= 29.7，留足跨屏缩放/压缩余量）
    SEED_MAX_CHROMA_DIFF = 15.0
    SEED_MIN_HS_CORR = 0.55

    @staticmethod
    def _coerce_bgr_uint8(img: object) -> np.ndarray | None:
        """严格校验图像为非空 3/4 通道 uint8 ndarray；4 通道 BGRA 自动裁剪 Alpha，异常返回 None。"""
        if not isinstance(img, np.ndarray):
            return None
        if img.size == 0 or img.ndim != 3:
            return None
        if img.shape[0] <= 0 or img.shape[1] <= 0 or img.shape[2] not in (3, 4):
            return None
        if img.dtype != np.uint8:
            return None
        if img.shape[2] == 4:
            return np.ascontiguousarray(img[:, :, :3])
        return img

    @staticmethod
    def _seed_color_fidelity(patch_bgr: np.ndarray, tpl_bgr: np.ndarray) -> tuple[float, float]:
        """计算种子图标中心花朵区（裁剪四周 16% 背景边）的 CIE Lab 色度距离与 HSV 色相饱和度直方图相关性。"""
        p_norm = Vision._coerce_bgr_uint8(patch_bgr)
        t_norm = Vision._coerce_bgr_uint8(tpl_bgr)
        if p_norm is None or t_norm is None:
            return 999.0, -1.0
        th, tw = t_norm.shape[:2]
        if th < 4 or tw < 4:
            return 999.0, -1.0
        if p_norm.shape[:2] != (th, tw):
            p_norm = cv2.resize(p_norm, (tw, th), interpolation=cv2.INTER_AREA)
        my = int(round(th * 0.16))
        mx = int(round(tw * 0.16))
        if th - 2 * my < 8 or tw - 2 * mx < 8:
            c1, c2 = p_norm, t_norm
        else:
            c1 = p_norm[my : th - my, mx : tw - mx]
            c2 = t_norm[my : th - my, mx : tw - mx]

        lab1 = cv2.cvtColor(c1, cv2.COLOR_BGR2LAB).astype(np.float32)
        lab2 = cv2.cvtColor(c2, cv2.COLOR_BGR2LAB).astype(np.float32)
        da = lab1[..., 1] - lab2[..., 1]
        db = lab1[..., 2] - lab2[..., 2]
        chroma_diff = float(np.mean(np.sqrt(da * da + db * db)))

        hsv1 = cv2.cvtColor(c1, cv2.COLOR_BGR2HSV)
        hsv2 = cv2.cvtColor(c2, cv2.COLOR_BGR2HSV)
        m1 = (hsv1[..., 1] > 25).astype(np.uint8) * 255
        m2 = (hsv2[..., 1] > 25).astype(np.uint8) * 255
        cnt1 = cv2.countNonZero(m1)
        cnt2 = cv2.countNonZero(m2)
        if cnt1 >= 20 and cnt2 >= 20:
            h1 = cv2.calcHist([hsv1], [0, 1], m1, [24, 12], [0, 180, 0, 256])
            h2 = cv2.calcHist([hsv2], [0, 1], m2, [24, 12], [0, 180, 0, 256])
            cv2.normalize(h1, h1, 0, 1, cv2.NORM_MINMAX)
            cv2.normalize(h2, h2, 0, 1, cv2.NORM_MINMAX)
            hs_corr = float(cv2.compareHist(h1, h2, cv2.HISTCMP_CORREL))
        elif cnt1 < 20 and cnt2 < 20:
            hs_corr = 1.0
        else:
            hs_corr = 0.0

        if not (math.isfinite(chroma_diff) and math.isfinite(hs_corr)):
            return 999.0, -1.0
        return chroma_diff, hs_corr

    def find_seed_icon(self, img_bgr: np.ndarray, crop_name: str):
        """在底部种子栏区域多尺度严格彩色查找指定作物的种子图标，返回 ((x, y), score)。

        禁用灰度/边缘降级，并叠加中心花朵区 CIE Lab 色度距离与 HSV 色相-饱和度直方图复核，
        杜绝同系异色作物（如白/粉初心蕊、粉/蓝筑梦花、紫/蓝听海铃、珊瑚/彩色星云球、黄/红时光珀）误匹配。
        """
        if not isinstance(crop_name, str) or not crop_name.strip():
            return None, 0.0
        norm_img = self._coerce_bgr_uint8(img_bgr)
        if norm_img is None:
            return None, 0.0
        path = seed_template_path(crop_name, templates_dir=self.dir)
        if not path.is_file():
            return None, 0.0
        h, w = norm_img.shape[:2]
        metrics = ScreenMetrics(w, h)
        roi = metrics.bottom_band_roi(0.01, 0.99, top_dist_from_bottom_base=650, bottom_dist_from_bottom_base=0)
        res = self.match_multi(
            norm_img,
            paths=[path],
            region=roi,
            scales=self.ui_scales,
            allow_fallback=False,
        )
        if res.found and res.center is not None and res.bbox is not None:
            bx0, by0, bx1, by1 = res.bbox
            patch = norm_img[max(0, by0) : min(h, by1), max(0, bx0) : min(w, bx1)]
            tpl_bgr = self.pool.get_scaled_from_path(path, screen_w=w, scale=res.scale, mode="bgr")
            if tpl_bgr is not None:
                chroma_diff, hs_corr = self._seed_color_fidelity(patch, tpl_bgr)
                if chroma_diff > self.SEED_MAX_CHROMA_DIFF or hs_corr < self.SEED_MIN_HS_CORR:
                    return None, 0.0
            return res.center, float(res.score)
        return None, float(res.rejected_score)

    def find_go_home(self, img_bgr: np.ndarray) -> MatchResult:
        """在右侧区域多模板/多尺度查找回家按钮（需存在 go_home* 模板）。"""
        h, w = img_bgr.shape[:2]
        metrics = ScreenMetrics(w, h)
        roi = metrics.bottom_band_roi(0.72, 1.00, top_dist_from_bottom_base=1100, bottom_dist_from_bottom_base=220)
        return self.match_multi(img_bgr, group="go_home", region=roi, scales=self.ui_scales)

    def find_popup_close(self, img_bgr: np.ndarray, *, fast_only: bool = False) -> MatchResult:
        """在安全可视区内查找弹窗关闭按钮（popup_close* 模板池，优先原生尺度快速命中）。

        `fast_only=True` 仅执行原生尺度严格彩色快路径，避免重启冷启动轮询期每 2s 全降级扫描耗时。
        """
        norm = self._coerce_bgr_uint8(img_bgr)
        if norm is None:
            return MatchResult(found=False)
        h, w = norm.shape[:2]
        metrics = ScreenMetrics(w, h)
        roi = (0, metrics.top_safe_y, w, metrics.bottom_safe_y)
        fast = self.match_multi(
            norm,
            group="popup_close",
            region=roi,
            scales=(1.0,),
            allow_fallback=False,
        )
        if fast.found or fast_only:
            return fast
        return self.match_multi(
            norm,
            group="popup_close",
            region=roi,
            scales=(1.0, 0.85, 1.15),
        )

    # ---------- 成熟向日葵检测 ----------
    @staticmethod
    def _nms(points: list[tuple[float, float, float, str]], min_dist: float) -> list[tuple[float, float, float, str]]:
        """points: (score, x, y, mode)；按分数贪心去重。"""
        kept: list[tuple[float, float, float, str]] = []
        min_d2 = float(min_dist) ** 2
        for score, x, y, mode in sorted(points, key=lambda it: it[0], reverse=True):
            if all((x - kx) ** 2 + (y - ky) ** 2 >= min_d2 for _, kx, ky, _ in kept):
                kept.append((score, x, y, mode))
        return kept

    def find_mature_flowers(self, img_bgr: np.ndarray) -> list[dict]:
        """在整个花园区域多模板 + 多尺度匹配成熟花盘，支持换皮降级并返回去重后的中心点。"""
        h, w = img_bgr.shape[:2]
        metrics = ScreenMetrics(w, h)
        x0, y0, x1, y1 = metrics.roi_to_px(0.03, 0.42, 0.97, 0.82)
        roi_bgr = img_bgr[y0:y1, x0:x1]
        tpl_paths = self.pool.list_group_paths("flower_head")
        if not tpl_paths:
            return []

        candidates: list[tuple[float, float, float, str]] = []
        min_dist = max(24.0, self.FLOWER_MIN_DIST * metrics.scale)

        def _scan_mode(roi_img: np.ndarray, mode: str, threshold: float, require_margin: float) -> None:
            if mode == "edge" and int(np.count_nonzero(roi_img > 10)) < 16:
                return
            rh, rw = roi_img.shape[:2]
            pool_mode = "bgr" if mode == "color" else mode
            for scale in self.flower_scales:
                for p in tpl_paths:
                    tpl = self.pool.get_scaled_from_path(p, screen_w=w, scale=scale, mode=pool_mode)
                    if tpl is None:
                        continue
                    th, tw = tpl.shape[:2]
                    if th < 6 or tw < 6 or th > rh or tw > rw:
                        continue
                    if mode == "edge" and int(np.count_nonzero(tpl > 10)) < 12:
                        continue
                    try:
                        res = cv2.matchTemplate(roi_img, tpl, cv2.TM_CCOEFF_NORMED)
                    except cv2.error:
                        continue
                    # 多实例成熟花显著性判据：相对响应图 p95 背景基线比较，避免多朵相同花互为次优峰误杀
                    bg_p95 = max(0.0, float(np.percentile(res, 95))) if require_margin > 0.0 and res.size > 0 else 0.0
                    work = res.copy()
                    radius = max(18, int(round(42 * scale * metrics.scale)))
                    while True:
                        _, mx, _, loc = cv2.minMaxLoc(work)
                        if not math.isfinite(mx) or mx < threshold:
                            break
                        if require_margin > 0.0 and (float(mx) - bg_p95) < require_margin:
                            break
                        lx, ly = int(loc[0]), int(loc[1])
                        if mode == "gray":
                            patch = roi_img[ly : ly + th, lx : lx + tw]
                            if int(cv2.countNonZero(cv2.Canny(patch, 40, 120))) < 12:
                                cv2.circle(work, loc, radius, -1.0, -1)
                                continue
                        cx = x0 + lx + tw / 2.0
                        cy = y0 + ly + th / 2.0
                        candidates.append((float(mx), float(cx), float(cy), mode))
                        cv2.circle(work, loc, radius, -1.0, -1)
                        if len(candidates) >= 80:
                            break

        _scan_mode(roi_bgr, "color", self.FLOWER_THRESHOLD, 0.0)
        if not candidates:
            roi_gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY) if roi_bgr.ndim == 3 else roi_bgr
            _scan_mode(roi_gray, "gray", max(self.gray_threshold, 0.66), self.fallback_margin)
        if not candidates:
            roi_gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY) if roi_bgr.ndim == 3 else roi_bgr
            roi_edge = _prepare_edge_map(roi_gray)
            _scan_mode(roi_edge, "edge", max(self.edge_threshold, 0.58), self.fallback_margin)

        merged = self._nms(candidates, min_dist)
        return [
            {"score": s, "x": int(round(x)), "y": int(round(y)), "mode": mode}
            for s, x, y, mode in merged
        ]

    # ---------- 空地块点击点 ----------
    @staticmethod
    def soil_mask(img_bgr: np.ndarray):
        hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
        h, s, v = cv2.split(hsv)
        mask = ((h >= 6) & (h < 28) & (s > 65) & (v >= 35) & (v < 210)).astype(np.uint8) * 255
        H = img_bgr.shape[0]
        mask[: int(H * 0.30)] = 0
        mask[int(H * 0.86) :] = 0
        return mask

    def guess_plot_point(self, img_bgr: np.ndarray) -> tuple[int, int] | None:
        """给一个大概率落在已解锁地块内的点（分辨率自适应面积与搜索半径）。"""
        h, w = img_bgr.shape[:2]
        metrics = ScreenMetrics(w, h)
        mask = self.soil_mask(img_bgr)
        k = max(3, int(round(9 * metrics.scale)) | 1)
        closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
        n, labels, stats, _ = cv2.connectedComponentsWithStats(closed, 8)
        if n <= 1:
            return None
        idx = max(range(1, n), key=lambda i: stats[i, cv2.CC_STAT_AREA])
        min_area = max(3000, int(round(30000 * metrics.scale * metrics.height_scale)))
        if stats[idx, cv2.CC_STAT_AREA] < min_area:
            return None
        blob = (labels == idx).astype(np.uint8)
        ys, xs = np.nonzero(blob)
        cx, cy = float(xs.mean()), float(ys.mean())
        if not blob[int(round(cy)), int(round(cx))]:
            dist = cv2.distanceTransform(blob, cv2.DIST_L2, 5)
            rad = max(40, int(round(200 * metrics.scale)))
            yy0, yy1 = max(0, int(cy - rad)), min(blob.shape[0], int(cy + rad))
            xx0, xx1 = max(0, int(cx - rad)), min(blob.shape[1], int(cx + rad))
            sub = dist[yy0:yy1, xx0:xx1]
            _, _, _, loc = cv2.minMaxLoc(sub)
            cx, cy = xx0 + loc[0], yy0 + loc[1]
        return int(round(cx)), int(round(cy))

    def find_plot_candidates(self, img_bgr: np.ndarray, max_points: int = 10) -> list[tuple[int, int]]:
        """在已解锁地块大区域内定位多个候选点击点，优先返回纯土壤最大内接圆中心（空地自动排第一，避开地块四向接缝）。"""
        norm = self._coerce_bgr_uint8(img_bgr)
        if norm is None:
            return []
        h, w = norm.shape[:2]
        metrics = ScreenMetrics(w, h)
        mask = self.soil_mask(norm)
        k = max(3, int(round(9 * metrics.scale)) | 1)
        closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((k, k), np.uint8))
        n, labels, stats, _ = cv2.connectedComponentsWithStats(closed, 8)
        if n <= 1:
            return []
        idx = max(range(1, n), key=lambda i: stats[i, cv2.CC_STAT_AREA])
        min_area = max(3000, int(round(30000 * metrics.scale * metrics.height_scale)))
        if stats[idx, cv2.CC_STAT_AREA] < min_area:
            return []
        field_region = (labels == idx).astype(np.uint8)

        hsv = cv2.cvtColor(norm, cv2.COLOR_BGR2HSV)
        hh, ss, vv = cv2.split(hsv)
        # 仅保留地块大区域内的纯亮棕土壤（排除暗色缝隙与绿色/彩色植物，避免点中接缝或已种满苗株）
        pure_soil = (
            (hh >= 10)
            & (hh < 24)
            & (ss > 80)
            & (vv >= 95)
            & (vv < 200)
            & (field_region > 0)
        ).astype(np.uint8)
        ok_size = max(3, int(round(5 * metrics.scale)) | 1)
        pure_soil = cv2.morphologyEx(pure_soil, cv2.MORPH_OPEN, np.ones((ok_size, ok_size), np.uint8))
        dist = cv2.distanceTransform(pure_soil, cv2.DIST_L2, 5)

        work = dist.copy()
        peaks: list[tuple[int, int]] = []
        rad = max(28, int(round(75 * metrics.scale)))
        min_radius = max(8.0, 12.0 * metrics.scale)
        margin = max(12, int(round(20 * metrics.scale)))
        limit = max(1, int(max_points))
        for _ in range(limit * 2):
            _, mx, _, loc = cv2.minMaxLoc(work)
            if not math.isfinite(mx) or mx < min_radius:
                break
            px, py = int(loc[0]), int(loc[1])
            cv2.circle(work, (px, py), rad, 0.0, -1)
            if margin < px < w - margin and metrics.top_safe_y < py < metrics.bottom_safe_y - margin:
                peaks.append((px, py))
                if len(peaks) >= limit:
                    break
        return peaks

    # ---------- 好友花园 ----------
    @staticmethod
    def white_mask(img_bgr: np.ndarray):
        hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
        _, s, v = cv2.split(hsv)
        return ((v >= 195) & (s <= 70)).astype(np.uint8) * 255

    def find_friend_markers(self, img_bgr: np.ndarray, threshold: float = 0.54) -> list[dict]:
        """检测好友花园花朵上方的白色小剪刀标记（动态屏宽缩放 + 多尺度 + scissors_marker 兜底）。"""
        h, w = img_bgr.shape[:2]
        metrics = ScreenMetrics(w, h)
        x0, y0, x1, y1 = metrics.roi_to_px(0.03, 0.42, 0.97, 0.76)
        roi_white = self.white_mask(img_bgr)[y0:y1, x0:x1]
        raw: list[tuple[float, float, float, str]] = []

        mask_paths = self.pool.list_group_paths("scissors_mask")
        marker_scales = (0.85, 0.95, 1.00, 1.10, 1.25)
        for sc in marker_scales:
            for mp in mask_paths:
                tpl = self.pool.get_scaled_from_path(mp, screen_w=w, scale=sc, mode="raw_gray")
                if tpl is None:
                    continue
                th, tw = tpl.shape[:2]
                if th < 4 or tw < 4 or roi_white.shape[0] < th or roi_white.shape[1] < tw:
                    continue
                try:
                    res = cv2.matchTemplate(roi_white, tpl, cv2.TM_CCOEFF_NORMED)
                except cv2.error:
                    continue
                work = res.copy()
                rad = max(14, int(round(36 * sc * metrics.scale)))
                while True:
                    _, mx, _, loc = cv2.minMaxLoc(work)
                    if not math.isfinite(mx) or mx < threshold:
                        break
                    cx = x0 + loc[0] + tw / 2.0
                    cy = y0 + loc[1] + th / 2.0
                    raw.append((float(mx), float(cx), float(cy), "mask"))
                    cv2.circle(work, loc, rad, -1.0, -1)
                    if len(raw) >= 40:
                        break

        if not raw:
            # 兜底：使用彩色/灰度/边缘多模板 scissors_marker*
            m_res = self.match_multi(
                img_bgr,
                group="scissors_marker",
                region=(x0, y0, x1, y1),
                scales=self.ui_scales,
            )
            if m_res.found and m_res.center is not None:
                raw.append((float(m_res.score), float(m_res.center[0]), float(m_res.center[1]), m_res.mode))

        min_dist = max(20.0, 45.0 * metrics.scale)
        merged = self._nms(raw, min_dist)
        return [
            {"score": s, "x": int(round(x)), "y": int(round(y)), "mode": mode}
            for s, x, y, mode in merged
            if s >= threshold or mode in ("color", "gray", "edge")
        ]

    def match_big_scissors(self, img_bgr: np.ndarray) -> MatchResult:
        """检测好友花园底部的大剪刀按钮（支持多模板多尺度与换皮降级）。"""
        h, w = img_bgr.shape[:2]
        metrics = ScreenMetrics(w, h)
        roi = metrics.bottom_band_roi(0.18, 0.82, top_dist_from_bottom_base=650, bottom_dist_from_bottom_base=0)
        return self.match_multi(
            img_bgr,
            group="big_scissors",
            region=roi,
            scales=self.ui_scales,
            color_threshold=max(self.color_threshold, 0.74),
        )

    def detect_big_scissors(self, img_bgr: np.ndarray):
        """检测好友花园底部的大剪刀按钮，返回 (score, center) 保持向后兼容。"""
        res = self.match_big_scissors(img_bgr)
        if res.found and res.center is not None:
            return float(res.score), res.center
        return float(res.score), None

    def detect_active_card_center(self, img_bgr: np.ndarray) -> int | None:
        """底部好友卡片条中，当前选中卡片（暖色高亮）的水平中心（分辨率自适应）。"""
        h, w = img_bgr.shape[:2]
        metrics = ScreenMetrics(w, h)
        bx0, by0, bx1, by1 = metrics.bottom_band_roi(
            0.0, 1.0, top_dist_from_bottom_base=420, bottom_dist_from_bottom_base=90
        )
        band = img_bgr[by0:by1, bx0:bx1, :].astype(np.float32)
        if band.size == 0:
            return None
        b, _g, r = band[..., 0], band[..., 1], band[..., 2]
        warm = (r - b).mean(axis=0)
        k = max(9, int(round(31 * metrics.scale)) | 1)
        warm = np.convolve(warm, np.ones(k) / k, mode="same")
        cols = np.flatnonzero(warm > 12)
        if cols.size == 0:
            return None
        gap = max(20, int(round(80 * metrics.scale)))
        min_w = max(50, int(round(140 * metrics.scale)))
        max_w = max(min_w + 40, int(round(460 * metrics.scale)))
        breaks = np.flatnonzero(np.diff(cols) > gap)
        runs = np.split(cols, breaks + 1)
        runs = [run for run in runs if min_w <= (run[-1] - run[0]) <= max_w]
        if not runs:
            return None
        run = max(runs, key=lambda item: item[-1] - item[0])
        return int((run[0] + run[-1]) / 2)

    def is_friend_garden(self, img_bgr: np.ndarray, state: dict | None = None) -> bool:
        state = state or self.detect_state(img_bgr)
        if state.get("popup_close") or state.get("garden") or state.get("seedbar") or state.get("basket"):
            return False
        return self.detect_active_card_center(img_bgr) is not None
