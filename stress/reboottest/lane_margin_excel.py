#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reboot 压测 Excel：从 lane_margin/iter_*/raw 整理 Rx Margin。

判定一律采用 raw 回显里固件自带的 ``--pass/--fail``，不使用脚本阈值重判。
"""
from __future__ import annotations

import argparse
import os
import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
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
RAW_NAME_RE = re.compile(
    r"^(?P<mode>lm|rxm)_idx(?P<idx>\d+)_sid(?P<sid>\d+)_"
    r"(?P<ptype>USP|DSP|Fab)_stn(?P<stn>\d+)_port(?P<port>\d+)_"
    r"pid(?P<pid>\d+)_rec(?P<rec>\d+)\.txt$",
    re.I,
)
ITER_RE = re.compile(r"^iter_(\d+)$", re.I)


def _clean(text: str) -> str:
    return ANSI_RE.sub("", text or "").replace("\x00", "")


def _read_text(path: str) -> str:
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin1"):
        try:
            return _clean(raw.decode(enc))
        except UnicodeDecodeError:
            continue
    return _clean(raw.decode("utf-8", errors="replace"))


def _lane_margin_root(log_dir: str) -> str:
    return os.path.join(log_dir, "lane_margin")


def parse_raw_fw_judgement(text: str) -> Dict[str, Any]:
    """Parse raw lm/rxm text; lane pass/fail comes from firmware tokens only."""
    text = _clean(text)
    header = None
    m = SID_HDR_RE.search(text)
    if m:
        header = {
            "sid": int(m.group(1)),
            "pid": int(m.group(2)),
            "rec_num": int(m.group(3)),
            "fw_timing_threshold": float(m.group(4)) if m.group(4) else None,
            "fw_vol_threshold": float(m.group(5)) if m.group(5) else None,
        }
    lanes: List[Dict[str, Any]] = []
    for lm in LANE_RE.finditer(text):
        t_res = (lm.group(3) or "").lower()
        v_res = (lm.group(5) or "").lower()
        lane_res = "pass" if t_res == "pass" and v_res == "pass" else "fail"
        lanes.append({
            "lane": int(lm.group(1)),
            "timing": lm.group(2).strip(),
            "timing_result": t_res,
            "voltage": lm.group(4).strip(),
            "voltage_result": v_res,
            "result": lane_res,
        })
    n_pass = sum(1 for L in lanes if L["result"] == "pass")
    n_fail = sum(1 for L in lanes if L["result"] == "fail")
    if not lanes:
        port_result = "NO_DATA"
    elif n_fail:
        port_result = "FAIL"
    else:
        port_result = "PASS"
    return {
        "header": header,
        "lanes": lanes,
        "pass_lanes": n_pass,
        "fail_lanes": n_fail,
        "total_lanes": len(lanes),
        "port_result": port_result,
    }


def collect_rxmargin_from_raw(log_dir: str) -> Dict[str, Any]:
    """Scan ``log_dir/lane_margin/iter_*/raw`` → port rows + fail lanes (FW judgement)."""
    root = _lane_margin_root(log_dir)
    port_rows: List[Dict[str, Any]] = []
    fail_lanes: List[Dict[str, Any]] = []
    if not os.path.isdir(root):
        return {"port_rows": [], "fail_lanes": [], "iter_summary": [], "root": root}

    iter_dirs = []
    for name in os.listdir(root):
        m = ITER_RE.match(name)
        if not m:
            continue
        path = os.path.join(root, name)
        if os.path.isdir(path):
            iter_dirs.append((int(m.group(1)), name, path))
    iter_dirs.sort(key=lambda x: x[0])

    for iter_n, iter_name, iter_path in iter_dirs:
        raw_dir = os.path.join(iter_path, "raw")
        if not os.path.isdir(raw_dir):
            continue
        for fname in sorted(os.listdir(raw_dir)):
            if fname.startswith("lm_probe_") or fname.startswith("rxm_probe_"):
                continue
            meta = RAW_NAME_RE.match(fname)
            if not meta:
                continue
            fpath = os.path.join(raw_dir, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                parsed = parse_raw_fw_judgement(_read_text(fpath))
            except Exception:
                continue
            gd = meta.groupdict()
            board = "sw-%s" % gd["sid"]
            row = {
                "iteration": iter_n,
                "iter_name": iter_name,
                "board": board,
                "index": int(gd["idx"]),
                "switch_id": int(gd["sid"]),
                "type": gd["ptype"].upper(),
                "stn": int(gd["stn"]),
                "port": int(gd["port"]),
                "portid": int(gd["pid"]),
                "rec": int(gd["rec"]),
                "mode": gd["mode"].lower(),
                "port_result": parsed["port_result"],
                "pass_lanes": parsed["pass_lanes"],
                "fail_lanes": parsed["fail_lanes"],
                "total_lanes": parsed["total_lanes"],
                "fw_timing_threshold": (parsed.get("header") or {}).get("fw_timing_threshold"),
                "fw_vol_threshold": (parsed.get("header") or {}).get("fw_vol_threshold"),
                "raw_file": fpath,
                "raw_name": fname,
            }
            port_rows.append(row)
            for L in parsed["lanes"]:
                if L["result"] != "fail":
                    continue
                reasons = []
                if L["timing_result"] == "fail":
                    reasons.append("Timing")
                if L["voltage_result"] == "fail":
                    reasons.append("Voltage")
                fail_lanes.append({
                    **{k: row[k] for k in (
                        "iteration", "iter_name", "board", "index", "switch_id",
                        "type", "stn", "port", "portid", "rec", "mode", "raw_name",
                    )},
                    "lane": L["lane"],
                    "timing": L["timing"],
                    "timing_result": L["timing_result"].upper(),
                    "voltage": L["voltage"],
                    "voltage_result": L["voltage_result"].upper(),
                    "fail_reason": "+".join(reasons) or "Fail",
                })

    by_iter: Dict[int, Dict[str, Any]] = {}
    for r in port_rows:
        it = int(r["iteration"])
        slot = by_iter.setdefault(it, {
            "iteration": it,
            "ports_total": 0,
            "ports_pass": 0,
            "ports_fail": 0,
            "ports_nodata": 0,
            "lanes_fail": 0,
        })
        slot["ports_total"] += 1
        pr = r["port_result"]
        if pr == "PASS":
            slot["ports_pass"] += 1
        elif pr == "FAIL":
            slot["ports_fail"] += 1
        else:
            slot["ports_nodata"] += 1
        slot["lanes_fail"] += int(r["fail_lanes"] or 0)
    for slot in by_iter.values():
        if slot["ports_fail"] or slot["ports_nodata"]:
            slot["result"] = "FAIL"
        elif slot["ports_total"]:
            slot["result"] = "PASS"
        else:
            slot["result"] = "SKIP"
    iter_summary = [by_iter[k] for k in sorted(by_iter.keys())]
    return {
        "port_rows": port_rows,
        "fail_lanes": fail_lanes,
        "iter_summary": iter_summary,
        "root": root,
    }


def _try_openpyxl():
    try:
        from openpyxl import Workbook, load_workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
        return Workbook, load_workbook, Alignment, Border, Font, PatternFill, Side, get_column_letter
    except ImportError:
        return None


def _style_kit(mods):
    _, _, Alignment, Border, Font, PatternFill, Side, get_column_letter = mods
    header_fill = PatternFill("solid", fgColor="1F4E79")
    header_font = Font(bold=True, color="FFFFFF")
    pass_fill = PatternFill("solid", fgColor="C6EFCE")
    fail_fill = PatternFill("solid", fgColor="FFC7CE")
    nodata_fill = PatternFill("solid", fgColor="FFF2CC")
    thin = Border(
        left=Side(style="thin", color="B0B0B0"),
        right=Side(style="thin", color="B0B0B0"),
        top=Side(style="thin", color="B0B0B0"),
        bottom=Side(style="thin", color="B0B0B0"),
    )
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    return {
        "header_fill": header_fill,
        "header_font": header_font,
        "pass_fill": pass_fill,
        "fail_fill": fail_fill,
        "nodata_fill": nodata_fill,
        "thin": thin,
        "center": center,
        "left": left,
        "get_column_letter": get_column_letter,
    }


def _write_header(ws, headers, style):
    ws.append(headers)
    for col in range(1, len(headers) + 1):
        cell = ws.cell(1, col)
        cell.fill = style["header_fill"]
        cell.font = style["header_font"]
        cell.alignment = style["center"]
        cell.border = style["thin"]


def _autosize(ws, widths, get_column_letter):
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width


def _fill_result_cell(cell, result, style):
    res = str(result or "").upper()
    if res in ("PASS", "PASSED", "OK"):
        cell.fill = style["pass_fill"]
    elif res in ("FAIL", "FAILED"):
        cell.fill = style["fail_fill"]
    elif res in ("NO_DATA", "NODATA", "SKIP", "SKIPPED"):
        cell.fill = style["nodata_fill"]


def add_rxmargin_sheets(wb, log_dir: str, *, replace: bool = True) -> Dict[str, Any]:
    """Append/replace RxMargin sheets on an openpyxl workbook. Returns collect payload."""
    mods = _try_openpyxl()
    if not mods:
        return collect_rxmargin_from_raw(log_dir)
    data = collect_rxmargin_from_raw(log_dir)
    style = _style_kit(mods)
    get_column_letter = style["get_column_letter"]

    names = ("RxMargin-轮次", "RxMargin-端口汇总", "RxMargin-失败Lane")
    if replace:
        for name in names:
            if name in wb.sheetnames:
                del wb[name]

    # ---- 轮次 ----
    ws = wb.create_sheet("RxMargin-轮次")
    headers = ["轮次", "端口总数", "端口PASS", "端口FAIL", "端口NO_DATA", "失败Lane数", "轮次结果(Raw固件)"]
    _write_header(ws, headers, style)
    for slot in data["iter_summary"]:
        ws.append([
            slot["iteration"],
            slot["ports_total"],
            slot["ports_pass"],
            slot["ports_fail"],
            slot["ports_nodata"],
            slot["lanes_fail"],
            slot["result"],
        ])
        rr = ws.max_row
        for col in range(1, len(headers) + 1):
            cell = ws.cell(rr, col)
            cell.border = style["thin"]
            cell.alignment = style["center"]
        _fill_result_cell(ws.cell(rr, 7), slot["result"], style)
    if ws.max_row == 1:
        ws.append(["", "(无 lane_margin/iter_*/raw 数据)", "", "", "", "", ""])
    _autosize(ws, [8, 12, 12, 12, 14, 12, 18], get_column_letter)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = "A1:G%s" % max(1, ws.max_row)

    # ---- 端口汇总 ----
    ws = wb.create_sheet("RxMargin-端口汇总")
    headers = [
        "轮次", "Board", "Index", "SwitchID", "Type", "Stn", "Port", "PortID", "Rec",
        "Mode", "端口结果(Raw固件)", "Lane PASS", "Lane FAIL", "Lane 总数",
        "固件timing_thr", "固件vol_thr", "Raw文件",
    ]
    _write_header(ws, headers, style)
    for r in data["port_rows"]:
        ws.append([
            r["iteration"], r["board"], r["index"], r["switch_id"], r["type"],
            r["stn"], r["port"], r["portid"], r["rec"], r["mode"],
            r["port_result"], r["pass_lanes"], r["fail_lanes"], r["total_lanes"],
            r.get("fw_timing_threshold"), r.get("fw_vol_threshold"), r.get("raw_name"),
        ])
        rr = ws.max_row
        for col in range(1, len(headers) + 1):
            cell = ws.cell(rr, col)
            cell.border = style["thin"]
            cell.alignment = style["center"] if col < len(headers) else style["left"]
        _fill_result_cell(ws.cell(rr, 11), r["port_result"], style)
    if ws.max_row == 1:
        ws.append([""] * (len(headers) - 1) + ["(无 raw 端口数据)"])
    _autosize(ws, [8, 10, 8, 10, 8, 8, 8, 8, 6, 8, 16, 10, 10, 10, 14, 12, 42], get_column_letter)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = "A1:%s%s" % (get_column_letter(len(headers)), max(1, ws.max_row))

    # ---- 失败 Lane ----
    ws = wb.create_sheet("RxMargin-失败Lane")
    headers = [
        "轮次", "Board", "Index", "SwitchID", "Type", "Stn", "Port", "Lane",
        "Timing", "Timing结果(Raw)", "Voltage", "Voltage结果(Raw)", "失败原因", "Mode", "Raw文件",
    ]
    _write_header(ws, headers, style)
    for r in data["fail_lanes"]:
        ws.append([
            r["iteration"], r["board"], r["index"], r["switch_id"], r["type"],
            r["stn"], r["port"], r["lane"],
            r["timing"], r["timing_result"], r["voltage"], r["voltage_result"],
            r["fail_reason"], r["mode"], r["raw_name"],
        ])
        rr = ws.max_row
        for col in range(1, len(headers) + 1):
            cell = ws.cell(rr, col)
            cell.border = style["thin"]
            cell.alignment = style["center"] if col < len(headers) else style["left"]
            if col in (10, 12):
                cell.fill = style["fail_fill"]
    if ws.max_row == 1:
        ws.append([""] * (len(headers) - 1) + ["(无 Raw 固件判定失败的 Lane)"])
    _autosize(ws, [8, 10, 8, 10, 8, 8, 8, 8, 18, 14, 22, 14, 14, 8, 42], get_column_letter)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = "A1:%s%s" % (get_column_letter(len(headers)), max(1, ws.max_row))

    return data


def append_rxmargin_overview_stats(wb, data: Dict[str, Any]) -> None:
    """Append Raw RxMargin stats onto 运行概览 if present."""
    if "运行概览" not in getattr(wb, "sheetnames", []):
        return
    ws = wb["运行概览"]
    mark = "RxMargin端口数(Raw)"
    exists = any((ws.cell(r, 1).value == mark) for r in range(1, ws.max_row + 1))
    if exists:
        return
    ws.append([])
    ws.append(["RxMargin数据根", data.get("root") or ""])
    ws.append(["RxMargin端口数(Raw)", len(data.get("port_rows") or [])])
    ws.append(["RxMargin失败Lane数(Raw固件)", len(data.get("fail_lanes") or [])])
    n_fail_iter = sum(
        1 for s in (data.get("iter_summary") or []) if s.get("result") == "FAIL"
    )
    ws.append(["RxMargin失败轮次(Raw固件)", n_fail_iter])
    ws.append(["RxMargin判定依据", "raw 固件 --pass/--fail（非脚本阈值）"])


def refresh_iteration_report_excel(log_dir: str, logger=None) -> Optional[str]:
    """Rewrite iteration_report.xlsx (includes RxMargin sheets via write_excel hook)."""
    from .iteration_report import load_state, write_excel

    state = load_state(log_dir)
    xlsx_path = write_excel(log_dir, state)
    if logger and xlsx_path:
        data = collect_rxmargin_from_raw(log_dir)
        logger.info(
            "[rxmargin-excel] %s ports=%s fail_lanes=%s -> %s",
            data.get("root"),
            len(data.get("port_rows") or []),
            len(data.get("fail_lanes") or []),
            xlsx_path,
        )
    return xlsx_path


def write_standalone_rxmargin_excel(log_dir: str, out_path: Optional[str] = None) -> Optional[str]:
    """Write a standalone RxMargin workbook under lane_margin/."""
    mods = _try_openpyxl()
    if not mods:
        return None
    Workbook = mods[0]
    root = _lane_margin_root(log_dir)
    os.makedirs(root, exist_ok=True)
    out_path = out_path or os.path.join(root, "rxmargin_raw_report.xlsx")
    wb = Workbook()
    # remove default empty sheet after we create ours
    default = wb.active
    data = add_rxmargin_sheets(wb, log_dir, replace=True)
    if default.title == "Sheet" and default.max_row == 1 and default.max_column == 1:
        wb.remove(default)
    wb.save(out_path)
    return out_path


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="整理 lane_margin raw → reboot Excel（固件判定）")
    ap.add_argument(
        "log_dir",
        help="reboot 当次日志目录（含 iteration_report.xlsx / lane_margin/）",
    )
    ap.add_argument(
        "--standalone-only",
        action="store_true",
        help="只写 lane_margin/rxmargin_raw_report.xlsx，不改 iteration_report.xlsx",
    )
    args = ap.parse_args(argv)
    log_dir = os.path.abspath(args.log_dir)
    if not os.path.isdir(log_dir):
        print("log_dir not found: %s" % log_dir)
        return 2
    data = collect_rxmargin_from_raw(log_dir)
    print(
        "raw ports=%s fail_lanes=%s iters=%s root=%s"
        % (
            len(data["port_rows"]),
            len(data["fail_lanes"]),
            len(data["iter_summary"]),
            data["root"],
        )
    )
    stand = write_standalone_rxmargin_excel(log_dir)
    print("standalone: %s" % stand)
    if not args.standalone_only:
        xlsx = refresh_iteration_report_excel(log_dir)
        print("iteration_report: %s" % xlsx)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
