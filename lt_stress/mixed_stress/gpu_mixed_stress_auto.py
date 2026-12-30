#!/usr/bin/env python3
import argparse
import os
import signal
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Set

from core.ms_types import (
    RuntimeConfig,
    StopState,
    _build_parser,
    _extract_nccl_gpu_count,
    _sync_nccl_cmd_gpu_count,
    _detect_gpu_count,
    _nvidia_smi_gpus,
    _parse_nccl_random_gpus,
    _gpu_index_pool,
)
from core.ms_utils import (
    _setup_logger,
    _child_logger,
    _now_ts,
    _run_cmd,
    _validate_cmd_exists,
    _ipmi_sel_list,
    _ipmi_sel_clear,
    _ipmi_sel_monitor_loop,
    _dump_dmesg,
    _nvidia_smi_sample,
    _sleep_with_stop,
    _wait_nvidia_smi_ready,
    _load_config_file,
    _normalize_config_key,
    _validate_enabled_cmds,
    _write_dmesg_marker,
    _dmesg_find_match,
    _split_patterns,
    _terminate_process,
    _read_stream_lines,
    _ipmi_sel_lines,
    _make_session_log_dir,
    _session_tag,
    _write_result_file,
)
from core.ms_runners import (
    _killer_loop,
    _dmesg_follow_loop,
    _stress_loop,
    _scenario_loop,
    _run_diagnostics_once,
    _collect_and_log_switch_info,
    _prepare_gpu_burn_workdir,
    _extract_diagnostics_tool,
)


def _load_temp_monitor_cls():
    """Load multi_stress TempMonitor without clobbering mixed_stress.core."""
    import importlib
    import importlib.util

    multi_core = Path(__file__).resolve().parent.parent / "multi_stress" / "core"
    pkg = "lt_multi_stress_core"
    if pkg not in sys.modules:
        init = multi_core / "__init__.py"
        spec = importlib.util.spec_from_file_location(
            pkg,
            init,
            submodule_search_locations=[str(multi_core)],
        )
        if spec is None or spec.loader is None:
            raise ImportError("cannot load %s" % multi_core)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[pkg] = mod
        spec.loader.exec_module(mod)
    return importlib.import_module(pkg + ".temp_monitor").TempMonitor


def _shared_diag_zip() -> Path:
    """comm/tools zip named by lab_config diagnostics_tools."""
    here = Path(__file__).resolve()
    for base in (here.parents[2], here.parents[1]):
        text = str(base)
        if text not in sys.path:
            sys.path.insert(0, text)
    try:
        from lt_stress.diag_resolve import diagnostics_zip_candidates
    except Exception:
        from diag_resolve import diagnostics_zip_candidates  # type: ignore
    found = diagnostics_zip_candidates()
    return found[0] if found else Path()


