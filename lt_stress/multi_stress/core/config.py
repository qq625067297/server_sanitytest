#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import argparse
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .utils import load_config_file, parse_duration, sync_nccl_gpu_count


@dataclass
class JobSpec:
    name: str
    cmd: str
    duration_s: float
    enabled: bool = True
    # If True, do not auto-restart when process exits early (e.g. intentional one-shot)
    no_restart: bool = False


@dataclass
class MultiConfig:
    mode: str = "serial"  # serial | parallel
    duration_s: float = 72 * 3600
    item_duration_s: float = 1800
    temp_interval_s: float = 60
    gpu_count: int = 0
    workdir: Path = field(default_factory=lambda: Path("."))
    log_dir: Path = field(default_factory=lambda: Path("./logs"))
    dmesg_pattern: str = (
        "GPU has fallen off the bus|Xid|RmInitAdapter failed|rm_init_adapter|CmpltTo"
    )
    stop_on_fail: bool = True
    stop_on_drop: bool = True
    diag_zip: str = ""
    enable_switch_temp: bool = True
    # 空字符串且 crosslink 为空：不设置 fabric，只在开跑前 cs get 打印可用口
    crosslink_json: str = ""
    crosslink: List[int] = field(default_factory=list)
    jobs: List[JobSpec] = field(default_factory=list)


def _as_bool(v: Any, default: bool = False) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on", "y"):
        return True
    if s in ("0", "false", "no", "off", "n"):
        return False
    return default


def _shared_diag_zip() -> str:
    """comm/tools zip named by lab_config diagnostics_tools."""
    try:
        from lt_stress.diag_resolve import diagnostics_zip_candidates
    except Exception:
        root = Path(__file__).resolve().parents[2]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        try:
            from diag_resolve import diagnostics_zip_candidates  # type: ignore
        except Exception:
            reboot = Path(__file__).resolve().parents[3]
            if str(reboot) not in sys.path:
                sys.path.insert(0, str(reboot))
            from lt_stress.diag_resolve import diagnostics_zip_candidates
    found = diagnostics_zip_candidates()
    return str(found[0]) if found else ""


def _resolve_path(p: str, base: Path) -> Path:
    path = Path(p).expanduser()
    if not path.is_absolute():
        path = (base / path).resolve()
    else:
        path = path.resolve()
    return path


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="multi_stress: 可配置轮替/并压测（p2p/all_reduce/alltoall/gpu_burn 等）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--config", default="", help="配置文件路径（JSON/TOML）")
    p.add_argument("--workdir", default="", help="工作目录（相对路径基准，默认脚本目录）")
    p.add_argument("--log-dir", default="./logs", help="日志根目录")
    p.add_argument(
        "--mode",
        choices=["serial", "parallel", "concurrent"],
        default="",
        help="serial=轮替串行；parallel/concurrent=并发",
    )
    p.add_argument("--duration", default="", help="总时长，如 72h / 259200")
    p.add_argument(
        "--item-duration",
        default="",
        help="单项时长（如 30m / 600）；命令行传入时覆盖配置里 jobs[].duration",
    )
    p.add_argument("--temp-interval", default="", help="Switch 温度/频率采样间隔，如 60 / 1h")
    p.add_argument("--gpu-count", type=int, default=-1, help="GPU 数量（0=自动探测；同步到 nccl -g）")
    p.add_argument("--dmesg-pattern", default="", help="每轮结束后扫描的 dmesg 关键字")
    p.add_argument("--stop-on-fail", dest="stop_on_fail", action="store_true", default=None)
    p.add_argument("--no-stop-on-fail", dest="stop_on_fail", action="store_false")
    p.add_argument("--stop-on-drop", dest="stop_on_drop", action="store_true", default=None)
    p.add_argument("--no-stop-on-drop", dest="stop_on_drop", action="store_false")
    p.add_argument(
        "--diag-zip",
        default="",
        help="diagnostics zip。留空则用 comm/tools 里 lab_config.yaml diagnostics_tools 指定的包",
    )
    p.add_argument("--no-switch-temp", action="store_true", help="关闭 Switch 温度和频率采集")
    p.add_argument(
        "--crosslink",
        default="",
        metavar="SPEC",
        help='设置 fabric，一个参数：auto、crosslink.json、'
             '或六个整数如 --crosslink "0 20 0 1 4 0"',
    )
    p.add_argument(
        "--no-fabric",
        action="store_true",
        help="不设置 fabric（仍执行 cs get 并打印可用口）",
    )

    # Convenience single-job overrides
    p.add_argument("--p2p-cmd", default="", help="p2pBandwidthLatencyTest 命令")
    p.add_argument("--all-reduce-cmd", default="", help="all_reduce_perf 命令")
    p.add_argument("--alltoall-cmd", default="", help="alltoall_perf 命令")
    p.add_argument("--burn-cmd", default="", help="gpu_burn 命令（可含秒数，运行时会按时长重写）")

    p.add_argument(
        "--job",
        action="append",
        default=[],
        help="自定义任务，可重复：name:duration:cmd  例：p2p:30m:/path/to/p2pBandwidthLatencyTest",
    )
    p.add_argument(
        "--disable-job",
        action="append",
        default=[],
        help="禁用配置中的任务名，可重复",
    )
    return p


