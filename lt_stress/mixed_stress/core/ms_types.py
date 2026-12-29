import argparse
import glob
import json
import logging
import os
import random
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Callable, List, Dict, Tuple, Set

try:
    import tomllib  # type: ignore
except Exception:
    tomllib = None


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


def _extract_nccl_gpu_count(cmd: str) -> Optional[int]:
    try:
        tokens = shlex.split(cmd or "")
    except Exception:
        return None
    for i, t in enumerate(tokens):
        if t in ("-g", "--gpus", "--ngpus", "--nGPUs"):
            if i + 1 < len(tokens):
                v = (tokens[i + 1] or "").strip()
                if v.isdigit():
                    return int(v)
        if t.startswith("-g"):
            v = t[2:]
            if v.startswith("="):
                v = v[1:]
            if v.isdigit():
                return int(v)
        if t.startswith("--gpus=") or t.startswith("--ngpus=") or t.startswith("--nGPUs="):
            v = t.split("=", 1)[-1].strip()
            if v.isdigit():
                return int(v)
    return None


def _sync_nccl_cmd_gpu_count(cmd: str, gpu_count: int) -> str:
    try:
        tokens = shlex.split(cmd or "")
    except Exception:
        return cmd
    if not tokens:
        return cmd

    desired = int(gpu_count)
    if desired <= 0:
        desired = 1

    is_nccl = any(("all_reduce_perf" in t) or ("nccl-tests" in t) for t in tokens)
    out: List[str] = []
    i = 0
    changed = False
    has_g = False
    while i < len(tokens):
        t = tokens[i]
        if t in ("-g", "--gpus", "--ngpus", "--nGPUs"):
            has_g = True
            out.append(t)
            if i + 1 < len(tokens):
                out.append(str(desired))
                i += 2
                changed = True
                continue
            out.append(str(desired))
            i += 1
            changed = True
            continue
        if t.startswith("-g"):
            v = t[2:]
            vv = v[1:] if v.startswith("=") else v
            if vv.isdigit():
                has_g = True
                out.extend(["-g", str(desired)])
                i += 1
                changed = True
                continue
        if t.startswith("--gpus=") or t.startswith("--ngpus=") or t.startswith("--nGPUs="):
            v = t.split("=", 1)[-1].strip()
            if v.isdigit():
                has_g = True
                key = t.split("=", 1)[0]
                out.append(f"{key}={desired}")
                i += 1
                changed = True
                continue
        out.append(t)
        i += 1

    if (not has_g) and is_nccl:
        out.extend(["-g", str(desired)])
        changed = True

    if not changed:
        return cmd
    return shlex.join(out)


def _sync_nccl_cmd_list_gpu_count(cmd: List[str], gpu_count: int) -> List[str]:
    synced = _sync_nccl_cmd_gpu_count(shlex.join(list(cmd or [])), int(gpu_count))
    try:
        return shlex.split(synced)
    except Exception:
        return list(cmd or [])


def _parse_nccl_random_gpus(spec: str) -> Optional[Tuple[int, int]]:
    """解析 --nccl-random-gpus：''=关闭；'4'=固定抽4张；'2-6'=每轮张数∈[2,6]。"""
    s = str(spec or "").strip()
    if not s:
        return None
    if "-" in s:
        a, b = s.split("-", 1)
        lo = int(a.strip())
        hi = int(b.strip())
    else:
        lo = hi = int(s)
    if lo < 1 or hi < lo:
        raise ValueError(f"非法 nccl-random-gpus={spec!r}，需为正整数或 min-max 且 min<=max")
    return lo, hi


def _gpu_index_pool(gpu_count: int) -> List[int]:
    """可选 GPU 物理下标：优先继承环境 CUDA_VISIBLE_DEVICES，否则 0..gpu_count-1。"""
    raw = os.environ.get("CUDA_VISIBLE_DEVICES", "").strip()
    if raw:
        idxs: List[int] = []
        for p in raw.split(","):
            p = p.strip()
            if p.isdigit():
                idxs.append(int(p))
        if idxs:
            return idxs
    n = max(1, int(gpu_count or 1))
    return list(range(n))


