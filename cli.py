"""鸿蒙星空自动化命令行入口（严格保持 --help / --check-hdc / --doctor 延迟导入，不强依赖 cv2）。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from xingkong.config import (
    Config,
    MAX_CLICK_INTERVAL_MS,
    MAX_KEEP_AWAKE_INTERVAL,
    MAX_MATURITY_SECONDS,
    MIN_CLICK_INTERVAL_MS,
    MIN_KEEP_AWAKE_INTERVAL,
    MIN_MATURITY_SECONDS,
    VALID_CONNECTION_MODES,
)
from xingkong.device import HdcDevice, HdcStoppedError, format_duration_cn, parse_wireless_endpoint
from xingkong.profiles import DeviceProfile, resolve_profile_arg
from xingkong.templates import TEMPLATE_GROUPS, template_group_counts


def _make_hdc_device(cfg: Config) -> HdcDevice:
    return HdcDevice(
        cfg.hdc_path,
        cfg.effective_prefer_device(),
        connection_mode=cfg.connection_mode,
        wireless_host=cfg.wireless_host,
        wireless_port=cfg.wireless_port,
    )


def _run_check_hdc(cfg: Config) -> int:
    dev = _make_hdc_device(cfg)
    auto_connect = cfg.connection_mode in ("wireless", "auto") and bool(cfg.wireless_endpoint())
    prefer = cfg.effective_prefer_device()
    res = dev.check_connection(
        prefer,
        connection_mode=cfg.connection_mode,
        wireless_host=cfg.wireless_host,
        wireless_port=cfg.wireless_port,
        auto_connect=auto_connect,
    )
    print(f"HDC 状态：{res.message} ({res.status.value})")
    print(f"设备 ID：{res.serial or '无'}")
    print(f"连接方式：{res.mode or '未知'}")
    if res.detail:
        print(f"状态详情：{res.detail}")
    if not res.ok:
        return 1

    sleep_info = dev.get_sleep_timeout(verified_serial=res.serial)
    if sleep_info.ok:
        if sleep_info.never_sleep:
            sleep_text = f"永不休眠/常亮（{sleep_info.raw_value}）"
        else:
            sleep_text = f"{format_duration_cn(int(sleep_info.timeout_seconds or 0))}（{sleep_info.raw_value}）"
        print(f"手机休眠时间：{sleep_text}")
        print(f"推荐保活间隔：{sleep_info.recommended_interval} 秒")
        if sleep_info.source:
            print(f"探测命令：{sleep_info.source}")
    else:
        print(f"手机休眠时间：读取失败（{sleep_info.message}）")
        print(f"推荐保活间隔：{sleep_info.recommended_interval} 秒（回退默认值）")
    return 0


def _run_doctor(cfg: Config, profile_arg: str = "") -> int:
    """运行环境、HDC、分辨率、设备档案、模板池与休眠策略一站式诊断（零 cv2 依赖）。"""
    dev = _make_hdc_device(cfg)
    auto_connect = cfg.connection_mode in ("wireless", "auto") and bool(cfg.wireless_endpoint())
    prefer = cfg.effective_prefer_device()
    res = dev.check_connection(
        prefer,
        connection_mode=cfg.connection_mode,
        wireless_host=cfg.wireless_host,
        wireless_port=cfg.wireless_port,
        auto_connect=auto_connect,
    )
    print("=== 鸿蒙星空自动化诊断 (--doctor) ===")
    print(f"HDC 状态：{res.message} ({res.status.value})")
    print(f"设备 ID：{res.serial or '无'}")
    print(f"连接方式：{res.mode or '未知'}")
    if res.detail:
        print(f"状态详情：{res.detail}")

    effective_serial = res.serial if res.ok and res.serial else (cfg.wireless_endpoint() or cfg.device)
    pid, prof_path, _is_explicit = resolve_profile_arg(profile_arg or cfg.profile_id, serial=effective_serial)
    prof_exists = prof_path.is_file()
    profile = DeviceProfile.load(profile_path=prof_path)
    prof_status = "已存在" if prof_exists else "未落盘（使用「一键校准向导」保存后生效）"
    print(f"设备档案 ID：{pid}（{prof_status}）")
    print(f"设备档案路径：{prof_path}")
    if profile.calibrated_keys:
        print(f"已校准点位：{', '.join(profile.calibrated_keys)}")

    counts = template_group_counts(groups=TEMPLATE_GROUPS)
    summary_parts = [f"{grp}={counts.get(grp, 0)}" for grp in TEMPLATE_GROUPS]
    print("模板池统计：" + ", ".join(summary_parts))

    if not res.ok:
        print(f"实时屏幕分辨率：未连接设备（档案/默认值：{profile.screen_width}×{profile.screen_height}）")
        return 1

    size_info = dev.get_screen_size(
        verified_serial=res.serial,
        fallback=(profile.screen_width, profile.screen_height),
    )
    if size_info.ok:
        print(f"实时屏幕分辨率：{size_info.width}×{size_info.height}（来源：{size_info.source}）")
    else:
        print(
            f"实时屏幕分辨率：探测失败，回退 {size_info.width}×{size_info.height}（{size_info.message}）"
        )

    sleep_info = dev.get_sleep_timeout(verified_serial=res.serial)
    if sleep_info.ok:
        if sleep_info.never_sleep:
            sleep_text = f"永不休眠/常亮（{sleep_info.raw_value}）"
        else:
            sleep_text = f"{format_duration_cn(int(sleep_info.timeout_seconds or 0))}（{sleep_info.raw_value}）"
        print(f"手机休眠时间：{sleep_text}")
        print(f"推荐保活间隔：{sleep_info.recommended_interval} 秒")
    else:
        print(f"手机休眠时间：读取失败（{sleep_info.message}）")
        print(f"推荐保活间隔：{sleep_info.recommended_interval} 秒（回退默认值）")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="鸿蒙星空自动种植与收获助手")
    ap.add_argument("--once", action="store_true", help="只执行一轮：收获成熟并重新播种")
    ap.add_argument("--loop", action="store_true", help="持续运行：收获→播种→等待成熟，循环")
    ap.add_argument("--collect-friend", action="store_true", help="采集当前所在好友花园的全部成熟花")
    ap.add_argument("--tour-friends", type=int, default=None, metavar="N", help="依次巡游最多 N 位好友并自动采集")
    ap.add_argument(
        "--check-hdc",
        action="store_true",
        help="检测 HDC 连接状态并读取手机休眠时间与推荐保活间隔（正常返回 0，异常返回非 0）",
    )
    ap.add_argument(
        "--doctor",
        action="store_true",
        help="输出 HDC 状态、实时物理分辨率、设备档案状态、模板池统计与休眠推荐间隔（正常返回 0，异常返回 1）",
    )
    ap.add_argument("--profile", default="", help="指定设备档案 ID（12 位哈希）或档案 JSON 文件路径")
    ap.add_argument("--device", default="", help="HDC 设备序列号（留空自动选择）")
    ap.add_argument(
        "--connection-mode",
        choices=list(VALID_CONNECTION_MODES),
        default="",
        help="HDC 连接方式：auto（优先 USB，无 USB 时使用无线）/ usb（仅 USB）/ wireless（无线调试 TCP/IP）",
    )
    ap.add_argument(
        "--wireless",
        default="",
        metavar="HOST:PORT",
        help="无线调试目标地址（格式 HOST:PORT，如 192.168.x.x:5555）；指定后自动启用无线调试连接",
    )
    ap.add_argument("--crop", default="", help="要循环种植的作物名称，例如 黄色向日葵 / 彩色向日葵 / 白色初心蕊")
    ap.add_argument("--list-crops", action="store_true", help="列出内置作物及成熟时间")
    ap.add_argument(
        "--maturity",
        type=int,
        default=None,
        help=f"作物成熟时间（秒，范围 {MIN_MATURITY_SECONDS}~{MAX_MATURITY_SECONDS}）",
    )
    ap.add_argument("--interval", type=int, default=None, help="轮询间隔（秒）")
    ap.add_argument(
        "--click-ms",
        type=int,
        default=None,
        help=f"连点间隔（毫秒，范围 {MIN_CLICK_INTERVAL_MS}~{MAX_CLICK_INTERVAL_MS}）",
    )
    ap.add_argument("--unlocked", type=int, default=None, help="已解锁地块数量")
    ap.add_argument("--keep-awake", action="store_true", help="开启防休眠/防锁屏保活（等待期间定时点击安全天空点）")
    ap.add_argument("--no-keep-awake", action="store_true", help="关闭防休眠/防锁屏保活")
    ap.add_argument(
        "--keep-awake-interval",
        type=int,
        default=None,
        metavar="SEC",
        help=f"自定义防休眠保活点击间隔（秒，范围 {MIN_KEEP_AWAKE_INTERVAL}~{MAX_KEEP_AWAKE_INTERVAL}）",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.keep_awake and args.no_keep_awake:
        ap.error("--keep-awake 与 --no-keep-awake 不能同时指定")
    if args.keep_awake_interval is not None and not (
        MIN_KEEP_AWAKE_INTERVAL <= args.keep_awake_interval <= MAX_KEEP_AWAKE_INTERVAL
    ):
        ap.error(
            f"--keep-awake-interval 必须在 {MIN_KEEP_AWAKE_INTERVAL}~{MAX_KEEP_AWAKE_INTERVAL} 秒之间"
        )
    if args.maturity is not None and not (
        MIN_MATURITY_SECONDS <= args.maturity <= MAX_MATURITY_SECONDS
    ):
        ap.error(
            f"--maturity 必须在 {MIN_MATURITY_SECONDS}~{MAX_MATURITY_SECONDS} 秒之间"
        )
    if args.click_ms is not None and not (
        MIN_CLICK_INTERVAL_MS <= args.click_ms <= MAX_CLICK_INTERVAL_MS
    ):
        ap.error(
            f"--click-ms 必须在 {MIN_CLICK_INTERVAL_MS}~{MAX_CLICK_INTERVAL_MS} 毫秒之间"
        )
    wireless_host = ""
    wireless_port = 0
    if args.wireless:
        if args.connection_mode == "usb":
            ap.error("--wireless 与 --connection-mode usb 不能同时指定")
        try:
            wireless_host, wireless_port = parse_wireless_endpoint(args.wireless)
        except ValueError as exc:
            ap.error(f"--wireless 参数无效：{exc}")

    from xingkong import crops

    if args.list_crops:
        for name, seconds in crops.PRESET_CROPS:
            mark = "有种子图标" if crops.seed_template_exists(name) else "需采集种子图标"
            print(f"{name}\t{seconds} 秒\t{mark}")
        return 0

    cfg = Config.load()
    if args.device:
        cfg.device = args.device
    if args.wireless:
        cfg.wireless_host = wireless_host
        cfg.wireless_port = wireless_port
        cfg.connection_mode = args.connection_mode or "wireless"
    elif args.connection_mode:
        cfg.connection_mode = args.connection_mode
    cfg.normalize()
    profile_path: Path | None = None
    if args.profile:
        pid, resolved_path, is_explicit = resolve_profile_arg(args.profile, serial=cfg.device)
        if is_explicit:
            profile_path = resolved_path
        else:
            cfg.profile_id = pid
    if args.doctor:
        return _run_doctor(cfg, profile_arg=args.profile)
    if args.check_hdc:
        return _run_check_hdc(cfg)

    if args.crop:
        cfg.crop_name = args.crop.strip()
        seconds = crops.preset_maturity(cfg.crop_name)
        if seconds is not None and args.maturity is None:
            cfg.maturity_seconds = seconds
    if args.maturity is not None:
        cfg.maturity_seconds = args.maturity
    if args.interval is not None:
        cfg.check_interval = args.interval
    if args.click_ms is not None:
        cfg.click_interval_ms = args.click_ms
    if args.keep_awake:
        cfg.keep_awake_enabled = True
    elif args.no_keep_awake:
        cfg.keep_awake_enabled = False
    if args.keep_awake_interval is not None:
        cfg.keep_awake_interval = args.keep_awake_interval
    cfg.normalize()

    # 延迟导入自动化引擎（依赖 cv2），避免 --help / --list-crops / --check-hdc / --doctor 强依赖 OpenCV
    from xingkong.engine import AutomationEngine

    engine = AutomationEngine(
        cfg,
        log=print,
        on_status=lambda s: print(f"[状态] {s}"),
        profile_path=profile_path,
    )
    if args.unlocked is not None:
        engine.unlocked_count = args.unlocked

    try:
        if args.collect_friend:
            engine.stop_event.clear()
            engine.connect()
            engine.collect_current_friend()
            return 0
        if args.tour_friends is not None:
            engine.tour_friends(args.tour_friends)
            return 0
        if args.once:
            ok = engine.run_once()
            return 0 if ok else 1
        engine.run_forever()
    except (KeyboardInterrupt, HdcStoppedError):
        engine.stop()
        print("收到停止指令，已立即中止")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
