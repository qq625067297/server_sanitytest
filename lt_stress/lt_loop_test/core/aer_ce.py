#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AER Correctable Error (CE) 快照与对比。

测试前采集宿主机 ``aer_dev_correctable`` + 串口 ``aer all``；
每个 Type 测完再采一次对比。有新增只 WARNING/落盘，**不作判定**。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .pcie_types import _normalize_pci_bdf, sysfs_exists_timed, sysfs_read_text_timed
from .switch_serial import SwitchSerial, normalize_uart_text

# 宿主机 sysfs 计数器名（与 aer_dev_correctable 一致）
_HOST_CE_KEYS = (
    "RxErr", "BadTLP", "BadDLLP", "Rollover", "Timeout",
    "NonFatalErr", "CorrIntErr", "HeaderOF", "TOTAL_ERR_COR",
)

# 串口 aer all 输出里关心的 CE 相关关键字（行级 diff）
_UART_CE_LINE_RE = re.compile(
    r"(RxErr|BadTLP|BadDLLP|Rollover|Timeout|Corr|Correctable|CE\b|：RxErr|：Bad)",
    re.IGNORECASE,
)


def _read_sysfs_aer_correctable(bdf: str) -> Optional[Dict[str, int]]:
    nb = _normalize_pci_bdf(bdf)
    path = f"/sys/bus/pci/devices/{nb}/aer_dev_correctable"
    try:
        if not sysfs_exists_timed(path, timeout_s=5.0):
            return None
        text = sysfs_read_text_timed(path, timeout_s=5.0, max_bytes=4096)
    except TimeoutError:
        raise
    except Exception:
        return None
    out: Dict[str, int] = {}
    for line in str(text or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] in _HOST_CE_KEYS:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                continue
    return out or None


def _read_setpci_cesta(bdf: str) -> Optional[str]:
    """可选：ECAP_AER+0x10 CESta 原始 hex（粘滞位，仅记录）。"""
    nb = _normalize_pci_bdf(bdf)
    try:
        import subprocess
        p = subprocess.run(
            ["setpci", "-s", nb, "ECAP_AER+0x10.l"],
            capture_output=True, text=True, timeout=5.0, check=False,
        )
        if p.returncode != 0:
            return None
        return (p.stdout or "").strip() or None
    except Exception:
        return None


def collect_host_aer_ce(bdfs: List[str]) -> Dict[str, Dict[str, Any]]:
    """按 BDF 采集宿主机 AER CE（优先 sysfs 计数器）。"""
    host: Dict[str, Dict[str, Any]] = {}
    seen = set()
    for bdf in bdfs:
        nb = _normalize_pci_bdf(bdf or "")
        if not nb or nb in seen:
            continue
        seen.add(nb)
        counters = _read_sysfs_aer_correctable(nb)
        if counters is None:
            continue
        entry: Dict[str, Any] = {"counters": counters}
        cesta = _read_setpci_cesta(nb)
        if cesta is not None:
            entry["cesta"] = cesta
        host[nb] = entry
    return host


def expand_aer_bdfs(root_bdfs: List[str], testers: Optional[Dict] = None) -> List[str]:
    """受测口 + 下游 EP（有 aer_dev_correctable 的才会真正采到）。"""
    out: List[str] = []
    seen = set()
    for root in root_bdfs or []:
        nb = _normalize_pci_bdf(root or "")
        if not nb or nb in seen:
            continue
        seen.add(nb)
        out.append(nb)
        device = None
        if testers and root in testers and getattr(testers[root], "device", None):
            device = testers[root].device
        elif testers:
            for t in testers.values():
                if getattr(t, "device", None) and _normalize_pci_bdf(t.device.bdf) == nb:
                    device = t.device
                    break
        if device is None:
            continue
        try:
            for ep in device.list_endpoint_descendants(nb) or []:
                eb = _normalize_pci_bdf(ep)
                if eb and eb not in seen:
                    seen.add(eb)
                    out.append(eb)
        except Exception:
            continue
    return out


def collect_uart_aer_all(serial: Optional[SwitchSerial]) -> Dict[str, str]:
    """对各已映射 tty 发 ``aer all``，返回 {tty: 文本}。"""
    if serial is None or not getattr(serial, "enabled", False):
        return {}
    devices: List[str] = []
    mapped = getattr(serial, "mapped_ports", None)
    if callable(mapped):
        try:
            devices = [str(t).strip() for t in (mapped() or []) if str(t).strip()]
        except Exception:
            devices = []
    if not devices:
        by = getattr(serial, "by_switch_id", None) or {}
        for tty in by.values():
            t = str(tty or "").strip()
            if t and t not in devices:
                devices.append(t)
        port = str(getattr(serial, "port", "") or "").strip()
        if port and port.lower() != "auto" and port not in devices:
            devices.append(port)
    if not devices:
        # 未建映射时扫一遍候选
        try:
            from .switch_serial import list_uart_candidates
            devices = list_uart_candidates()
        except Exception:
            devices = []
    out: Dict[str, str] = {}
    for tty in devices:
        try:
            text = serial.sersend("aer all", device=tty)
            out[tty] = normalize_uart_text(text or "")
        except Exception as e:
            out[tty] = f"<<UART aer all failed: {e}>>"
    return out


