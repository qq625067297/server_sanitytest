#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from .utils import (
    contains_any,
    dmesg_find_after_marker,
    nvidia_smi_gpus,
    run,
    split_patterns,
    write_json,
)


@dataclass
class HealthResult:
    ok: bool = True
    gpu_baseline: int = 0
    gpu_current: int = 0
    gpu_drop: bool = False
    dmesg_hit: str = ""
    notes: List[str] = field(default_factory=list)


def check_round_health(
    *,
    baseline_count: int,
    dmesg_marker: str,
    dmesg_pattern: str,
    logger: logging.Logger,
    out_dir: Path,
    stop_on_drop: bool = True,
) -> HealthResult:
    """After each round: verify GPU count + scan dmesg for keywords after marker."""
    out_dir.mkdir(parents=True, exist_ok=True)
    result = HealthResult(gpu_baseline=int(baseline_count))

    gpus = nvidia_smi_gpus(logger)
    result.gpu_current = len(gpus)

    if baseline_count > 0 and result.gpu_current < baseline_count:
        result.gpu_drop = True
        result.notes.append(
            f"GPU count drop: baseline={baseline_count} current={result.gpu_current}"
        )
        logger.error("%s", result.notes[-1])
    elif baseline_count <= 0:
        logger.info("跳过 GPU 掉卡检查（baseline=0）")
    else:
        logger.info("GPU count OK: baseline=%s current=%s", baseline_count, result.gpu_current)

    patterns = split_patterns(dmesg_pattern)
    hit = ""
    if patterns:
        hit = dmesg_find_after_marker(dmesg_marker, patterns)
        if hit:
            result.dmesg_hit = hit
            result.notes.append(f"dmesg hit: {hit}")
            logger.error("dmesg keyword hit: %s", hit)
        else:
            logger.info("dmesg keyword check OK (no match)")

    # Dump snapshots
    write_json(out_dir / "gpu_list.json", gpus)
    try:
        cp = run(["dmesg"], capture_output=True, text=True, check=False, timeout=30)
        dmesg_text = cp.stdout or ""
    except Exception as e:
        logger.warning("dmesg dump failed: %s", e)
        dmesg_text = ""
    (out_dir / "dmesg_tail.txt").write_text(
        "\n".join(dmesg_text.splitlines()[-500:]) + "\n",
        encoding="utf-8",
        errors="replace",
    )

    if stop_on_drop and result.gpu_drop:
        result.ok = False
    # dmesg alone does not fail the round (aligned with mixed_stress: record only)
    # but if both drop + dmesg, definitely fail
    if result.gpu_drop and result.dmesg_hit:
        result.ok = False
    elif result.gpu_drop:
        result.ok = False

    write_json(
        out_dir / "health.json",
        {
            "ok": result.ok,
            "gpu_baseline": result.gpu_baseline,
            "gpu_current": result.gpu_current,
            "gpu_drop": result.gpu_drop,
            "dmesg_hit": result.dmesg_hit,
            "notes": result.notes,
        },
    )
    return result
