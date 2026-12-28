# -*- coding: utf-8 -*-
"""lt_loop 开测前链路检查。

只检查本场选定的端口。DSP/USP 的 LnkSta 必须已起来，下游外设配置空间可读；
有 diagnostics 映射时再读一次 Switch ``port N`` 的 Link Status / Width。
残留断链在任何 SBR、unbind 之前直接停测。
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .pcie_types import PortType, TestAborted, _normalize_pci_bdf
from .switch_ports import _is_switch_virtual_function

_UP_STATES = frozenset({"UP", "L0", "ACTIVE"})


def parse_switch_width(text: str) -> Optional[int]:
    """从 Switch ``Link Width`` 文本取出 lane 数。``x16`` / ``16`` 都可以。"""
    raw = (text or "").strip().lower()
    if not raw or raw in ("-", "unknown", "n/a"):
        return None
    m = re.search(r"(\d+)", raw)
    if not m:
        return None
    return int(m.group(1))


def switch_view_problem(detail: Optional[Dict[str, str]]) -> Optional[str]:
    """Switch 侧端口状态。读不到时返回 None，由宿主机 LnkSta 判定。"""
    if not detail:
        return None
    state = str(detail.get("state") or "").strip()
    width_txt = str(detail.get("width") or "").strip()
    speed = str(detail.get("speed") or "").strip()
    bits = []
    if state:
        bits.append("Link Status=%s" % state)
    if speed:
        bits.append("Link Speed=%s" % speed)
    if width_txt:
        bits.append("Link Width=%s" % width_txt)
    shown = " ".join(bits) if bits else "Switch 端口状态为空"
    if state and state.upper() not in _UP_STATES:
        return shown
    width = parse_switch_width(width_txt)
    if width is not None and width <= 0:
        return shown
    return None


def format_switch_view(detail: Optional[Dict[str, str]], info: Optional[Dict] = None) -> str:
    parts: List[str] = []
    if info:
        if info.get("switch_index") is not None:
            parts.append("switch=%s" % info.get("switch_index"))
        if info.get("port") is not None:
            parts.append("port=%s" % info.get("port"))
    if detail:
        state = str(detail.get("state") or "").strip()
        speed = str(detail.get("speed") or "").strip()
        width = str(detail.get("width") or "").strip()
        if state:
            parts.append("Link Status=%s" % state)
        if speed:
            parts.append("Link Speed=%s" % speed)
        if width:
            parts.append("Link Width=%s" % width)
    return " ".join(parts)


def _host_link(dev, bdf: str) -> Optional[Tuple[int, int, bool, bool, int]]:
    try:
        raw = int(dev.read_config(dev.PCI_LINK_STATUS, 2, bdf))
    except Exception:
        return None
    spd, width, training, dll = dev._parse_lnk_sta(raw)
    return int(spd), int(width), bool(training), bool(dll), int(raw)


def _format_host_link(bdf: str, snap: Optional[Tuple[int, int, bool, bool, int]]) -> str:
    if snap is None:
        return "DUT %s LnkSta 不可读" % bdf
    spd, width, training, dll, raw = snap
    return "DUT %s Gen%s x%s trn=%s dll=%s lnk_sta=0x%04x" % (
        bdf, spd, width, int(training), int(dll), raw,
    )


def _child_ids(dev, bdf: str) -> Tuple[Optional[int], Optional[int]]:
    try:
        vend = int(dev.read_config(0x00, 2, bdf))
        did = int(dev.read_config(0x02, 2, bdf))
        return vend, did
    except Exception:
        return None, None


def _external_children(dev, bdf: str) -> List[str]:
    out: List[str] = []
    try:
        children = list(dev.list_downstream_bdfs(bdf) or [])
    except Exception:
        return out
    for child in children:
        nb = _normalize_pci_bdf(child) or child
        vend, did = _child_ids(dev, nb)
        if vend is None or did is None:
            out.append(nb)
            continue
        if _is_switch_virtual_function("%04x" % vend, "%04x" % did):
            continue
        out.append(nb)
    return out


def evaluate_port_once(
    dev,
    bdf: str,
    *,
    switch_detail: Optional[Dict[str, str]] = None,
    switch_info: Optional[Dict] = None,
) -> Optional[str]:
    """单次判定。就绪返回 None，否则返回原因（不含 LTSSM）。"""
    bdf = _normalize_pci_bdf(bdf) or bdf
    port_type = getattr(getattr(dev, "capabilities", None), "port_type", None)
    snap = _host_link(dev, bdf)
    host_txt = _format_host_link(bdf, snap)
    if snap is None:
        return "开测前链路未就绪: %s" % host_txt
    spd, width, training, dll, _raw = snap
    require_dll = bool(dev.reports_dll_active(bdf))
    if not dev.link_up_ok(spd, width, training, dll, require_dll):
        why = "开测前链路未就绪: %s dlllarc=%s" % (host_txt, int(require_dll))
        sw = format_switch_view(switch_detail, switch_info)
        if sw:
            why += "；Switch %s" % sw
        return why

    sw_problem = switch_view_problem(switch_detail)
    if sw_problem:
        return "开测前 Switch 端口未就绪: %s；%s" % (host_txt, format_switch_view(switch_detail, switch_info) or sw_problem)

    if port_type in (PortType.DSP, PortType.USP):
        children = _external_children(dev, bdf)
        if port_type == PortType.DSP and not children:
            return "开测前链路未就绪: %s；下游无外设" % host_txt
        bad: List[str] = []
        for child in children:
            if not dev.is_config_readable(child):
                vend, _did = _child_ids(dev, child)
                if vend is None:
                    bad.append("%s 配置空间不可读" % child)
                else:
                    bad.append("%s 配置空间不可读 (vendor=0x%04x)" % (child, vend))
        if bad:
            msg = "开测前链路未就绪: %s；下游 %s" % (host_txt, "，".join(bad))
            sw = format_switch_view(switch_detail, switch_info)
            if sw:
                msg += "；Switch %s" % sw
            return msg
    return None


def _default_switch_reader(switch_port_map, bdf: str) -> Tuple[Optional[Dict], Optional[Dict[str, str]]]:
    if switch_port_map is None:
        return None, None
    info = switch_port_map.lookup(bdf)
    if not info:
        return None, None
    diag = getattr(switch_port_map, "diag", None)
    if not diag or not Path(str(diag)).is_file():
        return info, None
    from .port_parse import parse_port_detail
    from .switch_diag import _run

    text = _run(
        [str(diag), "-i", str(int(info["switch_index"])), "port", str(int(info["port"]))],
        cwd=Path(str(diag)).parent,
        timeout=60.0,
    )
    return info, parse_port_detail(text or "")


def _default_ltssm_reader(switch_port_map, bdf: str) -> str:
    if switch_port_map is None:
        return ""
    try:
        text = switch_port_map.dump_ltssm_for_bdf(bdf, logger=None)
    except Exception:
        return ""
    if not text:
        return ""
    from .ltssm_parse import format_ltssm_stay
    return format_ltssm_stay(text) or ""


def check_selected_ports(
    logger: logging.Logger,
    devices: List[str],
    *,
    stop_event=None,
    switch_port_map=None,
    settle_s: float = 3.0,
    device_factory: Optional[Callable] = None,
    switch_reader: Optional[Callable] = None,
    ltssm_reader: Optional[Callable] = None,
) -> List[str]:
    """检查本场端口。返回失败原因列表；全部就绪时为空。"""
    from .pcie_device import PCIeDevice

    factory = device_factory or (lambda bdf: PCIeDevice(bdf, stop_event=stop_event))
    read_switch = switch_reader or (lambda bdf: _default_switch_reader(switch_port_map, bdf))
    read_ltssm = ltssm_reader or (lambda bdf: _default_ltssm_reader(switch_port_map, bdf))
    errors: List[str] = []
    logger.info("开测前检查 Switch/链路状态: devices=%s", list(devices))
    for raw_bdf in devices:
        if stop_event is not None and stop_event.is_set():
            raise TestAborted("Stop requested")
        bdf = _normalize_pci_bdf(raw_bdf) or raw_bdf
        try:
            dev = factory(bdf)
        except Exception as e:
            msg = "开测前链路未就绪: 无法打开 %s: %s" % (bdf, e)
            logger.error("%s", msg)
            errors.append(msg)
            continue

        deadline = time.time() + max(0.2, float(settle_s))
        last_err: Optional[str] = None
        switch_info = None
        switch_detail = None
        while True:
            if stop_event is not None and stop_event.is_set():
                raise TestAborted("Stop requested")
            try:
                switch_info, switch_detail = read_switch(bdf)
            except Exception as e:
                logger.warning("读取 Switch 端口状态失败，改看宿主机 LnkSta: bdf=%s err=%s", bdf, e)
                switch_info, switch_detail = None, None
            last_err = evaluate_port_once(
                dev, bdf, switch_detail=switch_detail, switch_info=switch_info,
            )
            if last_err is None:
                break
            if time.time() >= deadline:
                break
            time.sleep(0.2)

        if last_err is None:
            snap = _host_link(dev, bdf)
            sw = format_switch_view(switch_detail, switch_info)
            if sw:
                logger.info("开测前链路就绪: %s；Switch %s", _format_host_link(bdf, snap), sw)
            else:
                logger.info("开测前链路就绪: %s", _format_host_link(bdf, snap))
            continue

        stay = ""
        try:
            stay = read_ltssm(bdf) or ""
        except Exception as e:
            logger.warning("开测前读取 LTSSM 失败: bdf=%s err=%s", bdf, e)
        if stay:
            last_err = "%s；LTSSM %s" % (last_err, stay)
        logger.error("%s", last_err)
        errors.append(last_err)
    return errors
