import os
import logging
import time
import sys
import re
from collections import namedtuple
import json
import shutil
import argparse
from ctypes import *
from multiprocessing import Process, Queue
try:
    from .ssh_ops import callcmd
    from .ssh import ssh_client
    from .filemanager import save_data_file, read_data_file
except ImportError:
    try:
        from ssh_ops import callcmd
        from ssh import ssh_client
    except ImportError:
        from local_client import callcmd
        from remote_client import ssh_client
    from filemanager import save_data_file, read_data_file

switch_vendorid = '205e'
mep_vd = '205e:0030'
dma_vd = '205e:0020'
ntb_vd = '205e:0010'
iep_vd = '205e:0000'
mep_sub_vd = '205e:2006'
ntb_sub_vd = '205e:2004'
dma_sub_vd = '205e:2005'
syspath = "/sys/bus/pci/devices/"
devsta_index = False
ce_index = False
ue_index = False

PCI_CLASS_MASKS = {
    # https://pcisig.com/sites/default/files/files/PCI_Code-ID_r_1_11__v24_Jan_2019.pdf
    # ordered by class hex, not alphabetically
    "scsi_controller": (0x010000, 0xFFFF00),
    "ide_interface": (0x010100, 0xFFFF00),
    "raid": (0x010400, 0xFFFFFF),
    "sata_controller": (0x010600, 0xFFFF00),
    "serial_scsi_controller": (0x010700, 0xFFFF00),
    "nvme": (0x010802, 0xFFFFFF),
    "network": (0x020000, 0xFF0000),
    "ethernet": (0x020000, 0xFFFFFF),
    "gpu": (0x030000, 0xFF0000),
    "usb": (0x0C0300, 0xFFFF00),
    "fibre_channel": (0x0C0400, 0xFFFFFF),
    "accelerators": (0x120000, 0xFF0000),
}

ERROR_CODE = {
    0: "success",
    1: "sw or ep lost",
    2: "current_speed not match cap_speed",
    4: "current_width not match cap_width",
    8: "driver lost or mismatch",
    16: "ce error",          # CESta (AER correctable)
    64: "aer cmpltto error",
    128: "devsta error",     # DevSta (PCIe Device Status)
}

ERROR_INFO_SLOTS = {
    "switch_or_ep_lost": 0,
    "current_speed_not_match_cap_speed": 1,
    "current_width_not_match_cap_width": 2,
    "driver_lost_or_mismatch": 3,
    "ce_error": 4,           # CESta only
    "other_error": 5,
    "aer_cmpltto": 6,
    "devsta_error": 7,       # DevSta only (do not mix into ce_error)
}

_STA_LABELS = {
    "devsta": "DevSta",
    "cesta": "CESta",
    "uesta": "UESta",
}


def error_info_list_to_dict(error_info):
    """Map switchinfo list slots to named keys (ERROR_INFO_SLOTS order)."""
    if isinstance(error_info, dict):
        return error_info
    if not isinstance(error_info, (list, tuple)):
        return None
    out = {}
    for name, idx in ERROR_INFO_SLOTS.items():
        if idx < len(error_info):
            out[name] = error_info[idx]
        else:
            out[name] = []
    return out


def normalize_remote_rc(ret):
    """ssh_client.execute_command may return False on connect failure; False==0 is True in Python."""
    if ret is False or ret is None:
        return 1
    if ret is True:
        return 0
    try:
        return int(ret)
    except (TypeError, ValueError):
        return 1


COMPARE_KEYS = (
    "device_bdf", "device_id", "vendor_id", "type", "class_code",
    "cap_speed", "cap_width", "current_speed", "current_width",
    "driver", "slot", "switchid", "parent", "children",
)

# Only current_speed may be relaxed (GPU/ASPM idle downclock). current_width is always enforced.
_SPEED_RELAXABLE_KEYS = ("current_speed",)

# 链路绝对健康：期望 = 两端 cap 的较小值。
# - USP↔Root Port：speed + width 都按 min-cap 硬判（不受 GPU / 全局 ignore）
# - DSP↔EP：speed + width 都按 min-cap；ignore_gpu_link_speed / ignore_link_speed
#   可跳过该链路 speed，width 始终硬判
# - DSP 无 EP：不做该 DSP 的绝对 min-cap 硬杀
_SPEED_RANK = {
    "2.5gt/s": 1,
    "5gt/s": 2,
    "8gt/s": 3,
    "16gt/s": 4,
    "32gt/s": 5,
    "64gt/s": 6,
    "64.0gt/s": 6,
}


def _norm_type(dev_type) -> str:
    s = str(dev_type or "").strip().lower().replace("_", " ")
    return " ".join(s.split())


def _is_usp_type(dev_type) -> bool:
    return _norm_type(dev_type) == "usp"


def _is_root_port_type(dev_type) -> bool:
    s = _norm_type(dev_type)
    return s == "root port" or s.replace(" ", "") == "rootport"


def _is_dsp_type(dev_type) -> bool:
    return _norm_type(dev_type) == "dsp"


def _is_endpoint_type(dev_type) -> bool:
    """EP under a DSP. Matches switchinfo labels from check_bdf_type / check_iep_type."""
    s = _norm_type(dev_type)
    if not s:
        return False
    # bridges / switch-internal — not DSP downstream EP for width audit
    if s in ("usp", "dsp", "mep", "fab", "f-usp", "f-dsp", "root port"):
        return False
    if s.replace(" ", "") == "rootport":
        return False
    if "endpoint" in s or s in ("iep", "ep", "dma", "ntb"):
        return True
    if s in ("nvidia gpu", "amd gpu", "intel gpu", "nvme", "network", "storage"):
        return True
    if "gpu" in s:
        return True
    return False


def _is_critical_upstream_type(dev_type) -> bool:
    return _is_usp_type(dev_type) or _is_root_port_type(dev_type)


def _speed_rank(speed) -> int:
    text = str(speed or "").strip().lower().replace(" ", "")
    if not text:
        return 0
    if text in _SPEED_RANK:
        return _SPEED_RANK[text]
    m = re.match(r"gen(\d+)$", text)
    if m:
        return int(m.group(1))
    m = re.match(r"(\d+(?:\.\d+)?)gt/s$", text)
    if m:
        key = "%sgt/s" % m.group(1)
        return _SPEED_RANK.get(key, _SPEED_RANK.get(m.group(1) + "gt/s", 0))
    return 0


def _speed_label_with_gen(speed) -> str:
    """Human label: ``2.5GT/s(Gen1)`` / ``32GT/s(Gen5)``."""
    label = str(speed or "").strip() or "?"
    rank = _speed_rank(label)
    if rank > 0:
        return "%s(Gen%d)" % (label, rank)
    return label


def _width_lanes(width) -> int:
    text = str(width or "").strip().lower()
    if not text:
        return 0
    m = re.match(r"x?(\d+)$", text)
    return int(m.group(1)) if m else 0


def _min_cap_speed(*speeds):
    """Pick the lowest ranked non-empty speed label (PCIe link limited by weaker end)."""
    best = None
    best_rank = None
    for s in speeds:
        label = str(s or "").strip()
        if not label:
            continue
        rank = _speed_rank(label)
        if rank <= 0:
            continue
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best = label
    return best


def _min_cap_width(*widths):
    best = None
    best_lanes = None
    for w in widths:
        label = str(w or "").strip()
        lanes = _width_lanes(label)
        if lanes <= 0:
            continue
        if best_lanes is None or lanes < best_lanes:
            best_lanes = lanes
            best = label if label.lower().startswith("x") else ("x%s" % lanes)
    return best


