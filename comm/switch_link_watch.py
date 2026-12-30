# -*- coding: utf-8 -*-
"""Watch Switch-side PCIe links while a traffic step is running.

GPU current_speed may idle down to Gen1, so speed is judged only on USP/DSP.
Width and device presence are judged on USP, DSP and endpoints. A drop that
recovers before the step ends is still a failure.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

WATCH_ENTRIES = {
    "gpu_perf_main",
    "switch_stress_main",
    "lt_stress_main",
}

_WIDTH_RE = re.compile(r"(\d+)")
_SPEED_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)")


def _width_lanes(text) -> Optional[int]:
    matched = _WIDTH_RE.search(str(text or ""))
    if not matched:
        return None
    try:
        return int(matched.group(1))
    except ValueError:
        return None


def _speed_gt(text) -> Optional[float]:
    matched = _SPEED_RE.search(str(text or ""))
    if not matched:
        return None
    try:
        return float(matched.group(1))
    except ValueError:
        return None


def _is_switch_port(dev_type) -> bool:
    text = str(dev_type or "").strip().lower()
    return text in ("usp", "dsp") or text.endswith("idsp")


def load_baseline_links(std_path: str) -> List[Dict[str, Any]]:
    if not std_path or not os.path.isfile(std_path):
        return []
    with open(std_path, "r", encoding="utf-8") as fh:
        rows = json.load(fh)
    if not isinstance(rows, list):
        return []
    out = []
    for rec in rows:
        if not isinstance(rec, dict):
            continue
        bdf = str(rec.get("device_bdf") or "").strip()
        typ = str(rec.get("type") or "").strip()
        if not bdf or typ.lower() in ("root port", "rootport"):
            continue
        out.append({
            "bdf": bdf,
            "type": typ,
            "switchid": rec.get("switchid"),
            "parent": rec.get("parent") or "",
            "width": _width_lanes(rec.get("current_width")),
            "speed": _speed_gt(rec.get("current_speed")),
        })
    return out


def sample_timeout_s(bdf_count: int) -> int:
    """SSH budget for one sample. Each BDF may spend 5s on presence, width, and speed."""
    count = max(1, int(bdf_count or 1))
    return max(30, 10 + 15 * count)


def sample_command(bdfs: List[str]) -> str:
    listed = " ".join(bdfs)
    return (
        "for bdf in %s; do "
        "base=/sys/bus/pci/devices/$bdf; "
        "timeout 5 test -d \"$base\"; td=$?; "
        "if [ \"$td\" -eq 124 ]; then exit 124; fi; "
        "if [ \"$td\" -ne 0 ]; then echo \"$bdf MISSING -\"; continue; fi; "
        "w=$(timeout 5 cat \"$base/current_link_width\" 2>/dev/null) || { "
        "[ $? -eq 124 ] && exit 124; w=-; }; "
        "s=$(timeout 5 cat \"$base/current_link_speed\" 2>/dev/null) || { "
        "[ $? -eq 124 ] && exit 124; s=-; }; "
        "echo \"$bdf $w $s\"; "
        "done"
    ) % listed


def parse_sample(text: str) -> Dict[str, Dict[str, Any]]:
    found = {}
    for line in str(text or "").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 2:
            continue
        bdf, width = parts[0], parts[1]
        speed = parts[2] if len(parts) > 2 else ""
        if width.upper() == "MISSING":
            found[bdf] = {"missing": True, "width": None, "speed": None}
            continue
        found[bdf] = {
            "missing": False,
            "width": _width_lanes(width),
            "speed": _speed_gt(speed),
        }
    return found


def gpu_speed_ignore_bdfs(std_path: str) -> set:
    """GPU + parent DSP + siblings. Idle downclock changes speed on that whole link."""
    if not std_path or not os.path.isfile(std_path):
        return set()
    try:
        with open(std_path, "r", encoding="utf-8") as fh:
            rows = json.load(fh)
    except (OSError, ValueError):
        return set()
    if not isinstance(rows, list):
        return set()
    from comm.switchinfo_links import _bdfs_eligible_for_gpu_speed_ignore
    return set(_bdfs_eligible_for_gpu_speed_ignore(rows))


def compare_links(
    baseline: List[Dict[str, Any]],
    sample: Dict[str, Dict[str, Any]],
    speed_ignore_bdfs=None,
) -> List[Dict[str, Any]]:
    faults = []
    speed_ignore = set(speed_ignore_bdfs or ())
    for rec in baseline or []:
        bdf = rec.get("bdf")
        now = sample.get(bdf)
        if not now or now.get("missing"):
            faults.append({
                "bdf": bdf,
                "type": rec.get("type"),
                "switchid": rec.get("switchid"),
                "parent": rec.get("parent"),
                "issue": "lost",
                "detail": "%s %s lost during traffic" % (rec.get("type"), bdf),
            })
            continue
        base_w = rec.get("width")
        now_w = now.get("width")
        if base_w and now_w is None:
            faults.append({
                "bdf": bdf,
                "type": rec.get("type"),
                "switchid": rec.get("switchid"),
                "parent": rec.get("parent"),
                "issue": "unread",
                "detail": "%s %s width unread" % (rec.get("type"), bdf),
            })
        elif base_w and now_w is not None and now_w < base_w:
            faults.append({
                "bdf": bdf,
                "type": rec.get("type"),
                "switchid": rec.get("switchid"),
                "parent": rec.get("parent"),
                "issue": "width",
                "detail": "%s %s width x%s -> x%s" % (rec.get("type"), bdf, base_w, now_w),
            })
        if _is_switch_port(rec.get("type")) and bdf not in speed_ignore:
            base_s = rec.get("speed")
            now_s = now.get("speed")
            if base_s and now_s is None:
                faults.append({
                    "bdf": bdf,
                    "type": rec.get("type"),
                    "switchid": rec.get("switchid"),
                    "parent": rec.get("parent"),
                    "issue": "unread",
                    "detail": "%s %s speed unread" % (rec.get("type"), bdf),
                })
            elif base_s and now_s is not None and now_s + 1e-6 < base_s:
                faults.append({
                    "bdf": bdf,
                    "type": rec.get("type"),
                    "switchid": rec.get("switchid"),
                    "parent": rec.get("parent"),
                    "issue": "speed",
                    "detail": "%s %s speed %s -> %s GT/s" % (
                        rec.get("type"), bdf, base_s, now_s,
                    ),
                })
    return faults


def port_lookup(port_bdf: Optional[dict]) -> Dict[str, str]:
    """Map BDF to 'sw-<index> port <n>' when the workflow snapshot has it."""
    found = {}
    if not isinstance(port_bdf, dict):
        return found
    for item in port_bdf.get("maps") or []:
        if not isinstance(item, dict):
            continue
        sw = item.get("switch_index")
        for port in item.get("ports") or []:
            if not isinstance(port, dict):
                continue
            bdf = str(port.get("bdf") or port.get("device_bdf") or "").strip()
            if not bdf:
                continue
            found[bdf] = "sw-%s port %s" % (sw, port.get("port"))
    return found


def attribute_faults(faults: List[Dict[str, Any]], port_bdf: Optional[dict] = None) -> List[str]:
    ports = port_lookup(port_bdf)
    lines = []
    for fault in faults or []:
        bdf = fault.get("bdf")
        where = ports.get(bdf) or ports.get(str(fault.get("parent") or ""))
        switchid = fault.get("switchid")
        prefix = "sw-%s" % switchid if switchid is not None else "sw-?"
        if where:
            prefix = "%s %s" % (prefix, where)
        lines.append("%s %s" % (prefix, fault.get("detail") or bdf))
    return lines


class LinkWatch:
    def __init__(
        self,
        logger,
        host,
        username,
        password,
        baseline: List[Dict[str, Any]],
        port_bdf: Optional[dict] = None,
        interval_s: float = 10.0,
        speed_ignore_bdfs=None,
    ):
        self.logger = logger
        self.host = host
        self.username = username
        self.password = password
        self.baseline = baseline
        self.port_bdf = port_bdf
        self.speed_ignore_bdfs = set(speed_ignore_bdfs or ())
        self.interval_s = max(5.0, float(interval_s))
        self.faults: List[Dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._seen = set()
        self.samples_ok = 0
        self.sample_errors = 0

    def start(self):
        if not self.baseline:
            return
        self._thread = threading.Thread(target=self._loop, name="switch-link-watch", daemon=True)
        self._thread.start()

    def stop(self) -> List[Dict[str, Any]]:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=sample_timeout_s(len(self.baseline)) + 5)
        faults = list(self.faults)
        # 采样一直失败时不能当成链路一直正常。短步骤还没来得及采到样则不算。
        if self.baseline and self.samples_ok == 0 and self.sample_errors:
            faults.append({
                "bdf": "",
                "type": "",
                "switchid": None,
                "parent": "",
                "issue": "sample",
                "detail": "link watch produced no successful sample",
            })
        return faults

    def _loop(self):
        while not self._stop.is_set():
            try:
                self._sample_once()
            except Exception as exc:
                self.sample_errors += 1
                if self.logger:
                    self.logger.warning("[switch-watch] sample failed: %s", exc)
            self._stop.wait(self.interval_s)

    def _sample_once(self):
        from stress.reboottest.utils import remote_capture_output

        bdfs = [rec["bdf"] for rec in self.baseline]
        rc, out, err = remote_capture_output(
            self.logger, self.host, self.username, self.password,
            sample_command(bdfs), timeout=sample_timeout_s(len(bdfs)),
        )
        if rc != 0:
            self.sample_errors += 1
            if self.logger:
                self.logger.warning("[switch-watch] sample rc=%s err=%s", rc, err)
            return
        self.samples_ok += 1
        faults = compare_links(
            self.baseline, parse_sample(out), self.speed_ignore_bdfs,
        )
        for fault in faults:
            key = (fault.get("bdf"), fault.get("issue"), fault.get("detail"))
            if key in self._seen:
                continue
            self._seen.add(key)
            self.faults.append(fault)
            if self.logger:
                for line in attribute_faults([fault], self.port_bdf):
                    self.logger.error("[switch-watch] %s", line)


def write_fault_report(path: str, faults: List[Dict[str, Any]], port_bdf: Optional[dict] = None) -> List[str]:
    lines = attribute_faults(faults, port_bdf)
    payload = {"faults": faults, "attributed": lines}
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
    return lines
