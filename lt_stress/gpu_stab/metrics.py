#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Parse workload metrics for gpu_stab fluctuation checks."""
from __future__ import annotations

import re
from typing import List, Optional, Tuple


_SUM_RE = re.compile(
    r"^SUM\s+\S+\s+([0-9]+(?:\.[0-9]+)?)\s*$",
    re.MULTILINE,
)
_AVG_BUSBW_RE = re.compile(
    r"#\s*Avg bus bandwidth\s*:\s*([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
_NCCL_OOB_RE = re.compile(
    r"#\s*Out of bounds values\s*:\s*(\d+)\s*OK",
    re.IGNORECASE,
)


def parse_nvb_sum(text: str) -> Optional[float]:
    """Prefer plain-text ``SUM <testcase> <value>`` line from nvbandwidth."""
    vals = [float(m.group(1)) for m in _SUM_RE.finditer(text or "")]
    if vals:
        return vals[-1]
    # Fallback: average of bandwidth matrix cells
    nums: List[float] = []
    for line in (text or "").splitlines():
        if re.match(r"^\s*\d+\s+[0-9.]", line):
            for tok in line.split()[1:]:
                try:
                    nums.append(float(tok))
                except ValueError:
                    break
    if nums:
        return sum(nums) / len(nums)
    return None


def parse_nccl_busbw(text: str) -> Tuple[Optional[float], Optional[str]]:
    """Return (avg_busbw_or_best, error). Prefer Avg bus bandwidth footer."""
    oob = _NCCL_OOB_RE.search(text or "")
    if oob and int(oob.group(1)) > 0:
        return None, "nccl out-of-bounds=%s" % oob.group(1)
    m = _AVG_BUSBW_RE.search(text or "")
    if m:
        return float(m.group(1)), None
    # 无汇总行时只读取表头标识的 busbw 列，不能把耗时或 algbw 当带宽。
    columns = []
    best = None
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("#") and "size" in s.split() and "busbw" in s.split():
            columns = [i for i, name in enumerate(s.lstrip("#").split()) if name == "busbw"]
            continue
        if not s or not s[0].isdigit():
            continue
        parts = s.split()
        if not columns or len(parts) <= columns[-1]:
            continue
        for index in columns:
            try:
                v = float(parts[index])
            except ValueError:
                continue
            if 0 < v < float("inf"):
                best = v if best is None else max(best, v)
    if best is not None:
        return best, None
    return None, "nccl busbw not parsed"


def parse_p2p_bw(text: str) -> Optional[float]:
    """Average of Unidirectional P2P bandwidth matrix (GB/s), ignoring diagonal."""
    lines = (text or "").splitlines()
    start = -1
    for i, line in enumerate(lines):
        if "Unidirectional P2P=" in line and "Bandwidth" in line:
            start = i
            break
    if start < 0:
        # Some builds print "P2P=Enabled Bandwidth"
        for i, line in enumerate(lines):
            if "Bandwidth Matrix" in line and "P2P" in line:
                start = i
                break
    if start < 0:
        return None
    vals: List[float] = []
    for line in lines[start + 1 : start + 40]:
        parts = line.split()
        if len(parts) < 2 or not parts[0].isdigit():
            if vals:
                break
            continue
        row_i = int(parts[0])
        cells = parts[1:]
        for j, tok in enumerate(cells):
            try:
                v = float(tok)
            except ValueError:
                continue
            if j == row_i:
                continue
            if v > 0:
                vals.append(v)
    if not vals:
        return None
    return sum(vals) / len(vals)


def fluctuation_pct(samples: List[float]) -> Optional[float]:
    """(max-min)/mean * 100. None if fewer than 2 samples."""
    clean = [float(x) for x in samples if x is not None and float(x) > 0]
    if len(clean) < 2:
        return None
    mean = sum(clean) / len(clean)
    if mean <= 0:
        return None
    return (max(clean) - min(clean)) / mean * 100.0


def extract_metric(metric: str, text: str) -> Tuple[Optional[float], Optional[str]]:
    kind = (metric or "none").strip().lower()
    if kind in ("", "none", "burn", "gpu_burn"):
        return None, None
    if kind in ("nvb_sum", "nvbandwidth", "h2d"):
        v = parse_nvb_sum(text)
        return v, None if v is not None else "nvb SUM not parsed"
    if kind in ("nccl_busbw", "busbw"):
        return parse_nccl_busbw(text)
    if kind in ("p2p_bw", "p2p"):
        v = parse_p2p_bw(text)
        return v, None if v is not None else "p2p bandwidth not parsed"
    return None, "unknown metric %s" % metric