def _peer_for_usp_rp(rec, by_bdf):
    """USP ↔ host Root Port peer via parent/children."""
    if not isinstance(rec, dict):
        return None
    if _is_usp_type(rec.get("type")):
        parent = by_bdf.get(rec.get("parent") or "")
        return parent if isinstance(parent, dict) else None
    if _is_root_port_type(rec.get("type")):
        for child_bdf in rec.get("children") or []:
            child = by_bdf.get(child_bdf)
            if child and _is_usp_type(child.get("type")):
                return child
    return None


def _dsp_ep_pairs(records, by_bdf):
    """Yield (dsp_rec, ep_rec) for each DSP↔EP link (one DSP may have many EPs)."""
    seen = set()
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        if _is_dsp_type(rec.get("type")):
            for child_bdf in rec.get("children") or []:
                child = by_bdf.get(child_bdf)
                if not child or not _is_endpoint_type(child.get("type")):
                    continue
                key = (rec.get("device_bdf"), child.get("device_bdf"))
                if key in seen:
                    continue
                seen.add(key)
                yield rec, child
        elif _is_endpoint_type(rec.get("type")):
            parent = by_bdf.get(rec.get("parent") or "")
            if not parent or not _is_dsp_type(parent.get("type")):
                continue
            key = (parent.get("device_bdf"), rec.get("device_bdf"))
            if key in seen:
                continue
            seen.add(key)
            yield parent, rec


def _pick_link_report_end(ends):
    """Prefer USP/EP as the named side so 降Gen/掉Lane reads as the DUT port."""
    if not ends:
        return None, None
    primary = None
    for e in ends:
        typ = e.get("type")
        if _is_usp_type(typ) or _is_endpoint_type(typ):
            primary = e
            break
    if primary is None:
        primary = ends[0]
    peer = None
    for e in ends:
        if e is not primary:
            peer = e
            break
    return primary, peer


def _audit_link_pair(
    ends,
    logger,
    check_speed,
    check_width,
    speed_msgs,
    width_msgs,
    skip_speed=False,
):
    """Judge one link against min(cap) of its ends. Mutates msg lists; returns fail bits.

    One clear message per link (not per end). ``skip_speed``: GPU/全局
    ignore_link_speed 时跳过 speed 硬判，width 仍查。
    """
    fail = 0
    if not ends:
        return 0
    do_speed = bool(check_speed) and not bool(skip_speed)
    expect_s = _min_cap_speed(*(e.get("cap_speed") for e in ends)) if do_speed else None
    expect_w = _min_cap_width(*(e.get("cap_width") for e in ends)) if check_width else None
    expect_s_rank = _speed_rank(expect_s) if expect_s else 0
    expect_w_lanes = _width_lanes(expect_w) if expect_w else 0
    primary, peer = _pick_link_report_end(ends)
    if primary is None:
        return 0
    bdf = primary.get("device_bdf") or "?"
    switchid = primary.get("switchid")
    typ = primary.get("type") or "?"
    peer_bdf = (peer or {}).get("device_bdf") or "-"
    # Worst current on the link (either end below expect → fail).
    worst_s = None
    worst_s_rank = None
    for e in ends:
        cur_s = str(e.get("current_speed") or "").strip()
        if not cur_s:
            continue
        cur_rank = _speed_rank(cur_s)
        if cur_rank <= 0:
            continue
        if worst_s_rank is None or cur_rank < worst_s_rank:
            worst_s_rank = cur_rank
            worst_s = cur_s
    worst_w = None
    worst_w_lanes = None
    for e in ends:
        cur_w = str(e.get("current_width") or "").strip()
        if not cur_w:
            continue
        cur_lanes = _width_lanes(cur_w)
        if worst_w_lanes is None or cur_lanes < worst_w_lanes:
            worst_w_lanes = cur_lanes
            worst_w = cur_w

    if do_speed and expect_s and worst_s and expect_s_rank > 0:
        if worst_s_rank is None or worst_s_rank < expect_s_rank:
            msg = (
                "sw-%s:%s:%s 降Gen: current=%s < expect_min_cap=%s "
                "(ends %s), peer=%s"
                % (
                    switchid, typ, bdf,
                    _speed_label_with_gen(worst_s),
                    _speed_label_with_gen(expect_s),
                    ", ".join(
                        "%s:%s" % (e.get("type"), e.get("cap_speed") or "?")
                        for e in ends
                    ),
                    peer_bdf,
                )
            )
            speed_msgs.append(msg)
            fail |= 2
            if logger is not None:
                logger.error(msg)
    if check_width and expect_w and worst_w is not None and expect_w_lanes > 0:
        if worst_w_lanes is None or worst_w_lanes < expect_w_lanes:
            msg = (
                "sw-%s:%s:%s 掉Lane: current=%s < expect_min_cap=%s "
                "(ends %s), peer=%s"
                % (
                    switchid, typ, bdf, worst_w, expect_w,
                    ", ".join(
                        "%s:%s" % (x.get("type"), x.get("cap_width") or "?")
                        for x in ends
                    ),
                    peer_bdf,
                )
            )
            width_msgs.append(msg)
            fail |= 4
            if logger is not None:
                logger.error(msg)
    return fail


def summarize_min_cap_faults(error_info_or_speed, width_msgs=None, limit=4):
    """One-line headline for FINAL/init: ``USP降Gen: ...`` / ``掉Lane: ...``.

    Accepts either ``error_info`` dict or ``(speed_msgs, width_msgs)``.
    """
    if isinstance(error_info_or_speed, dict):
        speed_msgs = list(error_info_or_speed.get("current_speed_not_match_cap_speed") or [])
        width_msgs = list(error_info_or_speed.get("current_width_not_match_cap_width") or [])
    else:
        speed_msgs = list(error_info_or_speed or [])
        width_msgs = list(width_msgs or [])
    if not speed_msgs and not width_msgs:
        return ""
    parts = []
    # Prefer USP降Gen wording when any USP speed fault is present.
    usp_speed = [m for m in speed_msgs if ":USP:" in str(m).upper() or "USP" in str(m)]
    head_speed = usp_speed[0] if usp_speed else (speed_msgs[0] if speed_msgs else None)
    if head_speed:
        text = str(head_speed)
        if "降Gen" in text or "Gen1" in text or "2.5GT" in text.replace(" ", ""):
            tag = "USP降Gen" if usp_speed else "降Gen"
        else:
            tag = "USP降速" if usp_speed else "降速"
        # Strip leading sw-N:TYPE:BDF already in message — keep full msg after tag.
        parts.append("%s — %s" % (tag, text))
    elif width_msgs:
        parts.append("掉Lane — %s" % width_msgs[0])
    extra_n = max(0, len(speed_msgs) + len(width_msgs) - 1)
    if extra_n > 0:
        parts.append("(+%d more link fault%s)" % (extra_n, "s" if extra_n != 1 else ""))
    # Also fold a few raw lines if caller wants detail via limit>1
    detail = []
    for m in (speed_msgs + width_msgs)[:limit]:
        if head_speed and m == head_speed:
            continue
        if width_msgs and not head_speed and m == width_msgs[0]:
            continue
        detail.append(str(m))
    out = "; ".join(parts)
    if detail and limit > 1:
        out = out + " | " + " | ".join(detail[: max(0, limit - 1)])
    return out


