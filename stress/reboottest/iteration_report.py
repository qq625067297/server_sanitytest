#!/usr/bin/env python3
"""Per-iteration serial CE + switchinfo issue collector → Excel report.

Writes (under the reboot log dir):
  iteration_report.json          rolling state
  aer_captures/iter_<n>/...      raw aer all captures kept every round
  iteration_report.xlsx          Excel refreshed after each iteration
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from collections import defaultdict
from typing import Any

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
ERROR_LINE_RE = re.compile(r"^(?P<error>.+?Error):\s*(?P<body>.*)$", re.IGNORECASE)
PORT_COUNT_RE = re.compile(r"(S([0-8])P1)\((\d+)\)", re.IGNORECASE)
SW_BOARD_RE = re.compile(r"sw[-_]?(\d+)", re.IGNORECASE)
ANOMALY_MSG_RE = re.compile(
    r"sw-(\d+):([^:]+):([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])",
    re.I,
)

EXCLUDED_ERRORS = {
    "unsupported request error",
    "advisory non-fatal error",
    "header log overflow error",
}
TARGET_PORTS = [f"s{i}p1" for i in range(9)]
BUCKET_LABELS = ("0-100", "100-1000", "1000-10000", ">10000")

# Excel / summary category order
ISSUE_CATEGORIES = (
    "降Gen",
    "掉Lane",
    "掉设备",
    "掉SW",
    "新增设备",
    "新增SW",
    "CE置位",
    "DevSta置位",
    "CmpltTO",
    "驱动异常",
    "其他",
)

_ERROR_INFO_TO_CATEGORY = {
    "current_speed_not_match_cap_speed": "降Gen",
    "current_width_not_match_cap_width": "掉Lane",
    "ce_error": "CE置位",
    "devsta_error": "DevSta置位",
    "aer_cmpltto": "CmpltTO",
    "driver_lost_or_mismatch": "驱动异常",
    "other_error": "其他",
}


def _clean_text(text: str) -> str:
    return ANSI_RE.sub("", text or "").replace("\x00", "")


def _read_text(path: str) -> str:
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin1"):
        try:
            return _clean_text(raw.decode(enc))
        except UnicodeDecodeError:
            continue
    return _clean_text(raw.decode("utf-8", errors="replace"))


def board_to_sw_name(board: str) -> str:
    m = SW_BOARD_RE.search(str(board or ""))
    if m:
        return f"SW{int(m.group(1))}"
    name = os.path.basename(str(board or "")).replace("aer_all_", "").replace(".txt", "")
    m = SW_BOARD_RE.search(name)
    if m:
        return f"SW{int(m.group(1))}"
    return str(board or "SW?").upper()


def parse_aer_all_text(text: str) -> dict[str, dict[str, int]]:
    """Return {error_type: {sNp1: count}} for non-excluded CE-like rows with count>0."""
    out: dict[str, dict[str, int]] = {}
    for raw_line in _clean_text(text).splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("cmd>"):
            continue
        m = ERROR_LINE_RE.match(line)
        if not m:
            continue
        error_type = m.group("error").strip()
        if error_type.lower() in EXCLUDED_ERRORS:
            continue
        ports = {p: 0 for p in TARGET_PORTS}
        for _, idx, val in PORT_COUNT_RE.findall(m.group("body") or ""):
            ports[f"s{idx}p1"] = int(val)
        if any(v > 0 for v in ports.values()):
            out[error_type] = ports
    return out


def parse_aer_all_file(path: str) -> dict[str, dict[str, int]]:
    if not path or not os.path.isfile(path):
        return {}
    try:
        return parse_aer_all_text(_read_text(path))
    except Exception:
        return {}


def _classify_lost_message(msg: str) -> str:
    text = str(msg or "")
    m = ANOMALY_MSG_RE.search(text)
    dev_type = (m.group(2) if m else "").upper()
    if "lost in standard" in text.lower() or "lost in standard config" in text:
        return "新增SW" if dev_type == "USP" else "新增设备"
    if "lost in current" in text.lower() or "lost in current config" in text:
        return "掉SW" if dev_type == "USP" else "掉设备"
    if "lost" in text.lower():
        return "掉SW" if dev_type == "USP" else "掉设备"
    return "掉设备"


def issues_from_error_info(error_info: dict | None) -> dict[str, list[str]]:
    issues = {k: [] for k in ISSUE_CATEGORIES}
    if not isinstance(error_info, dict):
        return issues
    for key, msgs in error_info.items():
        if not isinstance(msgs, (list, tuple)) or not msgs:
            continue
        texts = [str(x) for x in msgs if str(x).strip()]
        if not texts:
            continue
        if key == "switch_or_ep_lost":
            for t in texts:
                issues[_classify_lost_message(t)].append(t)
            continue
        cat = _ERROR_INFO_TO_CATEGORY.get(key)
        if cat:
            issues[cat].extend(texts)
    return issues


def report_paths(log_dir: str) -> dict[str, str]:
    return {
        "json": os.path.join(log_dir, "iteration_report.json"),
        "xlsx": os.path.join(log_dir, "iteration_report.xlsx"),
        "aer_root": os.path.join(log_dir, "aer_captures"),
    }


def _empty_state(host: str | None = None, tag: str | None = None) -> dict[str, Any]:
    return {
        "host": host or "",
        "tag": tag or "",
        "iterations": [],  # list of per-iter records
    }


def load_state(log_dir: str) -> dict[str, Any]:
    path = report_paths(log_dir)["json"]
    if not os.path.isfile(path):
        return _empty_state()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("iterations"), list):
            return data
    except Exception:
        pass
    return _empty_state()


def save_state(log_dir: str, state: dict[str, Any]) -> None:
    path = report_paths(log_dir)["json"]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def archive_aer_captures(log_dir: str, iteration: int, aer_paths: list[str]) -> list[str]:
    """Copy aer_all_*.txt into aer_captures/iter_<n>/; return archived paths."""
    if not aer_paths:
        return []
    dest_dir = os.path.join(report_paths(log_dir)["aer_root"], f"iter_{int(iteration)}")
    os.makedirs(dest_dir, exist_ok=True)
    archived = []
    for src in aer_paths:
        if not src or not os.path.isfile(src):
            continue
        dst = os.path.join(dest_dir, os.path.basename(src))
        try:
            shutil.copy2(src, dst)
            archived.append(dst)
        except Exception:
            continue
    return archived


def collect_aer_from_paths(aer_paths: list[str]) -> dict[str, dict[str, dict[str, int]]]:
    """{SW0: {error_type: {port: count}}}"""
    by_sw: dict[str, dict[str, dict[str, int]]] = {}
    for path in aer_paths or []:
        sw = board_to_sw_name(os.path.basename(path))
        parsed = parse_aer_all_file(path)
        if parsed:
            by_sw[sw] = parsed
    return by_sw


def upsert_iteration_record(
    state: dict[str, Any],
    iteration: int,
    *,
    result_code: str | None = None,
    result_stage: str | None = None,
    result_message: str | None = None,
    rc: int = 0,
    issues: dict[str, list[str]] | None = None,
    aer_by_sw: dict[str, dict[str, dict[str, int]]] | None = None,
    merge_existing: bool = True,
) -> dict[str, Any]:
    issues = issues or {k: [] for k in ISSUE_CATEGORIES}
    aer_by_sw = aer_by_sw or {}
    iters = state.setdefault("iterations", [])
    old = None
    old_idx = None
    for idx, item in enumerate(iters):
        if int(item.get("iteration") or -1) == int(iteration):
            old = item
            old_idx = idx
            break

    # Keep AER / issue details if a later call (e.g. finalize) has empty data.
    # Result fields always come from the latest caller.
    if merge_existing and old:
        if not aer_by_sw and isinstance(old.get("aer"), dict) and old.get("aer"):
            aer_by_sw = old["aer"]
        old_details = old.get("issue_details") or {}
        if isinstance(old_details, dict):
            merged_issues = {k: list(issues.get(k) or []) for k in ISSUE_CATEGORIES}
            if not any(merged_issues.values()):
                for k in ISSUE_CATEGORIES:
                    if old_details.get(k):
                        merged_issues[k] = list(old_details[k])
            else:
                for k in ISSUE_CATEGORIES:
                    if not merged_issues[k] and old_details.get(k):
                        merged_issues[k] = list(old_details[k])
            issues = merged_issues

    issue_flags = {k: bool(issues.get(k)) for k in ISSUE_CATEGORIES}
    record = {
        "iteration": int(iteration),
        "rc": int(rc or 0),
        "result_code": result_code or ("pass" if int(rc or 0) == 0 else "fail"),
        "result_stage": result_stage or "",
        "result_message": (result_message or "")[:300],
        "issue_flags": issue_flags,
        "issue_counts": {k: len(issues.get(k) or []) for k in ISSUE_CATEGORIES},
        "issue_details": {k: list(issues.get(k) or [])[:20] for k in ISSUE_CATEGORIES},
        "aer": aer_by_sw,
        "aer_hit": bool(aer_by_sw),
    }
    if old_idx is not None:
        iters[old_idx] = record
    else:
        iters.append(record)
    iters.sort(key=lambda r: int(r.get("iteration") or 0))
    return record


def _bucket_counts(values: list[int]) -> dict[str, int]:
    return {
        "0-100": sum(1 for v in values if 0 <= v <= 100),
        "100-1000": sum(1 for v in values if 100 < v <= 1000),
        "1000-10000": sum(1 for v in values if 1000 < v <= 10000),
        ">10000": sum(1 for v in values if v > 10000),
    }


def _try_import_openpyxl():
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
        return Workbook, Alignment, Border, Font, PatternFill, Side, get_column_letter
    except ImportError:
        return None


def load_host_inventory(log_dir: str) -> dict[str, Any] | None:
    """Load host_inventory.json written by host_inventory.collect_host_inventory."""
    if not log_dir:
        return None
    path = os.path.join(log_dir, "host_inventory.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _resolve_memory_line(inv_summary: dict, inv_sections: dict) -> str:
    """Prefer summary; if empty, re-parse MEMORY section (zh_CN free -h etc.)."""
    mem = (inv_summary or {}).get("memory_free_line") or ""
    if str(mem).strip():
        return str(mem).strip()
    try:
        from .host_inventory import parse_memory_summary
        return parse_memory_summary((inv_sections or {}).get("MEMORY") or "") or ""
    except Exception:
        return ""


def _resolve_memory_dmi(inv_summary: dict, inv_sections: dict) -> dict:
    """Return dmidecode memory dict; re-parse MEMORY section when summary missing."""
    raw = (inv_summary or {}).get("memory_dmi")
    if isinstance(raw, dict) and (raw.get("dimms") or raw.get("summary")):
        return raw
    line = (inv_summary or {}).get("memory_dmi_line") or ""
    try:
        from .host_inventory import parse_dmidecode_memory
        parsed = parse_dmidecode_memory((inv_sections or {}).get("MEMORY") or "")
        if line and not parsed.get("summary"):
            parsed["summary"] = str(line).strip()
        return parsed
    except Exception:
        return {"summary": str(line).strip(), "dimms": []}


def _test_items_from_state(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Explicit test_items, else one row per recorded iteration."""
    raw = state.get("test_items")
    items: list[dict[str, Any]] = []
    if isinstance(raw, list) and raw:
        for i, it in enumerate(raw, start=1):
            if not isinstance(it, dict):
                continue
            items.append({
                "index": it.get("index") or i,
                "name": it.get("name") or it.get("item") or "item",
                "result": it.get("result") or "",
                "detail": it.get("detail") or it.get("message") or "",
            })
        return items
    for r in state.get("iterations") or []:
        rc = int(r.get("rc") or 0)
        items.append({
            "index": r.get("iteration"),
            "name": "轮次 %s" % r.get("iteration"),
            "result": "PASSED" if rc == 0 else "FAILED",
            "detail": " ".join(
                x for x in (
                    str(r.get("result_code") or ""),
                    str(r.get("result_stage") or ""),
                    str(r.get("result_message") or "")[:120],
                ) if x
            ).strip(),
        })
    return items


