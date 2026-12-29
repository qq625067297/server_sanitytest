# -*- coding: utf-8 -*-
"""Upload the NVMe runner and pull this run's summary back."""
from __future__ import annotations

import os
import shlex
import subprocess

from comm.logger import run_stamp
from comm.remote_run import (
    pull_tar, scp as _scp, ssh_base as _ssh_base,
    stop_remote_suite, wrap_remote_pidfile,
)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def run_remote(logger, host, username, password, remote_dir, argv, pull_to, run_timeout=7200, switchinfo=""):
    remote_dir = (remote_dir or "/home/nvme_perf").rstrip("/")
    stamp = run_stamp()
    remote_log = "%s/logs/nvme_%s" % (remote_dir, stamp)
    ssh = _ssh_base(host, username, password)
    subprocess.run(
        ssh + ["mkdir -p %s %s/comm" % (shlex.quote(remote_dir), shlex.quote(remote_dir))],
        check=False, timeout=60,
    )
    for src, dst in (
        (os.path.join(HERE, "run_nvme_perf.py"), "%s/run_nvme_perf.py" % remote_dir),
        (os.path.join(ROOT, "comm", "switch_endpoints.py"), "%s/comm/switch_endpoints.py" % remote_dir),
        (os.path.join(ROOT, "comm", "sysfs_timed.py"), "%s/comm/sysfs_timed.py" % remote_dir),
        (os.path.join(ROOT, "comm", "__init__.py"), "%s/comm/__init__.py" % remote_dir),
    ):
        if os.path.isfile(src):
            _scp(host, username, password, src, dst)
    if switchinfo and os.path.isfile(switchinfo):
        _scp(host, username, password, switchinfo, "%s/switchinfo_std.json" % remote_dir)
    remote_argv = " ".join(shlex.quote(a) for a in argv)
    cmd = (
        "cd %s && mkdir -p %s && PYTHONPATH=%s python3 run_nvme_perf.py %s --log-dir %s"
        % (
            shlex.quote(remote_dir), shlex.quote(remote_log),
            shlex.quote(remote_dir), remote_argv, shlex.quote(remote_log),
        )
    )
    pidfile = "%s/suite.pid" % remote_log
    cmd = wrap_remote_pidfile(cmd, pidfile)
    if logger:
        logger.info("nvme_perf remote: %s", cmd)
    try:
        proc = subprocess.run(
            ssh + [cmd], check=False, timeout=max(120, int(run_timeout or 7200)),
        )
        rc = int(proc.returncode or 0)
    except subprocess.TimeoutExpired:
        stopped = stop_remote_suite(ssh, pidfile, logger, label="停止超时 NVMe 负载")
        if logger:
            if stopped:
                logger.error("nvme_perf remote timed out; stopped this-run DUT load")
            else:
                logger.error("nvme_perf remote timed out; DUT load state unconfirmed")
        rc = 124
    pulled = None
    if pull_to:
        os.makedirs(pull_to, exist_ok=True)
        try:
            ok = pull_tar(ssh, remote_log, pull_to)
            pulled = pull_to
        except Exception as exc:
            if logger:
                logger.error("pull nvme logs failed: %s", exc)
            return 1, pulled
        if not ok:
            if logger:
                logger.error("pull nvme logs failed: %s", remote_log)
            return 1, pulled
    return rc, pulled


def run_local(argv, logger=None, run_timeout=7200):
    from comm.proc_timeout import run_bounded
    cmd = [sys_executable(), os.path.join(HERE, "run_nvme_perf.py")] + list(argv)
    if logger:
        logger.info("nvme_perf local: %s", " ".join(cmd))
    rc = run_bounded(cmd, run_timeout or 7200, check=False)
    if rc == 124 and logger:
        logger.error("nvme_perf local timed out after %ss", run_timeout or 7200)
    return rc


def sys_executable():
    import sys
    return sys.executable