def audit_critical_upstream_links(
    records,
    logger=None,
    ignore_link_speed=False,
    ignore_gpu_link_speed=False,
    speed_ignore_bdfs=None,
):
    """Absolute link health vs min(两端 cap).

    - USP↔RP：speed + width 始终硬判（不受 GPU ignore）
    - DSP↔EP：speed + width 都按 min-cap；若 ``ignore_gpu_link_speed`` 且该链路在
      GPU 组内，或 ``ignore_link_speed``，则跳过 speed，width 仍硬判
    - DSP 下没有 EP：不做该 DSP 的绝对 speed/width 硬杀（无对端不成链路），只打 INFO

    Returns ``(fail_status_bits, speed_msgs, width_msgs)``.
    """
    fail = 0
    speed_msgs = []
    width_msgs = []
    by_bdf = {}
    for rec in records or []:
        if isinstance(rec, dict) and rec.get("device_bdf"):
            by_bdf[rec["device_bdf"]] = rec

    if speed_ignore_bdfs is None and ignore_gpu_link_speed:
        speed_ignore_bdfs = _bdfs_eligible_for_gpu_speed_ignore(records)
    speed_ignore_bdfs = set(speed_ignore_bdfs or ())

    seen_up = set()
    for rec in records or []:
        if not isinstance(rec, dict) or not _is_critical_upstream_type(rec.get("type")):
            continue
        peer = _peer_for_usp_rp(rec, by_bdf)
        ends = [rec] + ([peer] if peer else [])
        key = tuple(sorted(
            str(e.get("device_bdf") or "") for e in ends if e.get("device_bdf")
        ))
        if not key or key in seen_up:
            continue
        seen_up.add(key)
        # USP/RP 不受 ignore_gpu / ignore_link_speed 影响
        fail |= _audit_link_pair(
            ends, logger, True, True, speed_msgs, width_msgs, skip_speed=False,
        )

    paired_dsp = set()
    for dsp, ep in _dsp_ep_pairs(records, by_bdf):
        paired_dsp.add(dsp.get("device_bdf"))
        link_bdfs = {
            dsp.get("device_bdf"),
            ep.get("device_bdf"),
        }
        skip_speed = bool(ignore_link_speed) or bool(link_bdfs & speed_ignore_bdfs)
        # 仅当本会因 speed 失败、却被 policy 放过时提示，避免每条 GPU 链路都刷屏
        if skip_speed and logger is not None:
            expect_s = _min_cap_speed(dsp.get("cap_speed"), ep.get("cap_speed"))
            exp_rank = _speed_rank(expect_s)
            would_fail = False
            if expect_s and exp_rank > 0:
                for side in (dsp, ep):
                    cur_rank = _speed_rank(side.get("current_speed"))
                    if cur_rank <= 0 or cur_rank < exp_rank:
                        would_fail = True
                        break
            if would_fail:
                logger.warning(
                    "sw-%s:DSP:%s speed below min-cap but skipped by "
                    "link-speed policy (gpu/global ignore); width still "
                    "checked; peer=%s"
                    % (
                        dsp.get("switchid"),
                        dsp.get("device_bdf"),
                        ep.get("device_bdf"),
                    )
                )
        fail |= _audit_link_pair(
            [dsp, ep], logger, True, True, speed_msgs, width_msgs,
            skip_speed=skip_speed,
        )

    # 无 EP 的 DSP：不成对，不做绝对 min-cap 硬失败
    for rec in records or []:
        if not isinstance(rec, dict) or not _is_dsp_type(rec.get("type")):
            continue
        bdf = rec.get("device_bdf")
        if not bdf or bdf in paired_dsp:
            continue
        if logger is not None:
            logger.info(
                "sw-%s:DSP:%s has no EP child in snapshot; "
                "skip absolute min-cap speed/width for this DSP"
                % (rec.get("switchid"), bdf)
            )

    return fail, speed_msgs, width_msgs

_COMPARE_ERRINFO_SLOT_NAMES = tuple(ERROR_INFO_SLOTS.keys()) + ("uart_ce",)


# Discrete/integrated GPU vendors that idle-downclock or mis-report PCIe speed
# (ASPM / DPM / Arc endpoint reporting quirks). Width is never relaxed.
#   10de = NVIDIA, 1002 = AMD/ATI, 8086 = Intel
_GPU_SPEED_IGNORE_VENDOR_IDS = frozenset({"10de", "1002", "8086"})


def _normalize_vendor_id(vendor_id):
    if vendor_id is None:
        return ""
    s = str(vendor_id).strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    return s


def _is_gpu_class(class_code):
    """PCI display/GPU class: 0x03xxxx (base class 0x03)."""
    if class_code is None:
        return False
    try:
        s = str(class_code).strip().lower()
        if s.startswith("0x"):
            v = int(s, 16)
        else:
            v = int(s, 16) if all(c in "0123456789abcdef" for c in s) else int(s)
        return ((v >> 16) & 0xFF) == 0x03
    except (TypeError, ValueError):
        return False


def _is_relaxable_gpu(rec):
    """True for NVIDIA/AMD/Intel class-0x03 GPU endpoints eligible for speed ignore."""
    if not isinstance(rec, dict):
        return False
    if not _is_gpu_class(rec.get("class_code")):
        return False
    return _normalize_vendor_id(rec.get("vendor_id")) in _GPU_SPEED_IGNORE_VENDOR_IDS


def _bdfs_eligible_for_gpu_speed_ignore(records):
    """GPU (NVIDIA/AMD/Intel) + parent DSP + siblings under that DSP.

    ASPM/DPM idle downclock (and Intel Arc endpoint reporting quirks) change the
    observed speed on the whole link; ignoring only the GPU function would still
    fail the parent DSP and multifunction siblings (e.g. 0x0403). Width never skipped.
    """
    by_bdf = {}
    for r in records or []:
        if not isinstance(r, dict):
            continue
        bdf = r.get("device_bdf")
        if bdf:
            by_bdf[bdf] = r
    eligible = set()
    for bdf, rec in by_bdf.items():
        if not _is_relaxable_gpu(rec):
            continue
        eligible.add(bdf)
        parent = rec.get("parent")
        if parent:
            eligible.add(parent)
            pref = by_bdf.get(parent) or {}
            for child in pref.get("children") or []:
                if child:
                    eligible.add(child)
    return eligible


def _should_skip_link_field(rec, field, ignore_link_speed=False, ignore_gpu_link_speed=False, speed_ignore_bdfs=None):
    """Relax current_speed only; never skip current_width / cap_*.

    ignore_link_speed: all devices' current_speed
    ignore_gpu_link_speed: NVIDIA/AMD/Intel GPU link group (GPU + DSP + siblings)
    """
    if field not in _SPEED_RELAXABLE_KEYS:
        return False
    if ignore_link_speed:
        return True
    if ignore_gpu_link_speed:
        if speed_ignore_bdfs is not None:
            bdf = rec.get("device_bdf") if isinstance(rec, dict) else None
            return bool(bdf and bdf in speed_ignore_bdfs)
        return _is_relaxable_gpu(rec if isinstance(rec, dict) else {})
    return False


def _is_summary_key(name):
    if not isinstance(name, str):
        return False
    if name in _COMPARE_ERRINFO_SLOT_NAMES:
        return True
    if name.endswith("_summary") or name.startswith("dmesg_") or name.startswith("aer_"):
        return True
    return False

def _pruned_record(rec, ignore_link_speed=False, ignore_gpu_link_speed=False, speed_ignore_bdfs=None):
    if hasattr(rec, "_asdict"):
        rec = rec._asdict()
    else:
        rec = dict(rec) if rec is not None else {}
    children = rec.get("children")
    if isinstance(children, list):
        rec["children"] = sorted(children)
    out = {}
    for k in COMPARE_KEYS:
        if k not in rec:
            continue
        if _should_skip_link_field(
            rec, k,
            ignore_link_speed=ignore_link_speed,
            ignore_gpu_link_speed=ignore_gpu_link_speed,
            speed_ignore_bdfs=speed_ignore_bdfs,
        ):
            continue
        out[k] = rec[k]
    return out

