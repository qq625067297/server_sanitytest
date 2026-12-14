import struct
import subprocess
import os
import time
import logging
import threading
from typing import Optional, Dict, List, Tuple, Union
from pathlib import Path

from .pcie_types import (
    PortType,
    TestAborted,
    PCIeCapabilities,
    TestConfig,
    TestResult,
    get_logger,
    get_device_logger,
    _run,
    _sanitize_bdf_for_name,
    _normalize_pci_bdf,
    _is_full_bdf_name,
    _strip_0x,
    _pcie_speed_str,
    _bdf_domain_hex,
    _bdf_bus_hex,
    _sysfs_list_pci_bdfs,
    _pci_sysfs_id_hex,
)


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


# nvidia 驱动 unbind/bind 全局串行：多 DSP 并行 Type5 同时操作会 D 状态卡死内核
_GPU_DRIVER_LOCK = threading.Lock()
# L20 等 GPU：整场测试会话级锁频（开测锁一次，全部项目结束再解锁）
_NVIDIA_PERF_READY = False
_NVIDIA_PERF_LOCK = threading.Lock()
# 整场关闭 PCI 自动 probe，避免 rescan 后 GPU/数据盘等又绑上；结束时按原值恢复
_PCI_DRIVERS_AUTOPROBE_PATH = "/sys/bus/pci/drivers_autoprobe"
_PCI_DRIVERS_AUTOPROBE_SAVED: Optional[str] = None
_PCI_DRIVERS_AUTOPROBE_LOCK = threading.Lock()
# drivers_autoprobe=0 在部分内核/rescan 路径上仍挡不住 nvidia 回绑；用 driver_override 钉死
_PCI_DRIVER_OVERRIDE_BLOCK = "pcie_lt_nobind"
_PCI_DRIVER_OVERRIDE_BLOCKED: set = set()
_PCI_DRIVER_OVERRIDE_LOCK = threading.Lock()

# 多 USP 并行 Type0：各口先做完 SBR + 「rescan 前 EP 不可读」，再共用一次全局 pci_rescan。
# 否则先做完的口一 rescan，会把其它口还没检查完的下游 EP 重新枚举回来。
_USP_SBR_WAVE_LOCK = threading.Lock()
_USP_SBR_WAVE_CV = threading.Condition(_USP_SBR_WAVE_LOCK)
_USP_SBR_WAVE_EXPECTED = 1
_USP_SBR_WAVE_ARRIVED = 0
_USP_SBR_WAVE_GEN = 0
_USP_SBR_WAVE_LEADER_GEN = -1
_USP_SBR_WAVE_RESCAN_DONE_GEN = -1


