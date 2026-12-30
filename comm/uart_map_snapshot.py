# -*- coding: utf-8 -*-
"""Workflow / reboot 当次 UART↔Switch 映射快照。

规则：
  - 主机每次 reboot 后必须强制 remap 一次（tty 可能变号）。
  - 同一次 boot 内 tty 不变，后续步骤复用 ``uart_map.json``，不要二次扫口。

实现：reboot 成功后 ``invalidate_uart_map_snapshots`` 清掉旧快照；
随后 ``resolve_uart_map`` / serial_check 扫一次并 ``publish_uart_map``；
同 boot 内 ``find_uart_map_for_reuse`` / ``prefer_snapshot=True``。
"""
from __future__ import annotations

import json
import os
import shutil
from typing import Any, Dict, List, Optional, Tuple

UART_MAP_NAME = "uart_map.json"


def uart_map_usable(payload: Optional[dict]) -> bool:
    """Enough identity to skip re-probe."""
    if not isinstance(payload, dict):
        return False
    by_id = payload.get("by_switch_id") or {}
    if by_id:
        return True
    probes = payload.get("probes") or []
    return any(
        isinstance(p, dict) and p.get("ok") and p.get("port")
        for p in probes
    )


def load_uart_map(path: Optional[str]) -> Optional[dict]:
    if not path or not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("uart_map.json is not an object: %s" % path)
    return data


def save_uart_map(payload: dict, dest_dir: Optional[str], logger=None) -> Optional[str]:
    """Write payload under dest_dir/uart_map.json. Returns path or None."""
    if not dest_dir or not isinstance(payload, dict) or not uart_map_usable(payload):
        return None
    os.makedirs(dest_dir, exist_ok=True)
    path = os.path.join(dest_dir, UART_MAP_NAME)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
    except OSError as e:
        if logger:
            logger.warning("[uart-map] write %s failed: %s", path, e)
        return None
    if logger:
        logger.info("[uart-map] snapshot saved %s", path)
    return path


def workflow_uart_map_from_env() -> Optional[str]:
    wf = (os.environ.get("WORKFLOW_RUN_DIR") or "").strip()
    if not wf:
        return None
    path = os.path.join(wf, UART_MAP_NAME)
    return path if os.path.isfile(path) else None


def publish_uart_map(src: str, workflow_dir: Optional[str], logger=None) -> Optional[str]:
    """Refresh workflow uart_map.json (overwrite). Host reboot may rename tty paths."""
    dst_dir = (workflow_dir or "").strip()
    if not dst_dir or not src or not os.path.isfile(src):
        return None
    dst = os.path.join(dst_dir, UART_MAP_NAME)
    os.makedirs(dst_dir, exist_ok=True)
    if os.path.abspath(src) != os.path.abspath(dst):
        shutil.copy2(src, dst)
    if logger:
        logger.info("[uart-map] published snapshot %s", dst)
    return dst


def publish_uart_map_once(src: str, workflow_dir: Optional[str], logger=None) -> Optional[str]:
    """Compat alias: uart maps refresh every probe (see ``publish_uart_map``)."""
    return publish_uart_map(src, workflow_dir, logger=logger)


def _uart_map_paths(*extra: str) -> List[str]:
    """Local snapshot paths that must not survive a host reboot."""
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
        ap = os.path.abspath(os.path.join(wf, UART_MAP_NAME))
        if ap not in seen:
            seen.add(ap)
            out.append(ap)
    for cand in (
        os.path.join(os.getcwd(), UART_MAP_NAME),
        "/home/uart_map.json",
    ):
        ap = os.path.abspath(cand)
        if ap not in seen:
            seen.add(ap)
            out.append(ap)
    return out


