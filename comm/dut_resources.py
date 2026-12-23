# -*- coding: utf-8 -*-
"""Per-DUT resource inventory for strict switch burn-in.

Auto companion runs ignore this file. ``companion=require`` loads the DUT
entry and treats listed raw disks and traffic NICs as the only authorized
devices.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional


def inventory_candidates(explicit: str = "") -> list:
    """Auto-search paths. An explicit path is never mixed into this list."""
    if str(explicit or "").strip():
        return [str(explicit).strip()]
    out = []
    for path in (
        os.environ.get("DUT_RESOURCE_INVENTORY") or "",
        os.path.join(os.environ.get("WORKFLOW_RUN_DIR") or "", "dut_resources.yaml"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "config", "dut_resources.yaml"),
    ):
        text = str(path or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _read_inventory(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        raw = fh.read()
    if path.endswith(".json"):
        data = json.loads(raw)
    else:
        import yaml
        data = yaml.safe_load(raw)
    if not isinstance(data, dict):
        raise ValueError("DUT 资源清单格式无效: %s" % path)
    data = dict(data)
    data["_path"] = path
    return data


def load_inventory(explicit: str = "") -> Dict[str, Any]:
    explicit = str(explicit or "").strip()
    if explicit:
        if not os.path.isfile(explicit):
            raise FileNotFoundError("指定的 DUT 资源清单不存在: %s" % explicit)
        return _read_inventory(explicit)
    for path in inventory_candidates():
        if not os.path.isfile(path):
            continue
        return _read_inventory(path)
    return {}


def host_resources(host: str, explicit: str = "") -> Optional[dict]:
    """Return the inventory entry for ``host``, or None when absent."""
    data = load_inventory(explicit)
    if not data:
        return None
    hosts = data.get("hosts") if isinstance(data.get("hosts"), dict) else data
    key = str(host or "").strip()
    if not key or not isinstance(hosts, dict):
        return None
    entry = hosts.get(key)
    if entry is None and key.count(":") == 0:
        entry = hosts.get(key.split("%")[0])
    if not isinstance(entry, dict):
        return None
    out = dict(entry)
    out["_path"] = data.get("_path") or ""
    out["_host"] = key
    return out
