"""设备自适应档案管理：脱敏设备 ID、比例锚点持久化与旧版配置无损迁移。"""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import CONFIG_PATH, DATA_DIR, SCHEMA_VERSION
from .metrics import (
    Anchor,
    BASE_HEIGHT,
    BASE_METRICS,
    BASE_WIDTH,
    DEFAULT_FRIEND_CARD_STEP_RATIO,
    DEFAULT_POINT_SPECS,
    ScreenMetrics,
    default_anchors,
)

PROFILES_DIR = DATA_DIR / "profiles"
_SAFE_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")


def device_profile_id(serial: str | None) -> str:
    """将设备序列号哈希为 12 位脱敏档案 ID；空序列号回退 'default'。"""
    raw = "" if serial is None else str(serial).strip()
    if not raw:
        return "default"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def sanitize_profile_id(profile_id: str | None) -> str:
    """校验并清理档案 ID，防止路径穿越或写入明文非法字符。"""
    raw = "" if profile_id is None else str(profile_id).strip()
    if not raw:
        return "default"
    if _SAFE_PROFILE_ID_RE.match(raw):
        return raw
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def profile_file_path(profile_id: str, profiles_dir: Path | None = None) -> Path:
    base = Path(profiles_dir) if profiles_dir is not None else PROFILES_DIR
    safe_id = sanitize_profile_id(profile_id)
    return base / f"{safe_id}.json"


def _parse_valid_point(value: object) -> tuple[int, int] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    x, y = value
    if isinstance(x, bool) or isinstance(y, bool) or x is None or y is None:
        return None
    try:
        fx, fy = float(x), float(y)
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return None
        return (int(round(fx)), int(round(fy)))
    except (ValueError, TypeError, OverflowError):
        return None


def _parse_positive_int(value: object, default: int, min_val: int = 1, max_val: int = 100000) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)  # type: ignore[arg-type]
        if not math.isfinite(num):
            return default
        parsed = int(round(num))
    except (ValueError, TypeError, OverflowError):
        return default
    if parsed < min_val or parsed > max_val:
        return default
    return parsed


def _parse_positive_float(value: object, default: float, min_val: float = 0.01, max_val: float = 1.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)  # type: ignore[arg-type]
        if not math.isfinite(num):
            return default
    except (ValueError, TypeError, OverflowError):
        return default
    if num < min_val or num > max_val:
        return default
    return num


