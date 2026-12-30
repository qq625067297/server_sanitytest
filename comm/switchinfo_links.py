# -*- coding: utf-8 -*-
"""Switchinfo 链路绝对健康审计（min-cap）与 GPU speed-ignore 策略。

从 ``comm/switchinfo.py`` 抽出与文件轮询/比较无关的一组纯函数：
设备类型判定、speed/width 归一、USP↔RP / DSP↔EP 链路配对、以及
``summarize_min_cap_faults`` / ``audit_critical_upstream_links``。
``switchinfo.py`` 以 ``from .switchinfo_links import *`` 再导出，
既有 ``from comm.switchinfo import ...`` 调用点不变。

本模块只依赖标准库（re），DUT 单文件部署时随 ``switchinfo.py`` 一起上传。
"""
from __future__ import annotations

import re

__all__ = [
    "_SPEED_RANK",
    "_norm_type",
    "_is_usp_type",
    "_is_root_port_type",
    "_is_dsp_type",
    "_is_endpoint_type",
    "_is_critical_upstream_type",
    "_speed_rank",
    "_speed_label_with_gen",
    "_width_lanes",
    "_min_cap_speed",
    "_min_cap_width",
    "_peer_for_usp_rp",
    "_dsp_ep_pairs",
    "unusable_snapshot_reasons",
    "snapshot_file_health_reasons",
    "live_config_unusable",
    "live_config_unread",
    "liveness_probe_bdfs",
    "_pick_link_report_end",
    "_audit_link_pair",
    "summarize_min_cap_faults",
    "audit_critical_upstream_links",
    "_GPU_SPEED_IGNORE_VENDOR_IDS",
    "_normalize_vendor_id",
    "_is_gpu_class",
    "_is_relaxable_gpu",
    "_bdfs_eligible_for_gpu_speed_ignore",
]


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


def _id_unusable(value) -> bool:
    text = str(value or "").strip().lower().replace("0x", "")
    return (not text) or text in ("ffff", "ffffffff")


def _type_unknown(rec) -> bool:
    typ = rec.get("type") if isinstance(rec, dict) else None
    return typ is None or str(typ).strip() == ""


def _id_blank(value) -> bool:
    return not str(value or "").strip()


def live_config_unread(cfg_vendor_id, cfg_device_id, header_type) -> bool:
    """True when the live config read did not return vendor, device, or header.

    A timeout or short read leaves these fields empty. That is a failed read,
    not a config header of ffff.
    """
    return (
        _id_blank(cfg_vendor_id)
        or _id_blank(cfg_device_id)
        or _id_blank(header_type)
    )


def live_config_unusable(cfg_vendor_id, cfg_device_id, header_type) -> bool:
    """True when a live config read shows a dead or unreadable header.

    Empty fields are unread, and are reported separately from ffff / header 7f.
    Callers that must fail closed should treat unread as a failure too.
    """
    if live_config_unread(cfg_vendor_id, cfg_device_id, header_type):
        return False
    if _id_unusable(cfg_vendor_id) or _id_unusable(cfg_device_id):
        return True
    text = str(header_type or "").strip().lower().replace("0x", "")
    try:
        header = int(text, 16)
    except ValueError:
        return True
    return (header & 0x7F) == 0x7F


_LIVE_CONFIG_KEYS = ("cfg_vendor_id", "cfg_device_id", "header_type")


def _record_config_unread(rec) -> bool:
    """Missing keys or empty live fields mean the config read did not finish."""
    if any(key not in rec for key in _LIVE_CONFIG_KEYS):
        return True
    return live_config_unread(
        rec.get("cfg_vendor_id"), rec.get("cfg_device_id"), rec.get("header_type"),
    )


def _record_config_unusable(rec) -> bool:
    """Health uses live config fields only. Missing keys are unusable.

    Cached sysfs vendor/device IDs are not a fallback: a dead endpoint can
    still show the old IDs after enumeration.
    """
    if _record_config_unread(rec):
        return True
    return live_config_unusable(
        rec.get("cfg_vendor_id"), rec.get("cfg_device_id"), rec.get("header_type"),
    )


