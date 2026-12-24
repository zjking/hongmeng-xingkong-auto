"""屏幕分辨率度量、相对锚点坐标、安全避让区与比例 ROI 换算。"""
from __future__ import annotations

import math
from dataclasses import dataclass

# 默认基准分辨率（华为 Mate 80 Pro Max 实测）
BASE_WIDTH = 1320
BASE_HEIGHT = 2848

# 顶部状态栏与底部手势区安全偏置比例（基于真机 uitest dumpLayout 实测 y=132/2848）
TOP_STATUS_BAR_RATIO = 132.0 / BASE_HEIGHT
BOTTOM_GESTURE_RATIO = 96.0 / BASE_HEIGHT

# 右上角元服务胶囊按钮实测区域 [993, 164][1266, 286] 与基准安全边距
CAPSULE_BASE_RECT = (993, 164, 1266, 286)
CAPSULE_MARGIN_BASE = 24

VALID_ANCHOR_CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")

# 锚点相对比例安全范围，防止畸形档案中的极端有限浮点（如 1e308）在 to_px() 溢出为 inf
ANCHOR_MIN_RATIO = -2.0
ANCHOR_MAX_RATIO = 5.0

# 各可校准点位的默认基准像素坐标与基准角（底部固定 UI 全部采用 bottom-left / bottom-right）
DEFAULT_POINT_SPECS: dict[str, tuple[int, int, str]] = {
    "background_point": (1000, 700, "top-right"),
    "friends_button": (1200, 2530, "bottom-right"),
    "first_visit_button": (1090, 1260, "top-right"),
    "go_home_button": (1170, 2115, "bottom-right"),
    "seed_icon_hint": (248, 2492, "bottom-left"),
    "friend_card_point": (660, 2470, "bottom-left"),
}

DEFAULT_FRIEND_CARD_STEP_RATIO = 293.0 / BASE_WIDTH


def _validate_finite_number(value: object, name: str) -> float:
    if isinstance(value, bool) or value is None or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须是有限数值，当前为：{value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} 不能为 NaN/Inf，当前为：{value!r}")
    return num


def _validate_dimension(value: object, name: str) -> int:
    num = _validate_finite_number(value, name)
    if num <= 0:
        raise ValueError(f"{name} 必须大于 0，当前为：{value!r}")
    parsed = int(round(num))
    if parsed <= 0:
        raise ValueError(f"{name} 必须为正整数，当前为：{value!r}")
    return parsed


