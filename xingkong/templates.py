"""多模板池、纯文件系统扫描、Unicode 路径读图与动态屏宽缩放缓存。

注意：模块顶层禁止导入 cv2 / numpy，确保 CLI `--doctor` / `--check-hdc` 严格满足延迟导入。
"""
from __future__ import annotations

import datetime
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Sequence

from .config import TEMPLATES_DIR
from .metrics import BASE_WIDTH

# 全量标准模板前缀组
TEMPLATE_GROUPS: tuple[str, ...] = (
    "friend_button",
    "go_home",
    "scissors_marker",
    "big_scissors",
    "basket",
    "seedbar",
    "flower_head",
    "popup_close",
    "crops",
)

# GUI「采图补模板」支持的 6 类目标前缀
CAPTURABLE_TEMPLATE_GROUPS: tuple[str, ...] = (
    "friend_button",
    "go_home",
    "scissors_marker",
    "big_scissors",
    "basket",
    "popup_close",
)

TEMPLATE_GROUP_LABELS: dict[str, str] = {
    "friend_button": "好友按钮 (friend_button)",
    "go_home": "回家按钮 (go_home)",
    "scissors_marker": "好友小剪刀 (scissors_marker)",
    "big_scissors": "好友大剪刀 (big_scissors)",
    "basket": "收获篮 (basket)",
    "seedbar": "种子栏 (seedbar)",
    "flower_head": "成熟花盘 (flower_head)",
    "popup_close": "弹窗关闭 (popup_close)",
    "crops": "作物种子图标 (crops/*)",
}

_SAFE_GROUP_RE = re.compile(r"^[a-zA-Z0-9_]+$")


def scan_group_files(group: str, templates_dir: str | Path = TEMPLATES_DIR) -> list[Path]:
    """纯文件系统扫描指定前缀组下的模板图片（不导入 cv2/numpy）。"""
    root = Path(templates_dir)
    grp = (group or "").strip()
    if not grp or not root.is_dir():
        return []
    if grp == "crops":
        sub = root / "crops"
        if not sub.is_dir():
            return []
        return sorted(
            (p for p in sub.iterdir() if p.is_file() and p.suffix.lower() == ".png"),
            key=lambda p: p.name.lower(),
        )

    prefix_low = grp.lower()
    matched: list[Path] = []
    for p in root.iterdir():
        if not p.is_file() or p.suffix.lower() != ".png":
            continue
        stem_low = p.stem.lower()
        if stem_low == prefix_low or stem_low.startswith(prefix_low + "_"):
            matched.append(p)
    matched.sort(key=lambda p: p.name.lower())
    return matched


def scan_template_files(
    templates_dir: str | Path = TEMPLATES_DIR,
    groups: Sequence[str] = TEMPLATE_GROUPS,
) -> dict[str, list[Path]]:
    """纯文件系统扫描所有模板前缀组（供 CLI --doctor 与模板池复用）。"""
    return {grp: scan_group_files(grp, templates_dir) for grp in groups}


def template_group_counts(
    templates_dir: str | Path = TEMPLATES_DIR,
    groups: Sequence[str] = TEMPLATE_GROUPS,
) -> dict[str, int]:
    """返回各模板前缀组的文件数量统计（不依赖 cv2）。"""
    scanned = scan_template_files(templates_dir, groups)
    return {grp: len(paths) for grp, paths in scanned.items()}


def imread_unicode(path: str | Path, *, grayscale: bool = False):
    """兼容 Windows 中文/Unicode 路径的安全读图（延迟导入 cv2/numpy）。"""
    import cv2
    import numpy as np

    p = Path(path)
    if not p.is_file():
        return None
    try:
        buf = np.fromfile(str(p), dtype=np.uint8)
    except OSError:
        return None
    if buf.size == 0:
        return None
    flag = cv2.IMREAD_GRAYSCALE if grayscale else cv2.IMREAD_COLOR
    return cv2.imdecode(buf, flag)


def imwrite_unicode(path: str | Path, img_bgr) -> Path:
    """兼容 Windows 中文/Unicode 路径的 PNG 写图（延迟导入 cv2）。"""
    import cv2

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".png", img_bgr)
    if not ok:
        raise OSError(f"无法编码 PNG 图片：{p}")
    p.write_bytes(encoded.tobytes())
    return p


