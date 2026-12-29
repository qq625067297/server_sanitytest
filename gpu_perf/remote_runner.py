#!/usr/bin/env python3
"""Deploy embedded gpu_perf to DUT and run; pull logs back."""
from __future__ import annotations

import glob
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# Shared sshpass/scp + this-run summary/tar-pull plumbing (comm/remote_run.py).
from comm.remote_run import (
    control_command,
    find_this_run_summary,
    pull_tar,
    run_stamp as _run_stamp,
    scp as _scp,
    ssh_base as _ssh_base,
    stop_remote_suite,
    wrap_remote_pidfile,
)

UPLOAD_NAMES = (
    "run_gpu_perf.py",
    "perf_parse.py",
    "tool_discovery.py",
    "gpu_log.py",
    "run_gpu_perf.sh",
    "enflame.py",
    "platform_info.py",
    "pcie_path.py",
    "tools.json",
    "tools_enflame.json",
    "nccl_busbw_theory.html",
)

# DUT 上 run_gpu_perf.py 会 import comm.*（crosslink / cpu governor）
_COMM_UPLOAD = (
    ("comm/__init__.py", "comm/__init__.py"),
    ("comm/crosslink_fun.py", "comm/crosslink_fun.py"),
    ("comm/cpu_governor.py", "comm/cpu_governor.py"),
    ("comm/probe.py", "comm/probe.py"),
    ("comm/tool_resolve.py", "comm/tool_resolve.py"),
    ("comm/proc_timeout.py", "comm/proc_timeout.py"),
)


def diag_home_from_tool(tool_name_or_bin):
    """Map reboot --tool to gpu_perf tools.json diag_home (directory)."""
    text = str(tool_name_or_bin or "").strip()
    if not text:
        return ""
    if text.startswith("/") and text.rstrip("/").endswith("diagnostics"):
        return os.path.dirname(text.rstrip("/"))
    if text.startswith("/"):
        return text.rstrip("/")
    return "/home/%s" % os.path.basename(text.rstrip("/"))


