"""鸿蒙星空自动化助手 - PySide6 图形界面（含分辨率自适应、设备档案、一键校准向导与采图补模板）。"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QPoint, QRect, QObject, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPixmap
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
    DEFAULT_SCREEN,
    LOGS_DIR,
    MAX_KEEP_AWAKE_INTERVAL,
    MIN_KEEP_AWAKE_INTERVAL,
    SHOTS_DIR,
    TEMPLATES_DIR,
)
from xingkong.device import HdcCheckResult, HdcDevice, HdcStatus, ScreenSizeInfo, SleepTimeoutInfo
from xingkong.engine import AutomationEngine
from xingkong.metrics import ScreenMetrics
from xingkong.profiles import DeviceProfile, PROFILES_DIR, device_profile_id
from xingkong.templates import (
    CAPTURABLE_TEMPLATE_GROUPS,
    TEMPLATE_GROUP_LABELS,
    save_custom_template,
)


STYLE = """
QMainWindow, QWidget { background: #f4f7f9; color: #1f2933; }
QFrame#card { background: #ffffff; border: 1px solid #e1e8ee; border-radius: 12px; }
QLabel#title { font-size: 22px; font-weight: 700; color: #12364a; }
QLabel#subtitle { color: #5f7483; font-size: 12px; }
QLabel#statusPill { background: #e8f1f5; color: #215a73; border-radius: 10px; padding: 4px 10px; font-weight: 600; }
QLabel#metaChip { background: #edf4f8; color: #1f4d63; border: 1px solid #d4e3ec; border-radius: 8px; padding: 3px 9px; font-size: 12px; font-weight: 600; }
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


CALIBRATION_STEPS: list[tuple[str, str, str, str]] = [
    (
        "background_point",
        "安全天空点",
        "top-right",
        "请点击画面上方空白天空处（避开顶部状态栏与右上角元服务胶囊按钮）。",
    ),
    (
        "friends_button",
        "好友按钮",
        "bottom-right",
        "请停留在自家花园，点击右下角「好友」按钮中心。",
    ),
    (
        "first_visit_button",
        "首位拜访按钮",
        "top-right",
        "请打开好友列表，点击第一位好友右侧的「拜访/去看看」按钮中心。",
    ),
    (
        "go_home_button",
        "回家按钮",
        "bottom-right",
        "请进入任意好友花园，点击右侧「回家」按钮中心。",
    ),
    (
        "friend_card_point",
        "好友卡片位置",
        "bottom-left",
        "在好友花园中，点击底部好友卡片栏内任意卡片的中心位置。",
    ),
    (
        "seed_icon_hint",
        "种子图标参考位置",
        "bottom-left",
        "打开底部种子栏后，点击默认作物种子图标中心。",
    ),
]


def _pil_to_qpixmap(pil_img: Image.Image) -> QPixmap:
    rgb = pil_img.convert("RGB")
    data = rgb.tobytes("raw", "RGB")
    qimg = QImage(data, rgb.width, rgb.height, rgb.width * 3, QImage.Format.Format_RGB888)
    return QPixmap.fromImage(qimg.copy())


class _CaptureSignals(QObject):
    captured = Signal(object, str)
    failed = Signal(str)


def _capture_pil_from_device(cfg: Config) -> tuple[Image.Image, str]:
    dev = HdcDevice(cfg.hdc_path, cfg.device)
    dev.ensure_hdc()
    serial = dev.connect(cfg.device)
    shot_path = dev.screenshot("wizard")
    with Image.open(shot_path) as im:
        return im.convert("RGB"), serial


def _unpack_capture_result(raw) -> tuple[Image.Image, str]:
    if isinstance(raw, tuple) and len(raw) == 2:
        return raw[0].convert("RGB"), str(raw[1] or "")
    return raw.convert("RGB"), ""


class CalibrationWizardDialog(QDialog):
    """一键校准向导：异步截屏引导依次标定关键锚点并保存至当前设备脱敏档案。"""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        cfg: Config | None = None,
        profile: DeviceProfile | None = None,
        profiles_dir: Path | None = None,
        capture_fn: Callable[[], object] | None = None,
        initial_image: Image.Image | None = None,
    ) -> None:
        super().__init__(parent)
        self.cfg = (cfg or Config()).copy()
        self.profile = profile or DeviceProfile.load(
            self.cfg.device,
            profiles_dir=profiles_dir,
            is_profile_id=False,
        )
        self.profiles_dir = profiles_dir if profiles_dir is not None else PROFILES_DIR
        self._capture_fn = capture_fn or (lambda: _capture_pil_from_device(self.cfg))
        self.step_index: int = 0
        self.picked_points: dict[str, tuple[int, int]] = {}
        self.current_image: Image.Image | None = initial_image.convert("RGB") if initial_image is not None else None
        self._scale: float = 1.0
        self._base_pixmap: QPixmap | None = None
        self.saved_profile_path: Path | None = None
        self._closing: bool = False
        self._capturing: bool = False
        self._cap_lock = threading.Lock()
        self._cap_signals = _CaptureSignals(self)
        self._cap_signals.captured.connect(self._on_capture_done)
        self._cap_signals.failed.connect(self._on_capture_failed)

        self.setWindowTitle(f"一键校准向导 - 设备档案 {self.profile.profile_id}")
        self.resize(760, 740)
        self._build_ui()
        if self.current_image is not None:
            self._set_image(self.current_image)
        self._refresh_step_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        self.lbl_step_title = QLabel()
        self.lbl_step_title.setStyleSheet("font-size: 15px; font-weight: 700; color: #12364a;")
        self.lbl_step_desc = QLabel()
        self.lbl_step_desc.setWordWrap(True)
        self.lbl_step_desc.setStyleSheet("color: #4a5c68; font-size: 12px;")
        self.lbl_point_info = QLabel("尚未点击落点")
        self.lbl_point_info.setStyleSheet("color: #1f8a70; font-size: 12px; font-weight: 600;")

        layout.addWidget(self.lbl_step_title)
        layout.addWidget(self.lbl_step_desc)
        layout.addWidget(self.lbl_point_info)

        self.canvas = QLabel("请点击下方「重新截屏」获取当前手机画面")
        self.canvas.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.canvas.setMinimumSize(320, 440)
        self.canvas.setStyleSheet("background: #e9eff3; border: 1px solid #cdd9e1; border-radius: 8px; color: #5f7483;")
        self.canvas.setCursor(Qt.CursorShape.CrossCursor)
        self.canvas.mousePressEvent = self._on_canvas_click  # type: ignore[method-assign]
        layout.addWidget(self.canvas, 1, Qt.AlignmentFlag.AlignHCenter)

        btn_row = QHBoxLayout()
        self.btn_recapture = QPushButton("重新截屏")
        self.btn_prev = QPushButton("上一步")
        self.btn_skip = QPushButton("跳过")
        self.btn_next = QPushButton("下一步")
        self.btn_next.setObjectName("primary")
        self.btn_cancel = QPushButton("取消")
        btn_row.addWidget(self.btn_recapture)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_prev)
        btn_row.addWidget(self.btn_skip)
        btn_row.addWidget(self.btn_next)
        btn_row.addWidget(self.btn_cancel)
        layout.addLayout(btn_row)

        self.btn_recapture.clicked.connect(self.recapture)
        self.btn_prev.clicked.connect(self.go_prev)
        self.btn_skip.clicked.connect(self.skip_step)
        self.btn_next.clicked.connect(self.go_next_or_save)
        self.btn_cancel.clicked.connect(self.reject)

    def _current_spec(self) -> tuple[str, str, str, str]:
        return CALIBRATION_STEPS[self.step_index]

    def _current_metrics(self) -> ScreenMetrics:
        if self.current_image is not None:
            return ScreenMetrics(*self.current_image.size)
        return self.profile.metrics()

    def _set_image(self, pil_img: Image.Image) -> None:
        self.current_image = pil_img.convert("RGB")
        w, h = self.current_image.size
        self.profile.update_screen_size(w, h)
        self._scale = min(680.0 / max(1, w), 520.0 / max(1, h), 1.0)
        sw = max(1, int(round(w * self._scale)))
        sh = max(1, int(round(h * self._scale)))
        resized = self.current_image.resize((sw, sh), Image.Resampling.LANCZOS)
        self._base_pixmap = _pil_to_qpixmap(resized)
        self.canvas.setFixedSize(sw, sh)
        self._redraw_canvas()

    def recapture(self) -> bool:
        """在后台线程异步获取手机截图，严禁阻塞 Qt 主线程。"""
        with self._cap_lock:
            if self._closing or self._capturing:
                return False
            self._capturing = True
        self.btn_recapture.setEnabled(False)
        self.btn_recapture.setText("截屏中...")

        def _job() -> None:
            try:
                raw = self._capture_fn()
                img, serial = _unpack_capture_result(raw)
            except Exception as exc:
                err = str(exc)
                with self._cap_lock:
                    self._capturing = False
                if not self._closing:
                    try:
                        self._cap_signals.failed.emit(err)
                    except RuntimeError:
                        pass
                return
            with self._cap_lock:
                self._capturing = False
            if not self._closing:
                try:
                    self._cap_signals.captured.emit(img, serial)
                except RuntimeError:
                    pass

        threading.Thread(target=_job, daemon=True, name="wizard-recapture").start()
        return True

    def _on_capture_done(self, img: Image.Image, serial: str) -> None:
        if self._closing:
            return
        self.btn_recapture.setEnabled(True)
        self.btn_recapture.setText("重新截屏")
        # 若连接到了真实设备且未显式固定 profile_id，则即时对齐该设备的脱敏档案 ID（防止误写 default.json）
        if serial and not self.cfg.profile_id:
            real_pid = device_profile_id(serial)
            if real_pid != self.profile.profile_id:
                self.profile = DeviceProfile.load(
                    real_pid,
                    profiles_dir=self.profiles_dir,
                    is_profile_id=True,
                )
                self.setWindowTitle(f"一键校准向导 - 设备档案 {self.profile.profile_id}")
        self._set_image(img)
        self._refresh_step_ui()

    def _on_capture_failed(self, err_msg: str) -> None:
        if self._closing:
            return
        self.btn_recapture.setEnabled(True)
        self.btn_recapture.setText("重新截屏")
        QMessageBox.warning(self, "一键校准向导", f"获取手机截图失败：{err_msg}")

    def reject(self) -> None:
        self._closing = True
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closing = True
        super().closeEvent(event)

    def _redraw_canvas(self) -> None:
        if self._base_pixmap is None:
            return
        pix = QPixmap(self._base_pixmap)
        painter = QPainter(pix)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        key, label, _corner, _desc = self._current_spec()
        metrics = self._current_metrics()

        # 标出胶囊避让区提示框（仅在标定天空安全点时高亮）
        if key == "background_point":
            cx0, cy0, cx1, cy1 = metrics.capsule_rect
            painter.setPen(QPen(QColor("#d9534f"), 2, Qt.PenStyle.DashLine))
            painter.drawRect(
                int(round(cx0 * self._scale)),
                int(round(cy0 * self._scale)),
                int(round((cx1 - cx0) * self._scale)),
                int(round((cy1 - cy0) * self._scale)),
            )

        # 绘制已有默认/历史落点（浅蓝虚线圆）
        existing = self.profile.resolve_point(key, metrics)
        ex, ey = int(round(existing[0] * self._scale)), int(round(existing[1] * self._scale))
        painter.setPen(QPen(QColor("#3b82f6"), 2, Qt.PenStyle.DashLine))
        painter.drawEllipse(QPoint(ex, ey), 10, 10)

        # 绘制本次新点击落点（绿色十字靶心）
        if key in self.picked_points:
            px, py = self.picked_points[key]
            dx, dy = int(round(px * self._scale)), int(round(py * self._scale))
            painter.setPen(QPen(QColor("#16a34a"), 2))
            painter.drawEllipse(QPoint(dx, dy), 12, 12)
            painter.drawLine(dx - 16, dy, dx + 16, dy)
            painter.drawLine(dx, dy - 16, dx, dy + 16)
            painter.drawText(min(pix.width() - 120, dx + 14), max(16, dy - 8), f"{label} ({px},{py})")

        painter.end()
        self.canvas.setPixmap(pix)

    def _refresh_step_ui(self) -> None:
        key, label, corner, desc = self._current_spec()
        total = len(CALIBRATION_STEPS)
        metrics = self._current_metrics()
        self.lbl_step_title.setText(
            f"步骤 {self.step_index + 1}/{total}：{label}（基准角：{corner}，分辨率：{metrics.width}×{metrics.height}）"
        )
        self.lbl_step_desc.setText(desc)
        if key in self.picked_points:
            px, py = self.picked_points[key]
            self.lbl_point_info.setText(f"已选新落点：({px}, {py})（点击画面可重新微调）")
            self.lbl_point_info.setStyleSheet("color: #157347; font-size: 12px; font-weight: 600;")
        else:
            existing = self.profile.resolve_point(key, metrics)
            self.lbl_point_info.setText(f"当前档案/默认参考点：{existing}（点击画面更新，或点「跳过」保留）")
            self.lbl_point_info.setStyleSheet("color: #5f7483; font-size: 12px;")
        self.btn_prev.setEnabled(self.step_index > 0)
        self.btn_next.setText("完成并保存" if self.step_index == total - 1 else "下一步")
        self._redraw_canvas()

    def set_step_point(self, x: int, y: int) -> tuple[int, int]:
        """编程或点击设置当前步骤的像素坐标（安全天空点自动做避让校验）。"""
        key, _label, _corner, _desc = self._current_spec()
        metrics = self._current_metrics()
        if key == "background_point":
            px, py = metrics.clamp_safe_point(x, y)
        else:
            px, py = metrics.clamp_point(x, y)
        self.picked_points[key] = (px, py)
        self._refresh_step_ui()
        return (px, py)

    def _on_canvas_click(self, event) -> None:
        if self.current_image is None:
            return
        raw_x = int(round(event.position().x() / max(1e-6, self._scale)))
        raw_y = int(round(event.position().y() / max(1e-6, self._scale)))
        key, _label, _corner, _desc = self._current_spec()
        metrics = self._current_metrics()
        if key == "background_point" and metrics.is_in_avoidance_zone(raw_x, raw_y):
            safe_pt = self.set_step_point(raw_x, raw_y)
            self.lbl_point_info.setText(
                f"所选点 ({raw_x}, {raw_y}) 位于状态栏/胶囊避让区，已自动纠偏至安全点 {safe_pt}"
            )
            self.lbl_point_info.setStyleSheet("color: #b45309; font-size: 12px; font-weight: 600;")
            return
        self.set_step_point(raw_x, raw_y)

    def go_prev(self) -> None:
        if self.step_index > 0:
            self.step_index -= 1
            self._refresh_step_ui()

    def skip_step(self) -> None:
        if self.step_index + 1 < len(CALIBRATION_STEPS):
            self.step_index += 1
            self._refresh_step_ui()
        else:
            self.save_and_accept()

    def go_next_or_save(self) -> None:
        if self.step_index + 1 < len(CALIBRATION_STEPS):
            self.step_index += 1
            self._refresh_step_ui()
        else:
            self.save_and_accept()

    def save_and_accept(self) -> Path | None:
        metrics = self._current_metrics()
        self.profile.update_screen_size(metrics.width, metrics.height)
        for key, _label, corner, _desc in CALIBRATION_STEPS:
            if key in self.picked_points:
                px, py = self.picked_points[key]
                self.profile.set_point_from_px(key, px, py, metrics, corner=corner, mark_calibrated=True)
        try:
            path = self.profile.save(profiles_dir=self.profiles_dir)
        except OSError as exc:
            QMessageBox.warning(self, "保存设备档案失败", f"无法写入设备档案文件：{exc}")
            return None
        self.saved_profile_path = path
        self._closing = True
        self.accept()
        return path


