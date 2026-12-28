# -*- coding: utf-8 -*-
"""Lane Margin 输出解析与判定（串口 ``lm`` 回显 / 带内 ``rxm`` 表）。

从 ``comm/lane_margin_test.py`` 抽出，便于单测与复用；``lane_margin_test`` 以
``from ... import *`` 再导出这些名字，既有调用点保持不变。

注意：``lane_margin_test.py`` 会被 scp 到 DUT 单文件运行，故调用方采用双模式导入
（``comm.lane_margin_parse`` 失败时退回同目录顶层模块），并在上传清单里带上本文件。
"""
from __future__ import annotations

import argparse
import re
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "DEFAULT_TIMING_THRESHOLD",
    "DEFAULT_VOLTAGE_THRESHOLD",
    "judge_lane",
    "margin_sides_ok",
    "parse_lm_output",
    "serial_help_has_lm",
    "parse_pair",
    "parse_rxm_output",
    "parse_rxm_rows",
    "parse_rxm_summary_kv",
    "recs_for_port",
    "lane_result_error",
    "negotiated_width_lanes",
]

# 判定：0 轴上下 (below=|neg|, above=pos) 任一侧 < 阈值 → fail。
# 默认按实测 lane 眼图量级选取（固件头 timing_threshold:0.30 更像 opening=两侧之和）。
DEFAULT_TIMING_THRESHOLD = 0.10
DEFAULT_VOLTAGE_THRESHOLD = 30.0

LANE_RE = re.compile(
    r"lane\s+(\d+)\s*:\s*timing\s*\[([^\]]+)\]\s*--(pass|fail)\s*,\s*"
    r"voltage\s*\[([^\]]+)\]\s*--(pass|fail)",
    re.I,
)
SID_HDR_RE = re.compile(
    r"sid\s*:\s*(\d+)\s*,\s*pid\s*:\s*(\d+)\s*,\s*rec_num\s*:\s*(\d+)"
    r"(?:\s*,\s*timing_threshold\s*:\s*([0-9.]+))?"
    r"(?:\s*,\s*vol_threshold\s*:\s*([0-9.]+))?",
    re.I,
)
PAIR_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$")
_WIDTH_LANES_RE = re.compile(r"^x(\d+)$", re.I)


def negotiated_width_lanes(width: Any) -> Optional[int]:
    """Negotiated lane count from ``x16 / x16`` or ``x16``. None if unread."""
    text = str(width or "").strip()
    if not text:
        return None
    left = text.split("/", 1)[0].strip()
    matched = _WIDTH_LANES_RE.match(left)
    if not matched:
        return None
    lanes = int(matched.group(1))
    return lanes if lanes > 0 else None


def parse_rxm_rows(text: str) -> List[Tuple[int, float, float, float, float]]:
    """解析 rxm 表：index timing_p timing_n margin_t voltage_p voltage_n margin_v。"""
    rows = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 7 or not parts[0].isdigit():
            continue
        lane = int(parts[0])
        if lane < 0 or lane > 15:
            continue
        try:
            timing_p = float(parts[1])
            timing_n = float(parts[2])
            voltage_p = float(parts[4])
            voltage_n = float(parts[5])
        except ValueError:
            continue
        rows.append((lane, timing_p, timing_n, voltage_p, voltage_n))
    return rows


_RXM_KV_RE = re.compile(
    r"^\s*(timing_p|timing_n|voltage_p|voltage_n)\s*:\s*([-+0-9.eE]+)\s*$",
    re.IGNORECASE,
)


def parse_rxm_summary_kv(
    text: str,
) -> List[Tuple[int, float, float, float, float]]:
    """部分 diagnostics/固件对 ``-l 0xff`` 只吐 key:value 摘要，无 per-lane 表。

    例::
        timing_p: 0.28
        timing_n: -0.37
        voltage_p: 162.8
        voltage_n: -153.5

    收成一条 synthetic lane=0，便于与串口 lm 同一套判定。
    """
    vals: Dict[str, float] = {}
    for line in (text or "").splitlines():
        m = _RXM_KV_RE.match(line.replace("\x00", ""))
        if not m:
            continue
        try:
            vals[m.group(1).lower()] = float(m.group(2))
        except ValueError:
            continue
    need = ("timing_p", "timing_n", "voltage_p", "voltage_n")
    if not all(k in vals for k in need):
        return []
    return [(0, vals["timing_p"], vals["timing_n"], vals["voltage_p"], vals["voltage_n"])]