def _pick_nccl_gpu_subset(pool: List[int], lo: int, hi: int) -> List[int]:
    """从 pool 随机抽 [lo,hi] 张（夹到 pool 大小），升序返回。"""
    if not pool:
        return []
    hi_c = min(int(hi), len(pool))
    lo_c = min(max(1, int(lo)), hi_c)
    k = random.randint(lo_c, hi_c)
    return sorted(random.sample(pool, k))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="GPU 混合压测自动化：启动压测 + 周期性杀进程 + 掉卡监控")
    parser.add_argument("--config", default="", help="配置文件路径（支持 JSON/TOML；建议用 mixed_stress_config.json，勿命名为 config.json 以免与 diagnostics 冲突；命令行优先）")
    parser.add_argument("--workdir", default=str(Path(__file__).resolve().parent.parent), help="混合压测目录")
    parser.add_argument("--log-dir", default="",
                        help="日志根目录（默认 workdir/logs；每次运行自动创建 logs/YYYYMMDDHHMMSS_<tag>/）")
    parser.add_argument("--gpu-count", type=int, default=8, help="期望 GPU 数量（默认 8，用于掉卡检测基准）")
    parser.add_argument("--plan", choices=["random", "scenario"], default="random", help="random: 原有随机压测; scenario: 按步骤执行")
    parser.add_argument("--only-kill", action="store_true", help="仅执行杀进程+监控，不启动压测命令")
    parser.add_argument("--press-mode", choices=["internal", "script"], default="internal", help="压测执行方式")
    parser.add_argument("--press", default="./gpu_press.sh", help="script 模式下的压测脚本路径")
    parser.add_argument(
        "--p2p-cmd",
        default="/home/node1/cuda-samples-13.0/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
        help="internal 模式下的 P2P 测试命令",
    )
    parser.add_argument(
        "--nccl-cmd",
        default="/home/node1/nccl-tests-master/build/all_reduce_perf -b 8 -e 4G -f 2",
        help="internal 模式下的 NCCL 测试命令",
    )
    parser.add_argument(
        "--nccl-random-gpus",
        default="",
        help="NCCL 每轮随机选卡：空=关闭；'4'=固定抽4张；'2-6'=每轮张数∈[2,6]。"
             "仅影响 NCCL（设 CUDA_VISIBLE_DEVICES 并同步 -g）；P2P/burn 与掉卡基准仍用全卡 gpu_count",
    )
    parser.add_argument(
        "--burn-cmd",
        default="/opt/stress_for_verification/gpu-burn/gpu_burn 200",
        help="internal 模式下的 GPU Burn 命令",
    )
    # Boolean pairs: config may set no_*=true via set_defaults; CLI opposite flag can turn back on
    parser.add_argument("--kill", dest="no_kill", action="store_false",
                        help="启动 kill 循环（覆盖配置里的 no_kill）")
    parser.add_argument("--no-kill", dest="no_kill", action="store_true", help="不启动 kill 循环")
    parser.set_defaults(no_kill=False)
    parser.add_argument("--kill-in-scenario", dest="kill_in_scenario", action="store_true",
                        help="scenario 模式也启动 kill 循环")
    parser.add_argument("--no-kill-in-scenario", dest="kill_in_scenario", action="store_false",
                        help="scenario 模式关闭 kill（覆盖配置 kill_in_scenario）")
    parser.set_defaults(kill_in_scenario=False)
    parser.add_argument("--killer-interval", type=float, default=3.0, help="fuser 后到下一轮前的等待秒数")
    parser.add_argument("--killer-sleep-min", type=int, default=19, help="kill 循环随机睡眠最小秒数")
    parser.add_argument("--killer-sleep-max", type=int, default=21, help="kill 循环随机睡眠最大秒数")
    parser.add_argument("--monitor-interval", type=float, default=1.0, help="nvidia-smi 轮询间隔秒数")
    parser.add_argument(
        "--temp-interval",
        type=float,
        default=60.0,
        help="Switch 温度/频率采样间隔秒数",
    )
    parser.add_argument(
        "--no-switch-temp",
        action="store_true",
        help="关闭 Switch 温度和频率采集",
    )
    parser.add_argument("--stop-on-drop", dest="stop_on_drop", action="store_true",
                        help="检测到掉卡/匹配 dmesg 后停止")
    parser.add_argument("--no-stop-on-drop", dest="stop_on_drop", action="store_false",
                        help="检测到掉卡也不停止")
    parser.set_defaults(stop_on_drop=True)
    parser.add_argument(
        "--duration", type=float, default=0.0,
        help="总运行时长(秒)，0=一直跑；scenario 下若未另指定 --phase-duration，"
             "则各阶段时长也同步为此值",
    )
    parser.add_argument(
        "--dmesg-pattern",
        default="GPU has fallen off the bus|NVRM|Xid|RmInitAdapter failed|rm_init_adapter|CmpltTo",
        help="dmesg 关键字匹配（支持用 | 或 , 分隔多个关键字）",
    )

    parser.add_argument(
        "--diag-profile",
        type=int,
        choices=[0, 1],
        default=0,
        help="diagnostics 开关：0关闭；1开启（测试前执行一次 cs 配置）",
    )
    parser.add_argument(
        "--diag-zip",
        default="",
        help="diagnostics zip 路径（相对路径以 workdir 为基准）。"
             "留空则用 comm/tools 里 lab_config.yaml diagnostics_tools 指定的包",
    )
    parser.add_argument(
        "--crosslink",
        default="",
        metavar="SPEC",
        help='fabric：auto、crosslink.json、或六个整数如 "0 20 0 1 4 0"。'
             "未传则不配置。写了才在开跑前 cs set；已有 F-USP/F-DSP 则不改",
    )
    parser.add_argument(
        "--diag-cs-config",
        default="",
        help="兼容旧参数：等同 --crosslink <crosslink.json>；"
             "优先使用 --crosslink。未传则不配置",
    )

    parser.add_argument("--iperf-script", default="./iperf_press.sh", help="iperf 压测脚本路径（同机双口 netns 版本）")
    parser.add_argument("--iperf-bdf1", default="", help="iperf 本机网口1 的 BDF (例如 0a:00.0)")
    parser.add_argument("--iperf-bdf2", default="", help="iperf 本机网口2 的 BDF (例如 0a:00.1)")
    parser.add_argument("--iperf-base-ip", default="10.0.0", help="iperf 使用的网段前缀，例如 10.0.0（会使用 .1/.2）")
    parser.add_argument("--iperf-port", type=int, default=5201, help="iperf3 端口")
    parser.add_argument("--iperf-parallel", type=int, default=1, help="iperf3 并发流数量(-P)")
    parser.add_argument("--iperf-time", type=int, default=200, help="iperf3 单次时长(秒)(-t)")
    parser.add_argument("--iperf-interval", type=int, default=1, help="iperf3 每轮间隔(秒)")
    parser.add_argument("--iperf", dest="no_iperf", action="store_false",
                        help="保留参数。套件内打流已去掉，传入也不会启动 iperf")
    parser.add_argument("--no-iperf", dest="no_iperf", action="store_true",
                        help="保留参数。套件内打流已去掉")
    parser.set_defaults(no_iperf=True)

    parser.add_argument(
        "--phase-duration", type=float, default=7200.0,
        help="scenario 每个阶段运行时长(秒)；不传时可用 --duration 覆盖",
    )
    parser.add_argument("--phase-p2p-nccl-repeats", type=int, default=2, help="P2P+NCCL+iperf 阶段重复次数")
    parser.add_argument("--phase-burn-repeats", type=int, default=2, help="burn+iperf 阶段重复次数")
    parser.add_argument("--p2p", dest="no_p2p", action="store_false",
                        help="启用 P2P（覆盖配置 no_p2p）")
    parser.add_argument("--no-p2p", dest="no_p2p", action="store_true",
                        help="不运行 P2P（仅跑 NCCL all_reduce 等）")
    parser.set_defaults(no_p2p=False)
    parser.add_argument("--nccl", dest="no_nccl", action="store_false",
                        help="启用 NCCL（覆盖配置 no_nccl）")
    parser.add_argument("--no-nccl", dest="no_nccl", action="store_true",
                        help="scenario 模式不运行 NCCL（仅跑 P2P）")
    parser.set_defaults(no_nccl=False)
    parser.add_argument("--burn", dest="no_burn", action="store_false",
                        help="启用 GPU Burn（覆盖配置/入口默认的 --no-burn）")
    parser.add_argument("--no-burn", dest="no_burn", action="store_true",
                        help="scenario 模式不运行 GPU Burn（跳过 burn 阶段）")
    parser.set_defaults(no_burn=False)
    return parser


