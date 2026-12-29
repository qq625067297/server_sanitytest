from .pcie_types import (PortType, TestMode, TestAborted, TestConfig, TestResult, TEST_SKIP,
                         get_logger, get_device_logger, _sanitize_bdf_for_name, _bdf_log_token,
                         _strip_prefix, _strip_0x, _normalize_pci_bdf, _run,
                         Optional, Dict, List, Tuple, Union)
from .pcie_device import PCIeDevice
from .iperf_manager import IperfManager
import os, sys, time, threading, json, logging
from pathlib import Path
from datetime import datetime
from typing import Optional as _Opt, Dict as _Dict, List as _List, Tuple as _Tuple


class LTLoopTest:
    """PCIe Link Training Loop Test 主类 - DSP 增强版"""

    MODE_NAMES = {
        TestMode.HOT_RESET_SBR: "Type0 SBR (Secondary Bus Reset)",
        TestMode.LINK_RETRAIN: "Type1 Basic Link Retrains",
        TestMode.LINK_DISABLE_ENABLE: "Type2 Link Enable/Disables",
        TestMode.D3HOT_PM_L1: "Type3 D3hot (PM L1)",
        TestMode.TXEQ_REDO: "Type4 TxEq Retrains (Gen3/4/5)",
        TestMode.SPEED_CHANGE_ALL: "Type5 Speed Change (Gen1-Gen5)",
        TestMode.SPEED_CHANGE_MINMAX: "Type6 Speed Change (Gen1↔Max Only)",
        TestMode.ASPM_L1_CHECK: "Type7 ASPM L1 Check",
    }

    def __init__(
        self,
        config: TestConfig,
        stop_event: Optional[threading.Event] = None,
        iperf_manager: Optional[IperfManager] = None,
        mode2_lock: Optional[threading.Lock] = None,
        tree_modes_serial: bool = False,
    ):
        self.config = config
        self.device = None
        self.log_file = None
        self.device_log_dir: Optional[Path] = None
        self.logger = get_device_logger(config.device) if config.device else get_logger()
        self.results: List[TestResult] = []
        self.stop_event = stop_event
        self.iperf_manager = iperf_manager
        self.mode2_lock = mode2_lock
        # 各模式并行度只由 -j 决定。tree_modes_serial 保留参数，不再加 Type0 串行锁。
        self.tree_modes_serial = bool(tree_modes_serial)

        if config.device:
            self.device = PCIeDevice(config.device, stop_event=self.stop_event)
            hw_type = self.device.capabilities.port_type
            if config.auto_detect or hw_type in (PortType.DSP, PortType.USP):
                config.port_type = hw_type

        self._setup_logging()
        if self.device:
            self.log(
                "端口类型: 配置=%s 硬件=%s (Switch 测试以 PCIe Exp Flags 为准)"
                % (self.config.port_type.name, self.device.capabilities.port_type.name)
            )

    def _check_stop(self):
        if self.stop_event is not None and self.stop_event.is_set():
            raise TestAborted("Stop requested")

    def _sleep_with_stop(self, seconds: float, step: float = 0.2):
        end = time.time() + float(seconds)
        while time.time() < end:
            self._check_stop()
            time.sleep(min(step, max(0.0, end - time.time())))

    def _setup_logging(self):
        session = Path(self.config.log_dir)
        session.mkdir(parents=True, exist_ok=True)

        bdf = self.device.bdf if self.device else "unknown"
        port = self.config.port_type.name
        # devices/DSP_0000-17-00.0/{device.log,report.json}
        self.device_log_dir = session / "devices" / f"{port}_{_bdf_log_token(bdf)}"
        self.device_log_dir.mkdir(parents=True, exist_ok=True)
        self.log_file = self.device_log_dir / "device.log"

        formatter = logging.Formatter(
            "[%(levelname)s] %(asctime)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        if not any(
            isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", None) == str(self.log_file)
            for h in self.logger.handlers
        ):
            file_handler = logging.FileHandler(self.log_file, encoding="utf-8")
            file_handler.setLevel(logging.INFO)
            file_handler.setFormatter(formatter)
            self.logger.addHandler(file_handler)

        self.log(f"PCIe LT Loop Test 开始 (端口类型: {self.config.port_type.name})")
        self.log(f"设备日志目录: {self.device_log_dir}")
        self.log(f"配置: {self.config.to_dict()}")

        if self.device:
            cap = self.device.capabilities
            self.log(f"设备能力: {cap.link_cap_speed} x{cap.link_cap_width}, "
                    f"当前: {cap.current_speed} x{cap.current_width}")

    def log(self, message: str, level: str = "INFO"):
        level_upper = (level or "INFO").upper()
        level_map = {
            "DEBUG": logging.DEBUG,
            "INFO": logging.INFO,
            "WARNING": logging.WARNING,
            "WARN": logging.WARNING,
            "ERROR": logging.ERROR,
            "CRITICAL": logging.CRITICAL,
        }
        self.logger.log(level_map.get(level_upper, logging.INFO), message)

    def run_test(self, mode: TestMode) -> TestResult:
        self._check_stop()
        # 默认：Type5/6=100，其余=10；显式 -n/--count（或配置 count）则各模式统一用该值
        raw_count = getattr(self.config, "loop_count", None)
        if raw_count is None:
            if mode in (TestMode.SPEED_CHANGE_ALL, TestMode.SPEED_CHANGE_MINMAX):
                loop_count = 100
            else:
                loop_count = 10
            count_src = "默认(Type5/6=100, 其他=10)"
        else:
            loop_count = max(1, int(raw_count))
            count_src = f"基准 -n={loop_count}"

        mode_name = self.MODE_NAMES[mode]
        self.log(f"\n{'='*60}")
        self.log(f"开始测试: {mode_name} (模式 {mode.value})")
        self.log(f"循环次数(本模式): {loop_count} ({count_src})")
        self.log(f"{'='*60}")

        success = 0
        failed = 0
        skipped = 0
        aborted = 0
        errors = []
        skip_reasons: List[str] = []
        dsp_data = {}
        start_time = time.time()
        iperf_acquired = False
        mode2_acquired = False
        _no_iperf_modes = {
            TestMode.HOT_RESET_SBR,
            TestMode.LINK_DISABLE_ENABLE,
            TestMode.D3HOT_PM_L1,
            TestMode.ASPM_L1_CHECK,
        }
        # Type0/Type3 都跟 -j。USP SBR 的 pci_rescan 在本波汇合后只做一次，仍持全局 rescan 锁。
        self._check_stop()
        if mode == TestMode.LINK_DISABLE_ENABLE:
            self.log("Type2 Link Disable/Enable: 多 DSP 并行执行（全局 pci_rescan 仍串行加锁）")
        if self.iperf_manager is not None and mode not in _no_iperf_modes:
            self.iperf_manager.acquire()
            iperf_acquired = True

        baseline_width = 0
        pre_mode = self.check_link_state("模式开始前", timeout_s=8.0)
        if pre_mode:
            self.log(pre_mode, "ERROR")
            failed = 1
            errors.append(pre_mode)
            stay = self.log_link_stay()
            if stay:
                errors.append(stay)
        else:
            snap0 = self._snapshot_link(self.device.bdf) if self.device else None
            if snap0:
                baseline_width = int(snap0[1])
                self.log(
                    "模式开始前链路: DUT=%s Gen%s x%s (后续轮次 width 不得低于此值)"
                    % (self.device.bdf, snap0[0], snap0[1])
                )

        try:
            if failed:
                pass
            else:
                for i in range(1, loop_count + 1):
                    self._check_stop()
                    progress = (
                        f"[{i}/{loop_count}] 成功:{success} 失败:{failed} "
                        f"跳过:{skipped} 中止:{aborted}"
                    )
                    if i % 10 == 0 or i == loop_count:
                        self.log(f"进度: {progress}")
                    else:
                        self.logger.debug("进度: %s", progress)

                    try:
                        pre_err = self.check_link_state(
                            "Loop %s 执行前" % i, min_width=baseline_width, timeout_s=8.0,
                            retries=5, retry_gap_s=0.5,
                        )
                        if pre_err:
                            failed += 1
                            errors.append(pre_err)
                            self.log(pre_err, "ERROR")
                            stay = self.log_link_stay()
                            if stay:
                                errors.append(stay)
                            break
                        result = self._execute_single_test(mode)
                        if result == TEST_SKIP:
                            skipped += 1
                            reason = "能力/环境不支持（env_hint）"
                            skip_reasons.append(f"Loop {i}: {reason}")
                            self.log(
                                "本轮 SKIP: %s；本模式不再继续循环 (skipped=%s)"
                                % (reason, skipped),
                                "WARN",
                            )
                            break
                        if result is not True:
                            failed += 1
                            # 具体 ERROR 已在 device 侧打出；这里汇总一句便于扫 device.log 尾部
                            detail = "单轮返回失败（请向上查找本文件中带 [ERROR] 的具体原因）"
                            errors.append(f"Loop {i}: {detail}")
                            self.log("本轮失败，终止本模式测试: %s" % detail, "ERROR")
                            stay = self.log_link_stay()
                            if stay:
                                errors.append(stay)
                            break
                        post_err = self.check_link_state(
                            "Loop %s 执行后" % i, min_width=baseline_width, timeout_s=10.0,
                            retries=5, retry_gap_s=0.5,
                        )
                        if post_err:
                            failed += 1
                            errors.append(post_err)
                            self.log(post_err, "ERROR")
                            stay = self.log_link_stay()
                            if stay:
                                errors.append(stay)
                            break
                        success += 1
                    except TestAborted as e:
                        aborted += 1
                        errors.append("Loop %s: 中止(全局 stop)" % i)
                        self.log(
                            "Loop %s 中止: 全局 stop，非本口失败 (%s)" % (i, e),
                            "WARN",
                        )
                        break
                    except Exception as e:
                        failed += 1
                        errors.append(f"Loop {i}: {type(e).__name__}: {e}")
                        self.log(f"异常: {type(e).__name__}: {e}", "ERROR")
                        stay = self.log_link_stay()
                        if stay:
                            errors.append(stay)
                        break

                    if mode == TestMode.LINK_DISABLE_ENABLE:
                        self._sleep_with_stop(3)

                    if i % 100 == 0:
                        elapsed = time.time() - start_time
                        avg_time = elapsed / i
                        rate = (success / i) * 100 if i else 0.0
                        self.log(f"统计: 已完成 {i} 次, 平均 {avg_time:.2f}s/次, 成功率 {rate:.1f}%")
        finally:
            if iperf_acquired and self.iperf_manager is not None:
                self.iperf_manager.release()
            if mode2_acquired and self.mode2_lock is not None:
                self.mode2_lock.release()

        duration = time.time() - start_time
        executed = success + failed + skipped + aborted

        result = TestResult(
            mode=mode.value,
            mode_name=mode_name,
            total=executed if executed > 0 else loop_count,
            success=success,
            failed=failed,
            skipped=skipped,
            aborted=aborted,
            duration=duration,
            timestamp=datetime.now().isoformat(),
            errors=errors[:10],
            dsp_specific={**dsp_data, "skip_reasons": skip_reasons[:10]} if skip_reasons else dsp_data,
        )

        self._print_result(result)
        self.results.append(result)
        return result

    def log_link_stay(self) -> str:
        """失败时记录配置空间和 LTSSM 停留状态。读不到 LTSSM 时仍保留 LnkSta。"""
        if self.device is None:
            return ""
        bdf = self.device.bdf
        parts: List[str] = []
        snap = self._snapshot_link(bdf)
        if snap is None:
            parts.append("LnkSta DUT=%s 不可读" % bdf)
        else:
            spd, width, training, dll_active, raw = snap
            parts.append(
                "LnkSta DUT=%s Gen%s x%s trn=%s dll=%s lnk_sta=0x%04x"
                % (bdf, spd, width, int(training), int(dll_active), raw)
            )
        stay = ""
        spm = getattr(self.device, "_switch_port_map", None)
        if spm is not None:
            try:
                text = spm.dump_ltssm_for_bdf(bdf, logger=None)
                from .ltssm_parse import format_ltssm_stay
                stay = format_ltssm_stay(text or "")
            except Exception as e:
                self.log("读取链路停留状态失败: %s" % e, "WARN")
        if stay:
            parts.append("LTSSM %s" % stay)
        else:
            parts.append("LTSSM 未读到停留状态")
        msg = "链路停留: " + "；".join(parts)
        self.log(msg, "ERROR")
        return msg

    def _snapshot_link(self, bdf: str) -> Optional[Tuple[int, int, bool, bool, int]]:
        if self.device is None or not self.device.is_config_readable(bdf):
            return None
        try:
            raw = self.device.read_config(self.device.PCI_LINK_STATUS, 2, bdf)
            spd, w, trn, dll = self.device._parse_lnk_sta(raw)
            return int(spd), int(w), bool(trn), bool(dll), int(raw)
        except Exception:
            return None

    def check_link_state(
        self,
        phase: str,
        min_width: int = 0,
        timeout_s: float = 6.0,
        retries: int = 5,
        retry_gap_s: float = 0.4,
    ) -> Optional[str]:
        """执行前后链路健康检查。异常返回原因（调用方立刻 FAIL）。

        DUT 配置空间可读；LnkSta 非 training、speed/width>0；
        若 LnkCap.DLLLARC 则还需 DLL Active；
        DSP 若有下游 EP 则 EP 必须可读；width 不得低于本模式开始时的基准。

        EP 自主降速/切速会让整条链路进 Recovery，DSP 侧也会看到 trn=1；
        因此对 training/瞬时异常做有限次重试，避免误杀。
        """
        last_err: Optional[str] = None
        attempts = max(1, int(retries))
        for attempt in range(1, attempts + 1):
            last_err = self._check_link_state_once(phase, min_width=min_width, timeout_s=timeout_s)
            if last_err is None:
                if attempt > 1:
                    self.log("%s: 重试后链路已稳定 (attempt=%s/%s)" % (phase, attempt, attempts))
                return None
            retryable = (
                "trn=1" in last_err
                or "未稳定" in last_err
                or "链路异常" in last_err
                or "配置空间不可读" in last_err
            )
            if attempt >= attempts or not retryable:
                break
            self.log(
                "%s: %s — 等待后重试 %s/%s "
                "(EP 降速/Recovery 时 DSP 也会进入 training)"
                % (phase, last_err, attempt, attempts),
                "WARN",
            )
            self._sleep_with_stop(float(retry_gap_s), step=0.1)
        return last_err

    def _check_link_state_once(
        self, phase: str, min_width: int = 0, timeout_s: float = 6.0
    ) -> Optional[str]:
        if self.device is None:
            return "%s: 无 PCIe 设备对象" % phase
        bdf = self.device.bdf
        if not self._verify_link_stable(timeout_s=timeout_s, bdf=bdf, stable_hits=3):
            return "%s: 链路未稳定 (DUT %s)" % (phase, bdf)
        snap = self._snapshot_link(bdf)
        if snap is None:
            return "%s: DUT %s 配置空间不可读或无法读取 LnkSta" % (phase, bdf)
        spd, w, trn, dll, raw = snap
        require_dll = self.device.reports_dll_active(bdf)
        if not self.device.link_up_ok(spd, w, trn, dll, require_dll):
            return "%s: 链路异常 DUT=%s Gen%s x%s trn=%s dll=%s dlllarc=%s lnk_sta=0x%04x" % (
                phase, bdf, spd, w, int(trn), int(dll), int(require_dll), raw,
            )
        if min_width > 0 and w < int(min_width):
            return "%s: link width 降级 DUT=%s x%s -> x%s" % (phase, bdf, min_width, w)
        if self.config.port_type == PortType.DSP:
            partner = self.device.get_link_partner_bdf(bdf)
            if partner and not self.device.is_config_readable(partner):
                return "%s: 下游 EP %s 配置空间不可读" % (phase, partner)
        return None

    def _execute_single_test(self, mode: TestMode) -> bool:
        is_dsp = (self.config.port_type == PortType.DSP)
        is_usp = (self.config.port_type == PortType.USP)
        is_ep = (self.config.port_type == PortType.EP)

        # USP/EP 的链路操作(Retrain/切速/TxEq/LinkDisable/SBR)需在链路 master 端执行
        link_master_bdf: Optional[str] = None
        if (is_usp or is_ep) and self.device is not None:
            link_master_bdf = self.device.get_upstream_bdf()

        if mode == TestMode.HOT_RESET_SBR:
            if is_dsp:
                return self.device.dsp_hot_reset()
            elif is_usp:
                return self.device.usp_hot_reset()
            else:
                if link_master_bdf:
                    self.log(f"EP 不在本端做 SBR，改在上游 {link_master_bdf} 上执行")
                    return self.device.dsp_hot_reset(link_master_bdf)
                self.log("未找到 EP 上游桥，回退 sysfs hot reset", "WARNING")
                return self.device.hot_reset()

        elif mode == TestMode.LINK_RETRAIN:
            if is_usp or is_ep:
                if link_master_bdf:
                    self.log(f"{self.config.port_type.name} 不支持自身 Retrain，改在上游 {link_master_bdf} 上重训练")
                    return self.device.link_retrain(link_master_bdf)
                self.log(f"未找到 {self.config.port_type.name} 上游端口，跳过 Retrain", "ERROR")
                return False
            return self.device.link_retrain()

        elif mode == TestMode.LINK_DISABLE_ENABLE:
            if is_usp or is_ep:
                if link_master_bdf:
                    self.log(f"{self.config.port_type.name} 不支持自身 Link Disable，改在上游 {link_master_bdf} 上执行")
                    return self.device.set_link_disable(link_master_bdf)
                self.log(f"未找到 {self.config.port_type.name} 上游端口，跳过 Link Disable", "ERROR")
                return False
            return self.device.set_link_disable()

        elif mode == TestMode.D3HOT_PM_L1:
            # 金标准 test_loop_D3hot.py:
            #   test_pcie_sys_pm_016/017 -> METHOD.set_power_state(usp_bdf, "D3hot")  (USP自身PMCSR)
            #   test_pcie_sys_pm_018     -> METHOD.set_power_state(ep_bdf,  "D3hot")  (EP 自身PMCSR)
            # 需求2仅覆盖 Retrain/切速等链路寄存器操作（需在 link master 端执行），
            # D3hot/ASPM 等 PMCSR/LnkCtl 操作设备自身寄存器即可，不应重定向到上游。
            return self._dsp_d3hot_loop(None)

        elif mode == TestMode.ASPM_L1_CHECK:
            if is_usp or is_ep:
                if not link_master_bdf:
                    self.log(f"{self.config.port_type.name} ASPM L1: 未找到上游端口，跳过", "ERROR")
                    return False
                self.log(
                    f"{self.config.port_type.name} ASPM L1 经上游 {link_master_bdf} 执行 LnkCtl "
                    f"({self.config.port_type.name} {self.device.bdf} 同步, LnkSta 读本端)"
                )
            return self._dsp_aspm_l1_loop(link_master_bdf)

        elif mode == TestMode.TXEQ_REDO:
            op_bdf = self.device.bdf
            if is_usp or is_ep:
                if not link_master_bdf:
                    self.log(f"未找到 {self.config.port_type.name} 上游端口，跳过 TxEq", "ERROR")
                    return False
                self.log(f"{self.config.port_type.name} 不支持自身 TxEq，改在上游 {link_master_bdf} 上执行")
                op_bdf = link_master_bdf
            return self._txeq_retrain_loop(op_bdf)

        elif mode == TestMode.SPEED_CHANGE_ALL:
            if is_usp or is_ep:
                if not link_master_bdf:
                    self.log(
                        "%s 不支持自身切速（Target/Retrain 在 Downstream 端），"
                        "且未找到上游 RP，跳过" % self.config.port_type.name,
                        "ERROR",
                    )
                    return False
                self.log(
                    "%s 不支持自身切速，改在上游 RP %s 上写 Target+Retrain"
                    % (self.config.port_type.name, link_master_bdf)
                )
            return self._speed_change_all(link_master_bdf)

        elif mode == TestMode.SPEED_CHANGE_MINMAX:
            if is_usp or is_ep:
                if not link_master_bdf:
                    self.log(
                        "%s 不支持自身切速（Target/Retrain 在 Downstream 端），"
                        "且未找到上游 RP，跳过" % self.config.port_type.name,
                        "ERROR",
                    )
                    return False
                self.log(
                    "%s 不支持自身切速，改在上游 RP %s 上写 Target+Retrain"
                    % (self.config.port_type.name, link_master_bdf)
                )
            return self._speed_change_minmax(link_master_bdf)

        return False

    def _txeq_retrain_loop(self, op_bdf: str) -> bool:
        """Type4: 重点测 Equalization，覆盖 Gen3…Max 每一档。

        每一档：Gen1 → 置 PerformEq（不等自清）→ 切到该 Gen → 等自清 / LTSSM 看 Equalization。
        不在此做「均衡一次后纯爬 Gen4/5」（那是 Type5 切速范围）。
        """
        max_gen = self.device.get_max_supported_gen(op_bdf, force_refresh=True)
        if max_gen is None:
            max_gen = int(getattr(self.device.capabilities, "max_link_speed", 1) or 1)
        max_gen = max(1, min(6, int(max_gen)))
        if max_gen < 3:
            self.log("Type4 TxEq 需要 Gen3+，当前链路共同能力 Gen%s，本轮跳过" % max_gen, "WARN")
            return TEST_SKIP

        targets = list(range(3, max_gen + 1))
        self.log(
            "Type4 TxEq 覆盖: %s（每档 Gen1→PerformEq→目标 Gen）"
            % ("、".join("Gen%s" % g for g in targets))
        )

        for target_gen in targets:
            self._check_stop()
            self.log("TxEq Gen%s step1: %s -> Gen1" % (target_gen, op_bdf))
            if not self.device.set_link_speed(1, bdf=op_bdf):
                return False

            self.log(
                "TxEq Gen%s step2: %s 置 PerformEq（不在 Gen1 等待自清）"
                % (target_gen, op_bdf)
            )
            if not self.device.dsp_txeq_redo(op_bdf, wait_clear=False):
                return False

            self.log(
                "TxEq Gen%s step3: %s -> Gen%s (Equalization)"
                % (target_gen, op_bdf, target_gen)
            )
            if not self.device.set_link_speed(target_gen, bdf=op_bdf):
                return False
            eq = self.device._ltssm_confirm("eq", op_bdf)
            if eq is True:
                self.log(
                    "Type4 Gen%s LTSSM 已见 Recovery.Equalization" % target_gen
                )
            elif eq is False:
                self.log(
                    "Type4 Gen%s 已达，但 LTSSM 未见 Equalization（仅告警）"
                    % target_gen,
                    "WARN",
                )

            self.device.dsp_txeq_wait_clear(
                op_bdf, timeout_s=5.0, fail_on_timeout=False
            )
            self._sleep_with_stop(0.1, step=0.1)

        return True

    def _speed_change_all(self, rp_bdf: Optional[str] = None) -> bool:
        """Type5: Gen1→…→Max，纯 Target+Retrain，不加 PerformEq。"""
        op_bdf = rp_bdf or self.device.bdf
        if rp_bdf:
            self.log(f"{self.config.port_type.name} 切速经上游 {rp_bdf} 执行")
        # 锁频由整场 suite 统一管理，模式内不解
        max_gen = self.device.get_max_supported_gen(op_bdf, force_refresh=True)
        if max_gen is None:
            max_gen = int(getattr(self.device.capabilities, "max_link_speed", 5) or 5)
        max_gen = max(1, min(6, int(max_gen)))
        for gen in range(1, max_gen + 1):
            self._check_stop()
            if not self.device.set_link_speed(gen, bdf=op_bdf):
                return False
            self._sleep_with_stop(0.1, step=0.1)
        return True

    def _speed_change_minmax(self, rp_bdf: Optional[str] = None) -> bool:
        """Type6: Gen1↔Max，纯 Target+Retrain，不加 PerformEq。"""
        self._check_stop()
        op_bdf = rp_bdf or self.device.bdf
        if rp_bdf:
            self.log(f"{self.config.port_type.name} 切速经上游 {rp_bdf} 执行")
        max_gen = self.device.get_max_supported_gen(op_bdf, force_refresh=True)
        if max_gen is None:
            max_gen = int(getattr(self.device.capabilities, "max_link_speed", 5) or 5)
        max_gen = max(1, min(6, int(max_gen)))

        if not self.device.set_link_speed(1, bdf=op_bdf):
            return False
        self._sleep_with_stop(0.5, step=0.1)
        self._check_stop()
        if not self.device.set_link_speed(max_gen, bdf=op_bdf):
            return False
        self._sleep_with_stop(0.5, step=0.1)
        self._check_stop()
        if not self.device.set_link_speed(1, bdf=op_bdf):
            return False
        return True

    def _verify_link_stable(
        self,
        timeout_s: float = 5.0,
        bdf: Optional[str] = None,
        stable_hits: int = 3,
    ) -> bool:
        """校验链路状态稳定：非 training、width/speed>0；实现 DLLLARC 时还需 DLL Active。

        需连续 stable_hits 次满足，避免 EP 降速触发 Recovery 时 DSP 瞬时 trn=0/1 抖动误判。
        """
        if self.device is None:
            return False
        target = bdf or self.device.bdf
        require_dll = self.device.reports_dll_active(target)
        deadline = time.time() + timeout_s
        last = None
        hits = 0
        need = max(1, int(stable_hits))
        while time.time() < deadline:
            self._check_stop()
            try:
                lnk_sta = self.device.read_config(self.device.PCI_LINK_STATUS, 2, target)
                spd, w, trn, dll = self.device._parse_lnk_sta(lnk_sta)
                last = (spd, w, trn, dll, lnk_sta)
                if self.device.link_up_ok(spd, w, trn, dll, require_dll):
                    hits += 1
                    if hits >= need:
                        return True
                else:
                    hits = 0
            except Exception:
                hits = 0
            self._sleep_with_stop(0.1, step=0.1)
        if last is None:
            self.log("_verify_link_stable: 无法读取 LnkSta", "ERROR")
        else:
            spd, w, trn, dll, raw = last
            self.log(
                "_verify_link_stable 超时: spd=Gen%s w=x%s trn=%s dll=%s dlllarc=%s "
                "lnk_sta=0x%04x (连续稳定需 %s 次)"
                % (spd, w, int(trn), int(dll), int(require_dll), raw, need),
                "ERROR",
            )
        return False

    def _link_pair_bdfs(self) -> Tuple[str, Optional[str]]:
        """受测链路两端 BDF。

        DSP: DSP(上游) + 下游 EP
        USP: 上游 RP + USP（RP-USP 链路）
        EP:  上游桥 + EP
        """
        bdf = self.device.bdf
        ptype = self.config.port_type
        if ptype == PortType.DSP:
            return bdf, self.device.get_link_partner_bdf(bdf)
        up = self.device.get_upstream_bdf(bdf)
        return (up or bdf), bdf

    def _dsp_d3hot_loop(self, rp_bdf: Optional[str] = None) -> bool:
        """Type3: PCI-PM D3hot。

        DSP-EP: 协议由链路上游组件发起 PM_Enter_L1。先 unbind 下游驱动（不 remove，
        PMCSR 还要写在设备上），再写每个带 PM Cap 的功能，DSP 保持 D0。回到 D0 后 bind。
        USP: 金标准 pm_017 写 USP 自身。写之前 unbind 下游 EP 驱动，否则显卡会掉总线。
        下游 DSP 应掉枚举；回到 D0 并 rescan 后再 bind。
        """
        if self.device is None:
            return False
        bdf = self.device.bdf
        is_usp = (self.config.port_type == PortType.USP)
        is_dsp = (self.config.port_type == PortType.DSP)
        downstream = self.device.list_downstream_bdfs(bdf) if is_usp else []

        if is_dsp:
            up_bdf, dn_bdf = self._link_pair_bdfs()
            if not dn_bdf:
                self.log("Type3 D3hot: DSP 无下游 EP，无法由 EP 发起 PCI-PM L1，本轮跳过", "WARN")
                return TEST_SKIP
            if not self.device._pm_cap_present(dn_bdf):
                self.log("Type3 D3hot: 下游 EP 无 PM Cap，本轮跳过 ep=%s" % dn_bdf, "WARN")
                return TEST_SKIP
            eps = self.device.list_endpoint_descendants(up_bdf) or [dn_bdf]
            pm_eps = [ep for ep in eps if self.device._pm_cap_present(ep)]
            no_pm = [ep for ep in eps if ep not in pm_eps]
            if no_pm:
                self.log(
                    "Type3 D3hot: 下游功能无 PM Cap，无法一起进 D3hot: %s" % no_pm,
                    "WARN",
                )
            if not pm_eps:
                self.log("Type3 D3hot: 下游没有可写 PMCSR 的功能，本轮跳过", "WARN")
                return TEST_SKIP
            ends = pm_eps
        elif is_usp:
            if not self.device._pm_cap_present(bdf):
                self.log("Type3 D3hot: USP 无 PM Cap，本轮跳过 bdf=%s" % bdf, "WARN")
                return TEST_SKIP
            # 金标准 pm_016/017：只对 USP 自身写 D3hot；下游 DSP 会因 Secondary Bus 掉枚举
            ends = [bdf]
        else:
            up_bdf, dn_bdf = self._link_pair_bdfs()
            ends = [x for x in (up_bdf, dn_bdf) if x]
            if len(ends) < 2:
                self.log("Type3 D3hot: 未找到链路两端，本轮跳过", "WARN")
                return TEST_SKIP
            missing = [x for x in ends if not self.device._pm_cap_present(x)]
            if missing:
                self.log("Type3 D3hot: 两端需都有 PM Cap，缺失 %s，本轮跳过" % missing, "WARN")
                return TEST_SKIP

        if is_dsp:
            drv_eps = list(eps)
        elif is_usp:
            drv_eps = self.device.list_endpoint_descendants(bdf)
        else:
            drv_eps = list(ends)
        saved_drv: dict = {}
        revive_failed = False
        passed = False
        try:
            if drv_eps:
                saved_drv = self.device.detach_eps_for_bus_reset(
                    drv_eps, remove_nvme=bool(is_usp), reason="D3hot",
                )
                still = self.device.drivers_still_bound(drv_eps)
                if still:
                    self.log("D3hot 前驱动仍绑定，中止: %s" % still, "ERROR")
                    return False

            base_speed = 0
            base_width = 0
            try:
                base_lnk_sta = self.device.read_config(self.device.PCI_LINK_STATUS, 2, bdf)
                base_speed, base_width, _bt, _bd = self.device._parse_lnk_sta(base_lnk_sta)
            except Exception:
                pass

            self.log("D3hot step1: PMCSR -> D3hot targets=%s" % ends)
            for end in ends:
                if not self.device.set_power_state("D3hot", end):
                    self.log("进 D3hot 失败: bdf=%s" % end, "ERROR")
                    return False
            self._sleep_with_stop(4.0, step=0.2)

            # DSP/EP 的管理 NVMe 不在这条链路下面，D3hot 窗口内可以读。
            # USP 的管理 NVMe 就在自己下游，D3hot 时带内通道已断，放到 D0 之后再读。
            if not is_usp:
                l1_ok = self.device._ltssm_confirm(
                    "l1", bdf,
                    child_bdf=(ends[0] if is_dsp and ends else None),
                )
                if l1_ok is True:
                    self.log("D3hot 期间 LTSSM 已见 L1（对齐金标准 check_l1）")
                elif l1_ok is False:
                    self.log("D3hot 期间 LTSSM 未见 L1（继续走配置空间断言）", "WARN")

            if not self.device.is_config_readable(bdf):
                self.log("D3hot 后 DUT 配置空间不可读: bdf=%s" % bdf, "ERROR")
                return False

            if is_usp:
                still_up = [d for d in downstream if self.device.is_config_readable(d)]
                if downstream and still_up:
                    self.log("USP D3hot 后下游仍可读 (期望掉枚举): %s" % still_up, "ERROR")
                    return False
                if not downstream:
                    self.log("USP D3hot: 无下游 DSP 可校验 Secondary Bus 掉枚举", "WARN")

            self.log("D3hot step2: PMCSR -> D0 targets=%s" % ends)
            for end in reversed(ends):
                if self.device.set_power_state("D0", end):
                    continue
                parent = self.device.get_upstream_bdf(end) or bdf
                self.log("回到 D0 时配置空间不可写，rescan 后重试: bdf=%s parent=%s" % (end, parent), "WARN")
                self.device._port_rescan(parent)
                self.device.wait_config_state(end, True, timeout_s=8.0)
                if not self.device.set_power_state("D0", end):
                    self.log("从 D3hot 回到 D0 失败: bdf=%s" % end, "ERROR")
                    return False

            if is_usp and downstream:
                self.device.pci_rescan()
                recovered = [d for d in downstream if self.device.wait_config_state(d, True, timeout_s=8.0)]
                if not recovered:
                    self.log("USP D0 后下游未恢复: %s" % downstream, "ERROR")
                    return False
                meps = [
                    ep for ep in self.device.list_endpoint_descendants(bdf)
                    if self.device._is_nvme_ep(ep)
                ]
                live_idx = None
                for ep in meps:
                    self.device.revive_dead_nvme_controller(ep)
                spm = getattr(self.device, "_switch_port_map", None)
                if spm is not None and meps:
                    live_idx = spm.live_index_for_mep(meps)
                    if live_idx is not None:
                        self.log("USP 管理 NVMe 当前 diagnostics index=%s mep=%s" % (live_idx, meps))
                l1_ok = self.device._ltssm_confirm("l1", bdf, switch_index=live_idx)
                if l1_ok is True:
                    self.log("USP 回到 D0 后 LTSSM 已见 L1（对齐金标准 check_l1）")
                elif l1_ok is False:
                    self.log("USP 回到 D0 后 LTSSM 未见 L1（继续走配置空间断言）", "WARN")

            if not self._verify_link_stable(timeout_s=12.0, bdf=bdf):
                if self.device._ltssm_confirm("l0", bdf, why="D3hot->D0链路未稳定") is True:
                    self.log("LTSSM 兜底通过: D0 后历史有 L0")
                else:
                    self.log("D3hot->D0 后链路未稳定", "ERROR")
                    return False

            after_lnk_sta = self.device.read_config(self.device.PCI_LINK_STATUS, 2, bdf)
            spd, w, _tr, _dl = self.device._parse_lnk_sta(after_lnk_sta)
            if base_width and w < base_width:
                self.log("D3hot 后 width 降级 x%s->x%s" % (base_width, w), "ERROR")
                return False
            if base_speed and spd < base_speed:
                child = ends[0] if (is_dsp and ends) else None
                if self.device._ltssm_speed_fallback(
                    bdf, int(base_speed), child,
                    why="D3hot后Current降速(EP节能常见)",
                    current_speed=spd,
                ):
                    self.log(
                        "D3hot 后 Current Gen%s<%s，LTSSM 曾见目标 Gen，按通过处理"
                        % (spd, base_speed)
                    )
                else:
                    self.log("D3hot 后 speed 降级 Gen%s->Gen%s" % (base_speed, spd), "ERROR")
                    return False

            self.log("D3hot 单轮通过: bdf=%s 回 D0, Gen%s x%s ends=%s" % (bdf, spd, w, ends))
            passed = True
        finally:
            for end in reversed(ends):
                try:
                    self.device.set_power_state("D0", end)
                except Exception:
                    pass
            if is_usp:
                try:
                    self.device.pci_rescan()
                except Exception:
                    pass
            if saved_drv:
                try:
                    # 仅 MEP NVMe 可 rebind；其余 EP 保持卸除。
                    self.device.revive_endpoints_after_reset(list(saved_drv.keys()), saved_drv)
                except Exception as e:
                    revive_failed = True
                    self.log("D3hot 后恢复下游驱动失败: %s" % e, "ERROR")
        if revive_failed:
            return False
        return passed

    def _dsp_aspm_l1_loop(self, rp_bdf: Optional[str] = None) -> bool:
        """Type7: ASPM L1。规范要求链路两端 LnkCap 都报 L1，且两端 LnkCtl.ASPM 都写成 L1。

        DSP: DSP + EP
        USP: 上游 RP + USP
        任一端不支持则 warning 跳过（对齐金标准 env_hint）。
        """
        if self.device is None:
            return False
        bdf = self.device.bdf
        up_bdf, dn_bdf = self._link_pair_bdfs()
        if rp_bdf:
            up_bdf, dn_bdf = rp_bdf, bdf
        if not up_bdf or not dn_bdf or up_bdf == dn_bdf:
            self.log("Type7 ASPM L1: 未找到链路两端，本轮跳过 up=%s dn=%s" % (up_bdf, dn_bdf), "WARN")
            return TEST_SKIP

        try:
            up_supp = self.device._aspm_supported(up_bdf)
            dn_supp = self.device._aspm_supported(dn_bdf)
            self.log(
                "ASPM L1 能力: up=%s L1=%s  dn=%s L1=%s (两端都要支持才会使能)"
                % (up_bdf, up_supp, dn_bdf, dn_supp)
            )
            if not up_supp or not dn_supp:
                self.log(
                    "ASPM L1 链路两端并非都支持 (LnkCap ASPM L1)，按 env_hint 本轮跳过",
                    "WARN",
                )
                return TEST_SKIP

            self.log("ASPM step1: 两端 ASPM L1 enable (L0s off) up=%s dn=%s" % (up_bdf, dn_bdf))
            if not self.device.aspm_control(l0s=False, l1=True, bdf=up_bdf):
                self.log("启用 ASPM L1 失败: bdf=%s" % up_bdf, "ERROR")
                return False
            if not self.device.aspm_control(l0s=False, l1=True, bdf=dn_bdf):
                self.log("启用 ASPM L1 失败: bdf=%s" % dn_bdf, "ERROR")
                return False

            self._sleep_with_stop(1.5, step=0.1)
            # 金标准 Type7 用 check_l1；ASPM L1 机会性，未见 L1 只告警不失败
            l1_ok = self.device._ltssm_confirm("l1", up_bdf, child_bdf=dn_bdf)
            if l1_ok is True:
                self.log("ASPM 窗口内 LTSSM 已见 L1（对齐金标准 check_l1）")
            elif l1_ok is False:
                self.log(
                    "ASPM 窗口内 LTSSM 未见 L1（机会性进态，寄存器写成功仍可通过）",
                    "WARN",
                )
            for end in (up_bdf, dn_bdf):
                lnk_ctl_after = self.device.read_config(self.device.PCI_LINK_CONTROL, 2, end)
                if (lnk_ctl_after & 0x0003) != 0x0002:
                    self.log(
                        "ASPM L1 未成功写入 LinkCtl.ASPM=0b%02b (期望 0b10): bdf=%s"
                        % (lnk_ctl_after & 0x3, end),
                        "ERROR",
                    )
                    return False

            self.log("ASPM step2: 两端 ASPM disable")
            if not self.device.aspm_control(l0s=False, l1=False, bdf=up_bdf):
                self.log("关闭 ASPM L1 失败: bdf=%s" % up_bdf, "ERROR")
                return False
            if not self.device.aspm_control(l0s=False, l1=False, bdf=dn_bdf):
                self.log("关闭 ASPM L1 失败: bdf=%s" % dn_bdf, "ERROR")
                return False

            if not self._verify_link_stable(timeout_s=8.0, bdf=bdf):
                if self.device._ltssm_confirm("l0", bdf, why="ASPM结束后链路未稳定") is True:
                    self.log("LTSSM 兜底通过: ASPM 结束后有 L0")
                else:
                    self.log("ASPM L1 test 结束后链路未稳定回 L0", "ERROR")
                    return False

            after_lnk_sta = self.device.read_config(self.device.PCI_LINK_STATUS, 2, bdf)
            spd, w, _tr, _dl = self.device._parse_lnk_sta(after_lnk_sta)
            self.log("ASPM L1 单轮通过: up=%s dn=%s 回 L0 Gen%s x%s" % (up_bdf, dn_bdf, spd, w))
            return True
        finally:
            for end in (up_bdf, dn_bdf):
                if not end:
                    continue
                try:
                    self.device.aspm_control(l0s=False, l1=False, bdf=end)
                except Exception:
                    pass

    def _print_result(self, result: TestResult):
        executed = max(
            int(result.success) + int(result.failed) + int(result.skipped) + int(result.aborted),
            1,
        )
        self.log(f"\n{'='*60}")
        if result.failed:
            outcome = "FAIL"
        elif result.aborted:
            outcome = "ABORT"
        elif result.skipped and not result.success:
            outcome = "SKIP"
        else:
            outcome = "PASS"
        self.log(f"测试完成: {result.mode_name} [{outcome}]")
        self.log(
            f"总循环: {result.total}, 成功: {result.success}, 失败: {result.failed}, "
            f"跳过: {result.skipped}, 中止: {result.aborted}"
        )
        self.log(f"总耗时: {result.duration:.1f}s, 平均: {result.duration/executed:.3f}s/次")
        shown_errors = [e for e in result.errors if "中止(全局 stop)" not in str(e)]
        if shown_errors:
            self.log(f"错误样本: {shown_errors[:5]}")
        skip_reasons = (result.dsp_specific or {}).get("skip_reasons") or []
        if skip_reasons:
            self.log(f"跳过原因: {skip_reasons[:3]}")
        self.log(f"{'='*60}\n")

    def run_all_tests(self) -> List[TestResult]:
        self.log("\n运行所有 PCIe LT 测试模式 (Intel lt_loop Type0~7)...")
        modes = [
            TestMode.HOT_RESET_SBR,
            TestMode.LINK_RETRAIN,
            TestMode.LINK_DISABLE_ENABLE,
            TestMode.D3HOT_PM_L1,
            TestMode.TXEQ_REDO,
            TestMode.SPEED_CHANGE_ALL,
            TestMode.SPEED_CHANGE_MINMAX,
            TestMode.ASPM_L1_CHECK,
        ]

        for mode in modes:
            self.run_test(mode)
            self._sleep_with_stop(2.0, step=0.2)

        return self.results

    def generate_report(self):
        out_dir = self.device_log_dir or Path(self.config.log_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        report_file = out_dir / "report.json"

        report = {
            "timestamp": datetime.now().isoformat(),
            "config": self.config.to_dict(),
            "device_capabilities": self.device.capabilities.to_dict() if self.device else {},
            "results": [r.to_dict() for r in self.results],
            "summary": {
                "total_tests": len(self.results),
                "total_passed": sum(r.success for r in self.results),
                "total_failed": sum(r.failed for r in self.results),
                "total_skipped": sum(r.skipped for r in self.results),
                "total_aborted": sum(r.aborted for r in self.results),
            }
        }

        with open(report_file, 'w') as f:
            json.dump(report, f, indent=2)

        return report_file
