import os
import glob
import random
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import logging
import zipfile
from pathlib import Path
from typing import Iterable, Optional, Callable, List, Dict, Tuple
from datetime import datetime
from .ms_types import RuntimeConfig, StopState, _run, _parse_nccl_random_gpus, _gpu_index_pool
from .ms_utils import (
    _child_logger, _read_stream_lines, _terminate_process, _start_logged_process,
    _wait_process, _write_dmesg_marker, _handle_cmd_rc, _repeat_cmd_loop,
    _ipmi_sel_list, _ipmi_sel_clear, _dump_dmesg, _nvidia_smi_sample,
    _is_likely_killed_by_signal, _sleep_with_stop, _wait_nvidia_smi_ready,
    _cooldown_after_kill_for_burn, _run_cmd, _now_ts, _safe_filename_token, _split_cmd,
)
from .ms_utils import _split_patterns, _contains_any, _validate_enabled_cmds, _scenario_phase_label


def _nccl_random_loop_kwargs(cfg: RuntimeConfig) -> Dict[str, object]:
    """供 _repeat_cmd_loop 使用的 NCCL 随机选卡参数。"""
    try:
        rng = _parse_nccl_random_gpus(getattr(cfg, "nccl_random_gpus", "") or "")
    except Exception:
        rng = None
    if rng is None:
        return {"nccl_random_range": None, "gpu_index_pool": None}
    return {
        "nccl_random_range": rng,
        "gpu_index_pool": _gpu_index_pool(int(cfg.gpu_count)),
    }


def _killer_loop(
    cfg: RuntimeConfig,
    logger: logging.Logger,
    stop_event: threading.Event,
    stop_state: StopState,
) -> None:
    """周期 fuser -kv /dev/nvidia*，模拟业务被强杀后的恢复压力。"""
    logger.info(
        "killer 循环开始: interval=%.1fs sleep=%s..%ss",
        cfg.killer_interval_s,
        cfg.killer_sleep_min_s,
        cfg.killer_sleep_max_s,
    )
    while not stop_event.is_set():
        dev_nodes = sorted(set(glob.glob("/dev/nvidia*")))
        if dev_nodes:
            logger.info("killer: fuser -kv %s", " ".join(dev_nodes))
            _run_cmd(["fuser", "-kv", *dev_nodes], logger, timeout=30)
            stop_state.mark_kill()
        else:
            logger.warning("killer: 未找到 /dev/nvidia* 节点")
        if cfg.killer_interval_s > 0:
            end = time.time() + cfg.killer_interval_s
            while time.time() < end:
                if stop_event.is_set():
                    return
                time.sleep(min(0.5, end - time.time()))

        sleep_s = random.randint(cfg.killer_sleep_min_s, cfg.killer_sleep_max_s)
        end = time.time() + sleep_s
        while time.time() < end:
            if stop_event.is_set():
                return
            time.sleep(min(0.5, end - time.time()))
    logger.info("killer 循环结束")


def _dmesg_follow_loop(
    cfg: RuntimeConfig,
    logger: logging.Logger,
    stop_event: threading.Event,
    on_match: Callable[[str], None],
) -> None:
    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            ["dmesg", "-w"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            bufsize=1,
        )
        if proc.stdout is None:
            return
        marker_ready = not bool(cfg.dmesg_start_marker)
        start_ts = time.time()
        patterns = _split_patterns(cfg.dmesg_pattern)
        lines_seen = 0
        last_stat_ts = time.time()
        matched = False
        for line in proc.stdout:
            if stop_event.is_set():
                break
            s = line.rstrip("\n")
            lines_seen += 1
            if not marker_ready and cfg.dmesg_start_marker in s:
                marker_ready = True
                logger.info("dmesg marker seen: %s", cfg.dmesg_start_marker)
                continue
            if not marker_ready and (time.time() - start_ts) > 30:
                logger.warning("dmesg marker 未出现，30s 后放开匹配 gate")
                marker_ready = True
            if marker_ready and (not matched) and _contains_any(s, patterns):
                matched = True
                logger.info("dmesg matched: %s", s)
                on_match(s)
                break
            if (time.time() - last_stat_ts) > 10:
                last_stat_ts = time.time()
                logger.info("dmesg follow alive: lines_seen=%s marker_ready=%s", lines_seen, marker_ready)
    except Exception as e:
        logger.error("dmesg follow failed: %s", e)
    finally:
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass


