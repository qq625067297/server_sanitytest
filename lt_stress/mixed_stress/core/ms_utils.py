from .ms_types import (
    tomllib,
    RuntimeConfig,
    StopState,
    _nvidia_smi_gpus,
)
from typing import Iterable, Optional, Callable, List, Dict, Tuple, Set
from pathlib import Path
from datetime import datetime
import subprocess
import logging
import sys
import os
import re
import threading
import time
import select
import shlex
import shutil
import signal
import json


def _run(cmd: List[str], **kwargs) -> subprocess.CompletedProcess:
    capture_output = kwargs.pop("capture_output", None)
    if capture_output:
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("stderr", subprocess.PIPE)

    text = kwargs.pop("text", None)
    if text:
        kwargs.setdefault("universal_newlines", True)

    # 未显式给超时时也要返回，避免探测命令死等。
    kwargs.setdefault("timeout", 30)
    return subprocess.run(cmd, **kwargs)


def _now_ts() -> str:
    # Contract: YYYYMMDDHHMMSS (no underscore between date and time).
    try:
        from comm.logger import run_stamp
        return run_stamp()
    except Exception:
        return datetime.now().strftime("%Y%m%d%H%M%S")


def _safe_filename_token(s: str) -> str:
    out = []
    for ch in s:
        if ch.isalnum() or ch in ("-", "_", "."):
            out.append(ch)
        else:
            out.append("_")
    v = "".join(out).strip("._")
    return v or "log"


def _session_tag(*, plan: str, only_kill: bool, enable_killer: bool, kill_in_scenario: bool) -> str:
    if only_kill:
        return "only_kill"
    plan_s = str(plan or "random").strip().lower() or "random"
    if plan_s == "scenario":
        if enable_killer or kill_in_scenario:
            return "scenario_kill"
        return "scenario"
    if enable_killer:
        return f"{plan_s}_kill"
    return plan_s


def _make_session_log_dir(log_root: Path, *, tag: str = "") -> Path:
    """Create session dir. Prefer reusing an already-stamped log_root (controller run dir)."""
    root = Path(log_root)
    base = root.name
    stamped = bool(re.search(r"(?:^|_)(\d{14})(?:_|$)", base))
    if stamped and not tag:
        session = root
    else:
        ts = _now_ts()
        name = f"{ts}_{tag}" if tag else ts
        session = root / name
    for sub in ("control", "phases", "events"):
        (session / sub).mkdir(parents=True, exist_ok=True)
    return session.resolve()


def _write_result_file(log_dir: Path, status: str, lines: Optional[List[str]] = None) -> Path:
    path = Path(log_dir) / "RESULT.txt"
    body = [str(status).upper().strip() or "UNKNOWN"] + [str(x) for x in (lines or [])]
    path.write_text("\n".join(body) + "\n", encoding="utf-8", errors="replace")
    return path