def parse_rxm_output(
    text: str,
    timing_thr: Optional[float] = None,
    voltage_thr: Optional[float] = None,
) -> Dict[str, Any]:
    """把带内 rxm 表（或 key:value 摘要）收成与串口 lm 相同的 lane 判定结构。"""
    thr_t = DEFAULT_TIMING_THRESHOLD if timing_thr is None else float(timing_thr)
    thr_v = DEFAULT_VOLTAGE_THRESHOLD if voltage_thr is None else float(voltage_thr)
    rows = parse_rxm_rows(text)
    if not rows:
        rows = parse_rxm_summary_kv(text)
    lanes = []
    for lane, timing_p, timing_n, voltage_p, voltage_n in rows:
        judged = judge_lane(
            "%s, %s" % (timing_n, timing_p),
            "%s, %s" % (voltage_n, voltage_p),
            thr_t,
            thr_v,
        )
        judged["lane"] = lane
        lanes.append(judged)
    lanes, table_count = _last_lane_table(lanes)
    clean = (text or "").replace("\x00", "")
    low = clean.lower()
    unsupported = "input cmd not support" in low or (
        "not support" in low and not lanes
    )
    # MEP/固件环境失败：有 ERROR 且无 lane，不算 unsupported 命令，留给上层 NO_DATA/FAIL
    return {
        "header": None,
        "timing_threshold": thr_t,
        "voltage_threshold": thr_v,
        "lanes": lanes,
        "unsupported": unsupported,
        "table_count": table_count,
        "capture_error": _capture_error(table_count),
        "pass_count": sum(1 for L in lanes if L.get("result") == "pass"),
        "fail_count": sum(1 for L in lanes if L.get("result") != "pass"),
        "raw_tail": clean[-2000:],
        "env_error": (
            ("[error]" in low or "not in link state" in low or "at least 256 bytes" in low)
            and not lanes
        ),
    }


def parse_pair(text: str) -> Optional[Tuple[float, float]]:
    """解析 ``[-0.23, 0.14]`` → (neg, pos)。"""
    m = PAIR_RE.match((text or "").strip())
    if not m:
        return None
    return float(m.group(1)), float(m.group(2))


def margin_sides_ok(lo: float, hi: float, threshold: float) -> Tuple[bool, float, float]:
    """0 轴上下裕量：below=|lo|、above=hi；任一侧 < threshold → fail。"""
    below = abs(float(lo))
    above = abs(float(hi))
    # 约定区间为 [负侧, 正侧]；正侧取绝对值以防符号异常
    if float(hi) < 0:
        above = abs(float(hi))
    ok = (below >= float(threshold)) and (above >= float(threshold))
    return ok, below, above


def _last_lane_table(
    lanes: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], int]:
    """Split a capture when lane numbers restart. Keep the last table.

    A timed-out ``lm`` can still be printing when the next capture starts, so
    one file may contain lane 0..15 twice. Those are two measurements, not 32
    lanes on one port.
    """
    if not lanes:
        return [], 0
    tables: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    prev: Optional[int] = None
    for lane in lanes:
        num = int(lane.get("lane"))
        if current and prev is not None and num <= prev:
            tables.append(current)
            current = []
        current.append(lane)
        prev = num
    if current:
        tables.append(current)
    return tables[-1], len(tables)


def _capture_error(table_count: int) -> str:
    if int(table_count or 0) > 1:
        return "duplicate lane table (%s tables)" % int(table_count)
    return ""


def lane_result_error(
    parsed: Dict[str, Any],
    expected_lanes: Optional[int] = None,
) -> str:
    """Why this parsed table cannot be a clean port result. Empty if usable."""
    capture = str(parsed.get("capture_error") or "").strip()
    if capture:
        return capture
    lanes = parsed.get("lanes") or []
    ids = []
    for lane in lanes:
        try:
            ids.append(int(lane.get("lane")))
        except (TypeError, ValueError):
            return "lane id unreadable"
    if len(ids) != len(set(ids)):
        return "duplicate lane id"
    if ids and sorted(ids) != list(range(len(ids))):
        return "lane id not 0..%s" % (len(ids) - 1)
    try:
        expect = int(expected_lanes) if expected_lanes else 0
    except (TypeError, ValueError):
        expect = 0
    if expect > 0 and len(ids) != expect:
        return "lane count %s != width x%s" % (len(ids), expect)
    return ""


def judge_lane(
    timing_text: str,
    voltage_text: str,
    timing_thr: float,
    voltage_thr: float,
    fw_timing: str = "",
    fw_voltage: str = "",
) -> Dict[str, Any]:
    """按阈值判定；同时保留固件自带 --pass/--fail 供对照。"""
    t_pair = parse_pair(timing_text)
    v_pair = parse_pair(voltage_text)
    out: Dict[str, Any] = {
        "timing": timing_text,
        "voltage": voltage_text,
        "fw_timing_result": (fw_timing or "").lower(),
        "fw_voltage_result": (fw_voltage or "").lower(),
        "timing_threshold": float(timing_thr),
        "voltage_threshold": float(voltage_thr),
    }
    if t_pair is None:
        out.update({
            "timing_result": "fail",
            "timing_below": None,
            "timing_above": None,
            "timing_reason": "parse_error",
        })
    else:
        ok, below, above = margin_sides_ok(t_pair[0], t_pair[1], timing_thr)
        out.update({
            "timing_neg": t_pair[0],
            "timing_pos": t_pair[1],
            "timing_below": below,
            "timing_above": above,
            "timing_result": "pass" if ok else "fail",
            "timing_reason": (
                "ok" if ok else "below<%s or above<%s" % (timing_thr, timing_thr)
            ),
        })
    if v_pair is None:
        out.update({
            "voltage_result": "fail",
            "voltage_below": None,
            "voltage_above": None,
            "voltage_reason": "parse_error",
        })
    else:
        ok, below, above = margin_sides_ok(v_pair[0], v_pair[1], voltage_thr)
        out.update({
            "voltage_neg": v_pair[0],
            "voltage_pos": v_pair[1],
            "voltage_below": below,
            "voltage_above": above,
            "voltage_result": "pass" if ok else "fail",
            "voltage_reason": (
                "ok" if ok else "below<%s or above<%s" % (voltage_thr, voltage_thr)
            ),
        })
    out["result"] = (
        "pass"
        if out.get("timing_result") == "pass" and out.get("voltage_result") == "pass"
        else "fail"
    )
    return out


