"""鸿蒙星空自动化助手 - PySide6 图形界面。"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtGui import QFont, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from PIL import Image

from xingkong import __version__, crops
from xingkong.config import (
    CONFIG_PATH,
    Config,
    DEFAULT_KEEP_AWAKE_INTERVAL,
    LOGS_DIR,
    MAX_KEEP_AWAKE_INTERVAL,
    MIN_KEEP_AWAKE_INTERVAL,
    SHOTS_DIR,
)
from xingkong.device import HdcCheckResult, HdcDevice, HdcStatus, SleepTimeoutInfo
from xingkong.engine import AutomationEngine


STYLE = """
QMainWindow, QWidget { background: #f4f7f9; color: #1f2933; }
QFrame#card { background: #ffffff; border: 1px solid #e1e8ee; border-radius: 12px; }
QLabel#title { font-size: 22px; font-weight: 700; color: #12364a; }
QLabel#subtitle { color: #5f7483; font-size: 12px; }
QLabel#statusPill { background: #e8f1f5; color: #215a73; border-radius: 10px; padding: 4px 10px; font-weight: 600; }
QPushButton { border-radius: 8px; padding: 8px 16px; font-weight: 600; border: 1px solid #cdd9e1; background: #ffffff; }
QPushButton:hover { background: #eef4f7; }
QPushButton#primary { background: #1f8a70; color: white; border: none; }
QPushButton#primary:hover { background: #187560; }
QPushButton#danger { background: #d9534f; color: white; border: none; }
QPushButton#danger:hover { background: #bf413d; }
QPushButton:disabled { color: #9aa8b2; background: #ecf0f3; }
QSpinBox { padding: 5px; border: 1px solid #cdd9e1; border-radius: 6px; background: white; min-width: 90px; }
QPlainTextEdit { background: #0f1c24; color: #d5e4ec; border-radius: 8px; border: none; padding: 8px; font-family: Consolas, "Microsoft YaHei UI"; font-size: 12px; }
QCheckBox { spacing: 6px; }
"""


class Signals(QObject):
    log = Signal(str)
    status = Signal(str)
    finished = Signal(bool)


class ProbeSignals(QObject):
    hdc_checked = Signal(object)
    sleep_probed = Signal(object, bool, bool)


HDC_CHECK_IDLE_MS = 5000
HDC_CHECK_RUNNING_MS = 20000

HDC_BADGE_STYLES: dict[HdcStatus | None, tuple[str, str]] = {
    None: ("… 检测中", "background:#e8f1f5; color:#215a73; border-radius:9px; padding:3px 10px; font-weight:600;"),
    HdcStatus.CONNECTED: (
        "● 已连接",
        "background:#e6f6ef; color:#157347; border:1px solid #b7e4cf; border-radius:9px; padding:3px 10px; font-weight:700;",
    ),
    HdcStatus.NO_DEVICE: (
        "○ 未检测到设备",
        "background:#f1f3f5; color:#52606d; border:1px solid #d9e2ec; border-radius:9px; padding:3px 10px; font-weight:700;",
    ),
    HdcStatus.OFFLINE_OR_UNAUTHORIZED: (
        "▲ 离线/未授权",
        "background:#fff4e5; color:#b45309; border:1px solid #f7d29c; border-radius:9px; padding:3px 10px; font-weight:700;",
    ),
    HdcStatus.HDC_ERROR: (
        "✕ HDC 异常",
        "background:#fdecec; color:#b42318; border:1px solid #f5c2c0; border-radius:9px; padding:3px 10px; font-weight:700;",
    ),
}


class Worker(threading.Thread):
    def __init__(self, engine: AutomationEngine, signals: Signals, mode: str = "loop"):
        super().__init__(daemon=True)
        self.engine = engine
        self.signals = signals
        self.mode = mode

    def run(self) -> None:
        ok = False
        try:
            if self.mode == "once":
                ok = self.engine.run_once()
            elif self.mode == "collect_friend":
                self.engine.connect()
                ok = self.engine.collect_current_friend() >= 0
            elif self.mode == "tour_friends":
                self.engine.tour_friends()
                ok = True
            else:
                self.engine.run_forever()
                ok = True
        except Exception as exc:
            self.signals.log.emit(f"运行异常：{type(exc).__name__}: {exc}")
        finally:
            self.signals.finished.emit(bool(ok))


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"鸿蒙星空自动化助手 v{__version__}")
        self.resize(960, 780)
        self._has_saved_keep_awake_interval = self._config_has_key("keep_awake_interval")
        self.cfg = Config.load()
        self.engine: AutomationEngine | None = None
        self.worker: Worker | None = None
        self._closing = False
        self._probe_lock = threading.Lock()
        self._hdc_checking = False
        self._sleep_probing = False
        self._user_edited_keep_awake = False
        self._programmatic_keep_awake_update = False
        self._probe_signals = ProbeSignals(self)
        self._probe_signals.hdc_checked.connect(self._on_hdc_checked)
        self._probe_signals.sleep_probed.connect(self._on_sleep_probed)
        self._build_ui()
        self._load_config_into_ui()
        self._load_recent_log()
        self._preview_timer = QTimer(self)
        self._preview_timer.timeout.connect(self._refresh_preview)
        self._preview_timer.start(1200)
        self._refresh_preview()
        self._hdc_timer = QTimer(self)
        self._hdc_timer.timeout.connect(self._on_hdc_timer_tick)
        self._hdc_timer.start(HDC_CHECK_IDLE_MS)
        self._start_initial_probe()

    @staticmethod
    def _config_has_key(key: str) -> bool:
        if not CONFIG_PATH.exists():
            return False
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            return isinstance(raw, dict) and key in raw
        except (OSError, ValueError, TypeError):
            return False

    # ---------- UI ----------
    def _build_ui(self) -> None:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        header = QHBoxLayout()
        titles = QVBoxLayout()
        title = QLabel(f"鸿蒙星空自动化助手 v{__version__}")
        title.setObjectName("title")
        subtitle = QLabel("HDC 直连 · 自动收获 · 自动播种 · 等待成熟循环")
        subtitle.setObjectName("subtitle")
        titles.addWidget(title)
        titles.addWidget(subtitle)
        header.addLayout(titles)
        header.addStretch(1)
        self.status_pill = QLabel("未启动")
        self.status_pill.setObjectName("statusPill")
        header.addWidget(self.status_pill)
        root.addLayout(header)

        # HDC 连接状态栏（后台轻量定时检测，不阻塞界面）
        hdc_card = QFrame()
        hdc_card.setObjectName("card")
        hdc_row = QHBoxLayout(hdc_card)
        hdc_row.setContentsMargins(14, 9, 14, 9)
        hdc_row.setSpacing(10)
        hdc_caption = QLabel("HDC 连接")
        hdc_caption.setStyleSheet("font-weight: 600; color: #215a73;")
        self.lbl_hdc_badge = QLabel()
        self._apply_hdc_badge(None)
        self.lbl_hdc_detail = QLabel("正在后台检测设备连接状态...")
        self.lbl_hdc_detail.setStyleSheet("color: #4a5c68; font-size: 12px;")
        self.lbl_hdc_detail.setWordWrap(False)
        self.btn_check_hdc = QPushButton("检测连接")
        self.btn_check_hdc.setToolTip("立即在后台重新检测 HDC 设备连接状态")
        hdc_row.addWidget(hdc_caption)
        hdc_row.addWidget(self.lbl_hdc_badge)
        hdc_row.addWidget(self.lbl_hdc_detail, 1)
        hdc_row.addWidget(self.btn_check_hdc)
        root.addWidget(hdc_card)

        body = QHBoxLayout()
        body.setSpacing(12)
        root.addLayout(body, 1)

        # 左侧：控制 + 参数
        left = QVBoxLayout()
        left.setSpacing(12)
        body.addLayout(left, 3)

        ctrl_card = QFrame()
        ctrl_card.setObjectName("card")
        ctrl = QHBoxLayout(ctrl_card)
        ctrl.setContentsMargins(14, 12, 14, 12)
        self.btn_start = QPushButton("▶ 开始自动循环")
        self.btn_start.setObjectName("primary")
        self.btn_stop = QPushButton("■ 停止")
        self.btn_stop.setObjectName("danger")
        self.btn_stop.setEnabled(False)
        self.btn_once = QPushButton("执行一轮")
        ctrl.addWidget(self.btn_start)
        ctrl.addWidget(self.btn_stop)
        ctrl.addWidget(self.btn_once)
        ctrl.addStretch(1)
        left.addWidget(ctrl_card)

        form_card = QFrame()
        form_card.setObjectName("card")
        form = QFormLayout(form_card)
        form.setContentsMargins(16, 12, 16, 12)
        form.setSpacing(8)
        self.spin_maturity = QSpinBox()
        self.spin_maturity.setRange(10, 3600)
        self.spin_maturity.setSuffix(" 秒")
        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(2, 300)
        self.spin_interval.setSuffix(" 秒")
        self.spin_click = QSpinBox()
        self.spin_click.setRange(300, 3000)
        self.spin_click.setSingleStep(50)
        self.spin_click.setSuffix(" 毫秒")
        self.spin_unlocked = QSpinBox()
        self.spin_unlocked.setRange(1, 24)
        self.spin_unlocked.setSuffix(" 块")
        self.chk_launch = QCheckBox("不在前台时自动拉起鸿蒙星空")
        self.chk_keep_awake = QCheckBox("开启防休眠/防锁屏保活（等待期定时点击安全天空点）")
        self.spin_keep_awake = QSpinBox()
        self.spin_keep_awake.setRange(MIN_KEEP_AWAKE_INTERVAL, MAX_KEEP_AWAKE_INTERVAL)
        self.spin_keep_awake.setSuffix(" 秒")
        self.spin_keep_awake.setToolTip("等待作物成熟期间，每隔该秒数点击一次安全天空点以防手机自动休眠锁屏")
        self.btn_read_sleep = QPushButton("读取休眠并填充")
        self.btn_read_sleep.setToolTip("只读探测手机系统屏幕休眠时间，并自动计算填充安全保活间隔")
        keep_row = QHBoxLayout()
        keep_row.setContentsMargins(0, 0, 0, 0)
        keep_row.addWidget(self.spin_keep_awake)
        keep_row.addWidget(self.btn_read_sleep)
        keep_row.addStretch(1)
        keep_wrap = QWidget()
        keep_wrap.setLayout(keep_row)
        self.lbl_sleep_info = QLabel("手机休眠时间：正在后台读取...")
        self.lbl_sleep_info.setWordWrap(True)
        self.lbl_sleep_info.setStyleSheet("color: #5f7483; font-size: 11px;")
        self.combo_crop = QComboBox()
        self.combo_crop.setEditable(True)
        self.combo_crop.addItems(crops.preset_names())
        self.combo_crop.setToolTip("可选择预设作物，也可直接输入自定义作物名称；种子图标可在右侧采集")
        self.lbl_seed_status = QLabel()
        self.btn_seed_calibrate = QPushButton("采集种子图标")
        seed_row = QHBoxLayout()
        seed_row.addWidget(self.lbl_seed_status, 1)
        seed_row.addWidget(self.btn_seed_calibrate)
        seed_wrap = QWidget()
        seed_wrap.setLayout(seed_row)
        seed_row.setContentsMargins(0, 0, 0, 0)
        form.addRow("循环作物", self.combo_crop)
        form.addRow("种子图标", seed_wrap)
        form.addRow("作物成熟时间", self.spin_maturity)
        form.addRow("检查间隔", self.spin_interval)
        form.addRow("连点间隔", self.spin_click)
        form.addRow("已解锁地块数", self.spin_unlocked)
        form.addRow("", self.chk_launch)
        form.addRow("", self.chk_keep_awake)
        form.addRow("保活点击间隔", keep_wrap)
        form.addRow("手机休眠探测", self.lbl_sleep_info)
        left.addWidget(form_card)

        friend_card = QFrame()
        friend_card.setObjectName("card")
        friend_layout = QVBoxLayout(friend_card)
        friend_layout.setContentsMargins(14, 10, 14, 12)
        friend_title = QLabel("好友花园采集")
        friend_title.setStyleSheet("font-weight: 600; color: #215a73;")
        friend_row = QHBoxLayout()
        self.btn_collect_friend = QPushButton("采集当前好友")
        self.btn_tour = QPushButton("好友巡游采集")
        self.spin_friend_limit = QSpinBox()
        self.spin_friend_limit.setRange(1, 100)
        self.spin_friend_limit.setSuffix(" 位")
        self.spin_friend_limit.setToolTip("依次巡游的好友数量上限")
        friend_row.addWidget(self.btn_collect_friend)
        friend_row.addWidget(self.btn_tour)
        friend_row.addWidget(self.spin_friend_limit)
        friend_row.addStretch(1)
        friend_tip = QLabel("「采集当前好友」需手机停在好友花园；「好友巡游」会自动进入好友列表并从第一位好友开始依次采集。")
        friend_tip.setWordWrap(True)
        friend_tip.setStyleSheet("color:#5f7483;font-size:11px;")
        friend_layout.addWidget(friend_title)
        friend_layout.addLayout(friend_row)
        friend_layout.addWidget(friend_tip)
        left.addWidget(friend_card)

        log_card = QFrame()
        log_card.setObjectName("card")
        log_layout = QVBoxLayout(log_card)
        log_layout.setContentsMargins(12, 10, 12, 12)
        log_title = QLabel("运行日志")
        log_title.setStyleSheet("font-weight: 600; color: #215a73;")
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        log_layout.addWidget(log_title)
        log_layout.addWidget(self.log_view, 1)
        left.addWidget(log_card, 1)

        # 右侧：实时画面
        right_card = QFrame()
        right_card.setObjectName("card")
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(10, 10, 10, 10)
        cap = QLabel("手机实时画面")
        cap.setStyleSheet("font-weight: 600; color: #215a73;")
        self.preview = QLabel("等待截图...")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumWidth(300)
        self.preview.setStyleSheet("background: #eef3f6; border-radius: 8px; color: #7d919e;")
        right_layout.addWidget(cap)
        right_layout.addWidget(self.preview, 1)
        body.addWidget(right_card, 2)

        self.setCentralWidget(central)
        self.setStyleSheet(STYLE)

        self.btn_start.clicked.connect(lambda: self._start("loop"))
        self.btn_once.clicked.connect(lambda: self._start("once"))
        self.btn_collect_friend.clicked.connect(lambda: self._start("collect_friend"))
        self.btn_tour.clicked.connect(lambda: self._start("tour_friends"))
        self.btn_stop.clicked.connect(self._stop)
        self.btn_check_hdc.clicked.connect(lambda: self._trigger_hdc_check(manual=True))
        self.btn_read_sleep.clicked.connect(lambda: self._trigger_sleep_probe(apply_recommended=True, manual=True))
        self.chk_keep_awake.toggled.connect(self._on_keep_awake_toggled)
        self.spin_keep_awake.valueChanged.connect(self._on_keep_awake_value_changed)
        self.combo_crop.activated.connect(self._on_crop_selected)
        self.combo_crop.currentTextChanged.connect(lambda _t: self._update_seed_status())
        self.btn_seed_calibrate.clicked.connect(self._calibrate_seed_icon)

    def _load_config_into_ui(self) -> None:
        crop = self.cfg.crop_name or "黄色向日葵"
        if self.combo_crop.findText(crop) < 0:
            self.combo_crop.addItem(crop)
        self.combo_crop.setCurrentText(crop)
        self.spin_maturity.setValue(int(self.cfg.maturity_seconds))
        self.spin_interval.setValue(int(self.cfg.check_interval))
        self.spin_click.setValue(int(self.cfg.click_interval_ms))
        self.chk_launch.setChecked(bool(self.cfg.auto_launch))
        self.chk_keep_awake.setChecked(bool(self.cfg.keep_awake_enabled))
        self._set_keep_awake_spin_programmatically(int(self.cfg.keep_awake_interval))
        self.spin_keep_awake.setEnabled(bool(self.cfg.keep_awake_enabled))
        self.spin_unlocked.setValue(self._read_unlocked())
        self.spin_friend_limit.setValue(int(getattr(self.cfg, "friend_tour_limit", 23)))
        self._update_seed_status()

    def _on_keep_awake_toggled(self, checked: bool) -> None:
        self.spin_keep_awake.setEnabled(bool(checked))

    def _on_keep_awake_value_changed(self, _value: int) -> None:
        if not self._programmatic_keep_awake_update:
            self._user_edited_keep_awake = True

    def _set_keep_awake_spin_programmatically(self, value: int) -> None:
        clamped = max(MIN_KEEP_AWAKE_INTERVAL, min(MAX_KEEP_AWAKE_INTERVAL, int(value)))
        self._programmatic_keep_awake_update = True
        try:
            self.spin_keep_awake.setValue(clamped)
        finally:
            self._programmatic_keep_awake_update = False

    # ---------- HDC 连接与休眠时间后台探测 ----------
    def _apply_hdc_badge(self, status: HdcStatus | None) -> None:
        text, style = HDC_BADGE_STYLES.get(status, HDC_BADGE_STYLES[None])
        self.lbl_hdc_badge.setText(text)
        self.lbl_hdc_badge.setStyleSheet(style)

    def _start_initial_probe(self) -> None:
        """启动后异步执行一次 HDC 检测与手机休眠时间探测，不阻塞界面。"""
        with self._probe_lock:
            if self._closing or self._hdc_checking or self._sleep_probing:
                return
            self._hdc_checking = True
            self._sleep_probing = True
        cfg_snap = self.cfg.copy()
        hdc_path = cfg_snap.hdc_path
        device = cfg_snap.device
        apply_recommended = not self._has_saved_keep_awake_interval

        def _job() -> None:
            sleep_info: SleepTimeoutInfo | None = None
            try:
                dev = HdcDevice(hdc_path, device)
                try:
                    conn = dev.check_connection(device, timeout=4.0)
                except Exception as exc:
                    conn = HdcCheckResult(
                        status=HdcStatus.HDC_ERROR,
                        ok=False,
                        message="HDC 执行异常",
                        detail=f"{type(exc).__name__}: {exc}",
                    )
                if not self._closing:
                    try:
                        self._probe_signals.hdc_checked.emit(conn)
                    except RuntimeError:
                        return
                try:
                    if conn.ok and conn.serial:
                        sleep_info = dev.get_sleep_timeout(timeout=5.0, verified_serial=conn.serial)
                    else:
                        sleep_info = SleepTimeoutInfo(
                            ok=False,
                            timeout_seconds=None,
                            never_sleep=False,
                            recommended_interval=DEFAULT_KEEP_AWAKE_INTERVAL,
                            message=f"未读取手机休眠时间（{conn.message}），已使用默认值 {DEFAULT_KEEP_AWAKE_INTERVAL} 秒",
                        )
                except Exception as exc:
                    sleep_info = SleepTimeoutInfo(
                        ok=False,
                        timeout_seconds=None,
                        never_sleep=False,
                        recommended_interval=DEFAULT_KEEP_AWAKE_INTERVAL,
                        message=f"读取手机休眠时间异常（{type(exc).__name__}: {exc}），已回退默认 {DEFAULT_KEEP_AWAKE_INTERVAL} 秒",
                    )
            finally:
                with self._probe_lock:
                    self._hdc_checking = False
                    self._sleep_probing = False
            if sleep_info is not None and not self._closing:
                try:
                    self._probe_signals.sleep_probed.emit(sleep_info, apply_recommended, False)
                except RuntimeError:
                    pass

        threading.Thread(target=_job, daemon=True, name="startup-hdc-probe").start()

    def _on_hdc_timer_tick(self) -> None:
        if self._closing:
            return
        self._trigger_hdc_check(manual=False)

    def _trigger_hdc_check(self, manual: bool = False) -> None:
        with self._probe_lock:
            if self._closing or self._hdc_checking:
                return
            self._hdc_checking = True
        if manual:
            self.btn_check_hdc.setEnabled(False)
            self.btn_check_hdc.setText("检测中...")
        cfg_snap = self.cfg.copy()
        hdc_path = cfg_snap.hdc_path
        device = cfg_snap.device

        def _job() -> None:
            try:
                dev = HdcDevice(hdc_path, device)
                res = dev.check_connection(device, timeout=4.0)
            except Exception as exc:
                res = HdcCheckResult(
                    status=HdcStatus.HDC_ERROR,
                    ok=False,
                    message="HDC 执行异常",
                    detail=f"{type(exc).__name__}: {exc}",
                )
            finally:
                with self._probe_lock:
                    self._hdc_checking = False
            if not self._closing:
                try:
                    self._probe_signals.hdc_checked.emit(res)
                except RuntimeError:
                    pass

        threading.Thread(target=_job, daemon=True, name="hdc-status-check").start()

    def _on_hdc_checked(self, res: HdcCheckResult) -> None:
        if self._closing:
            return
        self._apply_hdc_badge(res.status)
        parts = []
        if res.serial:
            parts.append(f"设备：{res.serial}")
        if res.mode:
            parts.append(f"方式：{res.mode}")
        parts.append(res.message)
        if not res.ok and res.detail and res.detail not in res.message:
            parts.append(f"({res.detail})")
        detail_text = "  |  ".join(parts)
        self.lbl_hdc_detail.setText(detail_text)
        self.lbl_hdc_detail.setToolTip(f"{detail_text}\n详情：{res.detail}" if res.detail else detail_text)
        self.btn_check_hdc.setEnabled(True)
        self.btn_check_hdc.setText("检测连接")

    def _trigger_sleep_probe(self, apply_recommended: bool = True, manual: bool = False) -> None:
        with self._probe_lock:
            if self._closing or self._sleep_probing:
                return
            self._sleep_probing = True
        if manual:
            self.btn_read_sleep.setEnabled(False)
            self.btn_read_sleep.setText("读取中...")
            self.lbl_sleep_info.setText("正在后台读取手机休眠时间...")
            self.lbl_sleep_info.setStyleSheet("color: #215a73; font-size: 11px;")
        cfg_snap = self.cfg.copy()
        hdc_path = cfg_snap.hdc_path
        device = cfg_snap.device

        def _job() -> None:
            try:
                dev = HdcDevice(hdc_path, device)
                info = dev.get_sleep_timeout(device, timeout=5.0)
            except Exception as exc:
                info = SleepTimeoutInfo(
                    ok=False,
                    timeout_seconds=None,
                    never_sleep=False,
                    recommended_interval=DEFAULT_KEEP_AWAKE_INTERVAL,
                    message=f"读取手机休眠时间失败（{type(exc).__name__}: {exc}），已回退默认 {DEFAULT_KEEP_AWAKE_INTERVAL} 秒",
                )
            finally:
                with self._probe_lock:
                    self._sleep_probing = False
            if not self._closing:
                try:
                    self._probe_signals.sleep_probed.emit(info, apply_recommended, manual)
                except RuntimeError:
                    pass

        threading.Thread(target=_job, daemon=True, name="sleep-timeout-probe").start()

    def _on_sleep_probed(
        self,
        info: SleepTimeoutInfo,
        apply_recommended: bool,
        is_manual: bool = False,
    ) -> None:
        if self._closing:
            return
        self.btn_read_sleep.setEnabled(True)
        self.btn_read_sleep.setText("读取休眠并填充")
        should_fill = bool(apply_recommended and info.ok and (is_manual or not self._user_edited_keep_awake))
        if should_fill:
            self._set_keep_awake_spin_programmatically(int(info.recommended_interval))
        if info.ok:
            if info.never_sleep:
                self.lbl_sleep_info.setStyleSheet("color: #157347; font-size: 11px;")
            else:
                self.lbl_sleep_info.setStyleSheet("color: #1f8a70; font-size: 11px;")
            suffix = "（已自动填充）" if should_fill else ""
            self.lbl_sleep_info.setText(f"{info.message}{suffix}")
        else:
            self.lbl_sleep_info.setStyleSheet("color: #b45309; font-size: 11px;")
            self.lbl_sleep_info.setText(info.message)

    def _current_crop_name(self) -> str:
        name = self.combo_crop.currentText().strip()
        return name or "黄色向日葵"

    def _on_crop_selected(self, index: int) -> None:
        name = self.combo_crop.itemText(index).strip()
        if not name:
            return
        seconds = crops.preset_maturity(name)
        if seconds is not None:
            self.spin_maturity.setValue(int(seconds))
        self._update_seed_status()

    def _update_seed_status(self) -> None:
        name = self._current_crop_name()
        if crops.seed_template_exists(name):
            mode = "视觉模板识别成熟" if crops.has_mature_template(name) else "点地块探测成熟"
            self.lbl_seed_status.setText(f"✅ 已配置（{mode}）")
            self.lbl_seed_status.setStyleSheet("color:#1f8a70;")
            self.btn_seed_calibrate.setText("重新采集")
        else:
            self.lbl_seed_status.setText("⚠ 未配置，请先采集种子图标")
            self.lbl_seed_status.setStyleSheet("color:#c26a00;")
            self.btn_seed_calibrate.setText("采集种子图标")

    def _calibrate_seed_icon(self) -> None:
        name = self._current_crop_name()
        try:
            cfg = self._apply_ui_to_config()
            dev = HdcDevice(cfg.hdc_path, cfg.device)
            dev.ensure_hdc()
            dev.connect(cfg.device)
            shot_path = dev.screenshot("calib")
        except Exception as exc:
            QMessageBox.warning(self, "采集种子图标", f"无法获取手机截图：{exc}")
            return
        try:
            img = Image.open(shot_path).convert("RGB")
        except OSError as exc:
            QMessageBox.warning(self, "采集种子图标", f"无法读取截图：{exc}")
            return
        full_w, full_h = img.size
        crop_top = int(full_h * 0.78)
        view = img.crop((0, crop_top, full_w, full_h))
        dialog = QDialog(self)
        dialog.setWindowTitle(f"采集种子图标 - {name}")
        layout = QVBoxLayout(dialog)
        tip = QLabel(
            "请确保手机已打开种子栏（点击空地后底部出现作物栏），\n"
            f"然后在下方截图中点击「{name}」种子图标的中心（不要点数量数字）。"
        )
        tip.setWordWrap(True)
        layout.addWidget(tip)
        scale = min(860 / view.width, 560 / view.height, 1.0)
        shown_w, shown_h = max(1, int(view.width * scale)), max(1, int(view.height * scale))
        shown = view.resize((shown_w, shown_h), Image.Resampling.LANCZOS)
        shown.save(SHOTS_DIR / "calib_preview.png")
        label = QLabel()
        label.setPixmap(QPixmap(str(SHOTS_DIR / "calib_preview.png")))
        label.setFixedSize(shown_w, shown_h)
        label.setCursor(Qt.CursorShape.CrossCursor)
        layout.addWidget(label, 0, Qt.AlignmentFlag.AlignHCenter)
        row = QHBoxLayout()
        cancel = QPushButton("取消")
        cancel.clicked.connect(dialog.reject)
        row.addStretch(1)
        row.addWidget(cancel)
        layout.addLayout(row)

        def on_click(event) -> None:
            x = int(event.position().x() / scale)
            y = int(event.position().y() / scale) + crop_top
            if y < int(full_h * 0.82):
                QMessageBox.information(dialog, "提示", "请点击画面底部种子栏里的作物图标。")
                return
            try:
                path = crops.save_seed_icon(img, name, x, y)
            except OSError as exc:
                QMessageBox.warning(dialog, "采集失败", str(exc))
                return
            self.cfg.crop_name = name
            self.cfg.save()
            self._append_log(f"已保存「{name}」种子图标模板：{path}")
            self._update_seed_status()
            QMessageBox.information(dialog, "完成", f"已保存「{name}」的种子图标模板。")
            dialog.accept()

        label.mousePressEvent = on_click  # type: ignore[method-assign]
        dialog.exec()

    def _read_unlocked(self) -> int:
        try:
            import json

            data = json.loads(Path(self.cfg.grid_path).read_text(encoding="utf-8"))
            return int(data.get("unlocked_count", 20))
        except (OSError, ValueError, TypeError):
            return 20

    def _load_recent_log(self) -> None:
        try:
            lines = (LOGS_DIR / "assistant.log").read_text(encoding="utf-8", errors="replace").splitlines()
            self.log_view.setPlainText("\n".join(lines[-80:]))
            self.log_view.verticalScrollBar().setValue(self.log_view.verticalScrollBar().maximum())
        except OSError:
            pass

    # ---------- 预览 ----------
    def _refresh_preview(self) -> None:
        files = []
        for ext in ("*.jpeg", "*.jpg", "*.png"):
            files += list(SHOTS_DIR.glob(ext))
        if not files:
            return
        latest = max(files, key=lambda p: p.stat().st_mtime)
        pix = QPixmap(str(latest))
        if pix.isNull():
            return
        w = max(200, self.preview.width() - 12)
        h = max(300, self.preview.height() - 12)
        self.preview.setPixmap(
            pix.scaled(w, h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        )

    # ---------- 运行控制 ----------
    def _apply_ui_to_config(self) -> Config:
        cfg = Config.load()
        cfg.maturity_seconds = int(self.spin_maturity.value())
        cfg.check_interval = int(self.spin_interval.value())
        cfg.click_interval_ms = int(self.spin_click.value())
        cfg.auto_launch = bool(self.chk_launch.isChecked())
        cfg.keep_awake_enabled = bool(self.chk_keep_awake.isChecked())
        cfg.keep_awake_interval = int(self.spin_keep_awake.value())
        cfg.friend_tour_limit = int(self.spin_friend_limit.value())
        cfg.crop_name = self._current_crop_name()
        cfg.normalize()
        cfg.save()
        self.cfg = cfg.copy()
        self._user_edited_keep_awake = True
        # 更新/写入校准文件的已解锁地块数
        try:
            path = Path(cfg.grid_path)
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            data["unlocked_count"] = int(self.spin_unlocked.value())
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ValueError):
            pass
        return cfg

    def _append_log(self, text: str) -> None:
        self.log_view.appendPlainText(text)
        self.log_view.verticalScrollBar().setValue(self.log_view.verticalScrollBar().maximum())

    def _set_running(self, running: bool) -> None:
        for btn in (self.btn_start, self.btn_once, self.btn_collect_friend, self.btn_tour):
            btn.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        # 引擎运行期间降低定时 HDC 检测频率，减少与高频 HDC 操作的并发竞争
        if hasattr(self, "_hdc_timer"):
            self._hdc_timer.setInterval(HDC_CHECK_RUNNING_MS if running else HDC_CHECK_IDLE_MS)
            if not running and not self._closing:
                self._trigger_hdc_check(manual=False)

    def _start(self, mode: str = "loop") -> None:
        if self.worker and self.worker.is_alive():
            return
        cfg = self._apply_ui_to_config()
        signals = Signals()
        signals.log.connect(self._append_log)
        signals.status.connect(self._set_status)
        signals.finished.connect(self._on_finished)
        self.engine = AutomationEngine(cfg.copy(), log=signals.log.emit, on_status=signals.status.emit)
        self.engine.unlocked_count = int(self.spin_unlocked.value())
        self.worker = Worker(self.engine, signals, mode=mode)
        self._set_running(True)
        self._set_status("正在连接手机...")
        self._append_log("—— 启动 ——")
        self.worker.start()

    def _stop(self) -> None:
        if self.engine is not None:
            self.engine.stop()
        self._append_log("已请求停止，等待当前动作结束...")
        self._set_status("停止中...")

    def _on_finished(self, _ok: bool) -> None:
        if self._closing:
            return
        self._set_running(False)

    def _set_status(self, text: str) -> None:
        self.status_pill.setText(text)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closing = True
        if self.engine is not None:
            self.engine.stop()
        if hasattr(self, "_hdc_timer"):
            self._hdc_timer.stop()
        self._preview_timer.stop()
        event.accept()


def main() -> int:
    app = QApplication(sys.argv)
    font = QFont("Microsoft YaHei UI", 9)
    app.setFont(font)
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
