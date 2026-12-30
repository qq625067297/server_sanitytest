# -*- coding: utf-8 -*-
"""Lane Margin 结果聚合与文本渲染（端口紧凑结果 / 按 board 汇总 / 完整文本）。

从 ``comm/lane_margin_test.py`` 抽出，便于单测与复用；``lane_margin_test`` 以
``from ... import *`` 再导出这些名字，既有调用点保持不变。

注意：``lane_margin_test.py`` 会被 scp 到 DUT 单文件运行，故调用方采用双模式导入
（``comm.lane_margin_report`` 失败时退回同目录顶层模块），并在上传清单里带上本文件。
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

try:
    from comm.lane_margin_parse import lane_result_error
except ImportError:
    from lane_margin_parse import lane_result_error  # type: ignore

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
    "ensure_lane_margin_summary",
    "lane_margin_cases",
    "lane_margin_metrics",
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
    else:
        expect_lanes = item.get("width_lanes")
        lanes = parsed.get("lanes") or []
        if (
            item.get("mode") == "inband"
            and len(lanes) == 1
            and lanes[0].get("lane") == 0
        ):
            expect_lanes = None
        if (
            parsed.get("fail_count", 0) > 0
            or int(item.get("serial_rc") or 0) != 0
            or lane_result_error(parsed, expect_lanes)
        ):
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


_RAW_NAME_RE = re.compile(
    r"^(lm|rxm)_idx(\d+)_sid([^_]+)_(USP|DSP|Fab|UNK)_stn(\d+)_port(\d+)_pid(\d+)_rec(\d+)\.txt$",
    re.I,
)


def _read_raw_text(path: str) -> str:
    with open(path, "rb") as fh:
        return fh.read().decode(errors="ignore").replace("\x00", "")


def _rows_from_raw_dir(raw_dir: str) -> List[Dict[str, Any]]:
    """Rebuild compact port rows from saved lm/rxm captures."""
    if not raw_dir or not os.path.isdir(raw_dir):
        return []
    try:
        from comm.lane_margin_parse import parse_lm_output, parse_rxm_output
    except ImportError:
        from lane_margin_parse import parse_lm_output, parse_rxm_output  # type: ignore

    from collections import Counter

    parsed_names = []
    for name in sorted(os.listdir(raw_dir)):
        matched = _RAW_NAME_RE.match(name)
        if matched:
            parsed_names.append((name, matched.groups()))
    sid_counts = Counter(str(sid) for _name, (_mode, _index, sid, *_rest) in parsed_names)

    rows = []
    for name, groups in parsed_names:
        mode, index, sid, kind, stn, port, portid, rec = groups
        path = os.path.join(raw_dir, name)
        try:
            text = _read_raw_text(path)
        except OSError:
            continue
        inband = mode.lower() == "rxm"
        parsed = (
            parse_rxm_output(text) if inband else parse_lm_output(text)
        )
        kind = _port_kind(kind)
        item = {
            "switch_id": sid,
            "board": (
                "sw-%s" % sid
                if sid and sid_counts.get(str(sid), 0) <= 1
                else "sw-i%s" % index
            ),
            "stn": int(stn),
            "port": int(port),
            "portid": int(portid),
            "rec": int(rec),
            "type": kind,
            "gen": "",
            "serial_rc": 0 if parsed.get("lanes") else 1,
            "save": path,
            "cmd": (
                "rxm -s %s -p %s -l 0xff -r %s" % (stn, port, rec)
                if inband else "lm %s %s %s" % (stn, portid, rec)
            ),
            "mode": "inband" if inband else "serial",
        }
        rows.append(compact_port_result(item, parsed))
    return rows


def _summary_from_rows(port_rows: List[Dict[str, Any]], host: str = "") -> Dict[str, Any]:
    by_switch = build_by_switch(port_rows)
    overall_ok = all(
        (sw.get("result") == "PASS") for sw in by_switch.values()
    ) if by_switch else False
    overview = {
        "host": host,
        "result": "PASS" if overall_ok and port_rows else ("FAIL" if port_rows else "SKIP"),
        "ports_total": len(port_rows),
        "ports_pass": sum(1 for p in port_rows if p.get("result") == "PASS"),
        "ports_fail": sum(1 for p in port_rows if p.get("result") != "PASS"),
        "USP": _type_stats(port_rows, "USP"),
        "DSP": _type_stats(port_rows, "DSP"),
        "Fab": _type_stats(port_rows, "Fab"),
        "switches": sorted(by_switch.keys(), key=_board_sort_key),
        "rebuilt_from_raw": True,
    }
    return {
        "result": overview["result"],
        "overview": overview,
        "by_switch": by_switch,
        "ports": port_rows,
    }


def _load_json(path: str) -> Optional[Dict[str, Any]]:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_rebuilt_reports(out_dir: str, summary: Dict[str, Any]) -> None:
    summary_path = os.path.join(out_dir, "summary.json")
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    console_path = os.path.join(out_dir, "console_result.txt")
    text = format_full_result_text(summary.get("by_switch") or {}, summary.get("overview") or {})
    with open(console_path, "w", encoding="utf-8") as fh:
        fh.write(text)


def ensure_lane_margin_summary(out_dir: str) -> Dict[str, Any]:
    """Return a summary that includes port rows, rebuilding from raw if needed.

    A finished run already wrote ``summary.json``. A timeout can leave only
    ``raw/`` captures; those are parsed here so ``result.json`` still has the
    measured lanes.
    """
    out_dir = out_dir or ""
    summary_path = os.path.join(out_dir, "summary.json") if out_dir else ""
    data = _load_json(summary_path)
    if data and isinstance(data.get("ports"), list) and data.get("ports"):
        return data

    ports: List[Dict[str, Any]] = []
    rebuilt = False
    if data and isinstance(data.get("rounds"), list):
        for rnd in data.get("rounds") or []:
            if not isinstance(rnd, dict):
                continue
            iter_dir = str(rnd.get("dir") or "")
            if not iter_dir:
                continue
            child = ensure_lane_margin_summary(iter_dir)
            for row in child.get("ports") or []:
                item = dict(row)
                item["iter"] = rnd.get("iter")
                ports.append(item)
        if ports:
            merged = dict(data)
            merged["ports"] = ports
            overview = dict(merged.get("overview") or {})
            overview["ports_total"] = len(ports)
            overview["ports_pass"] = sum(1 for p in ports if p.get("result") == "PASS")
            overview["ports_fail"] = len(ports) - int(overview["ports_pass"])
            merged["overview"] = overview
            return merged

    raw_rows = _rows_from_raw_dir(os.path.join(out_dir, "raw")) if out_dir else []
    if raw_rows:
        rebuilt_summary = _summary_from_rows(raw_rows)
        if data:
            rebuilt_summary["overview"]["host"] = (data.get("overview") or {}).get("host") or ""
        _write_rebuilt_reports(out_dir, rebuilt_summary)
        rebuilt = True
        rebuilt_summary["rebuilt_from_raw"] = rebuilt
        return rebuilt_summary
    return data or {}


def lane_margin_metrics(summary: Dict[str, Any]) -> Dict[str, Any]:
    overview = (summary or {}).get("overview") or {}
    metrics = {}
    for key in (
        "ports_total", "ports_pass", "ports_fail", "USP", "DSP", "Fab",
        "timing_threshold", "voltage_threshold", "rounds_total", "rounds_pass",
        "rounds_fail",
    ):
        if key in overview and overview.get(key) is not None:
            metrics[key] = overview.get(key)
    if summary.get("rebuilt_from_raw") or overview.get("rebuilt_from_raw"):
        metrics["rebuilt_from_raw"] = True
    return metrics


def lane_margin_cases(summary: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One result.json case per measured port, including lane lines."""
    cases = []
    for port in (summary or {}).get("ports") or []:
        if not isinstance(port, dict):
            continue
        board = str(port.get("board") or "sw")
        kind = _port_kind(port.get("type") or port.get("USP/DSP"))
        stn = port.get("stn")
        port_no = port.get("port")
        rec = port.get("rec")
        status = "PASS" if port.get("result") == "PASS" else "FAIL"
        failed = [str(line) for line in (port.get("failed") or [])]
        lanes = [str(line) for line in (port.get("lanes") or [])]
        name = "%s %s stn%s port%s rec%s" % (board, kind, stn, port_no, rec)
        if port.get("iter") is not None:
            name = "iter%s %s" % (port.get("iter"), name)
        item_id = "lane_margin.%s.%s.stn%s.port%s.rec%s" % (
            re.sub(r"[^a-zA-Z0-9._-]+", "_", board).strip("_").lower() or "sw",
            kind.lower() or "port",
            stn, port_no, rec,
        )
        if port.get("iter") is not None:
            item_id = "lane_margin.iter%s.%s" % (port.get("iter"), item_id.split(".", 1)[1])
        message = "; ".join(failed) if failed else (
            "" if lanes else "no lane data"
        )
        cases.append({
            "item_id": item_id,
            "name": name,
            "status": status,
            "metrics": {
                "pass_lanes": port.get("pass_lanes"),
                "fail_lanes": port.get("fail_lanes"),
                "gen": port.get("gen"),
                "rec": rec,
                "cmd": port.get("cmd"),
            },
            "message": message,
            "extra": {
                "result": port.get("result"),
                "lanes": lanes,
                "failed": failed,
            },
        })
    return cases