def parse_lm_output(
    text: str,
    timing_thr: Optional[float] = None,
    voltage_thr: Optional[float] = None,
) -> Dict[str, Any]:
    """解析串口 lm 回显，并用 0 轴上下阈值判定 pass/fail。

    判定：timing/voltage 区间 [neg, pos]，若 abs(neg)<thr 或 pos<thr → fail。
    默认 thr 取 CLI / 头里的 timing_threshold、vol_threshold（0.30 / 30）。
    """
    clean = (text or "").replace("\x00", "")
    hdr = SID_HDR_RE.search(clean)
    header = None
    # 固件头 timing_threshold:0.30 更像 opening（两侧之和），不做单侧默认。
    thr_t = DEFAULT_TIMING_THRESHOLD if timing_thr is None else float(timing_thr)
    thr_v = DEFAULT_VOLTAGE_THRESHOLD if voltage_thr is None else float(voltage_thr)
    if hdr:
        header = {
            "sid": int(hdr.group(1)),
            "pid": int(hdr.group(2)),
            "rec_num": int(hdr.group(3)),
        }
        if hdr.group(4) is not None:
            header["fw_timing_threshold"] = float(hdr.group(4))
        if hdr.group(5) is not None:
            header["fw_vol_threshold"] = float(hdr.group(5))

    lanes = []
    for m in LANE_RE.finditer(clean):
        judged = judge_lane(
            m.group(2).strip(),
            m.group(4).strip(),
            thr_t,
            thr_v,
            fw_timing=m.group(3),
            fw_voltage=m.group(5),
        )
        judged["lane"] = int(m.group(1))
        # 兼容旧字段名
        judged["timing_result"] = judged["timing_result"]
        judged["voltage_result"] = judged["voltage_result"]
        lanes.append(judged)
    lanes, table_count = _last_lane_table(lanes)

    unsupported = "input cmd not support" in clean.lower() or (
        "not support" in clean.lower() and "lane" not in clean.lower()
    )
    return {
        "header": header,
        "timing_threshold": thr_t,
        "voltage_threshold": thr_v,
        "lanes": lanes,
        "unsupported": unsupported,
        "table_count": table_count,
        "capture_error": _capture_error(table_count),
        "pass_count": sum(1 for L in lanes if L.get("result") == "pass"),
        "fail_count": sum(1 for L in lanes if L.get("result") != "pass"),
        "raw_tail": clean[-2000:],
    }


def serial_help_has_lm(text: str) -> Optional[bool]:
    """Parse Switch CLI ``help`` output for an ``lm`` command.

    Returns:
      True  — help lists ``lm`` (word / command-style line)
      False — help looks usable but no ``lm``
      None  — empty / inconclusive (do not force in-band)
    """
    clean = (text or "").replace("\x00", "")
    if not clean.strip():
        return None
    low = clean.lower()
    # Typical: "lm", "  lm  <stid> ...", "lm - lane margin"
    if re.search(r"(?m)^\s*lm\b", clean, re.I):
        return True
    if re.search(r"\blm\b", low) and (
        "lane" in low or "margin" in low or "command" in low or "cmd" in low
    ):
        return True
    # Help returned something (prompt/commands) but no lm token.
    if "cmd>" in low or "help" in low or re.search(r"(?m)^\s*\w+\b", clean):
        if not re.search(r"\blm\b", low):
            return False
    return None


def recs_for_port(ptype: str, args: argparse.Namespace) -> List[int]:
    """USP/F-USP 默认 rec=6，DSP/F-DSP/Fab 默认 rec=1；``--rec`` 覆盖全部类型。"""
    if args.rec:
        return [int(x) for x in args.rec]
    try:
        from comm.lane_margin_ports import port_kind
    except ImportError:
        try:
            from lane_margin_ports import port_kind  # type: ignore
        except ImportError:
            port_kind = lambda t: str(t or "").strip().upper()  # type: ignore
    if port_kind(ptype) == "USP":
        return [int(args.rec_usp)]
    return [int(args.rec_dsp)]
