"""作物目录与种子图标模板管理。"""
from __future__ import annotations

import hashlib
from pathlib import Path

from .config import TEMPLATES_DIR
from .metrics import BASE_WIDTH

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
    ("黄色时光珀", 10800),
    ("红色时光珀", 10800),
    ("草莓毛茸茸", 14400),
    ("芋泥毛绒绒", 14400),
    ("霞汐水晶莲", 14400),
    ("鎏金水晶莲", 14400),
    ("桃汐发条葵", 14400),
    ("绮幻发条葵", 14400),
]

# 有成熟外观模板的作物可以使用“视觉识别成熟”快速路径；
# 其它作物使用与作物无关的“点地块看反应”探测方式。
PRESET_SLUGS = {
    "黄色向日葵": "seed_yellow_sunflower",
    "彩色向日葵": "seed_colorful_sunflower",
    "白色初心蕊": "seed_white_chuxin",
    "粉色初心蕊": "seed_pink_chuxin",
    "粉色筑梦花": "seed_pink_zhumeng",
    "蓝色筑梦花": "seed_blue_zhumeng",
    "紫色听海铃": "seed_purple_tinghailing",
    "蓝色听海铃": "seed_blue_tinghailing",
    "珊瑚星云球": "seed_coral_xingyunqiu",
    "彩色星云球": "seed_colorful_xingyunqiu",
    "黄色时光珀": "seed_yellow_shiguangpo",
    "红色时光珀": "seed_red_shiguangpo",
    "草莓毛茸茸": "seed_strawberry_maorongrong",
    "芋泥毛绒绒": "seed_taro_maorongrong",
    "霞汐水晶莲": "seed_xiaxi_shuijinglian",
    "鎏金水晶莲": "seed_liujin_shuijinglian",
    "桃汐发条葵": "seed_taoxi_fatiaokui",
    "绮幻发条葵": "seed_qihuan_fatiaokui",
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


def seed_template_path(name: str, templates_dir: str | Path = TEMPLATES_DIR) -> Path:
    slug = PRESET_SLUGS.get(name)
    if slug is None:
        slug = "custom_" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]
    return Path(templates_dir) / "crops" / f"{slug}.png"


def seed_template_exists(name: str, templates_dir: str | Path = TEMPLATES_DIR) -> bool:
    return seed_template_path(name, templates_dir=templates_dir).is_file()


def all_seed_template_paths(templates_dir: str | Path = TEMPLATES_DIR) -> list[Path]:
    folder = Path(templates_dir) / "crops"
    if not folder.is_dir():
        return []
    return sorted(folder.glob("*.png"))


def save_seed_icon(
    image,
    name: str,
    click_x: int,
    click_y: int,
    half_w: int = 80,
    half_h: int = 75,
    *,
    templates_dir: str | Path = TEMPLATES_DIR,
) -> Path:
    """从截图里按当前屏宽等比剪下目标作物图标，并归一化到基准宽 1320 尺寸 (160x150) 后保存。"""
    from PIL import Image

    w, h = image.size
    scale = (w / float(BASE_WIDTH)) if w > 0 else 1.0
    eff_hw = max(8, int(round(half_w * scale)))
    eff_hh = max(8, int(round(half_h * scale)))
    box_w = min(w, eff_hw * 2)
    box_h = min(h, eff_hh * 2)
    left = max(0, min(w - box_w, int(round(click_x)) - box_w // 2))
    top = max(0, min(h - box_h, int(round(click_y)) - box_h // 2))
    patch = image.crop((left, top, left + box_w, top + box_h))
    # 归一化到基准宽度 1320 对应的标准模板尺寸，彻底避免非 1320 设备运行期二次缩放
    target_size = (max(8, int(half_w) * 2), max(8, int(half_h) * 2))
    if patch.size != target_size:
        patch = patch.resize(target_size, Image.Resampling.LANCZOS)
    path = seed_template_path(name, templates_dir=templates_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    patch.save(path, format="PNG")
    return path
