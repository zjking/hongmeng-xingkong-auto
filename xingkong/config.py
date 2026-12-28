"""配置与路径。"""
from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import sys
import tempfile
import threading
from dataclasses import dataclass, replace
from pathlib import Path

from .updater import validate_download_url

# 进程内配置文件读写互斥锁（防止 GUI 自动保存与后台 Worker 并发写盘冲突）
_CONFIG_IO_LOCK = threading.RLock()


def atomic_write_text(target_path: Path, text: str, encoding: str = "utf-8") -> None:
    """同目录临时文件 + flush/fsync + os.replace 原子写盘，异常时自动清理临时文件。"""
    dst = Path(target_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            dir=str(dst.parent),
            prefix=f".{dst.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, dst)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

# 开发环境：项目根目录；PyInstaller 打包后：exe 所在目录（assets/bin/data 与 exe 同级）
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
BIN_DIR = BASE_DIR / "bin"
DATA_DIR = BASE_DIR / "data"
SHOTS_DIR = BASE_DIR / "shots"
LOGS_DIR = BASE_DIR / "logs"
ASSETS_DIR = BASE_DIR / "assets"
TEMPLATES_DIR = ASSETS_DIR / "templates"
WECHAT_QRCODE_PATH = ASSETS_DIR / "wechat_qrcode.jpg"
CONFIG_PATH = DATA_DIR / "config.json"


def resolve_asset_path(*parts: str) -> Path:
    """解析静态资源路径，兼容源码运行、目录版打包（exe 同级 assets/）与 PyInstaller _MEIPASS。"""
    candidate = ASSETS_DIR.joinpath(*parts)
    if candidate.exists():
        return candidate
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            bundled = Path(meipass) / "assets"
            bundled_candidate = bundled.joinpath(*parts)
            if bundled_candidate.exists():
                return bundled_candidate
    return candidate


# HDC 连接模式与无线调试端口边界
VALID_CONNECTION_MODES: tuple[str, ...] = ("auto", "usb", "wireless")
DEFAULT_CONNECTION_MODE = "auto"
MIN_WIRELESS_PORT = 1
MAX_WIRELESS_PORT = 65535

_HOST_CHAR_WHITELIST_RE = re.compile(r"^[A-Za-z0-9.-]+$")
_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")

# 配置结构版本
SCHEMA_VERSION = 2

# 鸿蒙星空元服务（华为 Mate 80 Pro Max 实测）
STAR_BUNDLE = "com.atomicservice.6917586830203553346"

# 默认设备实测参数（1320x2848）
DEFAULT_SCREEN = (1320, 2848)

# 作物成熟时间默认与边界（秒，最高支持 24 小时）
DEFAULT_MATURITY_SECONDS = 60
MIN_MATURITY_SECONDS = 10
MAX_MATURITY_SECONDS = 86400

# 防休眠保活间隔默认与边界（秒）
DEFAULT_KEEP_AWAKE_INTERVAL = 45
MIN_KEEP_AWAKE_INTERVAL = 3
MAX_KEEP_AWAKE_INTERVAL = 3600

# 收获篮 / 种子图标连点间隔默认与边界（毫秒）
DEFAULT_CLICK_INTERVAL_MS = 850
MIN_CLICK_INTERVAL_MS = 50
MAX_CLICK_INTERVAL_MS = 3000

# 视觉三级匹配阈值与多尺度默认参数
DEFAULT_VISION_COLOR_THRESHOLD = 0.72
DEFAULT_VISION_GRAY_THRESHOLD = 0.66
DEFAULT_VISION_EDGE_THRESHOLD = 0.55
DEFAULT_VISION_FALLBACK_MARGIN = 0.08
DEFAULT_VISION_SCALES: tuple[float, ...] = (0.75, 0.80, 0.90, 1.00, 1.12, 1.25, 1.40, 1.50)

# 自愈状态机默认参数
DEFAULT_RECOVERY_MAX_FAILURES = 5
DEFAULT_RECOVERY_BACKOFF_SECONDS = 15

# 重启兜底默认参数与边界（超时秒数 10..120，最大重试次数 1..10）
DEFAULT_RELAUNCH_TIMEOUT_SEC = 25
MIN_RELAUNCH_TIMEOUT_SEC = 10
MAX_RELAUNCH_TIMEOUT_SEC = 120
DEFAULT_RELAUNCH_MAX_RETRIES = 3
MIN_RELAUNCH_MAX_RETRIES = 1
MAX_RELAUNCH_MAX_RETRIES = 10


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


def _coerce_float(value: object, default: float, min_val: float, max_val: float) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)  # type: ignore[arg-type]
        if not math.isfinite(num):
            return default
    except (ValueError, TypeError, OverflowError):
        return default
    return max(min_val, min(max_val, num))