def _build_p2p_nccl_cmds(cfg: "RuntimeConfig", p2p_cmd: List[str], nccl_cmd: List[str]) -> List[Tuple[str, List[str], Path]]:
    out: List[Tuple[str, List[str], Path]] = []
    if cfg.enable_p2p:
        out.append(("p2p", p2p_cmd, cfg.workdir))
    if cfg.enable_nccl:
        out.append(("nccl", nccl_cmd, cfg.workdir))
    return out


def _build_burn_cmds(cfg: "RuntimeConfig", burn_cmd: List[str], burn_workdir: Path) -> List[Tuple[str, List[str], Path]]:
    if not cfg.enable_burn:
        return []
    return [("burn", burn_cmd, burn_workdir)]


def _run_cmd_group_once(
    cfg: "RuntimeConfig",
    logger: logging.Logger,
    stop_event: threading.Event,
    stop_state: "StopState",
    on_error: Callable[[str], None],
    group_name: str,
    repeat_cmds: List[Tuple[str, List[str], Path]],
) -> None:
    threads: List[threading.Thread] = []
    nccl_kw = _nccl_random_loop_kwargs(cfg)
    for name, cmd, cmd_cwd in repeat_cmds:
        tee_path = cfg.log_dir / "phases" / _safe_filename_token(f"{group_name}_{name}.log")
        t = threading.Thread(
            target=_repeat_cmd_loop,
            args=(
                name,
                cmd,
                cmd_cwd,
                logger,
                stop_event,
                cfg.exit_on_cmd_error,
                stop_state,
                bool(cfg.enable_killer),
                bool(cfg.enable_p2p),
                bool(cfg.enable_nccl),
                on_error,
                tee_path,
                1,
            ),
            kwargs=nccl_kw,
            daemon=True,
        )
        t.start()
        threads.append(t)

    while (not stop_event.is_set()) and any(t.is_alive() for t in threads):
        time.sleep(0.2)

    _join_phase_threads(threads)


def _join_phase_threads(threads, timeout_s=60):
    deadline = time.time() + float(timeout_s)
    for thread in threads:
        remain = max(0.0, deadline - time.time())
        thread.join(timeout=remain)


def _prepare_gpu_burn_workdir(burn_cmd: str, base_dir: Path, logger: logging.Logger) -> Optional[Path]:
    parts = shlex.split(burn_cmd)
    if not parts:
        return None

    exe = parts[0]
    exe_path: Optional[Path] = None
    if os.path.isabs(exe) or "/" in exe:
        exe_path = (base_dir / exe).resolve() if not os.path.isabs(exe) else Path(exe).resolve()
        if not exe_path.exists():
            return None
    else:
        resolved = shutil.which(exe)
        if not resolved:
            return None
        exe_path = Path(resolved).resolve()

    if exe_path.name != "gpu_burn":
        return exe_path.parent

    kernel_file = "compare.ptx"
    if "-c" in parts:
        try:
            kernel_file = parts[parts.index("-c") + 1]
        except Exception:
            kernel_file = "compare.ptx"

    burn_dir = exe_path.parent
    kernel_path = Path(kernel_file)
    if not kernel_path.is_absolute():
        kernel_path = burn_dir / kernel_path

    if kernel_path.exists():
        return burn_dir

    makefile = burn_dir / "Makefile"
    compare_cu = burn_dir / "compare.cu"
    if not makefile.exists() or not compare_cu.exists():
        logger.error("gpu_burn 缺少 compare kernel 文件: %s（且无法在 %s 找到 Makefile/compare.cu 进行生成）", kernel_path, burn_dir)
        return burn_dir

    logger.info("未找到 %s，尝试生成(compare.ptx)...", kernel_path)
    try:
        cp = _run(["make", "-C", str(burn_dir), kernel_path.name], capture_output=True, text=True, check=False, timeout=180)
    except subprocess.TimeoutExpired:
        logger.error("生成 compare kernel 超时: %s", burn_dir)
        return burn_dir
    if cp.stdout:
        for line in cp.stdout.splitlines():
            logger.info("%s", line)
    if cp.stderr:
        for line in cp.stderr.splitlines():
            logger.warning("%s", line)

    if not kernel_path.exists() or cp.returncode != 0:
        logger.error("生成 compare kernel 失败: rc=%s kernel=%s dir=%s", cp.returncode, kernel_path, burn_dir)
        return burn_dir

    logger.info("compare kernel 已生成: %s", kernel_path)
    return burn_dir