def write_run_summary(
    log_dir: str,
    *,
    host: str | None = None,
    tag: str | None = None,
    test_items: list[dict[str, Any]] | None = None,
    logger=None,
) -> str | None:
    """Write / refresh parent-level Excel with explicit 测试项."""
    if not log_dir:
        return None
    try:
        os.makedirs(log_dir, exist_ok=True)
    except Exception as e:
        if logger:
            logger.warning("[iter-report] mkdir for run summary failed: %s", e)
        return None
    state = load_state(log_dir)
    if host:
        state["host"] = host
    if tag:
        state["tag"] = tag
    if test_items is not None:
        state["test_items"] = list(test_items)
    save_state(log_dir, state)
    try:
        xlsx = write_excel(log_dir, state, logger=logger)
    except Exception as e:
        if logger:
            logger.warning("[iter-report] write run summary excel failed: %s", e)
        return None
    if logger and xlsx:
        logger.info("[iter-report] run summary updated %s", xlsx)
    return xlsx


def _clip_text(text: str, limit: int = 8000) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[: limit - 20] + "\n... (truncated) ..."


def write_excel(log_dir: str, state: dict[str, Any], *, logger=None) -> str | None:
    mods = _try_import_openpyxl()
    if not mods:
        return None
    Workbook, Alignment, Border, Font, PatternFill, Side, get_column_letter = mods

    xlsx_path = report_paths(log_dir)["xlsx"]
    wb = Workbook()

    header_fill = PatternFill("solid", fgColor="1F4E79")
    header_font = Font(bold=True, color="FFFFFF")
    pass_fill = PatternFill("solid", fgColor="C6EFCE")
    fail_fill = PatternFill("solid", fgColor="FFC7CE")
    hit_fill = PatternFill("solid", fgColor="FFF2CC")
    thin = Border(
        left=Side(style="thin", color="B0B0B0"),
        right=Side(style="thin", color="B0B0B0"),
        top=Side(style="thin", color="B0B0B0"),
        bottom=Side(style="thin", color="B0B0B0"),
    )
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)

    def style_header(ws, ncol):
        for col in range(1, ncol + 1):
            cell = ws.cell(1, col)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = center
            cell.border = thin

    def autosize(ws, widths):
        for idx, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(idx)].width = width

    iterations = state.get("iterations") or []
    total = len(iterations)
    fail_n = sum(1 for r in iterations if int(r.get("rc") or 0) != 0)
    aer_hit_n = sum(1 for r in iterations if r.get("aer_hit"))
    cat_file_counts = {k: 0 for k in ISSUE_CATEGORIES}
    cat_item_counts = {k: 0 for k in ISSUE_CATEGORIES}
    for r in iterations:
        counts = r.get("issue_counts") or {}
        for k in ISSUE_CATEGORIES:
            c = int(counts.get(k) or 0)
            if c:
                cat_file_counts[k] += 1
                cat_item_counts[k] += c

    inv = load_host_inventory(log_dir) or {}
    inv_summary = inv.get("summary") if isinstance(inv.get("summary"), dict) else {}
    inv_sections = inv.get("sections") if isinstance(inv.get("sections"), dict) else {}
    inv_server = inv_summary.get("server") if isinstance(inv_summary.get("server"), dict) else {}
    memory_line = _resolve_memory_line(inv_summary, inv_sections)
    memory_dmi = _resolve_memory_dmi(inv_summary, inv_sections)
    memory_dmi_line = (
        (inv_summary.get("memory_dmi_line") or "").strip()
        or (memory_dmi.get("summary") or "")
    )
    test_items = _test_items_from_state(state)
    test_pass = sum(1 for t in test_items if str(t.get("result") or "").upper() in ("PASSED", "PASS", "OK"))
    test_fail = sum(1 for t in test_items if str(t.get("result") or "").upper() in ("FAILED", "FAIL"))
    test_skip = sum(1 for t in test_items if str(t.get("result") or "").upper() in ("SKIPPED", "SKIP"))

    # ---- Sheet 1: 运行概览 ----
    ws = wb.active
    ws.title = "运行概览"
    overview_rows = [
        ("主机", state.get("host") or inv_summary.get("host") or ""),
        ("模式/标签", state.get("tag") or ""),
        ("系统版本", inv_summary.get("os_pretty_name") or ""),
        ("内核/uname", inv_summary.get("uname") or ""),
        ("CPU", inv_summary.get("cpu_model") or ""),
        ("内存", memory_line),
        ("内存(DMI)", memory_dmi_line),
        ("内存条数(DMI)", memory_dmi.get("installed_count") if memory_dmi else ""),
        ("整机厂商", inv_summary.get("system_manufacturer") or ""),
        ("整机型号", inv_summary.get("system_product_name") or ""),
        ("整机序列号", inv_summary.get("system_serial_number") or ""),
        ("主板型号", inv_summary.get("baseboard_product") or ""),
        ("机箱类型", inv_server.get("chassis_type") or ""),
        ("服务器形态", "是" if inv_server.get("is_server_like") else ("否" if inv_summary else "")),
        ("FRU可用", "是" if inv_server.get("fru_available") else ("否" if inv_summary else "")),
        ("PCI设备数", inv_summary.get("pci_device_count") if inv_summary else ""),
        ("信息采集时间", inv_summary.get("captured_at") or ""),
        ("测试项数", len(test_items)),
        ("测试项通过", test_pass),
        ("测试项失败", test_fail),
        ("测试项跳过", test_skip),
        ("已完成轮次", total),
        ("失败轮次", fail_n),
        ("通过轮次", total - fail_n),
        ("串口CE命中轮次", aer_hit_n),
        ("串口CE命中率", f"{(aer_hit_n / total * 100):.1f}%" if total else "0%"),
        ("Excel路径", xlsx_path),
    ]
    ws.append(["项目", "值"])
    for row in overview_rows:
        ws.append(list(row))
    ws.append([])
    ws.append(["问题类型", "涉及轮次数", "问题总项数"])
    start_stats = ws.max_row
    for k in ISSUE_CATEGORIES:
        ws.append([k, cat_file_counts[k], cat_item_counts[k]])
    style_header(ws, 2)
    for col in range(1, 4):
        cell = ws.cell(start_stats, col)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = center
        cell.border = thin
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, max_col=3):
        for cell in row:
            cell.border = thin
            cell.alignment = left if cell.column == 1 else center
    autosize(ws, [18, 56, 14])
    ws.freeze_panes = "A2"

    # ---- Sheet: 测试项 ----
    ws_items = wb.create_sheet("测试项", 1)
    ws_items.append(["序号", "测试项", "结果", "详情"])
    style_header(ws_items, 4)
    if test_items:
        for t in test_items:
            ws_items.append([
                t.get("index"),
                t.get("name") or "",
                t.get("result") or "",
                t.get("detail") or "",
            ])
            rr = ws_items.max_row
            res = str(t.get("result") or "").upper()
            fill = None
            if res in ("PASSED", "PASS", "OK"):
                fill = pass_fill
            elif res in ("FAILED", "FAIL"):
                fill = fail_fill
            elif res in ("SKIPPED", "SKIP"):
                fill = hit_fill
            for col in range(1, 5):
                cell = ws_items.cell(rr, col)
                cell.border = thin
                cell.alignment = center if col < 4 else left
                if col == 3 and fill is not None:
                    cell.fill = fill
    else:
        ws_items.append(["", "(尚无测试项 — 压测轮次汇总后会写入)", "", ""])
        for col in range(1, 5):
            ws_items.cell(2, col).border = thin
    autosize(ws_items, [8, 22, 12, 70])
    ws_items.freeze_panes = "A2"
    ws_items.auto_filter.ref = f"A1:D{max(1, ws_items.max_row)}"

    # ---- Sheet: 主机信息 ----
    ws_host = wb.create_sheet("主机信息", 2)
    ws_host.append(["项目", "值"])
    style_header(ws_host, 2)
    host_kv = [
        ("主机", inv_summary.get("host") or state.get("host") or ""),
        ("采集时间(UTC)", inv_summary.get("captured_at") or ""),
        ("系统版本", inv_summary.get("os_pretty_name") or ""),
        ("uname", inv_summary.get("uname") or ""),
        ("CPU型号", inv_summary.get("cpu_model") or ""),
        ("内存(free)", memory_line),
        ("内存(DMI)", memory_dmi_line),
        ("DMI最大容量", memory_dmi.get("max_capacity") or ""),
        ("DMI ECC", memory_dmi.get("ecc") or ""),
        ("DMI已装/槽位", (
            "%s/%s" % (memory_dmi.get("installed_count"), memory_dmi.get("slot_total"))
            if memory_dmi.get("slot_total") or memory_dmi.get("installed_count")
            else ""
        )),
        ("整机厂商", inv_summary.get("system_manufacturer") or ""),
        ("整机型号", inv_summary.get("system_product_name") or ""),
        ("整机序列号", inv_summary.get("system_serial_number") or ""),
        ("主板型号", inv_summary.get("baseboard_product") or ""),
        ("机箱类型", inv_server.get("chassis_type") or ""),
        ("判定为服务器", "是" if inv_server.get("is_server_like") else "否"),
        ("FRU可用", "是" if inv_server.get("fru_available") else "否"),
        ("判定依据", ",".join(inv_server.get("reasons") or [])),
        ("PCI设备数", inv_summary.get("pci_device_count") if inv_summary else ""),
        ("原始TXT", os.path.join(log_dir, "host_inventory.txt") if log_dir else ""),
        ("原始JSON", os.path.join(log_dir, "host_inventory.json") if log_dir else ""),
    ]
    if not inv_summary:
        host_kv = [("说明", "未找到 host_inventory.json（初始化时未采集或采集失败）")]
    for row in host_kv:
        ws_host.append(list(row))
    for row in ws_host.iter_rows(min_row=2, max_row=ws_host.max_row, max_col=2):
        for cell in row:
            cell.border = thin
            cell.alignment = left
    autosize(ws_host, [18, 70])
    ws_host.freeze_panes = "A2"

    # ---- Sheet: PCI设备 ----
    # ---- Sheet: 内存条(DMI) ----
    ws_dimm = wb.create_sheet("内存条(DMI)", 3)
    dimm_headers = [
        "序号", "Locator", "Bank", "Size", "Type", "Speed",
        "Configured Speed", "Manufacturer", "Part Number", "Serial",
        "Form Factor", "Rank",
    ]
    ws_dimm.append(dimm_headers)
    style_header(ws_dimm, len(dimm_headers))
    dimms = memory_dmi.get("dimms") if isinstance(memory_dmi, dict) else None
    if isinstance(dimms, list) and dimms:
        for i, d in enumerate(dimms, start=1):
            ws_dimm.append([
                i,
                d.get("locator") or "",
                d.get("bank") or "",
                d.get("size") or "",
                d.get("type") or "",
                d.get("speed") or "",
                d.get("configured_speed") or "",
                d.get("manufacturer") or "",
                d.get("part_number") or "",
                d.get("serial") or "",
                d.get("form_factor") or "",
                d.get("rank") or "",
            ])
    else:
        ws_dimm.append([
            "", "(无 dmidecode Memory Device — 需 root/dmidecode -t memory)",
            "", "", "", "", "", "", "", "", "", "",
        ])
    for row in ws_dimm.iter_rows(min_row=2, max_row=ws_dimm.max_row, max_col=len(dimm_headers)):
        for cell in row:
            cell.border = thin
            cell.alignment = center if cell.column <= 1 else left
    autosize(ws_dimm, [6, 18, 12, 10, 10, 14, 16, 14, 22, 22, 12, 8])
    ws_dimm.freeze_panes = "A2"
    ws_dimm.auto_filter.ref = f"A1:{get_column_letter(len(dimm_headers))}{max(1, ws_dimm.max_row)}"

    ws_pci = wb.create_sheet("PCI设备", 4)
    ws_pci.append(["序号", "lspci -nn"])
    style_header(ws_pci, 2)
    pci_list = inv_summary.get("pci_devices_nn") or []
    if isinstance(pci_list, list) and pci_list:
        for i, line in enumerate(pci_list, start=1):
            ws_pci.append([i, line])
    else:
        # fallback: first lines of PCI_DEVICES section
        pci_sec = inv_sections.get("PCI_DEVICES") or ""
        lines = [
            ln.strip() for ln in pci_sec.splitlines()
            if ln.strip() and not ln.startswith("---") and "lspci -nnk" not in ln
        ]
        if lines:
            for i, line in enumerate(lines, start=1):
                if re.match(r"^[0-9a-fA-F]{2}:", line):
                    ws_pci.append([i, line])
        if ws_pci.max_row == 1:
            ws_pci.append(["", "(无 PCI 数据)"])
    for row in ws_pci.iter_rows(min_row=2, max_row=ws_pci.max_row, max_col=2):
        for cell in row:
            cell.border = thin
            cell.alignment = left if cell.column == 2 else center
    autosize(ws_pci, [8, 100])
    ws_pci.freeze_panes = "A2"
    ws_pci.auto_filter.ref = f"A1:B{max(1, ws_pci.max_row)}"

    # ---- Sheet: 硬件详情（分节原文）----
    ws_hw = wb.create_sheet("硬件详情", 5)
    ws_hw.append(["分节", "内容"])
    style_header(ws_hw, 2)
    section_order = (
        "HOST", "OS", "KERNEL_CMDLINE", "CPU", "MEMORY", "DISK",
        "DMI_SYSTEM", "DMI_CHASSIS", "DMI_BASEBOARD", "DMI_PROCESSOR",
        "FRU", "GPU_ACCEL", "PCI_DEVICES",
    )
    shown = set()
    for name in section_order:
        if name in inv_sections:
            ws_hw.append([name, _clip_text(inv_sections.get(name) or "")])
            shown.add(name)
    for name in sorted(inv_sections.keys()):
        if name not in shown:
            ws_hw.append([name, _clip_text(inv_sections.get(name) or "")])
    if ws_hw.max_row == 1:
        ws_hw.append(["", "(无主机硬件分节数据)"])
    for row in ws_hw.iter_rows(min_row=2, max_row=ws_hw.max_row, max_col=2):
        for cell in row:
            cell.border = thin
            cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
        ws_hw.row_dimensions[row[0].row].height = min(120, 18 + 12 * min(8, str(row[1].value or "").count("\n") + 1))
    autosize(ws_hw, [18, 100])
    ws_hw.freeze_panes = "A2"

    # ---- Sheet: 每轮问题 ----
    ws2 = wb.create_sheet("每轮问题")
    headers2 = [
        "轮次", "结果", "错误码", "阶段",
        *[f"{k}" for k in ISSUE_CATEGORIES],
        "问题摘要",
    ]
    ws2.append(headers2)
    style_header(ws2, len(headers2))
    for r in iterations:
        flags = r.get("issue_flags") or {}
        details = r.get("issue_details") or {}
        summary_parts = []
        for k in ISSUE_CATEGORIES:
            items = details.get(k) or []
            if items:
                summary_parts.append(f"{k}({len(items)}): {items[0]}")
        row = [
            r.get("iteration"),
            "PASS" if int(r.get("rc") or 0) == 0 else "FAIL",
            r.get("result_code") or "",
            r.get("result_stage") or "",
        ]
        for k in ISSUE_CATEGORIES:
            row.append("Y" if flags.get(k) else "")
        row.append("\n".join(summary_parts)[:800])
        ws2.append(row)
        rr = ws2.max_row
        fill = pass_fill if int(r.get("rc") or 0) == 0 else fail_fill
        ws2.cell(rr, 2).fill = fill
        for col in range(1, len(headers2) + 1):
            cell = ws2.cell(rr, col)
            cell.border = thin
            cell.alignment = center if col < len(headers2) else left
            # highlight Y cells
            if 5 <= col <= 4 + len(ISSUE_CATEGORIES) and cell.value == "Y":
                cell.fill = hit_fill
    autosize(ws2, [8, 8, 22, 14] + [10] * len(ISSUE_CATEGORIES) + [60])
    ws2.freeze_panes = "E2"
    ws2.auto_filter.ref = f"A1:{get_column_letter(len(headers2))}{max(1, ws2.max_row)}"

    # ---- Sheet 3: 串口CE-每轮明细 ----
    ws3 = wb.create_sheet("串口CE-每轮")
    headers3 = ["轮次", "Switch", "错误类型", *TARGET_PORTS, "端口合计"]
    ws3.append(headers3)
    style_header(ws3, len(headers3))
    for r in iterations:
        aer = r.get("aer") or {}
        for sw in sorted(aer):
            for err_type in sorted(aer[sw]):
                ports = aer[sw][err_type]
                vals = [int(ports.get(p) or 0) for p in TARGET_PORTS]
                row = [r.get("iteration"), sw, err_type, *vals, sum(vals)]
                ws3.append(row)
                rr = ws3.max_row
                for col in range(1, len(headers3) + 1):
                    cell = ws3.cell(rr, col)
                    cell.border = thin
                    cell.alignment = center if col != 3 else left
                    if col >= 4 and col <= 12 and isinstance(cell.value, int) and cell.value > 0:
                        cell.fill = hit_fill
    if ws3.max_row == 1:
        ws3.append(["(无串口 CE 数据 — 需配置 uart / 默认 aer all)", "", "", *([""] * 9), ""])
    autosize(ws3, [8, 10, 28] + [9] * 9 + [10])
    ws3.freeze_panes = "D2"
    ws3.auto_filter.ref = f"A1:{get_column_letter(len(headers3))}{max(1, ws3.max_row)}"

    # ---- Sheet 4: 串口CE-汇总 ----
    # Aggregate values across iterations per (sw, error, port)
    agg: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    for r in iterations:
        aer = r.get("aer") or {}
        for sw, errs in aer.items():
            for err_type, ports in errs.items():
                for p in TARGET_PORTS:
                    v = int(ports.get(p) or 0)
                    if v > 0:
                        agg[(sw, err_type, p)].append(v)

    ws4 = wb.create_sheet("串口CE-汇总")
    headers4 = [
        "Switch", "错误类型", "端口",
        "出现轮次", "出现率%", "最大值", "平均值",
        *BUCKET_LABELS,
    ]
    ws4.append(headers4)
    style_header(ws4, len(headers4))
    for key in sorted(agg):
        sw, err_type, port = key
        values = agg[key]
        buckets = _bucket_counts(values)
        rate = (len(values) / total * 100) if total else 0.0
        row = [
            sw, err_type, port,
            len(values), round(rate, 2),
            max(values), round(sum(values) / len(values), 1),
            *[buckets[b] for b in BUCKET_LABELS],
        ]
        ws4.append(row)
        rr = ws4.max_row
        for col in range(1, len(headers4) + 1):
            cell = ws4.cell(rr, col)
            cell.border = thin
            cell.alignment = center if col != 2 else left
    if ws4.max_row == 1:
        ws4.append(["(无)", "", "", 0, 0, 0, 0, 0, 0, 0, 0])
    autosize(ws4, [10, 28, 8, 10, 10, 10, 10] + [10] * 4)
    ws4.freeze_panes = "D2"
    ws4.auto_filter.ref = f"A1:{get_column_letter(len(headers4))}{max(1, ws4.max_row)}"

    # ---- Sheet 5: 每轮问题明细（展开） ----
    ws5 = wb.create_sheet("问题明细")
    headers5 = ["轮次", "问题类型", "详情"]
    ws5.append(headers5)
    style_header(ws5, 3)
    for r in iterations:
        details = r.get("issue_details") or {}
        for k in ISSUE_CATEGORIES:
            for msg in details.get(k) or []:
                ws5.append([r.get("iteration"), k, msg])
                rr = ws5.max_row
                for col in range(1, 4):
                    cell = ws5.cell(rr, col)
                    cell.border = thin
                    cell.alignment = center if col < 3 else left
    if ws5.max_row == 1:
        ws5.append(["", "", "(本轮次无 switchinfo 问题项)"])
    autosize(ws5, [8, 12, 80])
    ws5.freeze_panes = "A2"
    ws5.auto_filter.ref = f"A1:C{max(1, ws5.max_row)}"

    # Rx Margin：从 lane_margin/iter_*/raw 整理，判定用固件 --pass/--fail
    try:
        from .lane_margin_excel import add_rxmargin_sheets, append_rxmargin_overview_stats
        _rx = add_rxmargin_sheets(wb, log_dir, replace=True)
        append_rxmargin_overview_stats(wb, _rx)
    except Exception as exc:
        (logger or logging.getLogger(__name__)).warning(
            "[iter-report] RxMargin 专题生成失败，继续保存主报表 %s：%s", xlsx_path, exc,
        )

    wb.save(xlsx_path)
    return xlsx_path


