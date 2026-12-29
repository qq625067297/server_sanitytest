# -*- coding: utf-8 -*-
"""Pick NVMe disks and NICs that sit under a PCIe switch.

Workflow uses the captured ``switchinfo_std.json``. A standalone run scans
sysfs: an endpoint is under a switch when its parent chain includes an
upstream port (PCIe type 5). Switch management NVMe (MEP) is excluded.
"""
from __future__ import annotations

import json
import os
import re
from typing import Dict, Iterable, List, Optional, Sequence

try:
    from comm.sysfs_timed import (
        sysfs_isdir, sysfs_listdir, sysfs_read_bytes, sysfs_read_text, sysfs_realpath,
    )
except ImportError:
    from sysfs_timed import (
        sysfs_isdir, sysfs_listdir, sysfs_read_bytes, sysfs_read_text, sysfs_realpath,
    )


_BDF_RE = re.compile(
    r"^(?:[0-9a-fA-F]{4}:)?[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$"
)
_SKIP_TYPES = frozenset({"MEP", "DMA", "NTB", "USP", "DSP", "MEP_IDSP", "DMA_IDSP", "NTB_IDSP"})


def norm_bdf(text: str) -> str:
    raw = str(text or "").strip().lower()
    if not raw:
        return ""
    if raw.count(":") == 1:
        raw = "0000:" + raw
    return raw