def _coerce_point(value: object, default: tuple[int, int]) -> tuple[int, int]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return default
    x, y = value
    if isinstance(x, bool) or isinstance(y, bool) or x is None or y is None:
        return default
    try:
        fx, fy = float(x), float(y)
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return default
        return (int(round(fx)), int(round(fy)))
    except (ValueError, TypeError, OverflowError):
        return default


def _coerce_screen_size(value: object, default: tuple[int, int] = DEFAULT_SCREEN) -> tuple[int, int]:
    pt = _coerce_point(value, default)
    if pt[0] < 100 or pt[1] < 100 or pt[0] > 16384 or pt[1] > 16384:
        return default
    return pt


def _coerce_scales(value: object, default: tuple[float, ...] = DEFAULT_VISION_SCALES) -> tuple[float, ...]:
    if not isinstance(value, (list, tuple)) or not value:
        return default
    cleaned: list[float] = []
    for item in value:
        if isinstance(item, bool) or item is None:
            continue
        try:
            num = float(item)  # type: ignore[arg-type]
        except (ValueError, TypeError, OverflowError):
            continue
        if not math.isfinite(num) or num < 0.3 or num > 3.0:
            continue
        r = round(num, 4)
        if r not in cleaned:
            cleaned.append(r)
    return tuple(cleaned) if cleaned else default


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


def coerce_connection_mode(value: object, default: str = DEFAULT_CONNECTION_MODE) -> str:
    """规范化 HDC 连接方式（auto / usb / wireless），非法值回退默认值。"""
    if isinstance(value, str):
        low = value.strip().lower()
        if low in VALID_CONNECTION_MODES:
            return low
    return default


def is_valid_wireless_host(host: object) -> bool:
    """严格白名单校验无线调试主机名或 IPv4，拒绝空格、控制字符、shell 元字符与前导 '-'。"""
    if not isinstance(host, str):
        return False
    if not host or len(host) > 253 or host != host.strip():
        return False
    if host.startswith("-") or host.startswith(".") or host.endswith(".") or ".." in host:
        return False
    if not _HOST_CHAR_WHITELIST_RE.match(host):
        return False
    labels = host.split(".")
    if all(lbl.isdigit() for lbl in labels):
        try:
            ipaddress.IPv4Address(host)
            return True
        except ValueError:
            return False
    if len(labels) > 1 and labels[-1].isdigit():
        return False
    return all(_HOST_LABEL_RE.match(lbl) is not None for lbl in labels)


def parse_wireless_port_strict(port: object) -> int | None:
    """严格解析 1~65535 无线调试端口，拒绝 bool/None/NaN/Inf/非整数/含空白/越界，并归一为原生 int。"""
    if isinstance(port, bool) or port is None:
        return None
    if isinstance(port, int):
        val = int(port)
        return val if MIN_WIRELESS_PORT <= val <= MAX_WIRELESS_PORT else None
    if isinstance(port, float):
        if not math.isfinite(port) or not port.is_integer():
            return None
        val = int(port)
        return val if MIN_WIRELESS_PORT <= val <= MAX_WIRELESS_PORT else None
    if isinstance(port, str):
        if not port or not port.isascii() or not port.isdigit():
            return None
        val = int(port)
        return val if MIN_WIRELESS_PORT <= val <= MAX_WIRELESS_PORT else None
    return None


def coerce_wireless_port(value: object, default: int = 0) -> int:
    """配置层无线端口校验：合法返回 1~65535，未配置或非法返回 default (0)。"""
    parsed = parse_wireless_port_strict(value)
    return parsed if parsed is not None else default