def _load_diag_resolve():
    try:
        from lt_stress.diag_resolve import from_env_or_home, package_and_bin
        return from_env_or_home, package_and_bin
    except Exception:
        root = Path(__file__).resolve().parents[2]  # …/lt_stress or remote_dir
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        try:
            from diag_resolve import from_env_or_home, package_and_bin  # type: ignore
            return from_env_or_home, package_and_bin
        except Exception:
            reboot = Path(__file__).resolve().parents[3]
            if str(reboot) not in sys.path:
                sys.path.insert(0, str(reboot))
            from lt_stress.diag_resolve import from_env_or_home, package_and_bin
            return from_env_or_home, package_and_bin


def _shared_diag_zip() -> Path:
    """comm/tools zip named by lab_config diagnostics_tools. Empty path if absent."""
    try:
        from lt_stress.diag_resolve import diagnostics_zip_candidates
    except Exception:
        _load_diag_resolve()
        from diag_resolve import diagnostics_zip_candidates  # type: ignore
    found = diagnostics_zip_candidates()
    return found[0] if found else Path()


def _resolve_diagnostics_pkg(
    zip_path: Path,
    extract_base_dir: Path,
    logger: logging.Logger,
) -> Tuple[Path, Path]:
    """Locate diagnostics package: env/home → zip → error."""
    from_env_or_home, package_and_bin = _load_diag_resolve()
    hit_bin = from_env_or_home(log=logger.info)
    if hit_bin:
        root = hit_bin.parent
        return root, hit_bin

    zp = Path(zip_path) if zip_path else Path()
    if zp and str(zp) not in (".", "") and zp.expanduser().is_file():
        return _extract_diagnostics_tool(zp, extract_base_dir, logger)

    raise FileNotFoundError(
        "找不到 diagnostics：请设 DIAG_HOME=/home/<pkg>，或提供 diag_zip，"
        "或把 zip 放到 comm/tools/ 并在 lab_config.yaml 的 diagnostics_tools 写包名"
    )


def _extract_diagnostics_tool(zip_path: Path, extract_base_dir: Path, logger: logging.Logger) -> Tuple[Path, Path]:
    p = zip_path.expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(f"diagnostics zip 不存在: {p}")
    extract_base_dir.mkdir(parents=True, exist_ok=True)

    root_dir: Optional[Path] = None
    with zipfile.ZipFile(p, "r") as zf:
        top_levels = []
        for name in zf.namelist():
            if not name or name.endswith("/"):
                continue
            top = name.split("/", 1)[0]
            if top and top not in top_levels:
                top_levels.append(top)
        if len(top_levels) == 1:
            root_dir = extract_base_dir / top_levels[0]

        diagnostics_path = None
        if root_dir and (root_dir / "diagnostics").exists():
            diagnostics_path = root_dir / "diagnostics"

        if diagnostics_path is None:
            zf.extractall(extract_base_dir)

    if root_dir is None:
        entries = [d for d in extract_base_dir.iterdir() if d.is_dir()]
        if len(entries) == 1:
            root_dir = entries[0]

    if root_dir is None:
        raise RuntimeError(f"无法定位解压目录: {extract_base_dir}")

    diagnostics = root_dir / "diagnostics"
    if not diagnostics.exists():
        candidates = sorted(root_dir.rglob("diagnostics"))
        if candidates:
            diagnostics = candidates[0]
        else:
            raise RuntimeError(f"解压后未找到 diagnostics 可执行文件: {root_dir}")

    try:
        mode = diagnostics.stat().st_mode
        if (mode & 0o111) == 0:
            os.chmod(diagnostics, mode | 0o111)
    except Exception as e:
        logger.warning("diagnostics chmod failed: %s", e)

    return root_dir, diagnostics


