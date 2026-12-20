"""配置与路径。"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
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

    def save(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        payload = self.__dict__.copy()
        for key in ("seed_icon_hint", "background_point", "friends_button", "first_visit_button", "go_home_button"):
            payload[key] = list(getattr(self, key))
        CONFIG_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls) -> "Config":
        cfg = cls()
        if CONFIG_PATH.exists():
            try:
                raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                for key, value in raw.items():
                    if hasattr(cfg, key):
                        if key in ("seed_icon_hint", "background_point", "friends_button", "first_visit_button", "go_home_button"):
                            value = tuple(value)
                        # 旧版默认背景点 (660,1200) 在新环境皮肤下会误触“星空许愿”，自动迁移到安全天空点
                        if key == "background_point" and value == (660, 1200):
                            continue
                        setattr(cfg, key, value)
            except (OSError, ValueError, TypeError):
                pass
        return cfg