def main() -> int:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", default="")
    pre_args, _ = pre.parse_known_args()

    parser = _build_parser()
    config_has_gpu_count = False
    if pre_args.config:
        config_path = Path(pre_args.config)
        try:
            cfg_data = _load_config_file(config_path)
        except Exception as e:
            print(f"[ERROR] 配置文件加载失败: {config_path} err={e}", file=sys.stderr)
            return 1

        known = {a.dest for a in parser._actions if getattr(a, "dest", None)}
        filtered = {}
        for k, v in cfg_data.items():
            nk = _normalize_config_key(str(k))
            if nk == "gpu_count":
                config_has_gpu_count = True
            if nk in known:
                filtered[nk] = v
        parser.set_defaults(**filtered)

    args = parser.parse_args()
    if "--iperf" in sys.argv:
        print("mixed 套件已去掉内部打流，忽略 --iperf", file=sys.stderr)
    workdir = Path(args.workdir).resolve()
    press_script = (workdir / args.press).resolve() if not os.path.isabs(args.press) else Path(args.press).resolve()
    iperf_script = (workdir / args.iperf_script).resolve() if not os.path.isabs(args.iperf_script) else Path(args.iperf_script).resolve()
    diag_zip_arg = str(getattr(args, "diag_zip", "") or "").strip()
    if diag_zip_arg:
        diag_zip_path = (
            (workdir / diag_zip_arg).resolve()
            if not os.path.isabs(diag_zip_arg)
            else Path(diag_zip_arg).resolve()
        )
    else:
        # Prefer env DIAG_HOME; zip fallback is the shared comm/tools package
        diag_zip_path = _shared_diag_zip()
    crosslink_spec = str(getattr(args, "crosslink", "") or "").strip()
    diag_cs_cfg_arg = str(getattr(args, "diag_cs_config", "") or "").strip()
    diag_cs_config: Optional[Path] = None
    if diag_cs_cfg_arg:
        diag_cs_config = (workdir / diag_cs_cfg_arg).resolve() if (not os.path.isabs(diag_cs_cfg_arg)) else Path(diag_cs_cfg_arg).resolve()
        if not crosslink_spec:
            crosslink_spec = str(diag_cs_config)
    # 显式 --crosslink / --diag-cs-config 时自动打开 diagnostics 一次，避免静默忽略
    diag_profile_val = int(getattr(args, "diag_profile", 0) or 0)
    if crosslink_spec and diag_profile_val != 1:
        diag_profile_val = 1
        setattr(args, "diag_profile", 1)

    if args.only_kill and args.no_kill:
        print("[ERROR] --only-kill 与 --no-kill 不能同时使用", file=sys.stderr)
        return 1

    stop_on_drop = bool(getattr(args, "stop_on_drop", True))

    # 提前判定 killer，用于会话目录 tag（scenario vs scenario_kill）
    enable_killer_preview = False
    if args.only_kill:
        enable_killer_preview = True
    elif args.plan == "scenario":
        enable_killer_preview = bool(getattr(args, "kill_in_scenario", False)) and (not args.no_kill)
    else:
        enable_killer_preview = not args.no_kill

    log_base_arg = str(getattr(args, "log_dir", "") or "")
    if log_base_arg:
        log_base_dir = (workdir / log_base_arg).resolve() if not os.path.isabs(log_base_arg) else Path(log_base_arg).resolve()
    else:
        log_base_dir = workdir / "logs"
    tag = _session_tag(
        plan=str(getattr(args, "plan", "random") or "random"),
        only_kill=bool(args.only_kill),
        enable_killer=enable_killer_preview,
        kill_in_scenario=bool(getattr(args, "kill_in_scenario", False)),
    )
    log_dir = _make_session_log_dir(log_base_dir, tag=tag)
    control_dir = log_dir / "control"
    events_dir = log_dir / "events"
    root_logger = _setup_logger(log_dir)
    press_logger = _child_logger(root_logger, "press", control_dir / "press.log")
    killer_logger = _child_logger(root_logger, "killer", control_dir / "killer.log")
    monitor_logger = _child_logger(root_logger, "monitor", control_dir / "monitor.log")
    dmesg_logger = _child_logger(root_logger, "dmesg", control_dir / "dmesg_follow.log")
    ipmi_logger = _child_logger(root_logger, "ipmi", control_dir / "ipmi_sel.log")
    root_logger.info("日志会话目录: %s", log_dir)
    root_logger.info("目录结构: RESULT.txt / control/ / phases/ / events/")
    run_start_ts = time.time()

    cli_has_gpu_count = any(a == "--gpu-count" or a.startswith("--gpu-count=") for a in sys.argv[1:])
    extracted = _extract_nccl_gpu_count(str(getattr(args, "nccl_cmd", "") or ""))
    desired_gpu_count: Optional[int] = None
    if cli_has_gpu_count:
        desired_gpu_count = int(getattr(args, "gpu_count", 8) or 8)
    elif config_has_gpu_count:
        desired_gpu_count = int(getattr(args, "gpu_count", 8) or 8)
    elif extracted is not None:
        desired_gpu_count = int(extracted)
    else:
        detected = _detect_gpu_count(root_logger)
        if detected is not None:
            desired_gpu_count = int(detected)
        else:
            desired_gpu_count = int(getattr(args, "gpu_count", 8) or 8)

    if desired_gpu_count is not None:
        if (extracted is not None) and (int(getattr(args, "gpu_count", 8) or 8) != int(desired_gpu_count)):
            root_logger.warning(
                "gpu_count 与 nccl_cmd(-g) 不一致，已按优先级同步: gpu_count=%s nccl_cmd_g=%s",
                int(getattr(args, "gpu_count", 8) or 8),
                extracted,
            )
        args.gpu_count = int(desired_gpu_count) if int(desired_gpu_count) > 0 else 1
        new_nccl_cmd = _sync_nccl_cmd_gpu_count(str(getattr(args, "nccl_cmd", "") or ""), int(args.gpu_count))
        if new_nccl_cmd != str(getattr(args, "nccl_cmd", "") or ""):
            args.nccl_cmd = new_nccl_cmd
            root_logger.info("已同步 nccl_cmd 的 GPU 数量参数: %s", args.nccl_cmd)

    # 工具短名 → 绝对路径（comm.tool_resolve）
    from core.ms_utils import _resolve_cmd_tools
    for attr in ("p2p_cmd", "nccl_cmd", "burn_cmd"):
        raw = str(getattr(args, attr, "") or "")
        expanded = _resolve_cmd_tools(raw)
        if expanded and expanded != raw:
            setattr(args, attr, expanded)
            root_logger.info("已解析 %s -> %s", attr, expanded)

    duration_s = float(getattr(args, "duration", 0) or 0)
    phase_duration_s = float(getattr(args, "phase_duration", 0) or 0)
    phase_p2p_n = int(getattr(args, "phase_p2p_nccl_repeats", 0) or 0)
    phase_burn_n = int(getattr(args, "phase_burn_repeats", 0) or 0)
    will_burn = not bool(getattr(args, "no_burn", False))
    # scenario 用 phase_duration；只传 --duration 时按「阶段数」均分，
    # 避免整段 300s 都耗在 P2P 上、burn 永远跑不到。
    cli_has_duration = any(
        a == "--duration" or a.startswith("--duration=") for a in sys.argv[1:]
    )
    cli_has_phase_duration = any(
        a == "--phase-duration" or a.startswith("--phase-duration=") for a in sys.argv[1:]
    )
    if (
        str(getattr(args, "plan", "") or "") == "scenario"
        and cli_has_duration
        and duration_s > 0
        and not cli_has_phase_duration
    ):
        n_phases = max(0, phase_p2p_n)
        if will_burn:
            n_phases += max(0, phase_burn_n)
        n_phases = max(1, n_phases)
        old_phase = phase_duration_s
        phase_duration_s = max(1.0, float(duration_s) / float(n_phases))
        # scenario 有固定阶段数：总时长由各阶段跑完；关掉全局 duration 硬截断，
        # 否则阶段切换开销会让最后的 burn 被 duration 提前掐掉。
        root_logger.info(
            "未指定 --phase-duration：按 --duration=%ss / 阶段数=%s "
            "均分 phase_duration=%.1fs（原 %ss；burn=%s；全局 duration 改为阶段驱动）",
            int(duration_s),
            n_phases,
            phase_duration_s,
            int(old_phase),
            "on" if will_burn else "off",
        )
        duration_s = 0.0

    cfg = RuntimeConfig(
        workdir=workdir,
        log_dir=log_dir,
        gpu_count=int(getattr(args, "gpu_count", 8) or 8),
        press_script=press_script,
        press_mode=str(args.press_mode),
        p2p_cmd=str(args.p2p_cmd),
        nccl_cmd=str(args.nccl_cmd),
        burn_cmd=str(args.burn_cmd),
        nccl_random_gpus=str(getattr(args, "nccl_random_gpus", "") or ""),
        iperf_script=iperf_script,
        iperf_bdf1=str(args.iperf_bdf1 or ""),
        iperf_bdf2=str(args.iperf_bdf2 or ""),
        iperf_base_ip=str(args.iperf_base_ip or "10.0.0"),
        iperf_port=int(args.iperf_port),
        iperf_parallel=int(args.iperf_parallel),
        iperf_time_s=int(args.iperf_time),
        iperf_interval_s=int(args.iperf_interval),
        enable_iperf=False,
        plan=str(args.plan),
        phase_p2p_nccl_repeats=int(args.phase_p2p_nccl_repeats),
        phase_burn_repeats=int(args.phase_burn_repeats),
        phase_duration_s=phase_duration_s,
        enable_p2p=not bool(getattr(args, "no_p2p", False)),
        enable_nccl=not bool(args.no_nccl),
        enable_burn=not bool(args.no_burn),
        kill_in_scenario=bool(args.kill_in_scenario),
        exit_on_cmd_error=(str(args.plan) == "scenario") and (not bool(args.kill_in_scenario)) and (not bool(args.only_kill)),
        enable_killer=(not args.no_kill)
        and (bool(args.only_kill) or bool(args.kill_in_scenario) or (str(args.plan) != "scenario")),
        killer_interval_s=args.killer_interval,
        killer_sleep_min_s=args.killer_sleep_min,
        killer_sleep_max_s=args.killer_sleep_max,
        monitor_interval_s=args.monitor_interval,
        stop_on_drop=stop_on_drop,
        duration_s=duration_s,
        dmesg_pattern=str(args.dmesg_pattern or ""),
        dmesg_start_marker="",
        diag_profile=int(diag_profile_val),
        diag_zip=diag_zip_path,
        diag_cs_config=diag_cs_config,
        crosslink=crosslink_spec,
    )

    try:
        nccl_rng = _parse_nccl_random_gpus(cfg.nccl_random_gpus)
    except Exception as e:
        root_logger.error("解析 --nccl-random-gpus 失败: %s", e)
        return 1
    if nccl_rng is not None:
        pool = _gpu_index_pool(int(cfg.gpu_count))
        if len(pool) < nccl_rng[0]:
            root_logger.error(
                "nccl-random-gpus=%s 要求至少 %s 张卡，但 GPU pool 仅 %s: %s",
                cfg.nccl_random_gpus, nccl_rng[0], len(pool), pool,
            )
            return 1
        root_logger.info(
            "NCCL 随机选卡已启用: spec=%s range=%s-%s pool=%s (每轮重抽；P2P/burn/掉卡基准仍用全卡)",
            cfg.nccl_random_gpus, nccl_rng[0], nccl_rng[1], pool,
        )

    if os.geteuid() != 0:
        root_logger.error("需要 root 权限运行（fuser/dmesg 可能受限）。请使用 sudo 运行。")
        return 1

    if (not bool(args.only_kill)) and cfg.press_mode == "script" and not cfg.press_script.exists():
        root_logger.error("压测脚本不存在: %s", cfg.press_script)
        return 1

    stop_event = threading.Event()
    exit_code = 0

    def _try_stop() -> None:
        nonlocal exit_code
        if not cfg.stop_on_drop:
            return
        if cfg.kill_in_scenario:
            if not stop_state.drop_detected:
                return
            root_logger.error("触发退出(掉卡): %s", stop_state.drop_reason)
            dump_file = events_dir / f"dmesg_gpu_event_{_now_ts()}.log"
            _dump_dmesg(dump_file, monitor_logger)
            exit_code = 2
            stop_event.set()
        else:
            if not stop_state.should_stop():
                return
            root_logger.error("触发退出(掉卡+dmesg): drop=%s dmesg=%s", stop_state.drop_reason, stop_state.dmesg_line)
            dump_file = events_dir / f"dmesg_gpu_event_{_now_ts()}.log"
            _dump_dmesg(dump_file, monitor_logger)
            exit_code = 2
            stop_event.set()

    baseline = _nvidia_smi_gpus(monitor_logger)
    baseline_count = int(cfg.gpu_count)
    if baseline_count <= 0:
        baseline_count = 1
    if not baseline:
        monitor_logger.warning("未获取到 GPU 列表（nvidia-smi -L 空或失败），仍继续运行")
    else:
        monitor_logger.info("基线 GPU 数量=%s", len(baseline))
        for g in baseline:
            monitor_logger.info("BASELINE %s", g)
        if baseline_count != len(baseline):
            monitor_logger.warning("gpu_count 与 nvidia-smi -L 数量不一致: gpu_count=%s nvidia_smi_count=%s", baseline_count, len(baseline))

    stop_state = StopState()

    def _handle_sig(signum, _frame) -> None:
        nonlocal exit_code
        if exit_code == 0:
            if signum == signal.SIGINT:
                exit_code = 130
            elif signum == signal.SIGTERM:
                exit_code = 143
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    marker = f"GPU_MIXED_STRESS_START {workdir.name} pid={os.getpid()} ts={_now_ts()}"
    if _write_dmesg_marker(marker, root_logger):
        cfg = RuntimeConfig(**{**cfg.__dict__, "dmesg_start_marker": marker})

    # 测试前收集并打印 Switch 信息（diagnostics --list）
    _collect_and_log_switch_info(cfg, log_dir, root_logger)

    try:
        _run_diagnostics_once(cfg, log_dir, root_logger)
    except Exception as e:
        root_logger.error("diagnostics 执行失败: %s", e)
        _write_result_file(log_dir, "FAIL", [f"exit_code=1", f"reason=diagnostics_failed: {e}", f"log_dir={log_dir}"])
        return 1

    temp_mon = None
    try:
        TempMonitor = _load_temp_monitor_cls()
        temps_dir = log_dir / "temps"
        temps_dir.mkdir(parents=True, exist_ok=True)
        interval_s = float(getattr(args, "temp_interval", 60.0) or 60.0)
        enable_switch = not bool(getattr(args, "no_switch_temp", False))
        temp_mon = TempMonitor(
            interval_s=interval_s,
            out_csv=temps_dir / "temperature.csv",
            out_jsonl=temps_dir / "temperature.jsonl",
            stop_event=stop_event,
            logger=_child_logger(root_logger, "temp", control_dir / "temp.log"),
            enable_switch=enable_switch,
            enable_gpu=True,
            diag_zip=str(diag_zip_path or ""),
            extract_base=log_dir / ".cache" / "diagnostics_tool",
            suite_logger=root_logger,
        )
        temp_mon.start()
        root_logger.info(
            "温度采集已启动 interval=%.0fs switch=%s gpu=on",
            max(10.0, interval_s),
            "on" if enable_switch else "off",
        )
    except Exception as e:
        temp_mon = None
        root_logger.warning("温度采集启动失败: %s", e)

    press_proc: Optional[subprocess.Popen] = None
    stress_thread: Optional[threading.Thread] = None
    def _cmd_error_stop(reason: str) -> None:
        nonlocal exit_code
        root_logger.error("触发退出(命令报错): %s", reason)
        exit_code = 1
        stop_event.set()

    ipmi_thread: Optional[threading.Thread] = None
    if shutil.which("ipmitool") is None:
        root_logger.info("ipmitool 不可用，跳过 SEL Bus Uncorrectable error 检测")
    else:
        _ipmi_sel_clear(ipmi_logger)
        time.sleep(2.0)
        seen: Set[str] = set()
        rc, out, _ = _ipmi_sel_list(ipmi_logger, timeout_s=20.0)
        if rc == 0:
            seen = _ipmi_sel_lines(out)
        ipmi_thread = threading.Thread(
            target=_ipmi_sel_monitor_loop,
            args=(ipmi_logger, stop_event, _cmd_error_stop, seen),
            daemon=True,
        )
        ipmi_thread.start()

    if args.only_kill:
        root_logger.info("only-kill 模式：不启动压测命令")
    elif cfg.plan == "scenario":
        root_logger.info("mixed 套件不再打流；网络压测由并行的 net_perf 负责")
        stress_thread = threading.Thread(
            target=_scenario_loop, args=(cfg, press_logger, stop_event, stop_state, _cmd_error_stop), daemon=True
        )
        stress_thread.start()
        root_logger.info("scenario 已启动")
    elif cfg.press_mode == "script":
        press_proc = subprocess.Popen(
            ["/bin/bash", str(cfg.press_script)],
            cwd=str(cfg.workdir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            bufsize=1,
            preexec_fn=os.setsid,
        )
        press_reader = threading.Thread(
            target=_read_stream_lines, args=(press_proc, press_logger, stop_event), daemon=True
        )
        press_reader.start()
        root_logger.info("press(script) 已启动: %s", cfg.press_script)
    else:
        stress_thread = threading.Thread(
            target=_stress_loop, args=(cfg, press_logger, stop_event, stop_state, _cmd_error_stop), daemon=True
        )
        stress_thread.start()
        root_logger.info("press(internal) 已启动")

    killer_thread: Optional[threading.Thread] = None
    if cfg.enable_killer:
        killer_thread = threading.Thread(target=_killer_loop, args=(cfg, killer_logger, stop_event, stop_state), daemon=True)
        killer_thread.start()
        root_logger.info("killer 已启动")
    else:
        root_logger.info("killer 未启动")

    dmesg_thread = threading.Thread(
        target=_dmesg_follow_loop,
        args=(
            cfg,
            dmesg_logger,
            stop_event,
            lambda line: (
                monitor_logger.error("检测到 dmesg 关键字: %s", line),
                stop_state.set_dmesg(line),
                _try_stop(),
            ),
        ),
        daemon=True,
    )
    dmesg_thread.start()

    start = time.time()
    try:
        while not stop_event.is_set():
            if cfg.duration_s > 0 and (time.time() - start) >= cfg.duration_s:
                root_logger.info("达到 duration=%ss，准备退出", cfg.duration_s)
                break
            # scenario 会把全局 duration 改成 0，结束靠压测线程自己 set stop。
            # 线程若异常退出且没 set，监控循环不能一直转下去。
            if (
                stress_thread is not None
                and not stress_thread.is_alive()
                and not stop_event.is_set()
            ):
                root_logger.error("压测线程已退出但未发出停止信号")
                exit_code = 1
                break
            # script 模式没有压测线程。脚本提前退出时不能继续跑到 duration 再判 PASS。
            if (
                press_proc is not None
                and press_proc.poll() is not None
                and not stop_event.is_set()
            ):
                root_logger.error("压测脚本已退出: rc=%s", press_proc.returncode)
                exit_code = 1
                break

            _nvidia_smi_sample(monitor_logger)
            current = _nvidia_smi_gpus(monitor_logger)
            if current is not None:
                if len(current) < baseline_count:
                    stop_state.count_missing_count += 1
                    monitor_logger.warning(
                        "检测到可能掉卡(数量): count_missing_count=%s baseline=%s current=%s",
                        stop_state.count_missing_count,
                        baseline_count,
                        len(current),
                    )
                else:
                    stop_state.count_missing_count = 0

                if not stop_state.drop_detected:
                    if stop_state.count_missing_count >= 10:
                        stop_state.set_drop(
                            f"检测到掉卡: GPU 数量连续减少 {stop_state.count_missing_count} 次 baseline={baseline_count} current={len(current)}"
                        )
                        monitor_logger.error("%s", stop_state.drop_reason)

                if stop_state.drop_detected and not stop_state.dmesg_detected:
                    match_line = _dmesg_find_match(cfg.dmesg_start_marker, _split_patterns(cfg.dmesg_pattern))
                    if match_line:
                        monitor_logger.error("检测到 dmesg 关键字(扫描): %s", match_line)
                        stop_state.set_dmesg(match_line)
                    else:
                        monitor_logger.warning("已掉卡，等待 dmesg 关键字: patterns=%s", _split_patterns(cfg.dmesg_pattern))
                _try_stop()
            time.sleep(cfg.monitor_interval_s)
    finally:
        stop_event.set()
        if press_proc and press_proc.poll() is None:
            _terminate_process(press_proc, press_logger)
        if temp_mon is not None:
            temp_mon.join(timeout=30)
            try:
                temp_mon.dump_summary(log_dir / "temps" / "temperature_summary.json")
            except Exception as e:
                root_logger.warning("write temperature summary failed: %s", e)
            if temp_mon.clock_drops:
                root_logger.warning(
                    "SW clock anomaly count=%s (只记录，不影响执行和判定)",
                    len(temp_mon.clock_drops),
                )
        diag_dir = log_dir / ".cache" / "diagnostics_tool"
        if diag_dir.exists():
            try:
                shutil.rmtree(diag_dir)
                root_logger.info("已清理 diagnostics 缓存目录: %s", diag_dir)
            except Exception as e:
                root_logger.warning("清理 diagnostics 缓存目录失败: %s path=%s", e, diag_dir)
        duration_s = time.time() - run_start_ts
        status = "PASS" if exit_code == 0 else "FAIL"
        try:
            result_lines = [
                f"exit_code={exit_code}",
                f"duration_s={duration_s:.1f}",
                f"plan={getattr(cfg, 'plan', '')}",
                f"kill={int(bool(getattr(cfg, 'enable_killer', False)))}",
                f"gpu_count={getattr(cfg, 'gpu_count', '')}",
                f"log_dir={log_dir}",
            ]
            if stop_state.drop_detected:
                result_lines.append(f"drop_reason={stop_state.drop_reason}")
            if stop_state.dmesg_detected:
                result_lines.append(f"dmesg_hit={stop_state.dmesg_line}")
            _write_result_file(log_dir, status, result_lines)
            (log_dir / "summary.log").write_text(
                "\n".join([f"status={status}"] + result_lines) + "\n",
                encoding="utf-8",
                errors="replace",
            )
        except Exception as e:
            root_logger.warning("write RESULT/summary failed: %s", e)
        root_logger.info("退出码=%s status=%s 日志目录=%s", exit_code, status, log_dir)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