class TemplateCaptureDialog(QDialog):
    """采图补模板对话框：异步截屏框选固定 UI 区域，归一化保存为带后缀的新模板文件。"""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        cfg: Config | None = None,
        templates_dir: Path | None = None,
        capture_fn: Callable[[], object] | None = None,
        initial_image: Image.Image | None = None,
    ) -> None:
        super().__init__(parent)
        self.cfg = (cfg or Config()).copy()
        self.templates_dir = Path(templates_dir) if templates_dir is not None else TEMPLATES_DIR
        self._capture_fn = capture_fn or (lambda: _capture_pil_from_device(self.cfg))
        self.current_image: Image.Image | None = initial_image.convert("RGB") if initial_image is not None else None
        self._scale: float = 1.0
        self._base_pixmap: QPixmap | None = None
        self._drag_start: QPoint | None = None
        self._drag_end: QPoint | None = None
        self.selection_px: tuple[int, int, int, int] | None = None
        self.saved_path: Path | None = None
        self._closing: bool = False
        self._capturing: bool = False
        self._cap_lock = threading.Lock()
        self._cap_signals = _CaptureSignals(self)
        self._cap_signals.captured.connect(self._on_capture_done)
        self._cap_signals.failed.connect(self._on_capture_failed)

        self.setWindowTitle("采图补模板（换皮 / 异分辨率模板扩充）")
        self.resize(860, 720)
        self._build_ui()
        if self.current_image is not None:
            self._set_image(self.current_image)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.addWidget(QLabel("目标模板类型："))
        self.combo_group = QComboBox()
        for grp in CAPTURABLE_TEMPLATE_GROUPS:
            self.combo_group.addItem(TEMPLATE_GROUP_LABELS.get(grp, grp), grp)
        self.btn_capture = QPushButton("一键截屏")
        top.addWidget(self.combo_group, 1)
        top.addWidget(self.btn_capture)
        root.addLayout(top)

        tip = QLabel("在左侧截图中按住鼠标左键拖拽框选目标按钮/标记，确认右侧裁剪预览无误后点击「保存模板」。")
        tip.setWordWrap(True)
        tip.setStyleSheet("color: #4a5c68; font-size: 12px;")
        root.addWidget(tip)

        mid = QHBoxLayout()
        self.canvas = QLabel("请点击「一键截屏」获取手机画面")
        self.canvas.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.canvas.setMinimumSize(320, 440)
        self.canvas.setStyleSheet("background: #e9eff3; border: 1px solid #cdd9e1; border-radius: 8px; color: #5f7483;")
        self.canvas.setCursor(Qt.CursorShape.CrossCursor)
        self.canvas.mousePressEvent = self._on_press  # type: ignore[method-assign]
        self.canvas.mouseMoveEvent = self._on_move  # type: ignore[method-assign]
        self.canvas.mouseReleaseEvent = self._on_release  # type: ignore[method-assign]
        mid.addWidget(self.canvas, 3, Qt.AlignmentFlag.AlignCenter)

        side = QVBoxLayout()
        side.addWidget(QLabel("框选裁剪预览"))
        self.lbl_crop_preview = QLabel("尚未框选")
        self.lbl_crop_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_crop_preview.setFixedSize(210, 210)
        self.lbl_crop_preview.setStyleSheet(
            "background: #ffffff; border: 1px dashed #9fb3c8; border-radius: 8px; color: #7d919e;"
        )
        self.lbl_bbox_info = QLabel("区域：未选择")
        self.lbl_bbox_info.setWordWrap(True)
        self.lbl_bbox_info.setStyleSheet("color: #4a5c68; font-size: 12px;")
        side.addWidget(self.lbl_crop_preview)
        side.addWidget(self.lbl_bbox_info)
        side.addStretch(1)
        mid.addLayout(side, 1)
        root.addLayout(mid, 1)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self.btn_save = QPushButton("保存模板")
        self.btn_save.setObjectName("primary")
        self.btn_save.setEnabled(False)
        self.btn_cancel = QPushButton("取消")
        bottom.addWidget(self.btn_save)
        bottom.addWidget(self.btn_cancel)
        root.addLayout(bottom)

        self.btn_capture.clicked.connect(self.capture)
        self.btn_save.clicked.connect(self._on_save_clicked)
        self.btn_cancel.clicked.connect(self.reject)

    def selected_group(self) -> str:
        data = self.combo_group.currentData()
        return str(data) if data else CAPTURABLE_TEMPLATE_GROUPS[0]

    def _set_image(self, pil_img: Image.Image) -> None:
        self.current_image = pil_img.convert("RGB")
        w, h = self.current_image.size
        self._scale = min(560.0 / max(1, w), 500.0 / max(1, h), 1.0)
        sw = max(1, int(round(w * self._scale)))
        sh = max(1, int(round(h * self._scale)))
        resized = self.current_image.resize((sw, sh), Image.Resampling.LANCZOS)
        self._base_pixmap = _pil_to_qpixmap(resized)
        self.canvas.setFixedSize(sw, sh)
        self.selection_px = None
        self._drag_start = None
        self._drag_end = None
        self.btn_save.setEnabled(False)
        self.lbl_crop_preview.setPixmap(QPixmap())
        self.lbl_crop_preview.setText("尚未框选")
        self.lbl_bbox_info.setText(f"画面分辨率：{w}×{h}，请拖拽框选")
        self._redraw_canvas()

    def capture(self) -> bool:
        """在后台线程异步截屏，严禁阻塞 Qt 主线程。"""
        with self._cap_lock:
            if self._closing or self._capturing:
                return False
            self._capturing = True
        self.btn_capture.setEnabled(False)
        self.btn_capture.setText("截屏中...")

        def _job() -> None:
            try:
                raw = self._capture_fn()
                img, serial = _unpack_capture_result(raw)
            except Exception as exc:
                err = str(exc)
                with self._cap_lock:
                    self._capturing = False
                if not self._closing:
                    try:
                        self._cap_signals.failed.emit(err)
                    except RuntimeError:
                        pass
                return
            with self._cap_lock:
                self._capturing = False
            if not self._closing:
                try:
                    self._cap_signals.captured.emit(img, serial)
                except RuntimeError:
                    pass

        threading.Thread(target=_job, daemon=True, name="template-capture").start()
        return True

    def _on_capture_done(self, img: Image.Image, _serial: str) -> None:
        if self._closing:
            return
        self.btn_capture.setEnabled(True)
        self.btn_capture.setText("一键截屏")
        self._set_image(img)

    def _on_capture_failed(self, err_msg: str) -> None:
        if self._closing:
            return
        self.btn_capture.setEnabled(True)
        self.btn_capture.setText("一键截屏")
        QMessageBox.warning(self, "采图补模板", f"获取手机截图失败：{err_msg}")

    def reject(self) -> None:
        self._closing = True
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closing = True
        super().closeEvent(event)

    def _redraw_canvas(self) -> None:
        if self._base_pixmap is None:
            return
        pix = QPixmap(self._base_pixmap)
        painter = QPainter(pix)
        if self._drag_start is not None and self._drag_end is not None:
            rect = QRect(self._drag_start, self._drag_end).normalized()
            painter.setPen(QPen(QColor("#1f8a70"), 2))
            painter.drawRect(rect)
        elif self.selection_px is not None:
            x0, y0, x1, y1 = self.selection_px
            rect = QRect(
                int(round(x0 * self._scale)),
                int(round(y0 * self._scale)),
                int(round((x1 - x0) * self._scale)),
                int(round((y1 - y0) * self._scale)),
            )
            painter.setPen(QPen(QColor("#1f8a70"), 2))
            painter.drawRect(rect)
        painter.end()
        self.canvas.setPixmap(pix)

    def set_selection_px(self, x0: int, y0: int, x1: int, y1: int) -> tuple[int, int, int, int] | None:
        if self.current_image is None:
            return None
        w, h = self.current_image.size
        if x0 > x1:
            x0, x1 = x1, x0
        if y0 > y1:
            y0, y1 = y1, y0
        x0 = max(0, min(w - 1, int(x0)))
        y0 = max(0, min(h - 1, int(y0)))
        x1 = max(x0 + 1, min(w, int(x1)))
        y1 = max(y0 + 1, min(h, int(y1)))
        if (x1 - x0) < 8 or (y1 - y0) < 8:
            self.selection_px = None
            self.btn_save.setEnabled(False)
            self.lbl_bbox_info.setText("选区过小（需至少 8×8 像素），请重新框选")
            self._redraw_canvas()
            return None
        self.selection_px = (x0, y0, x1, y1)
        crop = self.current_image.crop(self.selection_px)
        pix = _pil_to_qpixmap(crop).scaled(
            196, 196, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        self.lbl_crop_preview.setPixmap(pix)
        self.lbl_bbox_info.setText(f"区域：({x0}, {y0}) - ({x1}, {y1})\n尺寸：{x1 - x0}×{y1 - y0} px")
        self.btn_save.setEnabled(True)
        self._redraw_canvas()
        return self.selection_px

    def _on_press(self, event) -> None:
        if self.current_image is None:
            return
        pt = QPoint(int(round(event.position().x())), int(round(event.position().y())))
        self._drag_start = pt
        self._drag_end = pt
        self._redraw_canvas()

    def _on_move(self, event) -> None:
        if self._drag_start is None or self.current_image is None:
            return
        self._drag_end = QPoint(int(round(event.position().x())), int(round(event.position().y())))
        self._redraw_canvas()

    def _on_release(self, event) -> None:
        if self._drag_start is None or self.current_image is None:
            return
        self._drag_end = QPoint(int(round(event.position().x())), int(round(event.position().y())))
        rect = QRect(self._drag_start, self._drag_end).normalized()
        self._drag_start = None
        self._drag_end = None
        inv = 1.0 / max(1e-6, self._scale)
        self.set_selection_px(
            int(round(rect.left() * inv)),
            int(round(rect.top() * inv)),
            int(round(rect.right() * inv)),
            int(round(rect.bottom() * inv)),
        )

    def save_current_selection(self) -> Path:
        if self.current_image is None or self.selection_px is None:
            raise ValueError("尚未截屏或框选有效区域")
        group = self.selected_group()
        saved = save_custom_template(
            group,
            self.current_image,
            bbox=self.selection_px,
            templates_dir=self.templates_dir,
            source_w=self.current_image.size[0],
        )
        self.saved_path = saved
        return saved

    def _on_save_clicked(self) -> None:
        try:
            saved = self.save_current_selection()
        except Exception as exc:
            QMessageBox.warning(self, "保存模板失败", str(exc))
            return
        QMessageBox.information(self, "保存成功", f"已保存新模板：\n{saved.name}")
        self.accept()


class Signals(QObject):
    log = Signal(str)
    status = Signal(str)
    finished = Signal(bool)


class ProbeSignals(QObject):
    hdc_checked = Signal(object)
    sleep_probed = Signal(object, bool, bool)
    screen_probed = Signal(object, str)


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
        self.resize(1000, 820)
        self._has_saved_keep_awake_interval = self._config_has_key("keep_awake_interval")
        self.cfg = Config.load()
        self.current_profile_id: str = self.cfg.profile_id or device_profile_id(self.cfg.device)
        self.current_screen_size: tuple[int, int] = self.cfg.screen_size
        self._resolution_probed: bool = False
        self._session_start_ts: float = time.time()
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
        self._probe_signals.screen_probed.connect(self._on_screen_probed)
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
        subtitle = QLabel("HDC 直连 · 分辨率自适应 · 多尺度换皮降级 · 自动收获与播种循环")
        subtitle.setObjectName("subtitle")
        titles.addWidget(title)
        titles.addWidget(subtitle)
        header.addLayout(titles)
        header.addStretch(1)
        self.lbl_profile_chip = QLabel(f"设备档案：{self.current_profile_id}")
        self.lbl_profile_chip.setObjectName("metaChip")
        self.lbl_profile_chip.setToolTip("按设备序列号 SHA-256 前 12 位生成的脱敏档案 ID（不落明文序列号）")
        self.lbl_resolution_chip = QLabel(
            f"分辨率：{self.current_screen_size[0]}×{self.current_screen_size[1]}"
        )
        self.lbl_resolution_chip.setObjectName("metaChip")
        self.lbl_resolution_chip.setToolTip("当前实时检测到的手机屏幕分辨率")
        self.status_pill = QLabel("未启动")
        self.status_pill.setObjectName("statusPill")
        header.addWidget(self.lbl_profile_chip)
        header.addWidget(self.lbl_resolution_chip)
        header.addWidget(self.status_pill)
        root.addLayout(header)

        # HDC 连接与自适应校准工具栏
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
        self.btn_check_hdc.setToolTip("立即在后台重新检测 HDC 设备连接状态与分辨率")
        self.btn_calibration_wizard = QPushButton("一键校准向导")
        self.btn_calibration_wizard.setToolTip("通过实时截屏引导标定关键按钮并保存为相对比例锚点档案")
        self.btn_capture_template = QPushButton("采图补模板")
        self.btn_capture_template.setToolTip("一键截屏框选 UI 按钮，扩充多皮肤/异机型模板池")
        hdc_row.addWidget(hdc_caption)
        hdc_row.addWidget(self.lbl_hdc_badge)
        hdc_row.addWidget(self.lbl_hdc_detail, 1)
        hdc_row.addWidget(self.btn_calibration_wizard)
        hdc_row.addWidget(self.btn_capture_template)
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
        self.btn_calibration_wizard.clicked.connect(self._open_calibration_wizard)
        self.btn_capture_template.clicked.connect(self._open_template_capture)
        self.chk_keep_awake.toggled.connect(self._on_keep_awake_toggled)
        self.spin_keep_awake.valueChanged.connect(self._on_keep_awake_value_changed)
        self.combo_crop.activated.connect(self._on_crop_selected)
        self.combo_crop.currentTextChanged.connect(lambda _t: self._update_seed_status())
        self.btn_seed_calibrate.clicked.connect(self._calibrate_seed_icon)

    def _update_profile_and_resolution_chips(
        self,
        profile_id: str | None = None,
        screen_size: tuple[int, int] | None = None,
        source: str = "",
    ) -> None:
        if profile_id is not None:
            self.current_profile_id = profile_id
            self.lbl_profile_chip.setText(f"设备档案：{profile_id}")
        if screen_size is not None:
            w, h = int(screen_size[0]), int(screen_size[1])
            self.current_screen_size = (w, h)
            self.lbl_resolution_chip.setText(f"分辨率：{w}×{h}")
            if source:
                self.lbl_resolution_chip.setToolTip(f"当前实时分辨率：{w}×{h}（来源：{source}）")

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
        self._update_profile_and_resolution_chips(
            profile_id=self.cfg.profile_id or device_profile_id(self.cfg.device),
            screen_size=self.cfg.screen_size,
        )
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

    # ---------- HDC 连接、屏幕分辨率与休眠时间后台探测 ----------
    def _apply_hdc_badge(self, status: HdcStatus | None) -> None:
        text, style = HDC_BADGE_STYLES.get(status, HDC_BADGE_STYLES[None])
        self.lbl_hdc_badge.setText(text)
        self.lbl_hdc_badge.setStyleSheet(style)

    def _start_initial_probe(self) -> None:
        """启动后异步执行一次 HDC 检测、屏幕分辨率与手机休眠时间探测，不阻塞界面。"""
        with self._probe_lock:
            if self._closing or self._hdc_checking or self._sleep_probing:
                return
            self._hdc_checking = True
            self._sleep_probing = True
        cfg_snap = self.cfg.copy()
        hdc_path = cfg_snap.hdc_path
        device = cfg_snap.device
        fallback_size = cfg_snap.screen_size
        apply_recommended = not self._has_saved_keep_awake_interval

        def _job() -> None:
            sleep_info: SleepTimeoutInfo | None = None
            screen_info: ScreenSizeInfo | None = None
            probed_pid = cfg_snap.profile_id or device_profile_id(device)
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
                if conn.ok and conn.serial:
                    probed_pid = cfg_snap.profile_id or device_profile_id(conn.serial)
                if not self._closing:
                    try:
                        self._probe_signals.hdc_checked.emit(conn)
                    except RuntimeError:
                        return
                try:
                    if conn.ok and conn.serial:
                        screen_info = dev.get_screen_size(
                            timeout=5.0,
                            verified_serial=conn.serial,
                            fallback=fallback_size,
                        )
                    else:
                        screen_info = ScreenSizeInfo(
                            ok=False,
                            width=fallback_size[0],
                            height=fallback_size[1],
                            source="fallback",
                            message=f"未连接设备，使用默认值 {fallback_size[0]}×{fallback_size[1]}",
                        )
                except Exception as exc:
                    screen_info = ScreenSizeInfo(
                        ok=False,
                        width=fallback_size[0],
                        height=fallback_size[1],
                        source="fallback",
                        message=f"分辨率探测异常：{type(exc).__name__}: {exc}",
                    )
                if screen_info is not None and not self._closing:
                    try:
                        self._probe_signals.screen_probed.emit(screen_info, probed_pid)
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
        fallback_size = cfg_snap.screen_size

        def _job() -> None:
            screen_info: ScreenSizeInfo | None = None
            probed_pid = cfg_snap.profile_id or device_profile_id(device)
            try:
                dev = HdcDevice(hdc_path, device)
                res = dev.check_connection(device, timeout=4.0)
                if res.ok and res.serial:
                    probed_pid = cfg_snap.profile_id or device_profile_id(res.serial)
                    if manual:
                        screen_info = dev.get_screen_size(
                            timeout=5.0,
                            verified_serial=res.serial,
                            fallback=fallback_size,
                        )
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
                    if screen_info is not None:
                        self._probe_signals.screen_probed.emit(screen_info, probed_pid)
                except RuntimeError:
                    pass

        threading.Thread(target=_job, daemon=True, name="hdc-status-check").start()

    def _on_hdc_checked(self, res: HdcCheckResult) -> None:
        if self._closing:
            return
        self._apply_hdc_badge(res.status)
        if res.ok and res.serial:
            pid = self.cfg.profile_id or device_profile_id(res.serial)
            self._update_profile_and_resolution_chips(profile_id=pid)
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

    def _on_screen_probed(self, info: ScreenSizeInfo, profile_id: str) -> None:
        if self._closing:
            return
        if info.ok:
            self._resolution_probed = True
        self.cfg.screen_size = (int(info.width), int(info.height))
        self._update_profile_and_resolution_chips(
            profile_id=profile_id,
            screen_size=(info.width, info.height),
            source=info.source or "fallback",
        )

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

    # ---------- 一键校准向导与采图补模板 ----------
    def _open_calibration_wizard(self) -> None:
        cfg_snap = self.cfg.copy()
        profile = DeviceProfile.load(self.current_profile_id, is_profile_id=True)
        profile.update_screen_size(*self.current_screen_size)
        dlg = CalibrationWizardDialog(self, cfg=cfg_snap, profile=profile)
        # 异步触发首次截屏，避免阻塞 Qt 主线程事件循环
        QTimer.singleShot(0, dlg.recapture)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._resolution_probed = True
            self._update_profile_and_resolution_chips(
                profile_id=dlg.profile.profile_id,
                screen_size=(dlg.profile.screen_width, dlg.profile.screen_height),
                source="校准向导",
            )
            self.cfg.screen_size = (dlg.profile.screen_width, dlg.profile.screen_height)
            if self.engine is not None:
                self.engine.profile = dlg.profile
                self.engine.metrics = dlg.profile.metrics()
            self._append_log(
                f"一键校准向导已保存设备档案 {dlg.profile.profile_id}（{dlg.profile.screen_width}×{dlg.profile.screen_height}，"
                f"已校准：{', '.join(dlg.profile.calibrated_keys) or '默认'}）"
            )

    def _open_template_capture(self) -> None:
        cfg_snap = self.cfg.copy()
        dlg = TemplateCaptureDialog(self, cfg=cfg_snap)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.saved_path is not None:
            if self.engine is not None:
                self.engine.vision.reload_templates()
            self._append_log(f"采图补模板已保存：{dlg.saved_path.name}（模板池已刷新）")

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
        self._update_profile_and_resolution_chips(screen_size=(full_w, full_h), source="截屏")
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
        label = QLabel()
        label.setPixmap(_pil_to_qpixmap(shown))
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
        # 仅在尚未完成实时分辨率探活，或当前运行会话产出的新截图时才更新顶部 Chip，防止旧 shots 覆盖实时分辨率
        try:
            latest_mtime = latest.stat().st_mtime
        except OSError:
            latest_mtime = 0.0
        is_live_session_shot = (
            latest_mtime >= self._session_start_ts
            and self.worker is not None
            and self.worker.is_alive()
        )
        if pix.width() >= 100 and pix.height() >= 100 and (not self._resolution_probed or is_live_session_shot):
            self._update_profile_and_resolution_chips(screen_size=(pix.width(), pix.height()))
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
        cfg.screen_size = self.current_screen_size or DEFAULT_SCREEN
        cfg.normalize()
        cfg.save()
        self.cfg = cfg.copy()
        self._user_edited_keep_awake = True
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
        for btn in (
            self.btn_start,
            self.btn_once,
            self.btn_collect_friend,
            self.btn_tour,
            self.btn_calibration_wizard,
            self.btn_capture_template,
            self.btn_seed_calibrate,
        ):
            btn.setEnabled(not running)
        self.btn_stop.setEnabled(running)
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
