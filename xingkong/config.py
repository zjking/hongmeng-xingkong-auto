"""配置与路径。"""
from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass, replace
from pathlib import Path

# 开发环境：项目根目录；PyInstaller 打包后：exe 所在目录（assets/bin/data 与 exe 同级）
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
BIN_DIR = BASE_DIR / "bin"
DATA_DIR = BASE_DIR / "data"
SHOTS_DIR = BASE_DIR / "shots"
LOGS_DIR = BASE_DIR / "logs"
TEMPLATES_DIR = BASE_DIR / "assets" / "templates"
CONFIG_PATH = DATA_DIR / "config.json"

# 鸿蒙星空元服务（华为 Mate 80 Pro Max 实测）
STAR_BUNDLE = "com.atomicservice.6917586830203553346"

# 默认设备实测参数（1320x2848）
DEFAULT_SCREEN = (1320, 2848)

# 防休眠保活间隔默认与边界（秒）
DEFAULT_KEEP_AWAKE_INTERVAL = 45
MIN_KEEP_AWAKE_INTERVAL = 3
MAX_KEEP_AWAKE_INTERVAL = 3600


def clamp_keep_awake_interval(value: object, default: int = DEFAULT_KEEP_AWAKE_INTERVAL) -> int:
    """将保活点击间隔校验并限制在安全范围内，非有限数值或非法值回退默认值。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)  # type: ignore[arg-type]
        if not math.isfinite(num):
            return default
        parsed = int(round(num))
    except (ValueError, TypeError, OverflowError):
        return default
    return max(MIN_KEEP_AWAKE_INTERVAL, min(MAX_KEEP_AWAKE_INTERVAL, parsed))


def _coerce_int(value: object, default: int, min_val: int, max_val: int | None = None) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)  # type: ignore[arg-type]
        if not math.isfinite(num):
            return default
        parsed = int(round(num))
    except (ValueError, TypeError, OverflowError):
        return default
    parsed = max(min_val, parsed)
    if max_val is not None:
        parsed = min(max_val, parsed)
    return parsed


def _coerce_point(value: object, default: tuple[int, int]) -> tuple[int, int]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return default
    x, y = value
    if isinstance(x, bool) or isinstance(y, bool):
        return default
    try:
        fx, fy = float(x), float(y)
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return default
        return (int(round(fx)), int(round(fy)))
    except (ValueError, TypeError, OverflowError):
        return default


def _coerce_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


@dataclass
class Config:
    device: str = ""                 # 留空自动检测
    hdc_path: str = str(BIN_DIR / "hdc.exe")
    crop_name: str = "黄色向日葵"
    maturity_seconds: int = 60       # 成熟时间（秒）
    check_interval: int = 10         # 收获后的轮询间隔（秒）
    click_interval_ms: int = 850     # 收获篮 / 种子图标连点间隔
    max_cycle_retries: int = 3
    auto_launch: bool = True         # 不在前台时自动拉起鸿蒙星空
    keep_awake_enabled: bool = True  # 等待期间防休眠/防锁屏保活（定时点击安全天空点）
    keep_awake_interval: int = DEFAULT_KEEP_AWAKE_INTERVAL  # 防休眠保活点击间隔（秒）
    # 种子栏里目标作物的图标中心（当前 1320x2848 视图，模板匹配可自动校正）
    seed_icon_hint: tuple[int, int] = (248, 2492)
    # 安全背景点：点击上方天空空白处，可关闭弹出面板而不会误触按钮/建筑（各皮肤通用）
    background_point: tuple[int, int] = (1000, 700)
    # 好友采集相关（1320x2848 实测坐标）
    friend_tour_limit: int = 23
    friends_button: tuple[int, int] = (1200, 2530)
    first_visit_button: tuple[int, int] = (1090, 1260)
    go_home_button: tuple[int, int] = (1170, 2115)
    friend_card_y: int = 2470
    friend_card_step: int = 293
    # 自行标定的地块网格（4 列 x 6 行，前 N 行为已解锁）
    grid_path: str = str(DATA_DIR / "grid.json")

    def __post_init__(self) -> None:
        self.normalize()

    def normalize(self) -> None:
        self.device = "" if self.device is None else str(self.device).strip()
        hdc_str = "" if self.hdc_path is None else str(self.hdc_path).strip()
        self.hdc_path = hdc_str or str(BIN_DIR / "hdc.exe")
        self.crop_name = ("" if self.crop_name is None else str(self.crop_name).strip()) or "黄色向日葵"
        self.keep_awake_enabled = _coerce_bool(self.keep_awake_enabled, True)
        self.keep_awake_interval = clamp_keep_awake_interval(self.keep_awake_interval)
        self.auto_launch = _coerce_bool(self.auto_launch, True)
        self.maturity_seconds = _coerce_int(self.maturity_seconds, 60, 1)
        self.check_interval = _coerce_int(self.check_interval, 10, 1)
        self.click_interval_ms = _coerce_int(self.click_interval_ms, 850, 100)
        self.max_cycle_retries = _coerce_int(self.max_cycle_retries, 3, 1)
        self.friend_tour_limit = _coerce_int(self.friend_tour_limit, 23, 1)
        self.background_point = _coerce_point(self.background_point, (1000, 700))
        self.seed_icon_hint = _coerce_point(self.seed_icon_hint, (248, 2492))
        self.friends_button = _coerce_point(self.friends_button, (1200, 2530))
        self.first_visit_button = _coerce_point(self.first_visit_button, (1090, 1260))
        self.go_home_button = _coerce_point(self.go_home_button, (1170, 2115))
        self.friend_card_y = _coerce_int(self.friend_card_y, 2470, 0)
        self.friend_card_step = _coerce_int(self.friend_card_step, 293, 1)
        grid_str = "" if self.grid_path is None else str(self.grid_path).strip()
        self.grid_path = grid_str or str(DATA_DIR / "grid.json")

    def copy(self) -> "Config":
        """返回当前配置的独立副本，避免跨线程共享修改。"""
        return replace(self)

    def save(self, path: Path | None = None) -> None:
        self.normalize()
        target_path = Path(path) if path is not None else CONFIG_PATH
        target_path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.__dict__.copy()
        for key in ("seed_icon_hint", "background_point", "friends_button", "first_visit_button", "go_home_button"):
            payload[key] = list(getattr(self, key))
        target_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        cfg = cls()
        target_path = Path(path) if path is not None else CONFIG_PATH
        if target_path.exists():
            try:
                raw = json.loads(target_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    tuple_keys = (
                        "seed_icon_hint",
                        "background_point",
                        "friends_button",
                        "first_visit_button",
                        "go_home_button",
                    )
                    for key, value in raw.items():
                        if not hasattr(cfg, key):
                            continue
                        if key in tuple_keys:
                            if not isinstance(value, (list, tuple)) or len(value) != 2:
                                continue
                            if isinstance(value[0], bool) or isinstance(value[1], bool):
                                continue
                            try:
                                fx, fy = float(value[0]), float(value[1])
                                if not (math.isfinite(fx) and math.isfinite(fy)):
                                    continue
                                value = (int(round(fx)), int(round(fy)))
                            except (ValueError, TypeError, OverflowError):
                                continue
                            # 旧版默认背景点 (660,1200) 在新环境皮肤下会误触“星空许愿”，自动迁移到安全天空点
                            if key == "background_point" and value == (660, 1200):
                                continue
                        setattr(cfg, key, value)
            except (OSError, ValueError, TypeError):
                pass
        cfg.normalize()
        return cfg