@dataclass(frozen=True)
class ScreenMetrics:
    """屏幕物理/渲染坐标系度量与安全避让区计算。"""

    width: int = BASE_WIDTH
    height: int = BASE_HEIGHT

    def __post_init__(self) -> None:
        w = _validate_dimension(self.width, "width")
        h = _validate_dimension(self.height, "height")
        object.__setattr__(self, "width", w)
        object.__setattr__(self, "height", h)

    @property
    def size(self) -> tuple[int, int]:
        return (self.width, self.height)

    @property
    def scale(self) -> float:
        """基于基准屏宽 1320 的等比缩放因子。"""
        return self.width / float(BASE_WIDTH)

    @property
    def height_scale(self) -> float:
        return self.height / float(BASE_HEIGHT)

    @property
    def aspect_ratio(self) -> float:
        return self.width / float(self.height)

    @property
    def top_safe_y(self) -> int:
        """顶部状态栏下沿 Y 坐标（低于此值属于顶部状态栏避让区）。"""
        raw = int(round(self.height * TOP_STATUS_BAR_RATIO))
        if self.height <= 4:
            return 0
        return max(0, min(self.height - 2, raw))

    @property
    def bottom_safe_y(self) -> int:
        """底部手势条上沿 Y 坐标（大于等于此值属于底部手势避让区）。"""
        raw = int(round(self.height * (1.0 - BOTTOM_GESTURE_RATIO)))
        if self.height <= 4:
            return self.height
        return max(self.top_safe_y + 1, min(self.height, raw))

    @property
    def capsule_rect(self) -> tuple[int, int, int, int]:
        """右上角元服务胶囊按钮避让区 (x0, y0, x1, y1)，含安全边距。"""
        bx0, by0, bx1, by1 = CAPSULE_BASE_RECT
        margin = CAPSULE_MARGIN_BASE * self.scale
        dx_left = (BASE_WIDTH - bx0) * self.scale + margin
        dx_right = max(0.0, (BASE_WIDTH - bx1) * self.scale - margin)
        x0 = max(0, min(self.width - 1, int(round(self.width - dx_left))))
        x1 = max(x0 + 1, min(self.width, int(round(self.width - dx_right))))
        y0 = max(0, min(self.height - 1, int(round(by0 * self.scale - margin))))
        y1 = max(y0 + 1, min(self.height, int(round(by1 * self.scale + margin))))
        return (x0, y0, x1, y1)

    def scale_px(self, base_px: float, minimum: int = 1) -> int:
        """按屏宽缩放因子把 1320 基准像素长度换算到当前屏幕。"""
        val = int(round(_validate_finite_number(base_px, "base_px") * self.scale))
        return max(minimum, val)

    def is_in_avoidance_zone(self, x: int | float, y: int | float) -> bool:
        """判断坐标是否落在顶部状态栏、底部手势区或右上角元服务胶囊避让区内。"""
        fx = _validate_finite_number(x, "x")
        fy = _validate_finite_number(y, "y")
        if fy < self.top_safe_y or fy >= self.bottom_safe_y:
            return True
        cx0, cy0, cx1, cy1 = self.capsule_rect
        if cx0 <= fx <= cx1 and cy0 <= fy <= cy1:
            return True
        return False

    def clamp_point(self, x: int | float, y: int | float) -> tuple[int, int]:
        """将任意坐标裁剪到合法屏幕像素范围内 [0, width-1] x [0, height-1]。"""
        fx = _validate_finite_number(x, "x")
        fy = _validate_finite_number(y, "y")
        ix = max(0, min(self.width - 1, int(round(fx))))
        iy = max(0, min(self.height - 1, int(round(fy))))
        return (ix, iy)

    def clamp_safe_point(self, x: int | float, y: int | float) -> tuple[int, int]:
        """将坐标裁剪到屏内并避开顶部状态栏、底部手势区与右上角元服务胶囊区。"""
        fx = _validate_finite_number(x, "x")
        fy = _validate_finite_number(y, "y")
        min_y = self.top_safe_y
        max_y = max(min_y, self.bottom_safe_y - 1)
        ix = max(0, min(self.width - 1, int(round(fx))))
        iy = max(min_y, min(max_y, int(round(fy))))

        if not self.is_in_avoidance_zone(ix, iy):
            return (ix, iy)

        cx0, _cy0, _cx1, cy1 = self.capsule_rect
        pad = max(4, int(round(12 * self.scale)))
        candidates: list[tuple[int, int]] = []
        if cy1 + pad <= max_y:
            candidates.append((ix, cy1 + pad))
        if cx0 - pad >= 0:
            candidates.append((cx0 - pad, iy))
        if cy1 + 1 <= max_y:
            candidates.append((ix, cy1 + 1))
        if cx0 - 1 >= 0:
            candidates.append((cx0 - 1, iy))

        valid = [pt for pt in candidates if not self.is_in_avoidance_zone(pt[0], pt[1])]
        if valid:
            return min(valid, key=lambda pt: (pt[0] - ix) ** 2 + (pt[1] - iy) ** 2)

        fallback_x = max(0, min(self.width - 1, self.width // 2))
        fallback_y = max(min_y, min(max_y, (min_y + max_y) // 2))
        return (fallback_x, fallback_y)

    def roi_to_px(
        self,
        x0_ratio: float,
        y0_ratio: float,
        x1_ratio: float,
        y1_ratio: float,
    ) -> tuple[int, int, int, int]:
        """将 [0, 1] 比例矩形换算为像素 ROI (x0, y0, x1, y1)，保证宽高有效且不越界。"""
        rx0 = _validate_finite_number(x0_ratio, "x0_ratio")
        ry0 = _validate_finite_number(y0_ratio, "y0_ratio")
        rx1 = _validate_finite_number(x1_ratio, "x1_ratio")
        ry1 = _validate_finite_number(y1_ratio, "y1_ratio")
        if rx0 > rx1:
            rx0, rx1 = rx1, rx0
        if ry0 > ry1:
            ry0, ry1 = ry1, ry0

        rx0 = max(0.0, min(1.0, rx0))
        rx1 = max(0.0, min(1.0, rx1))
        ry0 = max(0.0, min(1.0, ry0))
        ry1 = max(0.0, min(1.0, ry1))

        x0 = max(0, min(self.width - 1, int(round(rx0 * self.width))))
        x1 = max(x0 + 1, min(self.width, int(round(rx1 * self.width))))
        if x1 <= x0:
            x0 = max(0, self.width - 1)
            x1 = self.width

        y0 = max(0, min(self.height - 1, int(round(ry0 * self.height))))
        y1 = max(y0 + 1, min(self.height, int(round(ry1 * self.height))))
        if y1 <= y0:
            y0 = max(0, self.height - 1)
            y1 = self.height
        return (x0, y0, x1, y1)

    def bottom_band_roi(
        self,
        x0_ratio: float,
        x1_ratio: float,
        top_dist_from_bottom_base: float,
        bottom_dist_from_bottom_base: float = 0.0,
    ) -> tuple[int, int, int, int]:
        """按底部边角与等比缩放 scale 计算底部固定 UI 区域的像素 ROI，兼容异宽高比屏幕。"""
        rx0 = max(0.0, min(1.0, _validate_finite_number(x0_ratio, "x0_ratio")))
        rx1 = max(0.0, min(1.0, _validate_finite_number(x1_ratio, "x1_ratio")))
        if rx0 > rx1:
            rx0, rx1 = rx1, rx0
        top_d = max(0.0, _validate_finite_number(top_dist_from_bottom_base, "top_dist_from_bottom_base"))
        bot_d = max(0.0, _validate_finite_number(bottom_dist_from_bottom_base, "bottom_dist_from_bottom_base"))
        if bot_d > top_d:
            top_d, bot_d = bot_d, top_d

        x0 = max(0, min(self.width - 1, int(round(rx0 * self.width))))
        x1 = max(x0 + 1, min(self.width, int(round(rx1 * self.width))))
        y0 = max(0, min(self.height - 1, int(round(self.height - top_d * self.scale))))
        y1 = max(y0 + 1, min(self.height, int(round(self.height - bot_d * self.scale))))
        return (x0, y0, x1, y1)


BASE_METRICS = ScreenMetrics(BASE_WIDTH, BASE_HEIGHT)


@dataclass(frozen=True)
class Anchor:
    """相对边角锚点坐标。

    以 `corner`（top-left / top-right / bottom-left / bottom-right）为原点，
    存储相对于基准屏幕 (1320x2848) 的归一化偏置 (rx, ry)。
    映射至任意屏幕时按 `scale = width / 1320.0` 从对应边角等比展开并裁剪在合法屏内。
    """

    corner: str
    rx: float
    ry: float

    def __post_init__(self) -> None:
        corner = str(self.corner or "").strip().lower()
        if corner not in VALID_ANCHOR_CORNERS:
            raise ValueError(f"不支持的锚点基准角：{self.corner!r}，可选：{VALID_ANCHOR_CORNERS}")
        rx = _validate_finite_number(self.rx, "rx")
        ry = _validate_finite_number(self.ry, "ry")
        if not (ANCHOR_MIN_RATIO <= rx <= ANCHOR_MAX_RATIO):
            raise ValueError(f"rx 超出合理范围 [{ANCHOR_MIN_RATIO}, {ANCHOR_MAX_RATIO}]：{rx!r}")
        if not (ANCHOR_MIN_RATIO <= ry <= ANCHOR_MAX_RATIO):
            raise ValueError(f"ry 超出合理范围 [{ANCHOR_MIN_RATIO}, {ANCHOR_MAX_RATIO}]：{ry!r}")
        object.__setattr__(self, "corner", corner)
        object.__setattr__(self, "rx", rx)
        object.__setattr__(self, "ry", ry)

    @classmethod
    def from_px(
        cls,
        x: int | float,
        y: int | float,
        metrics: ScreenMetrics = BASE_METRICS,
        corner: str = "top-left",
    ) -> "Anchor":
        """将给定屏幕下的像素坐标转换为相对锚点坐标。"""
        fx = _validate_finite_number(x, "x")
        fy = _validate_finite_number(y, "y")
        corner_norm = str(corner or "").strip().lower()
        if corner_norm not in VALID_ANCHOR_CORNERS:
            raise ValueError(f"不支持的锚点基准角：{corner!r}")
        scale = metrics.scale
        dx = fx if corner_norm.endswith("left") else (metrics.width - fx)
        dy = fy if corner_norm.startswith("top") else (metrics.height - fy)
        rx = dx / (BASE_WIDTH * scale)
        ry = dy / (BASE_HEIGHT * scale)
        return cls(corner=corner_norm, rx=round(rx, 6), ry=round(ry, 6))

    def to_px(self, metrics: ScreenMetrics = BASE_METRICS, *, clamp_safe: bool = False) -> tuple[int, int]:
        """将相对锚点坐标映射到目标屏幕像素坐标并裁剪在合法屏内。"""
        scale = metrics.scale
        dx = self.rx * BASE_WIDTH * scale
        dy = self.ry * BASE_HEIGHT * scale
        x = dx if self.corner.endswith("left") else (metrics.width - dx)
        y = dy if self.corner.startswith("top") else (metrics.height - dy)
        if clamp_safe:
            return metrics.clamp_safe_point(x, y)
        return metrics.clamp_point(x, y)

    def to_dict(self) -> dict[str, object]:
        return {
            "corner": self.corner,
            "rx": round(self.rx, 6),
            "ry": round(self.ry, 6),
        }

    @classmethod
    def from_dict(cls, data: object) -> "Anchor":
        if not isinstance(data, dict):
            raise ValueError("Anchor 数据必须是字典")
        return cls(
            corner=str(data.get("corner", "")),
            rx=data.get("rx"),  # type: ignore[arg-type]
            ry=data.get("ry"),  # type: ignore[arg-type]
        )


def default_anchors() -> dict[str, Anchor]:
    """返回基于 1320x2848 实测点位生成的默认相对锚点字典。"""
    return {
        name: Anchor.from_px(px, py, BASE_METRICS, corner=corner)
        for name, (px, py, corner) in DEFAULT_POINT_SPECS.items()
    }