def parse_click_interval_ms_strict(value: object) -> int | None:
    """严格解析连点间隔（毫秒，50~3000），拒绝 bool/None/NaN/Inf/非整数/含空白/越界，并归一为原生 int。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        val = int(value)
        return val if MIN_CLICK_INTERVAL_MS <= val <= MAX_CLICK_INTERVAL_MS else None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        val = int(value)
        return val if MIN_CLICK_INTERVAL_MS <= val <= MAX_CLICK_INTERVAL_MS else None
    if isinstance(value, str):
        if not value or not value.isascii() or not value.isdigit():
            return None
        val = int(value)
        return val if MIN_CLICK_INTERVAL_MS <= val <= MAX_CLICK_INTERVAL_MS else None
    return None


def coerce_update_manifest_url(value: object) -> str:
    """校验自定义更新清单 URL，仅允许合法 https:// 地址，非法或空值回退空串（使用默认地址）。"""
    if not isinstance(value, str):
        return ""
    if not value:
        return ""
    return value if validate_download_url(value) else ""


def filter_prefer_device(device: object, connection_mode: object, wireless_endpoint: str = "") -> str:
    """按当前连接模式过滤冲突的 prefer 设备标识，避免 USB/无线切换时旧配置互相卡死。"""
    raw = "" if device is None else str(device).strip()
    if not raw:
        return ""
    mode = coerce_connection_mode(connection_mode, DEFAULT_CONNECTION_MODE)
    is_tcp = ":" in raw
    if mode == "usb":
        return "" if is_tcp else raw
    if mode == "wireless":
        if wireless_endpoint:
            return ""
        return raw if is_tcp else ""
    return raw