def _pruned_for_compare(data, ignore_link_speed=False, ignore_gpu_link_speed=False):
    if isinstance(data, list):
        speed_ignore_bdfs = _bdfs_eligible_for_gpu_speed_ignore(data) if ignore_gpu_link_speed else None
        records = [
            _pruned_record(
                r,
                ignore_link_speed=ignore_link_speed,
                ignore_gpu_link_speed=ignore_gpu_link_speed,
                speed_ignore_bdfs=speed_ignore_bdfs,
            )
            for r in data
        ]
        def sort_key(r):
            switchid = r.get("switchid")
            try:
                switchid = int(switchid)
            except (TypeError, ValueError):
                switchid = 10**9
            return (switchid, r.get("device_bdf") or "", r.get("type") or "", r.get("device_id") or "")
        return sorted(records, key=sort_key)
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            if _is_summary_key(k):
                out[k] = v
        if "error_info" in data and isinstance(data["error_info"], list):
            out["error_info"] = data["error_info"]
        return out
    return data

def compare_switchinfo_files(std_path, cur_path, ignore_link_speed=False, ignore_gpu_link_speed=False):
    std_raw = read_data_file(std_path)
    cur_raw = read_data_file(cur_path)
    std_pruned = _pruned_for_compare(std_raw, ignore_link_speed=ignore_link_speed, ignore_gpu_link_speed=ignore_gpu_link_speed)
    cur_pruned = _pruned_for_compare(cur_raw, ignore_link_speed=ignore_link_speed, ignore_gpu_link_speed=ignore_gpu_link_speed)
    if std_pruned == cur_pruned:
        return ("IDENTICAL", [])
    diff_keys = set()
    if isinstance(std_pruned, list) and isinstance(cur_pruned, list):
        std_map = {r.get("device_bdf"): r for r in std_pruned}
        cur_map = {r.get("device_bdf"): r for r in cur_pruned}
        for bdf in set(std_map.keys()) | set(cur_map.keys()):
            if std_map.get(bdf) != cur_map.get(bdf):
                diff_keys.add(f"bdf:{bdf}")
                d1 = std_map.get(bdf) or {}
                d2 = cur_map.get(bdf) or {}
                for fk in set(d1.keys()) | set(d2.keys()):
                    if d1.get(fk) != d2.get(fk):
                        diff_keys.add(fk)
    elif isinstance(std_pruned, dict) and isinstance(cur_pruned, dict):
        for k in set(std_pruned.keys()) | set(cur_pruned.keys()):
            if std_pruned.get(k) != cur_pruned.get(k):
                diff_keys.add(k)
    else:
        diff_keys.add("$type")
    return ("DIFF", sorted(diff_keys))

device = namedtuple('device', ['device_bdf', 'device_id', 'vendor_id', 'type', 'class_code',
                               'cap_speed', 'cap_width', 'current_speed', 'current_width', 'driver', 'slot', 'switchid',
                               'devsta', 'uesta', 'cesta', 'parent', 'children'])