@dataclass
class DeviceProfile:
    """单台设备的脱敏分辨率与相对锚点档案（严禁保存明文设备序列号）。"""

    profile_id: str = "default"
    schema_version: int = SCHEMA_VERSION
    screen_width: int = BASE_WIDTH
    screen_height: int = BASE_HEIGHT
    anchors: dict[str, Anchor] = field(default_factory=default_anchors)
    friend_card_step_ratio: float = DEFAULT_FRIEND_CARD_STEP_RATIO
    calibrated_keys: list[str] = field(default_factory=list)
    updated_at: str = ""

    def __post_init__(self) -> None:
        self.normalize()

    def normalize(self) -> None:
        self.profile_id = sanitize_profile_id(self.profile_id)
        self.schema_version = SCHEMA_VERSION
        self.screen_width = _parse_positive_int(self.screen_width, BASE_WIDTH, 100, 16384)
        self.screen_height = _parse_positive_int(self.screen_height, BASE_HEIGHT, 100, 16384)
        self.friend_card_step_ratio = _parse_positive_float(
            self.friend_card_step_ratio, DEFAULT_FRIEND_CARD_STEP_RATIO, 0.05, 0.8
        )
        defaults = default_anchors()
        cleaned: dict[str, Anchor] = {}
        raw_anchors = self.anchors if isinstance(self.anchors, dict) else {}
        for key, default_anchor in defaults.items():
            val = raw_anchors.get(key)
            if isinstance(val, Anchor):
                cleaned[key] = val
            elif isinstance(val, dict):
                try:
                    cleaned[key] = Anchor.from_dict(val)
                except (ValueError, TypeError):
                    cleaned[key] = default_anchor
            else:
                cleaned[key] = default_anchor
        # 保留扩展锚点（合法才保留）
        for key, val in raw_anchors.items():
            if key in cleaned or not isinstance(key, str) or not key.strip():
                continue
            if isinstance(val, Anchor):
                cleaned[key] = val
            elif isinstance(val, dict):
                try:
                    cleaned[key] = Anchor.from_dict(val)
                except (ValueError, TypeError):
                    pass
        self.anchors = cleaned

        if isinstance(self.calibrated_keys, (list, tuple, set)):
            seen: list[str] = []
            for item in self.calibrated_keys:
                if isinstance(item, str) and item in self.anchors and item not in seen:
                    seen.append(item)
            self.calibrated_keys = seen
        else:
            self.calibrated_keys = []
        self.updated_at = "" if self.updated_at is None else str(self.updated_at).strip()

    def metrics(self) -> ScreenMetrics:
        return ScreenMetrics(self.screen_width, self.screen_height)

    def update_screen_size(self, width: int, height: int) -> bool:
        """更新档案记录的屏幕尺寸；若变化则返回 True。"""
        m = ScreenMetrics(width, height)
        changed = (m.width != self.screen_width) or (m.height != self.screen_height)
        self.screen_width = m.width
        self.screen_height = m.height
        return changed

    def resolve_point(
        self,
        name: str,
        metrics: ScreenMetrics | None = None,
        *,
        safe: bool = False,
    ) -> tuple[int, int]:
        m = metrics or self.metrics()
        anchor = self.anchors.get(name) or default_anchors().get(name)
        if anchor is None:
            raise KeyError(f"未知锚点名称：{name}")
        return anchor.to_px(m, clamp_safe=safe)

    def resolve_friend_card_step(self, metrics: ScreenMetrics | None = None) -> int:
        m = metrics or self.metrics()
        return max(20, int(round(self.friend_card_step_ratio * m.width)))

    def set_point_from_px(
        self,
        name: str,
        x: int | float,
        y: int | float,
        metrics: ScreenMetrics | None = None,
        *,
        corner: str | None = None,
        mark_calibrated: bool = True,
    ) -> Anchor:
        m = metrics or self.metrics()
        default_corner = DEFAULT_POINT_SPECS.get(name, (0, 0, "top-left"))[2]
        use_corner = corner or (self.anchors[name].corner if name in self.anchors else default_corner)
        anchor = Anchor.from_px(x, y, m, corner=use_corner)
        self.anchors[name] = anchor
        if mark_calibrated and name not in self.calibrated_keys:
            self.calibrated_keys.append(name)
        return anchor

    def to_dict(self) -> dict[str, object]:
        self.normalize()
        return {
            "schema_version": self.schema_version,
            "profile_id": self.profile_id,
            "screen_width": self.screen_width,
            "screen_height": self.screen_height,
            "anchors": {k: v.to_dict() for k, v in self.anchors.items()},
            "friend_card_step_ratio": round(self.friend_card_step_ratio, 6),
            "calibrated_keys": list(self.calibrated_keys),
            "updated_at": self.updated_at or datetime.datetime.now().isoformat(timespec="seconds"),
        }

    @classmethod
    def from_dict(cls, data: object, profile_id: str = "default") -> "DeviceProfile":
        if not isinstance(data, dict):
            return cls(profile_id=profile_id)
        pid = sanitize_profile_id(profile_id or str(data.get("profile_id", "default")))
        anchors_out = default_anchors()
        raw_anchors = data.get("anchors")
        if isinstance(raw_anchors, dict):
            for key, item in raw_anchors.items():
                if not isinstance(key, str) or not key.strip():
                    continue
                try:
                    anchors_out[key] = Anchor.from_dict(item)
                except (ValueError, TypeError):
                    pass
        prof = cls(
            profile_id=pid,
            schema_version=SCHEMA_VERSION,
            screen_width=_parse_positive_int(data.get("screen_width"), BASE_WIDTH, 100, 16384),
            screen_height=_parse_positive_int(data.get("screen_height"), BASE_HEIGHT, 100, 16384),
            anchors=anchors_out,
            friend_card_step_ratio=_parse_positive_float(
                data.get("friend_card_step_ratio"), DEFAULT_FRIEND_CARD_STEP_RATIO, 0.05, 0.8
            ),
            calibrated_keys=data.get("calibrated_keys", []),  # type: ignore[arg-type]
            updated_at="" if data.get("updated_at") is None else str(data.get("updated_at")),
        )
        prof.normalize()
        return prof

    @classmethod
    def migrate_from_legacy_config(cls, raw: object, profile_id: str = "default") -> "DeviceProfile":
        """将旧版 config.json（1320x2848 像素坐标）无损迁移为相对锚点档案。"""
        prof = cls(profile_id=profile_id)
        if not isinstance(raw, dict):
            return prof

        point_map = (
            "background_point",
            "friends_button",
            "first_visit_button",
            "go_home_button",
            "seed_icon_hint",
        )
        for key in point_map:
            if key not in raw:
                continue
            pt = _parse_valid_point(raw.get(key))
            if pt is None:
                continue
            # 完整兼容原有 (660, 1200) -> 安全天空点 (1000, 700) 迁移规则
            if key == "background_point" and pt == (660, 1200):
                pt = (1000, 700)
            corner = DEFAULT_POINT_SPECS[key][2]
            prof.anchors[key] = Anchor.from_px(pt[0], pt[1], BASE_METRICS, corner=corner)

        if "friend_card_y" in raw:
            card_y = _parse_positive_int(raw.get("friend_card_y"), 2470, 0, BASE_HEIGHT)
            prof.anchors["friend_card_point"] = Anchor.from_px(
                660, card_y, BASE_METRICS, corner=DEFAULT_POINT_SPECS["friend_card_point"][2]
            )

        if "friend_card_step" in raw:
            step = _parse_positive_int(raw.get("friend_card_step"), 293, 20, BASE_WIDTH)
            prof.friend_card_step_ratio = round(step / float(BASE_WIDTH), 6)

        # 若配置包含合法的 screen_size，一并带入
        ss = _parse_valid_point(raw.get("screen_size"))
        if ss is not None and 100 <= ss[0] <= 16384 and 100 <= ss[1] <= 16384:
            prof.screen_width, prof.screen_height = ss

        prof.normalize()
        return prof

    def save(self, profiles_dir: Path | None = None, path: Path | None = None) -> Path:
        target = Path(path) if path is not None else profile_file_path(self.profile_id, profiles_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.updated_at = datetime.datetime.now().isoformat(timespec="seconds")
        payload = self.to_dict()
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return target

    @classmethod
    def load(
        cls,
        serial_or_id: str = "",
        *,
        profiles_dir: Path | None = None,
        profile_path: Path | None = None,
        legacy_config_path: Path | None = CONFIG_PATH,
        is_profile_id: bool = False,
    ) -> "DeviceProfile":
        """自动载入设备档案；档案不存在时平滑从旧版 config.json 迁移；损坏 JSON 安全回退。"""
        if profile_path is not None:
            target = Path(profile_path)
            pid = sanitize_profile_id(target.stem or "default")
        else:
            pid = sanitize_profile_id(serial_or_id) if is_profile_id else device_profile_id(serial_or_id)
            target = profile_file_path(pid, profiles_dir)

        if target.is_file():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
                return cls.from_dict(raw, profile_id=pid)
            except (OSError, ValueError, TypeError):
                return cls(profile_id=pid)

        if legacy_config_path is not None:
            legacy = Path(legacy_config_path)
            if legacy.is_file():
                try:
                    raw_cfg = json.loads(legacy.read_text(encoding="utf-8"))
                    return cls.migrate_from_legacy_config(raw_cfg, profile_id=pid)
                except (OSError, ValueError, TypeError):
                    pass

        return cls(profile_id=pid)


def resolve_profile_arg(
    profile_arg: str,
    *,
    serial: str = "",
    profiles_dir: Path | None = None,
) -> tuple[str, Path, bool]:
    """解析 CLI `--profile` 参数，返回 `(profile_id, path, is_explicit_path)`。

    显式路径（`.json` 后缀、含路径分隔符或已存在文件）与纯 `profile_id` 严格区分，
    避免将本地文件路径写入 `config.json` 的 `profile_id` 字段。
    """
    arg = (profile_arg or "").strip()
    if not arg:
        pid = device_profile_id(serial)
        return pid, profile_file_path(pid, profiles_dir), False
    p = Path(arg)
    is_explicit = p.suffix.lower() == ".json" or "/" in arg or "\\" in arg or p.is_file()
    if is_explicit:
        pid = sanitize_profile_id(p.stem or "default")
        return pid, p, True
    pid = sanitize_profile_id(arg)
    return pid, profile_file_path(pid, profiles_dir), False
