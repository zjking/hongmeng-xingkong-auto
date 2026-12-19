"""鸿蒙星空自动化命令行入口。"""
from __future__ import annotations

import argparse
import sys

from xingkong.config import Config
from xingkong.engine import AutomationEngine


def main() -> int:
    ap = argparse.ArgumentParser(description="鸿蒙星空自动种植与收获助手")
    ap.add_argument("--once", action="store_true", help="只执行一轮：收获成熟并重新播种")
    ap.add_argument("--loop", action="store_true", help="持续运行：收获→播种→等待成熟，循环")
    ap.add_argument("--collect-friend", action="store_true", help="采集当前所在好友花园的全部成熟花")
    ap.add_argument("--tour-friends", type=int, default=None, metavar="N", help="依次巡游最多 N 位好友并自动采集")
    ap.add_argument("--device", default="", help="HDC 设备序列号（留空自动选择）")
    ap.add_argument("--maturity", type=int, default=None, help="作物成熟时间（秒）")
    ap.add_argument("--interval", type=int, default=None, help="轮询间隔（秒）")
    ap.add_argument("--click-ms", type=int, default=None, help="连点间隔（毫秒）")
    ap.add_argument("--unlocked", type=int, default=None, help="已解锁地块数量")
    args = ap.parse_args()

    cfg = Config.load()
    if args.device:
        cfg.device = args.device
    if args.maturity is not None:
        cfg.maturity_seconds = args.maturity
    if args.interval is not None:
        cfg.check_interval = args.interval
    if args.click_ms is not None:
        cfg.click_interval_ms = args.click_ms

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