class PCIEUtils:
    def __init__(self, logger, mode='local', ip='192.168.10.67', username='root', password='1', port=22):
        self.logger = logger
        self.mode = mode
        self.ip = ip
        self.username = username
        self.password = password
        self.port = port

    def callcmd(self, command, timeout=120, retry=3, ignore=False):
        # if self.mode == 'local':
        return callcmd(self.logger, command, timeout=timeout, retry=retry, ignore=ignore)
        # else:
            # return remote_cmd(self.logger, command, ip=self.ip, username=self.username, password=self.password, port=self.port, real_time_output=False, save_path=None, save_mode="w", encoding="utf-8", retry_times=3, get_pty=False)

    def get_vendor_deviceid(self, bdf):
        vendor_id, device_id = '', ''
        ret, msg = self.callcmd(f"cat {syspath}{bdf}/vendor")
        if ret:
            vendor_id = msg.strip().lower()
            if vendor_id.startswith('0x'):
                vendor_id = vendor_id[2:]
        else:
            self.logger.error(f"no vendor id found, detail is {msg}")

        ret, msg = self.callcmd(f"cat {syspath}{bdf}/device")
        if ret:
            device_id = msg.strip().lower()
            if device_id.startswith('0x'):
                device_id = device_id[2:]
        else:
            self.logger.error(f"no device id found, detail is {msg}")
        return f"{vendor_id}", f"{device_id}"

    def get_parent_device(self, bdf):
        ret, msg = self.callcmd(
            f"ls -d /sys/bus/pci/devices/*/{bdf}/ | egrep '(([0-9a-f]+:)+[0-9a-f]{{2}}.[0-7]/){{2}}' | awk -F/ '{{print $((NF-2))}}'"
        )
        if 'No such file or directory' in msg:
            msg = ''
        else:
            msg = msg.strip()
        return msg

    def get_children_device(self, bdf):
        ret, msg = self.callcmd(
            f"ls -d /sys/bus/pci/devices/{bdf}/*/ | egrep '(([0-9a-f]+:)+[0-9a-f]{{2}}.[0-7]/){{2}}' | awk -F/ '{{print $((NF-1))}}'"
        )
        if 'No such file or directory' in msg:
            msg = []
        else:
            msg = msg.strip().split()
        return msg

    def get_speed_width(self, bdf):
        cap_speed, cap_width, cur_speed, cur_width = '', '', '', ''
        ret_cap, lnkcap = self.callcmd(f"setpci -s {bdf} CAP_EXP+0x0c.l")
        ret_sta, lnksta = self.callcmd(f"setpci -s {bdf} CAP_EXP+0x12.w")
        if not (ret_cap and ret_sta):
            self.logger.error(f"get speed/width failed for {bdf}")
        else:
            cap_speed_code = int(lnkcap.strip(), 16) & 0xF
            cap_width_code = (int(lnkcap.strip(), 16) >> 4) & 0x3F
            cur_speed_code = int(lnksta.strip(), 16) & 0xF
            cur_width_code = (int(lnksta.strip(), 16) >> 4) & 0x3F
            speed_map = {1: '2.5GT/s', 2: '5GT/s', 3: '8GT/s', 4: '16GT/s', 5: '32GT/s', 6: '64.0GT/s'}
            cap_speed = speed_map.get(cap_speed_code, f'Gen{cap_speed_code}')
            cur_speed = speed_map.get(cur_speed_code, f'Gen{cur_speed_code}')
            cap_width = f"x{cap_width_code}"
            cur_width = f"x{cur_width_code}"
        return [cap_speed, cap_width, cur_speed, cur_width]

    def get_driver(self, bdf):
        driver_file = os.path.join(f'{syspath}', f'{bdf}', 'driver')
        if os.path.exists(driver_file):
            # ret, msg = self.callcmd(f"readlink {syspath}{bdf}/driver")
            ret, msg = self.callcmd(f"readlink {driver_file}")
            if ret:
                msg = msg.strip().split('/')[-1]
                if msg:
                    return msg
        devtype = self.check_bdf_type(bdf)
        # switchid = self.get_switchid(bdf)
        self.logger.warning(f"no driver found for {bdf}, devtype is {devtype}")
        return ''

    def check_bdf_type(self, bdf):
        ret, msg = self.callcmd(f"echo $(( (0x$(setpci -s {bdf} CAP_EXP+2.w) >> 4) & 0xF ))")
        if ret:
            if msg.strip() == '0':
                return self.check_iep_type(bdf)
            elif msg.strip() == '1':
                return 'Legacy PCIe Endpoint'
            elif msg.strip() == '6':
                child_bdf = self.get_children_device(bdf)
                if child_bdf:
                    child_type = self.check_iep_type(child_bdf[0])
                    iep_list = ['MEP', 'DMA', 'NTB']
                    if child_type in iep_list:
                        return ['MEP_IDSP', 'DMA_IDSP', 'NTB_IDSP'][iep_list.index(child_type)]             
                return 'DSP'
            elif msg.strip() == '5':
                return 'USP'
            elif msg.strip() == '4':
                return 'Root Port'
        return None

    def check_iep_type(self, bdf):
        # 检查IEP的类型
        vendor_id, device_id = self.get_vendor_deviceid(bdf)    
        Type = 'EP'
        if f'{vendor_id}:{device_id}' == dma_vd:
            Type = 'DMA'
        elif f'{vendor_id}:{device_id}' == mep_vd:
            Type = 'MEP'
        elif f'{vendor_id}:{device_id}' == ntb_vd:
            Type = 'NTB'
        elif f'{vendor_id}:{device_id}' == iep_vd:
            subvid, subdid = self.get_subsys_vendor_deviceid(bdf)
            if f'{subvid}:{subdid}' == dma_sub_vd:
                Type = 'DMA'
            if f'{subvid}:{subdid}' == mep_sub_vd:
                Type = 'MEP'
            if f'{subvid}:{subdid}' == ntb_sub_vd:
                Type = 'NTB'
        return Type

    def get_subsys_vendor_deviceid(self, bdf):
        vendor_id, device_id = '', ''
        ret, msg = self.callcmd(f"cat {syspath}{bdf}/subsystem_vendor")
        if ret:
            vendor_id = msg.strip().lower()
            if vendor_id.startswith('0x'):
                vendor_id = vendor_id[2:]
        else:
            self.logger.error(f"no vendor id found, detail is {msg}")

        ret, msg = self.callcmd(f"cat {syspath}{bdf}/subsystem_device")
        if ret:
            device_id = msg.strip().lower()
            if device_id.startswith('0x'):
                device_id = device_id[2:]
        else:
            self.logger.error(f"no device id found, detail is {msg}")
        return f"{vendor_id}", f"{device_id}"

    def get_dmidecode_slots(self):
        slotmap = {}
        try:
            ret, dmiout = self.callcmd("dmidecode -t slot")
            # dmiout = dmiout.decode("utf-8")
            slots = []
            slot = None
            for line in dmiout.splitlines():
                line = line.strip()
                if line == "System Slot Information":
                    slot = {}
                if ": " in line:
                    k, v = line.split(": ", 1)
                    slot[k] = v
                if slot and not line:
                    slots.append(slot)
                    slot = {}
            if slot and not line:
                slots.append(slot)
            for slot in slots:
                try:
                    addr = slot["Bus Address"].lower()
                    slotmap[addr] = {
                        "designation": slot["Designation"],
                        "type": slot["Type"],
                    }
                except KeyError:
                    # skip
                    pass
        except Exception:
            pass
        return slotmap

    def get_classcode(self, bdf):
        devicepath = os.path.join(f'{syspath}', f'{bdf}', 'class')
        ret, classcode = self.callcmd(f"cat {devicepath}")
        if ret:
            classcode = classcode.strip()
        return classcode

    def get_aer_devsta(self, bdf):
        ret_devsta, devsta = self.callcmd(f"setpci -s {bdf} CAP_EXP+0x0a.w")
        ret_ue, uesta = self.callcmd(f"setpci -s {bdf} ECAP_AER+0x04.l")
        ret_ce, cesta = self.callcmd(f"setpci -s {bdf} ECAP_AER+0x10.l")
        if not ret_ue:
            uesta = 'aer cap not found'
        if not ret_ce:
            cesta = 'aer cap not found'
        return {
            'DevSta': parse_devsta(devsta.strip()),
            'UESta': parse_uesta(uesta.strip()),
            'CESta': parse_cesta(cesta.strip()),
        }

    def check_error(self, bdf):
        ret_devsta, devsta = self.callcmd(f"setpci -s {bdf} CAP_EXP+0x0a.w")
        ret_ue, uesta = self.callcmd(f"setpci -s {bdf} ECAP_AER+0x04.l")
        ret_ce, cesta = self.callcmd(f"setpci -s {bdf} ECAP_AER+0x10.l")
        if not ret_ue:
            uesta = 'aer cap not found'
        if not ret_ce:
            cesta = 'aer cap not found'
        return {
            'DevSta': parse_devsta(devsta.strip()),
            'UESta': parse_uesta(uesta.strip()),
            'CESta': parse_cesta(cesta.strip()),
        }

    def get_device(self, bdf, switchid):
        vendor_id, device_id = self.get_vendor_deviceid(bdf)
        class_code = self.get_classcode(bdf)
        time.sleep(.1)
        cap_speed, cap_width, current_speed, current_width = self.get_speed_width(bdf)
        parent = self.get_parent_device(bdf)
        children = self.get_children_device(bdf)
        Type = self.check_bdf_type(bdf)

        # 采集阶段只按「本端 cap」提示；最终判定用链路两端 min-cap（见 audit）。
        # 本端 cap 高于对端时 current 低于本端 cap 是正常的，故一律 WARNING，不在此处 ERROR。
        if cap_speed != current_speed:
            self.logger.warning(
                f"sw-{switchid}:{Type}:{bdf} speed not match own cap "
                f"(final judge uses link min-cap), "
                f"cap_speed: {cap_speed}, current_speed: {current_speed}"
            )
        if cap_width != current_width:
            self.logger.warning(
                f"sw-{switchid}:{Type}:{bdf} width not match own cap "
                f"(final judge uses link min-cap), "
                f"cap_width: {cap_width}, current_width: {current_width}"
            )
        driver = self.get_driver(bdf)
        slots = self.get_dmidecode_slots()
        slot = slots.get(bdf, '')
        if slot:
            slot = slot['designation']
        errorsta = self.get_aer_devsta(bdf)
        devsta = errorsta['DevSta']
        cesta = errorsta['CESta']
        uesta = errorsta['UESta']
        switchid = switchid

        return device(bdf, device_id, vendor_id, Type, class_code, cap_speed,
                    cap_width, current_speed, current_width, driver, slot, switchid, devsta, uesta, cesta, parent, children)

    def get_all_device(self, bdf):
        """
        :param bdf: usp bdf
        :return:
        """
        ret, dsp = self.callcmd(
                        f"ls -d /sys/bus/pci/devices/{bdf}/*/ | egrep '(([0-9a-f]+:)+[0-9a-f]{{2}}.[0-7]/){{2}}' | awk "
                        f"-F/ '{{print $((NF-1))}}'")
        if 'No such file or directory' in dsp:
            dsp = []
        else:
            dsp = dsp.strip().split()

        ret, ep = self.callcmd(
                        f"ls -d /sys/bus/pci/devices/{bdf}/*/*/ | egrep '(([0-9a-f]+:)+[0-9a-f]{{2}}.[0-7]/){{3}}' | "
                        f"awk -F/ '{{print $((NF-1))}}'")
        if 'No such file or directory' in ep:
            ep = []
        else:
            ep = ep.strip().split()

        return [bdf, dsp, ep]


    def check_bdf_type_from_file(self, bdf, filename):
        switchinfo = read_data_file(filename)
        device = next((d for d in switchinfo if d.get('device_bdf') == bdf), None)
        if device is None:
            self.logger.error(f"{bdf} not found in {filename}")
            return 'unknown'
        else:
            return device.get('type')

    def get_device_info(self, ep, switchid, q):
        # logger = logging.getLogger(logger_name) if isinstance(logger_name, str) else logger_name
        # devtype = check_bdf_type(ep)
        device = self.get_device(ep, switchid)
        if device:
            q.put(device)
        else:
            q.put(None)

    def get_switch_info(self):
        devices = []
        ret, msg = self.callcmd(f"lspci -Dnd {switch_vendorid}: | awk '{{if($2==\"0604:\")print $1}}'")
        if ret:
            switchinfo = msg.strip().split('\n')
        else:
            raise RuntimeError(f"lspci query failed: {msg}")
        usplist = []
        for dev in switchinfo:
            devtype = self.check_bdf_type(dev)
            if devtype == 'USP':
                usplist.append(dev)
        usplist = sorted(usplist)
        if len(usplist) == 0:
            raise RuntimeError(f"no switch upstream port found for vendor {switch_vendorid}")
        processes = []
        q = Queue()
        for usp in usplist:
            switchid = usplist.index(usp)
            uspbdf, dspbdf_list, epbdf_list = self.get_all_device(usp)
            devices.append(self.get_device(usp, switchid))
            # add by sun 20260108
            rpbdf = self.get_parent_device(uspbdf)
            devices.insert(-1, self.get_device(rpbdf, switchid))
            # end add by sun 20260108
            processes += [Process(target=self.get_device_info, args=(ep, switchid, q)) for ep in epbdf_list]
            processes += [Process(target=self.get_device_info, args=(dsp, switchid, q)) for dsp in dspbdf_list]
        for p in processes:
            p.start()
        process_copy = processes[:]
        while True:
            alive = False
            for p in process_copy[:]:
                if p.is_alive():
                    alive = True
                else:
                    process_copy.remove(p)
            while not q.empty():
                d = q.get()
                if d:
                    devices.append(d)
            if not alive and len(process_copy) == 0:
                break
        return devices
    
    def check_aer_ce(self, switchid, aer, errortype, devicetype, bdf, skip_error='AdvNonFatalErr'):
        # Informational '+' bits that are not failures:
        #   AdvNonFatalErr (CESta advisory), AuxPwr (DevSta: aux power detected).
        if isinstance(skip_error, (list, tuple, set)):
            skip_flags = set(skip_error)
        else:
            skip_flags = {skip_error} if skip_error else set()
        skip_flags.add("AuxPwr")
        err_msg = ''
        fail_status = 0
        found_other_flags = []
        found_cmpltto = False
        for v in aer[:]:
            if not v.endswith('+'):
                aer.remove(v)
                continue
            flag_name = v[:-1]
            if flag_name == 'CmpltTO':
                found_cmpltto = True
                continue
            if flag_name in skip_flags:
                aer.remove(v)
                continue
            found_other_flags.append(v)
        if found_cmpltto:
            fail_status |= 64
        if found_other_flags:
            # DevSta → bit 128; CESta/UESta non-CmpltTO → bit 16
            if str(errortype).lower() == "devsta":
                fail_status |= 128
            else:
                fail_status |= 16
        if fail_status != 0:
            label = _STA_LABELS.get(str(errortype).lower(), errortype)
            # DevSta-only: warn (environments currently noisy); CE/CmpltTO stay errors.
            is_devsta_only = (fail_status & ~128) == 0 and (fail_status & 128)
            err_msg = (
                f"sw-{switchid}:{devicetype}:{bdf} {label} check "
                f"{'warning' if is_devsta_only else 'failed'}, "
                f"found: {aer}"
            )
            if is_devsta_only:
                self.logger.warning(err_msg)
            else:
                self.logger.error(err_msg)
        return fail_status, err_msg

    def check_switchinfo(self, switch_std, switch_cur, devsta_index=False, ce_index=False, ue_index=False, ignore_mep_driver=False, ignore_link_speed=False, ignore_gpu_link_speed=False):
        '''
        check switch info
        :param switch_std: standard switch info filename
        :param switch_cur: current switch info filename
        :param devsta_index: check devsta index
        :param ce_index: check ce index
        :param ue_index: check ue index
        :param ignore_mep_driver: skip driver check for MEP devices
        :param ignore_link_speed: skip current_speed vs baseline for all devices (width still checked)
        :param ignore_gpu_link_speed: skip current_speed vs baseline for NVIDIA/AMD/Intel GPU link group (GPU+DSP+siblings); width still checked
        :return: True if switch info is correct, False otherwise
        '''
        switchinfo_std = read_data_file(switch_std)
        switchinfo_cur = read_data_file(switch_cur)

        std_map = {d.get('device_bdf'): d for d in switchinfo_std}
        cur_map = {d.get('device_bdf'): d for d in switchinfo_cur}
        fail_status = 0
        # slots: lost / speed / width / driver / CESta / other / CmpltTO / DevSta
        error_info = [[] for _ in range(len(ERROR_INFO_SLOTS))]
        slot_other = ERROR_INFO_SLOTS["other_error"]
        slot_ce = ERROR_INFO_SLOTS["ce_error"]
        slot_devsta = ERROR_INFO_SLOTS["devsta_error"]
        slot_cmpltto = ERROR_INFO_SLOTS["aer_cmpltto"]
        slot_driver = ERROR_INFO_SLOTS["driver_lost_or_mismatch"]
        slot_speed = ERROR_INFO_SLOTS["current_speed_not_match_cap_speed"]
        slot_width = ERROR_INFO_SLOTS["current_width_not_match_cap_width"]
        speed_ignore_bdfs = None
        if ignore_gpu_link_speed:
            speed_ignore_bdfs = (
                _bdfs_eligible_for_gpu_speed_ignore(switchinfo_cur)
                | _bdfs_eligible_for_gpu_speed_ignore(switchinfo_std)
            )
        # 绝对 min-cap：USP/RP 始终查 speed+width；DSP/EP 也查，但 GPU ignore 可跳过 speed
        abs_fail, abs_speed, abs_width = audit_critical_upstream_links(
            switchinfo_cur,
            logger=self.logger,
            ignore_link_speed=bool(ignore_link_speed),
            ignore_gpu_link_speed=bool(ignore_gpu_link_speed),
            speed_ignore_bdfs=speed_ignore_bdfs,
        )
        if abs_fail:
            fail_status |= abs_fail
            error_info[slot_speed].extend(abs_speed)
            error_info[slot_width].extend(abs_width)
        all_keys = set(std_map.keys()) | set(cur_map.keys())
        for bdf in sorted(all_keys):
            d_std = std_map.get(bdf)
            d_cur = cur_map.get(bdf)
            devicetype = self.check_bdf_type(bdf)
            switchid = d_std.get('switchid') if d_std is not None else None
            if d_cur is None or d_std is None:
                filename, config_type = (switch_cur, 'standard') if d_cur else (switch_std, 'current')
                devicetype = self.check_bdf_type_from_file(bdf, filename)
                err_msg = f"sw-{switchid}:{devicetype}:{bdf} lost in {config_type} config"
                self.logger.error(err_msg)
                fail_status |= 1
                error_info[ERROR_INFO_SLOTS["switch_or_ep_lost"]].append(err_msg)
                continue

            ignore_driver_for_this_dev = bool(ignore_mep_driver and devicetype == 'MEP')
            skip_speed = _should_skip_link_field(
                d_cur if isinstance(d_cur, dict) else {},
                "current_speed",
                ignore_link_speed=ignore_link_speed,
                ignore_gpu_link_speed=ignore_gpu_link_speed,
                speed_ignore_bdfs=speed_ignore_bdfs,
            )
            keys_union = set(d_std.keys()) | set(d_cur.keys())
            for k in keys_union:
                v_std = d_std.get(k)
                v_cur = d_cur.get(k)
                if v_std != v_cur:
                    if k not in ['devsta', 'cesta', 'uesta']:
                        if k == 'driver' and ignore_driver_for_this_dev:
                            continue
                        # Relax current_speed only; current_width / cap_* always enforced.
                        if k in _SPEED_RELAXABLE_KEYS and skip_speed:
                            self.logger.warning(
                                f"sw-{switchid}:{devicetype}:{bdf}.{k} differs "
                                f"(std={v_std}, cur={v_cur}) but ignored by link-speed policy"
                            )
                            continue
                        err_msg = f"sw-{switchid}:{devicetype}:{bdf}.{k} check failed, std is {v_std}, cur is {v_cur}"
                        self.logger.error(err_msg)
                        if k in ['current_speed', 'cap_speed']:
                            fail_status |= 2
                            error_info[ERROR_INFO_SLOTS["current_speed_not_match_cap_speed"]].append(err_msg)
                        elif k in ['current_width', 'cap_width']:
                            fail_status |= 4
                            error_info[ERROR_INFO_SLOTS["current_width_not_match_cap_width"]].append(err_msg)
                        elif k == 'driver':
                            fail_status |= 8
                            error_info[slot_driver].append(err_msg)
                        else:
                            fail_status |= 32
                            error_info[slot_other].append(err_msg)
                if (k == 'uesta' and ue_index) or (k == 'cesta' and ce_index) or (k == 'devsta' and devsta_index):
                    v_cur_l = (v_cur or "").split()
                    error_code, err_msg = self.check_aer_ce(switchid, v_cur_l, k, devicetype, bdf)
                    # CESta (and UESta non-CmpltTO) → ce_error; DevSta → warn-only (still recorded)
                    if error_code & 16:
                        fail_status |= 16
                        error_info[slot_ce].append(err_msg)
                    if error_code & 128:
                        # Record DevSta for Excel/summary; do not fail the iteration.
                        error_info[slot_devsta].append(err_msg)
                    if error_code & 64:
                        fail_status |= 64
                        error_info[slot_cmpltto].append(err_msg)
                    continue
                if k == 'driver' and devicetype == 'MEP':
                    if ignore_driver_for_this_dev:
                        continue
                    if v_cur == '':
                        err_msg = f"sw-{switchid}:{devicetype}:{bdf}.{k} lost driver"
                        self.logger.error(err_msg)
                        fail_status |= 8
                        error_info[slot_driver].append(err_msg)
                        continue

        if error_info[slot_devsta] and fail_status == 0:
            self.logger.warning(
                "DevSta issues recorded as warnings only (not counted as failure): %s",
                len(error_info[slot_devsta]),
            )
        if fail_status != 0:
            headline = summarize_min_cap_faults(
                error_info[slot_speed], error_info[slot_width], limit=3,
            )
            if headline:
                self.logger.error("switchinfo check failed reason: %s", headline)
            self.logger.error("switchinfo check -------------------------------------------------- [Failed]")
            return fail_status, error_info
        else:
            self.logger.info("switchinfo check -------------------------------------------------- [Passed]")
            return 0, error_info