def _nvidia_smi_gpus(logger: logging.Logger) -> List[str]:
    try:
        cp = _run(["nvidia-smi", "-L"], capture_output=True, text=True, check=False, timeout=30)
    except Exception as e:
        logger.warning("nvidia-smi -L failed: err=%s", e)
        return []
    if cp.returncode != 0:
        logger.warning("nvidia-smi -L failed: rc=%s stderr=%s", cp.returncode, (cp.stderr or "").strip())
        return []
    gpus = []
    for line in (cp.stdout or "").splitlines():
        if line.startswith("GPU "):
            gpus.append(line.strip())
    return gpus


def _cuda_visible_devices_gpu_count() -> Optional[int]:
    raw = os.environ.get("CUDA_VISIBLE_DEVICES")
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    parts = [p.strip() for p in s.split(",") if p.strip()]
    if not parts:
        return None
    return len(parts)


def _detect_gpu_count(logger: logging.Logger) -> Optional[int]:
    cvd_count = _cuda_visible_devices_gpu_count()
    if cvd_count is not None and cvd_count > 0:
        logger.info("从 CUDA_VISIBLE_DEVICES 检测 GPU 数量=%s", cvd_count)
        return int(cvd_count)
    gpus = _nvidia_smi_gpus(logger)
    if gpus:
        logger.info("从 nvidia-smi -L 检测 GPU 数量=%s", len(gpus))
        return int(len(gpus))
    return None


