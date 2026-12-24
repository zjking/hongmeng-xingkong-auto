"""鸿蒙星空自动化命令行入口。"""
from __future__ import annotations

import argparse
import sys

from xingkong.config import (
    Config,
    MAX_KEEP_AWAKE_INTERVAL,
    MIN_KEEP_AWAKE_INTERVAL,
)
from xingkong.device import HdcDevice, format_duration_cn


def _run_check_hdc(cfg: Config) -> int:
    dev = HdcDevice(cfg.hdc_path, cfg.device)
    res = dev.check_connection(cfg.device)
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
    ap.add_argument("--device", default="", help="HDC 设备序列号（留空自动选择）")
    ap.add_argument("--crop", default="", help="要循环种植的作物名称，例如 黄色向日葵 / 彩色向日葵 / 白色初心蕊")
    ap.add_argument("--list-crops", action="store_true", help="列出内置作物及成熟时间")
    ap.add_argument("--maturity", type=int, default=None, help="作物成熟时间（秒）")
    ap.add_argument("--interval", type=int, default=None, help="轮询间隔（秒）")
    ap.add_argument("--click-ms", type=int, default=None, help="连点间隔（毫秒）")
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

    from xingkong import crops

    if args.list_crops:
        for name, seconds in crops.PRESET_CROPS:
            mark = "有种子图标" if crops.seed_template_exists(name) else "需采集种子图标"
            print(f"{name}\t{seconds} 秒\t{mark}")
        return 0

    cfg = Config.load()
    if args.device:
        cfg.device = args.device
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

    # 延迟导入自动化引擎（依赖 cv2），避免 --help / --list-crops / --check-hdc 强依赖 OpenCV
    from xingkong.engine import AutomationEngine

    engine = AutomationEngine(cfg, log=print, on_status=lambda s: print(f"[状态] {s}"))
    if args.unlocked is not None:
        engine.unlocked_count = args.unlocked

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
    try:
        engine.run_forever()
    except KeyboardInterrupt:
        engine.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
