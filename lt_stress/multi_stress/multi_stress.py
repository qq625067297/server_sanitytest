#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""multi_stress — configurable GPU stress rotation / parallel runner.

Examples:
  sudo python3 multi_stress.py --config ./multi_stress_config.json
  sudo python3 multi_stress.py --mode serial --duration 72h --item-duration 30m
  sudo python3 multi_stress.py --mode parallel --duration 24h \\
      --p2p-cmd /path/p2pBandwidthLatencyTest \\
      --all-reduce-cmd '/path/all_reduce_perf -b 8 -e 4G -f 2 -g 8' \\
      --alltoall-cmd '/path/alltoall_perf -b 8 -e 4G -f 2 -g 8' \\
      --burn-cmd '/path/gpu_burn 1800'
  sudo python3 multi_stress.py --config ./multi_stress_config.json --no-fabric
  sudo python3 multi_stress.py --crosslink auto \\
      --config ./multi_stress_config.json
  sudo python3 multi_stress.py --crosslink /path/crosslink.json \\
      --config ./multi_stress_config.json
  sudo python3 multi_stress.py --crosslink '0 20 0 1 4 0' \\
      --config ./multi_stress_config.json --mode serial
"""
from __future__ import annotations

import sys
from pathlib import Path

# Allow `python3 multi_stress.py` from this directory
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.config import resolve_config
from core.runner import MultiStressRunner


def main(argv=None) -> int:
    try:
        cfg = resolve_config(argv)
    except Exception as e:
        print(f"[ERROR] config: {e}", file=sys.stderr)
        return 2
    runner = MultiStressRunner(cfg)
    return runner.run()


if __name__ == "__main__":
    raise SystemExit(main())