def invalidate_uart_map_snapshots(logger=None, *extra_paths: str) -> List[str]:
    """Delete uart_map.json after host reboot so the next step must remap.

    Same-boot reuse is only valid after a fresh probe writes a new snapshot.
    """
    removed: List[str] = []
    for path in _uart_map_paths(*extra_paths):
        if not os.path.isfile(path):
            continue
        try:
            os.remove(path)
            removed.append(path)
        except OSError as e:
            if logger:
                logger.warning("[uart-map] invalidate %s failed: %s", path, e)
    if logger and removed:
        logger.info(
            "[uart-map] invalidated after reboot (%s); next step must remap",
            ", ".join(removed),
        )
    return removed


def find_uart_map_for_reuse(*candidates: str) -> Optional[str]:
    """First usable snapshot among explicit candidates and this-run workflow dir.

    ``/home/uart_map.json`` is not searched. Callers that just uploaded this
    boot's map pass that path explicitly.
    """
    seen = set()
    paths = list(candidates)
    env = workflow_uart_map_from_env()
    if env:
        paths.append(env)
    for p in paths:
        ap = os.path.abspath(p) if p else ""
        if not ap or ap in seen:
            continue
        seen.add(ap)
        try:
            data = load_uart_map(ap)
        except (OSError, ValueError):
            continue
        if uart_map_usable(data):
            return ap
    return None


def normalize_uart_payload(payload: Optional[dict]) -> Optional[dict]:
    """Shape a snapshot into the detail['payload'] used by flash / serial_check."""
    if not uart_map_usable(payload):
        return None
    assert isinstance(payload, dict)
    from comm.resolve_uart_map import ensure_switch_id_all
    payload = ensure_switch_id_all(dict(payload))
    by_id = dict(payload.get("by_switch_id") or {})
    out = {
        "by_switch_id": by_id,
        "by_switch_id_all": dict(payload.get("by_switch_id_all") or {}),
        "by_sn": dict(payload.get("by_sn") or {}),
        "by_mep_bdf": dict(payload.get("by_mep_bdf") or {}),
        "inventory": list(payload.get("inventory") or []),
        "active_boards": list(payload.get("active_boards") or []),
        "probes": [
            {
                k: p.get(k)
                for k in ("port", "ok", "switch_id", "sn", "fw", "mep_bdf", "error")
            }
            for p in (payload.get("probes") or [])
            if isinstance(p, dict)
        ],
        "uart_sw0": payload.get("uart_sw0"),
        "uart_sw1": payload.get("uart_sw1"),
        "uart_sw2": payload.get("uart_sw2"),
        "uart_sw3": payload.get("uart_sw3"),
    }
    try:
        from comm.resolve_uart_map import expand_uart_slots, active_uart_boards
        mapped = expand_uart_slots(out, max_slots=4)
        boards = active_uart_boards(out, out.get("inventory"))
        if boards:
            out["active_boards"] = [{"uart": u, "board": b} for u, b in boards]
        for i, port in enumerate(mapped):
            out["uart_sw%d" % i] = port
    except Exception:
        mapped = [
            out.get("uart_sw%d" % i) or by_id.get(str(i)) for i in range(4)
        ]
    out["_mapped_slots"] = mapped
    return out


def slots_from_uart_payload(
    payload: Optional[dict],
    configured: Optional[List[Optional[str]]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], dict]:
    """Return (uart0..uart3, detail) from a reusable snapshot payload."""
    configured = list(configured or [None, None, None, None])
    while len(configured) < 4:
        configured.append(None)
    norm = normalize_uart_payload(payload)
    if not norm:
        detail = {"fallback": True, "skipped": "uart_map_unusable"}
        return configured[0], configured[1], configured[2], configured[3], detail
    mapped = list(norm.pop("_mapped_slots", None) or [None, None, None, None])
    while len(mapped) < 4:
        mapped.append(None)
    news = [mapped[i] or configured[i] for i in range(4)]
    detail: Dict[str, Any] = {
        "payload": norm,
        "active_boards": norm.get("active_boards") or [],
        "reused": True,
    }
    return news[0], news[1], news[2], news[3], detail