@dataclass
class Config:
    schema_version: int = SCHEMA_VERSION
    device: str = ""                 # 留空自动检测
    connection_mode: str = DEFAULT_CONNECTION_MODE  # auto / usb / wireless
    wireless_host: str = ""          # 无线调试 IP 或主机名（默认留空）
    wireless_port: int = 0           # 无线调试端口（0 表示未配置，有效范围 1~65535）
    profile_id: str = ""             # 留空按设备哈希自动匹配
    hdc_path: str = str(BIN_DIR / "hdc.exe")
    crop_name: str = "黄色向日葵"
    maturity_seconds: int = 60       # 成熟时间（秒）
    check_interval: int = 10         # 收获后的轮询间隔（秒）
    click_interval_ms: int = 850     # 收获篮 / 种子图标连点间隔
    max_cycle_retries: int = 3
    auto_launch: bool = True         # 不在前台时自动拉起鸿蒙星空
    keep_awake_enabled: bool = True  # 等待期间防休眠/防锁屏保活（定时点击安全天空点）
    keep_awake_interval: int = DEFAULT_KEEP_AWAKE_INTERVAL  # 防休眠保活点击间隔（秒）
    # 最近识别/配置的屏幕尺寸（兼容参考值，运行期由截图实时刷新）
    screen_size: tuple[int, int] = DEFAULT_SCREEN
    # 视觉多尺度与换皮三级降级匹配阈值
    vision_color_threshold: float = DEFAULT_VISION_COLOR_THRESHOLD
    vision_gray_threshold: float = DEFAULT_VISION_GRAY_THRESHOLD
    vision_edge_threshold: float = DEFAULT_VISION_EDGE_THRESHOLD
    vision_fallback_margin: float = DEFAULT_VISION_FALLBACK_MARGIN
    vision_scales: tuple[float, ...] = DEFAULT_VISION_SCALES
    # 连续失败自愈状态机参数
    recovery_max_failures: int = DEFAULT_RECOVERY_MAX_FAILURES
    recovery_backoff_seconds: int = DEFAULT_RECOVERY_BACKOFF_SECONDS
    # 重启兜底参数（关闭→重开→超时未入花园再次重启）
    relaunch_timeout_sec: int = DEFAULT_RELAUNCH_TIMEOUT_SEC
    relaunch_max_retries: int = DEFAULT_RELAUNCH_MAX_RETRIES
    # 种子栏里目标作物的图标中心（1320x2848 兼容基线，运行期优先通过设备档案相对锚点映射）
    seed_icon_hint: tuple[int, int] = (248, 2492)
    # 安全背景点：点击上方天空空白处，可关闭弹出面板而不会误触按钮/建筑（各皮肤通用）
    background_point: tuple[int, int] = (1000, 700)
    # 好友采集相关（1320x2848 兼容基线，运行期通过设备档案与模板自适应）
    friend_tour_limit: int = 23
    friends_button: tuple[int, int] = (1200, 2530)
    first_visit_button: tuple[int, int] = (1090, 1260)
    go_home_button: tuple[int, int] = (1170, 2115)
    friend_card_y: int = 2470
    friend_card_step: int = 293
    # 自行标定的地块网格（4 列 x 6 行，前 N 行为已解锁）
    grid_path: str = str(DATA_DIR / "grid.json")
    # 启动自动更新检测开关与自定义更新清单 URL（空串使用默认地址）
    check_updates_on_startup: bool = True
    update_manifest_url: str = ""

    def __post_init__(self) -> None:
        self.normalize()

    def normalize(self) -> None:
        self.schema_version = SCHEMA_VERSION
        self.device = "" if self.device is None else str(self.device).strip()
        self.connection_mode = coerce_connection_mode(self.connection_mode, DEFAULT_CONNECTION_MODE)
        raw_host = "" if self.wireless_host is None else str(self.wireless_host)
        self.wireless_host = raw_host if is_valid_wireless_host(raw_host) else ""
        self.wireless_port = coerce_wireless_port(self.wireless_port, default=0)
        self.profile_id = "" if self.profile_id is None else str(self.profile_id).strip()
        hdc_str = "" if self.hdc_path is None else str(self.hdc_path).strip()
        self.hdc_path = hdc_str or str(BIN_DIR / "hdc.exe")
        self.crop_name = ("" if self.crop_name is None else str(self.crop_name).strip()) or "黄色向日葵"
        self.keep_awake_enabled = _coerce_bool(self.keep_awake_enabled, True)
        self.keep_awake_interval = clamp_keep_awake_interval(self.keep_awake_interval)
        self.auto_launch = _coerce_bool(self.auto_launch, True)
        self.maturity_seconds = _coerce_int(
            self.maturity_seconds,
            DEFAULT_MATURITY_SECONDS,
            MIN_MATURITY_SECONDS,
            MAX_MATURITY_SECONDS,
        )
        self.check_interval = _coerce_int(self.check_interval, 10, 1)
        self.click_interval_ms = _coerce_int(
            self.click_interval_ms,
            DEFAULT_CLICK_INTERVAL_MS,
            MIN_CLICK_INTERVAL_MS,
            MAX_CLICK_INTERVAL_MS,
        )
        self.max_cycle_retries = _coerce_int(self.max_cycle_retries, 3, 1)
        self.friend_tour_limit = _coerce_int(self.friend_tour_limit, 23, 1)
        self.screen_size = _coerce_screen_size(self.screen_size, DEFAULT_SCREEN)
        self.vision_color_threshold = _coerce_float(
            self.vision_color_threshold, DEFAULT_VISION_COLOR_THRESHOLD, 0.30, 0.99
        )
        self.vision_gray_threshold = _coerce_float(
            self.vision_gray_threshold, DEFAULT_VISION_GRAY_THRESHOLD, 0.25, 0.99
        )
        self.vision_edge_threshold = _coerce_float(
            self.vision_edge_threshold, DEFAULT_VISION_EDGE_THRESHOLD, 0.20, 0.99
        )
        self.vision_fallback_margin = _coerce_float(
            self.vision_fallback_margin, DEFAULT_VISION_FALLBACK_MARGIN, 0.0, 0.50
        )
        self.vision_scales = _coerce_scales(self.vision_scales, DEFAULT_VISION_SCALES)
        self.recovery_max_failures = _coerce_int(
            self.recovery_max_failures, DEFAULT_RECOVERY_MAX_FAILURES, 2, 20
        )
        self.recovery_backoff_seconds = _coerce_int(
            self.recovery_backoff_seconds, DEFAULT_RECOVERY_BACKOFF_SECONDS, 3, 600
        )
        self.relaunch_timeout_sec = _coerce_int(
            self.relaunch_timeout_sec,
            DEFAULT_RELAUNCH_TIMEOUT_SEC,
            MIN_RELAUNCH_TIMEOUT_SEC,
            MAX_RELAUNCH_TIMEOUT_SEC,
        )
        self.relaunch_max_retries = _coerce_int(
            self.relaunch_max_retries,
            DEFAULT_RELAUNCH_MAX_RETRIES,
            MIN_RELAUNCH_MAX_RETRIES,
            MAX_RELAUNCH_MAX_RETRIES,
        )
        self.background_point = _coerce_point(self.background_point, (1000, 700))
        self.seed_icon_hint = _coerce_point(self.seed_icon_hint, (248, 2492))
        self.friends_button = _coerce_point(self.friends_button, (1200, 2530))
        self.first_visit_button = _coerce_point(self.first_visit_button, (1090, 1260))
        self.go_home_button = _coerce_point(self.go_home_button, (1170, 2115))
        self.friend_card_y = _coerce_int(self.friend_card_y, 2470, 0)
        self.friend_card_step = _coerce_int(self.friend_card_step, 293, 1)
        grid_str = "" if self.grid_path is None else str(self.grid_path).strip()
        self.grid_path = grid_str or str(DATA_DIR / "grid.json")
        self.check_updates_on_startup = _coerce_bool(self.check_updates_on_startup, True)
        self.update_manifest_url = coerce_update_manifest_url(self.update_manifest_url)

    def wireless_endpoint(self) -> str:
        """返回合法的 `host:port` 无线调试地址，未完整配置或端口非法时返回空串。"""
        port = parse_wireless_port_strict(self.wireless_port)
        if is_valid_wireless_host(self.wireless_host) and port is not None:
            return f"{self.wireless_host}:{port}"
        return ""

    def effective_prefer_device(self) -> str:
        """返回与当前 connection_mode 兼容的 prefer 设备标识（自动过滤跨模式冲突值）。"""
        return filter_prefer_device(self.device, self.connection_mode, self.wireless_endpoint())

    def copy(self) -> "Config":
        """返回当前配置的独立副本，避免跨线程共享修改。"""
        return replace(self, vision_scales=tuple(self.vision_scales))

    def to_dict(self) -> dict[str, object]:
        """返回规范化后的可 JSON 序列化配置字典。"""
        self.normalize()
        payload = self.__dict__.copy()
        for key in (
            "screen_size",
            "vision_scales",
            "seed_icon_hint",
            "background_point",
            "friends_button",
            "first_visit_button",
            "go_home_button",
        ):
            payload[key] = list(getattr(self, key))
        return payload

    def save(self, path: Path | None = None) -> None:
        with _CONFIG_IO_LOCK:
            target_path = Path(path) if path is not None else CONFIG_PATH
            payload = self.to_dict()
            atomic_write_text(
                target_path,
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

    @classmethod
    def update_fields(cls, updates: dict[str, object], path: Path | None = None) -> "Config":
        """在进程内读写锁保护下重读最新磁盘配置，仅合并指定字段并原子写盘（杜绝旧快照覆写 GUI 新配置）。"""
        with _CONFIG_IO_LOCK:
            cfg = cls.load(path)
            for key, value in updates.items():
                if hasattr(cfg, key):
                    setattr(cfg, key, value)
            cfg.normalize()
            cfg.save(path)
            return cfg

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        with _CONFIG_IO_LOCK:
            cfg = cls()
            target_path = Path(path) if path is not None else CONFIG_PATH
            if target_path.exists():
                try:
                    raw = json.loads(target_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        tuple_keys = (
                            "screen_size",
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
                            elif key == "vision_scales":
                                value = _coerce_scales(value, DEFAULT_VISION_SCALES)
                            setattr(cfg, key, value)
                except (OSError, ValueError, TypeError):
                    pass
            cfg.normalize()
            return cfg