class RuntimeConfig:
    def __init__(
        self,
        workdir: Path,
        log_dir: Path,
        gpu_count: int,
        press_script: Path,
        press_mode: str,
        p2p_cmd: str,
        nccl_cmd: str,
        burn_cmd: str,
        iperf_script: Path,
        iperf_bdf1: str,
        iperf_bdf2: str,
        iperf_base_ip: str,
        iperf_port: int,
        iperf_parallel: int,
        iperf_time_s: int,
        iperf_interval_s: int,
        enable_iperf: bool,
        plan: str,
        phase_p2p_nccl_repeats: int,
        phase_burn_repeats: int,
        phase_duration_s: float,
        enable_p2p: bool,
        enable_nccl: bool,
        enable_burn: bool,
        kill_in_scenario: bool,
        exit_on_cmd_error: bool,
        enable_killer: bool,
        killer_interval_s: float,
        killer_sleep_min_s: int,
        killer_sleep_max_s: int,
        monitor_interval_s: float,
        stop_on_drop: bool,
        duration_s: float,
        dmesg_pattern: str,
        dmesg_start_marker: str,
        diag_profile: int,
        diag_zip: Path,
        diag_cs_config: Optional[Path],
        crosslink: str = "",
        nccl_random_gpus: str = "",
    ):
        self.workdir = workdir
        self.log_dir = log_dir
        self.gpu_count = int(gpu_count)
        self.press_script = press_script
        self.press_mode = str(press_mode)
        self.p2p_cmd = str(p2p_cmd)
        self.nccl_cmd = str(nccl_cmd)
        self.burn_cmd = str(burn_cmd)
        self.nccl_random_gpus = str(nccl_random_gpus or "")
        self.iperf_script = iperf_script
        self.iperf_bdf1 = str(iperf_bdf1 or "")
        self.iperf_bdf2 = str(iperf_bdf2 or "")
        self.iperf_base_ip = str(iperf_base_ip or "")
        self.iperf_port = int(iperf_port)
        self.iperf_parallel = int(iperf_parallel)
        self.iperf_time_s = int(iperf_time_s)
        self.iperf_interval_s = int(iperf_interval_s)
        self.enable_iperf = bool(enable_iperf)
        self.plan = str(plan)
        self.phase_p2p_nccl_repeats = int(phase_p2p_nccl_repeats)
        self.phase_burn_repeats = int(phase_burn_repeats)
        self.phase_duration_s = float(phase_duration_s)
        self.enable_p2p = bool(enable_p2p)
        self.enable_nccl = bool(enable_nccl)
        self.enable_burn = bool(enable_burn)
        self.kill_in_scenario = bool(kill_in_scenario)
        self.exit_on_cmd_error = bool(exit_on_cmd_error)
        self.enable_killer = bool(enable_killer)
        self.killer_interval_s = float(killer_interval_s)
        self.killer_sleep_min_s = int(killer_sleep_min_s)
        self.killer_sleep_max_s = int(killer_sleep_max_s)
        self.monitor_interval_s = float(monitor_interval_s)
        self.stop_on_drop = bool(stop_on_drop)
        self.duration_s = float(duration_s)
        self.dmesg_pattern = str(dmesg_pattern or "")
        self.dmesg_start_marker = str(dmesg_start_marker or "")
        self.diag_profile = int(diag_profile)
        self.diag_zip = diag_zip
        self.diag_cs_config = diag_cs_config
        self.crosslink = str(crosslink or "")


