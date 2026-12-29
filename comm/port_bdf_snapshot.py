#!/usr/bin/env python3
"""Workflow-scoped Switch / station / port / BDF identity.

Collected once per workflow (with the switchinfo baseline). Later steps copy
this file and look up ports. Link state, speed and width stay live.
"""
from __future__ import annotations

import json
import os
import shutil
from typing import Any, Dict, List, Optional

PORT_BDF_NAME = "port_bdf.json"
_ANNOTATE = None


def _lt_his_annotate():
    """Load lt_loop's annotate_lt_his_fields without putting that tree on sys.path."""
    global _ANNOTATE
    if _ANNOTATE is not None:
        return _ANNOTATE
    import importlib.util
    path = os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "lt_stress", "lt_loop_test", "core", "switch_serial.py",
    ))
    spec = importlib.util.spec_from_file_location("lt_his_switch_serial", path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load %s" % path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _ANNOTATE = mod.annotate_lt_his_fields
    return _ANNOTATE


def workflow_port_bdf_path(workflow_dir: Optional[str]) -> Optional[str]:
    wf = (workflow_dir or "").strip()
    if not wf:
        return None
    return os.path.join(wf, PORT_BDF_NAME)


def workflow_port_bdf_from_env() -> Optional[str]:
    wf = (os.environ.get("WORKFLOW_RUN_DIR") or "").strip()
    path = workflow_port_bdf_path(wf)
    if path and os.path.isfile(path):
        return path
    return None


def load_port_bdf(path: Optional[str]) -> Optional[dict]:
    if not path or not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("port_bdf.json is not an object: %s" % path)
    return data


def _norm_bdf(text: Any) -> str:
    s = str(text or "").strip().lower()
    if not s:
        return ""
    if s.count(":") == 1:
        s = "0000:" + s
    return s


def snapshot_identity_bdfs(payload: Optional[dict]) -> List[str]:
    """BDFs recorded in a port_bdf snapshot. Empty if the snapshot has none."""
    out: List[str] = []
    seen = set()

    def add(value: Any) -> None:
        bdf = _norm_bdf(value)
        if bdf and bdf not in seen:
            seen.add(bdf)
            out.append(bdf)

    if not isinstance(payload, dict):
        return out
    for item in payload.get("maps") or []:
        if not isinstance(item, dict):
            continue
        add(item.get("bdf"))
        for port in item.get("ports") or []:
            if not isinstance(port, dict):
                continue
            add(port.get("bdf"))
            for child in port.get("downstream") or []:
                if isinstance(child, dict):
                    add(child.get("bdf"))
    for sw in payload.get("switches") or []:
        if isinstance(sw, dict):
            add(sw.get("mep_bdf") or sw.get("bdf") or sw.get("pci_addr"))
    return out


def live_pci_bdfs() -> Optional[set]:
    """Current ``lspci -D`` BDFs. None if lspci cannot be read."""
    try:
        import subprocess
        cp = subprocess.run(
            ["lspci", "-D"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except Exception:
        return None
    if cp.returncode != 0:
        return None
    found = set()
    for line in (cp.stdout or "").splitlines():
        token = line.strip().split(None, 1)[0] if line.strip() else ""
        bdf = _norm_bdf(token)
        if bdf:
            found.add(bdf)
    return found


def port_bdf_matches_live(payload: Optional[dict], live: Optional[set] = None) -> bool:
    """True when snapshot BDFs are still present, or live lspci cannot be read.

    An empty live set is a successful read with no devices, so recorded BDFs
    that are gone count as a mismatch and the caller should rebuild.
    """
    want = snapshot_identity_bdfs(payload)
    if not want:
        return True
    if live is None:
        live = live_pci_bdfs()
    if live is None:
        return True
    return all(bdf in live for bdf in want)


def port_bdf_usable(payload: Optional[dict]) -> bool:
    """Enough maps[] to skip rebuilding Port↔BDF."""
    if not isinstance(payload, dict):
        return False
    maps = payload.get("maps") or []
    return any(isinstance(item, dict) for item in maps)


def find_port_bdf_for_reuse(*candidates: str) -> Optional[str]:
    """First usable snapshot among explicit candidates and this-run workflow dir.

    ``/home/port_bdf.json`` is not searched. A leftover there belongs to an
    earlier run; standalone callers clear it and rebuild.
    """
    seen = set()
    paths = list(candidates)
    env = workflow_port_bdf_from_env()
    if env:
        paths.append(env)
    for p in paths:
        ap = os.path.abspath(p) if p else ""
        if not ap or ap in seen:
            continue
        seen.add(ap)
        try:
            data = load_port_bdf(ap)
        except (OSError, ValueError):
            continue
        if port_bdf_usable(data):
            return ap
    return None


def annotate_port_bdf(payload: Optional[dict]) -> Optional[dict]:
    """Stamp lt_his station/id/modulus on each switch.

    Same rule as lt_loop: one station may hold 4 ports (modulus 4) or 8
    (modulus 8). The modulus is inferred from the full port list, not from
    whichever links happen to be UP.
    """
    if not isinstance(payload, dict):
        return payload
    annotate = _lt_his_annotate()
    for item in payload.get("maps") or []:
        if not isinstance(item, dict):
            continue
        ports = [p for p in (item.get("ports") or []) if isinstance(p, dict)]
        if not ports:
            continue
        item["ports"] = ports
        item["lt_his_modulus"] = int(annotate(ports))
    return payload


def publish_port_bdf_once(src: str, workflow_dir: Optional[str], logger=None) -> Optional[str]:
    """Copy the first successful map to the workflow root. Later copies do not replace it."""
    dst = workflow_port_bdf_path(workflow_dir)
    if not dst or not src or not os.path.isfile(src):
        return None
    if os.path.isfile(dst):
        if logger:
            logger.info("[switch] keep existing port↔bdf snapshot %s", dst)
        return dst
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    if os.path.abspath(src) != os.path.abspath(dst):
        shutil.copy2(src, dst)
    if logger:
        logger.info("[switch] published port↔bdf snapshot %s", dst)
    return dst


def install_port_bdf(src: str, dest_dir: Optional[str], logger=None) -> Optional[str]:
    """Copy the workflow snapshot into a step log directory."""
    if not src or not os.path.isfile(src) or not dest_dir:
        return None
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, PORT_BDF_NAME)
    if os.path.abspath(src) != os.path.abspath(dest):
        shutil.copy2(src, dest)
        if logger:
            logger.info("[switch] port↔bdf snapshot -> %s", dest)
    return dest


def ports_for_switch(payload: Optional[dict], switch_index: int) -> Optional[List[dict]]:
    """Identity rows for one diagnostics switch index. None if this snapshot has no such switch."""
    if not isinstance(payload, dict):
        return None
    want = int(switch_index)
    for item in payload.get("maps") or []:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("switch_index"))
        except (TypeError, ValueError):
            continue
        if idx == want:
            ports = item.get("ports") or []
            return [p for p in ports if isinstance(p, dict)]
    return None


def overlay_live_link(identity_ports: List[dict], live_ports: List[dict]) -> List[Dict[str, str]]:
    """Merge snapshot identity with a fresh ``port all``.

    - Known ports: station/port from snapshot; speed/state from live.
      Live ``F-USP``/``F-DSP`` overrides snapshot type (crosslink fabric).
    - Live-only ports (e.g. fabric after crosslink): append with live fields.
      Init-time port_bdf often lacks these; without append they never appear.

    A snapshot port missing from live gets an empty state so UP-gated callers skip it.
    """
    live_by: Dict[int, dict] = {}
    for row in live_ports or []:
        try:
            live_by[int(row.get("port"))] = row
        except (TypeError, ValueError):
            continue
    out: List[Dict[str, str]] = []
    seen = set()
    for row in identity_ports or []:
        try:
            port_n = int(row.get("port"))
        except (TypeError, ValueError):
            continue
        seen.add(port_n)
        live = live_by.get(port_n) or {}
        stn = row.get("stn")
        snap_type = str(row.get("type") or "")
        live_type = str(live.get("type") or "")
        # Crosslink 后类型会变成 F-USP/F-DSP；以现场为准。
        use_type = live_type if live_type.upper().startswith("F-") else snap_type
        if not use_type:
            use_type = live_type or snap_type
        out.append({
            "stn": "" if stn is None else str(stn),
            "port": str(port_n),
            "type": use_type,
            "speed": str(live.get("speed") or ""),
            "pbus": str(live.get("pbus") or ""),
            "state": str(live.get("state") or ""),
        })
    for port_n in sorted(live_by.keys()):
        if port_n in seen:
            continue
        live = live_by[port_n]
        stn = live.get("stn")
        out.append({
            "stn": "" if stn is None else str(stn),
            "port": str(port_n),
            "type": str(live.get("type") or ""),
            "speed": str(live.get("speed") or ""),
            "pbus": str(live.get("pbus") or ""),
            "state": str(live.get("state") or ""),
        })
    return out