def record_iteration(
    logger,
    log_dir: str,
    iteration: int,
    *,
    host: str | None = None,
    tag: str | None = None,
    result: dict | None = None,
    error_info: dict | None = None,
    aer_paths: list[str] | None = None,
) -> str | None:
    """Archive aer, update JSON + Excel. Returns xlsx path or None."""
    if not log_dir:
        return None
    try:
        os.makedirs(log_dir, exist_ok=True)
    except Exception as e:
        if logger:
            logger.warning(f"[iter-report] mkdir log_dir failed: {e}")
        return None

    state = load_state(log_dir)
    if host:
        state["host"] = host
    if tag:
        state["tag"] = tag

    archived = archive_aer_captures(log_dir, iteration, list(aer_paths or []))
    # Prefer archived copies; fall back to original paths still on disk.
    parse_paths = archived or list(aer_paths or [])
    aer_by_sw = collect_aer_from_paths(parse_paths)
    issues = issues_from_error_info(error_info)

    normalized = result if isinstance(result, dict) else {}
    upsert_iteration_record(
        state,
        iteration,
        result_code=normalized.get("error_code") or ("pass" if int(normalized.get("rc") or 0) == 0 else "fail"),
        result_stage=normalized.get("error_stage") or "",
        result_message=normalized.get("error_message") or "",
        rc=int(normalized.get("rc") or 0),
        issues=issues,
        aer_by_sw=aer_by_sw,
    )
    save_state(log_dir, state)

    xlsx = None
    try:
        xlsx = write_excel(log_dir, state, logger=logger)
    except Exception as e:
        if logger:
            logger.warning(f"[iter-report] write excel failed: {e}")
    if logger:
        if xlsx:
            logger.info(f"[iter-report] updated {xlsx}")
        else:
            json_path = report_paths(log_dir)["json"]
            logger.info(
                f"[iter-report] updated {json_path} "
                f"(excel skipped — install openpyxl: pip install openpyxl)"
            )
    return xlsx