class StopState:
    def __init__(self):
        self.drop_detected = False
        self.dmesg_detected = False
        self.drop_reason = ""
        self.dmesg_line = ""
        self.count_missing_count = 0
        self.p2p_fail_streak = 0
        self.nccl_fail_streak = 0
        self.iperf_fail_streak = 0
        self.burn_fail_streak = 0
        self.last_kill_ts = 0.0
        self.last_burn_kill_ts = 0.0
        self.last_burn_kill_line = ""
        self.lock = threading.Lock()

    def set_drop(self, reason: str) -> None:
        with self.lock:
            self.drop_detected = True
            self.drop_reason = reason

    def set_dmesg(self, line: str) -> None:
        with self.lock:
            if self.dmesg_detected:
                return
            self.dmesg_detected = True
            self.dmesg_line = line

    def should_stop(self) -> bool:
        with self.lock:
            return self.drop_detected and self.dmesg_detected

    def reset_cmd_streak(self, name: str) -> None:
        with self.lock:
            if name == "p2p":
                self.p2p_fail_streak = 0
            elif name == "nccl":
                self.nccl_fail_streak = 0
            elif name == "iperf":
                self.iperf_fail_streak = 0
            elif name == "burn":
                self.burn_fail_streak = 0

    def inc_cmd_streak(self, name: str) -> int:
        with self.lock:
            if name == "p2p":
                self.p2p_fail_streak += 1
                return self.p2p_fail_streak
            if name == "nccl":
                self.nccl_fail_streak += 1
                return self.nccl_fail_streak
            if name == "iperf":
                self.iperf_fail_streak += 1
                return self.iperf_fail_streak
            if name == "burn":
                self.burn_fail_streak += 1
                return self.burn_fail_streak
            return 0

    def get_cmd_streaks(self) -> Tuple[int, int, int]:
        with self.lock:
            return (self.p2p_fail_streak, self.nccl_fail_streak, self.iperf_fail_streak)

    def mark_kill(self) -> None:
        with self.lock:
            self.last_kill_ts = time.time()

    def killed_recently(self, window_s: float = 10.0) -> bool:
        with self.lock:
            return (time.time() - self.last_kill_ts) <= window_s

    def mark_burn_kill(self, line: str) -> None:
        with self.lock:
            self.last_burn_kill_ts = time.time()
            self.last_burn_kill_line = (line or "")[:500]

    def burn_killed_recently(self, window_s: float = 10.0) -> bool:
        with self.lock:
            return (time.time() - self.last_burn_kill_ts) <= window_s
