#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gpu_stab — GPU 单场景长稳入口（稳定场景名 + 可选平台 case_id）。

Examples:
  sudo python3 gpu_stab.py --scenario h2d --duration 180 --check-interval 60
  sudo python3 gpu_stab.py --scenario all_reduce --case-id SERVER_SYS_STAB_009
  sudo python3 gpu_stab.py --list
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Allow `python3 gpu_stab.py` from this directory
sys.path.insert(0, str(Path(__file__).resolve().parent))

from runner import GpuStabRunner, list_scenarios  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "gpu_stab: 单场景长稳（带宽波动/掉卡/AER/降频）。"
            "用 --scenario 选场景；平台编号用 --case-id（或 TEST_CASE_ID）。"
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--scenario",
        "--case",
        dest="scenario",
        default="",
        metavar="NAME",
        help="稳定场景名：h2d / all_reduce / alltoall / p2p / gpu_burn / all_gather / nvbandwidth",
    )
    p.add_argument(
        "--case-id",
        default="",
        help="平台用例 ID（可选；也读环境变量 TEST_CASE_ID）。编号可变，勿写进 --scenario",
    )
    p.add_argument("--list", action="store_true", help="列出可用场景并退出")
    p.add_argument("--duration", default="", help="覆盖场景默认时长，如 180 / 30m / 24h")
    p.add_argument("--check-interval", default="", help="覆盖巡检间隔，如 60 / 1h")
    p.add_argument("--buffer", type=int, default=0, help="nvbandwidth 缓冲 MiB（0=用 cases.json）")
    p.add_argument(
        "--cmd",
        default="",
        help="覆盖 cases.json 命令模板（调试用；仍支持 {nvbandwidth}/{gpus} 等占位）",
    )
    p.add_argument(
        "--fluctuation-pct",
        type=float,
        default=None,
        help="带宽波动上限 %%（默认 5）",
    )
    p.add_argument("--dmesg-pattern", default="", help="覆盖 dmesg 关键字")
    p.add_argument("--log-dir", default="./logs", help="日志根目录")
    p.add_argument("--no-switch-temp", action="store_true", help="关闭 Switch 温度和频率采集")
    p.add_argument(
        "--continue-on-fail",
        action="store_true",
        help="单轮失败后继续（默认遇失败停止）",
    )
    # Accepted for lt_stress / multi_stress passthrough compatibility; ignored here.
    p.add_argument("--crosslink", default="", help=argparse.SUPPRESS)
    p.add_argument("--no-fabric", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--config", default="", help=argparse.SUPPRESS)
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.list or not str(args.scenario or "").strip():
        print("available scenarios:")
        for c in list_scenarios():
            print(" ", c)
        if args.list:
            return 0
        if not str(args.scenario or "").strip():
            parser.error("需要 --scenario h2d|all_reduce|…（或 --list）")
    runner = GpuStabRunner(args)
    return runner.run()


if __name__ == "__main__":
    raise SystemExit(main())
