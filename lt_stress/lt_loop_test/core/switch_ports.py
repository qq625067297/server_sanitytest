# -*- coding: utf-8 -*-
"""Switch 端口发现与 device id 过滤。

从 ``core/pcie_device.py`` 抽出与 ``PCIeDevice`` 弱耦合的一组模块级函数：
Switch device id / 虚拟功能判定、下游外设拆分、内部 DSP 过滤、端口自动发现
与下游链路宽度核对。``pcie_device`` 以 ``from .switch_ports import *`` 再导出，
既有 ``from core.pcie_device import ...`` 调用点不变。

这些函数需要实例化 ``PCIeDevice``，故在函数内惰性 ``from .pcie_device import
PCIeDevice``，避免与 ``pcie_device`` 形成模块级循环导入。
"""
from __future__ import annotations

import logging
import threading
from typing import List, Optional, Tuple

from .pcie_types import (
    PortType,
    TestAborted,
    _strip_0x,
    _pci_sysfs_id_hex,
    _sysfs_list_pci_bdfs,
)

__all__ = [
    "SWITCH_VIRTUAL_DEVICE_IDS",
    "_is_switch_virtual_function",
    "_switch_device_id_filter",
    "_is_target_switch_device",
    "_dsp_downstream_split",
    "drop_switch_internal_dsps",
    "_auto_detect_switch_dsp_devices",
    "_check_dsp_downstream_link_widths",
]


# Switch 自带虚拟功能。级联的另一颗 Switch 同为 vendor 0x205e，但 device id 不是这四个。
SWITCH_VIRTUAL_DEVICE_IDS = frozenset({"0000", "0010", "0020", "0030"})


def _is_switch_virtual_function(vendor_hex: str, device_hex: str, switch_vendor: str = "205e") -> bool:
    vend = _strip_0x(vendor_hex or "")
    did = _strip_0x(device_hex or "")
    if not vend or not did:
        return False
    return vend == _strip_0x(switch_vendor or "") and did.zfill(4) in SWITCH_VIRTUAL_DEVICE_IDS


def _switch_device_id_filter(device_id: str) -> Optional[set]:
    """空、*、all 表示不限型号。多个 id 用逗号分隔。"""
    text = (device_id or "").strip().lower()
    if not text or text in ("*", "all", "any"):
        return None
    ids = set()
    for part in text.replace(";", ",").split(","):
        part = _strip_0x(part.strip())
        if part:
            ids.add(part.zfill(4))
    return ids or None


def _is_target_switch_device(
    vendor_hex: str,
    device_hex: str,
    vendor_id: str,
    device_ids: Optional[set],
) -> bool:
    """vendor 匹配、不是虚拟功能，且落在 device id 过滤里（空过滤=全部型号）。"""
    vend = _strip_0x(vendor_hex or "")
    did = _strip_0x(device_hex or "")
    if not vend or not did:
        return False
    if vend != _strip_0x(vendor_id or ""):
        return False
    did = did.zfill(4)
    if did in SWITCH_VIRTUAL_DEVICE_IDS:
        return False
    if device_ids is None:
        return True
    return did in device_ids


def _dsp_downstream_split(dev: "PCIeDevice", vendor_id: str) -> Tuple[List[str], List[str]]:
    """返回 (全部下游, 非 Switch 虚拟功能的下游)。

    虚拟功能是 vendor 为 Switch 且 device id 为 0000/0010/0020/0030。
    级联 Switch 同 vendor、device id 不同，算外设，前面的 DSP 要测。
    """
    downstream = dev.list_downstream_bdfs()
    external = []
    for child in downstream:
        vend = _pci_sysfs_id_hex(child, "vendor")
        did = _pci_sysfs_id_hex(child, "device")
        if vend and not _is_switch_virtual_function(vend, did, vendor_id):
            external.append(child)
    return downstream, external