def _setup_logger(log_dir: Path, *, run_log_name: str = "runner.log") -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    control = log_dir / "control"
    control.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"gpu_mixed_stress_auto.{log_dir.name}")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    formatter = logging.Formatter(
        "[%(levelname)s] %(asctime)s [%(name)s] - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream = logging.StreamHandler(sys.stdout)
    stream.setLevel(logging.INFO)
    stream.setFormatter(formatter)
    logger.addHandler(stream)

    file_handler = logging.FileHandler(control / run_log_name, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger


def _child_logger(base: logging.Logger, name: str, file_path: Path) -> logging.Logger:
    logger = logging.getLogger(f"{base.name}.{name}")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    formatter = logging.Formatter(
        "[%(levelname)s] %(asctime)s [%(name)s] - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = logging.FileHandler(file_path, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)

    stream = logging.StreamHandler(sys.stdout)
    stream.setLevel(logging.INFO)
    stream.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(stream)
    return logger


def _read_stream_lines(
    proc: subprocess.Popen,
    logger: logging.Logger,
    stop_event: threading.Event,
    tee_path: Optional[Path] = None,
    kill_on_patterns: Optional[List[str]] = None,
    on_kill: Optional[Callable[[str], None]] = None,
) -> None:
    try:
        if proc.stdout is None:
            return
        tee_fp = None
        if tee_path is not None:
            try:
                tee_path.parent.mkdir(parents=True, exist_ok=True)
                tee_fp = open(tee_path, "a", encoding="utf-8", errors="replace")
            except Exception as e:
                logger.warning("open tee log failed: %s path=%s", e, tee_path)
        fd = proc.stdout.fileno()
        buf = ""
        last_line = ""
        while True:
            if stop_event.is_set():
                break
            r, _, _ = select.select([fd], [], [], 0.2)
            if not r:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(fd, 4096)
            except Exception:
                break
            if not chunk:
                break
            buf += chunk.decode(errors="replace").replace("\r", "\n")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                s = line.strip()
                if not s:
                    continue
                if s == last_line:
                    continue
                last_line = s
                logger.info("%s", s)
                if kill_on_patterns and _contains_any(s, kill_on_patterns) and proc.poll() is None:
                    logger.warning("检测到 burn 初始化异常输出，终止进程: pid=%s line=%s", proc.pid, s)
                    if on_kill is not None:
                        try:
                            on_kill(s)
                        except Exception:
                            pass
                    setattr(proc, "_kill_requested", True)
                    _terminate_process(proc, logger)
                    break
                if tee_fp is not None:
                    try:
                        tee_fp.write(s + "\n")
                        tee_fp.flush()
                    except Exception:
                        pass
        tail = buf.strip()
        if tail:
            for line in tail.splitlines():
                s = line.strip()
                if s:
                    logger.info("%s", s)
                    if kill_on_patterns and _contains_any(s, kill_on_patterns) and proc.poll() is None:
                        logger.warning("检测到 burn 初始化异常输出，终止进程: pid=%s line=%s", proc.pid, s)
                        if on_kill is not None:
                            try:
                                on_kill(s)
                            except Exception:
                                pass
                        setattr(proc, "_kill_requested", True)
                        _terminate_process(proc, logger)
                        break
                    if tee_fp is not None:
                        try:
                            tee_fp.write(s + "\n")
                            tee_fp.flush()
                        except Exception:
                            pass
    except Exception as e:
        logger.error("stream reader failed: %s", e)
    finally:
        try:
            if tee_fp is not None:
                tee_fp.close()
        except Exception:
            pass


def _run_cmd(args: Iterable[str], logger: logging.Logger, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    try:
        cp = _run(
            list(args),
            capture_output=True,
            text=True,
            timeout=120 if timeout is None else timeout,
            check=False,
        )
        if cp.stdout:
            for line in cp.stdout.splitlines():
                logger.info("%s", line)
        if cp.stderr:
            for line in cp.stderr.splitlines():
                logger.warning("%s", line)
        return cp
    except Exception as e:
        logger.error("cmd failed: %s", e)
        return subprocess.CompletedProcess(args=list(args), returncode=1, stdout="", stderr=str(e))


def _load_config_file(path: Path, *, _stack: Optional[Set[str]] = None) -> dict:
    """加载 JSON/TOML 配置；支持 extends/base 继承基配置。

    子配置覆盖父配置（浅合并）。相对路径相对「当前配置文件所在目录」。
    示例::

        // mixed_stress_config_kill.json
        {
          "extends": "./mixed_stress_config.json",
          "kill_in_scenario": true,
          "phase_duration": 7200,
          "no_burn": true
        }
    """
    p = path.expanduser().resolve()
    stack = set(_stack or ())
    key = str(p)
    if key in stack:
        raise ValueError("配置 extends 循环引用: %s" % " -> ".join(list(stack) + [key]))
    stack.add(key)

    raw = p.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    suffix = p.suffix.lower()

    data = None
    if suffix == ".json":
        data = json.loads(text)
    elif suffix in (".toml", ".tml"):
        if tomllib is None:
            raise RuntimeError("TOML 配置需要 Python3.11+ (tomllib)")
        data = tomllib.loads(text)
    else:
        try:
            data = json.loads(text)
        except Exception:
            if tomllib is None:
                raise
            data = tomllib.loads(text)

    if not isinstance(data, dict):
        raise ValueError("配置文件必须是对象(dict)")
    if isinstance(data.get("args"), dict):
        data = dict(data["args"])
    else:
        data = dict(data)

    base_ref = data.pop("extends", None)
    if base_ref is None:
        base_ref = data.pop("base", None)
    # 注释键不参与 argparse
    for k in list(data.keys()):
        if str(k).startswith("_comment"):
            data.pop(k, None)

    merged: dict = {}
    if base_ref:
        base_path = Path(str(base_ref)).expanduser()
        if not base_path.is_absolute():
            base_path = (p.parent / base_path).resolve()
        else:
            base_path = base_path.resolve()
        parent = _load_config_file(base_path, _stack=stack)
        merged.update(parent)
    merged.update(data)
    return merged


def _normalize_config_key(k: str) -> str:
    return (k or "").strip().replace("-", "_")


def _split_patterns(p: str) -> List[str]:
    parts = []
    for token in (p or "").replace("|", ",").split(","):
        s = token.strip()
        if s:
            parts.append(s)
    return parts


def _contains_any(line: str, patterns: List[str]) -> bool:
    if not patterns:
        return False
    s = (line or "").lower()
    for pat in patterns:
        if pat.lower() in s:
            return True
    return False


def _ipmi_sel_lines(text: str) -> Set[str]:
    out: Set[str] = set()
    for raw in (text or "").splitlines():
        s = raw.strip()
        if s:
            out.add(s)
    return out


def _ipmi_sel_list(logger: logging.Logger, timeout_s: float = 20.0) -> Tuple[int, str, str]:
    try:
        cp = _run(
            ["ipmitool", "sel", "list"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return cp.returncode, (cp.stdout or ""), (cp.stderr or "")
    except Exception as e:
        logger.warning("ipmitool sel list failed: %s", e)
        return 1, "", str(e)


def _ipmi_sel_clear(logger: logging.Logger, timeout_s: float = 30.0) -> bool:
    try:
        cp = _run(
            ["ipmitool", "sel", "clear"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if cp.returncode != 0:
            logger.warning(
                "ipmitool sel clear failed: rc=%s stdout=%s stderr=%s",
                cp.returncode,
                (cp.stdout or "").strip(),
                (cp.stderr or "").strip(),
            )
            return False
        logger.info("ipmitool sel clear ok")
        return True
    except Exception as e:
        logger.warning("ipmitool sel clear failed: %s", e)
        return False


def _ipmi_sel_monitor_loop(
    logger: logging.Logger,
    stop_event: threading.Event,
    on_error: Callable[[str], None],
    seen_lines: Set[str],
) -> None:
    patterns = ["bus uncorrectable error"]
    while not stop_event.is_set():
        rc, out, err = _ipmi_sel_list(logger, timeout_s=20.0)
        if rc == 0:
            lines = _ipmi_sel_lines(out)
            new_lines = lines.difference(seen_lines)
            for line in sorted(new_lines):
                if _contains_any(line, patterns):
                    on_error(f"检测到 IPMI SEL Bus Uncorrectable error: {line}")
                    return
            seen_lines.update(lines)
        else:
            logger.warning("ipmitool sel list rc=%s stderr=%s", rc, (err or "").strip())
        _sleep_with_stop(stop_event, 10.0)


def _dmesg_find_match(marker: str, patterns: List[str]) -> str:
    cp = _run(["dmesg"], capture_output=True, text=True, check=False, timeout=30)
    text_out = cp.stdout or ""
    lines = text_out.splitlines()
    if marker:
        idx = -1
        for i, line in enumerate(lines):
            if marker in line:
                idx = i
        if idx >= 0:
            lines = lines[idx + 1 :]
    for line in reversed(lines[-20000:]):
        if _contains_any(line, patterns):
            return line.strip()
    return ""


def _dump_dmesg(out_file: Path, logger: logging.Logger) -> None:
    try:
        cp = _run(["dmesg"], capture_output=True, text=True, check=False, timeout=30)
        out_file.write_text(cp.stdout or "", encoding="utf-8", errors="replace")
        logger.error("dmesg dumped to: %s", out_file)
    except Exception as e:
        logger.error("dmesg dump failed: %s", e)


def _nvidia_smi_sample(logger: logging.Logger) -> None:
    cp = _run(
        [
            "nvidia-smi",
            "--query-gpu=index,name,uuid,temperature.gpu,utilization.gpu,utilization.memory,memory.used,memory.total,power.draw,power.limit",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if cp.returncode != 0:
        logger.warning("nvidia-smi sample failed: rc=%s stderr=%s", cp.returncode, (cp.stderr or "").strip())
        return
    for line in (cp.stdout or "").splitlines():
        s = line.strip()
        if s:
            logger.info("SMI %s", s)


def _is_likely_killed_by_signal(rc: int) -> bool:
    if rc < 0:
        return True
    return rc in (130, 137, 143)


def _sleep_with_stop(stop_event: threading.Event, seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        if stop_event.is_set():
            return
        time.sleep(min(0.2, end - time.time()))


def _wait_nvidia_smi_ready(logger: logging.Logger, stop_event: threading.Event, timeout_s: float = 30.0) -> bool:
    end = time.time() + timeout_s
    while time.time() < end:
        if stop_event.is_set():
            return False
        cp = _run_cmd(["nvidia-smi", "-L"], logger, timeout=10)
        if cp.returncode == 0 and (cp.stdout or "").strip():
            return True
        _sleep_with_stop(stop_event, 1.0)
    return False


def _cooldown_after_kill_for_burn(stop_state: StopState, stop_event: threading.Event, logger: logging.Logger) -> None:
    if not stop_state.killed_recently(window_s=10.0):
        return
    with stop_state.lock:
        last = stop_state.last_kill_ts
    remaining = (last + 5.0) - time.time()
    if remaining > 0:
        logger.info("burn 启动前等待 GPU 驱动恢复: %.1fs", remaining)
        _sleep_with_stop(stop_event, remaining)
    if stop_event.is_set():
        return
    if not _wait_nvidia_smi_ready(logger, stop_event, timeout_s=30.0):
        logger.warning("burn 启动前等待 nvidia-smi 就绪超时(可能仍在恢复中)")


def _terminate_process(proc: subprocess.Popen, logger: logging.Logger) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=10)
        return
    except Exception:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception as e:
        logger.warning("kill failed: %s", e)
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass


def _start_logged_process(
    cmd: List[str],
    cwd: Path,
    logger: logging.Logger,
    stop_event: threading.Event,
    env: Optional[Dict[str, str]] = None,
    tee_path: Optional[Path] = None,
    kill_on_patterns: Optional[List[str]] = None,
    on_kill: Optional[Callable[[str], None]] = None,
) -> Tuple[subprocess.Popen, threading.Thread]:
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
        bufsize=1,
        preexec_fn=os.setsid,
        env=env,
    )
    reader = threading.Thread(
        target=_read_stream_lines,
        args=(proc, logger, stop_event, tee_path, kill_on_patterns, on_kill),
        daemon=True,
    )
    reader.start()
    return proc, reader


def _wait_process(proc: subprocess.Popen, logger: logging.Logger, stop_event: threading.Event) -> int:
    while proc.poll() is None:
        # burn 初始化异常会由读输出线程杀掉进程。杀掉后仍活着不能一直等，
        # 也不能把还没退出的进程当成 rc=0。
        if stop_event.is_set() or getattr(proc, "_kill_requested", False):
            _terminate_process(proc, logger)
            break
        time.sleep(0.2)
    rc = proc.poll()
    if rc is None:
        return 124
    return int(rc)


def _write_dmesg_marker(marker: str, logger: logging.Logger) -> bool:
    if not marker:
        return False
    try:
        with open("/dev/kmsg", "w", encoding="utf-8", errors="ignore") as f:
            f.write(f"{marker}\n")
        logger.info("dmesg marker written: %s", marker)
        return True
    except Exception as e:
        logger.warning("dmesg marker write failed: %s", e)
        return False


def _handle_cmd_rc(
    name: str,
    rc: int,
    cmd: List[str],
    logger: logging.Logger,
    stop_event: threading.Event,
    stop_state: StopState,
    exit_on_error: bool,
    enable_killer_mode: bool,
    enable_p2p: bool,
    enable_nccl: bool,
    on_error: Callable[[str], None],
    on_success: Callable[[], None],
) -> bool:
    if rc == 0:
        stop_state.reset_cmd_streak(name)
        on_success()
        return True

    likely_signal = _is_likely_killed_by_signal(rc)
    burn_ignore_rcs_when_killed = {123}
    ignore_by_killer = enable_killer_mode and stop_state.killed_recently() and (
        likely_signal or (name == "burn" and rc in burn_ignore_rcs_when_killed)
    )
    burn_killed_by_pattern = name == "burn" and stop_state.burn_killed_recently(window_s=10.0) and (
        likely_signal or (rc in burn_ignore_rcs_when_killed)
    )

    if ignore_by_killer:
        if burn_killed_by_pattern:
            with stop_state.lock:
                line = stop_state.last_burn_kill_line
            logger.warning("burn 命中初始化异常输出并已终止进程，且处于忽略窗口: rc=%s line=%s (忽略本次失败计数)", rc, line)
        else:
            logger.warning("%s 可能被 killer 影响: rc=%s (忽略本次失败计数)", name, rc)
        _sleep_with_stop(stop_event, 1.0)
        return True

    if burn_killed_by_pattern:
        with stop_state.lock:
            line = stop_state.last_burn_kill_line
        msg = f"burn 命中初始化异常输出后终止进程: rc={rc} line={line} cmd={cmd}"
    else:
        msg = f"{name} 异常退出: rc={rc} cmd={cmd}"

    logger.error("%s", msg)
    if exit_on_error:
        on_error(msg)
        return False

    threshold = 10
    streak = stop_state.inc_cmd_streak(name)
    if enable_killer_mode:
        remaining = max(0, threshold - streak)
        if name in ("p2p", "nccl"):
            p2p_s, nccl_s, _ = stop_state.get_cmd_streaks()
            p2p_rem = max(0, threshold - p2p_s)
            nccl_rem = max(0, threshold - nccl_s)
            if enable_p2p and enable_nccl:
                logger.warning(
                    "捕获异常计数: p2p=%s/%s(还剩%s) nccl=%s/%s(还剩%s)，两者都达到 %s 才触发退出",
                    p2p_s,
                    threshold,
                    p2p_rem,
                    nccl_s,
                    threshold,
                    nccl_rem,
                    threshold,
                )
            else:
                logger.warning("捕获异常计数: %s=%s/%s(还剩%s)", name, streak, threshold, remaining)
        elif name in ("iperf", "burn"):
            logger.warning("捕获异常计数: %s=%s/%s(还剩%s)，达到 %s 触发退出", name, streak, threshold, remaining, threshold)
        else:
            logger.warning("捕获异常计数: %s=%s/%s(还剩%s)", name, streak, threshold, remaining)
    if enable_killer_mode and streak >= threshold:
        p2p_s, nccl_s, _ = stop_state.get_cmd_streaks()
        if name == "iperf":
            on_error(f"iperf 连续失败 {streak} 次: {msg}")
            return False
        if name == "burn":
            on_error(f"burn 连续失败 {streak} 次: {msg}")
            return False
        if enable_p2p and enable_nccl:
            if p2p_s >= threshold and nccl_s >= threshold:
                on_error(f"p2p 和 nccl 均连续失败 >=10 次: p2p={p2p_s} nccl={nccl_s}")
                return False
        elif enable_p2p and (not enable_nccl):
            if name == "p2p":
                on_error(f"p2p 连续失败 {streak} 次: {msg}")
                return False
        elif enable_nccl and (not enable_p2p):
            if name == "nccl":
                on_error(f"nccl 连续失败 {streak} 次: {msg}")
                return False

    _sleep_with_stop(stop_event, 1.0)
    return True


def _repeat_cmd_loop(
    name: str,
    cmd: List[str],
    cwd: Path,
    logger: logging.Logger,
    stop_event: threading.Event,
    exit_on_error: bool,
    stop_state: StopState,
    enable_killer_mode: bool,
    enable_p2p: bool,
    enable_nccl: bool,
    on_error: Callable[[str], None],
    tee_path: Optional[Path] = None,
    max_rounds: int = 0,
    nccl_random_range: Optional[Tuple[int, int]] = None,
    gpu_index_pool: Optional[List[int]] = None,
) -> None:
    try:
        from .ms_types import _pick_nccl_gpu_subset, _sync_nccl_cmd_list_gpu_count

        burn_kill_patterns = [
            "cuinit returned 304",
            "couldn't init cuda",
            "couldn't init a gpu test",
            "os call failed or operation not supported on this os",
            "initialization error",
        ]
        round_idx = 0
        while not stop_event.is_set():
            if max_rounds > 0 and round_idx >= max_rounds:
                return
            round_idx += 1
            run_cmd = list(cmd)
            env = None
            if name == "nccl":
                env = os.environ.copy()
                env["NCCL_P2P_LEVEL"] = "SYS"
                if nccl_random_range is not None:
                    pool = list(gpu_index_pool or [])
                    if not pool:
                        on_error("nccl-random-gpus 已启用但 GPU pool 为空")
                        return
                    lo, hi = nccl_random_range
                    chosen = _pick_nccl_gpu_subset(pool, lo, hi)
                    if not chosen:
                        on_error(f"nccl-random-gpus 抽卡失败 pool={pool} range={lo}-{hi}")
                        return
                    cvd = ",".join(str(x) for x in chosen)
                    env["CUDA_VISIBLE_DEVICES"] = cvd
                    run_cmd = _sync_nccl_cmd_list_gpu_count(run_cmd, len(chosen))
                    logger.info(
                        "nccl random GPUs round=%s pick=%s CUDA_VISIBLE_DEVICES=%s -g=%s cmd=%s",
                        round_idx, chosen, cvd, len(chosen), run_cmd,
                    )
            if enable_killer_mode and name == "burn":
                _cooldown_after_kill_for_burn(stop_state, stop_event, logger)
            try:
                on_kill = None
                if name == "burn":
                    on_kill = stop_state.mark_burn_kill
                proc, _ = _start_logged_process(
                    run_cmd,
                    cwd,
                    logger,
                    stop_event,
                    env=env,
                    tee_path=tee_path,
                    kill_on_patterns=burn_kill_patterns if name == "burn" else None,
                    on_kill=on_kill,
                )
            except Exception as e:
                msg = f"{name} 启动失败: {e} cmd={run_cmd} cwd={cwd}"
                logger.error("%s", msg)
                on_error(msg)
                return
            rc = _wait_process(proc, logger, stop_event)
            if stop_event.is_set():
                return
            if not _handle_cmd_rc(
                name=name,
                rc=rc,
                cmd=run_cmd,
                logger=logger,
                stop_event=stop_event,
                stop_state=stop_state,
                exit_on_error=exit_on_error,
                enable_killer_mode=enable_killer_mode,
                enable_p2p=enable_p2p,
                enable_nccl=enable_nccl,
                on_error=on_error,
                on_success=lambda: logger.info("%s round=%s completed", name, round_idx),
            ):
                return
    except Exception as e:
        msg = f"{name} worker 异常: {e}"
        logger.error("%s", msg)
        on_error(msg)
        return


def _resolve_cmd_tools(cmd_str: str) -> str:
    """Expand short tool names in cmd via comm.tool_resolve.

    Local layout: reboot/lt_stress/mixed_stress/core → parents[3]=reboot.
    Remote upload: /home/lt_stress/{mixed_stress,comm} → parents[2]=remote_dir
    (PYTHONPATH also set to remote_dir by remote_runner).
    """
    text = cmd_str or ""
    here = Path(__file__).resolve()
    roots = []
    for idx in (3, 2, 1):
        try:
            roots.append(here.parents[idx])
        except IndexError:
            pass
    env_root = (os.environ.get("LT_STRESS_ROOT") or os.environ.get("REBOOT_ROOT") or "").strip()
    if env_root:
        roots.insert(0, Path(env_root))
    # Already on sys.path / PYTHONPATH
    roots.append(Path("."))
    seen = set()
    last_err: Optional[BaseException] = None
    for root in roots:
        key = str(root.resolve()) if root.exists() else str(root)
        if key in seen:
            continue
        seen.add(key)
        if key not in sys.path:
            sys.path.insert(0, key)
        try:
            from comm.tool_resolve import resolve_cmd_line
            return resolve_cmd_line(text)
        except Exception as e:
            last_err = e
            continue
    if last_err is not None and text.strip() and "/" not in text.split()[0]:
        # keep short name; caller validation will report clearly
        pass
    return text


def _validate_cmd_exists(cmd_str: str, logger: logging.Logger) -> bool:
    cmd_str = _resolve_cmd_tools(cmd_str)
    try:
        parts = shlex.split(cmd_str)
    except Exception as e:
        logger.error("命令不可解析: %r err=%s", cmd_str, e)
        return False
    if not parts:
        logger.error("命令为空: %r", cmd_str)
        return False
    # Skip env KEY=VAL prefixes
    i = 0
    if parts and os.path.basename(parts[0]) == "env":
        i = 1
    while i < len(parts) and "=" in parts[i] and not parts[i].startswith("-"):
        i += 1
    if i >= len(parts):
        logger.error("命令缺少可执行文件: %r", cmd_str)
        return False
    exe = parts[i]
    if os.path.isabs(exe) or "/" in exe:
        if not Path(exe).exists():
            logger.error("命令不存在: %s (from %r)", exe, cmd_str)
            return False
        return True
    if shutil.which(exe) is None:
        logger.error("命令不可用(未在 PATH 中找到): %s (from %r)", exe, cmd_str)
        return False
    return True


def _split_cmd(cmd_str: str) -> List[str]:
    try:
        return shlex.split(cmd_str or "")
    except Exception:
        return []


def _validate_enabled_cmds(
    items: List[Tuple[str, bool, str]],
    logger: logging.Logger,
    on_error: Callable[[str], None],
) -> bool:
    for name, enabled, cmd_str in items:
        if not enabled:
            continue
        if not _validate_cmd_exists(cmd_str, logger):
            on_error(f"{name} 命令不存在或不可用: {cmd_str!r}")
            return False
    return True


def _scenario_phase_label(cfg: "RuntimeConfig") -> str:
    if cfg.enable_p2p and cfg.enable_nccl:
        return "P2P_NCCL"
    if cfg.enable_p2p:
        return "P2P"
    return "NCCL"
