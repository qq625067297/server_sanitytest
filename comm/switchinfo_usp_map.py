# -*- coding: utf-8 -*-
"""USP BDF → diagnostics switch_index（双上行两 USP 同属一片 SW）。

``switchinfo.get_switch_info`` 旧逻辑用 USP 序号当 switchid，双上行会把 1 片
计成 2 个 sw，进而 ``diagnostics -i N fwlog`` 访问到不存在的 Index。

有 ``port_bdf.json``（maps[].ports 里 type=USP）时按 diagnostics Index 归并；
无表时保持「一 USP 一号」旧行为（单上行不回归）。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Iterable, List, Optional, Set

__all__ = [
    "normalize_bdf",
    "usp_bdf_to_switch_index",
    "load_usp_switch_map",
    "remap_switchinfo_switchids",
    "diag_indices_for_fwlog",
]


def normalize_bdf(bdf: Any) -> str:
    s = str(bdf or "").strip().lower()
    if not s:
        return ""
    if s.count(":") == 1:
        s = "0000:" + s
    return s


def usp_bdf_to_switch_index(payload: Optional[dict]) -> Dict[str, int]:
    """Build ``{usp_bdf: switch_index}`` from port↔bdf maps."""
    out: Dict[str, int] = {}
    if not isinstance(payload, dict):
        return out
    for m in payload.get("maps") or []:
        if not isinstance(m, dict):
            continue
        try:
            idx = int(m.get("switch_index"))
        except (TypeError, ValueError):
            continue
        for p in m.get("ports") or []:
            if not isinstance(p, dict):
                continue
            if str(p.get("type") or "").upper() != "USP":
                continue
            bdf = normalize_bdf(p.get("bdf"))
            if bdf:
                out[bdf] = idx
    return out


def load_usp_switch_map(
    path: str = "",
    *,
    env_key: str = "PORT_BDF_JSON",
) -> Dict[str, int]:
    """Load USP→Index map from path / env / this-run ``/home/port_bdf.json``.

    Callers clear leftover ``/home/port_bdf.json`` before a standalone collect,
    so this fallback only sees the map uploaded for the current run.
    """
    candidates: List[str] = []
    if path:
        candidates.append(path)
    env = str(os.environ.get(env_key) or "").strip()
    if env:
        candidates.append(env)
    candidates.append("/home/port_bdf.json")
    seen: Set[str] = set()
    for p in candidates:
        ap = os.path.abspath(p) if p else ""
        if not ap or ap in seen:
            continue
        seen.add(ap)
        if not os.path.isfile(ap):
            continue
        try:
            with open(ap, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError, TypeError):
            continue
        mapping = usp_bdf_to_switch_index(payload)
        if mapping:
            return mapping
    return {}


def remap_switchinfo_switchids(
    records: Iterable[dict],
    usp_to_idx: Dict[str, int],
) -> List[dict]:
    """Rewrite ``switchid`` on records so dual-USP chips share diagnostics Index.

    Old USP-ordinal ids are mapped via USP rows; DSP/EP/RP inherit via old id.
    """
    rows = [r for r in (records or []) if isinstance(r, dict)]
    if not usp_to_idx:
        return rows
    old_to_new: Dict[Any, int] = {}
    for r in rows:
        if str(r.get("type") or "").upper() != "USP":
            continue
        bdf = normalize_bdf(r.get("device_bdf") or r.get("bdf"))
        if bdf not in usp_to_idx:
            continue
        oid = r.get("switchid")
        if oid is None:
            continue
        old_to_new[oid] = int(usp_to_idx[bdf])
        try:
            old_to_new[int(oid)] = int(usp_to_idx[bdf])
        except (TypeError, ValueError):
            pass
    if not old_to_new:
        return rows
    for r in rows:
        oid = r.get("switchid")
        if oid in old_to_new:
            r["switchid"] = old_to_new[oid]
        else:
            try:
                if int(oid) in old_to_new:
                    r["switchid"] = old_to_new[int(oid)]
            except (TypeError, ValueError):
                pass
    return rows


def diag_indices_for_fwlog(
    *,
    message_switches: Iterable[int],
    port_targets: Iterable[dict],
    payload: Optional[dict],
) -> List[int]:
    """Diagnostics ``-i`` list for fwlog: prefer port_bdf indices, never ghost USP ordinals."""
    indices: Set[int] = set()
    for t in port_targets or []:
        try:
            indices.add(int(t["switch_index"]))
        except (KeyError, TypeError, ValueError):
            continue
    known: Set[int] = set()
    if isinstance(payload, dict):
        for m in payload.get("maps") or []:
            try:
                known.add(int(m.get("switch_index")))
            except (TypeError, ValueError):
                continue
        if not known and payload.get("indices") is not None:
            for i in payload.get("indices") or []:
                try:
                    known.add(int(i))
                except (TypeError, ValueError):
                    continue
    msg = {int(s) for s in (message_switches or [])}
    if known:
        # Keep only real diagnostics indices (drop dual-uplink USP ordinals 4..)
        indices |= msg & known
        if not indices:
            indices = set(known) & msg if msg else set(known)
    elif not indices:
        indices = set(msg)
    return sorted(indices)