def _parse_job_cli(spec: str, default_duration: float) -> JobSpec:
    # name:duration:cmd  OR name:cmd (duration default)
    parts = spec.split(":", 2)
    if len(parts) < 2:
        raise ValueError(f"--job 格式错误: {spec}（期望 name:cmd 或 name:duration:cmd）")
    if len(parts) == 2:
        name, cmd = parts
        duration_s = default_duration
    else:
        name, dur, cmd = parts
        # if middle looks like duration use it; else treat as name:cmd with colon in cmd
        try:
            duration_s = parse_duration(dur)
        except Exception:
            name = parts[0]
            cmd = parts[1] + ":" + parts[2]
            duration_s = default_duration
    name = name.strip()
    cmd = cmd.strip()
    if not name or not cmd:
        raise ValueError(f"--job 缺少 name/cmd: {spec}")
    return JobSpec(name=name, cmd=cmd, duration_s=float(duration_s))


def _jobs_from_config(data: Dict, default_duration: float) -> List[JobSpec]:
    jobs: List[JobSpec] = []
    raw = data.get("jobs")
    if isinstance(raw, list) and raw:
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            cmd = str(item.get("cmd") or item.get("command") or "").strip()
            if not name or not cmd:
                continue
            dur = item.get("duration_s", item.get("duration", default_duration))
            if isinstance(dur, str):
                duration_s = parse_duration(dur)
            else:
                duration_s = float(dur)
            jobs.append(
                JobSpec(
                    name=name,
                    cmd=cmd,
                    duration_s=duration_s,
                    enabled=_as_bool(item.get("enabled", True), True),
                    no_restart=_as_bool(item.get("no_restart", False), False),
                )
            )
        return jobs

    # Legacy flat keys
    mapping = [
        ("p2p", "p2p_cmd"),
        ("all_reduce", "all_reduce_cmd"),
        ("alltoall", "alltoall_cmd"),
        ("gpu_burn", "burn_cmd"),
    ]
    for name, key in mapping:
        cmd = str(data.get(key) or "").strip()
        if not cmd:
            continue
        dur_key = f"{name}_duration"
        dur = data.get(dur_key, data.get("item_duration_s", default_duration))
        if isinstance(dur, str):
            duration_s = parse_duration(dur)
        else:
            duration_s = float(dur or default_duration)
        jobs.append(JobSpec(name=name, cmd=cmd, duration_s=duration_s))
    return jobs


