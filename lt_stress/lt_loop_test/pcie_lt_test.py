#!/usr/bin/env python3
"""
PCIe Link Training Loop Test - Unified Entry (Intel lt_loop Type0~7)
"""
from concurrent.futures import (
    CancelledError,
    TimeoutError as FuturesTimeoutError,
    wait as _futures_wait,
    FIRST_COMPLETED,
)
from core.pcie_types import (
    PortType, TestMode, TestAborted, TestConfig, TestResult,
    get_logger, _sanitize_bdf_for_name, _normalize_pci_bdf, _strip_prefix, _strip_0x,
    _run, _load_config_file, _update_json_config_devices, _ensure_xorg_stopped,
    _ip_netns_list, _expand_device_args, cli_device_args, _auto_detect_switch_dsp_devices,
    _check_dsp_downstream_link_widths,
    _bdf_locate_ifname_any_ns, _move_if_to_root, _move_if_to_ns, _netns_delete, _reload_pci_driver,
    _make_session_log_dir, _write_result_file, shutdown_executor_bounded,
    Optional, Dict, List, Tuple, Union, ThreadPoolExecutor, as_completed,
    datetime, Path, time, signal, argparse, os, sys, logging, threading,
)
from core.pcie_device import PCIeDevice, drop_switch_internal_dsps
from core.iperf_manager import IperfManager
from core.lt_loop_runner import LTLoopTest
from core.link_preflight import check_selected_ports
from core.switch_diag import SwitchPortMap, find_diagnostics, log_switch_info
from core.switch_serial import SwitchSerial
from core.aer_ce import (
    take_snapshot as aer_take_snapshot,
    compare_snapshots as aer_compare_snapshots,
    log_compare as aer_log_compare,
    save_snapshot as aer_save_snapshot,
    append_diff_record as aer_append_diff,
)


