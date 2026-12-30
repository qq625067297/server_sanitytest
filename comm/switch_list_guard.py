# -*- coding: utf-8 -*-
"""Reject a short or renumbered ``diagnostics --list`` while switch MEPs are live.

``--list`` can omit a switch and renumber the remaining one as index 0. Callers
must not treat that partial table as the switch identity.
"""
from __future__ import annotations

import os
import time
from typing import Callable, Dict, Iterable, List, Optional, Sequence


class IncompleteSwitchList(RuntimeError):
    """Live switch management NVMe devices are missing from ``--list``."""


def normalize_bdf(value) -> str:
    text = str(value or "").strip().lower().replace("\x00", "")
    if not text:
        return ""
    if text.count(":") == 1:
        text = "0000:" + text
    return text


def _read_sysfs(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip().lower()
    except OSError:
        return ""


def live_switch_mep_bdfs(sysfs_root: str = "/sys/bus/pci/devices") -> List[str]:
    """Live switch management endpoints: 205e:0000 NVMe controllers."""
    if not sysfs_root or not os.path.isdir(sysfs_root):
        return []
    found = []
    try:
        names = os.listdir(sysfs_root)
    except OSError:
        return []
    for name in names:
        base = os.path.join(sysfs_root, name)
        vendor = _read_sysfs(os.path.join(base, "vendor"))
        device = _read_sysfs(os.path.join(base, "device"))
        pci_class = _read_sysfs(os.path.join(base, "class"))
        if vendor not in ("0x205e", "205e") or device not in ("0x0000", "0000"):
            continue
        if pci_class and not pci_class.startswith("0x0108"):
            continue
        nvme_dir = os.path.join(base, "nvme")
        if os.path.isdir(nvme_dir):
            states = []
            try:
                for ctrl in os.listdir(nvme_dir):
                    states.append(_read_sysfs(os.path.join(nvme_dir, ctrl, "state")))
            except OSError:
                states = []
            if states and not any(state == "live" for state in states):
                continue
        bdf = normalize_bdf(name)
        if bdf:
            found.append(bdf)
    return sorted(set(found))


def row_mep_bdf(row: Optional[dict]) -> str:
    if not isinstance(row, dict):
        return ""
    return normalize_bdf(
        row.get("mep_bdf") or row.get("pci_addr") or row.get("pci") or row.get("bdf")
    )


def parse_live_mep_text(text: Optional[str]) -> List[str]:
    """BDFs printed by ``switch_list_guard.py --live-meps``."""
    found = []
    seen = set()
    for raw in str(text or "").splitlines():
        token = raw.strip().split(None, 1)[0] if raw.strip() else ""
        bdf = normalize_bdf(token)
        if bdf.count(":") >= 2 and bdf not in seen:
            seen.add(bdf)
            found.append(bdf)
    return found


def listed_mep_bdfs(rows: Optional[Iterable[dict]]) -> List[str]:
    out = []
    seen = set()
    for row in rows or []:
        bdf = row_mep_bdf(row)
        if bdf and bdf not in seen:
            seen.add(bdf)
            out.append(bdf)
    return out


def missing_live_meps(rows: Optional[Iterable[dict]], live_meps: Optional[Sequence[str]]) -> List[str]:
    listed = set(listed_mep_bdfs(rows))
    missing = []
    for bdf in live_meps or []:
        nb = normalize_bdf(bdf)
        if nb and nb not in listed:
            missing.append(nb)
    return missing


def unexpected_listed_meps(rows: Optional[Iterable[dict]], live_meps: Optional[Sequence[str]]) -> List[str]:
    live = {normalize_bdf(b) for b in (live_meps or []) if normalize_bdf(b)}
    if not live:
        return []
    extra = []
    for bdf in listed_mep_bdfs(rows):
        if bdf not in live:
            extra.append(bdf)
    return extra


def switch_list_gap(rows: Optional[Iterable[dict]], live_meps: Optional[Sequence[str]]) -> str:
    """Empty when the list covers every live switch MEP and names no absent MEP."""
    live = [normalize_bdf(b) for b in (live_meps or []) if normalize_bdf(b)]
    if not live:
        return ""
    missing = missing_live_meps(rows, live)
    extra = unexpected_listed_meps(rows, live)
    if not missing and not extra and list(rows or []):
        return ""
    parts = []
    if not list(rows or []):
        parts.append("list empty")
    if missing:
        parts.append("missing " + ",".join(missing))
    if extra:
        parts.append("not live " + ",".join(extra))
    parts.append("live " + ",".join(live))
    return "; ".join(parts)


def _bus_number(value) -> Optional[int]:
    text = str(value or "").strip().lower().replace("0x", "")
    if not text:
        return None
    try:
        return int(text, 16)
    except ValueError:
        return None


def map_covers_mep(ports: Optional[Iterable[dict]], mep_bdf: str) -> Optional[bool]:
    """True/False when the map has a USP bus range; None when it cannot judge."""
    want = normalize_bdf(mep_bdf)
    if not want:
        return None
    mep_bus = _bus_number(want.split(":")[1] if ":" in want else "")
    saw_range = False
    for port in ports or []:
        if not isinstance(port, dict):
            continue
        if normalize_bdf(port.get("bdf")) == want:
            return True
        for child in port.get("downstream") or []:
            if isinstance(child, dict) and normalize_bdf(child.get("bdf")) == want:
                return True
        kind = str(port.get("type") or "").strip().upper()
        if kind not in ("USP", "HOST", "UP", "UPSTREAM"):
            continue
        primary = _bus_number(port.get("primary_bus"))
        subordinate = _bus_number(port.get("subordinate_bus"))
        if primary is None or subordinate is None or mep_bus is None:
            continue
        saw_range = True
        if primary <= mep_bus <= subordinate:
            return True
    if not saw_range:
        return None
    return False


def maps_mismatch_reason(rows: Optional[Sequence[dict]], maps: Optional[Sequence[dict]]) -> str:
    """Why a port map does not belong to the ``--list`` row with the same index."""
    by_index = {}
    for item in maps or []:
        if not isinstance(item, dict):
            continue
        try:
            by_index[int(item.get("switch_index"))] = item
        except (TypeError, ValueError):
            continue
    problems = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            idx = int(row.get("index"))
        except (TypeError, ValueError):
            continue
        mep = row_mep_bdf(row)
        mapped = by_index.get(idx)
        if mapped is None:
            problems.append("index %s mep %s has no port map" % (idx, mep or "-"))
            continue
        covered = map_covers_mep(mapped.get("ports") or [], mep)
        if covered is False:
            problems.append(
                "index %s list mep %s is outside mapped buses" % (idx, mep or "-")
            )
    return "; ".join(problems)


def collect_complete_switch_list(
    run_list: Callable[[], str],
    parse_rows: Callable[[str], List[dict]],
    *,
    live_meps: Optional[Sequence[str]] = None,
    retries: int = 6,
    retry_delay: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    log: Optional[Callable[[str], None]] = None,
) -> List[dict]:
    """Run ``--list`` until it covers live switch MEPs.

    When no live switch MEP can be seen, keep the historical result: return the
    parsed rows from the last attempt, including an empty list.
    """
    attempts = max(1, int(retries or 1))
    delay = max(0.0, float(retry_delay or 0))
    last_rows: List[dict] = []
    last_gap = ""
    fixed_live = live_meps is not None
    live = list(live_meps) if fixed_live else live_switch_mep_bdfs()
    for attempt in range(1, attempts + 1):
        text = run_list() or ""
        rows = list(parse_rows(text) or [])
        if not fixed_live:
            live = live_switch_mep_bdfs()
        gap = switch_list_gap(rows, live)
        if not gap:
            return rows
        last_rows = rows
        last_gap = gap
        if log:
            log(
                "diagnostics --list attempt %s/%s incomplete: %s"
                % (attempt, attempts, gap)
            )
        if attempt < attempts and delay:
            sleep(delay)
    if live and last_gap:
        raise IncompleteSwitchList(
            "diagnostics --list did not match live switch MEPs after %s attempts: %s"
            % (attempts, last_gap)
        )
    return last_rows


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "--live-meps":
        for bdf in live_switch_mep_bdfs():
            print(bdf)
        raise SystemExit(0)
    raise SystemExit("usage: switch_list_guard.py --live-meps")