class PCIeDevice:
    """PCIe 设备操作类 - 支持 DSP/USP/EP"""

    PCI_BRIDGE_CONTROL = 0x3E
    PCI_EXP_FLAGS = "CAP_EXP+0x02"
    PCI_LINK_CAP = "CAP_EXP+0x0C"
    PCI_LINK_CONTROL = "CAP_EXP+0x10"
    PCI_LINK_STATUS = "CAP_EXP+0x12"
    PCI_LINK_CONTROL2 = "CAP_EXP+0x30"
    PCI_LINK_STATUS2 = "CAP_EXP+0x32"
    PCI_PM_CAPABILITIES = "CAP_PM+0x02"
    PCI_PM_CONTROL_STATUS = "CAP_PM+0x04"

    # 多 DSP 并行 Type2 时串行化全局 rescan，避免互相踩枚举
    _pci_rescan_lock = threading.Lock()

    def __init__(self, bdf: str, stop_event: Optional[threading.Event] = None):
        self.logger = get_device_logger(bdf)
        self.bdf = bdf
        self.sys_path = f"/sys/bus/pci/devices/{bdf}"
        self._stop_event = stop_event
        self._validate()
        self.capabilities = self._detect_capabilities(bdf=self.bdf)
        self._hist_max_current_speed: Dict[str, int] = {}
        self._cached_max_supported_gen: Dict[str, Optional[int]] = {}
        self._dlllarc_cache: Dict[str, bool] = {}
        # Optional SwitchPortMap: 切速寄存器采样失败时用 LTSSM 历史兜底
        self._switch_port_map = None
        # UART 与 MEP 共存：串口优先读 LTSSM；MEP 平常保留。
        # MEP 仅在 USP SBR / Link Disable 等会断树/断链的操作前临时卸掉（防 NVMe I/O 搞挂系统），事后 revive。
        self._prefer_uart_ltssm = False

    def set_switch_port_map(self, port_map) -> None:
        """注入 diagnostics Port↔BDF 映射，供切速 LTSSM 兜底。"""
        self._switch_port_map = port_map

    def set_prefer_uart_ltssm(self, enabled: bool = True) -> None:
        """LTSSM 优先走 UART；与是否保留 MEP 无关。"""
        self._prefer_uart_ltssm = bool(enabled)

    def need_mep_driver(self) -> bool:
        """平常保留 MEP（与 UART 共存）。USP SBR/Link Disable 前由 detach 临时卸驱动。"""
        return True

    # 只有这些厂商的显示类 GPU 会空闲自动降 Gen；网卡/NVMe/其它 EP 降速不算节能
    _POWERSAVE_GPU_VENDORS = {0x10DE, 0x1002, 0x8086}

    def _is_powersave_gpu(self, bdf: Optional[str]) -> bool:
        """NVIDIA / AMD / Intel GPU（vendor + class 03h Display）。"""
        if not bdf:
            return False
        try:
            vend = int(self.read_config(0x00, 2, bdf))
            base = int(self.read_config(0x0B, 1, bdf))
        except Exception:
            return False
        return vend in self._POWERSAVE_GPU_VENDORS and base == 0x03

    def _ltssm_speed_fallback(
        self,
        bdf: str,
        target_gen: int,
        child_bdf: Optional[str],
        why: str,
        current_speed: Optional[int] = None,
    ) -> bool:
        """寄存器 Current 采样失败后：仅在典型 EP 节能场景用 LTSSM 历史兜底。

        EP 节能自动降速通常落到 Gen1，且仅 NVIDIA/AMD/Intel GPU。
        其它 EP 或 Current 停在 Gen2/3/4，直接失败，不做 LTSSM 软通过。
        Current==Gen1 且对端是上述 GPU 时，读 LTSSM，按 Gen/Recovery.Speed 切成组后，
        只看当前组与上一组：组内有 L0@目标 或 Recovery.Speed@目标 才算通过。
        """
        if current_speed is not None and int(current_speed) != 1:
            self.logger.info(
                "跳过 LTSSM 切速兜底: Current=Gen%s（非 Gen1，不像 EP 节能自动降速）"
                " target=Gen%s why=%s",
                int(current_speed), target_gen, why,
            )
            return False
        if not self._is_powersave_gpu(child_bdf):
            self.logger.info(
                "跳过 LTSSM 切速兜底: 对端不是 NVIDIA/AMD/Intel GPU child=%s "
                "target=Gen%s why=%s",
                child_bdf or "none", target_gen, why,
            )
            return False
        spm = self._switch_port_map
        if spm is None:
            return False
        self.logger.warning(
            "切速寄存器判定失败(%s)，Current=Gen1 尝试 LTSSM 历史兜底: bdf=%s target=Gen%s",
            why, bdf, target_gen,
        )
        try:
            ok = spm.confirm_speed_via_ltssm(
                bdf,
                target_gen,
                logger=self.logger,
                alt_bdfs=[self.bdf, child_bdf] if child_bdf else [self.bdf],
            )
        except Exception as e:
            self.logger.warning("LTSSM 切速兜底异常(忽略): %s", e)
            return False
        if ok is True:
            self.logger.info(
                "LTSSM 兜底通过: 目标 Gen%s（寄存器 Current 已落到 Gen1，疑似 EP 节能）",
                target_gen,
            )
            return True
        return False

    def _host_has_nvidia_gpu(self) -> bool:
        """本机是否有 NVIDIA GPU（PCI vendor 10de）。没有则不要调用 nvidia-smi。"""
        try:
            for bdf in _sysfs_list_pci_bdfs():
                if _pci_sysfs_id_hex(bdf, "vendor") == "10de":
                    return True
        except Exception as e:
            self.logger.warning("检查 NVIDIA GPU 失败(按无 GPU 处理): %s", e)
        return False

    def lock_nvidia_perf_for_suite(self) -> None:
        """整场测试开始：统一锁 GPU 时钟（-pm/-lgc/-lmc），全程保持到 suite 结束。

        抗 L20 空闲 powersave 把 Current 钉 Gen1。幂等：已锁则跳过。
        本机没有 NVIDIA GPU 时不调用 nvidia-smi。
        """
        global _NVIDIA_PERF_READY
        if not self._host_has_nvidia_gpu():
            self.logger.info("未发现 NVIDIA GPU (vendor 10de)，跳过锁频")
            return
        with _NVIDIA_PERF_LOCK:
            if _NVIDIA_PERF_READY:
                self.logger.info("整场 GPU 锁频已生效，跳过重复锁定")
                return
            _NVIDIA_PERF_READY = True
        try:
            r = _run(
                ["nvidia-smi", "-pm", "1"],
                capture_output=True, text=True, timeout=15, check=False,
            )
            self.logger.info(
                "整场锁频 nvidia persistence: rc=%s %s",
                r.returncode, (r.stdout or r.stderr or "").strip()[:120],
            )
        except Exception as e:
            self.logger.warning("整场锁频 nvidia-smi -pm 1 失败(忽略): %s", e)
            with _NVIDIA_PERF_LOCK:
                _NVIDIA_PERF_READY = False
            return
        try:
            q = _run(
                [
                    "nvidia-smi",
                    "--query-gpu=index,clocks.max.graphics,clocks.max.memory",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True, text=True, timeout=15, check=False,
            )
            if q.returncode != 0 or not (q.stdout or "").strip():
                self.logger.warning("整场锁频: 无法查询 GPU max clocks，跳过 -lgc/-lmc")
                return
            for line in q.stdout.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 3:
                    continue
                idx, gmax, mmax = parts[0], parts[1], parts[2]
                if not gmax.isdigit() or not mmax.isdigit():
                    continue
                r_lgc = _run(
                    ["nvidia-smi", "-i", idx, "-lgc", gmax],
                    capture_output=True, text=True, timeout=10, check=False,
                )
                r_lmc = _run(
                    ["nvidia-smi", "-i", idx, "-lmc", mmax],
                    capture_output=True, text=True, timeout=10, check=False,
                )
                self.logger.info(
                    "整场锁频 GPU%s: -lgc %s rc=%s -lmc %s rc=%s",
                    idx, gmax, r_lgc.returncode, mmax, r_lmc.returncode,
                )
            self.logger.info("整场测试已锁定 GPU 时钟为 max（全部项目完成前不解）")
        except Exception as e:
            self.logger.warning("整场锁频失败(忽略): %s", e)

    def unlock_nvidia_perf_after_suite(self) -> None:
        """全部测试项目结束后解除锁频（-rgc/-rmc）。"""
        global _NVIDIA_PERF_READY
        with _NVIDIA_PERF_LOCK:
            was = _NVIDIA_PERF_READY
            _NVIDIA_PERF_READY = False
        self.logger.info("整场 GPU 解锁: was_locked=%s", was)
        if not was:
            self.logger.info("本场未锁过 NVIDIA 时钟，跳过解锁")
            return
        self._reset_nvidia_clocks(reason="suite_end")

    # 兼容旧名：不再做引用计数，仅转发到会话级 API
    def ensure_nvidia_perf_for_speed_change(self) -> None:
        self.lock_nvidia_perf_for_suite()

    def acquire_nvidia_perf_for_speed_change(self) -> None:
        """兼容旧调用：整场已锁则不再动作。"""
        self.lock_nvidia_perf_for_suite()

    def release_nvidia_perf_after_speed_change(self) -> None:
        """兼容旧调用：模式内不再解锁，等 suite 结束。"""
        self.logger.info("切速 GPU perf release: 整场会话锁，模式结束不解频")

    def force_release_nvidia_perf(self) -> None:
        """测试结束强制解除锁频。"""
        self.unlock_nvidia_perf_after_suite()

    def _reset_nvidia_clocks(self, reason: str = "") -> None:
        """执行 nvidia-smi -rgc/-rmc 并打结果。"""
        try:
            r1 = _run(
                ["nvidia-smi", "-rgc"],
                capture_output=True, text=True, timeout=20, check=False,
            )
            r2 = _run(
                ["nvidia-smi", "-rmc"],
                capture_output=True, text=True, timeout=20, check=False,
            )
            self.logger.info(
                "已解除 GPU 锁频(%s): rgc_rc=%s rmc_rc=%s rgc=%s rmc=%s",
                reason or "n/a",
                r1.returncode, r2.returncode,
                (r1.stdout or r1.stderr or "").strip()[:80],
                (r2.stdout or r2.stderr or "").strip()[:80],
            )
        except Exception as e:
            self.logger.warning("解除 GPU 锁频失败(忽略): %s", e)

    def _prepare_ep_against_powersave(self, child_bdf: Optional[str]) -> None:
        """对下游 EP：关 ASPM/HASE（不写 EP Target，不 unbind）。

        不写 power/control=on：整场已 nvidia 锁频；L20 等写该 sysfs 易卡进内核 D 态。
        """
        if not child_bdf:
            return
        try:
            self._disable_aspm(child_bdf)
        except Exception:
            pass
        try:
            self._disable_autonomous_control(child_bdf)
        except Exception:
            pass

    def _ltssm_confirm(
        self,
        kind: str,
        bdf: str,
        *,
        child_bdf: Optional[str] = None,
        target_gen: Optional[int] = None,
        why: str = "",
        switch_index: Optional[int] = None,
    ) -> Optional[bool]:
        """Generic LTSSM confirm. kind: speed|l1|eq|down|l0. None=unavailable."""
        spm = self._switch_port_map
        if spm is None:
            return None
        alts = [self.bdf]
        if child_bdf:
            alts.append(child_bdf)
        if why:
            self.logger.warning("寄存器路径告警(%s)，尝试 LTSSM %s: bdf=%s", why, kind, bdf)
        try:
            if kind == "speed":
                return spm.confirm_speed_via_ltssm(
                    bdf, int(target_gen or 1), logger=self.logger, alt_bdfs=alts
                )
            if kind == "l1":
                return spm.confirm_l1_via_ltssm(
                    bdf, logger=self.logger, alt_bdfs=alts, switch_index=switch_index,
                )
            if kind == "eq":
                return spm.confirm_eq_via_ltssm(bdf, logger=self.logger, alt_bdfs=alts)
            if kind == "down":
                return spm.confirm_link_down_via_ltssm(
                    bdf, logger=self.logger, alt_bdfs=alts, switch_index=switch_index,
                )
            if kind == "l0":
                return spm.confirm_l0_via_ltssm(
                    bdf, logger=self.logger, alt_bdfs=alts, switch_index=switch_index,
                )
        except Exception as e:
            self.logger.warning("LTSSM %s 异常(忽略): %s", kind, e)
            return None
        return None

    def _check_stop(self) -> None:
        if self._stop_event is not None and self._stop_event.is_set():
            raise TestAborted("Stop requested")

    def _sleep_with_stop(self, seconds: float, step: float = 0.2) -> None:
        end = time.time() + float(seconds)
        while time.time() < end:
            self._check_stop()
            time.sleep(min(step, max(0.0, end - time.time())))

    @staticmethod
    def _parse_lnk_sta(lnk_sta: int) -> Tuple[int, int, bool, bool]:
        speed = lnk_sta & 0x0F
        width = (lnk_sta >> 4) & 0x3F
        training = bool(lnk_sta & 0x0800)
        dll_active = bool(lnk_sta & 0x2000)
        return speed, width, training, dll_active

    def reports_dll_active(self, bdf: Optional[str] = None) -> bool:
        """LnkCap bit20 DLLLARC：未实现时 LnkSta.DLActive 恒为 0，不能当链路判据。"""
        target = bdf or self.bdf
        cached = self._dlllarc_cache.get(target)
        if cached is not None:
            return cached
        try:
            cap = int(self.read_config(self.PCI_LINK_CAP, 4, target))
            val = bool(cap & (1 << 20))
        except Exception:
            val = False
        self._dlllarc_cache[target] = val
        return val

    @staticmethod
    def link_up_ok(speed: int, width: int, training: bool, dll_active: bool, require_dll: bool) -> bool:
        if training or int(width) <= 0 or int(speed) <= 0:
            return False
        if require_dll and not dll_active:
            return False
        return True

    @staticmethod
    def link_down_ok(width: int, dll_active: bool, require_dll: bool) -> bool:
        if int(width) == 0:
            return True
        if require_dll:
            return not bool(dll_active)
        return False

    @staticmethod
    def _format_speed_samples(sample_records: List, include_target: bool = False) -> str:
        if not sample_records:
            return ""

        parts: List[str] = []
        start_idx = 0
        prev = sample_records[0]
        has_target = bool(include_target) and len(sample_records[0]) == 6
        for idx in range(1, len(sample_records) + 1):
            cur = sample_records[idx] if idx < len(sample_records) else None
            if cur == prev:
                continue
            if has_target:
                speed, width, training, dll_active, raw, tgt = prev
            else:
                speed, width, training, dll_active, raw = prev
                tgt = None
            if start_idx == idx - 1:
                span = f"s{start_idx}"
            else:
                span = f"s{start_idx}-{idx - 1}"
            if has_target and tgt is not None:
                parts.append(
                    "%s=CurrentGen%s/TgtGen%s/x%s/trn=%d/dll=%d(0x%04x)"
                    % (span, speed, tgt, width, int(training), int(dll_active), raw)
                )
            else:
                parts.append(
                    "%s=Gen%s/x%s/trn=%d/dll=%d(0x%04x)"
                    % (span, speed, width, int(training), int(dll_active), raw)
                )
            if cur is not None:
                start_idx = idx
                prev = cur
        return ", ".join(parts)

    _PORT_TYPE_MAP = {
        0: PortType.EP,
        1: PortType.EP,
        4: PortType.DSP,
        5: PortType.USP,
        6: PortType.DSP,
        7: PortType.EP,
        8: PortType.DSP,
    }

    def _validate(self):
        if not os.path.exists(self.sys_path):
            raise RuntimeError(f"PCIe 设备 {self.bdf} 不存在")

    @staticmethod
    def _compose_child_bdf(parent_bdf: str, child: str) -> str:
        child = (child or "").lower().strip()
        if _is_full_bdf_name(child):
            return child
        domain = _bdf_domain_hex(parent_bdf)
        if child.count(":") == 1 and "." in child:
            return f"{domain}:{child}"
        return child

    def is_config_readable(self, bdf: str = None) -> bool:
        """配置空间 Vendor ID 可读且非 0/0xFFFF（对齐金标准 read_config_lspci）。"""
        if bdf is None:
            bdf = self.bdf
        try:
            vend = self.read_config(0x00, 2, bdf)
            return (vend is not None) and (int(vend) not in (0, 0xFFFF))
        except Exception:
            return False

    def wait_config_state(self, bdf: str, expect_alive: bool, timeout_s: float) -> bool:
        deadline = time.time() + float(timeout_s)
        last = not expect_alive
        while time.time() < deadline:
            self._check_stop()
            last = self.is_config_readable(bdf)
            if last == expect_alive:
                return True
            self._sleep_with_stop(0.2, step=0.2)
        return last == expect_alive

    def _acquire_pci_rescan_lock(self, why: str, timeout_s: float = 90.0) -> None:
        """可中断地拿全局 rescan 锁；拿不到就打日志，避免 DSP-readable 后静默 hang。"""
        deadline = time.time() + float(timeout_s)
        logged = False
        while True:
            self._check_stop()
            if self._pci_rescan_lock.acquire(timeout=0.5):
                if logged:
                    self.logger.info("已获取全局 pci_rescan 锁 (%s)", why)
                return
            if not logged:
                self.logger.info(
                    "等待全局 pci_rescan 锁... (%s)；若长时间无进展，"
                    "多半是其它口的 sysfs rescan 卡在内核",
                    why,
                )
                logged = True
            if time.time() >= deadline:
                raise TimeoutError(
                    "获取全局 pci_rescan 锁超时 (>%.0fs): %s" % (timeout_s, why)
                )

    def _sysfs_write_timeout(self, path: str, value: str, timeout_s: float = 15.0) -> None:
        """sysfs 写入带超时。

        必须用独立子进程写，不能用本进程线程：PCI sysfs（rescan/remove/bind 等）
        卡住时线程会进内核 D 态，超时后仍无法回收；主进程 exit 后 bash 一直
        do_wait，Ctrl+C 后无提示符。子进程卡住只会变成孤儿，不影响本进程退出。
        """
        import sys as _sys

        script = (
            "import sys\n"
            "p, v = sys.argv[1], sys.argv[2]\n"
            "with open(p, 'w') as f:\n"
            "    f.write(v)\n"
        )
        proc: Optional[subprocess.Popen] = None
        try:
            proc = subprocess.Popen(
                [_sys.executable, "-c", script, path, value],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            deadline = time.time() + float(timeout_s)
            while proc.poll() is None and time.time() < deadline:
                self._check_stop()
                time.sleep(0.2)
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
                # D 态子进程可能杀不掉：短等后放弃 wait，避免拖死本进程
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
                raise TimeoutError(
                    "sysfs 写入超时 (>%ss): path=%s（内核可能卡在 PCI 配置访问）"
                    % (timeout_s, path)
                )
            if proc.returncode != 0:
                err_b = b""
                try:
                    if proc.stderr is not None:
                        err_b = proc.stderr.read() or b""
                except Exception:
                    pass
                raise OSError(
                    "sysfs 写入失败 rc=%s path=%s err=%s"
                    % (proc.returncode, path, err_b.decode("utf-8", "replace")[:200])
                )
        except TestAborted:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            raise

    def pci_rescan(self) -> None:
        """写 /sys/bus/pci/rescan。并行 Type0/2 时必须持锁，否则多路同时 rescan 易卡住/漏枚举。"""
        try:
            self._acquire_pci_rescan_lock("pci_rescan")
            try:
                self.logger.info("pci_rescan: 写入 /sys/bus/pci/rescan")
                self._sysfs_write_timeout("/sys/bus/pci/rescan", "1", timeout_s=20.0)
                # sleep 放在锁内，降低并发 rescan 叠加
                self._sleep_with_stop(2.0, step=0.1)
            finally:
                self._pci_rescan_lock.release()
            self.logger.info("pci_rescan: 完成并已释放锁")
        except TestAborted:
            self.logger.warning(
                "pci_rescan 被中止(Stop requested): 通常因其它设备失败触发全局 stop，"
                "本口当前处于 Enable 后等待枚举阶段"
            )
            raise
        except Exception as e:
            self.logger.warning("pci_rescan 失败(忽略): %s", e)

    def _port_rescan(self, bdf: str) -> None:
        rescan_file = f"{self._sysfs_path(bdf)}/rescan"
        try:
            if os.path.exists(rescan_file):
                self._acquire_pci_rescan_lock("port_rescan %s" % bdf)
                try:
                    self.logger.info("port rescan 开始: bdf=%s", bdf)
                    self._sysfs_write_timeout(rescan_file, "1", timeout_s=15.0)
                    self._sleep_with_stop(1.0, step=0.1)
                finally:
                    self._pci_rescan_lock.release()
                self.logger.info("port rescan 完成: bdf=%s", bdf)
        except TestAborted:
            self.logger.warning(
                "port rescan 被中止(Stop requested): bdf=%s；非本口 Link Disable 断言失败",
                bdf,
            )
            raise
        except Exception as e:
            self.logger.warning("port rescan 失败(忽略): bdf=%s err=%s", bdf, e)

    def _pci_driver_name(self, bdf: str) -> Optional[str]:
        link = os.path.join(self._sysfs_path(bdf), "driver")
        try:
            if os.path.islink(link) or os.path.exists(link):
                return os.path.basename(os.readlink(link))
        except Exception:
            return None
        return None

    def _is_nvme_ep(self, bdf: str) -> bool:
        """PCI class 01h (mass storage) subclass 08h = NVMe."""
        try:
            return int(self.read_config(0x0B, 1, bdf)) == 0x01 and int(self.read_config(0x0A, 1, bdf)) == 0x08
        except Exception:
            return False

    def _nvme_ctrl_state(self, bdf: str) -> Optional[str]:
        root = os.path.join(self._sysfs_path(bdf), "nvme")
        try:
            for name in os.listdir(root):
                st = os.path.join(root, name, "state")
                if os.path.isfile(st):
                    with open(st, "r", encoding="utf-8", errors="ignore") as f:
                        return f.read().strip()
        except Exception:
            return None
        return None

    def revive_dead_nvme_controller(self, bdf: str, timeout_s: float = 8.0) -> bool:
        """USP 从 D3hot 回来后，把 state=dead 的管理 NVMe 重新 bind。

        驱动在控制器复位失败时会禁用该实例，pci_rescan 不会把它重新初始化。
        已经是 live 的不碰。
        """
        if not self._is_nvme_ep(bdf):
            return False
        state = self._nvme_ctrl_state(bdf)
        if state == "live":
            return True
        self.logger.info("管理 NVMe 控制器 state=%s，重新 bind: %s", state or "none", bdf)
        if self._pci_driver_name(bdf):
            self.unbind_driver(bdf, timeout_s=timeout_s)
        self.clear_driver_autobind_block(bdf)
        if not self.bind_driver(bdf, "nvme", timeout_s=timeout_s):
            return False
        deadline = time.time() + float(timeout_s)
        while time.time() < deadline:
            if self._nvme_ctrl_state(bdf) == "live":
                self.logger.info("管理 NVMe 已恢复 live: %s", bdf)
                return True
            time.sleep(0.5)
        self.logger.warning(
            "管理 NVMe 重新 bind 后仍非 live: %s state=%s",
            bdf, self._nvme_ctrl_state(bdf),
        )
        return False

    def _is_switch_mgmt_nvme(self, bdf: str) -> bool:
        """Switch 管理 NVMe（MEP）：NVMe class 且 205e:0000/0010/0020/0030。"""
        if not self._is_nvme_ep(bdf):
            return False
        try:
            vend = int(self.read_config(0x00, 2, bdf))
            did = int(self.read_config(0x02, 2, bdf))
        except Exception:
            return False
        return _is_switch_virtual_function(
            "%04x" % vend, "%04x" % did if did >= 0 else "",
        )

    def switch_mgmt_nvme_bdfs(self, root_bdf: str) -> List[str]:
        """root 下游的 Switch 管理 NVMe（205e:0000/0010/0020/0030）。"""
        return [ep for ep in self.list_endpoint_descendants(root_bdf) if self._is_switch_mgmt_nvme(ep)]

    def revive_switch_mgmt_nvmes(self, root_bdf: str) -> None:
        for ep in self.switch_mgmt_nvme_bdfs(root_bdf):
            self.revive_dead_nvme_controller(ep)

    def _driver_override_path(self, bdf: str) -> str:
        return os.path.join(self._sysfs_path(bdf), "driver_override")

    def block_driver_autobind(self, bdf: str) -> bool:
        """写 driver_override=pcie_lt_nobind，阻止 nvidia 等自动匹配（比 autoprobe=0 更硬）。

        若当前已绑定，先 unbind 再钉死。MEP 需要 bind 时用 clear_driver_autobind_block。
        """
        target = _normalize_pci_bdf(bdf)
        if not os.path.exists(self._sysfs_path(target)):
            return False
        if self._pci_driver_name(target):
            self.unbind_driver(target)
        path = self._driver_override_path(target)
        if not os.path.exists(path):
            return False
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("%s\n" % _PCI_DRIVER_OVERRIDE_BLOCK)
            with _PCI_DRIVER_OVERRIDE_LOCK:
                _PCI_DRIVER_OVERRIDE_BLOCKED.add(target)
            # 仍被 probe 到则再卸一次
            if self._pci_driver_name(target):
                self.unbind_driver(target)
            return True
        except Exception as e:
            self.logger.warning("写 driver_override 失败: bdf=%s err=%s", target, e)
            return False

    def clear_driver_autobind_block(self, bdf: str) -> None:
        """清空 driver_override，允许正常匹配（MEP 手动 bind 前调用）。"""
        target = _normalize_pci_bdf(bdf)
        path = self._driver_override_path(target)
        if not os.path.exists(path):
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n")
            with _PCI_DRIVER_OVERRIDE_LOCK:
                _PCI_DRIVER_OVERRIDE_BLOCKED.discard(target)
        except Exception as e:
            self.logger.warning("清 driver_override 失败: bdf=%s err=%s", target, e)

    @classmethod
    def clear_all_driver_autobind_blocks(cls, logger: Optional[logging.Logger] = None) -> None:
        """整场结束：清掉本场写过的 driver_override。"""
        log = logger or get_logger()
        with _PCI_DRIVER_OVERRIDE_LOCK:
            blocked = list(_PCI_DRIVER_OVERRIDE_BLOCKED)
            _PCI_DRIVER_OVERRIDE_BLOCKED.clear()
        for bdf in blocked:
            path = f"/sys/bus/pci/devices/{bdf}/driver_override"
            if not os.path.exists(path):
                continue
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write("\n")
            except Exception as e:
                log.warning("结束时清 driver_override 失败: bdf=%s err=%s", bdf, e)
        if blocked:
            log.info("已清除本场 driver_override 钉死: n=%s", len(blocked))

    def unbind_suite_endpoint_drivers(self, root_bdfs: List[str]) -> None:
        """整场开始：卸掉受测树下外设 EP 驱动，并用 driver_override 钉死防 rescan 回绑。

        整场仍保留 MEP（UART/带内 diagnostics 共用）。MEP 只在 USP SBR / Link Disable
        等单次操作前由 detach_eps_for_bus_reset 临时卸掉，事后 revive。
        仅关 drivers_autoprobe 不够：本机 nvidia 在 SBR/rescan 后仍会 probe。
        """
        seen = set()
        unbound: List[str] = []
        blocked: List[str] = []
        kept_mep: List[str] = []
        for root in list(dict.fromkeys(root_bdfs)):
            if not root:
                continue
            try:
                eps = self.list_endpoint_descendants(root)
            except Exception as e:
                self.logger.warning("整场 unbind: 枚举下游失败 root=%s err=%s", root, e)
                continue
            for ep in eps:
                if ep in seen:
                    continue
                seen.add(ep)
                if self._is_switch_mgmt_nvme(ep):
                    kept_mep.append(ep)
                    continue
                drv = self._pci_driver_name(ep)
                if drv:
                    if self.unbind_driver(ep):
                        unbound.append("%s(%s)" % (ep, drv))
                if self.block_driver_autobind(ep):
                    blocked.append(ep)
        self.logger.info(
            "整场 EP 驱动已卸除: unbound=%s blocked_override=%s kept_mep=%s",
            unbound or ["(none)"],
            blocked or ["(none)"],
            kept_mep or ["(none)"],
        )

    def disable_pci_drivers_autoprobe_for_suite(self) -> None:
        """整场关闭 /sys/bus/pci/drivers_autoprobe，rescan 后新设备不会自动 bind。

        手动 sysfs bind（MEP nvme）不受影响。幂等；结束时 restore_pci_drivers_autoprobe_after_suite。
        """
        global _PCI_DRIVERS_AUTOPROBE_SAVED
        path = _PCI_DRIVERS_AUTOPROBE_PATH
        with _PCI_DRIVERS_AUTOPROBE_LOCK:
            if _PCI_DRIVERS_AUTOPROBE_SAVED is not None:
                self.logger.info(
                    "PCI drivers_autoprobe 已由本场关闭(saved=%s)，跳过",
                    _PCI_DRIVERS_AUTOPROBE_SAVED,
                )
                return
            if not os.path.exists(path):
                self.logger.warning("无 %s，无法关闭 PCI 自动 probe", path)
                return
            try:
                with open(path, "r", encoding="utf-8") as f:
                    prev = (f.read() or "").strip() or "1"
            except Exception as e:
                self.logger.warning("读取 drivers_autoprobe 失败: %s", e)
                return
            _PCI_DRIVERS_AUTOPROBE_SAVED = prev
            if prev == "0":
                self.logger.info("PCI drivers_autoprobe 原本已是 0，本场结束后仍恢复为 0")
                return
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write("0")
            except Exception as e:
                _PCI_DRIVERS_AUTOPROBE_SAVED = None
                self.logger.warning("写 drivers_autoprobe=0 失败: %s", e)
                return
            self.logger.info(
                "整场已关闭 PCI drivers_autoprobe（原值=%s）；仅手动 bind 生效（MEP nvme）",
                prev,
            )

    @classmethod
    def restore_pci_drivers_autoprobe_after_suite(cls, logger: Optional[logging.Logger] = None) -> None:
        """全部测试结束后恢复 drivers_autoprobe 为开跑前的值。"""
        global _PCI_DRIVERS_AUTOPROBE_SAVED
        log = logger or get_logger()
        path = _PCI_DRIVERS_AUTOPROBE_PATH
        with _PCI_DRIVERS_AUTOPROBE_LOCK:
            saved = _PCI_DRIVERS_AUTOPROBE_SAVED
            _PCI_DRIVERS_AUTOPROBE_SAVED = None
        if saved is None:
            return
        if not os.path.exists(path):
            log.warning("恢复 drivers_autoprobe 失败: 无 %s (saved=%s)", path, saved)
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(saved)
            log.info("已恢复 PCI drivers_autoprobe=%s", saved)
        except Exception as e:
            log.warning("恢复 drivers_autoprobe=%s 失败: %s", saved, e)

    def unbind_driver(self, bdf: str, timeout_s: float = 20.0) -> Optional[str]:
        name = self._pci_driver_name(bdf)
        if not name:
            return None
        path = f"/sys/bus/pci/drivers/{name}/unbind"
        target = _normalize_pci_bdf(bdf)
        is_gpu = "nvidia" in name.lower() or name.lower() in ("nouveau", "vfio-pci")

        def _do() -> Optional[str]:
            # NVIDIA：先释放 persistenced/DCGM，否则 unbind 会卡在 nv_pci_remove
            if "nvidia" in name.lower():
                try:
                    from .pcie_types import _ensure_nvidia_idle
                    _ensure_nvidia_idle(self.logger)
                except Exception as e:
                    self.logger.warning("释放 NVIDIA 占用失败(继续 unbind): %s", e)

            self.logger.info("unbind 开始: bdf=%s driver=%s timeout=%.0fs", target, name, timeout_s)
            # 与 _sysfs_write_timeout 相同：子进程写，避免 D 态线程拖死本进程
            try:
                self._sysfs_write_timeout(path, target, timeout_s=float(timeout_s))
            except TimeoutError:
                still = self._pci_driver_name(target)
                if still == name:
                    self.logger.error(
                        "unbind 超时(>%ss)且驱动仍绑定: bdf=%s driver=%s — "
                        "视为未卸载，禁止后续当成功处理",
                        int(timeout_s), target, name,
                    )
                    return None
                self.logger.warning(
                    "unbind 超时但驱动已脱离: bdf=%s driver=%s（内核线程可能仍阻塞）",
                    target, name,
                )
                return name
            except Exception as e:
                self.logger.warning("unbind 失败: bdf=%s driver=%s err=%s", target, name, e)
                if self._pci_driver_name(target) == name:
                    return None
                return name
            self.logger.info("unbind 完成: bdf=%s driver=%s", target, name)
            return name

        if is_gpu:
            with _GPU_DRIVER_LOCK:
                return _do()
        return _do()

    def bind_driver(self, bdf: str, driver_name: Optional[str], timeout_s: float = 20.0) -> bool:
        if not driver_name:
            return False
        target = _normalize_pci_bdf(bdf)
        if self._pci_driver_name(target) == driver_name:
            return True
        path = f"/sys/bus/pci/drivers/{driver_name}/bind"
        is_gpu = "nvidia" in driver_name.lower() or driver_name.lower() in ("nouveau", "vfio-pci")
        # GPU bind 易在链路异常时 D 状态卡死；超时缩短，且全局串行
        to = min(float(timeout_s), 8.0) if is_gpu else float(timeout_s)

        def _do() -> bool:
            self.logger.info("bind 开始: bdf=%s driver=%s timeout=%.0fs", target, driver_name, to)
            try:
                self._sysfs_write_timeout(path, target, timeout_s=to)
                if self._pci_driver_name(target) == driver_name:
                    self.logger.info("bind 完成: bdf=%s driver=%s", target, driver_name)
                    return True
                self.logger.warning(
                    "bind 超时/完成后驱动仍未绑定: bdf=%s driver=%s", target, driver_name,
                )
                return False
            except Exception as e:
                self.logger.warning("bind 失败: bdf=%s driver=%s err=%s", target, driver_name, e)
                return False

        if is_gpu:
            with _GPU_DRIVER_LOCK:
                return _do()
        return _do()

    def sysfs_remove_device(self, bdf: str, timeout_s: float = 15.0) -> bool:
        path = f"{self._sysfs_path(bdf)}/remove"
        if not os.path.exists(path):
            return False
        try:
            self._sysfs_write_timeout(path, "1", timeout_s=timeout_s)
            self.logger.info("sysfs remove: bdf=%s", bdf)
            return True
        except Exception as e:
            self.logger.warning("sysfs remove 失败: bdf=%s err=%s", bdf, e)
            return False

    def force_runtime_d0(self, bdf: str) -> bool:
        """清掉 SBR 后内核残留的 D3cold：仅写 PMCSR D0。

        不写 power/control=on（易 D 态卡死）。仅用于 DSP SBR 后恢复下游 EP。
        USP SBR 不保证 Memory BAR/MMIO，不要在 USP 路径上调用。
        """
        if not self.is_config_readable(bdf):
            return False
        try:
            self.set_power_state("D0", bdf)
        except Exception:
            pass
        return self.is_config_readable(bdf)

    def detach_eps_for_bus_reset(
        self, eps: List[str], *, remove_nvme: bool = True, reason: str = "SBR"
    ) -> Dict[str, Dict[str, Optional[str]]]:
        """操作前从内核摘掉下游 EP 驱动（含 MEP）。

        规范不涉及 Linux 驱动。unbind 是为避免复位/断链/D3hot 时内核或上层仍有数据交互导致异常：
        尤其 USP SBR、Link Disable 会打掉管理通道，MEP 若仍 bound 做 NVMe I/O 易把系统搞挂。
        NVMe（含 MEP）在 SBR/Link Disable 时额外 sysfs remove，否则残留 pci_dev 易卡 D3cold。
        D3hot 不能 remove：PMCSR 还要写在这块设备上。GPU 只 unbind、不 remove。
        """
        saved: Dict[str, Dict[str, Optional[str]]] = {}
        for ep in list(dict.fromkeys(eps)):
            if not os.path.exists(self._sysfs_path(ep)):
                continue
            drv = self._pci_driver_name(ep)
            is_nvme = self._is_nvme_ep(ep) or drv == "nvme"
            if not drv and not is_nvme:
                continue
            saved[ep] = {
                "driver": self.unbind_driver(ep) if drv else None,
                "parent": self.get_upstream_bdf(ep),
            }
            if remove_nvme and is_nvme:
                self.sysfs_remove_device(ep)
                self._sleep_with_stop(0.2, step=0.1)
        if saved:
            self.logger.info("%s 前已摘驱动: %s", reason, {k: v.get("driver") for k, v in saved.items()})
        return saved

    def drivers_still_bound(self, eps: List[str]) -> List[str]:
        return [ep for ep in list(dict.fromkeys(eps)) if self._pci_driver_name(ep)]

    def detach_nvme_for_bus_reset(self, eps: List[str]) -> Dict[str, Dict[str, Optional[str]]]:
        return self.detach_eps_for_bus_reset(eps, remove_nvme=True)

    def revive_endpoints_after_reset(
        self, eps: List[str], saved: Dict[str, Dict[str, Optional[str]]]
    ) -> None:
        """SBR / Link Disable / D3hot 后：再枚举 + D0。

        只重新 bind MEP；其它 EP 一律不 bind；rescan 若自动 probe，立刻再 unbind。
        """
        for ep in list(dict.fromkeys(list(eps) + list(saved.keys()))):
            info = saved.get(ep) or {}
            parent = info.get("parent") or self.get_upstream_bdf(ep)
            if not os.path.exists(self._sysfs_path(ep)):
                if parent:
                    self._port_rescan(parent)
                self.pci_rescan()
                self.wait_config_state(ep, True, timeout_s=8.0)
            is_mep = self._is_switch_mgmt_nvme(ep) if os.path.exists(self._sysfs_path(ep)) else False
            is_nvme = ep in saved and (
                self._is_nvme_ep(ep) or (info.get("driver") == "nvme")
            )
            if is_nvme:
                self._sleep_with_stop(3.0, step=0.2)
            if os.path.exists(self._sysfs_path(ep)):
                self.force_runtime_d0(ep)
            need_reenum = is_nvme and (not self.is_config_readable(ep))
            if need_reenum:
                self.logger.warning("NVMe 复位后仍不可访问，remove+父桥 rescan: bdf=%s parent=%s", ep, parent)
                self.unbind_driver(ep)
                self.sysfs_remove_device(ep)
                self._sleep_with_stop(0.3, step=0.1)
                if parent:
                    self._port_rescan(parent)
                self.pci_rescan()
                self.wait_config_state(ep, True, timeout_s=10.0)
                if os.path.exists(self._sysfs_path(ep)):
                    self.force_runtime_d0(ep)
                    is_mep = self._is_switch_mgmt_nvme(ep)
            if not os.path.exists(self._sysfs_path(ep)):
                continue
            cur_drv = self._pci_driver_name(ep)
            if is_mep:
                if cur_drv != "nvme":
                    self.revive_dead_nvme_controller(ep)
                continue
            # 非 MEP：卸掉 + driver_override 钉死（防下次 rescan 再绑 nvidia）
            if cur_drv:
                self.logger.info(
                    "驱动保持卸除: bdf=%s 卸掉自动 probe 的 %s",
                    ep, cur_drv,
                )
            self.block_driver_autobind(ep)

    def unbind_probed_eps(self, eps: List[str]) -> None:
        """USP SBR 后再枚举可能自动 probe 驱动；立刻 unbind + driver_override。

        始终保留 MEP。
        """
        for ep in list(dict.fromkeys(eps)):
            if not os.path.exists(self._sysfs_path(ep)):
                continue
            if self._is_switch_mgmt_nvme(ep):
                continue
            self.block_driver_autobind(ep)

    @classmethod
    def _port_type_from_exp_flags(cls, cap_reg: int) -> PortType:
        return cls._PORT_TYPE_MAP.get((int(cap_reg) >> 4) & 0x0F, PortType.EP)

    def _sysfs_path(self, bdf: str = None) -> str:
        target = _normalize_pci_bdf(bdf or self.bdf)
        return f"/sys/bus/pci/devices/{target}"

    def _port_type_of(self, bdf: str = None) -> Optional[PortType]:
        target = bdf or self.bdf
        try:
            cap_reg = self.read_config(self.PCI_EXP_FLAGS, 2, target)
            return self._port_type_from_exp_flags(cap_reg)
        except Exception:
            return None

    def _is_pci_bridge(self, bdf: str = None) -> bool:
        target = bdf or self.bdf
        try:
            header = self.read_config(0x0E, 1, target)
            return (int(header) & 0x7F) == 1
        except Exception:
            return False

    def get_link_partner_bdf(self, bdf: str = None) -> Optional[str]:
        children = self.get_child_devices(bdf)
        return children[0] if children else None

    def _detect_capabilities(self, bdf: str = None) -> PCIeCapabilities:
        try:
            cap_reg = self.read_config(self.PCI_EXP_FLAGS, 2, bdf)
            port_type = self._port_type_from_exp_flags(cap_reg)
            lnk_cap = self.read_config(self.PCI_LINK_CAP, 4, bdf)
            max_speed = lnk_cap & 0x0F
            max_width = (lnk_cap >> 4) & 0x3F

            lnk_sta = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
            current_speed = lnk_sta & 0x0F
            current_width = (lnk_sta >> 4) & 0x3F

            lnk_ctl2 = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf)
            target_speed = lnk_ctl2 & 0x0F

            speed_map = {1: "2.5GT/s", 2: "5GT/s", 3: "8GT/s", 4: "16GT/s", 5: "32GT/s", 6: "64GT/s"}

            return PCIeCapabilities(
                port_type=port_type,
                link_cap_speed=speed_map.get(max_speed, f"Gen{max_speed}"),
                link_cap_width=max_width,
                current_speed=speed_map.get(current_speed, f"Gen{current_speed}"),
                current_width=current_width,
                target_link_speed=target_speed,
                max_link_speed=max_speed,
                aspm_support=bool(lnk_cap & 0x0C00)
            )
        except Exception as e:
            self.logger.warning("无法检测设备能力: %s", e)
            return PCIeCapabilities(
                port_type=PortType.EP,
                link_cap_speed="Unknown",
                link_cap_width=0,
                current_speed="Unknown",
                current_width=0,
                target_link_speed=1,
                max_link_speed=1,
                aspm_support=False
            )

    def read_config(self, offset: Union[int, str], size: int = 1, bdf: str = None) -> int:
        try:
            if bdf is None:
                bdf = self.bdf
            bdf_use = bdf
            size_map = {1: 'B', 2: 'W', 4: 'L'}
            fmt = size_map.get(size, 'B')
            if isinstance(offset, int):
                result = _run(
                    ["setpci", "-s", bdf_use, f"{offset:02x}.{fmt}"],
                    capture_output=True, text=True, check=True, timeout=5,
                )
            elif isinstance(offset, str):
                result = _run(
                    ["setpci", "-s", bdf_use, f"{offset}.{fmt}"],
                    capture_output=True, text=True, check=True, timeout=5,
                )
            return int(result.stdout.strip(), 16)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError("读取配置空间超时: %s" % e)
        except subprocess.CalledProcessError as e:
            config_path = f"/sys/bus/pci/devices/{_normalize_pci_bdf(bdf_use)}/config"
            if isinstance(offset, int) and os.path.exists(config_path):
                with open(config_path, 'rb') as f:
                    f.seek(offset)
                    data = f.read(size)
                    if size == 1:
                        return struct.unpack('B', data)[0]
                    elif size == 2:
                        return struct.unpack('H', data)[0]
                    elif size == 4:
                        return struct.unpack('I', data)[0]
            raise RuntimeError(f"读取配置空间失败: {e}")

    def write_config(self, offset: Union[int, str], value: int, size: int = 1, bdf: str = None):
        try:
            if bdf is None:
                bdf = self.bdf
            size_map = {1: 'B', 2: 'W', 4: 'L'}
            fmt = size_map.get(size, 'B')
            hex_fmt = {1: '%02x', 2: '%04x', 4: '%08x'}
            hex_val = hex_fmt.get(size, '%02x') % value
            if isinstance(offset, int):
                reg = f"{offset:02x}.{fmt}={hex_val}"
            else:
                reg = f"{offset}.{fmt}={hex_val}"
            _run(["setpci", "-s", bdf, reg], capture_output=True, check=True, timeout=5)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError("写入配置空间超时: %s" % e)
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"写入配置空间失败: {e}")

    def _sbr_pulse(self, bdf: str, hold_s: float = 1.0) -> int:
        """BRIDGE_CONTROL bit6 Secondary Bus Reset 脉冲，写完必须回读。

        置 1 保持 hold_s（规范 ≥1ms，默认 1s 对齐金标准），再清 0。
        清 0 用「当前值 & ~0x40」，避免用过期的 br_ctl 把别的位写乱；
        若回读 bit6 仍为 1 则再清，仍失败则抛错（否则 secondary bus 一直在复位，
        下游永远枚举不回来，看起来像 rescan 失败）。

        Ctrl+C / 全局 stop 也必须清 bit6：二次总线停在 Reset 时邻口 setpci 会在
        内核里卡住，主线程 ThreadPool 退出表现为 hang。
        """
        asserted = False
        last = 0
        try:
            br_ctl = int(self.read_config(self.PCI_BRIDGE_CONTROL, 2, bdf))
            self.logger.info(
                "SBR pulse: bdf=%s BridgeControl 0x%04x -> 0x%04x (assert bit6, hold=%.3fs)",
                bdf, br_ctl, br_ctl | 0x40, hold_s,
            )
            self.write_config(self.PCI_BRIDGE_CONTROL, br_ctl | 0x40, 2, bdf)
            asserted = True
            rb_set = int(self.read_config(self.PCI_BRIDGE_CONTROL, 2, bdf))
            if (rb_set & 0x40) == 0:
                asserted = False
                self.logger.error(
                    "SBR pulse: bdf=%s 置 1 回读失败 BridgeControl=0x%04x", bdf, rb_set,
                )
                raise RuntimeError("SBR bit6 置 1 未生效: bdf=%s rb=0x%04x" % (bdf, rb_set))
            self._sleep_with_stop(hold_s, step=min(0.1, hold_s))

            last = rb_set
            for attempt in range(1, 4):
                cur = int(self.read_config(self.PCI_BRIDGE_CONTROL, 2, bdf))
                self.write_config(self.PCI_BRIDGE_CONTROL, cur & ~0x40, 2, bdf)
                last = int(self.read_config(self.PCI_BRIDGE_CONTROL, 2, bdf))
                self.logger.info(
                    "SBR pulse: bdf=%s deassert try=%s wrote=0x%04x readback=0x%04x",
                    bdf, attempt, cur & ~0x40, last,
                )
                if (last & 0x40) == 0:
                    asserted = False
                    return last
                self._sleep_with_stop(0.05, step=0.05)
            self.logger.error(
                "SBR pulse: bdf=%s 清 0 后 bit6 仍为 1 readback=0x%04x（secondary bus 仍在复位）",
                bdf, last,
            )
            raise RuntimeError("SBR bit6 未能清 0: bdf=%s rb=0x%04x" % (bdf, last))
        finally:
            if asserted:
                try:
                    cur = int(self.read_config(self.PCI_BRIDGE_CONTROL, 2, bdf))
                    if cur & 0x40:
                        self.write_config(self.PCI_BRIDGE_CONTROL, cur & ~0x40, 2, bdf)
                        self.logger.warning(
                            "SBR pulse: bdf=%s stop/异常，已强制清 bit6（否则邻口配置访问会 hang）",
                            bdf,
                        )
                except Exception as e:
                    self.logger.error(
                        "SBR pulse: bdf=%s 强制清 bit6 失败 err=%s", bdf, e,
                    )

    def get_link_status(self, bdf: str = None) -> Dict[str, str]:
        try:
            if bdf is None:
                bdf = self.bdf
            cap = self.read_config(self.PCI_LINK_CAP, 4, bdf)
            sta = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
            ctl2 = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf)
            cap_speed = cap & 0x0F
            cap_width = (cap >> 4) & 0x3F
            cur_speed = sta & 0x0F
            cur_width = (sta >> 4) & 0x3F
            training = bool(sta & 0x0800)
            dll_active = bool(sta & 0x2000)
            tgt_speed = ctl2 & 0x0F
            return {
                "capability": "LnkCap: Speed %s, Width x%s" % (_pcie_speed_str(cap_speed), cap_width),
                "status": "LnkSta: Speed %s, Width x%s, Trn=%s, DLL=%s"
                % (_pcie_speed_str(cur_speed), cur_width, int(training), int(dll_active)),
                "control2": "LnkCtl2: Target Speed %s" % _pcie_speed_str(tgt_speed),
            }
        except Exception:
            return {}

    def dsp_hot_reset(self, bdf: str = None) -> bool:
        """DSP SBR：只复位该端口 secondary bus 上的 EP（规范 Conventional Reset）。

        DSP/USP 自身保持可访问，再枚举后 Memory 空间通常可恢复，因此复位前
        unbind、复位后 D0 + bind 合法。
        """
        try:
            if bdf is None:
                bdf = self.bdf
            if not self._is_pci_bridge(bdf):
                self.logger.info("dsp_hot_reset: bdf=%s 非桥设备，回退 sysfs hot reset", bdf)
                return self.hot_reset(bdf)

            pre_ds = self.list_downstream_bdfs(bdf)
            pre_eps = self.list_endpoint_descendants(bdf)
            self.logger.info(
                "dsp_hot_reset: bdf=%s 准备 detach 下游 EP=%s (unbind 前会清理 GPU 占用)",
                bdf, pre_eps,
            )
            saved_eps = self.detach_eps_for_bus_reset(pre_eps, remove_nvme=True)
            self.logger.info("dsp_hot_reset: bdf=%s detach 完成 saved=%s", bdf, list(saved_eps.keys()))
            self._sbr_pulse(bdf, hold_s=1.0)
            self.logger.info("dsp_hot_reset: bdf=%s SBR 已释放，等待 5s 下游枚举恢复", bdf)
            self._sleep_with_stop(5.0, step=0.2)

            vend = None
            try:
                vend = self.read_config(0x00, 2, bdf)
                dsp_alive = (vend is not None) and (int(vend) not in (0, 0xFFFF))
            except Exception:
                dsp_alive = False
            self.logger.info(
                "dsp_hot_reset: bdf=%s DSP-readable=%s (VENDOR_ID=0x%04x)",
                bdf, dsp_alive, int(vend) if vend is not None else 0xFFFF,
            )
            if not dsp_alive:
                self.logger.error(
                    "dsp_hot_reset FAIL: bdf=%s SBR 后桥设备自身不可读 (VENDOR_ID dead)", bdf,
                )
                return False

            try:
                # 与全局 pci_rescan 共用锁，避免多 DSP 并行 SBR 时互相踩枚举。
                # 注意：此处若静默 hang，多半是其它口占用锁或本口 sysfs rescan 卡在内核。
                self.logger.info("dsp_hot_reset: bdf=%s 准备 port rescan（可能等待全局锁）", bdf)
                self._port_rescan(bdf)
            except TestAborted:
                raise
            except Exception as e:
                self.logger.warning("dsp_hot_reset: rescan 失败(忽略) bdf=%s err=%s", bdf, e)

            ds_list = self.list_downstream_bdfs(bdf)
            if pre_ds and not ds_list:
                self.logger.warning(
                    "dsp_hot_reset: bdf=%s per-port rescan 后下游仍空 pre=%s，全局 rescan 再等",
                    bdf, pre_ds,
                )
                self.pci_rescan()
                for child in pre_ds:
                    self.wait_config_state(child, True, timeout_s=10.0)
                ds_list = self.list_downstream_bdfs(bdf)
            if pre_ds and not ds_list:
                self.logger.error(
                    "dsp_hot_reset FAIL: bdf=%s SBR 前下游=%s，恢复后仍为空",
                    bdf, pre_ds,
                )
                return False
            self.logger.info(
                "dsp_hot_reset PASS: bdf=%s downstream=%s (%d device(s))",
                bdf, ds_list, len(ds_list),
            )
            self.revive_endpoints_after_reset(pre_eps or ds_list, saved_eps)
            return True

        except TestAborted as e:
            self.logger.error(
                "DSP Hot Reset 被全局 stop 中止: bdf=%s err=%s "
                "(非本口 SBR 断言失败；请看先失败设备的 device.log)",
                bdf if bdf else self.bdf, e,
            )
            raise
        except Exception as e:
            self.logger.error("DSP Hot Reset 失败: %s", e)
            return False

    def _check_cmdline_assign_busses(self) -> bool:
        """检查 /proc/cmdline 是否配置了 pci=assign-busses。

        USP SBR 会复位其下游整棵 Switch/EP 树，复位后各设备 bus 号需要内核
        重新分配，因此必须在内核 cmdline 配置 assign-busses（如 pci=assign-busses
        或 pci=realloc,assign-busses）。缺失时无法安全执行 USP SBR。
        """
        try:
            with open("/proc/cmdline", "r", encoding="utf-8", errors="ignore") as f:
                cmdline = f.read()
            return "assign-busses" in cmdline
        except Exception as e:
            self.logger.warning("读取 /proc/cmdline 失败(忽略): %s", e)
            return False

    def get_upstream_bdf(self, bdf: str = None) -> Optional[str]:
        """返回 USP 上游的 Root Port (RP) BDF。

        PCIe 拓扑: RP(Root Port, port type=4) -> USP(Upstream Switch Port, type=5)
                          -> DSP -> EP
        USP 是 Switch 的上游端口，其自身寄存器不暴露可用于 Retrain/切速的链路
        控制寄存器（PCIe 规范中链路由 RP 侧主导），因此 Retrain/切速/TxEq 需在
        链路另一端的 RP 上执行。通过 sysfs 设备树向上查找最近的完整 BDF 祖先
        即为此 USP 的上游 RP。
        """
        if bdf is None:
            bdf = self.bdf
        try:
            real = os.path.realpath(self._sysfs_path(bdf))
            cur = os.path.dirname(real)
            while cur and cur != "/":
                name = os.path.basename(cur)
                if _is_full_bdf_name(name):
                    return name.lower()
                parent = os.path.dirname(cur)
                if parent == cur:
                    break
                cur = parent
        except Exception as e:
            self.logger.warning("get_upstream_bdf 失败(忽略): bdf=%s err=%s", bdf, e)
        return None

    @classmethod
    def begin_usp_sbr_wave(cls, expected: int) -> None:
        """多 USP 并行 Type0 前设置本波人数；串行时传 1（或不调用，默认就是 1）。"""
        global _USP_SBR_WAVE_EXPECTED, _USP_SBR_WAVE_ARRIVED, _USP_SBR_WAVE_GEN
        global _USP_SBR_WAVE_LEADER_GEN, _USP_SBR_WAVE_RESCAN_DONE_GEN
        n = max(1, int(expected or 1))
        with _USP_SBR_WAVE_LOCK:
            _USP_SBR_WAVE_EXPECTED = n
            _USP_SBR_WAVE_ARRIVED = 0
            _USP_SBR_WAVE_GEN += 1
            _USP_SBR_WAVE_LEADER_GEN = -1
            _USP_SBR_WAVE_RESCAN_DONE_GEN = -1
            _USP_SBR_WAVE_CV.notify_all()

    @staticmethod
    def _usp_sbr_leave_wave() -> None:
        """脉冲前失败 / abort：减少本波人数，避免其它口卡在共享 rescan 屏障。"""
        global _USP_SBR_WAVE_EXPECTED, _USP_SBR_WAVE_ARRIVED
        with _USP_SBR_WAVE_LOCK:
            # 已经进屏障的口不能再减人数，否则会把同波提前放行
            if _USP_SBR_WAVE_EXPECTED > _USP_SBR_WAVE_ARRIVED:
                _USP_SBR_WAVE_EXPECTED -= 1
            if (
                _USP_SBR_WAVE_ARRIVED >= _USP_SBR_WAVE_EXPECTED
                and _USP_SBR_WAVE_RESCAN_DONE_GEN < _USP_SBR_WAVE_GEN
            ):
                # 只剩自己或已到齐但还没人做 rescan：唤醒，让 leader 逻辑可继续
                pass
            _USP_SBR_WAVE_CV.notify_all()

    def _usp_sbr_shared_rescan_barrier(self, bdf: str) -> None:
        """各口做完「rescan 前 EP 不可读」检查后汇合；一人做全局 pci_rescan，其余等待。"""
        global _USP_SBR_WAVE_ARRIVED, _USP_SBR_WAVE_LEADER_GEN, _USP_SBR_WAVE_RESCAN_DONE_GEN
        my_gen = 0
        leader = False
        expected = 1
        with _USP_SBR_WAVE_LOCK:
            my_gen = _USP_SBR_WAVE_GEN
            _USP_SBR_WAVE_ARRIVED += 1
            arrived = _USP_SBR_WAVE_ARRIVED
            expected = _USP_SBR_WAVE_EXPECTED
            if arrived < expected:
                self.logger.info(
                    "USP SBR: bdf=%s 等待同波其它口完成脉冲后再共用 pci_rescan "
                    "(%s/%s)",
                    bdf, arrived, expected,
                )
                while (
                    _USP_SBR_WAVE_RESCAN_DONE_GEN < my_gen
                    and _USP_SBR_WAVE_ARRIVED < _USP_SBR_WAVE_EXPECTED
                ):
                    self._check_stop()
                    _USP_SBR_WAVE_CV.wait(timeout=0.5)
            if _USP_SBR_WAVE_RESCAN_DONE_GEN >= my_gen:
                self.logger.info(
                    "USP SBR: bdf=%s 同波共用 pci_rescan 已完成，继续本口恢复",
                    bdf,
                )
                return
            if (
                _USP_SBR_WAVE_ARRIVED >= _USP_SBR_WAVE_EXPECTED
                and _USP_SBR_WAVE_LEADER_GEN != my_gen
            ):
                _USP_SBR_WAVE_LEADER_GEN = my_gen
                leader = True
                expected = _USP_SBR_WAVE_EXPECTED

        if leader:
            self.logger.info(
                "USP SBR: bdf=%s 作为本波 leader 执行共用 pci_rescan (expected=%s)",
                bdf, expected,
            )
            self.pci_rescan()
            with _USP_SBR_WAVE_LOCK:
                _USP_SBR_WAVE_RESCAN_DONE_GEN = my_gen
                _USP_SBR_WAVE_CV.notify_all()
            return

        with _USP_SBR_WAVE_LOCK:
            while _USP_SBR_WAVE_RESCAN_DONE_GEN < my_gen:
                self._check_stop()
                _USP_SBR_WAVE_CV.wait(timeout=0.5)
        self.logger.info(
            "USP SBR: bdf=%s 同波共用 pci_rescan 已完成，继续本口恢复",
            bdf,
        )

    def usp_hot_reset(self, bdf: str = None) -> bool:
        """USP SBR (对齐金标准 test_loop_sbr.py test_pcie_sys_rst_003)。

        Bridge Control SBR 把 USP secondary 整棵 Switch/EP 树送进 Conventional Reset。
        规范只要求桥自身配置空间仍可读、软件再枚举；不要求 GPU/NVMe Memory BAR
        在父 DSP 同时复位时恢复。因此：
          - SBR 前 unbind 下游驱动（含 MEP；NVMe 再 sysfs remove），避免复位期间
            仍有 NVMe/GPU 数据交互把系统搞挂
          - SBR 后只做 rescan + 配置空间断言；外设不 bind（MMIO 常仍为 0xff）；
            MEP 再 bind（与 UART 无关，带内 diagnostics/fwlog 仍可用）
        流程对齐 method.sbr_set：BRIDGE_CONTROL bit6 脉冲 1s -> 等5s
          -> USP 可读、rescan 前外设 EP 不可读 -> pci_rescan。
        多 USP 并行时：各口先并行完成脉冲与「rescan 前 EP 不可读」检查，再共用一次
        全局 pci_rescan，避免先做完的口把其它口下游重新枚举回来。
        若 /proc/cmdline 缺失 assign-busses -> ERROR。
        """
        joined_wave = False
        try:
            if bdf is None:
                bdf = self.bdf
            if not self._check_cmdline_assign_busses():
                self.logger.error(
                    "USP SBR FAIL: bdf=%s 但 /proc/cmdline 未配置 pci=assign-busses。"
                    "USP SBR 会复位下游 Switch/EP 树，需先在 grub 添加 pci=assign-busses"
                    " 并重启后再测试（缺失时无法保证复位后 bus 号分配）。",
                    bdf,
                )
                self._usp_sbr_leave_wave()
                return False

            pre_ds = self.list_downstream_bdfs(bdf)
            pre_eps_all = self.list_endpoint_descendants(bdf)
            # 金标准检查的是外设 EP。Switch 虚拟功能 205e:0000/0010/0020/0030 复位后常仍可读；
            # 级联 Switch（同 vendor、其它 device id）要参与掉枚举断言。
            pre_eps = []
            nvme_eps = []
            for ep in pre_eps_all:
                try:
                    vend = int(self.read_config(0x00, 2, ep))
                except Exception:
                    vend = 0
                if self._is_nvme_ep(ep) or self._pci_driver_name(ep) == "nvme":
                    nvme_eps.append(ep)
                try:
                    did = int(self.read_config(0x02, 2, ep))
                except Exception:
                    did = -1
                if _is_switch_virtual_function("%04x" % vend, "%04x" % did if did >= 0 else ""):
                    continue
                pre_eps.append(ep)
            saved_eps = self.detach_eps_for_bus_reset(
                list(dict.fromkeys(nvme_eps + pre_eps_all)), remove_nvme=True
            )
            self.logger.info(
                "USP SBR: bdf=%s 开始脉冲 pre_dsp=%s pre_ep=%s (skip_internal=%s)",
                bdf, pre_ds, pre_eps,
                [x for x in pre_eps_all if x not in pre_eps],
            )
            self._sbr_pulse(bdf, hold_s=1.0)
            self._sleep_with_stop(5.0, step=0.2)

            # 金标准 test_pcie_sys_rst_003: USP 可读；rescan 前下游 EP 配置空间不可读
            # 必须在任何全局 pci_rescan 之前完成（并行时其它口的 rescan 也会扫回本树）
            usp_ok = self.is_config_readable(bdf)
            still_up: List[str] = []
            if pre_eps:
                still_up = [ep for ep in pre_eps if self.is_config_readable(ep)]
                if not still_up:
                    self.logger.info("USP SBR: rescan 前下游 EP 已不可读: %s", pre_eps)
            else:
                self.logger.warning("USP SBR: 未发现外设 EP，跳过 rescan 前 EP 不可读断言")

            joined_wave = True
            self._usp_sbr_shared_rescan_barrier(bdf)

            self._port_rescan(bdf)
            for info in saved_eps.values():
                parent = (info or {}).get("parent")
                if parent:
                    self._port_rescan(parent)

            recover_targets = list(dict.fromkeys(list(pre_ds) + list(pre_eps) + list(nvme_eps)))
            recovered = []
            missing = []
            for child in recover_targets:
                if self.wait_config_state(child, True, timeout_s=10.0):
                    recovered.append(child)
                else:
                    missing.append(child)
            if missing:
                # 补扫仍串行加锁；只对本口缺失设备再试，不再掀开其它口的「rescan 前」窗口
                self.pci_rescan()
                still = []
                for child in missing:
                    if self.wait_config_state(child, True, timeout_s=8.0):
                        recovered.append(child)
                    else:
                        still.append(child)
                missing = still

            # 仅摘 EP 驱动；不要 unbind DSP/pcieport。外设不 bind；MEP 始终恢复。
            self.unbind_probed_eps(list(dict.fromkeys(nvme_eps + pre_eps)))
            self.revive_switch_mgmt_nvmes(bdf)

            if not usp_ok:
                self.logger.error("USP SBR FAIL: bdf=%s 复位后 USP 自身配置空间不可读", bdf)
                return False
            if still_up:
                self.logger.error(
                    "USP SBR FAIL: rescan 前下游 EP 仍可读: %s (期望 Secondary Bus Reset 掉枚举)",
                    still_up,
                )
                return False
            if pre_eps and any(ep in missing for ep in pre_eps):
                self.logger.error(
                    "USP SBR FAIL: bdf=%s pci_rescan 后 EP 仍未恢复: missing=%s",
                    bdf, missing,
                )
                return False
            if pre_ds and not any(ds in recovered for ds in pre_ds):
                self.logger.error("USP SBR FAIL: bdf=%s pci_rescan 后 DSP 仍未恢复: %s", bdf, pre_ds)
                return False
            self.logger.info("USP SBR PASS: bdf=%s recovered=%s missing=%s", bdf, recovered, missing)
            return True
        except TestAborted as e:
            if not joined_wave:
                self._usp_sbr_leave_wave()
            else:
                # 已到屏障：尽量让 leader/同伴结束，避免死等
                with _USP_SBR_WAVE_LOCK:
                    _USP_SBR_WAVE_CV.notify_all()
            self.logger.error(
                "USP Hot Reset 被全局 stop 中止: bdf=%s err=%s (非本口断言失败)",
                bdf if bdf else self.bdf, e,
            )
            raise
        except Exception as e:
            if not joined_wave:
                self._usp_sbr_leave_wave()
            self.logger.error("USP Hot Reset 失败: %s", e)
            return False

    def dsp_link_disable(self, bdf: str = None) -> bool:
        return self.set_link_disable(bdf)

    def set_link_disable(self, bdf: str = None) -> bool:
        saved_eps: Dict[str, Dict[str, Optional[str]]] = {}
        try:
            if bdf is None:
                bdf = self.bdf
            lnk_ctl = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
            self._sleep_with_stop(0.1)
            lnk_sta = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
            start_speed, start_width, start_training, start_dll_active = self._parse_lnk_sta(lnk_sta)
            self.logger.info(
                "Link Disable/Enable start: bdf=%s lnk_ctl=0x%04x lnk_sta=0x%04x speed=Gen%s width=x%s training=%s dll_active=%s",
                bdf,
                lnk_ctl,
                lnk_sta,
                start_speed,
                start_width,
                start_training,
                start_dll_active,
            )

            require_dll = self.reports_dll_active(bdf)
            # Disable 会断链；含 MEP 时必须先卸驱动，避免 NVMe 仍在做 I/O 导致系统异常。
            # 带内 LTSSM 改到 Enable + revive MEP 之后。
            mgmt_nvmes = self.switch_mgmt_nvme_bdfs(bdf)
            need_down_ltssm = False
            need_l0_ltssm = False
            link_eps = self.list_endpoint_descendants(bdf)
            saved_eps = self.detach_eps_for_bus_reset(
                link_eps, remove_nvme=True, reason="Link Disable"
            )
            still = self.drivers_still_bound(link_eps)
            if still:
                self.logger.error("Link Disable 前驱动仍绑定，中止: %s", still)
                return False
            self.logger.info("Link Disable: bdf=%s write lnk_ctl=0x%04x", bdf, (lnk_ctl | 0x10))
            self.write_config(self.PCI_LINK_CONTROL, lnk_ctl | 0x10, 2, bdf)
            self._sleep_with_stop(0.1)
            deadline_disable = time.time() + 3.0
            lnk_ctl_after_disable = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
            lnk_sta_after_disable = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
            while time.time() < deadline_disable:
                self._check_stop()
                speed_d, width_d, training_d, dll_d = self._parse_lnk_sta(lnk_sta_after_disable)
                if self.link_down_ok(width_d, dll_d, require_dll):
                    break
                self._sleep_with_stop(0.1, step=0.1)
                lnk_sta_after_disable = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
            speed_d, width_d, training_d, dll_d = self._parse_lnk_sta(lnk_sta_after_disable)
            self.logger.info(
                "Link Disabled: bdf=%s lnk_ctl=0x%04x lnk_sta=0x%04x speed=Gen%s width=x%s training=%s dll_active=%s",
                bdf,
                lnk_ctl_after_disable,
                lnk_sta_after_disable,
                speed_d,
                width_d,
                training_d,
                dll_d,
            )
            if not self.link_down_ok(width_d, dll_d, require_dll):
                self.logger.error(
                    "Link Disable ineffective: bdf=%s lnk_sta=0x%04x width=x%s dll_active=%s dlllarc=%s",
                    bdf,
                    lnk_sta_after_disable,
                    width_d,
                    dll_d,
                    int(require_dll),
                )
                if mgmt_nvmes:
                    need_down_ltssm = True
                    self.logger.info(
                        "Link Disable 期间管理 NVMe 不可达，LTSSM 改到 Enable 后读: %s",
                        mgmt_nvmes,
                    )
                elif self._ltssm_confirm("down", bdf, why="LnkSta未显示link down") is True:
                    self.logger.info("LTSSM 兜底通过: Disable 期间见 Disabled/Detect/Polling")
                else:
                    return False

            partner = self.get_link_partner_bdf(bdf)
            pre_ds = self.list_downstream_bdfs(bdf)
            down_targets = list(dict.fromkeys(([partner] if partner else []) + list(pre_ds)))
            for child in down_targets:
                if not self.wait_config_state(child, False, timeout_s=3.0):
                    self.logger.error(
                        "Link Disable 后下游配置空间仍可读: parent=%s child=%s",
                        bdf, child,
                    )
                    return False
            if down_targets:
                self.logger.info("Link Disable: 下游配置空间已不可读: %s", down_targets)

            self.logger.info("Link Enable: bdf=%s write lnk_ctl=0x%04x", bdf, (lnk_ctl & ~0x10))
            self.write_config(self.PCI_LINK_CONTROL, lnk_ctl & ~0x10, 2, bdf)
            self._sleep_with_stop(0.2)

            # Enable 后内核不会自动重新枚举下游，必须 rescan 才能正常工作
            self.logger.info("Link Enable 后执行 rescan 以恢复下游枚举: bdf=%s", bdf)
            self._port_rescan(bdf)
            self.pci_rescan()

            if not os.path.exists(self._sysfs_path(bdf)):
                self.logger.error("Link Enable+rescan 后设备 sysfs 不存在: bdf=%s", bdf)
                return False

            deadline_enable = time.time() + 30.0
            lnk_ctl_after_enable = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
            lnk_sta_after_enable = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
            last_good = False
            while time.time() < deadline_enable:
                self._check_stop()
                speed_e, width_e, training_e, dll_e = self._parse_lnk_sta(lnk_sta_after_enable)
                if self.link_up_ok(speed_e, width_e, training_e, dll_e, require_dll):
                    last_good = True
                    break
                self._sleep_with_stop(0.2, step=0.2)
                lnk_sta_after_enable = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
            speed_e, width_e, training_e, dll_e = self._parse_lnk_sta(lnk_sta_after_enable)
            self.logger.info(
                "Link Enabled: bdf=%s lnk_ctl=0x%04x lnk_sta=0x%04x speed=Gen%s width=x%s training=%s dll_active=%s",
                bdf,
                lnk_ctl_after_enable,
                lnk_sta_after_enable,
                speed_e,
                width_e,
                training_e,
                dll_e,
            )
            if not last_good:
                self.logger.error(
                    "Timeout waiting link recover after enable+rescan (>30s): bdf=%s lnk_sta=0x%04x",
                    bdf,
                    lnk_sta_after_enable,
                )
                if mgmt_nvmes:
                    need_l0_ltssm = True
                    self.logger.info("Enable 后链路未起，等管理 NVMe 恢复后再读 LTSSM: %s", mgmt_nvmes)
                elif self._ltssm_confirm("l0", bdf, why="Enable后LnkSta未恢复") is True:
                    self.logger.info("LTSSM 兜底通过: Enable 后历史中有 L0")
                else:
                    return False

            recovered = []
            missing = []
            for child in down_targets:
                if self.wait_config_state(child, True, timeout_s=12.0):
                    recovered.append(child)
                else:
                    missing.append(child)
            if missing:
                self.logger.info("下游仍未恢复，再次 rescan 后重试: missing=%s", missing)
                self._port_rescan(bdf)
                self.pci_rescan()
                still_missing = []
                for child in missing:
                    if self.wait_config_state(child, True, timeout_s=8.0):
                        recovered.append(child)
                    else:
                        still_missing.append(child)
                missing = still_missing
            if self.need_mep_driver():
                for ep in mgmt_nvmes:
                    self.revive_dead_nvme_controller(ep)
            live_idx = None
            spm = getattr(self, "_switch_port_map", None)
            if self.need_mep_driver() and spm is not None and mgmt_nvmes:
                live_idx = spm.live_index_for_mep(mgmt_nvmes)
            if down_targets and missing:
                ds_now = self.list_downstream_bdfs(bdf)
                self.logger.error(
                    "Link Enable+rescan 后下游配置空间未恢复: parent=%s missing=%s downstream_now=%s",
                    bdf, missing, ds_now,
                )
                return False
            if recovered:
                self.logger.info("Link Enable+rescan: 下游已恢复 %s", recovered)
            if need_down_ltssm:
                if self._ltssm_confirm(
                    "down", bdf, why="LnkSta未显示link down", switch_index=live_idx,
                ) is True:
                    self.logger.info("LTSSM 兜底通过: Enable 后历史见 Disabled/Detect/Polling")
                else:
                    return False
            if need_l0_ltssm:
                if self._ltssm_confirm(
                    "l0", bdf, why="Enable后LnkSta未恢复", switch_index=live_idx,
                ) is True:
                    self.logger.info("LTSSM 兜底通过: Enable 后历史中有 L0")
                else:
                    return False

            stable = True
            for _ in range(5):
                self._sleep_with_stop(0.2, step=0.2)
                cur = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
                s2, w2, t2, d2 = self._parse_lnk_sta(cur)
                if not self.link_up_ok(s2, w2, t2, d2, require_dll):
                    stable = False
                    self.logger.error("Link unstable after enable: bdf=%s lnk_sta=0x%04x", bdf, cur)
                    break
            if not stable and not need_l0_ltssm:
                if self._ltssm_confirm("l0", bdf, why="Enable后链路抖动", switch_index=live_idx if mgmt_nvmes else None) is True:
                    self.logger.info("LTSSM 兜底通过: Enable 后稳定 L0 证据存在")
                else:
                    return False

            if speed_e < start_speed or width_e < start_width:
                self.logger.warning(
                    "Link degraded after disable/enable: bdf=%s speed Gen%s->Gen%s width x%s->x%s",
                    bdf,
                    start_speed,
                    speed_e,
                    start_width,
                    width_e,
                )
            self.revive_endpoints_after_reset(list(saved_eps.keys()), saved_eps)
            saved_eps = {}
            return True
        except TestAborted as e:
            # 保留阶段上下文，避免 device.log 只剩笼统的 Stop requested
            try:
                sta = self.read_config(self.PCI_LINK_STATUS, 2, bdf if bdf else self.bdf)
                spd, w, trn, dll = self._parse_lnk_sta(sta)
                self.logger.error(
                    "Link Disable/Enable 被全局 stop 中止: bdf=%s err=%s "
                    "last_lnk_sta=0x%04x Gen%s x%s trn=%s dll=%s "
                    "(若本口 Disable/Enable 已部分完成，请对照 run.log 中先失败的设备)",
                    bdf if bdf else self.bdf, e, sta, spd, w, int(trn), int(dll),
                )
            except Exception:
                self.logger.error(
                    "Link Disable/Enable 被全局 stop 中止: bdf=%s err=%s",
                    bdf if bdf else self.bdf, e,
                )
            raise
        except Exception as e:
            self.logger.error("Link Disable 失败: %s", e)
            return False
        finally:
            if saved_eps:
                self._reenable_link_and_rebind(bdf if bdf else self.bdf, saved_eps)

    def _reenable_link_and_rebind(
        self, bdf: str, saved: Dict[str, Dict[str, Optional[str]]]
    ) -> None:
        """Link Disable 中途失败时清 Disable 位、重新枚举，再把驱动绑回去。"""
        try:
            lnk_ctl = int(self.read_config(self.PCI_LINK_CONTROL, 2, bdf))
            if lnk_ctl & 0x10:
                self.write_config(self.PCI_LINK_CONTROL, lnk_ctl & ~0x10, 2, bdf)
                self.logger.warning("Link Disable 未完成，已清 Disable 位: bdf=%s", bdf)
                self._port_rescan(bdf)
                self.pci_rescan()
        except Exception as e:
            self.logger.warning("恢复 Link Enable 失败: bdf=%s err=%s", bdf, e)
        try:
            self.revive_endpoints_after_reset(list(saved.keys()), saved)
        except Exception as e:
            self.logger.warning("Link Disable 后重新 bind 驱动失败: %s", e)

    def set_link_diable(self, bdf: str = None) -> bool:
        return self.set_link_disable(bdf)

    def dsp_speed_change(self, target_gen: int, bdf: str = None) -> bool:
        return self.set_link_speed(target_gen, bdf=bdf)


    def dsp_txeq_redo(self, bdf: str = None, wait_clear: bool = False,
                      ignore_stop: bool = False) -> bool:
        """置 Secondary PCIe Link Control 3 PerformEq (bit0, RW1SC)。

        金标准只置位，均衡在随后升到 Gen3+ 的 Recovery.Equalization 中完成并自清。
        在 Gen1 上等待自清会超时（EQ 尚未发生）。
        """
        try:
            if bdf is None:
                bdf = self.bdf
            ecap_sec4 = self.read_config("ECAP_SECPCI+4", 4, bdf)
            self.write_config("ECAP_SECPCI+4", ecap_sec4 | 0x00000001, 4, bdf)
            self.logger.info("TxEq Redo 置位 PerformEq: bdf=%s ECAP_SECPCI+4=0x%08x", bdf, int(ecap_sec4) | 1)
            if not wait_clear:
                return True
            return self.dsp_txeq_wait_clear(
                bdf, timeout_s=5.0, fail_on_timeout=True, ignore_stop=ignore_stop
            )
        except TestAborted:
            raise
        except Exception as e:
            self.logger.error("DSP TxEq Redo 失败: %s", e)
            return False

    def dsp_txeq_wait_clear(self, bdf: str, timeout_s: float = 5.0,
                            fail_on_timeout: bool = False,
                            ignore_stop: bool = False) -> bool:
        deadline = time.time() + float(timeout_s)
        last = 1
        while time.time() < deadline:
            if not ignore_stop:
                self._check_stop()
            try:
                last = self.read_config("ECAP_SECPCI+4", 4, bdf)
                if (int(last) & 0x1) == 0:
                    self.logger.info("TxEq Redo 完成: bdf=%s ECAP_SECPCI+4=0x%08x", bdf, int(last))
                    return True
            except Exception:
                pass
            if ignore_stop:
                time.sleep(0.1)
            else:
                self._sleep_with_stop(0.1, step=0.1)
        msg = "TxEq Redo 超时: bdf=%s PerformEq 未自清 ECAP_SECPCI+4=0x%08x" % (bdf, int(last))
        if fail_on_timeout:
            self.logger.error("%s", msg)
            return False
        self.logger.warning("%s (升速后硬件可能仍在 EQ，不判失败)", msg)
        return True

    def list_endpoint_descendants(self, bdf: str = None) -> List[str]:
        """USP/DSP 桥下方的 Endpoint（Header Type 0），不含中间 PCI Bridge。"""
        if bdf is None:
            bdf = self.bdf
        out: List[str] = []
        stack = list(self.list_downstream_bdfs(bdf))
        seen = set()
        while stack:
            child = stack.pop()
            if child in seen:
                continue
            seen.add(child)
            try:
                hdr = int(self.read_config(0x0E, 1, child)) & 0x7F
            except Exception:
                continue
            if hdr == 0x01:
                stack.extend(self.list_downstream_bdfs(child))
            else:
                out.append(child)
        return sorted(out)

    def list_downstream_bdfs(self, bdf: str = None) -> List[str]:
        if bdf is None:
            bdf = self.bdf
        sec_bus = self.read_config(0x19, 1, bdf)
        if sec_bus in (0, 0xFF):
            return []
        domain = _bdf_domain_hex(bdf)
        bus_hex = "%02x" % int(sec_bus)
        out: List[str] = []
        try:
            for ent in os.scandir("/sys/bus/pci/devices"):
                name = ent.name
                if not _is_full_bdf_name(name):
                    continue
                s = name.lower()
                if s[0:4] != domain:
                    continue
                if s[5:7] != bus_hex:
                    continue
                out.append(s)
        except Exception:
            return []
        return sorted(out)

    def _check_downstream_devices(self, bdf: str = None) -> bool:
        try:
            return bool(self.list_downstream_bdfs(bdf))
        except Exception as e:
            self.logger.warning("检查下游设备失败(忽略): bdf=%s err=%s", bdf, e)
            return True

    def hot_reset(self, bdf: str = None) -> bool:
        try:
            if bdf is None:
                bdf = self.bdf
            sys_path = self._sysfs_path(bdf)
            reset_file = f"{sys_path}/reset"
            if os.path.exists(reset_file):
                with open(reset_file, 'w') as f:
                    f.write('1')
                self._sleep_with_stop(0.5)
                return os.path.exists(sys_path)
            self.logger.error("Hot Reset 失败: 无 sysfs reset 节点 bdf=%s", bdf)
            return False
        except Exception as e:
            self.logger.error("Hot Reset 失败: %s", e)
            return False

    def link_retrain(self, bdf: str = None) -> bool:
        try:
            if bdf is None:
                bdf = self.bdf
            lnk_ctl = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
            self._sleep_with_stop(0.1)
            lnk_sta = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
            start_speed = lnk_sta & 0x0F
            start_width = (lnk_sta >> 4) & 0x3F
            start_dll_active = bool(lnk_sta & 0x2000)
            require_dll = self.reports_dll_active(bdf)
            self.logger.info(
                "Link Retrain start: bdf=%s lnk_ctl=0x%04x lnk_sta=0x%04x speed=Gen%s width=x%s dll_active=%s",
                bdf,
                lnk_ctl,
                lnk_sta,
                start_speed,
                start_width,
                start_dll_active,
            )
            new_val = lnk_ctl | 0x20
            self.logger.info("Link Retrain: bdf=%s write lnk_ctl=0x%04x", bdf, new_val)
            self.write_config(self.PCI_LINK_CONTROL, new_val, 2, bdf)

            done = False
            last_lnk_sta = lnk_sta
            for _ in range(50):
                self._sleep_with_stop(0.1, step=0.1)
                last_lnk_sta = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
                if not (last_lnk_sta & 0x0800):
                    done = True
                    break

            lnk_ctl_after = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
            if not done:
                self.logger.error(
                    "Link Retrain timeout: bdf=%s lnk_ctl=0x%04x lnk_sta=0x%04x speed=Gen%s dll_active=%s",
                    bdf,
                    lnk_ctl_after,
                    last_lnk_sta,
                    (last_lnk_sta & 0x0F),
                    bool(last_lnk_sta & 0x2000),
                )
                return False

            end_speed = last_lnk_sta & 0x0F
            end_width = (last_lnk_sta >> 4) & 0x3F
            end_dll_active = bool(last_lnk_sta & 0x2000)
            if require_dll and not end_dll_active:
                self.logger.error(
                    "Link Retrain failed(dll_inactive): bdf=%s lnk_ctl=0x%04x lnk_sta=0x%04x",
                    bdf,
                    lnk_ctl_after,
                    last_lnk_sta,
                )
                return False
            if end_width == 0:
                self.logger.error(
                    "Link Retrain failed(width_x0): bdf=%s lnk_ctl=0x%04x lnk_sta=0x%04x",
                    bdf,
                    lnk_ctl_after,
                    last_lnk_sta,
                )
                return False

            stable = True
            final_lnk_sta = last_lnk_sta
            for _ in range(5):
                self._sleep_with_stop(0.2, step=0.2)
                cur = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
                final_lnk_sta = cur
                if cur & 0x0800:
                    stable = False
                    self.logger.error("Link Retrain unstable(training): bdf=%s lnk_sta=0x%04x", bdf, cur)
                    break
                if require_dll and not (cur & 0x2000):
                    stable = False
                    self.logger.error("Link Retrain unstable(dll_inactive): bdf=%s lnk_sta=0x%04x", bdf, cur)
                    break
                if ((cur >> 4) & 0x3F) == 0:
                    stable = False
                    self.logger.error("Link Retrain unstable(width_x0): bdf=%s lnk_sta=0x%04x", bdf, cur)
                    break

            if not stable:
                return False

            end_speed = final_lnk_sta & 0x0F
            end_width = (final_lnk_sta >> 4) & 0x3F
            end_dll_active = bool(final_lnk_sta & 0x2000)
            if end_speed < start_speed or end_width < start_width:
                self.logger.error(
                    "Link Retrain degraded: bdf=%s speed Gen%s->Gen%s width x%s->x%s final_lnk_sta=0x%04x",
                    bdf,
                    start_speed,
                    end_speed,
                    start_width,
                    end_width,
                    final_lnk_sta,
                )
                return False

            self.logger.info(
                "Link Retrain done: bdf=%s lnk_ctl=0x%04x lnk_sta=0x%04x speed=Gen%s width=x%s dll_active=%s",
                bdf,
                lnk_ctl_after,
                final_lnk_sta,
                end_speed,
                end_width,
                end_dll_active,
            )
            return True
        except Exception as e:
            self.logger.error("Link Retrain 失败: %s", e)
            return False

    def link_disable_enable(self, bdf: str = None) -> bool:
        return self.set_link_disable(bdf)

    def get_child_devices(self, bdf: str = None) -> list:
        if bdf is None:
            bdf = self.bdf
        try:
            parent = _normalize_pci_bdf(bdf)
            parent_real = Path(self._sysfs_path(parent)).resolve()
            children: List[str] = []
            for ent in os.scandir(str(parent_real)):
                name = ent.name
                if _is_full_bdf_name(name):
                    children.append(name.lower())
            return sorted(set(children))
        except Exception as e:
            self.logger.warning("获取子设备失败(忽略): bdf=%s err=%s", bdf, e)
            return []

    def _record_hist_speed_from_lnk_sta(self, lnk_sta: int, bdf: str) -> int:
        cur_speed, _w, _t, _d = self._parse_lnk_sta(lnk_sta)
        if cur_speed and cur_speed > 0:
            prev = self._hist_max_current_speed.get(bdf, 0)
            if cur_speed > prev:
                self._hist_max_current_speed[bdf] = int(cur_speed)
                try:
                    self._cached_max_supported_gen.pop(bdf, None)
                except Exception:
                    pass
        return int(cur_speed)

    def get_max_supported_gen(self, bdf: str = None, *, force_refresh: bool = False) -> Optional[int]:
        """链路两端 LnkCap 取 min，不用瞬时 CurrentSpeed 当能力上限。

        例：DSP LnkCap Gen5 + EP LnkCap Gen4 → 返回 4。
        SBR/切速后链路可能暂落在 Gen1，仍按 Cap 恢复最大 Gen。
        """
        if bdf is None:
            bdf = self.bdf
        bdf = _normalize_pci_bdf(bdf)
        if (not force_refresh) and bdf in self._cached_max_supported_gen:
            cached = self._cached_max_supported_gen.get(bdf)
            if cached is not None:
                return int(cached)

        values: List[int] = []
        try:
            local_max = self.read_config(self.PCI_LINK_CAP, 4, bdf) & 0x0F
            if local_max > 0:
                values.append(int(local_max))
        except Exception:
            if bdf == _normalize_pci_bdf(self.bdf):
                self_max = int(getattr(self.capabilities, "max_link_speed", 0) or 0)
                if self_max > 0:
                    values.append(self_max)

        partner = self.get_link_partner_bdf(bdf)
        if partner:
            try:
                ep_max = self.read_config(self.PCI_LINK_CAP, 4, partner) & 0x0F
                if ep_max > 0:
                    values.append(int(ep_max))
            except Exception:
                pass

        if not values:
            return None

        result = int(max(1, min(6, min(values))))
        self._cached_max_supported_gen[bdf] = result
        return result

    def invalidate_max_supported_gen_cache(self, bdf: str = None) -> None:
        if bdf is None:
            self._cached_max_supported_gen.clear()
        else:
            self._cached_max_supported_gen.pop(bdf, None)

    def _disable_aspm(self, bdf: str) -> None:
        """彻底关 PCIe ASPM + L1 Substates（防止 NVIDIA 5090 空闲 L1PM 把链路降回 Gen1 误报）。

        PCIe Base Spec Link Control Register (CAP_EXP+0x10) 2bytes:
          bit0=ASPM_L0s_Enable / bit1=ASPM_L1_Enable → 规范定义的 ASPM 开关
          bit7=ASPM_L1_SubEn（L1.1/L1.2 Substates Enable，PCIe r3.1 新增）→ NVIDIA 5090 默认
            打开 L1.2（配合 PCI-PM L1 PM Substates Capability 配置），空闲时链路会被 GPU 固件
            自主下拉至 Gen1 挂起，导致脚本采样窗口内 CurrentSpeed=1 触发 strict 判 FAIL（但
            Target 保持 GenX、DLL=1，并非链路真正不稳定，是 L1 Exit 瞬态被采样到）。
        关闭 mask = 0xFFF8（清 bit0/bit1/bit7 三位），并回读确认写入成功。
        """
        try:
            ASPM_AND_SUB_MASK: int = 0x0083  # bit7(L1SubEn) | bit1(L1) | bit0(L0s)
            lnk_ctl = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
            if (lnk_ctl & ASPM_AND_SUB_MASK) != 0:
                lnk_ctl_no_aspm = lnk_ctl & (~ASPM_AND_SUB_MASK & 0xFFFF)
                self.write_config(self.PCI_LINK_CONTROL, lnk_ctl_no_aspm, 2, bdf)
                # 回读确认，防止写被固件掩盖
                lnk_ctl_verify = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
                if (lnk_ctl_verify & ASPM_AND_SUB_MASK) != 0:
                    # 再写一次兜底（NVIDIA 端可能对写需要去抖动）
                    lnk_ctl_verify2 = lnk_ctl_verify & (~ASPM_AND_SUB_MASK & 0xFFFF)
                    self.write_config(self.PCI_LINK_CONTROL, lnk_ctl_verify2, 2, bdf)
                    lnk_ctl_verify = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
                self.logger.info(
                    "已禁用 ASPM(L0s/L1/L1.SubEn): bdf=%s lnk_ctl 0x%04x -> 0x%04x (final=0x%04x, mask 0x0083=0)",
                    bdf, lnk_ctl, lnk_ctl_no_aspm, lnk_ctl_verify,
                )
        except Exception as e:
            self.logger.warning("禁用 ASPM 失败(忽略): bdf=%s err=%s", bdf, e)

    def _disable_autonomous_control(self, bdf: str) -> None:
        """关 PCIe 规范定义的硬件自主速度/宽度位：

        PCIe Base Spec LnkCtl2 (CAP_EXP + 0x30 = 0xA0 起 2 bytes):
        bit10 = Hardware Autonomous Width Enable (HAWE)
        bit11 = Hardware Autonomous Speed Enable (HASE)
        这两位 置 0 = 禁止硬件自己改 Target/Width/CurrentSpeed；置 1 = 允许硬件根据电参数/温度/负载跳速

        之前错写的 0x0030 (bit4/5) 是 PCIe 1.0/2.0 的 Selectable De-emphasis / Extended Synch 定义，
        根本挡不住 HW Autonomous Speed 把我们刚写的 Target=4 覆盖回 Gen5（就是你现场 17:00.0 LnkCtl2
        显示 Target=32GT/s 的根因 —— 硬件 HASE=1 它自己把 Target 也升回 Gen5 了，不仅 CurrentSpeed 上去了
        Target 也被覆盖了，这样严格 ==target 当然 FAIL）。
        """
        try:
            lnk_ctl2 = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf)
            # HAWE/HASE 置 0：禁止硬件自主调速/调宽
            disable_mask: int = 0x0C00  # bit10 | bit11
            if (lnk_ctl2 & disable_mask) != 0:
                lnk_ctl2_new = lnk_ctl2 & (~disable_mask & 0xFFFF)
                self.write_config(self.PCI_LINK_CONTROL2, lnk_ctl2_new, 2, bdf)
                self.logger.info(
                    "已禁用硬件自主速度/宽度: bdf=%s lnk_ctl2 0x%04x -> 0x%04x (HASE/HAWE bit11/10 = 0)",
                    bdf, lnk_ctl2, lnk_ctl2_new
                )
        except Exception as e:
            self.logger.warning("禁用硬件自主速度/宽度失败(忽略): bdf=%s err=%s", bdf, e)

    def set_power_state(self, state: str, bdf: str = None) -> bool:
        valid = {"D0": 0, "D1": 1, "D2": 2, "D3hot": 3}
        if state not in valid:
            raise ValueError(f"set_power_state: invalid state {state}")
        try:
            if bdf is None:
                bdf = self.bdf
            val = valid[state]
            pmcsr_lo = self.read_config(self.PCI_PM_CONTROL_STATUS, 1, bdf)
            new_val = (pmcsr_lo & ~0x03) | (val & 0x03)
            self.logger.info(
                "set_power_state: bdf=%s state=%s PMCSR[7:0] 0x%02x -> 0x%02x (PowerState bit1:0=%d)",
                bdf, state, pmcsr_lo, new_val, val,
            )
            self.write_config(self.PCI_PM_CONTROL_STATUS, new_val, 1, bdf)
            try:
                rb = self.read_config(self.PCI_PM_CONTROL_STATUS, 1, bdf) & 0x03
            except Exception as e:
                self.logger.warning("set_power_state 回读失败: bdf=%s state=%s err=%s", bdf, state, e)
                return False
            if int(rb) != int(val):
                self.logger.error(
                    "set_power_state 回读不匹配: bdf=%s 期望 %s(%d) 实际 %d",
                    bdf, state, val, int(rb),
                )
                return False
            return True
        except Exception as e:
            self.logger.warning("set_power_state failed: bdf=%s state=%s err=%s",
                                bdf if bdf else self.bdf, state, e)
            return False

    def get_power_state(self, bdf: str = None) -> Optional[int]:
        try:
            if bdf is None:
                bdf = self.bdf
            pmcsr_lo = self.read_config(self.PCI_PM_CONTROL_STATUS, 1, bdf)
            return int(pmcsr_lo & 0x03)
        except Exception as e:
            self.logger.warning("get_power_state failed: bdf=%s err=%s",
                                bdf if bdf else self.bdf, e)
            return None

    def aspm_control(self, l0s: bool = False, l1: bool = False, bdf: str = None) -> bool:
        try:
            if bdf is None:
                bdf = self.bdf
            lnk_ctl = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
            aspm_val = 0
            if l0s:
                aspm_val |= 0x01
            if l1:
                aspm_val |= 0x02
            new_lnk_ctl = (lnk_ctl & ~0x0003) | aspm_val
            if new_lnk_ctl == lnk_ctl:
                return True
            self.logger.info(
                "aspm_control: bdf=%s L0s=%s L1=%s LinkCtl 0x%04x -> 0x%04x (ASPM bit1:0=0b%02d)",
                bdf, l0s, l1, lnk_ctl, new_lnk_ctl, aspm_val,
            )
            self.write_config(self.PCI_LINK_CONTROL, new_lnk_ctl, 2, bdf)
            rb = self.read_config(self.PCI_LINK_CONTROL, 2, bdf) & 0x0003
            if rb != aspm_val:
                self.logger.error(
                    "aspm_control 回读不匹配: bdf=%s 期望 ASPM=0b%02b 实际 0b%02b",
                    bdf, aspm_val, rb,
                )
                return False
            return True
        except Exception as e:
            self.logger.warning("aspm_control failed: bdf=%s L0s=%s L1=%s err=%s",
                                bdf if bdf else self.bdf, l0s, l1, e)
            return False

    def _aspm_supported(self, bdf: str = None) -> bool:
        """LnkCap ASPM Support bit1 = L1 Capable（PCIe LnkCap[11:10]）。"""
        try:
            if bdf is None:
                bdf = self.bdf
            lnk_cap = self.read_config(self.PCI_LINK_CAP, 4, bdf)
            aspm_sup = (lnk_cap >> 10) & 0x03
            return bool(aspm_sup & 0x02)
        except Exception:
            return False

    def _pm_cap_present(self, bdf: str = None) -> bool:
        """PCI Power Management Capability 可读即认为具备 D0/D3hot 编程能力。"""
        try:
            if bdf is None:
                bdf = self.bdf
            self.read_config(self.PCI_PM_CONTROL_STATUS, 1, bdf)
            return True
        except Exception:
            return False

    def _current_link_speed(self, bdf: str) -> int:
        try:
            lnk_sta = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
            spd, _, _, _ = self._parse_lnk_sta(lnk_sta)
            return int(spd)
        except Exception:
            return 0

    def _eq_prep_gen1_to_gen3(self, bdf: str, ignore_stop: bool = False) -> bool:
        """金标准升 Gen4+ 前的均衡：Gen1 → PerformEq(不等自清) → Gen3 → 等自清。

        直接从 Gen1 写 Target=Gen5+Retrain 时，很多 GPU/Switch 会卡在 Gen1（EQ 未完成），
        导致采样全是 Current=Gen1/Target=Gen5。
        """
        cur = self._current_link_speed(bdf)
        self.logger.info(
            "EQ 阶梯准备: bdf=%s 当前 Gen%s → Gen1 → PerformEq → Gen3（再升 Gen4+）",
            bdf, cur if cur else "?",
        )
        if cur != 1:
            if not self.set_link_speed(1, bdf=bdf, ignore_stop=ignore_stop, _eq_prepared=True):
                self.logger.error("EQ 阶梯: 降到 Gen1 失败 bdf=%s", bdf)
                return False
        if not self.dsp_txeq_redo(bdf, wait_clear=False, ignore_stop=ignore_stop):
            self.logger.error("EQ 阶梯: 置 PerformEq 失败 bdf=%s", bdf)
            return False
        if not self.set_link_speed(3, bdf=bdf, ignore_stop=ignore_stop, _eq_prepared=True):
            self.logger.error("EQ 阶梯: 升到 Gen3 失败 bdf=%s", bdf)
            return False
        self.dsp_txeq_wait_clear(
            bdf, timeout_s=5.0, fail_on_timeout=False, ignore_stop=ignore_stop
        )
        return True

    def _wait_leave_gen1(self, bdf: str, target_gen: int, timeout_s: float,
                         ignore_stop: bool = False) -> None:
        """Retrain 后若仍停在 Gen1，多等一会让 Recovery.Speed 爬升（LTSSM 常见 Gen5→Gen1→Gen5）。

        Gen2 也会走这条：Type5 从 Gen1 再往上时，若一写完 Target 就采样，窗里全是 Gen1。
        """
        if target_gen <= 1:
            return
        # Gen2 目标：Current>=Gen2 即算离开 Gen1；Gen3+：Current>=Gen3 即可继续等目标
        leave_at = min(int(target_gen), 3)
        deadline = time.time() + float(timeout_s)
        while time.time() < deadline:
            cur = self._current_link_speed(bdf)
            if cur >= leave_at or cur == target_gen:
                self.logger.info(
                    "Retrain 后已离开 Gen1: bdf=%s Current=Gen%s (目标 Gen%s)",
                    bdf, cur, target_gen,
                )
                return
            if ignore_stop:
                time.sleep(0.1)
            else:
                self._sleep_with_stop(0.1, step=0.1)
        self.logger.warning(
            "Retrain 后仍停在低速: bdf=%s Current=Gen%s Target=Gen%s (继续等待目标)",
            bdf, self._current_link_speed(bdf), target_gen,
        )

    def _wait_reach_target_speed(self, bdf: str, target_gen: int, timeout_s: float,
                                 ignore_stop: bool = False) -> None:
        """采样前等到 Current==Target；期间若 DSP Target 被固件改写则重写。

        Gen5→Gen1 也必须等：否则 Target 常被改回高 Gen，采样窗里变成 CurrentGen5/TgtGen5。
        爬升中若速率回落（如 Gen4→Gen3），立即停止等待，避免空等把现场拖坏；
        超时也进入采样（真卡死由采样 FAIL）。
        """
        deadline = time.time() + float(timeout_s)
        peak = max(0, int(self._current_link_speed(bdf) or 0))
        while time.time() < deadline:
            lnk_ctl2 = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf)
            tgt = lnk_ctl2 & 0x0F
            if tgt != target_gen:
                self.logger.warning(
                    "等待目标时 DSP Target 被改写: Gen%s -> 期望 Gen%s，重写",
                    tgt, target_gen,
                )
                rb, _ = self._verify_and_rewrite_target_speed(
                    target_gen, bdf, None, attempts=2, ignore_stop=ignore_stop,
                )
                if rb != target_gen:
                    self.logger.error(
                        "等待目标时 Target 重写未确认: bdf=%s 期望 Gen%s 回读 Gen%s",
                        bdf, target_gen, rb,
                    )
                    return
            cur = self._current_link_speed(bdf)
            if cur == target_gen:
                self.logger.info(
                    "Retrain 后已达目标速率: bdf=%s Current=Gen%s",
                    bdf, cur,
                )
                return
            if target_gen > 1:
                if cur > peak:
                    peak = cur
                elif peak > 0 and cur > 0 and cur < peak:
                    # 已向目标爬升过又回落：不再空等，保留当前速率现场交给采样判 FAIL
                    self.logger.warning(
                        "等待目标时速率回落: bdf=%s peak=Gen%s -> Current=Gen%s Target=Gen%s，"
                        "停止等待以保留现场",
                        bdf, peak, cur, target_gen,
                    )
                    return
            if ignore_stop:
                time.sleep(0.1)
            else:
                self._sleep_with_stop(0.1, step=0.1)
        self.logger.warning(
            "Retrain 后未在 %.1fs 内达到目标: bdf=%s Current=Gen%s Target=Gen%s (进入采样判定)",
            timeout_s, bdf, self._current_link_speed(bdf), target_gen,
        )

    def _write_and_confirm_target_speed(
        self,
        target_gen: int,
        bdf: str,
        *,
        attempts: int = 3,
        ignore_stop: bool = False,
    ) -> Tuple[bool, int]:
        """写 DSP LnkCtl2.Target，并以连续两次回读一致作为写入成功。

        金标准只改 DSP Target；不写 EP。确认失败则不得 Retrain。
        掩码 0xF3F0：清 Target[3:0] 与 HASE/HAWE[11:10]。
        """
        last_rb = 0
        for attempt in range(max(1, int(attempts))):
            before = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf)
            before_tgt = before & 0x0F
            # 写前强制 HASE/HAWE=0，避免硬件随即改写刚写入的 Target
            cleared = before & ~0x0C00
            new_val = (cleared & 0xF3F0) | (int(target_gen) & 0x0F)
            self.logger.info(
                "写 Target: bdf=%s Gen%s -> Gen%s lnk_ctl2 0x%04x -> 0x%04x "
                "(HASE=%d HAWE=%d, 尝试%d/%d)",
                bdf, before_tgt, target_gen, before, new_val,
                int(bool(before & 0x0800)), int(bool(before & 0x0400)),
                attempt + 1, attempts,
            )
            self.write_config(self.PCI_LINK_CONTROL2, new_val, 2, bdf)
            if ignore_stop:
                time.sleep(0.02)
            else:
                self._sleep_with_stop(0.02, step=0.02)

            # 连续两次回读都等于目标，才算写入成功（防单次毛刺/异步改写）
            rb_vals = []
            ok = True
            for _ in range(2):
                rb = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf)
                rb_tgt = rb & 0x0F
                rb_vals.append((rb_tgt, rb))
                last_rb = rb_tgt
                if rb_tgt != target_gen:
                    ok = False
                    break
                if ignore_stop:
                    time.sleep(0.01)
                else:
                    self._sleep_with_stop(0.01, step=0.01)
            if ok:
                self.logger.info(
                    "Target 写入成功确认: bdf=%s LnkCtl2.Target=Gen%s "
                    "lnk_ctl2=0x%04x/0x%04x (连续2次回读)",
                    bdf, target_gen, rb_vals[0][1], rb_vals[-1][1],
                )
                return True, target_gen
            self.logger.warning(
                "Target 写入回读失败: bdf=%s 期望 Gen%s 实际 %s lnk_ctl2=%s",
                bdf, target_gen,
                "/".join("Gen%s" % t for t, _ in rb_vals),
                "/".join("0x%04x" % r for _, r in rb_vals),
            )
        self.logger.error(
            "Target 写入未确认成功: bdf=%s 期望 Gen%s 最后回读 Gen%s",
            bdf, target_gen, last_rb,
        )
        return False, last_rb

    def _verify_and_rewrite_target_speed(self, target_gen: int, bdf: str,
                                          child_bdf: Optional[str],
                                          attempts: int = 3,
                                          ignore_stop: bool = False) -> Tuple[int, Optional[int]]:
        """回读 DSP LnkCtl2.Target；不匹配则重写并以连续回读确认。

        PCIe 上 Target Link Speed 由软件写入，但实现上仍可能被改写：
          - HASE=1 时端口可自主改 Target（规范允许）
          - 部分 Switch 固件在 Recovery/协商后会把 Target 写回 Max
        因此「写过一次」不等于全程保持；需要回读确认，必要时重写。
        金标准不要求 EP Target==目标，EP 仅观察回读。
        返回的 DSP 回读值 != target_gen 表示确认失败，调用方不得继续 Retrain/判成功。
        """
        dsp_target_readback = 0
        ep_target_readback: Optional[int] = None
        for attempt in range(attempts):
            lnk_ctl2 = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf)
            dsp_target_readback = lnk_ctl2 & 0x0F
            if dsp_target_readback != target_gen:
                self.logger.warning(
                    "DSP Target Speed 回读不匹配: Gen%s != Gen%s，重写确认 (尝试%d) "
                    "lnk_ctl2=0x%04x HASE=%d HAWE=%d",
                    dsp_target_readback, target_gen, attempt + 1,
                    lnk_ctl2, int(bool(lnk_ctl2 & 0x0800)), int(bool(lnk_ctl2 & 0x0400)),
                )
                ok, dsp_target_readback = self._write_and_confirm_target_speed(
                    target_gen, bdf, attempts=1, ignore_stop=ignore_stop,
                )
                if not ok:
                    continue
            else:
                # 已是目标：再连续读两次，确认没有毛刺/瞬时改写
                sticky = True
                for _ in range(2):
                    rb = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf) & 0x0F
                    if rb != target_gen:
                        sticky = False
                        dsp_target_readback = rb
                        break
                    if ignore_stop:
                        time.sleep(0.01)
                    else:
                        self._sleep_with_stop(0.01, step=0.01)
                if not sticky:
                    self.logger.warning(
                        "DSP Target 回读不稳定: 期望 Gen%s 实际 Gen%s，重写确认 (尝试%d)",
                        target_gen, dsp_target_readback, attempt + 1,
                    )
                    ok, dsp_target_readback = self._write_and_confirm_target_speed(
                        target_gen, bdf, attempts=1, ignore_stop=ignore_stop,
                    )
                    if not ok:
                        continue
            if child_bdf is not None:
                try:
                    child_lnk_ctl2 = self.read_config(self.PCI_LINK_CONTROL2, 2, child_bdf)
                    ep_target_readback = child_lnk_ctl2 & 0x0F
                    if ep_target_readback != target_gen:
                        self.logger.info(
                            "EP Target 观察: Gen%s (DSP 目标 Gen%s，不强制写 EP)",
                            ep_target_readback, target_gen,
                        )
                except Exception:
                    pass
            if dsp_target_readback == target_gen:
                break
        return dsp_target_readback, ep_target_readback

    def set_link_speed(self, target_gen: int, bdf: str = None, ignore_stop: bool = False,
                       allow_eq_ladder: bool = False,
                       best_effort: bool = False,
                       _eq_prepared: bool = False, _gen1_retry: bool = False) -> bool:
        """切速：写 Target Speed + Retrain，采样 Current==Target（对齐金标准 speed_change）。

        不在此处置 PerformEq。Type4 经 dsp_txeq_redo 显式均衡；Type5/6 与 restore
        均为纯切速（allow_eq_ladder 默认 False，恢复路径不得开 EQ）。
        allow_eq_ladder=True 为遗留可选：当前 <Gen3 升 Gen4+ 时先 Gen1→PerformEq→Gen3。
        best_effort=True：仅 restore——Target 确认 + Retrain 后即成功，不采样 Current
        （L20 解锁后易掉 Gen1，避免误报）。
        """
        try:
            if bdf is None:
                bdf = self.bdf

            cap_max = self.get_max_supported_gen(bdf)
            if cap_max is None:
                cap_max = int(self.capabilities.max_link_speed or target_gen)
            else:
                cap_max = int(cap_max)
            if target_gen > cap_max:
                self.logger.info(
                    "目标 Gen%s 超过链路共同能力 (min(本端,对端 LnkCap)=Gen%s)，调整为 Gen%s",
                    target_gen, cap_max, cap_max,
                )
                target_gen = cap_max

            child_bdf: Optional[str] = self.get_link_partner_bdf(bdf)
            child_target_speed_readback: Optional[int] = None
            if child_bdf:
                self.logger.debug("EP设备存在，检查EP Capability")
                try:
                    lnk_cap = self.read_config(self.PCI_LINK_CAP, 4, child_bdf)
                    max_speed = lnk_cap & 0x0F
                    if max_speed < target_gen and max_speed > 0:
                        self.logger.info("目标 Gen%s 超过EP能力 Gen%s，调整为 Gen%s",
                                         target_gen, max_speed, max_speed)
                        target_gen = int(max_speed)
                except Exception as e:
                    self.logger.warning("读取EP Link Capability失败(忽略): child=%s err=%s", child_bdf, e)

            require_dll = self.reports_dll_active(bdf)
            allow_gen1_powersave = self._is_powersave_gpu(child_bdf)

            # 快速路径：当前链路已经严格匹配目标（Target回读==target 且 CurrentSpeed==target 且 trn=0
            # 且（DLLLARC 时 dll=1）width>0），再连续命中两次就直接 PASS
            try:
                fast_hit = 0
                for _ in range(2):
                    lnk_sta_now = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
                    self._record_hist_speed_from_lnk_sta(lnk_sta_now, bdf)
                    csp, cwd, ctr, cdll = self._parse_lnk_sta(lnk_sta_now)
                    lnk_ctl2_now = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf)
                    dsp_tgt_now = lnk_ctl2_now & 0x0F
                    if (self.link_up_ok(csp, cwd, ctr, cdll, require_dll)
                            and csp == target_gen and dsp_tgt_now == target_gen):
                        fast_hit += 1
                    else:
                        fast_hit = 0
                        break
                    if ignore_stop:
                        time.sleep(0.02)
                    else:
                        self._sleep_with_stop(0.02, step=0.02)
                if fast_hit >= 2:
                    ep_tgt_now: Optional[int] = None
                    if child_bdf is not None:
                        try:
                            ep_tgt_now = self.read_config(self.PCI_LINK_CONTROL2, 2, child_bdf) & 0x0F
                        except Exception:
                            ep_tgt_now = None
                    self.logger.info(
                        "目标 Gen%s 当前已严格匹配(Gen%s/x%s trn=0 dll=1, Target==Gen%s)，快速通过:",
                        target_gen, target_gen, cwd, dsp_tgt_now,
                    )
                    self.logger.info("  DSP LnkCtl2.Target=Gen%s, EP LnkCtl2.Target=%s",
                                     dsp_tgt_now,
                                     f"Gen{ep_tgt_now}" if ep_tgt_now is not None else "N/A")
                    return True
            except Exception:
                pass

            # 可选 EQ 阶梯（默认关）：Gen4+ 且当前 < Gen3 时 Gen1→PerformEq→Gen3。
            # restore / Type5/6 不得打开 allow_eq_ladder。
            if allow_eq_ladder and target_gen >= 4 and not _eq_prepared:
                cur_before = self._current_link_speed(bdf)
                if cur_before > 0 and cur_before < 3:
                    if not self._eq_prep_gen1_to_gen3(bdf, ignore_stop=ignore_stop):
                        return False
                    if target_gen == 3:
                        return True

            self._disable_aspm(bdf)
            if child_bdf is not None:
                self._disable_aspm(child_bdf)

            # 金标准 METHOD.speed_change 只改 DSP Target + Retrain，不写 EP。
            # 两端一起写 Target/关 HASE 时 NVIDIA 常停在 Gen1 空转 Recovery，Current 不上来。
            self._disable_autonomous_control(bdf)
            # L20：不写 EP Target；关 EP HASE/ASPM。runtime power/control 已去掉（整场锁频）。
            # 锁频由 suite 统一管理，此处不调用 ensure。
            self._prepare_ep_against_powersave(child_bdf)

            # 写 Target 并连续 2 次回读确认成功，失败则不 Retrain
            write_ok, target_speed_readback = self._write_and_confirm_target_speed(
                target_gen, bdf, attempts=3, ignore_stop=ignore_stop,
            )
            if not write_ok or target_speed_readback != target_gen:
                self.logger.error(
                    "Target 写入未确认成功，跳过 Retrain: 期望 Gen%s, 回读 Gen%s (bdf=%s)",
                    target_gen, target_speed_readback, bdf,
                )
                return False
            if child_bdf is not None:
                try:
                    child_target_speed_readback = (
                        self.read_config(self.PCI_LINK_CONTROL2, 2, child_bdf) & 0x0F
                    )
                except Exception:
                    child_target_speed_readback = None
            self.logger.info(
                "Target 写入确认: bdf=%s LnkCtl2.Target=Gen%s，开始 Retrain",
                bdf, target_speed_readback,
            )

            # 注意：此处不做 PerformEq。金标准 speed_change = Target+Retrain；
            # PerformEq 只由 Type4 / allow_eq_ladder 的 _eq_prep_gen1_to_gen3 显式调用。

            lnk_ctl = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
            retrain_val = lnk_ctl | 0x20
            self.write_config(self.PCI_LINK_CONTROL, retrain_val, 2, bdf)

            retrain_timeout = 8.0 if target_gen >= 5 else (5.0 if target_gen >= 4 else 3.0)
            elapsed = 0.0
            poll_interval = 0.01
            while elapsed < retrain_timeout:
                if ignore_stop:
                    time.sleep(poll_interval)
                else:
                    self._sleep_with_stop(poll_interval, step=poll_interval)
                elapsed += poll_interval
                lnk_status = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
                self._record_hist_speed_from_lnk_sta(lnk_status, bdf)
                if not (lnk_status & 0x0800):
                    break
            else:
                if best_effort:
                    self.logger.warning(
                        "best-effort 恢复: Retrain 轮询超时(忽略): bdf=%s target=Gen%s",
                        bdf, target_gen,
                    )
                    return True
                self.logger.error("链路重训练超时 (>%.1fs) target=Gen%s", retrain_timeout, target_gen)
                return False

            if best_effort:
                # restore：只要求 Target 写进并打过 Retrain；不采样/不判 Current
                cur = self._current_link_speed(bdf)
                self.logger.info(
                    "best-effort 恢复切速完成(不检查 Current): bdf=%s Target=Gen%s "
                    "Current=Gen%s EP_Target=%s",
                    bdf, target_speed_readback, cur if cur else "?",
                    f"Gen{child_target_speed_readback}"
                    if child_target_speed_readback is not None else "N/A",
                )
                return True

            # LTSSM 常见：升速先掉 Gen1 再爬 Gen3/4/5；先离开 Gen1，再等到 Current==Target 再采样
            self._wait_leave_gen1(
                bdf, target_gen,
                timeout_s=4.0 if target_gen >= 5 else 3.0,
                ignore_stop=ignore_stop,
            )
            self._wait_reach_target_speed(
                bdf, target_gen,
                timeout_s=(
                    5.0 if target_gen >= 5
                    else (4.0 if target_gen >= 4
                          else (3.0 if target_gen == 1 else 2.0))
                ),
                ignore_stop=ignore_stop,
            )

            if target_gen >= 5:
                observe_interval = 0.10
                observe_samples = 30
            elif target_gen >= 4:
                observe_interval = 0.10
                observe_samples = 16
            elif target_gen == 1:
                # Gen5→Gen1：固件爱把 Target 改回高 Gen，多采几拍并靠下面重写稳住
                observe_interval = 0.10
                observe_samples = 16
            else:
                observe_interval = 0.08
                observe_samples = 10

            # Retrain 后固件可能改写 Target（含 Gen1），再断言一次（仍不置 PerformEq）
            if ignore_stop:
                time.sleep(0.1)
            else:
                self._sleep_with_stop(0.1, step=0.05)
            target_speed_readback, child_target_speed_readback = (
                self._verify_and_rewrite_target_speed(
                    target_gen, bdf, None, attempts=3, ignore_stop=ignore_stop,
                )
            )
            if target_speed_readback != target_gen:
                self.logger.error(
                    "Retrain 后 Target 未确认成功，终止切速: 期望 Gen%s, 回读 Gen%s (bdf=%s)",
                    target_gen, target_speed_readback, bdf,
                )
                return False
            if child_bdf is not None:
                try:
                    child_target_speed_readback = (
                        self.read_config(self.PCI_LINK_CONTROL2, 2, child_bdf) & 0x0F
                    )
                except Exception:
                    pass

            if ignore_stop:
                time.sleep(0.3 if target_gen >= 5 else 0.15)
            else:
                self._sleep_with_stop(0.3 if target_gen >= 5 else 0.15, step=0.05)

            # 采样前要求 DSP Target 稳住（金标准不写 EP Target）
            tgt_sustained = 0
            for _ in range(10):
                _dsp_t = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf) & 0x0F
                if _dsp_t == target_gen:
                    tgt_sustained += 1
                else:
                    self.logger.warning(
                        "采样前 DSP Target 漂移: Gen%s != Gen%s，重写",
                        _dsp_t, target_gen,
                    )
                    target_speed_readback, _ = (
                        self._verify_and_rewrite_target_speed(
                            target_gen, bdf, None, attempts=3, ignore_stop=ignore_stop,
                        )
                    )
                    if target_speed_readback != target_gen:
                        self.logger.error(
                            "采样前 Target 重写未确认: 期望 Gen%s, 回读 Gen%s (bdf=%s)",
                            target_gen, target_speed_readback, bdf,
                        )
                        return False
                    tgt_sustained = 0
                if tgt_sustained >= 2:
                    break
                if ignore_stop:
                    time.sleep(0.05)
                else:
                    self._sleep_with_stop(0.05, step=0.05)

            sample_records: List[Tuple[int, int, bool, bool, int, int]] = []
            first_target_idx: Optional[int] = None
            target_hit_count = 0
            target_stable_required = 3
            sample_retrain_used = False

            for idx in range(observe_samples):
                if idx > 0:
                    if ignore_stop:
                        time.sleep(observe_interval)
                    else:
                        self._sleep_with_stop(observe_interval, step=observe_interval)
                    lnk_status = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
                else:
                    lnk_status = self.read_config(self.PCI_LINK_STATUS, 2, bdf)

                current_speed, current_width, training, dll_active = self._parse_lnk_sta(lnk_status)
                self._record_hist_speed_from_lnk_sta(lnk_status, bdf)
                lnkctl2_now = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf)
                tgt_now = lnkctl2_now & 0x0F

                # Target 被固件改高（常见 Gen5→Gen1）：重写确认后才允许补 Retrain
                if tgt_now != target_gen:
                    self.logger.warning(
                        "采样中 DSP Target 被改写(非脚本写入): 回读 Gen%s != 期望 Gen%s "
                        "(Current=Gen%s, HASE/固件/Switch 可能改写 LnkCtl2)，重写",
                        tgt_now, target_gen, current_speed,
                    )
                    target_speed_readback, _ = (
                        self._verify_and_rewrite_target_speed(
                            target_gen, bdf, None, attempts=2, ignore_stop=ignore_stop,
                        )
                    )
                    if target_speed_readback != target_gen:
                        self.logger.error(
                            "采样中 Target 重写未确认，跳过补 Retrain: 期望 Gen%s 回读 Gen%s (bdf=%s)",
                            target_gen, target_speed_readback, bdf,
                        )
                    elif (not sample_retrain_used and current_speed != target_gen):
                        lnk_ctl = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
                        self.write_config(self.PCI_LINK_CONTROL, lnk_ctl | 0x20, 2, bdf)
                        sample_retrain_used = True
                        self.logger.info(
                            "采样中因 Target 漂移补 Retrain: bdf=%s target=Gen%s",
                            bdf, target_gen,
                        )
                    tgt_now = self.read_config(self.PCI_LINK_CONTROL2, 2, bdf) & 0x0F
                    lnk_status = self.read_config(self.PCI_LINK_STATUS, 2, bdf)
                    current_speed, current_width, training, dll_active = self._parse_lnk_sta(lnk_status)

                sample_records.append((current_speed, current_width, training, dll_active, lnk_status, tgt_now))

                if (self.link_up_ok(current_speed, current_width, training, dll_active, require_dll)
                        and tgt_now == target_gen):
                    if current_speed == target_gen:
                        target_hit_count += 1
                        if first_target_idx is None:
                            first_target_idx = idx
                    elif (target_hit_count >= 1
                          and current_speed == 1
                          and allow_gen1_powersave):
                        pass
                    else:
                        target_hit_count = 0
                        first_target_idx = None
                else:
                    target_hit_count = 0
                    first_target_idx = None

                if target_hit_count >= target_stable_required:
                    break

            sample_summary = self._format_speed_samples(sample_records, include_target=True)

            if first_target_idx is None:
                last_speed, last_width, last_training, last_dll_active, last_raw, last_tgt = sample_records[-1]
                self.logger.error(
                    "速率切换失败: 目标 Gen%s, DSP LnkCtl2回读 Gen%s, EP LnkCtl2回读 %s, 采样窗口内未达到目标(需连续%d次严格==Target/CurrentSpeed); 最终 Current=Gen%s Target=Gen%s width=x%s trn=%d dll=%d lnk_sta=0x%04x, samples=[%s]",
                    target_gen,
                    target_speed_readback,
                    f"Gen{child_target_speed_readback}" if child_target_speed_readback is not None else "N/A",
                    target_stable_required,
                    last_speed,
                    last_tgt,
                    last_width,
                    int(last_training),
                    int(last_dll_active),
                    last_raw,
                    sample_summary,
                )
                # 可选：allow_eq_ladder 时卡 Gen1 再 EQ 阶梯重试（restore 已关闭）
                if (allow_eq_ladder and target_gen >= 4 and not _gen1_retry
                        and last_speed == 1 and last_tgt == target_gen):
                    self.logger.warning(
                        "切速卡在 Gen1(Target=Gen%s)，强制 EQ 阶梯后重试一次: bdf=%s",
                        target_gen, bdf,
                    )
                    if self._eq_prep_gen1_to_gen3(bdf, ignore_stop=ignore_stop):
                        return self.set_link_speed(
                            target_gen, bdf=bdf, ignore_stop=ignore_stop,
                            allow_eq_ladder=True, _eq_prepared=True, _gen1_retry=True,
                        )
                fail_why = "采样未达目标"
                if last_tgt != target_gen:
                    fail_why = "采样未达目标/Target被改写"
                elif last_speed != target_gen and last_speed == 1:
                    fail_why = "采样未达目标/Current被拉低"
                elif last_speed != target_gen and last_speed > target_gen:
                    fail_why = "采样未达目标/Current未降下来"
                # 寄存器未达目标：仅 LTSSM 看到目标 Gen/Recovery.Speed 才兜底；
                # LTSSM 也看不到 → 硬 FAIL（不再做 powersave 软通过）
                if self._ltssm_speed_fallback(
                    bdf, target_gen, child_bdf,
                    why=fail_why,
                    current_speed=last_speed,
                ):
                    return True
                return False

            unstable_record = None
            if first_target_idx is not None:
                for idx in range(first_target_idx, len(sample_records)):
                    speed, width, training, dll_active, raw, tgt = sample_records[idx]
                    hit_count_already = sum(
                        1 for j in range(idx, min(idx + target_stable_required, len(sample_records)))
                        if (
                            self.link_up_ok(
                                sample_records[j][0], sample_records[j][1],
                                sample_records[j][2], sample_records[j][3], require_dll,
                            )
                            and sample_records[j][5] == target_gen
                            and (
                                sample_records[j][0] == target_gen
                                or (sample_records[j][0] == 1 and allow_gen1_powersave)
                            )
                        )
                    )
                    if (not self.link_up_ok(speed, width, training, dll_active, require_dll)
                            or tgt != target_gen
                            or not (speed == target_gen or (speed == 1 and allow_gen1_powersave))):
                        unstable_record = (idx, speed, width, training, dll_active, raw, tgt)
                        break

            if unstable_record is not None:
                idx, speed, width, training, dll_active, raw, tgt = unstable_record
                self.logger.error(
                    "速率切换失败: 目标 Gen%s, DSP LnkCtl2回读 Gen%s, EP LnkCtl2回读 %s, 在达到目标后又回落/抖动(严格==Target/CurrentSpeed); sample=%d CurrentSpeed=Gen%s Target=Gen%s width=x%s trn=%d dll=%d lnk_sta=0x%04x, samples=[%s]",
                    target_gen,
                    target_speed_readback,
                    f"Gen{child_target_speed_readback}" if child_target_speed_readback is not None else "N/A",
                    idx,
                    speed,
                    tgt,
                    width,
                    int(training),
                    int(dll_active),
                    raw,
                    sample_summary,
                )
                # 回落同样：LTSSM 看不到目标 → 硬 FAIL
                if self._ltssm_speed_fallback(
                    bdf, target_gen, child_bdf,
                    why="达目标后Current回落(EP节能常见)",
                    current_speed=speed,
                ):
                    return True
                return False

            final_dsp_tgt, _ = self._verify_and_rewrite_target_speed(
                target_gen, bdf, None, attempts=2, ignore_stop=ignore_stop,
            )
            if final_dsp_tgt != target_gen:
                self.logger.error(
                    "最终校验失败: DSP Target Speed 不匹配: 期望 Gen%s, 回读 Gen%s，视为切速失败",
                    target_gen, final_dsp_tgt
                )
                return False

            self.logger.info(
                "速率切换成功: 目标 Gen%s, DSP LnkCtl2回读 Gen%s, EP LnkCtl2回读 %s, samples=[%s]",
                target_gen,
                target_speed_readback,
                f"Gen{child_target_speed_readback}" if child_target_speed_readback is not None else "N/A",
                sample_summary,
            )
            return True

        except TestAborted:
            raise
        except Exception as e:
            self.logger.error("设置速度失败: %s", e)
            return False

    def set_link_speed_depreched_0502(self, target_gen: int, bdf: str = None) -> bool:
        """旧接口：同样走写 Target + 回读确认，再 Retrain。"""
        try:
            if bdf is None:
                bdf = self.bdf
            ok, rb = self._write_and_confirm_target_speed(target_gen, bdf, attempts=3)
            if not ok or rb != target_gen:
                self.logger.error(
                    "Target 写入未确认，跳过 Retrain: 期望 Gen%s 回读 Gen%s (bdf=%s)",
                    target_gen, rb, bdf,
                )
                return False
            lnk_ctl = self.read_config(self.PCI_LINK_CONTROL, 2, bdf)
            self.write_config(self.PCI_LINK_CONTROL, lnk_ctl | 0x20, 2, bdf)
            time.sleep(0.3)
            return True
        except Exception as e:
            self.logger.error("设置速度失败: %s", e)
            return False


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