def main():
    logger = get_logger()
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", default="")
    pre_args, _ = pre.parse_known_args()
    config_path_for_update: Optional[Path] = None
    if pre_args.config:
        config_path_for_update = Path(pre_args.config).expanduser().resolve()
    run_start_ts = time.time()

    from cli_parser import build_parser
    parser = build_parser()
    cfg_data: dict = {}
    if pre_args.config:
        try:
            cfg_data = _load_config_file(pre_args.config)
        except Exception as e:
            logger.error("配置文件加载失败: %s err=%s", pre_args.config, e)
            sys.exit(1)

        known = {a.dest for a in parser._actions if getattr(a, "dest", None)}
        filtered = {k: v for k, v in cfg_data.items() if k in known}
        if "device" in filtered:
            dev_val = filtered["device"]
            if isinstance(dev_val, list):
                filtered["device"] = [str(x) for x in dev_val]
            elif isinstance(dev_val, str):
                filtered["device"] = [dev_val]
            else:
                filtered["device"] = [str(dev_val)]
        if "port_type" in filtered and isinstance(filtered["port_type"], str):
            filtered["port_type"] = filtered["port_type"].upper()
        if "no_iperf" in cfg_data and isinstance(cfg_data["no_iperf"], bool) and cfg_data["no_iperf"]:
            filtered["use_iperf"] = False

        parser.set_defaults(**filtered)

    args = parser.parse_args()
    # JSON：按 Switch ID（非 list index）指定串口；空则开跑时自动 devinfo 识别
    by_sw = cfg_data.get("serial_port_by_switch") if cfg_data else None
    if isinstance(by_sw, dict):
        args.serial_port_by_switch = {str(k): str(v) for k, v in by_sw.items()}
    else:
        args.serial_port_by_switch = {}
    # 配置写了 serial_enable 时以它为准。serial_port=auto 不再把 false 改成启用。
    if (
        not bool(getattr(args, "serial_enable", False))
        and "serial_enable" not in (cfg_data or {})
        and str(getattr(args, "serial_port", "") or "").strip()
    ):
        args.serial_enable = True
    if bool(getattr(args, "parallel", False)) and int(getattr(args, "jobs", 1) or 0) <= 1:
        args.jobs = 0
    if not bool(getattr(args, "list", False)):
        logger.info("开始 lt_loop_test 测试")
        j = int(getattr(args, "jobs", 1) or 0)
        if j == 1 and not bool(getattr(args, "parallel", False)):
            logger.info("调度: 默认串行（-j 1）；需要并行请加 --parallel 或 -j N")
        else:
            logger.info(
                "调度: device 并行 jobs=%s（Type0/Type3 同样跟 -j）",
                "全部" if j <= 0 else j,
            )
    stop_event = threading.Event()
    user_interrupt = False
    mode2_lock = threading.Lock()
    pre_netns = set(_ip_netns_list())
    workdir = Path(__file__).resolve().parent
    iperf_mgr: Optional[IperfManager] = None
    nic_bdfs: List[str] = []
    if not bool(getattr(args, "use_iperf", True)):
        logger.info("已按 --no-iperf 参数跳过 iperf 打流初始化")
    elif str(getattr(args, "iperf_local_bdf", "") or "") and str(getattr(args, "iperf_peer_bdf", "") or ""):
        nic_bdfs = [
            _normalize_pci_bdf(str(args.iperf_local_bdf)),
            _normalize_pci_bdf(str(args.iperf_peer_bdf)),
        ]
        iperf_script = Path(str(args.iperf_script)).expanduser()
        if not iperf_script.is_absolute():
            iperf_script = (workdir / iperf_script).resolve()
        if not iperf_script.exists():
            logger.error("iperf 脚本不存在: %s", iperf_script)
            sys.exit(1)
        iperf_cmd = [
            "/bin/bash",
            str(iperf_script),
            "--local-bdf",
            str(args.iperf_local_bdf),
            "--peer-bdf",
            str(args.iperf_peer_bdf),
            "--base-ip",
            str(args.iperf_base_ip),
            "--prefix-len",
            str(int(args.iperf_prefix_len)),
            "--port",
            str(int(args.iperf_port)),
            "--time",
            str(int(args.iperf_time)),
            "--parallel",
            str(int(args.iperf_parallel)),
            "--interval",
            str(int(args.iperf_interval)),
        ]
        if bool(args.iperf_reverse):
            iperf_cmd.append("--reverse")
        if bool(args.iperf_keep_netns):
            iperf_cmd.append("--keep-netns")
        iperf_mgr = IperfManager(cmd=iperf_cmd, cwd=workdir, logger=logger, stop_event=stop_event)

    def _handle_sig(signum, _frame) -> None:
        nonlocal user_interrupt
        n = getattr(_handle_sig, "_hits", 0) + 1
        _handle_sig._hits = n
        user_interrupt = True
        logger.warning("收到信号 %s (%s 次)，准备停止测试", signum, n)
        stop_event.set()
        if n >= 2:
            logger.error("再次收到信号，强制退出（线程可能卡在 setpci/sysfs）")
            os._exit(128 + (signum if isinstance(signum, int) else 2))

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    if args.list:
        logger.info("可用的 PCIe LT 测试模式:")
        logger.info("%s", "=" * 50)
        for mode in TestMode:
            logger.info("  %2d  - %s", mode.value, LTLoopTest.MODE_NAMES[mode])
        logger.info("%s", "=" * 50)
        logger.info("端口类型:")
        desc_map = {
            'DSP': 'Downstream Port (Switch/RC 下游)',
            'USP': 'Upstream Port (Switch 上游)',
            'EP': 'Endpoint (终端设备)'
        }
        for pt in PortType:
            desc = desc_map.get(pt.name, 'Unknown')
            logger.info("  %s - %s", pt.name, desc)
        return

    if os.geteuid() != 0:
        logger.error("错误: 需要 root 权限运行")
        sys.exit(1)

    if bool(getattr(args, "stop_xorg", True)):
        try:
            _ensure_xorg_stopped(logger)
        except Exception as e:
            logger.error("关闭 Xorg/Display 服务失败: %s", e)
            sys.exit(1)
    else:
        logger.info("已跳过停止 Xorg/Display（--no-stop-xorg）")

    session_dir = _make_session_log_dir(str(getattr(args, "log_dir", "") or "./logs"))
    args.log_dir = str(session_dir)
    # 根 logger 写入会话 run.log，便于与各设备 device.log 对照
    try:
        root_logger = get_logger()
        run_log = session_dir / "run.log"
        if not any(
            isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", None) == str(run_log)
            for h in root_logger.handlers
        ):
            fh = logging.FileHandler(run_log, encoding="utf-8")
            fh.setLevel(logging.INFO)
            fh.setFormatter(logging.Formatter(
                "[%(levelname)s] %(asctime)s [%(name)s] - %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            ))
            root_logger.addHandler(fh)
    except Exception as e:
        logger.warning("附加 run.log 失败(忽略): %s", e)
    logger.info("日志会话目录: %s", args.log_dir)
    logger.info("目录结构: RESULT.txt / summary.log / run.log / devices/<PORT>_<BDF>/{device.log,report.json}")

    explicit_map = str(getattr(args, "port_bdf_json", "") or "").strip() or str(
        os.environ.get("PORT_BDF_JSON") or ""
    ).strip()
    if not explicit_map and not str(os.environ.get("WORKFLOW_RUN_DIR") or "").strip():
        try:
            from comm.run_snapshots import clear_local_leftover_snapshots
            clear_local_leftover_snapshots(logger)
        except Exception as e:
            logger.warning("清除残留快照失败，继续现场生成: %s", e)

    # 测试前收集并打印 Switch 信息（diagnostics --list）
    try:
        log_switch_info(
            logger,
            diagnostics=str(getattr(args, "diagnostics", "") or ""),
            out_json=Path(args.log_dir) / "switches_list.json",
        )
    except Exception as e:
        logger.error("Switch 清单不完整，停止测试: %s", e)
        sys.exit(1)

    switch_port_map: Optional[SwitchPortMap] = None
    switch_serial: Optional[SwitchSerial] = None
    ser_enable = bool(getattr(args, "serial_enable", False))
    ser_port = str(getattr(args, "serial_port", "") or "").strip()
    ser_by = getattr(args, "serial_port_by_switch", None) or {}
    if ser_enable or ser_port or ser_by:
        switch_serial = SwitchSerial(
            port=ser_port,
            baud=int(getattr(args, "serial_baud", 230400) or 230400),
            timeout_s=float(getattr(args, "serial_timeout_s", 5.0) or 5.0),
            by_switch=ser_by,
            password=str(getattr(args, "serial_password", "sudo@2025") or "sudo@2025"),
            logger=logger,
            auto=True,
        )
        logger.info(
            "已启用 Switch UART（LTSSM 优先串口）: port=%s baud=%s timeout=%ss "
            "by_switch_id预置=%s；将自动识别 tty↔Switch ID；"
            "lt_his station=port all 的 Stn，id=port%%mod+1（mod 按站间距 4/8）",
            ser_port or "auto",
            getattr(args, "serial_baud", 230400),
            getattr(args, "serial_timeout_s", 5.0),
            ser_by or {},
        )
    # Port↔BDF 依赖带内 MEP（diagnostics --list / port all）。
    # UART 与 MEP 共存：建图后保留 MEP；LTSSM 优先串口，失败可回退带内。
    if bool(getattr(args, "ltssm_on_fail", True)) or switch_serial is not None:
        try:
            diag_path = find_diagnostics(str(getattr(args, "diagnostics", "") or ""))
            if switch_serial is not None:
                logger.info(
                    "UART+MEP 共存：开跑前需带内 MEP 建 Port↔BDF；测试中平常保留 MEP；"
                    "仅 USP SBR/Link Disable 前临时卸 MEP（防 I/O 异常）；"
                    "LTSSM 优先串口、失败可回退带内"
                )
            map_json = Path(args.log_dir) / "port_bdf.json"
            preset = str(getattr(args, "port_bdf_json", "") or "").strip()
            if not preset:
                preset = str(os.environ.get("PORT_BDF_JSON") or "").strip()
            if not preset:
                try:
                    from comm.port_bdf_snapshot import find_port_bdf_for_reuse
                    preset = find_port_bdf_for_reuse(
                        str(Path(args.log_dir) / "port_bdf.json"),
                    ) or ""
                except Exception:
                    preset = ""
            switch_port_map = None
            if preset and os.path.isfile(preset):
                try:
                    logger.info("复用当次 Port↔BDF: %s", preset)
                    switch_port_map = SwitchPortMap.load(preset, diagnostics=str(diag_path))
                    try:
                        from comm.port_bdf_snapshot import load_port_bdf, port_bdf_matches_live
                        payload = load_port_bdf(preset)
                    except Exception:
                        payload = None
                    if payload is not None and not port_bdf_matches_live(payload):
                        logger.warning(
                            "port_bdf.json 中的 BDF 已不在现场 lspci，改为现场重建: %s",
                            preset,
                        )
                        switch_port_map = None
                    elif payload is not None:
                        try:
                            from comm.switch_list_guard import (
                                live_switch_mep_bdfs, maps_mismatch_reason, switch_list_gap,
                            )
                            gap = switch_list_gap(
                                payload.get("switches") or [], live_switch_mep_bdfs(),
                            )
                            mismatch = maps_mismatch_reason(
                                payload.get("switches") or [], payload.get("maps") or [],
                            )
                        except Exception as e:
                            logger.warning(
                                "port_bdf.json 无法核对现场 Switch，改为现场重建: %s",
                                e,
                            )
                            gap = "check failed"
                            mismatch = ""
                        if gap or mismatch:
                            logger.warning(
                                "port_bdf.json 与现场 Switch 不一致，改为现场重建: %s %s",
                                gap, mismatch,
                            )
                            switch_port_map = None
                    else:
                        switch_port_map.write_json(map_json)
                        logger.info("Port↔BDF 映射已写入: %s", map_json)
                except Exception as e:
                    logger.warning("复用 port_bdf.json 失败，改为现场重建: %s", e)
                    switch_port_map = None
            if switch_port_map is None:
                logger.info("发现 diagnostics: %s，构建 Switch Port↔BDF 映射…", diag_path)
                switch_port_map = SwitchPortMap.build(str(diag_path))
                switch_port_map.write_json(map_json)
                n_ports = sum(len(m.get("ports") or []) for m in (switch_port_map.maps or []))
                n_ok = sum(
                    1
                    for m in (switch_port_map.maps or [])
                    for p in (m.get("ports") or [])
                    if p.get("bdf")
                )
                logger.info(
                    "Port↔BDF 映射已写入: %s (ports=%s matched_bdf=%s)",
                    map_json, n_ports, n_ok,
                )
                if n_ports == 0:
                    raise RuntimeError(
                        "Port↔BDF 映射 ports=0（diagnostics=%s 的 port all 无有效行；"
                        "常见原因：工具包不支持当前 project，如 20261202 对 SD85104）。"
                        "请换 lab_config diagnostics_tools 或检查 diagnostics 输出。"
                        % diag_path
                    )
            if switch_serial is not None:
                try:
                    # 同 boot 已有 uart_map → 复用；否则 diagnostics -uart … devinfo
                    mapped = switch_serial.resolve_map(
                        diag_path,
                        uart_map_json=str(
                            getattr(args, "uart_map_json", "") or ""
                        ).strip() or str(os.environ.get("UART_MAP_JSON") or "").strip() or None,
                    )
                    uart_json = Path(args.log_dir) / "uart_switch_map.json"
                    payload = getattr(switch_serial, "uart_payload", None) or {
                        "by_switch_id": {str(k): v for k, v in mapped.items()},
                    }
                    uart_json.write_text(
                        __import__("json").dumps(payload, indent=2, ensure_ascii=False)
                        + "\n",
                        encoding="utf-8",
                    )
                    # Also drop uart_map.json so later same-boot steps can find it.
                    try:
                        from comm.uart_map_snapshot import save_uart_map, publish_uart_map
                        saved = save_uart_map(payload, str(args.log_dir), logger=logger)
                        wf = str(os.environ.get("WORKFLOW_RUN_DIR") or "").strip()
                        if saved and wf:
                            publish_uart_map(saved, wf, logger=logger)
                    except Exception as e:
                        logger.warning("uart_map snapshot save skipped: %s", e)
                    logger.info(
                        "UART↔Switch 映射已写入: %s by_sid=%s ports=%s",
                        uart_json, mapped,
                        getattr(switch_serial, "mapped_ports", lambda: [])(),
                    )
                except Exception as e:
                    logger.warning("UART 自动识别失败: %s", e)
                switch_port_map.set_serial(switch_serial)
        except FileNotFoundError as e:
            if switch_serial is not None:
                logger.error("UART 模式需要 diagnostics 建 Port 映射，但未找到工具: %s", e)
                sys.exit(1)
            logger.warning("未找到 diagnostics，跳过 LTSSM/Port 映射: %s", e)
        except Exception as e:
            if switch_serial is not None:
                logger.error(
                    "UART 模式开跑前带内 Port↔BDF 映射失败（请先保证 MEP nvme live / "
                    "diagnostics --list 正常）: %s",
                    e,
                )
                sys.exit(1)
            logger.warning("构建 Port↔BDF 映射失败(忽略，测试继续): %s", e)
            switch_port_map = None
    if switch_port_map is not None:
        try:
            from comm.switch_list_guard import (
                live_switch_mep_bdfs, maps_mismatch_reason, switch_list_gap,
            )
            gap = switch_list_gap(
                switch_port_map.switches or [], live_switch_mep_bdfs(),
            )
            mismatch = maps_mismatch_reason(
                switch_port_map.switches or [], switch_port_map.maps or [],
            )
        except Exception as e:
            logger.error("Switch 清单核对失败，停止测试: %s", e)
            sys.exit(1)
        if gap or mismatch:
            logger.error(
                "Switch 清单与 Port 映射不一致，停止测试: %s %s",
                gap, mismatch,
            )
            sys.exit(1)

    port_type_map = {'DSP': PortType.DSP, 'USP': PortType.USP, 'EP': PortType.EP}

    cli_devices = cli_device_args()
    if cli_devices:
        devices = _expand_device_args(cli_devices)
        if bool(getattr(args, "auto_devices", False)) or bool(getattr(args, "auto_usp", False)):
            logger.info(
                "命令行已指定 -d，按指定设备执行: %s；忽略 --auto-devices/--auto-usp",
                devices,
            )
        else:
            logger.info("按命令行指定设备执行: %s", devices)
        want_dsp = False
        want_usp = False
    else:
        devices = _expand_device_args(args.device or [])
        want_dsp = bool(getattr(args, "auto_devices", False))
        want_usp = bool(getattr(args, "auto_usp", False))
    switch_vendor = str(getattr(args, "switch_vendor_id", "205e") or "205e")
    switch_device = str(getattr(args, "switch_device_id", "") or "")
    if want_dsp or want_usp:
        auto_list, n_dsp, n_usp = _auto_detect_switch_dsp_devices(
            logger=logger,
            stop_event=stop_event,
            vendor_id=switch_vendor,
            device_id=switch_device,
            include_dsp=want_dsp,
            include_usp=want_usp,
        )
        if want_dsp:
            min_cnt = int(getattr(args, "min_auto_dsp", 1) or 1)
            if n_dsp < min_cnt:
                logger.error(
                    "--auto-devices 自动发现 DSP 数量不足: found=%s required>=%s (usp=%s)",
                    n_dsp, min_cnt, n_usp,
                )
                sys.exit(1)
        if not auto_list:
            logger.error(
                "自动发现未得到任何端口: auto_devices=%s auto_usp=%s dsp=%s usp=%s",
                int(want_dsp), int(want_usp), n_dsp, n_usp,
            )
            sys.exit(1)
        devices = list(dict.fromkeys(auto_list))
        if config_path_for_update is not None and config_path_for_update.exists():
            if config_path_for_update.suffix.lower() == ".json":
                _update_json_config_devices(config_path_for_update, devices, logger)
            else:
                logger.warning("配置文件非 JSON，跳过自动更新 device: %s", config_path_for_update)
        if want_dsp:
            _check_dsp_downstream_link_widths(
                logger=logger,
                stop_event=stop_event,
                dsp_bdfs=devices,
                switch_vendor_id=switch_vendor,
            )
    else:
        listed = list(devices)
        devices = drop_switch_internal_dsps(
            devices,
            logger=logger,
            stop_event=stop_event,
            vendor_id=switch_vendor,
            device_id=switch_device,
        )
        if listed and not devices:
            logger.error(
                "指定的 DSP 下游均为 Switch 虚拟功能(vendor=0x%s device=0000/0010/0020/0030)，已全部跳过",
                _strip_0x(switch_vendor),
            )
            sys.exit(1)
    if not devices:
        logger.error("错误: 未指定 device，使用 -d/--device 或通过 --config 配置 device")
        sys.exit(1)

    # 任何复位 / unbind 之前：只检查本场选定端口的宿主机链路和 Switch 口状态。
    preflight_errors = check_selected_ports(
        logger,
        devices,
        stop_event=stop_event,
        switch_port_map=switch_port_map,
    )
    if preflight_errors:
        logger.error(
            "开测前链路检查失败: %s 个端口未就绪，停止测试",
            len(preflight_errors),
        )
        sys.exit(1)

    modes: List[TestMode] = []
    if not args.all:
        if args.mode is not None:
            try:
                for token in args.mode.split(','):
                    modes.append(TestMode(int(token)))
            except ValueError:
                logger.error("错误: 无效的测试模式 %s", token)
                sys.exit(1)
        else:
            logger.error("错误: 未指定测试模式，使用 --all 或传入 mode（可通过 --config 配置 mode 或 all）")
            sys.exit(1)

    mode_list: List[TestMode]
    if args.all:
        mode_list = [
            TestMode.HOT_RESET_SBR,
            TestMode.LINK_RETRAIN,
            TestMode.LINK_DISABLE_ENABLE,
            TestMode.D3HOT_PM_L1,
            TestMode.TXEQ_REDO,
            TestMode.SPEED_CHANGE_ALL,
            TestMode.SPEED_CHANGE_MINMAX,
            TestMode.ASPM_L1_CHECK,
        ]
    else:
        mode_list = list(modes)

    testers: Dict[str, LTLoopTest] = {}
    # 并行度只由 -j 决定。Type0 不再单独串行。
    for device_bdf in devices:
        config = TestConfig(
            socket=args.socket,
            port=args.port,
            loop_count=args.count,
            device=device_bdf,
            log_dir=args.log_dir,
            port_type=port_type_map[args.port_type],
            auto_detect=args.auto_detect,
        )
        try:
            testers[device_bdf] = LTLoopTest(
                config,
                stop_event=stop_event,
                iperf_manager=iperf_mgr,
                mode2_lock=mode2_lock,
                tree_modes_serial=False,
            )
        except Exception as e:
            logger.error("创建设备 %s 测试实例失败: %s", device_bdf, e)
            sys.exit(1)

    for t in testers.values():
        t.tree_modes_serial = False
        if t.device is None:
            continue
        if switch_port_map is not None:
            t.device.set_switch_port_map(switch_port_map)
        if switch_serial is not None:
            t.device.set_prefer_uart_ltssm(True)

    # DSP 先、USP 后（手动 -d 列表 / 自动发现均保证调度顺序）
    def _device_phase_key(bdf: str) -> Tuple[int, str]:
        pt = testers[bdf].config.port_type
        if pt == PortType.DSP:
            return (0, bdf)
        if pt == PortType.USP:
            return (2, bdf)
        return (1, bdf)

    devices = sorted(devices, key=_device_phase_key)
    dsp_devices = [d for d in devices if testers[d].config.port_type == PortType.DSP]
    usp_devices = [d for d in devices if testers[d].config.port_type == PortType.USP]
    other_devices = [d for d in devices if d not in dsp_devices and d not in usp_devices]
    if dsp_devices and usp_devices:
        logger.info(
            "本场同时含 DSP(%s) 与 USP(%s)：每模式先跑完 DSP%s，再按 -j 跑 USP",
            len(dsp_devices),
            len(usp_devices),
            ("+其它%s" % len(other_devices)) if other_devices else "",
        )
    elif usp_devices:
        logger.info("本场均为 USP(%s)：并行度与 DSP 相同，由 -j/--parallel 控制", len(usp_devices))
    logger.info(
        "设备调度顺序: %s",
        [
            "%s(%s)" % (d, testers[d].config.port_type.name)
            for d in devices
        ],
    )

    logger.info("Type0/Type3：跟 -j。USP Type0 并行时各口先做完脉冲，再共用一次 pci_rescan")

    if switch_port_map is not None:
        for device_bdf in devices:
            cmd = switch_port_map.ltssm_cmd_for_bdf(device_bdf)
            info = switch_port_map.lookup(device_bdf)
            if cmd and info:
                logger.info(
                    "LTSSM 查看: bdf=%s -> switch=%s port=%s type=%s | %s",
                    device_bdf,
                    info.get("switch_index"),
                    info.get("port"),
                    info.get("type"),
                    cmd,
                )
            else:
                logger.warning("LTSSM: 未映射到 Switch Port: bdf=%s", device_bdf)

    def _dump_diag_on_failure(failed_bdfs: List[str]) -> None:
        """失败时 dump LTSSM + diagnostics fwlog cur（串口/固件日志）。"""
        if switch_port_map is None:
            return
        seen = set()
        for bdf in failed_bdfs:
            nb = _normalize_pci_bdf(bdf)
            if not nb or nb in seen:
                continue
            seen.add(nb)
            out = Path(args.log_dir) / ("ltssm_%s.txt" % _sanitize_bdf_for_name(nb))
            switch_port_map.dump_ltssm_for_bdf(nb, logger=logger, out_path=out)
        # fwlog 走带内 MEP（与 UART 共存，失败现场仍保存）
        try:
            logger.info(
                "失败现场：保存 Switch fwlog cur（./diagnostics -i N fwlog cur）-> %s",
                args.log_dir,
            )
            switch_port_map.dump_fwlog_for_failure(
                failed_bdfs=list(seen) or list(failed_bdfs),
                logger=logger,
                out_dir=Path(args.log_dir),
                which="cur",
            )
        except Exception as e:
            logger.warning("fwlog cur 保存失败(忽略): %s", e)

    # USP SBR 前置检查：对 USP 执行 Type0 SBR 需 grub 配置 pci=assign-busses
    if any(m == TestMode.HOT_RESET_SBR for m in mode_list):
        for dev_bdf, tester in testers.items():
            if tester.config.port_type != PortType.USP:
                continue
            if not tester.device._check_cmdline_assign_busses():
                logger.error(
                    "错误: 设备 %s 是 USP，执行 Type0 SBR 需要内核 cmdline 配置 pci=assign-busses，"
                    "但 /proc/cmdline 未包含 assign-busses。请先在 grub 添加 pci=assign-busses "
                    "并重启后重试（USP SBR 会复位下游 Switch/EP 树）。", dev_bdf,
                )
                sys.exit(1)
            logger.info("USP %s Type0 SBR 前置检查通过: 已配置 pci=assign-busses", dev_bdf)

    def _read_stable_link_width(dev: PCIeDevice, bdf: str, timeout_s: float = 6.0) -> int:
        end = time.time() + float(timeout_s)
        last_width = 0
        while time.time() < end:
            if stop_event.is_set():
                raise TestAborted("Stop requested")
            try:
                lnk_sta = dev.read_config(dev.PCI_LINK_STATUS, 2, bdf)
                spd, width, training, dll_active = dev._parse_lnk_sta(lnk_sta)
                if int(width) > 0:
                    last_width = int(width)
                if dev.link_up_ok(spd, int(width), training, dll_active, dev.reports_dll_active(bdf)):
                    return int(width)
            except Exception:
                pass
            time.sleep(0.2)
        return int(last_width)

    pre_link_width: Dict[str, int] = {}
    for dev_bdf, tester in testers.items():
        if tester.device is None:
            continue
        health0 = tester.check_link_state("整场测试开始前", timeout_s=8.0)
        if health0:
            logger.error("%s", health0)
            stay = tester.log_link_stay()
            if stay:
                logger.error("%s", stay)
            sys.exit(1)
        width0 = _read_stable_link_width(tester.device, dev_bdf, timeout_s=6.0)
        if width0 <= 0:
            logger.error("读取测试前 link width 失败: bdf=%s", dev_bdf)
            sys.exit(1)
        pre_link_width[dev_bdf] = int(width0)
        logger.info("测试前链路健康: bdf=%s width=x%s", dev_bdf, width0)

    pre_nic_locs: Dict[str, Tuple[str, str]] = {}
    for nbdf in nic_bdfs:
        loc = _bdf_locate_ifname_any_ns(nbdf)
        if loc is not None:
            pre_nic_locs[nbdf] = loc

    cleaned = False
    preserve_failure_site = False

    def _cleanup_environment() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        stop_event.set()

        if iperf_mgr is not None:
            try:
                iperf_mgr.shutdown()
            except Exception as e:
                logger.warning("停止 iperf 打流失败(忽略): %s", e)

        if preserve_failure_site:
            logger.warning(
                "测试异常/失败：跳过恢复最大 Gen，保留各口当前链路现场便于排查"
            )
        else:
            for dev_bdf, tester in testers.items():
                if tester is None or tester.device is None:
                    continue
                try:
                    restore_bdf = dev_bdf
                    if tester.config.port_type in (PortType.USP, PortType.EP):
                        up = tester.device.get_upstream_bdf(dev_bdf)
                        if up:
                            restore_bdf = up
                    max_gen_candidate = tester.device.get_max_supported_gen(restore_bdf, force_refresh=True)
                    if max_gen_candidate is None:
                        cap = tester.device.read_config(tester.device.PCI_LINK_CAP, 4, restore_bdf)
                        max_gen_candidate = int(cap & 0x0F)
                    max_gen = int(max_gen_candidate or 0)
                    if max_gen <= 0:
                        continue
                    try:
                        if not tester.device.set_link_speed(
                            int(max_gen), bdf=restore_bdf, ignore_stop=True,
                            allow_eq_ladder=False, best_effort=True,
                        ):
                            logger.warning("恢复最大 link speed 失败(忽略): bdf=%s gen=%s", restore_bdf, max_gen)
                    except Exception as e:
                        logger.warning("恢复最大 link speed 异常(忽略): bdf=%s err=%s", restore_bdf, e)
                except Exception as e:
                    logger.warning("恢复最大 link speed 异常(忽略): bdf=%s err=%s", dev_bdf, e)

        if nic_bdfs and not preserve_failure_site:
            for nbdf in nic_bdfs:
                try:
                    loc_now = _bdf_locate_ifname_any_ns(nbdf)
                    if loc_now is not None and loc_now[0] != "root":
                        _move_if_to_root(loc_now[0], loc_now[1])
                        loc_now = ("root", loc_now[1])
                    pre_loc = pre_nic_locs.get(nbdf)
                    if pre_loc is not None and pre_loc[0] != "root" and loc_now is not None:
                        current_ns = set(_ip_netns_list())
                        if pre_loc[0] in current_ns:
                            _move_if_to_ns(pre_loc[0], pre_loc[1])
                except Exception as e:
                    logger.warning("恢复网口到 root 失败(忽略): bdf=%s err=%s", nbdf, e)

            if not bool(getattr(args, "iperf_keep_netns", False)):
                current = set(_ip_netns_list())
                for ns in ("ns1", "ns2"):
                    if ns in current and ns not in pre_netns:
                        try:
                            _netns_delete(ns)
                            logger.info("已清理残留 netns: %s", ns)
                        except Exception as e:
                            logger.warning("清理 netns 失败(忽略): ns=%s err=%s", ns, e)

        logger.info("环境清理结束")

    def _print_summary(exit_code: int, errors: Optional[List[Tuple[str, Exception]]] = None) -> None:
        duration_s = time.time() - run_start_ts
        total_devices = len(devices)
        total_modes = len(mode_list)
        total_tests = 0
        total_success = 0
        total_failed = 0
        total_skipped = 0
        total_aborted = 0
        per_device_failed: Dict[str, int] = {}
        per_device_skipped: Dict[str, int] = {}
        per_device_aborted: Dict[str, int] = {}
        for dev_bdf, tester in testers.items():
            failed_cnt = sum(r.failed for r in (tester.results or []))
            skipped_cnt = sum(r.skipped for r in (tester.results or []))
            aborted_cnt = sum(r.aborted for r in (tester.results or []))
            per_device_failed[dev_bdf] = failed_cnt
            per_device_skipped[dev_bdf] = skipped_cnt
            per_device_aborted[dev_bdf] = aborted_cnt
            for r in (tester.results or []):
                total_tests += int(r.success) + int(r.failed) + int(r.skipped) + int(r.aborted)
                total_success += int(r.success)
                total_failed += int(r.failed)
                total_skipped += int(r.skipped)
                total_aborted += int(r.aborted)

        if exit_code == 0 and total_failed == 0 and total_skipped > 0 and total_success == 0 and total_aborted == 0:
            status = "SKIP"
        elif exit_code == 0:
            status = "PASS"
        else:
            status = "FAIL"
        summary_lines: List[str] = []
        summary_lines.append("=" * 60)
        summary_lines.append(f"LT_LOOP_TEST SUMMARY status={status} exit_code={exit_code} duration={duration_s:.1f}s")
        summary_lines.append(
            f"SUMMARY devices={total_devices} modes={total_modes} total_tests={total_tests} "
            f"success={total_success} failed={total_failed} skipped={total_skipped} "
            f"aborted={total_aborted} log_dir={args.log_dir}"
        )
        if config_path_for_update is not None:
            summary_lines.append(f"SUMMARY config={config_path_for_update}")
        if want_dsp or want_usp:
            summary_lines.append(
                f"SUMMARY auto_devices={int(want_dsp)} auto_usp={int(want_usp)} "
                f"found={len(devices)} min_required={int(getattr(args, 'min_auto_dsp', 1) or 1) if want_dsp else 0}"
            )
        failed_devs = [d for d, f in per_device_failed.items() if f > 0]
        skipped_devs = [d for d, s in per_device_skipped.items() if s > 0]
        aborted_devs = [d for d, a in per_device_aborted.items() if a > 0]
        if failed_devs:
            summary_lines.append(f"SUMMARY failed_devices={failed_devs}")
        if skipped_devs:
            summary_lines.append(f"SUMMARY skipped_devices={skipped_devs}")
        if aborted_devs:
            summary_lines.append(
                f"SUMMARY aborted_devices={aborted_devs} "
                f"(被其它口失败触发的全局 stop 中止，非本口断言失败)"
            )
        if errors:
            for dev, err in errors[:10]:
                summary_lines.append(f"SUMMARY error_device={dev} err={err}")
        summary_lines.append("=" * 60)

        log_fn = logger.info if exit_code == 0 else logger.error
        for line in summary_lines:
            log_fn("%s", line)
        try:
            summary_path = Path(args.log_dir) / "summary.log"
            summary_path.write_text("\n".join(summary_lines) + "\n", encoding="utf-8", errors="replace")
        except Exception as e:
            logger.warning("write summary.log failed: %s", e)
        try:
            result_lines = [
                f"exit_code={exit_code}",
                f"duration_s={duration_s:.1f}",
                f"devices={total_devices}",
                f"modes={total_modes}",
                f"total_tests={total_tests}",
                f"success={total_success}",
                f"failed={total_failed}",
                f"skipped={total_skipped}",
                f"aborted={total_aborted}",
                f"log_dir={args.log_dir}",
            ]
            if failed_devs:
                result_lines.append(f"failed_devices={','.join(failed_devs)}")
            if skipped_devs:
                result_lines.append(f"skipped_devices={','.join(skipped_devs)}")
            if aborted_devs:
                result_lines.append(f"aborted_devices={','.join(aborted_devs)}")
            _write_result_file(args.log_dir, status, result_lines)
        except Exception as e:
            logger.warning("write RESULT.txt failed: %s", e)

    def _restore_post_mode_state(device_bdf: str, tester: LTLoopTest) -> Optional[str]:
        if tester.device is None:
            return None

        try:
            tester.device.set_power_state("D0", device_bdf)
        except Exception:
            pass

        # - DSP:     op_bdf = 自身 (link master)，partner_bdf = sysfs 子设备 (EP)
        # - USP/EP:  op_bdf = 上游桥 (link master)，partner_bdf = 自身
        is_redirected = tester.config.port_type in (PortType.USP, PortType.EP)
        op_bdf = tester.device.bdf
        partner_bdf: Optional[str] = None
        if is_redirected:
            op_bdf = tester.device.get_upstream_bdf(tester.device.bdf)
            if not op_bdf:
                return f"未找到 {tester.config.port_type.name} 上游端口，无法恢复链路状态"
            partner_bdf = tester.device.bdf
            tester.logger.info(
                "restore_post_mode: 设备 %s 是 %s，链路恢复经上游 %s 执行 (本端同步)",
                device_bdf, tester.config.port_type.name, op_bdf,
            )
        else:
            try:
                partner_bdf = tester.device.get_link_partner_bdf(tester.device.bdf)
            except Exception:
                partner_bdf = None

        try:
            ps = tester.device.get_power_state(op_bdf)
            if ps is not None and int(ps) != 0:
                tester.logger.warning(
                    "restore: bdf=%s 残留 PowerState=%s (非 D0)，强制回 D0", op_bdf, ps,
                )
                tester.device.set_power_state("D0", op_bdf)
                if partner_bdf is not None:
                    try:
                        tester.device.set_power_state("D0", partner_bdf)
                    except Exception:
                        pass
        except Exception as e:
            tester.logger.warning("restore: 强制 D0 失败(忽略): bdf=%s err=%s", op_bdf, e)

        try:
            lnk_ctl = tester.device.read_config(tester.device.PCI_LINK_CONTROL, 2, op_bdf)
            if (lnk_ctl & 0x0003) != 0:
                tester.logger.warning(
                    "restore: bdf=%s 残留 ASPM=0b%02b，强制关闭 L0s/L1", op_bdf, (lnk_ctl & 0x3),
                )
                tester.device.aspm_control(l0s=False, l1=False, bdf=op_bdf)
                if partner_bdf is not None:
                    try:
                        tester.device.aspm_control(l0s=False, l1=False, bdf=partner_bdf)
                    except Exception:
                        pass
        except Exception as e:
            tester.logger.warning("restore: 关 ASPM 失败(忽略): bdf=%s err=%s", op_bdf, e)

        max_gen_candidate = tester.device.get_max_supported_gen(op_bdf, force_refresh=True)
        if max_gen_candidate is None:
            max_gen_candidate = int(getattr(tester.device.capabilities, "max_link_speed", 0) or 0)
        max_gen = int(max_gen_candidate)
        if max_gen > 0:
            tester.logger.info(
                "restore_post_mode: 恢复最大 Gen 目标=Gen%s (best-effort，不检查 Current; "
                "min(DSP,EP,实测); 设备 DSP Cap=Gen%s)",
                max_gen, getattr(tester.device.capabilities, "max_link_speed", "?"),
            )
            try:
                ok = tester.device.set_link_speed(
                    max_gen, bdf=op_bdf, ignore_stop=True,
                    allow_eq_ladder=False, best_effort=True,
                )
                if not ok:
                    tester.logger.warning(
                        "restore_post_mode: 恢复最大 Gen 未成功(忽略): bdf=%s gen=%s",
                        op_bdf, max_gen,
                    )
            except Exception as e:
                tester.logger.warning(
                    "restore_post_mode: 恢复最大 Gen 异常(忽略): bdf=%s err=%s", op_bdf, e,
                )
        else:
            tester.logger.warning("无法获取 max_link_speed，跳过恢复最大 Gen: bdf=%s", device_bdf)

        base_width = int(pre_link_width.get(device_bdf, 0) or 0)
        if base_width > 0:
            width_after = _read_stable_link_width(tester.device, device_bdf, timeout_s=6.0)
            if int(width_after) <= 0:
                return "无法读取测试后 link width"
            if int(width_after) < int(base_width):
                return f"link width 掉 lane: x{base_width}->x{width_after}"
        health = tester.check_link_state("模式恢复后", min_width=base_width, timeout_s=6.0)
        if health:
            return health
        return None

    def run_one_mode_for_device(device_bdf: str, tester: LTLoopTest, m: TestMode) -> None:
        nonlocal preserve_failure_site
        if stop_event.is_set():
            raise TestAborted("Stop requested")
        r = tester.run_test(m)
        if r.failed > 0:
            preserve_failure_site = True
            stop_event.set()
            _dump_diag_on_failure([device_bdf])
            report_path = tester.generate_report()
            raise RuntimeError(
                f"设备 {device_bdf} 测试失败: {r.mode_name} failed={r.failed}/{r.total} "
                f"errors={r.errors[:3]} (报告: {report_path})"
            )
        if r.aborted > 0:
            # 被其它口 stop，不算本口失败。每口只在 device.log 留一行，不再往控制台重复长说明。
            return
        # 仅本模式成功时才拉回最大 Gen；失败路径不进这里，避免冲掉现场
        restore_failed = _restore_post_mode_state(device_bdf, tester)
        if restore_failed:
            # width/链路健康等非 Gen 恢复问题仍计 failed
            preserve_failure_site = True
            r.failed = int(r.failed) + 1
            r.total = int(r.success) + int(r.failed) + int(r.skipped) + int(r.aborted)
            err_msg = f"post-mode restore 失败: {restore_failed}"
            r.errors.append(err_msg)
            tester.logger.error(
                "测试完成: %s [FAIL] (循环 success=%s，但 %s)",
                r.mode_name, r.success, err_msg,
            )
            stay = tester.log_link_stay()
            if stay:
                r.errors.append(stay)
            stop_event.set()
            _dump_diag_on_failure([device_bdf])
            report_path = tester.generate_report()
            raise RuntimeError(
                f"设备 {device_bdf} 模式 {r.mode_name} 完成后恢复检查失败: {restore_failed} (报告: {report_path})"
            )

    suite_exit = 0
    suite_errors: Optional[List[Tuple[str, Exception]]] = None
    executor: Optional[ThreadPoolExecutor] = None
    try:
        jobs = args.jobs if args.jobs and args.jobs > 0 else len(devices)
        jobs = max(1, min(jobs, len(devices)))
        logger.info(
            "开始执行: modes=%s devices=%s workers=%s (%s)",
            [m.value for m in mode_list],
            len(devices),
            jobs,
            "串行" if jobs <= 1 else "并行",
        )
        # 切速相关模式前统一锁频（需 nvidia 仍绑定）。
        # 仅当 mode 含 Type0/2/3（SBR / LinkDisable / D3hot）才关 autoprobe + 整场 unbind EP；
        # 只跑 Retrain/TxEq/切速/ASPM 时保持驱动绑定。整场 unbind 始终保留 MEP（与 UART 共存）。
        need_suite_unbind = any(
            m in (
                TestMode.HOT_RESET_SBR,
                TestMode.LINK_DISABLE_ENABLE,
                TestMode.D3HOT_PM_L1,
            )
            for m in mode_list
        )
        try:
            any_dev = next(iter(testers.values()), None)
            if any_dev is not None and getattr(any_dev, "device", None) is not None:
                logger.info("整场测试开始：统一锁定 GPU 时钟（抗 L20 powersave）")
                any_dev.device.lock_nvidia_perf_for_suite()
                if need_suite_unbind:
                    logger.info("整场测试开始：关闭 PCI drivers_autoprobe（rescan 不自动 bind）")
                    any_dev.device.disable_pci_drivers_autoprobe_for_suite()
                    logger.info("整场测试开始：unbind 外设 EP（保留 MEP；含 Type0/2/3）")
                    any_dev.device.unbind_suite_endpoint_drivers(list(devices))
                else:
                    logger.info(
                        "整场测试开始：mode=%s 不含 Type0/2/3，跳过 autoprobe 关闭与 EP unbind（保持驱动绑定）",
                        [m.value for m in mode_list],
                    )
        except Exception as e:
            if need_suite_unbind:
                logger.error("整场 autoprobe/unbind/driver_override 失败，停止测试: %s", e)
                sys.exit(1)
            logger.warning("整场锁频失败(忽略): %s", e)

        # AER CE 基线：宿主机 aer_dev_correctable + 串口 aer all（仅提示，不作判定）
        aer_prev = None
        try:
            logger.info("测试前采集 AER CE 基线（宿主机 + 串口 aer all）…")
            aer_prev = aer_take_snapshot(
                list(devices),
                serial=switch_serial,
                testers=testers,
                tag="baseline_pre_suite",
            )
            p = aer_save_snapshot(args.log_dir, aer_prev, "00_baseline_pre_suite.json")
            n_host = len(aer_prev.get("host") or {})
            n_uart = len(aer_prev.get("uart") or {})
            logger.info(
                "AER CE 基线已保存: %s (host_bdfs=%s uart_ttys=%s)",
                p, n_host, n_uart,
            )
        except Exception as e:
            logger.error("AER CE 基线采集失败: %s", e)
            suite_exit = 1
            aer_prev = None

        executor = ThreadPoolExecutor(max_workers=jobs)
        try:
            def _stop_suite(code: int, errors: Optional[List[Tuple[str, Exception]]] = None) -> None:
                nonlocal suite_exit, suite_errors
                if suite_exit == 0:
                    suite_exit = int(code)
                if errors and not suite_errors:
                    suite_errors = errors

            def _run_device_batch(
                batch: List[str],
                mode: TestMode,
                phase: str,
                *,
                force_serial: bool = False,
            ) -> None:
                nonlocal preserve_failure_site
                if not batch or suite_exit:
                    return
                if stop_event.is_set() or user_interrupt:
                    _stop_suite(130 if user_interrupt else 1, [("unknown", TestAborted("Stop requested"))])
                    return
                serial = bool(force_serial)
                if mode == TestMode.HOT_RESET_SBR and phase == "USP":
                    # 并行：本批 USP 先各自做完 SBR 和「rescan 前 EP 不可读」，再共用一次 pci_rescan
                    wave_n = 1 if serial or jobs <= 1 else len(batch)
                    PCIeDevice.begin_usp_sbr_wave(wave_n)
                    logger.info(
                        "Type0 USP 本波人数=%s（%s）；脉冲完成后共用一次 pci_rescan",
                        wave_n,
                        "串行各口自己 rescan" if wave_n <= 1 else "并行汇合后只 rescan 一次",
                    )
                logger.info(
                    "模式 %s %s阶段: devices=%s (%s)",
                    mode.value,
                    phase,
                    batch,
                    "强制串行" if serial else ("串行" if jobs <= 1 else "并行"),
                )

                def _mode_wait_s(cur_mode: TestMode) -> float:
                    raw = getattr(args, "count", None)
                    if raw is None:
                        loops = 100 if cur_mode in (
                            TestMode.SPEED_CHANGE_ALL, TestMode.SPEED_CHANGE_MINMAX,
                        ) else 10
                    else:
                        loops = max(1, int(raw))
                    # 每轮含复位和恢复。必须有上限，避免 worker 卡在内核时套件死等。
                    return max(900.0, float(loops) * 180.0)

                def _consume_one(dev: str, fut, timeout_s: Optional[float] = None) -> Optional[Tuple[str, Exception]]:
                    """等这个 device 的模式跑完。超时返回失败，不再一直等到 stop。"""
                    deadline = None if timeout_s is None else time.time() + float(timeout_s)
                    while True:
                        wait_s = 0.5
                        if deadline is not None:
                            remain = deadline - time.time()
                            if remain <= 0:
                                logger.error(
                                    "设备 %s 模式 %s 等待结果超时 (>%.0fs)",
                                    dev, mode.value, float(timeout_s),
                                )
                                return (dev, TimeoutError("wait result timeout"))
                            wait_s = min(wait_s, remain)
                        try:
                            fut.result(timeout=wait_s)
                            logger.info("设备 %s 模式 %s 完成", dev, mode.value)
                            return None
                        except (TimeoutError, FuturesTimeoutError):
                            # Python 3.10: fut.result(timeout) raises
                            # concurrent.futures.TimeoutError, which is not
                            # builtins.TimeoutError. Treat both as a poll slice.
                            continue
                        except (TestAborted, CancelledError) as e:
                            logger.info("设备 %s 已停止: %s", dev, e)
                            if mode == TestMode.HOT_RESET_SBR and phase == "USP":
                                PCIeDevice._usp_sbr_leave_wave()
                            return None
                        except Exception as e:
                            logger.error("设备 %s 模式 %s 异常: %s", dev, mode.value, e)
                            return (dev, e)

                errors: List[Tuple[str, Exception]] = []
                if serial:
                    for dev in batch:
                        if stop_event.is_set() or user_interrupt:
                            break
                        fut = executor.submit(run_one_mode_for_device, dev, testers[dev], mode)
                        err = _consume_one(dev, fut, timeout_s=_mode_wait_s(mode))
                        if err is not None:
                            errors.append(err)
                            stop_event.set()
                            break
                else:
                    futures = {
                        executor.submit(run_one_mode_for_device, dev, testers[dev], mode): dev
                        for dev in batch
                    }
                    pending = set(futures)
                    batch_deadline = time.time() + _mode_wait_s(mode)
                    while pending:
                        if stop_event.is_set() or user_interrupt:
                            for fut in list(pending):
                                fut.cancel()
                        remain = batch_deadline - time.time()
                        if remain <= 0:
                            for fut in list(pending):
                                dev = futures[fut]
                                logger.error(
                                    "设备 %s 模式 %s 等待结果超时 (>%.0fs)",
                                    dev, mode.value, _mode_wait_s(mode),
                                )
                                errors.append((dev, TimeoutError("wait result timeout")))
                                fut.cancel()
                            stop_event.set()
                            break
                        done, pending = _futures_wait(
                            pending, timeout=min(0.5, remain), return_when=FIRST_COMPLETED,
                        )
                        if not done:
                            continue
                        for fut in done:
                            dev = futures[fut]
                            err = _consume_one(dev, fut, timeout_s=_mode_wait_s(mode))
                            if err is not None:
                                errors.append(err)
                                stop_event.set()
                                for other_fut in pending:
                                    other_fut.cancel()

                if errors:
                    preserve_failure_site = True
                    logger.error("模式 %s 存在失败设备: %s", mode.value, [d for d, _ in errors])
                    _dump_diag_on_failure([d for d, _ in errors])
                    _stop_suite(1, errors)

            for m in mode_list:
                if suite_exit or stop_event.is_set() or user_interrupt:
                    if suite_exit == 0:
                        _stop_suite(130 if user_interrupt else 1, [("unknown", TestAborted("Stop requested"))])
                    break
                logger.info("%s", "=" * 60)
                logger.info("开始执行模式 %s: %s", m.value, LTLoopTest.MODE_NAMES[m])

                # 同模式内：先 DSP(+其它)，全部完成后再 USP。两个阶段的并行度都跟 -j。
                pre_usp = list(dsp_devices) + list(other_devices)
                if pre_usp and usp_devices:
                    _run_device_batch(pre_usp, m, "DSP")
                    if suite_exit:
                        break
                    logger.info("模式 %s: DSP 阶段完成，开始 USP 阶段（并行度跟 -j）", m.value)
                    _run_device_batch(usp_devices, m, "USP")
                elif usp_devices and not pre_usp:
                    _run_device_batch(usp_devices, m, "USP")
                else:
                    _run_device_batch(devices, m, "DSP")
                if suite_exit:
                    break

                if m == TestMode.LINK_DISABLE_ENABLE and nic_bdfs:
                    logger.info("模式2 全部设备完成，开始重载网卡驱动...")
                    for nbdf in nic_bdfs:
                        if stop_event.is_set() or suite_exit:
                            break
                        if not _reload_pci_driver(nbdf, logger, stop_event=stop_event):
                            logger.warning("网卡驱动重载失败(不作为失败依据): %s", nbdf)

                # 每个 Type 测完：对比 AER CE，有新增只提示/落盘，不作判定
                try:
                    tag = "after_type%s" % int(m.value)
                    aer_now = aer_take_snapshot(
                        list(devices),
                        serial=switch_serial,
                        testers=testers,
                        tag=tag,
                    )
                    aer_save_snapshot(
                        args.log_dir, aer_now,
                        "%02d_%s.json" % (int(m.value) + 1, tag),
                    )
                    if aer_prev is not None:
                        diff = aer_compare_snapshots(aer_prev, aer_now)
                        diff["mode"] = int(m.value)
                        diff["mode_name"] = LTLoopTest.MODE_NAMES.get(m, str(m))
                        aer_log_compare(
                            logger,
                            "Type%s %s" % (int(m.value), LTLoopTest.MODE_NAMES.get(m, "")),
                            diff,
                        )
                        aer_append_diff(args.log_dir, diff)
                        if diff.get("host_uncomparable"):
                            logger.error(
                                "Type%s 后 AER CE 计数不可比较，本轮不能判定",
                                int(m.value),
                            )
                            if suite_exit == 0:
                                suite_exit = 1
                    elif suite_exit == 0:
                        logger.error("Type%s 前没有 AER CE 基线，本轮不能判定", int(m.value))
                        suite_exit = 1
                    aer_prev = aer_now
                except Exception as e:
                    logger.error("Type%s 后 AER CE 对比失败: %s", int(m.value), e)
                    if suite_exit == 0:
                        suite_exit = 1

                end = time.time() + 2.0
                while time.time() < end:
                    if suite_exit or stop_event.is_set() or user_interrupt:
                        if suite_exit == 0:
                            _stop_suite(130 if user_interrupt else 1, [("unknown", TestAborted("Stop requested"))])
                        break
                    time.sleep(0.2)
                if suite_exit:
                    break

        finally:
            # 超时后 worker 仍可能卡在内核；收尾不能无限等 join。
            workers_stuck = not shutdown_executor_bounded(
                executor,
                logger,
                timeout_s=0.0 if user_interrupt else 30.0,
            )
            if workers_stuck and suite_exit == 0:
                suite_exit = 1

        if not suite_exit:
            for dev, tester in testers.items():
                report_path = tester.generate_report()
                logger.info("设备 %s 测试完成，报告: %s", dev, report_path)

    except KeyboardInterrupt:
        user_interrupt = True
        preserve_failure_site = True
        logger.info("测试被用户中断")
        stop_event.set()
        if suite_exit == 0:
            suite_exit = 130
    except Exception as e:
        preserve_failure_site = True
        logger.error("测试异常: %s", e)
        stop_event.set()
        if suite_exit == 0:
            suite_exit = 1
            suite_errors = [("unknown", e)]
    finally:
        # 先做 cleanup 内的链路 restore（仍持锁），再解除锁频，减少 L20 掉 Gen1 噪声
        try:
            _cleanup_environment()
        except Exception as e:
            try:
                logger.warning("cleanup 异常(忽略): %s", e)
            except Exception:
                pass
        try:
            _testers = locals().get("testers") or {}
            any_dev = next(iter(_testers.values()), None)
            if any_dev is not None and getattr(any_dev, "device", None) is not None:
                logger.info("全部测试项目结束：解除 GPU 锁频")
                any_dev.device.unlock_nvidia_perf_after_suite()
        except Exception as e:
            try:
                logger.warning("解除 GPU 锁频失败(忽略): %s", e)
            except Exception:
                pass
        try:
            logger.info("全部测试项目结束：恢复 PCI drivers_autoprobe")
            PCIeDevice.restore_pci_drivers_autoprobe_after_suite(logger)
        except Exception as e:
            try:
                logger.warning("恢复 drivers_autoprobe 失败(忽略): %s", e)
            except Exception:
                pass
        try:
            logger.info("全部测试项目结束：清除 driver_override")
            PCIeDevice.clear_all_driver_autobind_blocks(logger)
        except Exception as e:
            try:
                logger.warning("清除 driver_override 失败(忽略): %s", e)
            except Exception:
                pass
        try:
            _print_summary(suite_exit, errors=suite_errors)
        except Exception as e:
            try:
                logger.warning("打印汇总失败(忽略): %s", e)
            except Exception:
                pass
        # Ctrl+C：汇总打完后立即强制退出，不等卡在 setpci/sysfs 的 worker
        if user_interrupt:
            logger.warning("用户中断：清理完成，强制退出")
            os._exit(130)
        # 非 daemon worker 仍活着时，sys.exit 仍会在进程退出阶段死等。
        if locals().get("workers_stuck"):
            logger.warning("LT worker 未退出：汇总已写出，强制结束进程")
            os._exit(suite_exit or 1)
        if suite_exit:
            sys.exit(suite_exit)


if __name__ == '__main__':
    main()