def resolve_config(argv: Optional[List[str]] = None) -> MultiConfig:
    parser = build_parser()
    # Pre-parse --config / --workdir for defaults
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", default="")
    pre.add_argument("--workdir", default="")
    pre_args, _ = pre.parse_known_args(argv)

    script_dir = Path(__file__).resolve().parent.parent
    workdir = Path(pre_args.workdir).expanduser() if pre_args.workdir else script_dir
    if not workdir.is_absolute():
        workdir = (Path.cwd() / workdir).resolve()
    else:
        workdir = workdir.resolve()

    cfg_data: Dict[str, Any] = {}
    if pre_args.config:
        cfg_path = _resolve_path(pre_args.config, workdir)
        cfg_data = load_config_file(cfg_path)
        # relative paths in config are relative to config file dir for extends already;
        # for other paths use workdir unless absolute

    parser.set_defaults(
        log_dir=str(cfg_data.get("log_dir", "./logs")),
        mode=str(cfg_data.get("mode", "serial")),
        duration=str(cfg_data.get("duration", cfg_data.get("duration_s", "72h"))),
        item_duration=str(cfg_data.get("item_duration", cfg_data.get("item_duration_s", "30m"))),
        temp_interval=str(cfg_data.get("temp_interval", cfg_data.get("temp_interval_s", "60"))),
        gpu_count=int(cfg_data.get("gpu_count", 0) or 0),
        dmesg_pattern=str(
            cfg_data.get(
                "dmesg_pattern",
                "GPU has fallen off the bus|Xid|RmInitAdapter failed|rm_init_adapter|CmpltTo",
            )
        ),
        stop_on_fail=_as_bool(cfg_data.get("stop_on_fail", True), True),
        stop_on_drop=_as_bool(cfg_data.get("stop_on_drop", True), True),
        diag_zip=str(cfg_data.get("diag_zip", "") or ""),
        p2p_cmd=str(cfg_data.get("p2p_cmd", "") or ""),
        all_reduce_cmd=str(cfg_data.get("all_reduce_cmd", "") or ""),
        alltoall_cmd=str(cfg_data.get("alltoall_cmd", "") or ""),
        burn_cmd=str(cfg_data.get("burn_cmd", "") or ""),
    )

    args = parser.parse_args(argv)

    if args.workdir:
        workdir = _resolve_path(args.workdir, Path.cwd())

    item_duration_s = parse_duration(args.item_duration or "30m")
    duration_s = parse_duration(args.duration or "72h")
    temp_interval_s = parse_duration(args.temp_interval or "60")

    mode = str(args.mode or "serial").strip().lower()
    if mode == "concurrent":
        mode = "parallel"
    if mode not in ("serial", "parallel"):
        raise ValueError(f"unsupported mode: {mode}")

    jobs = _jobs_from_config(cfg_data, item_duration_s)

    # 配置里 jobs[].duration（如 30m）会盖住默认 item_duration；
    # 命令行显式 --item-duration 时统一覆盖各 job（再被 --job name:dur:cmd 细化）。
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    cli_has_item_duration = any(
        a == "--item-duration" or str(a).startswith("--item-duration=")
        for a in raw_argv
    )
    if cli_has_item_duration:
        for j in jobs:
            j.duration_s = float(item_duration_s)

    # CLI convenience cmds override / append
    cli_map = {
        "p2p": args.p2p_cmd,
        "all_reduce": args.all_reduce_cmd,
        "alltoall": args.alltoall_cmd,
        "gpu_burn": args.burn_cmd,
    }
    by_name = {j.name: j for j in jobs}
    for name, cmd in cli_map.items():
        cmd = (cmd or "").strip()
        if not cmd:
            continue
        if name in by_name:
            by_name[name].cmd = cmd
        else:
            jobs.append(JobSpec(name=name, cmd=cmd, duration_s=item_duration_s))
            by_name[name] = jobs[-1]

    for spec in args.job or []:
        j = _parse_job_cli(spec, item_duration_s)
        if j.name in by_name:
            by_name[j.name].cmd = j.cmd
            by_name[j.name].duration_s = j.duration_s
            by_name[j.name].enabled = True
        else:
            jobs.append(j)
            by_name[j.name] = j

    disabled = {str(x).strip() for x in (args.disable_job or []) if str(x).strip()}
    for j in jobs:
        if j.name in disabled:
            j.enabled = False

    gpu_count = int(args.gpu_count)
    if gpu_count < 0:
        gpu_count = int(cfg_data.get("gpu_count", 0) or 0)

    # Sync nccl -g only when user/config provided an explicit gpu_count
    if gpu_count > 0:
        for j in jobs:
            if j.enabled:
                j.cmd = sync_nccl_gpu_count(j.cmd, gpu_count)

    # 工具短名 → 绝对路径
    try:
        root = Path(__file__).resolve().parents[3]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from comm.tool_resolve import resolve_cmd_line
        for j in jobs:
            if j.enabled and j.cmd:
                j.cmd = resolve_cmd_line(j.cmd)
    except Exception:
        pass

    enable_switch_temp = not bool(args.no_switch_temp)
    if "enable_switch_temp" in cfg_data:
        enable_switch_temp = _as_bool(cfg_data.get("enable_switch_temp"), True) and enable_switch_temp

    stop_on_fail = True if args.stop_on_fail is None else bool(args.stop_on_fail)
    stop_on_drop = True if args.stop_on_drop is None else bool(args.stop_on_drop)

    log_dir = _resolve_path(args.log_dir, workdir)
    diag_zip = str(args.diag_zip or "")
    if diag_zip and not Path(diag_zip).is_absolute():
        diag_zip = str(_resolve_path(diag_zip, workdir))
    if not diag_zip:
        diag_zip = _shared_diag_zip()

    crosslink_json, crosslink = _resolve_fabric(cfg_data, args, workdir)

    return MultiConfig(
        mode=mode,
        duration_s=float(duration_s),
        item_duration_s=float(item_duration_s),
        temp_interval_s=float(temp_interval_s),
        gpu_count=gpu_count,
        workdir=workdir,
        log_dir=log_dir,
        dmesg_pattern=str(args.dmesg_pattern or ""),
        stop_on_fail=stop_on_fail,
        stop_on_drop=stop_on_drop,
        diag_zip=diag_zip,
        enable_switch_temp=enable_switch_temp,
        crosslink_json=crosslink_json,
        crosslink=crosslink,
        jobs=jobs,
    )


def _is_fabric_off(value: Any) -> bool:
    if value is None or value is False:
        return True
    if isinstance(value, str) and value.strip().lower() in ("", "off", "none", "false", "no", "skip"):
        return True
    return False


