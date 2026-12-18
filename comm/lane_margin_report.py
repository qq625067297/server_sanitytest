# -*- coding: utf-8 -*-
"""Lane Margin 结果聚合与文本渲染（端口紧凑结果 / 按 board 汇总 / 完整文本）。

从 ``comm/lane_margin_test.py`` 抽出，便于单测与复用；``lane_margin_test`` 以
``from ... import *`` 再导出这些名字，既有调用点保持不变。

注意：``lane_margin_test.py`` 会被 scp 到 DUT 单文件运行，故调用方采用双模式导入
（``comm.lane_margin_report`` 失败时退回同目录顶层模块），并在上传清单里带上本文件。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

__all__ = [
    "format_lane_line",
    "_port_kind",
    "_type_stats",
    "compact_port_result",
    "_board_sort_key",
    "_fallback_board_name",
    "group_ports_by_switch",
    "build_by_switch",
    "format_full_result_text",
]


def format_lane_line(lane: Dict[str, Any]) -> str:
    """与串口/截图一致：``lane N: timing [...]--pass/fail, voltage [...]--pass/fail``。"""
    return "lane %s: timing [%s]--%s, voltage [%s]--%s" % (
        lane.get("lane"),
        lane.get("timing"),
        lane.get("timing_result"),
        lane.get("voltage"),
        lane.get("voltage_result"),
    )


def _port_kind(ptype: Any) -> str:
    """USP/DSP/Fab；``F-USP``→USP，``F-DSP``→DSP（与 ``lane_margin_ports.port_kind`` 一致）。"""
    try:
        from comm.lane_margin_ports import port_kind
    except ImportError:
        try:
            from lane_margin_ports import port_kind  # type: ignore
        except ImportError:
            port_kind = None  # type: ignore
    if port_kind is not None:
        return port_kind(ptype)
    t = str(ptype or "").strip().upper().replace("_", "-")
    if t in ("USP", "F-USP", "FUSP"):
        return "USP"
    if t in ("DSP", "F-DSP", "FDSP"):
        return "DSP"
    if t in ("FAB", "FABRIC", "F-FAB", "F-FABRIC"):
        return "Fab"
    return t or "UNK"


def _type_stats(port_rows: List[Dict[str, Any]], kind: str) -> Dict[str, int]:
    rows = [p for p in port_rows if _port_kind(p.get("type") or p.get("USP/DSP")) == kind]
    return {
        "total": len(rows),
        "pass": sum(1 for p in rows if p.get("result") == "PASS"),
        "fail": sum(1 for p in rows if p.get("result") != "PASS"),
    }


def compact_port_result(item: Dict[str, Any], parsed: Dict[str, Any]) -> Dict[str, Any]:
    """端口级紧凑结果：一眼看 result + 每 lane 一行，不塞碎字段。"""
    lines = [format_lane_line(L) for L in (parsed.get("lanes") or [])]
    fail_lines = [
        format_lane_line(L)
        for L in (parsed.get("lanes") or [])
        if L.get("result") != "pass"
    ]
    if parsed.get("unsupported"):
        status = "UNSUPPORTED"
    elif not lines:
        status = "NO_DATA"
    elif parsed.get("fail_count", 0) > 0 or int(item.get("serial_rc") or 0) != 0:
        status = "FAIL"
    else:
        status = "PASS"
    kind = _port_kind(item.get("type"))
    return {
        "switch_id": item["switch_id"],
        "board": item["board"],
        "USP/DSP": kind,  # USP | DSP | Fab
        "type": kind,
        "USP": kind == "USP",
        "DSP": kind == "DSP",
        "stn": item["stn"],
        "port": item["port"],
        "portid": item["portid"],
        "rec": item["rec"],
        "gen": item["gen"],
        "cmd": item.get("cmd") or (
            "lm %s %s %s" % (item["stn"], item["portid"], item["rec"])
        ),
        "result": status,
        "pass_lanes": parsed.get("pass_count", 0),
        "fail_lanes": parsed.get("fail_count", 0),
        "timing_threshold": parsed.get("timing_threshold"),
        "voltage_threshold": parsed.get("voltage_threshold"),
        "lanes": lines,
        "failed": fail_lines,
        "raw": item.get("save"),
    }


def _board_sort_key(board: str):
    """Sort ``sw-0``, ``sw-0-b0a``, ``sw-i1`` stably."""
    s = str(board or "")
    m = re.match(r"^sw-(?:i)?(\d+)(?:-b([0-9a-fA-F]+))?$", s)
    if m:
        return (int(m.group(1)), m.group(2) or "")
    return (10**9, s)


def _fallback_board_name(p: Dict[str, Any]) -> str:
    """SID 无法唯一区分时用 index+BDF；与采集期 board_label 对齐。"""
    sid = str(p.get("switch_id", "?")).strip()
    bdf = str(p.get("mep_bdf") or p.get("pci_addr") or "")
    parts = bdf.lower().split(":")
    bus = parts[1] if len(parts) >= 3 else ""
    idx = p.get("index", p.get("switch_index"))
    if idx is not None and str(idx).strip() != "" and bus:
        return "sw-%s-b%s" % (idx, bus)
    if idx is not None and str(idx).strip() != "":
        return "sw-i%s" % idx
    if bus:
        return "sw-b%s" % bus
    return "sw-%s" % (sid or "?")


def group_ports_by_switch(port_rows: List[Dict[str, Any]]) -> List[Tuple[str, str, List[Dict[str, Any]]]]:
    """按采集时 ``board`` 分组（同 sid 多片保留 sw-0-b0a / sw-1-b90，勿合并成 sw-0）。"""
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    sid_of: Dict[str, str] = {}
    for p in port_rows:
        board = str(p.get("board") or "").strip() or _fallback_board_name(p)
        sid = str(p.get("switch_id", "?"))
        buckets.setdefault(board, []).append(p)
        sid_of.setdefault(board, sid)
    ordered = []
    for board in sorted(buckets.keys(), key=_board_sort_key):
        rows = sorted(
            buckets[board],
            key=lambda p: (
                0 if _port_kind(p.get("USP/DSP") or p.get("type")) == "USP" else
                1 if _port_kind(p.get("USP/DSP") or p.get("type")) == "DSP" else 2,
                int(p.get("stn") or 0),
                int(p.get("port") or 0),
            ),
        )
        ordered.append((board, sid_of.get(board, "?"), rows))
    return ordered


def build_by_switch(port_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """reboot 友好结构：按 board 名汇总 PASS/FAIL + 端口明细。"""
    by_sw = {}
    for board, sid, rows in group_ports_by_switch(port_rows):
        n_pass = sum(1 for p in rows if p.get("result") == "PASS")
        n_fail = len(rows) - n_pass
        usp = _type_stats(rows, "USP")
        dsp = _type_stats(rows, "DSP")
        by_sw[board] = {
            "switch_id": sid,
            "board": board,
            "result": "PASS" if n_fail == 0 and rows else ("FAIL" if rows else "SKIP"),
            "ports_total": len(rows),
            "ports_pass": n_pass,
            "ports_fail": n_fail,
            "USP": usp,
            "DSP": dsp,
            "ports": [
                {
                    "USP/DSP": p.get("USP/DSP") or p.get("type"),
                    "stn": p.get("stn"),
                    "port": p.get("port"),
                    "portid": p.get("portid"),
                    "rec": p.get("rec"),
                    "gen": p.get("gen"),
                    "cmd": p.get("cmd"),
                    "result": p.get("result"),
                    "pass_lanes": p.get("pass_lanes"),
                    "fail_lanes": p.get("fail_lanes"),
                    "failed": p.get("failed") or [],
                    "lanes": p.get("lanes") or [],
                }
                for p in rows
            ],
        }
    return by_sw


def format_full_result_text(
    by_switch: Dict[str, Any],
    overview: Dict[str, Any],
) -> str:
    """完整结果文本：每个 SW 的每个端口打印全部 lane（含 PASS），供控制台/reboot 日志采集。

    带稳定标记，reboot 可用 awk/sed 按块截取，不必翻 JSON。
    """
    lines = []
    lines.append("### LANE_MARGIN_BEGIN ###")
    lines.append(
        "overall result=%s ports=%s pass=%s fail=%s | USP %s/%s DSP %s/%s | thr T>=%s V>=%s | rec_usp=%s rec_dsp=%s"
        % (
            overview.get("result"),
            overview.get("ports_total"),
            overview.get("ports_pass"),
            overview.get("ports_fail"),
            (overview.get("USP") or {}).get("pass"),
            (overview.get("USP") or {}).get("total"),
            (overview.get("DSP") or {}).get("pass"),
            (overview.get("DSP") or {}).get("total"),
            overview.get("timing_threshold"),
            overview.get("voltage_threshold"),
            overview.get("rec_usp"),
            overview.get("rec_dsp"),
        )
    )
    lines.append("switches: %s" % ", ".join(overview.get("switches") or sorted(by_switch.keys())))
    lines.append("")

    for board in sorted(by_switch.keys(), key=_board_sort_key):
        sw = by_switch[board]
        lines.append("### LANE_MARGIN_SW %s BEGIN result=%s ###" % (board, sw.get("result")))
        lines.append(
            "%s  ports_pass=%s ports_total=%s  USP_pass=%s/%s  DSP_pass=%s/%s"
            % (
                board,
                sw.get("ports_pass"),
                sw.get("ports_total"),
                (sw.get("USP") or {}).get("pass"),
                (sw.get("USP") or {}).get("total"),
                (sw.get("DSP") or {}).get("pass"),
                (sw.get("DSP") or {}).get("total"),
            )
        )
        for p in sw.get("ports") or []:
            kind = p.get("USP/DSP")
            n_all = int(p.get("pass_lanes") or 0) + int(p.get("fail_lanes") or 0)
            lines.append(
                "--- %s  USP/DSP=%s  Stn%s Port%s portid=%s Gen%s  %s  result=%s  lanes_pass=%s/%s ---"
                % (
                    board, kind, p.get("stn"), p.get("port"), p.get("portid"),
                    p.get("gen"), p.get("cmd"), p.get("result"),
                    p.get("pass_lanes"), n_all,
                )
            )
            lane_lines = p.get("lanes") or []
            if lane_lines:
                for ln in lane_lines:
                    lines.append(ln)
            else:
                # 与 SKIP(linkdown/非Gen4-5) 区分：能跑到这里说明准入已过，是采集空/超时
                lines.append(
                    "(no lane data; port eligible Gen%s — lm/rxm empty or serial timeout)"
                    % (p.get("gen") or "?")
                )
            lines.append("")
        lines.append("### LANE_MARGIN_SW %s END ###" % board)
        lines.append("")

    lines.append("### LANE_MARGIN_END result=%s ###" % overview.get("result"))
    return "\n".join(lines).rstrip() + "\n"