def drop_switch_internal_dsps(
    devices: List[str],
    logger: logging.Logger,
    stop_event: threading.Event,
    vendor_id: str = "205e",
    device_id: str = "",
) -> List[str]:
    """-d 点名时丢掉下游全是 Switch 虚拟功能的 DSP。USP、外设口、级联 Switch 口保留。

    device_id 为空时，该 vendor 下除虚拟功能外的全部型号都检查（5104/5144/5048 及后续）。
    """
    from .pcie_device import PCIeDevice

    vendor_id = _strip_0x(vendor_id or "")
    device_ids = _switch_device_id_filter(device_id)
    kept: List[str] = []
    for bdf in devices:
        if stop_event.is_set():
            raise TestAborted("Stop requested")
        if not _is_target_switch_device(
            _pci_sysfs_id_hex(bdf, "vendor"),
            _pci_sysfs_id_hex(bdf, "device"),
            vendor_id,
            device_ids,
        ):
            kept.append(bdf)
            continue
        try:
            dev = PCIeDevice(bdf, stop_event=stop_event)
        except Exception as e:
            logger.warning("检查 Switch 内部 DSP 失败(保留该口): bdf=%s err=%s", bdf, e)
            kept.append(bdf)
            continue
        if getattr(dev.capabilities, "port_type", None) != PortType.DSP:
            kept.append(bdf)
            continue
        downstream, external = _dsp_downstream_split(dev, vendor_id)
        if not downstream:
            logger.info("跳过 DSP 端口(无下游设备): %s", bdf)
            continue
        if not external:
            logger.info(
                "跳过 DSP 端口(下游均为 Switch 虚拟功能 %s:0000/0010/0020/0030): %s downstream=%s",
                vendor_id, bdf, downstream[:8],
            )
            continue
        kept.append(bdf)
    return kept


def _auto_detect_switch_dsp_devices(
    logger: logging.Logger,
    stop_event: threading.Event,
    vendor_id: str = "205e",
    device_id: str = "",
    include_dsp: bool = True,
    include_usp: bool = False,
) -> Tuple[List[str], int, int]:
    """自动发现 Switch 端口。

    include_dsp: 收集下游挂有外设的 DSP（--auto-devices）
    include_usp: 收集 USP（--auto-usp）
    两者可独立或组合。USP 相关测试（SBR/D3hot 等）会影响下游 EP，
    默认分开收集；问题解决后可用两个参数同时测。

    device_id 为空时匹配该 vendor 下除虚拟功能外的全部型号。
    返回: (bdf 列表, 实际收集的 DSP 数, 实际收集的 USP 数)
    """
    from .pcie_device import PCIeDevice

    vendor_id = _strip_0x(vendor_id or "")
    device_ids = _switch_device_id_filter(device_id)
    if not include_dsp and not include_usp:
        return [], 0, 0

    candidates: List[str] = []
    seen_ids = set()
    for bdf in _sysfs_list_pci_bdfs():
        if stop_event.is_set():
            return [], 0, 0
        v = _pci_sysfs_id_hex(bdf, "vendor")
        d = _pci_sysfs_id_hex(bdf, "device")
        if _is_target_switch_device(v, d, vendor_id, device_ids):
            candidates.append(bdf)
            seen_ids.add(d.zfill(4))
    if not candidates:
        if device_ids is None:
            logger.warning(
                "未找到 switch 设备: vendor=%s（已排除虚拟功能 0000/0010/0020/0030）",
                vendor_id,
            )
        else:
            logger.warning(
                "未找到 switch 设备: %s:%s (/sys/bus/pci/devices)",
                vendor_id, ",".join(sorted(device_ids)),
            )
        return [], 0, 0
    logger.info(
        "switch 候选: vendor=%s device=%s count=%s",
        vendor_id, ",".join(sorted(seen_ids)), len(candidates),
    )

    def _compose(usps: List[str], dsps: List[str]) -> Tuple[List[str], int, int]:
        # DSP 先于 USP：同场测试时先跑下游口，再跑 USP（避免 USP 复位打乱 DSP 现场）
        out: List[str] = []
        if include_dsp:
            out.extend(dsps)
        if include_usp:
            out.extend(usps)
        out = list(dict.fromkeys(out))
        n_usp = len(usps) if include_usp else 0
        n_dsp = len(dsps) if include_dsp else 0
        return out, n_dsp, n_usp

    usps: List[str] = []
    dsps: List[str] = []
    for bdf in candidates:
        if stop_event.is_set():
            return _compose(usps, dsps)
        try:
            dev = PCIeDevice(bdf, stop_event=stop_event)
            ptype = dev.capabilities.port_type
            if ptype == PortType.USP:
                if include_usp:
                    logger.info("自动发现 USP 端口: %s", bdf)
                    usps.append(bdf)
                else:
                    logger.info("发现 USP 端口但未启用 --auto-usp，跳过: %s", bdf)
                continue
            if ptype != PortType.DSP:
                continue
            if not include_dsp:
                continue
            downstream, external = _dsp_downstream_split(dev, vendor_id)
            if not downstream:
                continue
            if not external:
                logger.info(
                    "跳过 DSP 端口(下游均为 Switch 虚拟功能 %s:0000/0010/0020/0030): %s downstream=%s",
                    vendor_id, bdf, downstream[:8],
                )
                continue
            logger.info("自动发现 DSP 端口(有外设下游): %s downstream=%s", bdf, external[:8])
            dsps.append(bdf)
        except Exception as e:
            logger.warning("自动发现 switch 端口失败(忽略): bdf=%s err=%s", bdf, e)

    out, n_dsp, n_usp = _compose(usps, dsps)
    logger.info(
        "自动发现完成: dsp=%s usp=%s include_dsp=%s include_usp=%s",
        n_dsp, n_usp, int(bool(include_dsp)), int(bool(include_usp)),
    )
    return out, n_dsp, n_usp


