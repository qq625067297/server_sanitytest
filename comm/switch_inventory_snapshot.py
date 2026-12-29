# -*- coding: utf-8 -*-
"""Workflow 当次 diagnostics --list 快照（复用，避免重复 --list）。

板级身份（Index/SID/SN/PCI）不随主机 reboot 变号；**不要**在 reboot 后清掉。
仅 uart_map 因 tty 可能变号需强制 remap。同 workflow 内后续步骤复用即可。
"""
from __future__ import annotations

import json
import os
import shutil
from typing import Any, Dict, List, Optional

INVENTORY_NAME = "switch_inventory.json"


def inventory_usable(payload: Optional[dict]) -> bool:
    if not isinstance(payload, dict):
        return False
    rows = payload.get("switches") or []
    return any(isinstance(r, dict) and r.get("index") is not None for r in rows)


def load_inventory(path: Optional[str]) -> Optional[dict]:
    if not path or not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("switch_inventory.json is not an object: %s" % path)
    return data


def rows_from_inventory(payload: Optional[dict]) -> List[dict]:
    if not inventory_usable(payload):
        return []
    assert isinstance(payload, dict)
    return [r for r in (payload.get("switches") or []) if isinstance(r, dict)]


def save_inventory(
    payload: dict, dest_dir: Optional[str], logger=None,
) -> Optional[str]:
    if not dest_dir or not inventory_usable(payload):
        return None
    os.makedirs(dest_dir, exist_ok=True)
    path = os.path.join(dest_dir, INVENTORY_NAME)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
    except OSError as e:
        if logger:
            logger.warning("[switch] inventory write %s failed: %s", path, e)
        return None
    if logger:
        logger.info("[switch] inventory snapshot saved %s", path)
    return path


def workflow_inventory_from_env() -> Optional[str]:
    wf = (os.environ.get("WORKFLOW_RUN_DIR") or "").strip()
    if not wf:
        return None
    path = os.path.join(wf, INVENTORY_NAME)
    return path if os.path.isfile(path) else None


def publish_inventory(src: str, workflow_dir: Optional[str], logger=None) -> Optional[str]:
    """Refresh workflow switch_inventory.json (overwrite after each successful collect)."""
    dst_dir = (workflow_dir or "").strip()
    if not dst_dir or not src or not os.path.isfile(src):
        return None
    dst = os.path.join(dst_dir, INVENTORY_NAME)
    os.makedirs(dst_dir, exist_ok=True)
    if os.path.abspath(src) != os.path.abspath(dst):
        shutil.copy2(src, dst)
    if logger:
        logger.info("[switch] published inventory snapshot %s", dst)
    return dst


def install_inventory(src: str, dest_dir: Optional[str], logger=None) -> Optional[str]:
    if not src or not os.path.isfile(src) or not dest_dir:
        return None
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, INVENTORY_NAME)
    if os.path.abspath(src) != os.path.abspath(dest):
        shutil.copy2(src, dest)
        if logger:
            logger.info("[switch] inventory snapshot -> %s", dest)
    return dest


def _inventory_paths(*extra: str) -> List[str]:
    seen = set()
    out: List[str] = []
    for p in extra:
        ap = os.path.abspath(p) if p else ""
        if not ap or ap in seen:
            continue
        seen.add(ap)
        out.append(ap)
    wf = (os.environ.get("WORKFLOW_RUN_DIR") or "").strip()
    if wf:
        ap = os.path.abspath(os.path.join(wf, INVENTORY_NAME))
        if ap not in seen:
            seen.add(ap)
            out.append(ap)
    for cand in (
        os.path.join(os.getcwd(), INVENTORY_NAME),
        "/home/switch_inventory.json",
    ):
        ap = os.path.abspath(cand)
        if ap not in seen:
            seen.add(ap)
            out.append(ap)
    return out


def invalidate_inventory_snapshots(logger=None, *extra_paths: str) -> List[str]:
    removed: List[str] = []
    for path in _inventory_paths(*extra_paths):
        if not os.path.isfile(path):
            continue
        try:
            os.remove(path)
            removed.append(path)
        except OSError as e:
            if logger:
                logger.warning("[switch] inventory invalidate %s failed: %s", path, e)
    if logger and removed:
        logger.info(
            "[switch] inventory invalidated after reboot (%s); next step must --list",
            ", ".join(removed),
        )
    return removed


def find_inventory_for_reuse(*candidates: str) -> Optional[str]:
    """First usable snapshot among explicit candidates and this-run workflow dir.

    ``/home/switch_inventory.json`` is not searched unless the caller passes it.
    """
    seen = set()
    paths = list(candidates)
    env = workflow_inventory_from_env()
    if env:
        paths.append(env)
    for p in paths:
        ap = os.path.abspath(p) if p else ""
        if not ap or ap in seen:
            continue
        seen.add(ap)
        try:
            data = load_inventory(ap)
        except (OSError, ValueError):
            continue
        if inventory_usable(data):
            return ap
    return None


def build_inventory_payload(
    rows: List[dict],
    *,
    host: str = "",
    diag_tools: Any = "",
) -> Dict[str, Any]:
    return {
        "host": host or "",
        "diag_tools": diag_tools or "",
        "switches": list(rows or []),
    }


def rows_as_lt_list(rows: Optional[List[dict]]) -> List[Dict[str, str]]:
    """Normalize reboot/flash inventory rows to lt_loop list_switches shape."""
    out: List[Dict[str, str]] = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        idx = r.get("index")
        if idx is None:
            continue
        pci = str(r.get("mep_bdf") or r.get("pci_addr") or "").lower()
        out.append({
            "index": str(idx),
            "name": str(r.get("name") or ""),
            "switch_id": str(r.get("switch_id") or ""),
            "sn": str(r.get("sn") or ""),
            "fw": str(r.get("fw") or r.get("fw_version") or ""),
            "nvme": str(r.get("nvme") or r.get("nvme_name") or ""),
            "mep_bdf": pci,
            "type": str(r.get("type") or ""),
        })
    return out