def load_switchinfo_rows(path: str) -> List[dict]:
    if not path or not os.path.isfile(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        rows = data.get("devices") or data.get("switchinfo") or []
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    return []


def _class_code(row: dict) -> int:
    raw = row.get("class_code")
    if raw is None or raw == "":
        return 0
    text = str(raw).strip().lower()
    try:
        if text.startswith("0x"):
            return int(text, 16)
        return int(text, 16) if any(c in text for c in "abcdef") else int(text, 0)
    except ValueError:
        return 0


def _is_nvme_row(row: dict) -> bool:
    driver = str(row.get("driver") or "").strip().lower()
    if driver == "nvme":
        return True
    return (_class_code(row) & 0xFFFFFF) == 0x010802


def _is_net_row(row: dict) -> bool:
    code = _class_code(row)
    if code and (code & 0xFF0000) == 0x020000:
        return True
    kind = str(row.get("type") or "").strip().lower()
    return kind in ("network", "ethernet")


def _under_switch_row(row: dict) -> bool:
    kind = str(row.get("type") or "").strip()
    if kind in _SKIP_TYPES:
        return False
    if row.get("switchid") is None or str(row.get("switchid")).strip() == "":
        return False
    parent = str(row.get("parent") or "").strip()
    return bool(parent)


def endpoints_from_rows(rows: Sequence[dict], kind: str) -> List[str]:
    """Return BDFs of NVMe or network endpoints recorded under a switch."""
    out = []
    seen = set()
    for row in rows or []:
        if not _under_switch_row(row):
            continue
        if kind == "nvme" and not _is_nvme_row(row):
            continue
        if kind == "nvme" and str(row.get("vendor_id") or "").strip().lower() in ("0x205e", "205e"):
            continue
        if kind == "net" and not _is_net_row(row):
            continue
        bdf = norm_bdf(row.get("device_bdf") or "")
        if not bdf or bdf in seen:
            continue
        seen.add(bdf)
        out.append(bdf)
    return out


def workflow_switchinfo_path() -> str:
    wf = (os.environ.get("WORKFLOW_RUN_DIR") or "").strip()
    if not wf:
        return ""
    path = os.path.join(wf, "switchinfo_std.json")
    return path if os.path.isfile(path) else ""


def _read_text(path: str) -> str:
    try:
        return sysfs_read_text(path).strip()
    except TimeoutError:
        raise
    except Exception:
        return ""


def _pci_port_type_from_config(bdf: str) -> Optional[int]:
    path = "/sys/bus/pci/devices/%s/config" % norm_bdf(bdf)
    try:
        cfg = sysfs_read_bytes(path, size=256)
    except TimeoutError:
        raise
    except Exception:
        return None
    if len(cfg) < 0x40:
        return None
    ptr = cfg[0x34] & 0xFC
    seen = set()
    while ptr and ptr not in seen and ptr + 3 < len(cfg):
        seen.add(ptr)
        if cfg[ptr] == 0x10:
            word = cfg[ptr + 2] | (cfg[ptr + 3] << 8)
            return (word >> 4) & 0xF
        ptr = cfg[ptr + 1] & 0xFC
    return None


def _pci_port_type(bdf: str) -> Optional[int]:
    found = _pci_port_type_from_config(bdf)
    if found is not None:
        return found
    import subprocess

    try:
        proc = subprocess.run(
            ["setpci", "-s", bdf, "CAP_EXP+0x02.W"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = (proc.stdout or "").strip()
    if proc.returncode != 0 or not text:
        return None
    try:
        return (int(text, 16) >> 4) & 0xF
    except ValueError:
        return None


def _parent_bdf(bdf: str) -> str:
    path = sysfs_realpath("/sys/bus/pci/devices/%s" % bdf)
    parent = os.path.basename(os.path.dirname(path))
    if _BDF_RE.match(parent or ""):
        return norm_bdf(parent)
    return ""


def under_switch_live(bdf: str) -> bool:
    """True when a live PCI device sits below a switch upstream port."""
    return bool(switch_usp_bdf(bdf))


def switch_usp_bdf(bdf: str) -> str:
    """Upstream-port BDF of the switch this device sits under, or empty."""
    cur = norm_bdf(bdf)
    seen = set()
    while cur and cur not in seen:
        seen.add(cur)
        if _pci_port_type(cur) == 5:
            return cur
        cur = _parent_bdf(cur)
    return ""


def _row_by_bdf(rows: Sequence[dict], bdf: str) -> Optional[dict]:
    want = norm_bdf(bdf)
    for row in rows or []:
        if norm_bdf(row.get("device_bdf") or "") == want:
            return row
    return None


def device_switch_key(bdf: str, rows: Optional[Sequence[dict]] = None) -> str:
    """Stable switch identity: switchinfo ``switchid``, else live USP BDF."""
    row = _row_by_bdf(rows or [], bdf)
    if row is not None and row.get("switchid") is not None and str(row.get("switchid")).strip() != "":
        return str(row.get("switchid")).strip()
    return switch_usp_bdf(bdf)


def _is_gpu_row(row: dict) -> bool:
    code = _class_code(row)
    return bool(code) and (code & 0xFF0000) == 0x030000


def gpus_from_rows(rows: Sequence[dict]) -> List[str]:
    out = []
    seen = set()
    for row in rows or []:
        if not _under_switch_row(row) or not _is_gpu_row(row):
            continue
        bdf = norm_bdf(row.get("device_bdf") or "")
        if not bdf or bdf in seen:
            continue
        seen.add(bdf)
        out.append(bdf)
    return out


def scan_live_gpus() -> List[str]:
    """Display/3D controllers, including those not under a switch."""
    root = "/sys/bus/pci/devices"
    if not sysfs_isdir(root):
        return []
    out = []
    for name in sorted(sysfs_listdir(root)):
        class_code = _read_text(os.path.join(root, name, "class")).lower()
        if class_code.startswith("0x03"):
            out.append(norm_bdf(name))
    return out


def discover_gpus(switchinfo_path: str = "") -> List[str]:
    path = switchinfo_path or workflow_switchinfo_path()
    rows = load_switchinfo_rows(path) if path else []
    if rows:
        return gpus_from_rows(rows)
    return [bdf for bdf in scan_live_gpus() if under_switch_live(bdf)]


def nvme_serial(dev_name: str) -> str:
    """Controller serial for ``nvmeXnY``. Empty when sysfs has no serial."""
    name = str(dev_name or "").strip()
    if name.startswith("/dev/"):
        name = name[5:]
    ctrl = name.split("n", 1)[0] if name.startswith("nvme") else ""
    for path in (
        "/sys/class/block/%s/device/serial" % name,
        "/sys/class/nvme/%s/serial" % ctrl if ctrl else "",
    ):
        if not path:
            continue
        text = _read_text(path)
        if text:
            return text
    return ""


def _is_switch_mgmt_nvme(bdf: str) -> bool:
    vendor = _read_text("/sys/bus/pci/devices/%s/vendor" % bdf).lower()
    class_code = _read_text("/sys/bus/pci/devices/%s/class" % bdf).lower()
    return vendor in ("0x205e", "205e") and class_code.startswith("0x0108")


def scan_live(kind: str) -> List[str]:
    root = "/sys/bus/pci/devices"
    if not sysfs_isdir(root):
        return []
    out = []
    for name in sorted(sysfs_listdir(root)):
        bdf = norm_bdf(name)
        base = os.path.join(root, name)
        class_code = _read_text(os.path.join(base, "class")).lower()
        if kind == "nvme":
            if not class_code.startswith("0x0108"):
                continue
            if _is_switch_mgmt_nvme(bdf):
                continue
        elif kind == "net":
            if not class_code.startswith("0x02"):
                continue
        else:
            continue
        if under_switch_live(bdf):
            out.append(bdf)
    return out


def discover(kind: str, switchinfo_path: str = "") -> List[str]:
    path = switchinfo_path or workflow_switchinfo_path()
    rows = load_switchinfo_rows(path) if path else []
    if rows:
        return endpoints_from_rows(rows, kind)
    return scan_live(kind)


def nvme_namespaces(bdf: str) -> List[str]:
    """Block namespaces for one NVMe controller, e.g. ``nvme2n1``."""
    base = "/sys/bus/pci/devices/%s/nvme" % norm_bdf(bdf)
    if not sysfs_isdir(base):
        return []
    names = []
    for ctrl in sorted(sysfs_listdir(base)):
        ctrl_dir = os.path.join(base, ctrl)
        if not sysfs_isdir(ctrl_dir):
            continue
        for item in sorted(sysfs_listdir(ctrl_dir)):
            if re.fullmatch(r"nvme\d+n\d+", item):
                names.append(item)
    return names


def root_block_names() -> set:
    """Namespace names that hold ``/`` or ``/boot``."""
    names = set()
    for mount in ("/", "/boot", "/boot/efi"):
        src = ""
        try:
            import subprocess
            proc = subprocess.run(
                ["findmnt", "-n", "-o", "SOURCE", mount],
                capture_output=True, text=True, timeout=5, check=False,
            )
            src = (proc.stdout or "").strip()
        except (OSError, subprocess.TimeoutExpired):
            src = ""
        if not src:
            if mount == "/":
                raise ValueError("无法确认系统盘，禁止自动选盘")
            continue
        src = src.split("[", 1)[0]
        block = "/sys/class/block/" + os.path.basename(os.path.realpath(src))
        try:
            present = sysfs_isdir(block)
        except TimeoutError as exc:
            raise ValueError("根文件系统块设备探测超时，禁止自动选盘") from exc
        if mount == "/" and not present:
            raise ValueError("根文件系统无法映射为本机块设备，禁止自动选盘")
        names.update(_names_for_source(src))
    return names


def _names_for_source(src: str) -> set:
    names = set()
    real = os.path.realpath(src)
    base = os.path.basename(real)
    names.add(base)
    # nvme0n1p2 → nvme0n1
    m = re.fullmatch(r"(nvme\d+n\d+)p\d+", base)
    if m:
        names.add(m.group(1))
    # mapper / dm: resolve slaves
    slaves = "/sys/class/block/%s/slaves" % base
    try:
        if sysfs_isdir(slaves):
            for slave in sysfs_listdir(slaves):
                names.update(_names_for_source("/dev/" + slave))
    except TimeoutError as exc:
        raise ValueError("块设备从属关系探测超时，禁止自动选盘") from exc
    return names


def mounted_targets(dev_name: str) -> List[str]:
    mounts = []
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError as exc:
        raise ValueError("无法读取挂载信息，禁止裸写") from exc
    prefix = "/dev/" + dev_name
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        src = parts[0]
        if src == prefix or src.startswith(prefix + "p"):
            mounts.append(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), parts[1]))
    return mounts


def select_nvme_disks(
    requested: Optional[Iterable[str]] = None,
    switchinfo_path: str = "",
) -> List[Dict[str, str]]:
    """Return usable switch NVMe namespaces.

    Each item: ``bdf``, ``name``, ``path``. The OS disk is omitted.
    ``requested`` may name ``nvmeXnY``, ``/dev/nvmeXnY``, or a BDF.
    """
    bdfs = discover("nvme", switchinfo_path)
    by_name = {}
    for bdf in bdfs:
        for name in nvme_namespaces(bdf):
            by_name[name] = {
                "bdf": bdf, "name": name, "path": "/dev/" + name,
                "serial": nvme_serial(name),
            }
    os_names = root_block_names() if by_name else set()
    chosen = []
    req = [str(x).strip() for x in (requested or []) if str(x).strip()]
    if not req:
        for name, item in by_name.items():
            if name in os_names:
                continue
            chosen.append(item)
        return chosen
    for token in req:
        key = token[5:] if token.startswith("/dev/") else token
        if key in by_name:
            item = by_name[key]
        else:
            bdf = norm_bdf(key)
            match = [item for item in by_name.values() if item["bdf"] == bdf]
            if not match:
                raise ValueError("指定盘不在 switch 下: %s" % token)
            for item in match:
                if item["name"] in os_names:
                    raise ValueError("拒绝测试系统盘: %s" % item["name"])
                if item not in chosen:
                    chosen.append(item)
            continue
        if item["name"] in os_names:
            raise ValueError("拒绝测试系统盘: %s" % item["name"])
        if item not in chosen:
            chosen.append(item)
    return chosen