def parse_cesta(cesta_hex):
    if not cesta_hex or not re.match(r'^[0-9A-Fa-f]+$', cesta_hex):
        return ''

    v = int(cesta_hex, 16)
    flags = [
        ("RxErr", 0),
        ("BadTLP", 6),
        ("BadDLLP", 7),
        ("Rollover", 8),
        ("Timeout", 12),
        ("AdvNonFatalErr", 13),
    ]
    parts = []
    for name, bit in flags:
        parts.append(f"{name}{['-', '+'][ (v >> bit) & 1 ]}")
    return " ".join(parts)

def parse_devsta(devsta_hex):
    if not devsta_hex or not re.match(r'^[0-9A-Fa-f]+$', devsta_hex):
        return ''
    v = int(devsta_hex, 16)
    flags = [
        ("CorrErr", 0),
        ("NonFatalErr", 1),
        ("FatalErr", 2),
        ("UnsupReq", 3),
        ("AuxPwr", 4),
        ("TransPend", 5),
    ]
    parts = []
    for name, bit in flags:
        parts.append(f"{name}{['-', '+'][ (v >> bit) & 1 ]}")
    return " ".join(parts)

def parse_uesta(uesta_hex):
    if not uesta_hex or not re.match(r'^[0-9A-Fa-f]+$', uesta_hex):
        return ''
    v = int(uesta_hex, 16)
    flags = [
        ("DLP", 0),
        ("SDES", 1),
        ("TLP", 2),
        ("FCP", 3),
        ("CmpltTO", 4),
        ("CmpltAbrt", 5),
        ("UnxCmplt", 6),
        ("RxOF", 7),
        ("MalfTLP", 8),
        ("ECRC", 9),
        ("UnsupReq", 10),
        ("ACSViol", 13),
    ]
    parts = []
    for name, bit in flags:
        parts.append(f"{name}{['-', '+'][ (v >> bit) & 1 ]}")
    return " ".join(parts)