def _child_requires_dsp_width(child) -> bool:
    """A DSP width is required when the child is an endpoint or type is unknown.

    MEP stays excluded. A listed child missing from the snapshot is treated as
    requiring the link, so a failed type read cannot hide an x0 DSP.
    """
    if not isinstance(child, dict):
        return True
    if _type_unknown(child):
        return True
    return _is_endpoint_type(child.get("type"))


def _width_must_be_live(rec, by_bdf) -> bool:
    """Width is required only on ports that form a live link.

    DSP with no endpoint child is recorded and not failed here. MEP is
    switch-internal and is not judged by this width rule.
    """
    typ = rec.get("type")
    if _is_root_port_type(typ) or _is_usp_type(typ) or _is_endpoint_type(typ):
        return True
    if _type_unknown(rec):
        return True
    if not _is_dsp_type(typ):
        return False
    for child_bdf in rec.get("children") or []:
        child = by_bdf.get(child_bdf)
        if child is None or _child_requires_dsp_width(child):
            return True
    return False


def liveness_probe_bdfs(records) -> list:
    """BDFs whose live config and link width must still be readable."""
    rows = [rec for rec in (records or []) if isinstance(rec, dict)]
    by_bdf = {}
    for rec in rows:
        bdf = str(rec.get("device_bdf") or "").strip()
        if bdf:
            by_bdf[bdf] = rec
    out = []
    for rec in rows:
        bdf = str(rec.get("device_bdf") or "").strip()
        if bdf and _width_must_be_live(rec, by_bdf):
            out.append(bdf)
    return out


def unusable_snapshot_reasons(records) -> list:
    """Devices still on the tree whose config or link cannot be used.

    Live config vendor/device ffff, or header type 7f, means config space is
    dead even when sysfs still shows the cached IDs. Width unread or x0 is
    judged only on ports that form a live link. An unread PCIe type is unusable.
    """
    rows = [rec for rec in (records or []) if isinstance(rec, dict)]
    by_bdf = {}
    for rec in rows:
        bdf = str(rec.get("device_bdf") or "").strip()
        if bdf:
            by_bdf[bdf] = rec
    reasons = []
    for rec in rows:
        bdf = str(rec.get("device_bdf") or "").strip()
        if not bdf:
            continue
        typ = str(rec.get("type") or "?")
        if _record_config_unread(rec):
            reasons.append(
                "%s:%s 在设备树上，但配置空间未读到 (cfg_vendor=%s cfg_device=%s header=%s)"
                % (
                    typ, bdf,
                    rec.get("cfg_vendor_id") or "-",
                    rec.get("cfg_device_id") or "-",
                    rec.get("header_type") or "-",
                )
            )
            continue
        if _record_config_unusable(rec):
            reasons.append(
                "%s:%s 在设备树上，但配置空间不可用 (cfg_vendor=%s cfg_device=%s header=%s)"
                % (
                    typ, bdf,
                    rec.get("cfg_vendor_id") or "-",
                    rec.get("cfg_device_id") or "-",
                    rec.get("header_type") or "-",
                )
            )
            continue
        if _type_unknown(rec):
            reasons.append("%s:%s 在设备树上，但 PCIe 类型无法识别" % (typ, bdf))
            continue
        if not _width_must_be_live(rec, by_bdf):
            continue
        width = str(rec.get("current_width") or "").strip()
        if not width or _width_lanes(width) <= 0:
            reasons.append(
                "%s:%s 在设备树上，但链路不可用 (current_width=%s)"
                % (typ, bdf, width or "未读到")
            )
    return reasons


def snapshot_file_health_reasons(path) -> list:
    """Reasons a downloaded/published snapshot cannot be used as a healthy std.

    Missing, unreadable, or empty lists fail closed. Records without live
    config fields are unusable.
    """
    import json
    import os

    if not path or not os.path.isfile(path):
        return ["switchinfo snapshot missing: %s" % path]
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        return ["switchinfo snapshot unreadable: %s" % exc]
    if not isinstance(data, list) or not data:
        return ["switchinfo snapshot empty: %s" % path]
    if not any(
        isinstance(row, dict) and (row.get("device_bdf") or row.get("type"))
        for row in data
    ):
        return ["switchinfo snapshot has no devices: %s" % path]
    return unusable_snapshot_reasons(data)