def take_snapshot(
    bdfs: List[str],
    *,
    serial: Optional[SwitchSerial] = None,
    testers: Optional[Dict] = None,
    tag: str = "",
) -> Dict[str, Any]:
    roots = expand_aer_bdfs(bdfs, testers)
    return {
        "tag": tag,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "epoch": time.time(),
        "host": collect_host_aer_ce(roots),
        "uart": collect_uart_aer_all(serial),
    }


def diff_host_ce(
    before: Dict[str, Dict[str, Any]],
    after: Dict[str, Dict[str, Any]],
    gaps: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """返回宿主机 CE 计数新增项。"""
    news: List[Dict[str, Any]] = []
    bdfs = sorted(set(before.keys()) | set(after.keys()))
    if not bdfs and gaps is not None:
        gaps.append({"reason": "no_host_samples"})
    for bdf in bdfs:
        b = (before.get(bdf) or {}).get("counters") or {}
        a = (after.get(bdf) or {}).get("counters") or {}
        for key in _HOST_CE_KEYS:
            if key not in b and key not in a:
                continue
            bv, av = b.get(key), a.get(key)
            if bv is None or av is None or av < bv:
                if gaps is not None:
                    reason = "missing_sample" if bv is None or av is None else "counter_decreased"
                    gaps.append({"bdf": bdf, "field": key, "before": bv, "after": av, "reason": reason})
                continue
            if av > bv:
                news.append({
                    "bdf": bdf,
                    "field": key,
                    "before": bv,
                    "after": av,
                    "delta": av - bv,
                })
    return news


def _uart_ce_lines(text: str) -> List[str]:
    lines = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if _UART_CE_LINE_RE.search(s):
            lines.append(s)
    return lines


def diff_uart_ce(
    before: Dict[str, str],
    after: Dict[str, str],
) -> List[Dict[str, Any]]:
    """串口 aer all：对 CE 相关行做集合差（新增行）。"""
    news: List[Dict[str, Any]] = []
    ttys = sorted(set(before.keys()) | set(after.keys()))
    for tty in ttys:
        bl = set(_uart_ce_lines(before.get(tty) or ""))
        al = set(_uart_ce_lines(after.get(tty) or ""))
        added = sorted(al - bl)
        if added:
            news.append({"tty": tty, "new_lines": added})
        # 若过滤后无关键字行，但全文变化较大，记一条摘要
        elif (after.get(tty) or "") != (before.get(tty) or ""):
            bt = (before.get(tty) or "").strip()
            at = (after.get(tty) or "").strip()
            if at and at != bt and "failed" not in at.lower():
                # 无明确 CE 关键字时不报新增，避免噪声
                pass
    return news


def compare_snapshots(
    before: Dict[str, Any],
    after: Dict[str, Any],
) -> Dict[str, Any]:
    gaps = []
    host_new = diff_host_ce(before.get("host") or {}, after.get("host") or {}, gaps)
    uart_new = diff_uart_ce(before.get("uart") or {}, after.get("uart") or {})
    return {
        "from_tag": before.get("tag"),
        "to_tag": after.get("tag"),
        "from_ts": before.get("ts"),
        "to_ts": after.get("ts"),
        "host_new_ce": host_new,
        "host_uncomparable": gaps,
        "uart_new_ce": uart_new,
        "has_new": bool(host_new or uart_new),
    }


def log_compare(
    logger: logging.Logger,
    label: str,
    diff: Dict[str, Any],
) -> None:
    """有新增只 WARNING；无新增 INFO。不作 fail。"""
    host_new = diff.get("host_new_ce") or []
    uart_new = diff.get("uart_new_ce") or []
    gaps = diff.get("host_uncomparable") or []
    if gaps:
        logger.warning("AER CE 对比 [%s]: 宿主机计数不可比较 %s 项，见 diffs.jsonl", label, len(gaps))
        if not host_new and not uart_new:
            return
    if not host_new and not uart_new:
        logger.info("AER CE 对比 [%s]: 无新增 CE（仅提示，不作判定）", label)
        return
    logger.warning("AER CE 对比 [%s]: 发现新增 CE（仅提示，不作判定）", label)
    for item in host_new:
        logger.warning(
            "  宿主机 CE↑ bdf=%s %s %s -> %s (+%s)",
            item["bdf"], item["field"], item["before"], item["after"], item["delta"],
        )
    for item in uart_new:
        logger.warning("  串口 aer all 新增 CE 行 tty=%s:", item.get("tty"))
        for line in (item.get("new_lines") or [])[:20]:
            logger.warning("    %s", line)


def save_snapshot(log_dir: str, snap: Dict[str, Any], filename: str = "") -> Path:
    root = Path(str(log_dir))
    aer_dir = root / "aer_ce"
    aer_dir.mkdir(parents=True, exist_ok=True)
    name = filename or ("snap_%s.json" % (snap.get("tag") or "anon"))
    path = aer_dir / name
    path.write_text(json.dumps(snap, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def append_diff_record(log_dir: str, diff: Dict[str, Any]) -> Path:
    root = Path(str(log_dir))
    aer_dir = root / "aer_ce"
    aer_dir.mkdir(parents=True, exist_ok=True)
    path = aer_dir / "diffs.jsonl"
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(diff, ensure_ascii=False) + "\n")
    return path