def normalize_switchinfo_record(record):
    if hasattr(record, "_asdict"):
        record = record._asdict()
    else:
        record = dict(record)
    if isinstance(record.get("children"), list):
        record["children"] = sorted(record["children"])
    return record


def sort_switchinfo_records(records):
    normalized_records = [normalize_switchinfo_record(record) for record in records]

    def sort_key(record):
        switchid = record.get("switchid")
        try:
            switchid = int(switchid)
        except (TypeError, ValueError):
            switchid = sys.maxsize
        return (
            switchid,
            record.get("device_bdf") or "",
            record.get("type") or "",
            record.get("device_id") or "",
        )

    return sorted(normalized_records, key=sort_key)

def remote_get_check_switchinfo(logger, host, username, password, vendor="205e", save_file="switchinfo.json", retry_times=1, devsta_index=1, ce_index=1, ue_index=0, check_info=1, ignore_mep_driver=0, ignore_link_speed=0, ignore_gpu_link_speed=0, download_local_path=None):
    client = ssh_client(logger, host, username, password)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    payload = [
        ("switchinfo.py", "/home/switchinfo.py"),
        ("ssh.py", "/home/ssh.py"),
        ("ssh_ops.py", "/home/ssh_ops.py"),
        # Compat shims (older remote scripts / flat imports).
        ("local_client.py", "/home/local_client.py"),
        ("remote_client.py", "/home/remote_client.py"),
        ("filemanager.py", "/home/filemanager.py"),
        ("logger.py", "/home/logger.py"),
    ]
    for local_name, remote_path in payload:
        local_path = os.path.join(base_dir, local_name)
        if not os.path.exists(local_path):
            raise FileNotFoundError(local_path)
        client.upload_file(local_path, remote_path)
    extra = ""
    if ignore_mep_driver:
        extra += " --ignore-mep-driver 1"
    if ignore_link_speed:
        extra += " --ignore-link-speed 1"
    if ignore_gpu_link_speed:
        extra += " --ignore-gpu-link-speed 1"
    ret, errlog = client.execute_command(f"cd /home;python3 /home/switchinfo.py --switch-vendor {vendor} --save-file {save_file} --devsta-index {devsta_index} --ce-index {ce_index} --ue-index {ue_index} --check-info {check_info}{extra}", real_time_output=True, retry_times=retry_times)
    ret = normalize_remote_rc(ret)
    if isinstance(download_local_path, str) and download_local_path:
        remote_switchinfo = f"/home/{save_file}"
        try:
            client.download_file(remote_switchinfo, download_local_path)
        except Exception as e:
            logger.error(f"download switchinfo ({remote_switchinfo} -> {download_local_path}) failed: {e}")
    return ret

