"""作物目录与种子图标模板管理。"""
from __future__ import annotations

import hashlib
from pathlib import Path

from .config import TEMPLATES_DIR

# 常见作物（名称, 成熟时间秒）。模板存在与否决定能否直接识别种子图标。
PRESET_CROPS: list[tuple[str, int]] = [
    ("黄色向日葵", 60),
    ("彩色向日葵", 180),
    ("白色初心蕊", 900),
    ("粉色初心蕊", 900),
    ("粉色筑梦花", 1800),
    ("蓝色筑梦花", 1800),
    ("紫色听海铃", 3600),
    ("蓝色听海铃", 3600),
    ("珊瑚星云球", 7200),
    ("彩色星云球", 7200),
]

# 有成熟外观模板的作物可以使用“视觉识别成熟”快速路径；
# 其它作物使用与作物无关的“点地块看反应”探测方式。
PRESET_SLUGS = {
    "黄色向日葵": "seed_yellow_sunflower",
    "彩色向日葵": "seed_colorful_sunflower",
    "白色初心蕊": "seed_white_chuxin",
    "粉色初心蕊": "seed_pink_chuxin",
}
MATURE_TEMPLATES = {
    "黄色向日葵": "flower_head.png",
}


def preset_names() -> list[str]:
    return [name for name, _ in PRESET_CROPS]


def preset_maturity(name: str) -> int | None:
    for crop_name, seconds in PRESET_CROPS:
        if crop_name == name:
            return seconds
    return None


def has_mature_template(name: str) -> bool:
    return name in MATURE_TEMPLATES


def seed_template_path(name: str) -> Path:
    slug = PRESET_SLUGS.get(name)
    if slug is None:
        slug = "custom_" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]
    return TEMPLATES_DIR / "crops" / f"{slug}.png"


def seed_template_exists(name: str) -> bool:
    return seed_template_path(name).is_file()


def all_seed_template_paths() -> list[Path]:
    folder = TEMPLATES_DIR / "crops"
    if not folder.is_dir():
        return []
    return sorted(folder.glob("*.png"))


def save_seed_icon(image, name: str, click_x: int, click_y: int, half_w: int = 80, half_h: int = 75) -> Path:
    """从截图里剪下目标作物图标（点击位置为中心）并保存为当前作物的种子模板。"""
    w, h = image.size
    left = max(0, min(w - half_w * 2, click_x - half_w))
    top = max(0, min(h - half_h * 2, click_y - half_h))
    patch = image.crop((left, top, left + half_w * 2, top + half_h * 2))
    path = seed_template_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    patch.save(path, format="PNG")
    return path
