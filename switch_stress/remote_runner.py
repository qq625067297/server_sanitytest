#!/usr/bin/env python3
"""Deploy embedded switch_stress to DUT and run; pull logs back.

Source: /autotest/switch_stress (external tree stays independent).
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))

# Shared sshpass/scp plumbing (comm/remote_run.py).
from comm.remote_run import scp as _scp, ssh_base as _ssh_base

UPLOAD_NAMES = (
    "run_suite.py",
    "suite_parse.py",
    "tool_paths.py",
    "run_suite.sh",
    "build_pattern.sh",
    "pcie_pattern.cu",
    "测试用例.md",
)

# DUT 上 run_suite.py 会 import comm.*（crosslink / tool_resolve / cpu governor）
_COMM_UPLOAD = (
    ("comm/__init__.py", "comm/__init__.py"),
    ("comm/crosslink_fun.py", "comm/crosslink_fun.py"),
    ("comm/tool_resolve.py", "comm/tool_resolve.py"),
    ("comm/cpu_governor.py", "comm/cpu_governor.py"),
)


def diag_bin_from_tool(tool_name_or_bin):
    """Map --tool to diagnostics binary path on DUT."""
    text = str(tool_name_or_bin or "").strip()
    if not text:
        return ""
    if text.startswith("/") and text.rstrip("/").endswith("diagnostics"):
        return text.rstrip("/")
    if text.startswith("/"):
        # directory → …/diagnostics
        return os.path.join(text.rstrip("/"), "diagnostics")
    return "/home/%s/diagnostics" % os.path.basename(text.rstrip("/"))


def build_argv(
    priority=None,
    case=None,
    no_deps=False,
    stress=None,
    soak=None,
    bytes_size=None,
    crosslink=None,
    no_fabric=False,
    fabric_links=None,
    diag=None,
    diag_index=None,
    log_dir=None,
    extra=None,
):
    argv = []
    if case:
        argv.extend(["--case", str(case)])
    elif priority:
        argv.extend(["--priority", str(priority)])
    if no_deps:
        argv.append("--no-deps")
    if stress is not None and int(stress) > 0:
        argv.extend(["--stress", str(int(stress))])
    if soak is not None and int(soak) > 0:
        argv.extend(["--soak", str(int(soak))])
    if bytes_size:
        argv.extend(["--bytes", str(bytes_size)])
    if no_fabric:
        argv.append("--no-fabric")
    elif crosslink:
        argv.extend(["--crosslink", str(crosslink)])
    if fabric_links is not None:
        argv.extend(["--fabric-links", str(int(fabric_links))])
    if diag:
        argv.extend(["--diag", str(diag)])
    if diag_index is not None:
        argv.extend(["--diag-index", str(int(diag_index))])
    if log_dir:
        argv.extend(["--log-dir", str(log_dir)])
    if extra:
        argv.extend(shlex.split(str(extra)))
    return argv


def result_path_in(run_dir):
    """``RESULT.txt`` for this run only (no historical mtime scan)."""
    if not run_dir:
        return None
    if os.path.isfile(run_dir) and os.path.basename(run_dir) == "RESULT.txt":
        return run_dir
    direct = os.path.join(run_dir, "RESULT.txt")
    if os.path.isfile(direct):
        return direct
    return None


def load_result(result_path):
    """Return (pass_bool_or_None, detail_lines) from RESULT.txt / sibling summary.tsv."""
    if not result_path or not os.path.isfile(result_path):
        return None, []
    lines = []
    try:
        with open(result_path, encoding="utf-8", errors="replace") as fh:
            lines = [ln.rstrip("\n") for ln in fh]
    except OSError:
        return None, []
    status = (lines[0] if lines else "").strip().upper()
    passed = None
    if status == "PASS":
        passed = True
    elif status == "FAIL":
        passed = False
    fails = []
    summary = os.path.join(os.path.dirname(result_path), "summary.tsv")
    if os.path.isfile(summary):
        try:
            with open(summary, encoding="utf-8", errors="replace") as fh:
                for i, row in enumerate(fh):
                    if i == 0:
                        continue
                    parts = row.rstrip("\n").split("\t")
                    if len(parts) >= 3 and parts[2].upper() == "FAIL":
                        fails.append("FAIL  %s  %s" % (parts[0], parts[3] if len(parts) > 3 else ""))
        except OSError:
            pass
    return passed, fails or lines[1:8]


def run_local(extra_argv, logger=None):
    script = os.path.join(HERE, "run_suite.sh")
    cmd = ["/bin/bash", script] + list(extra_argv or [])
    if logger:
        logger.info("switch_stress local cmd: %s", " ".join(cmd))
    return int(subprocess.run(cmd, cwd=HERE, check=False).returncode)


def run_remote(
    logger, host, username, password, remote_dir,
    extra_argv=None, pull_to=None, run_timeout=14400, upload_crosslink=None,
    remote_log_dir=None,
):
    """Upload suite, run on DUT; pull ``remote_log_dir`` (this run only) into pull_to."""
    remote_dir = (remote_dir or "/home/switch_stress").rstrip("/")
    ssh = _ssh_base(host, username, password)
    subprocess.run(
        ssh + ["mkdir -p %s/logs" % shlex.quote(remote_dir)], check=False,
    )
    if remote_log_dir:
        subprocess.run(
            ssh + ["mkdir -p %s" % shlex.quote(remote_log_dir)], check=False,
        )

    for name in UPLOAD_NAMES:
        src = os.path.join(HERE, name)
        if not os.path.isfile(src):
            if logger:
                logger.warning("skip missing %s", name)
            continue
        _scp(host, username, password, src, "%s/%s" % (remote_dir, name))
        if logger:
            logger.info("uploaded %s", name)

    # 挂载最小 comm，供 --crosslink auto/json/六整数 与 tool_resolve
    project_root = os.path.abspath(os.path.join(HERE, ".."))
    subprocess.run(ssh + ["mkdir -p %s/comm" % shlex.quote(remote_dir)], check=False)
    for rel_src, rel_dst in _COMM_UPLOAD:
        src = os.path.join(project_root, rel_src)
        if not os.path.isfile(src):
            raise RuntimeError("missing %s for switch_stress remote upload" % src)
        _scp(host, username, password, src, "%s/%s" % (remote_dir, rel_dst))
        if logger:
            logger.info("uploaded %s", rel_dst)

    argv = list(extra_argv or [])
    # Local controller crosslink.json → upload beside suite, rewrite --crosslink path.
    from comm.remote_deploy import rewrite_crosslink_argv

    remote_json = "%s/crosslink.json" % remote_dir
    argv, detected = rewrite_crosslink_argv(argv, remote_json)
    upload_path = None
    if upload_crosslink and os.path.isfile(upload_crosslink):
        upload_path = os.path.abspath(upload_crosslink)
    elif detected:
        upload_path = detected
    if upload_path:
        _scp(host, username, password, upload_path, remote_json)
        if logger:
            logger.info("uploaded crosslink %s -> %s", upload_path, remote_json)
        # cli_entry 可能已把 argv 写成 remote 路径；统一再钉一次
        forced = []
        skip = False
        for i, tok in enumerate(argv):
            if skip:
                skip = False
                continue
            if tok == "--crosslink" and i + 1 < len(argv):
                forced.extend(["--crosslink", remote_json])
                skip = True
                continue
            if str(tok).startswith("--crosslink="):
                forced.append("--crosslink=%s" % remote_json)
                continue
            forced.append(tok)
        argv = forced

    remote_cmd = (
        "cd %s && chmod +x run_suite.sh build_pattern.sh && "
        "PYTHONPATH=%s /bin/bash ./run_suite.sh %s"
    ) % (
        shlex.quote(remote_dir),
        shlex.quote(remote_dir),
        " ".join(shlex.quote(a) for a in argv),
    )
    if logger:
        logger.info("switch_stress remote: %s", remote_cmd)
    try:
        p = subprocess.run(
            ssh + [remote_cmd], check=False,
            timeout=max(600, int(run_timeout or 14400)),
        )
        rc = int(p.returncode)
    except subprocess.TimeoutExpired:
        if logger:
            logger.error("switch_stress remote timeout after %ss", run_timeout)
        rc = 124

    pulled = None
    if pull_to:
        os.makedirs(pull_to, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix="switch_stress_pull_")
        try:
            # Prefer the log dir we passed via --log-dir (this run); never pick by mtime.
            remote_run = (remote_log_dir or "").rstrip("/")
            if not remote_run:
                if logger:
                    logger.warning("remote_log_dir empty; skip pull (no mtime fallback)")
            else:
                tar_remote = "/tmp/switch_stress_logs.tar.gz"
                subprocess.run(
                    ssh + [
                        "tar czf %s -C %s ."
                        % (shlex.quote(tar_remote), shlex.quote(remote_run))
                    ],
                    check=False,
                )
                local_tar = os.path.join(tmp, "logs.tar.gz")
                cmd = [
                    "sshpass", "-p", str(password),
                    "scp",
                    "-o", "StrictHostKeyChecking=no",
                    "-o", "UserKnownHostsFile=/dev/null",
                    "%s@%s:%s" % (username, host, tar_remote),
                    local_tar,
                ]
                subprocess.run(cmd, check=False)
                if os.path.isfile(local_tar):
                    dest = os.path.join(pull_to, "suite")
                    os.makedirs(dest, exist_ok=True)
                    subprocess.run(
                        ["tar", "xzf", local_tar, "-C", dest], check=False,
                    )
                    pulled = dest
                    if logger:
                        logger.info("pulled switch_stress logs -> %s", dest)
                elif logger:
                    logger.warning("pull failed for remote_log_dir=%s", remote_run)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    return rc, pulled
