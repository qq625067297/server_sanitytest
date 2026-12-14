#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Switch 端口/总线文本解析（从 ``core/switch_diag.py`` 抽出）。

纯字符串处理，无 subprocess / 文件副作用：
  - ``_norm_bus_hex`` / ``normalize_bdf``：bus / BDF 归一化
  - ``parse_port_all`` / ``parse_port_detail``：``diagnostics port all|N`` 输出解析
  - ``match_bridge``：diagnostics Prim/Sec == bridge bus regs 匹配
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional

__all__ = [
    "_norm_bus_hex",
    "normalize_bdf",
    "parse_port_all",
    "parse_port_detail",
    "match_bridge",
]


def _norm_bus_hex(v: str) -> str:
    v = (v or "").strip().lower().replace("0x", "")
    if not v or v == "-":
        return ""
    return "%02x" % int(v, 16)


def normalize_bdf(bdf: str) -> str:
    s = (bdf or "").strip().lower()
    if not s:
        return ""
    if s.count(":") == 1:
        s = "0000:" + s
    return s


def parse_port_all(text: str) -> List[Dict[str, str]]:
    """Parse ``diagnostics -i N port all`` table rows.

    Stop at the trailing ``Host Ports`` / ``Ports`` section. Separator lines
    like ``-----`` must be *skipped*, not treated as end-of-table — otherwise
    a dashed underline under the header yields zero ports and LTSSM 未映射.
    """
    ports: List[Dict[str, str]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("Stn") or s.startswith("Type:"):
            continue
        # footer sections (not dashed underlines)
        if s.startswith("Host Ports") or s == "Ports" or s.startswith("Ports "):
            break
        # table rules / pure dash lines
        if set(s) <= {"-", "=", " "} or s.startswith("---"):
            continue
        parts = s.split()
        if len(parts) < 8 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        ports.append(
            {
                "stn": parts[0],
                "port": parts[1],
                "type": parts[2],
                "pbus": parts[-2].lower(),
                "state": parts[-1],
            }
        )
    return ports


def parse_port_detail(text: str) -> Dict[str, str]:
    info: Dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip()
        if key == "Port Number":
            info["port"] = val
        elif key == "Station Number":
            info["stn"] = val
        elif key == "Port Type":
            info["type"] = val
        elif key == "Link Status":
            info["state"] = val
        elif key == "Link Speed":
            info["speed"] = val
        elif key == "Link Width":
            info["width"] = val
        elif key == "Primary Bus Number":
            info["primary_bus"] = val.lower().replace("0x", "")
        elif key == "Bus Configuration":
            m = re.search(
                r"Secondary Bus\s+(0x)?([0-9a-fA-F]+)\s+to\s+Subordinate Bus\s+(0x)?([0-9a-fA-F]+)",
                val,
                re.I,
            )
            if m:
                info["secondary_bus"] = m.group(2).lower()
                info["subordinate_bus"] = m.group(4).lower()
        elif key == "Phys Slot Number":
            info["phys_slot"] = val.split()[0]
        elif key == "USP Port Number":
            info["usp_port"] = val.split()[0]
    return info


def match_bridge(
    bridges: List[Dict[str, str]], primary: str, secondary: str
) -> Optional[Dict[str, str]]:
    prim = _norm_bus_hex(primary)
    sec = _norm_bus_hex(secondary)
    if not prim or not sec:
        return None
    hits = [b for b in bridges if b["primary_bus"] == prim and b["secondary_bus"] == sec]
    if not hits:
        return None
    for b in hits:
        if b["bdf"].split(":")[1] == prim:
            return b
    return hits[0]