def _check_dsp_downstream_link_widths(
    logger: logging.Logger,
    stop_event: threading.Event,
    dsp_bdfs: List[str],
    switch_vendor_id: str,
) -> None:
    from .pcie_device import PCIeDevice

    switch_vendor_id = _strip_0x(switch_vendor_id or "")
    for dsp_bdf in dsp_bdfs:
        if stop_event.is_set():
            raise TestAborted("Stop requested")
        try:
            dev = PCIeDevice(dsp_bdf, stop_event=stop_event)
        except Exception as e:
            logger.warning("跳过 dsp 宽度检查(无法打开设备): bdf=%s err=%s", dsp_bdf, e)
            continue
        if getattr(dev.capabilities, "port_type", None) != PortType.DSP:
            logger.info("跳过非 DSP 的下游宽度检查: bdf=%s type=%s", dsp_bdf, getattr(dev.capabilities, "port_type", None))
            continue
        dsp_cap_width = int(getattr(dev.capabilities, "link_cap_width", 0) or 0)
        downstream = dev.list_downstream_bdfs()
        for child_bdf in downstream:
            if stop_event.is_set():
                raise TestAborted("Stop requested")
            v = _pci_sysfs_id_hex(child_bdf, "vendor")
            did = _pci_sysfs_id_hex(child_bdf, "device")
            if _is_switch_virtual_function(v, did, switch_vendor_id):
                continue
            try:
                cap = dev.read_config(dev.PCI_LINK_CAP, 4, child_bdf)
                max_width = (cap >> 4) & 0x3F
                sta = dev.read_config(dev.PCI_LINK_STATUS, 2, child_bdf)
                cur_width = (sta >> 4) & 0x3F
            except Exception as e:
                logger.warning("读取外设链路宽度失败(忽略): dsp=%s ep=%s err=%s", dsp_bdf, child_bdf, e)
                continue
            # 期望宽度 = min(EP.cap, DSP.cap)；任一端能力更小则链路只能到更小值
            caps = [w for w in (max_width, dsp_cap_width) if w and w > 0]
            expect_width = min(caps) if caps else 0
            if expect_width > 0 and cur_width < expect_width:
                raise RuntimeError(
                    "外设 Link Width 低于链路 min-cap: dsp=%s ep=%s "
                    "current=x%s expect=x%s (ep_cap=x%s dsp_cap=x%s)"
                    % (
                        dsp_bdf, child_bdf, cur_width, expect_width,
                        max_width, dsp_cap_width,
                    )
                )
            if (
                max_width > 0
                and cur_width < max_width
                and expect_width > 0
                and cur_width >= expect_width
            ):
                logger.info(
                    "外设 Link Width 低于 EP Capability，但已达链路 min-cap: "
                    "dsp=%s ep=%s current=x%s expect=x%s ep_cap=x%s dsp_cap=x%s",
                    dsp_bdf, child_bdf, cur_width, expect_width,
                    max_width, dsp_cap_width,
                )