def _drop_file(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def switch_not_found_error_info(message):
    """Named error_info for a collect that never saw a switch upstream port."""
    ei = {name: [] for name in ERROR_INFO_SLOTS}
    ei["switch_or_ep_lost"] = [str(message)]
    return ei


def local_get_check_switchinfo(logger, vendor="205e", save_file="switchinfo.json", devsta_index=1, ce_index=1, ue_index=0, check_info=1, ignore_mep_driver=0, ignore_link_speed=0, ignore_gpu_link_speed=0):
    global switch_vendorid
    switch_vendorid = vendor
    # Drop the previous round's files first. A crashed collect must not be
    # classified from a leftover DevSta-only error_info.json, and must not
    # download the previous round's switchinfo.json as if it were this round.
    _drop_file("error_info.json")
    cur_path = f"/home/{save_file}"
    _drop_file(cur_path)
    sw_instance = PCIEUtils(logger, mode='local')
    try:
        switchinfo = sort_switchinfo_records(sw_instance.get_switch_info())
    except RuntimeError as exc:
        logger.error("%s", exc)
        save_data_file(switch_not_found_error_info(exc), "error_info.json")
        return 1
    save_data_file(switchinfo, cur_path)

    # 基线采集（check_info=0）也要拦绝对 min-cap 异常，否则坏快照会污染 std。
    abs_fail, abs_speed, abs_width = audit_critical_upstream_links(
        switchinfo,
        logger=logger,
        ignore_link_speed=bool(ignore_link_speed),
        ignore_gpu_link_speed=bool(ignore_gpu_link_speed),
    )
    if abs_fail and not check_info:
        ei = {name: [] for name in ERROR_INFO_SLOTS}
        ei["current_speed_not_match_cap_speed"] = list(abs_speed)
        ei["current_width_not_match_cap_width"] = list(abs_width)
        save_data_file(ei, "error_info.json")
        headline = summarize_min_cap_faults(ei, limit=3)
        logger.error(
            "switchinfo baseline rejected: link below min-cap%s",
            (" — " + headline) if headline else "",
        )
        for msg in list(abs_speed) + list(abs_width):
            logger.error("  link fault: %s", msg)
        return normalize_remote_rc(abs_fail)
    
    if check_info:
        # Baseline must already exist. Never seed/overwrite during check_info=1 —
        # seeding from the current snapshot caused false IDENTICAL/pass after reboot.
        std_path = "/home/switchinfo_std.json"
        cur_path = f"/home/{save_file}"
        if not os.path.exists(std_path):
            logger.error(f"{std_path} missing; refuse to seed baseline during check")
            return 1
        ret, error_info = sw_instance.check_switchinfo(
            std_path, cur_path,
            devsta_index=bool(devsta_index), ce_index=bool(ce_index),
            ue_index=bool(ue_index), ignore_mep_driver=bool(ignore_mep_driver),
            ignore_link_speed=bool(ignore_link_speed),
            ignore_gpu_link_speed=bool(ignore_gpu_link_speed),
        )
        if os.path.exists("error_info.json"):
            os.remove("error_info.json")
        ei_dict = error_info_list_to_dict(error_info)
        # Persist on hard fail, or when warn-only slots (e.g. DevSta) have content.
        has_recorded = isinstance(ei_dict, dict) and any(ei_dict.get(k) for k in ei_dict)
        if ret != 0 or has_recorded:
            # Persist as named dict so controllers don't zip against ERROR_INFO_KEYS
            # (that list mixes host/boot/ipmi keys and mis-maps aer_cmpltto).
            save_data_file(ei_dict, "error_info.json")
        return normalize_remote_rc(ret)
    return 0

def main():
    parser = argparse.ArgumentParser(description="get switch info")
    parser.add_argument("host", nargs='?')
    parser.add_argument("username", nargs='?')
    parser.add_argument("password", nargs='?')
    parser.add_argument("--mode", choices=["remote", "local", "compare"], default="local")
    parser.add_argument("--compare", nargs=2, metavar=("STD_JSON", "CUR_JSON"), default=None,
                        help="compare two saved switchinfo json files (pruned), print IDENTICAL or DIFF <diff_keys>")
    parser.add_argument("--devsta-index", choices=[0, 1], default=1, type=int) # check DevSta (default on)
    parser.add_argument("--ce-index", choices=[0, 1], default=1, type=int) # check ce index
    parser.add_argument("--ue-index", choices=[0, 1], default=0, type=int) # check ue index
    parser.add_argument("--check-info", choices=[0, 1], default=1, type=int) # check switch info
    parser.add_argument("--ignore-mep-driver", choices=[0, 1], default=0, type=int) # ignore mep driver check
    parser.add_argument("--ignore-link-speed", choices=[0, 1], default=0, type=int,
                        help="skip current_speed vs baseline for all devices (current_width still checked)")
    parser.add_argument("--ignore-gpu-link-speed", choices=[0, 1], default=1, type=int,
                        help="skip current_speed vs baseline for NVIDIA/AMD/Intel GPU+parent DSP+siblings (default 1; width still checked)")
    parser.add_argument("--switch-vendor", default="205e")
    parser.add_argument("--save-file", default="switchinfo.json")
    parser.add_argument("--retry-times", default=1, type=int)

    logger = logging.getLogger('main')
    parse_args = parser.parse_args()

    if parse_args.compare is not None:
        std_path, cur_path = parse_args.compare
        try:
            status, diff_keys = compare_switchinfo_files(
                std_path, cur_path,
                ignore_link_speed=bool(parse_args.ignore_link_speed),
                ignore_gpu_link_speed=bool(parse_args.ignore_gpu_link_speed),
            )
        except Exception as e:
            print(f"COMPARE_ERROR {type(e).__name__}: {e}")
            sys.exit(2)
        if status == "IDENTICAL":
            print("IDENTICAL")
        else:
            joined = ",".join(str(k) for k in diff_keys[:64])
            print(f"DIFF {joined}")
        sys.exit(0 if status == "IDENTICAL" else 1)

    ret = 0
    if parse_args.mode == "remote":
        ret = remote_get_check_switchinfo(
            logger, parse_args.host, parse_args.username, parse_args.password,
            vendor=parse_args.switch_vendor, save_file=parse_args.save_file,
            retry_times=parse_args.retry_times, devsta_index=parse_args.devsta_index,
            ce_index=parse_args.ce_index, ue_index=parse_args.ue_index,
            check_info=parse_args.check_info, ignore_mep_driver=parse_args.ignore_mep_driver,
            ignore_link_speed=parse_args.ignore_link_speed,
            ignore_gpu_link_speed=parse_args.ignore_gpu_link_speed,
        )
    if parse_args.mode == "local":
        ret = local_get_check_switchinfo(
            logger, vendor=parse_args.switch_vendor, save_file=parse_args.save_file,
            devsta_index=parse_args.devsta_index, ce_index=parse_args.ce_index,
            ue_index=parse_args.ue_index, check_info=parse_args.check_info,
            ignore_mep_driver=parse_args.ignore_mep_driver,
            ignore_link_speed=parse_args.ignore_link_speed,
            ignore_gpu_link_speed=parse_args.ignore_gpu_link_speed,
        )
    sys.exit(normalize_remote_rc(ret))

if __name__ == '__main__':
    main()