def _prepare_edge_map(gray):
    import cv2

    blurred = cv2.GaussianBlur(gray, (3, 3), 0)
    edges = cv2.Canny(blurred, 50, 150)
    # 轻微平滑 1px 边缘，容忍异分辨率缩放带来的亚像素位移
    return cv2.GaussianBlur(edges, (3, 3), 0)


def save_custom_template(
    group: str,
    image,
    bbox: tuple[int, int, int, int] | None = None,
    *,
    templates_dir: str | Path = TEMPLATES_DIR,
    source_w: int | None = None,
) -> Path:
    """保存用户补采模板，命名格式 `<prefix>_custom_<timestamp>.png`。

    `image` 可为 PIL.Image 或 OpenCV numpy BGR/灰度数组；
    若传入 `bbox=(x0, y0, x1, y1)` 则自动裁剪后按 `BASE_WIDTH / source_w` 等比归一化到 1320 基准宽度，
    彻底杜绝非 1320px 宽设备采图在运行期被二次缩放。
    """
    grp = (group or "").strip()
    if not grp or not _SAFE_GROUP_RE.match(grp):
        raise ValueError(f"非法模板组名称：{group!r}")

    root = Path(templates_dir)
    out_dir = (root / "crops") if grp == "crops" else root
    out_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.datetime.now()
    ts = now.strftime("%Y%m%d_%H%M%S") + f"_{now.microsecond // 1000:03d}"
    target = out_dir / f"{grp}_custom_{ts}.png"
    seq = 1
    while target.exists():
        target = out_dir / f"{grp}_custom_{ts}_{seq}.png"
        seq += 1

    # 校验显式 source_w（若传入）
    norm_source_w: int | None = None
    if source_w is not None and not isinstance(source_w, bool):
        sw_int = int(round(float(source_w)))
        if sw_int > 0:
            norm_source_w = sw_int

    # 支持 PIL.Image 与 numpy.ndarray
    if hasattr(image, "crop") and hasattr(image, "save") and hasattr(image, "size"):
        from PIL import Image

        w, h = image.size
        patch = image
        if bbox is not None:
            x0, y0, x1, y1 = [int(round(v)) for v in bbox]
            if x0 > x1:
                x0, x1 = x1, x0
            if y0 > y1:
                y0, y1 = y1, y0
            x0 = max(0, min(w - 1, x0))
            y0 = max(0, min(h - 1, y0))
            x1 = max(x0 + 1, min(w, x1))
            y1 = max(y0 + 1, min(h, y1))
            patch = image.crop((x0, y0, x1, y1))
            if norm_source_w is None:
                norm_source_w = w
        if norm_source_w is not None and norm_source_w != BASE_WIDTH:
            ratio = BASE_WIDTH / float(norm_source_w)
            nw = max(4, int(round(patch.width * ratio)))
            nh = max(4, int(round(patch.height * ratio)))
            if (nw, nh) != patch.size:
                patch = patch.resize((nw, nh), Image.Resampling.LANCZOS)
        patch.save(target, format="PNG")
        return target

    # numpy 数组路径
    import cv2

    h, w = image.shape[:2]
    patch = image
    if bbox is not None:
        x0, y0, x1, y1 = [int(round(v)) for v in bbox]
        if x0 > x1:
            x0, x1 = x1, x0
        if y0 > y1:
            y0, y1 = y1, y0
        x0 = max(0, min(w - 1, x0))
        y0 = max(0, min(h - 1, y0))
        x1 = max(x0 + 1, min(w, x1))
        y1 = max(y0 + 1, min(h, y1))
        patch = image[y0:y1, x0:x1]
        if norm_source_w is None:
            norm_source_w = w
    if norm_source_w is not None and norm_source_w != BASE_WIDTH:
        ratio = BASE_WIDTH / float(norm_source_w)
        ph, pw = patch.shape[:2]
        nw = max(4, int(round(pw * ratio)))
        nh = max(4, int(round(ph * ratio)))
        if nw != pw or nh != ph:
            interp = cv2.INTER_AREA if ratio < 1.0 else cv2.INTER_CUBIC
            patch = cv2.resize(patch, (nw, nh), interpolation=interp)
    return imwrite_unicode(target, patch)


