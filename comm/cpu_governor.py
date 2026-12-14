# -*- coding: utf-8 -*-
"""Best-effort CPU frequency governor → performance for bandwidth tests.

Same idea as net_perf ``boost_cpus`` / ``restore_cpus``. Never raises; missing
sysfs or permission simply skips. Always pair ``boost()`` with ``restore()``.
"""
from __future__ import annotations

import glob
import os
from typing import List, Optional, Tuple

SaveItem = Tuple[str, str]  # path, previous value


def _read(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return (fh.read() or "").strip() or None
    except OSError:
        return None


def _write(path: str, value: str) -> bool:
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(value)
        return True
    except OSError:
        return False


def boost(log=None) -> List[SaveItem]:
    """Set scaling_governor / energy_performance_preference to performance."""
    saved: List[SaveItem] = []
    patterns = (
        "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_governor",
        "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/energy_performance_preference",
    )
    for pattern in patterns:
        for path in sorted(glob.glob(pattern)):
            if not os.path.isfile(path):
                continue
            old = _read(path)
            if not old:
                continue
            if old == "performance":
                continue
            if not _write(path, "performance"):
                continue
            saved.append((path, old))
    if saved and log is not None:
        try:
            log("CPU 频率策略改为 performance（%d 项），测完恢复" % len(saved))
        except Exception:
            pass
    return saved


def restore(saved: Optional[List[SaveItem]], log=None) -> None:
    if not saved:
        return
    for path, old in saved:
        _write(path, old)
    if log is not None:
        try:
            log("CPU 频率策略已恢复")
        except Exception:
            pass