def patch_tools_diag_home(tools_path, diag_home):
    if not diag_home or not os.path.isfile(tools_path):
        return
    with open(tools_path, encoding="utf-8") as fh:
        data = json.load(fh)
    data["diag_home"] = diag_home
    enf = data.get("enflame")
    if isinstance(enf, dict):
        enf["diag_home"] = diag_home
    with open(tools_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def build_argv(
    quick=False, scenarios=None, vendor=None, no_fabric=False, crosslink=None,
    pcie_theory_pct=None,
):
    argv = []
    if quick:
        argv.append("--quick")
    if scenarios:
        argv.extend(["--scenarios", str(scenarios)])
    if vendor:
        argv.extend(["--vendor", str(vendor)])
    if no_fabric:
        argv.append("--no-fabric")
    spec = str(crosslink or "").strip() or "auto"
    if not no_fabric:
        argv.extend(["--crosslink", spec])
    if pcie_theory_pct is not None:
        argv.extend(["--pcie-theory-pct", str(pcie_theory_pct)])
    return argv


# 兼容旧名；语义已改为「当次目录」，禁止按历史 mtime 选最新。
find_latest_summary = find_this_run_summary


def load_fail_lines(summary_path, limit=30):
    """Return (pass_bool_or_None, list of 'FAIL …' lines) from summary.json."""
    if not summary_path or not os.path.isfile(summary_path):
        return None, []
    try:
        with open(summary_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None, []
    checks = data.get("checks") or []
    fails = []
    for item in checks:
        if isinstance(item, dict) and not item.get("ok"):
            text = str(item.get("text") or "").strip()
            if text:
                fails.append("FAIL  %s" % text)
        elif isinstance(item, (list, tuple)) and len(item) >= 2 and not item[0]:
            text = str(item[1] or "").strip()
            if text:
                fails.append("FAIL  %s" % text)
    if limit and len(fails) > int(limit):
        extra = len(fails) - int(limit)
        fails = fails[: int(limit)] + ["… and %s more FAIL items" % extra]
    passed = data.get("pass")
    if fails:
        passed = False
    elif passed is None:
        if "pass" not in data and not checks:
            return None, []
        passed = not bool(fails)
    return bool(passed), fails


def run_local(extra_argv, logger=None, diag_home=None, log_dir=None, run_timeout=14400):
    """Run gpu_perf on this host (must be GPU machine)."""
    tools = os.path.join(HERE, "tools.json")
    cfg = tools
    td = None
    if diag_home:
        td = tempfile.mkdtemp(prefix="gpu_perf_cfg_")
        cfg = os.path.join(td, "tools.json")
        shutil.copy2(tools, cfg)
        patch_tools_diag_home(cfg, diag_home)
        if logger:
            logger.info("gpu_perf local diag_home=%s", diag_home)
    cmd = [sys.executable, "-u", os.path.join(HERE, "run_gpu_perf.py"), "--config", cfg]
    cmd.extend(list(extra_argv or []))
    if logger:
        logger.info("gpu_perf local cmd: %s", " ".join(cmd))
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONPATH"] = os.path.abspath(os.path.join(HERE, ".."))
    if log_dir:
        env["GPU_PERF_LOG_DIR"] = log_dir
    try:
        proc = subprocess.Popen(
            cmd, cwd=HERE, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            universal_newlines=True,
        )
        from comm.proc_timeout import wait_streaming

        def _emit(line):
            if logger:
                logger.info("%s", line.rstrip())
            else:
                sys.stdout.write(line)

        rc = wait_streaming(proc, run_timeout or 14400, on_line=_emit)
        if rc == 124 and logger:
            logger.error("gpu_perf local timed out after %ss", run_timeout or 14400)
        return rc
    finally:
        if td:
            shutil.rmtree(td, ignore_errors=True)


def run_remote(
    logger, host, username, password, remote_dir,
    extra_argv=None, diag_home=None, pull_to=None, run_timeout=14400,
):
    """Upload package, set GPU_PERF_LOG_DIR to this-run stamp dir, pull that dir only."""
    remote_dir = (remote_dir or "/home/gpu_perf").rstrip("/")
    ssh = _ssh_base(host, username, password)
    stamp = _run_stamp()
    # 当次独占根：其下只会再嵌一层 gpu_perf_<ts>，禁止 ls -1dt 扫历史
    remote_log_root = "%s/logs/gpu_perf_%s" % (remote_dir, stamp)
    control_command(
        ssh + [
            "rm -rf %s && mkdir -p %s"
            % (shlex.quote(remote_log_root), shlex.quote(remote_log_root))
        ],
        label="准备 GPU 当次日志目录", check=False,
    )

    stage = os.path.join(HERE, ".stage_remote")
    os.makedirs(stage, exist_ok=True)
    for name in UPLOAD_NAMES:
        src = os.path.join(HERE, name)
        if not os.path.isfile(src):
            continue
        dst = os.path.join(stage, name)
        shutil.copy2(src, dst)
        if name == "tools.json" and diag_home:
            patch_tools_diag_home(dst, diag_home)
        _scp(host, username, password, dst, "%s/%s" % (remote_dir, name))
        if logger:
            logger.info("uploaded %s", name)

    # 挂载最小 comm 包，供 run_gpu_perf 统一解析 --crosslink
    project_root = os.path.abspath(os.path.join(HERE, ".."))
    control_command(ssh + ["mkdir -p %s/comm" % shlex.quote(remote_dir)], label="创建 GPU 依赖目录", check=False)
    for rel_src, rel_dst in _COMM_UPLOAD:
        src = os.path.join(project_root, rel_src)
        if not os.path.isfile(src):
            raise RuntimeError("missing %s for gpu_perf remote upload" % src)
        _scp(host, username, password, src, "%s/%s" % (remote_dir, rel_dst))
        if logger:
            logger.info("uploaded %s", rel_dst)

    argv = list(extra_argv or [])
    # 控制器本地 crosslink.json → 上传到 DUT 并改写路径（与 switch_stress 同口径）
    from comm.remote_deploy import rewrite_crosslink_argv

    remote_json = "%s/crosslink.json" % remote_dir
    argv, upload_cl = rewrite_crosslink_argv(argv, remote_json)
    if upload_cl:
        _scp(host, username, password, upload_cl, remote_json)
        if logger:
            logger.info("uploaded crosslink %s -> %s", upload_cl, remote_json)

    remote_cmd = (
        "cd %s && chmod +x run_gpu_perf.sh && "
        "GPU_PERF_LOG_DIR=%s PYTHONUNBUFFERED=1 PYTHONPATH=%s "
        "python3 -u run_gpu_perf.py %s"
    ) % (
        shlex.quote(remote_dir),
        shlex.quote(remote_log_root),
        shlex.quote(remote_dir),
        " ".join(shlex.quote(a) for a in argv),
    )
    pidfile = "%s/suite.pid" % remote_log_root
    remote_cmd = wrap_remote_pidfile(remote_cmd, pidfile)
    if logger:
        logger.info("gpu_perf remote_log_root=%s", remote_log_root)
        logger.info("gpu_perf remote: %s", remote_cmd)
    try:
        p = subprocess.run(
            ssh + [remote_cmd], check=False,
            timeout=max(600, int(run_timeout or 14400)),
        )
        rc = int(p.returncode)
    except subprocess.TimeoutExpired:
        stopped = stop_remote_suite(ssh, pidfile, logger, label="停止超时 GPU 负载")
        if logger:
            if stopped:
                logger.error("gpu_perf remote timed out; stopped this-run DUT load")
            else:
                logger.error("gpu_perf remote timed out; DUT load state unconfirmed")
        rc = 124

    pulled = None
    if pull_to:
        dest = os.path.join(pull_to, "gpu_perf_%s" % stamp)
        if pull_tar(ssh, remote_log_root, dest, timeout=300):
            pulled = dest
            if logger:
                logger.info("pulled gpu_perf logs -> %s", dest)
        elif logger:
            logger.warning(
                "pull gpu_perf this-run dir failed remote=%s", remote_log_root,
            )
    return rc, pulled