class TemplatePool:
    """带动态屏宽缩放与线程安全有界 LRU 缓存的多模板池（新增模板自动生效）。"""

    def __init__(self, templates_dir: str | Path = TEMPLATES_DIR, max_cache_entries: int = 512):
        self.dir = Path(templates_dir)
        self.max_cache_entries = max(32, int(max_cache_entries))
        self._lock = threading.RLock()
        self._raw_cache: OrderedDict[tuple[str, int, bool], object] = OrderedDict()
        self._scaled_cache: OrderedDict[tuple[str, int, int, float, str], object] = OrderedDict()

    def clear_cache(self) -> None:
        with self._lock:
            self._raw_cache.clear()
            self._scaled_cache.clear()

    def list_group_paths(self, group: str) -> list[Path]:
        return scan_group_files(group, self.dir)

    def group_counts(self, groups: Sequence[str] = TEMPLATE_GROUPS) -> dict[str, int]:
        return template_group_counts(self.dir, groups)

    def _put_lru(self, cache: OrderedDict, key, value) -> None:
        with self._lock:
            cache[key] = value
            cache.move_to_end(key)
            while len(cache) > self.max_cache_entries:
                cache.popitem(last=False)

    def _load_raw(self, path: Path, *, grayscale: bool = False):
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            return None
        key = (str(path), mtime_ns, grayscale)
        with self._lock:
            cached = self._raw_cache.get(key)
            if cached is not None:
                self._raw_cache.move_to_end(key)
                return cached
        img = imread_unicode(path, grayscale=grayscale)
        if img is None:
            return None
        self._put_lru(self._raw_cache, key, img)
        return img

    def get_scaled_from_path(
        self,
        path: str | Path,
        screen_w: int = BASE_WIDTH,
        scale: float = 1.0,
        *,
        mode: str = "bgr",
    ):
        """按 `screen_w / 1320.0 * scale` 获取缩放后的模板（mode: bgr / gray / edge / raw_gray）。"""
        import cv2

        p = Path(path)
        try:
            mtime_ns = p.stat().st_mtime_ns
        except OSError:
            return None

        target_w = max(1, int(screen_w))
        scale_key = round(float(scale), 4)
        cache_key = (str(p), mtime_ns, target_w, scale_key, mode)
        with self._lock:
            cached = self._scaled_cache.get(cache_key)
            if cached is not None:
                self._scaled_cache.move_to_end(cache_key)
                return cached

        want_raw_gray = mode == "raw_gray"
        raw = self._load_raw(p, grayscale=want_raw_gray)
        if raw is None:
            return None

        eff_scale = (target_w / float(BASE_WIDTH)) * float(scale)
        if eff_scale <= 0:
            return None
        h0, w0 = raw.shape[:2]
        nw = max(1, int(round(w0 * eff_scale)))
        nh = max(1, int(round(h0 * eff_scale)))
        if nw == w0 and nh == h0:
            resized = raw
        else:
            interp = cv2.INTER_AREA if eff_scale < 1.0 else cv2.INTER_LINEAR
            resized = cv2.resize(raw, (nw, nh), interpolation=interp)

        if mode in ("bgr", "color", "raw_gray"):
            out = resized
        elif mode == "gray":
            out = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY) if resized.ndim == 3 else resized
        elif mode == "edge":
            gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY) if resized.ndim == 3 else resized
            out = _prepare_edge_map(gray)
        else:
            raise ValueError(f"未知模板模式：{mode!r}")

        self._put_lru(self._scaled_cache, cache_key, out)
        return out

    def get_scaled_group(
        self,
        group: str,
        screen_w: int = BASE_WIDTH,
        scale: float = 1.0,
        *,
        mode: str = "bgr",
    ) -> list[tuple[str, object]]:
        """获取指定前缀组下所有模板在目标屏宽与尺度下的缩放图像列表 [(name, ndarray)]。"""
        items: list[tuple[str, object]] = []
        for path in self.list_group_paths(group):
            arr = self.get_scaled_from_path(path, screen_w=screen_w, scale=scale, mode=mode)
            if arr is not None:
                items.append((path.name, arr))
        return items

    def save_custom(
        self,
        group: str,
        image,
        bbox: tuple[int, int, int, int] | None = None,
        *,
        source_w: int | None = None,
    ) -> Path:
        """保存补采模板到当前模板池目录（新增文件自动被后续匹配扫描加载）。"""
        return save_custom_template(group, image, bbox=bbox, templates_dir=self.dir, source_w=source_w)