def _six_ints(value: Any, what: str) -> List[int]:
    if isinstance(value, str):
        parts = value.split()
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        raise ValueError(f"{what} 需要 6 个整数")
    if len(parts) != 6:
        raise ValueError(f"{what} 需要 6 个整数（usp_sw usp_port usp_clk dsp_sw dsp_port dsp_clk），得到 {value!r}")
    nums = [int(x) for x in parts]
    if any(n < 0 for n in nums):
        raise ValueError(f"{what} 不能为负数: {nums}")
    if not (0 <= nums[2] <= 7 and 0 <= nums[5] <= 7):
        raise ValueError(f"{what} 的 clock 必须在 0~7（0=SYS_CLK，1~7=STATION0~6）: {nums}")
    return nums


def _json_path(text: str, workdir: Path) -> str:
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = (workdir / path).resolve()
    else:
        path = path.resolve()
    return str(path)


def _fabric_from_value(value: Any, workdir: Path) -> tuple:
    """Return (crosslink_json, crosslink_six). ``auto`` → json sentinel ``auto``."""
    from comm.crosslink_fun import (
        CROSSLINK_AUTO, CROSSLINK_JSON, CROSSLINK_SIX, classify_crosslink,
    )

    if isinstance(value, str):
        text = value.strip()
        kind = classify_crosslink(text, empty_means="none")
        if kind == CROSSLINK_AUTO:
            return "auto", []
        if kind == CROSSLINK_SIX:
            return "", _six_ints(text.replace(",", " ").split(), "fabric")
        if kind == CROSSLINK_JSON:
            return _json_path(text, workdir), []
        raise ValueError(f"无法识别的 fabric 配置: {value!r}")
    if isinstance(value, (list, tuple)):
        return "", _six_ints(value, "fabric")
    raise ValueError(f"无法识别的 fabric 配置: {value!r}")


def _parse_crosslink_cli(text: str, workdir: Path) -> tuple:
    """--crosslink：auto / json 路径 / 带引号的 6 个整数。"""
    from comm.crosslink_fun import (
        CROSSLINK_AUTO, CROSSLINK_JSON, CROSSLINK_SIX, classify_crosslink,
    )

    spec = str(text or "").strip()
    if not spec:
        raise ValueError(
            '--crosslink 需要 auto、json 路径，或带引号的 6 个整数如 "0 20 0 1 4 0"'
        )
    kind = classify_crosslink(spec, empty_means="none")
    if kind == CROSSLINK_AUTO:
        return "auto", []
    if kind == CROSSLINK_SIX:
        return "", _six_ints(spec.replace(",", " ").split(), "--crosslink")
    if kind == CROSSLINK_JSON:
        parts = spec.split()
        if len(parts) != 1:
            raise ValueError(
                '--crosslink 的 6 个整数请写成一个带引号的参数，例如 --crosslink "0 20 0 1 4 0"'
            )
        return _json_path(spec, workdir), []
    raise ValueError(
        '--crosslink 需要 auto、json 路径，或带引号的 6 个整数如 "0 20 0 1 4 0"'
    )


def _resolve_fabric(cfg_data: Dict[str, Any], args: argparse.Namespace, workdir: Path) -> tuple:
    """返回 (crosslink_json, crosslink)。两者都空表示不设置 fabric。"""
    cli_spec = str(getattr(args, "crosslink", "") or "").strip()
    if getattr(args, "no_fabric", False):
        if cli_spec:
            raise ValueError("--no-fabric 不能与 --crosslink 同时使用")
        return "", []
    if cli_spec:
        return _parse_crosslink_cli(cli_spec, workdir)

    if "fabric" in cfg_data and _is_fabric_off(cfg_data.get("fabric")):
        return "", []

    json_path = ""
    nums: List[int] = []
    if "fabric" in cfg_data:
        json_path, nums = _fabric_from_value(cfg_data.get("fabric"), workdir)

    extra_json = ""
    extra_nums: List[int] = []
    raw_cj = str(cfg_data.get("crosslink_json") or "").strip()
    if raw_cj:
        # 与 --crosslink 同口径：auto / json / 六整数
        extra_json, extra_nums = _parse_crosslink_cli(raw_cj, workdir)
    extra_raw = cfg_data.get("crosslink", None)
    if extra_raw not in (None, "", []):
        j2, n2 = _fabric_from_value(extra_raw, workdir)
        if (extra_json or extra_nums) and (j2 or n2):
            raise ValueError("crosslink_json 与 crosslink 重复指定")
        extra_json, extra_nums = j2, n2
    if (extra_json or extra_nums) and (json_path or nums):
        raise ValueError("fabric 与 crosslink_json/crosslink 重复指定")
    if extra_json or extra_nums:
        json_path, nums = extra_json, extra_nums
    if json_path and nums:
        raise ValueError("crosslink.json 与 6 个参数只能选一个")
    return json_path, nums