def _parse_mixed_switch_list(text: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    pat = re.compile(
        r"^(\d+)\)\s+(\S+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(0000:[0-9a-fA-F:.]+)\s+(\S+)"
    )
    for line in (text or "").splitlines():
        m = pat.match(line.strip())
        if not m:
            continue
        rows.append(
            {
                "index": m.group(1),
                "name": m.group(2),
                "switch_id": m.group(3),
                "sn": m.group(4),
                "fw": m.group(5),
                "nvme": m.group(6),
                "mep_bdf": m.group(7).lower(),
                "type": m.group(8),
            }
        )
    return rows


def _list_switches(diagnostics: Path) -> List[Dict[str, str]]:
    def _run_list():
        cp = _run(
            [str(diagnostics), "--list"],
            capture_output=True,
            text=True,
            check=False,
            cwd=str(diagnostics.parent),
            timeout=120,
        )
        return (cp.stdout or "") + "\n" + (cp.stderr or "")

    try:
        from comm.switch_list_guard import collect_complete_switch_list
    except ImportError:
        collect_complete_switch_list = None
    if collect_complete_switch_list is not None:
        return collect_complete_switch_list(_run_list, _parse_mixed_switch_list)
    return _parse_mixed_switch_list(_run_list())


def _collect_and_log_switch_info(cfg: RuntimeConfig, log_dir: Path, logger: logging.Logger) -> List[Dict[str, str]]:
    """测试前收集 diagnostics --list 并打印；失败只告警。"""
    zip_path = Path(getattr(cfg, "diag_zip", "") or "")
    if zip_path and not zip_path.is_absolute():
        zip_path = (Path(cfg.workdir) / zip_path).resolve()
    if not zip_path.is_file():
        shared = _shared_diag_zip()
        if shared.is_file():
            zip_path = shared

    try:
        extract_base = Path(log_dir) / ".cache" / "diagnostics_tool"
        _root, diagnostics = _resolve_diagnostics_pkg(zip_path, extract_base, logger)
        switches = _list_switches(diagnostics)
    except Exception as e:
        logger.warning("收集 Switch 信息失败: %s", e)
        return []

    logger.info("========== Switch Info (diagnostics --list) ==========")
    logger.info("diagnostics=%s", diagnostics)
    if not switches:
        logger.warning("未发现 Switch（--list 为空）")
    else:
        logger.info("共 %s 个 Switch:", len(switches))
        for sw in switches:
            logger.info(
                "  [%s] name=%s switch_id=%s sn=%s fw=%s nvme=%s pci=%s type=%s",
                sw.get("index", ""),
                sw.get("name", ""),
                sw.get("switch_id", ""),
                sw.get("sn", ""),
                sw.get("fw", ""),
                sw.get("nvme", ""),
                sw.get("mep_bdf", ""),
                sw.get("type", ""),
            )
    logger.info("======================================================")

    out_json = Path(log_dir) / "switches_list.json"
    try:
        out_json.write_text(
            __import__("json").dumps(
                {"diagnostics": str(diagnostics), "switches": switches},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        logger.info("Switch 信息已写入: %s", out_json)
    except Exception as e:
        logger.warning("写入 Switch 信息失败: %s", e)
    return switches


def _run_diagnostics_once(cfg: RuntimeConfig, log_dir: Path, logger: logging.Logger) -> None:
    if int(cfg.diag_profile) != 1:
        return

    # --crosslink 优先；兼容旧 --diag-cs-config。都空则不配置 fabric。
    crosslink_spec = str(getattr(cfg, "crosslink", "") or "").strip()
    if not crosslink_spec and getattr(cfg, "diag_cs_config", None):
        crosslink_spec = str(cfg.diag_cs_config)
    if not crosslink_spec:
        logger.info("crosslink omitted; skip fabric config")
        return

    extract_base = log_dir / ".cache" / "diagnostics_tool"
    zip_path = Path(getattr(cfg, "diag_zip", "") or "")
    if zip_path and not zip_path.is_absolute():
        zip_path = (Path(cfg.workdir) / zip_path).resolve()
    root_dir, diagnostics = _resolve_diagnostics_pkg(
        zip_path, extract_base, logger,
    )

    work_dir = root_dir / "reports"
    work_dir.mkdir(parents=True, exist_ok=True)

    from comm.crosslink_fun import (
        CROSSLINK_AUTO, CROSSLINK_JSON, CROSSLINK_SIX,
        auto_cs_set_six, classify_crosslink, fabric_is_set, parse_crosslink_spec,
    )

    kind = classify_crosslink(crosslink_spec, empty_means="none")

    env = os.environ.copy()
    lib_dir = root_dir / "lib"
    if lib_dir.exists():
        env["LD_LIBRARY_PATH"] = f"{lib_dir}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")

    diag_logger = _child_logger(logger, "diagnostics", log_dir / "control" / "diagnostics.log")
    diag_logger.info("diagnostics profile=%s", cfg.diag_profile)
    diag_logger.info("diagnostics zip=%s", cfg.diag_zip)
    diag_logger.info("diagnostics root=%s", root_dir)
    diag_logger.info("diagnostics bin=%s", diagnostics)
    diag_logger.info("diagnostics reports 目录=%s；执行 cwd=%s（须为工具目录，避免 CWD 下同名 config.json 冲突）", work_dir, root_dir)
    diag_logger.info("diagnostics crosslink kind=%s spec=%s", kind, crosslink_spec)
    if fabric_is_set(diag_logger, str(diagnostics), local=True):
        diag_logger.info("fabric already set; skip cs set")
        return

    def _diag_run(args: List[str]) -> subprocess.CompletedProcess:
        # cwd 必须是 diagnostics 解压目录（含其自带 config.json）。
        # 不可用 mixed_stress/ 作 cwd，否则会误加载同名 config.json → KeyError: debug。
        # 结果文件仍可写到 reports/（相对路径时相对 root_dir）。
        return _run(
            [str(diagnostics), *args],
            cwd=str(root_dir),
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=180,
        )

    get_cp = None
    if kind == CROSSLINK_JSON:
        six, json_path = parse_crosslink_spec(crosslink_spec, empty_means="none")
        cfg_path = Path(json_path or crosslink_spec)
        if not cfg_path.is_absolute():
            cfg_path = (cfg.workdir / cfg_path).resolve()
        if not cfg_path.exists():
            raise FileNotFoundError(f"diagnostics cs set 配置文件不存在: {cfg_path}")
        diag_args = ["-i", "0", "cs", "set", str(cfg_path.resolve())]
        diag_logger.info("diagnostics (json) cmd=%s %s", diagnostics, " ".join(diag_args))
        cp = _diag_run(diag_args)
    elif kind == CROSSLINK_SIX:
        six, _ = parse_crosslink_spec(crosslink_spec, empty_means="none")
        assert six is not None
        diag_args = ["-i", "0", "cs", "set", *six]
        diag_logger.info("diagnostics (six) cmd=%s %s", diagnostics, " ".join(diag_args))
        cp = _diag_run(diag_args)
    else:
        get_cp = _diag_run(["-i", "0", "cs", "get"])
        if get_cp.returncode != 0:
            raise RuntimeError(f"diagnostics cs get 执行失败: rc={get_cp.returncode}")
        six = auto_cs_set_six((get_cp.stdout or "") + "\n" + (get_cp.stderr or ""))
        if not six:
            raise RuntimeError("diagnostics 自动获取 cs set 参数失败")
        diag_args = ["-i", "0", "cs", "set", *six]
        diag_logger.info("diagnostics (auto) cmd=%s %s", diagnostics, " ".join(diag_args))
        cp = _diag_run(diag_args)
        if get_cp.stdout:
            for line in get_cp.stdout.splitlines():
                diag_logger.info("cs_get %s", line)
        if get_cp.stderr:
            for line in get_cp.stderr.splitlines():
                diag_logger.warning("cs_get %s", line)
    if cp.stdout:
        for line in cp.stdout.splitlines():
            diag_logger.info("%s", line)
    if cp.stderr:
        for line in cp.stderr.splitlines():
            diag_logger.warning("%s", line)

    from comm.crosslink_fun import cs_set_failure_reason

    reason = cs_set_failure_reason(
        cp.returncode, "%s\n%s" % (cp.stdout or "", cp.stderr or ""),
    )
    if reason:
        raise RuntimeError("diagnostics cs set 执行失败: %s" % reason)
    from comm.crosslink_fun import confirm_fabric_applied

    confirm_fabric_applied(
        diag_logger, str(diagnostics), local=True, spec=crosslink_spec,
    )


def _run_phase(
    cfg: RuntimeConfig,
    logger: logging.Logger,
    stop_event: threading.Event,
    stop_state: StopState,
    on_error: Callable[[str], None],
    phase_name: str,
    repeat_cmds: List[Tuple[str, List[str], Path]],
    duration_s: float,
    enable_iperf: bool = True,
) -> None:
    phase_logger = logger
    phase_stop = threading.Event()
    combined_stop = threading.Event()

    def _sync_stop() -> None:
        while not combined_stop.is_set():
            if stop_event.is_set() or phase_stop.is_set():
                combined_stop.set()
                return
            time.sleep(0.2)

    threading.Thread(target=_sync_stop, daemon=True).start()

    phase_logger.info("%s", "=" * 60)
    phase_logger.info("PHASE %s start duration=%ss iperf=%s", phase_name, int(duration_s), "on" if enable_iperf else "off")

    iperf_cmd: List[str] = []
    if enable_iperf:
        iperf_cmd = [
            "/bin/bash",
            str(cfg.iperf_script),
            "--local-bdf",
            cfg.iperf_bdf1,
            "--peer-bdf",
            cfg.iperf_bdf2,
            "--base-ip",
            cfg.iperf_base_ip,
            "--prefix-len",
            "24",
            "--port",
            str(cfg.iperf_port),
            "--parallel",
            str(cfg.iperf_parallel),
            "--time",
            str(cfg.iperf_time_s),
            "--interval",
            str(cfg.iperf_interval_s),
        ]

    iperf_proc: Optional[subprocess.Popen] = None
    iperf_started_ts: float = 0.0

    threads: List[threading.Thread] = []
    nccl_kw = _nccl_random_loop_kwargs(cfg)
    for name, cmd, cmd_cwd in repeat_cmds:
        tee_name = _safe_filename_token(f"{phase_name}_{name}.log")
        tee_path = cfg.log_dir / "phases" / tee_name
        t = threading.Thread(
            target=_repeat_cmd_loop,
            args=(
                name,
                cmd,
                cmd_cwd,
                phase_logger,
                combined_stop,
                cfg.exit_on_cmd_error,
                stop_state,
                bool(cfg.enable_killer),
                bool(cfg.enable_p2p),
                bool(cfg.enable_nccl),
                on_error,
                tee_path,
            ),
            kwargs=nccl_kw,
            daemon=True,
        )
        t.start()
        threads.append(t)

    start_ts = time.time()
    while not stop_event.is_set() and (time.time() - start_ts) < duration_s:
        for t in threads:
            if not t.is_alive() and (not combined_stop.is_set()) and (not stop_event.is_set()):
                msg = f"PHASE {phase_name} worker thread exited unexpectedly: {t.name}"
                phase_logger.error("%s", msg)
                on_error(msg)
                break
        if stop_event.is_set():
            break

        if enable_iperf:
            if (not cfg.iperf_bdf1) or (not cfg.iperf_bdf2):
                on_error("未指定 --iperf-bdf1/--iperf-bdf2，但当前阶段启用了 iperf")
                break
            if cfg.iperf_time_s <= 0:
                on_error("iperf_time_s 必须 > 0")
                break
            if cfg.iperf_parallel <= 0:
                on_error("iperf_parallel 必须 > 0")
                break

            if iperf_proc is None or iperf_proc.poll() is not None:
                if iperf_proc is not None:
                    rc = iperf_proc.poll() or 0
                    msg = f"iperf 异常退出: rc={rc} cmd={iperf_cmd}"
                    phase_logger.error("%s", msg)
                    if cfg.exit_on_cmd_error:
                        on_error(msg)
                        break
                    if cfg.enable_killer and stop_state.inc_cmd_streak("iperf") >= 10:
                        on_error(f"iperf 连续失败 10 次: {msg}")
                        break
                try:
                    iperf_proc, _ = _start_logged_process(
                        iperf_cmd,
                        cfg.workdir,
                        phase_logger,
                        combined_stop,
                        tee_path=cfg.log_dir / "phases" / _safe_filename_token(f"{phase_name}_iperf.log"),
                    )
                    iperf_started_ts = time.time()
                except Exception as e:
                    msg = f"iperf 启动失败: {e}"
                    phase_logger.error("%s", msg)
                    if cfg.exit_on_cmd_error:
                        on_error(msg)
                        break
                    if cfg.enable_killer and stop_state.inc_cmd_streak("iperf") >= 10:
                        on_error(f"iperf 连续失败 10 次: {msg}")
                        break
                    time.sleep(1.0)
            else:
                if cfg.enable_killer and iperf_started_ts and (time.time() - iperf_started_ts) > 5.0:
                    stop_state.reset_cmd_streak("iperf")

        time.sleep(0.5)

    phase_stop.set()
    if iperf_proc is not None:
        _terminate_process(iperf_proc, phase_logger)
    _join_phase_threads(threads)
    phase_logger.info("PHASE %s done", phase_name)


def _scenario_loop(
    cfg: RuntimeConfig,
    logger: logging.Logger,
    stop_event: threading.Event,
    stop_state: StopState,
    on_error: Callable[[str], None],
) -> None:
    p2p_cmd = _split_cmd(cfg.p2p_cmd)
    nccl_cmd = _split_cmd(cfg.nccl_cmd)
    burn_cmd = _split_cmd(cfg.burn_cmd)

    if cfg.enable_p2p and (not p2p_cmd):
        on_error(f"p2p 命令为空或不可解析: {cfg.p2p_cmd!r}")
        return
    if cfg.enable_nccl and cfg.phase_p2p_nccl_repeats > 0 and (not nccl_cmd):
        on_error(f"nccl 命令为空或不可解析: {cfg.nccl_cmd!r}")
        return
    if cfg.enable_burn and cfg.phase_burn_repeats > 0 and (not burn_cmd):
        on_error(f"burn 命令为空或不可解析: {cfg.burn_cmd!r}")
        return

    if cfg.enable_iperf and (not cfg.iperf_script.exists()):
        msg = f"iperf 脚本不存在: {cfg.iperf_script}"
        logger.error("%s", msg)
        on_error(msg)
        return

    if not _validate_enabled_cmds(
        [
            ("p2p", bool(cfg.enable_p2p), cfg.p2p_cmd),
            ("nccl", bool(cfg.enable_nccl and cfg.phase_p2p_nccl_repeats > 0), cfg.nccl_cmd),
            ("burn", bool(cfg.enable_burn and cfg.phase_burn_repeats > 0), cfg.burn_cmd),
        ],
        logger=logger,
        on_error=on_error,
    ):
        return

    if shutil.which("nvidia-smi") is None:
        msg = "nvidia-smi 不可用"
        logger.error("%s", msg)
        on_error(msg)
        return

    for i in range(max(0, cfg.phase_p2p_nccl_repeats)):
        if stop_event.is_set():
            return
        repeat_cmds = _build_p2p_nccl_cmds(cfg, p2p_cmd, nccl_cmd)
        if not repeat_cmds:
            logger.info(
                "scenario P2P/NCCL 阶段跳过（enable_p2p=%s enable_nccl=%s repeats=%s）",
                cfg.enable_p2p,
                cfg.enable_nccl,
                cfg.phase_p2p_nccl_repeats,
            )
            break
        phase_label = _scenario_phase_label(cfg)
        _run_phase(
            cfg=cfg,
            logger=logger,
            stop_event=stop_event,
            stop_state=stop_state,
            on_error=on_error,
            phase_name=f"{phase_label}_IPERF_{i+1}",
            repeat_cmds=repeat_cmds,
            duration_s=cfg.phase_duration_s,
            enable_iperf=bool(cfg.enable_iperf),
        )
        if stop_event.is_set():
            return

    if not cfg.enable_burn or cfg.phase_burn_repeats <= 0:
        logger.info("%s", "=" * 60)
        logger.info("scenario burn 阶段跳过（enable_burn=%s repeats=%s）", cfg.enable_burn, cfg.phase_burn_repeats)
        stop_event.set()
        return

    burn_workdir = _prepare_gpu_burn_workdir(cfg.burn_cmd, cfg.workdir, logger) or cfg.workdir
    for i in range(max(0, cfg.phase_burn_repeats)):
        if stop_event.is_set():
            return
        _run_phase(
            cfg=cfg,
            logger=logger,
            stop_event=stop_event,
            stop_state=stop_state,
            on_error=on_error,
            phase_name=f"BURN_IPERF_{i+1}",
            repeat_cmds=_build_burn_cmds(cfg, burn_cmd, burn_workdir),
            duration_s=cfg.phase_duration_s,
            enable_iperf=bool(cfg.enable_iperf),
        )
        if stop_event.is_set():
            return

    logger.info("%s", "=" * 60)
    logger.info("scenario 全部阶段完成")
    stop_event.set()


def _stress_loop(
    cfg: RuntimeConfig,
    logger: logging.Logger,
    stop_event: threading.Event,
    stop_state: StopState,
    on_error: Callable[[str], None],
) -> None:
    p2p_cmd = _split_cmd(cfg.p2p_cmd)
    nccl_cmd = _split_cmd(cfg.nccl_cmd)
    burn_cmd = _split_cmd(cfg.burn_cmd)

    if cfg.enable_p2p and (not p2p_cmd):
        on_error(f"p2p 命令为空或不可解析: {cfg.p2p_cmd!r}")
        return
    if cfg.enable_nccl and (not nccl_cmd):
        on_error(f"nccl 命令为空或不可解析: {cfg.nccl_cmd!r}")
        return
    if cfg.enable_burn and (not burn_cmd):
        on_error(f"burn 命令为空或不可解析: {cfg.burn_cmd!r}")
        return

    if not _validate_enabled_cmds(
        [
            ("p2p", bool(cfg.enable_p2p), cfg.p2p_cmd),
            ("nccl", bool(cfg.enable_nccl), cfg.nccl_cmd),
            ("burn", bool(cfg.enable_burn), cfg.burn_cmd),
        ],
        logger=logger,
        on_error=on_error,
    ):
        return

    if (not cfg.enable_p2p) and (not cfg.enable_nccl) and (not cfg.enable_burn):
        on_error("未启用任何压测命令：请至少启用 p2p/nccl/burn 中的一个")
        return

    burn_workdir = cfg.workdir
    if cfg.enable_burn:
        burn_workdir = _prepare_gpu_burn_workdir(cfg.burn_cmd, cfg.workdir, logger) or cfg.workdir

    round_idx = 0
    while not stop_event.is_set():
        round_idx += 1
        p2p_nccl_cmds = _build_p2p_nccl_cmds(cfg, p2p_cmd, nccl_cmd)
        burn_cmds = _build_burn_cmds(cfg, burn_cmd, burn_workdir)

        selected_name = ""
        selected_cmds: List[Tuple[str, List[str], Path]] = []
        if p2p_nccl_cmds and (not burn_cmds):
            selected_name = "p2p_nccl"
            selected_cmds = p2p_nccl_cmds
        elif burn_cmds and (not p2p_nccl_cmds):
            selected_name = "burn"
            selected_cmds = burn_cmds
        else:
            selected_name = "p2p_nccl" if (random.randint(0, 32767) % 2) == 0 else "burn"
            selected_cmds = p2p_nccl_cmds if selected_name == "p2p_nccl" else burn_cmds

        logger.info("%s", "-" * 40)
        if selected_name == "p2p_nccl":
            logger.info("Round %s: 正在执行 %s 测试...", round_idx, "+".join([x[0] for x in selected_cmds]))
        else:
            logger.info("Round %s: 正在执行 GPU Burn 压力测试...", round_idx)
        _run_cmd_group_once(
            cfg=cfg,
            logger=logger,
            stop_event=stop_event,
            stop_state=stop_state,
            on_error=on_error,
            group_name=f"random_round_{round_idx}_{selected_name}",
            repeat_cmds=selected_cmds,
        )
        logger.info("本轮测试完成，准备进入下一轮...")


