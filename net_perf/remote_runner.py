#!/usr/bin/env python3
"""Deploy embedded net_perf to DUT and run; pull logs back.

Source scripts live beside this module (copied from /autotest/net_perf_test).
External /autotest/net_perf_test remains independent.
"""
from __future__ import annotations

import glob
import json
import os
import select
import shlex
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# Shared sshpass/scp + this-run summary/tar-pull plumbing (comm/remote_run.py).
from comm.remote_run import (
    find_this_run_summary,
    pull_tar,
    run_stamp as _run_stamp,
    scp as _scp,
    ssh_base as _ssh_base,
)

UPLOAD_NAMES = (
    "perf_test.sh",
    "ib_perf_test.sh",
    "net_perf_test.sh",
    "platform_info.py",
)


def build_argv(mode="net", extra=None, bdf=None, duration=None, stress=None,
               mtu=None, parallel=None, proto=None, mps=None, size=None):
    """Build argv for ``perf_test.sh`` (mode first, then suite flags)."""
    mode = str(mode or "net").strip().lower() or "net"
    if mode not in ("ib", "net"):
        raise ValueError("mode must be ib or net, got %r" % mode)
    argv = [mode]
    if bdf:
        # "a,b" = one pair; multiple pairs separated by ';' → repeated --bdf
        for part in str(bdf).split(";"):
            part = part.strip()
            if part:
                argv.extend(["--bdf", part])
    if duration is not None:
        argv.extend(["--duration", str(int(duration))])
    if stress is not None:
        argv.extend(["--stress", str(int(stress))])
    if mps:
        argv.extend(["--mps", str(mps)])
    if mode == "net":
        if mtu is not None and str(mtu) != "":
            argv.extend(["--mtu", str(mtu)])
        if parallel is not None:
            argv.extend(["--parallel", str(int(parallel))])
        if proto:
            argv.extend(["--proto", str(proto)])
    else:
        if size:
            argv.extend(["--size", str(size)])
    if extra:
        import shlex as _sh
        argv.extend(_sh.split(str(extra)))
    return argv


# 兼容旧名；语义已改为「当次目录」，禁止按历史 mtime 选最新。
find_latest_summary = find_this_run_summary


def load_summary_pass(summary_path):
    """Return (pass_bool_or_None, fail_lines)."""
    if not summary_path or not os.path.isfile(summary_path):
        return None, []
    try:
        with open(summary_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None, []
    passed = data.get("pass")
    if passed is None:
        passed = data.get("ok")
    fails = []
    for row in data.get("rows") or data.get("cases") or data.get("summary") or []:
        if not isinstance(row, dict):
            continue
        status = str(row.get("status") or row.get("result") or "").upper()
        if status in ("FAIL", "FAILED", "ERROR"):
            text = str(row.get("name") or row.get("case") or row.get("text") or row)
            fails.append("FAIL  %s" % text)
    if passed is None and fails:
        passed = False
    elif passed is None:
        # fall back: any FAIL string in file
        raw = json.dumps(data, ensure_ascii=False)
        if "FAIL" in raw:
            passed = False
    return (None if passed is None else bool(passed)), fails


def run_local(extra_argv, logger=None):
    """Run perf_test.sh on this host (must be the NIC machine, usually root)."""
    script = os.path.join(HERE, "perf_test.sh")
    cmd = ["/bin/bash", script] + list(extra_argv or [])
    if logger:
        logger.info("net_perf local cmd: %s", " ".join(cmd))
    return int(subprocess.run(cmd, cwd=HERE, check=False).returncode)


def _remote_run_dir_from_line(line, remote_dir):
    """Parse ``日志: <path>/<run>.log`` → remote run directory for this invocation."""
    text = (line or "").strip()
    marker = "日志:"
    if marker not in text:
        return None
    rest = text.split(marker, 1)[1].strip()
    path = rest.split()[0] if rest else ""
    if not path.startswith("/"):
        return None
    run_dir = os.path.dirname(path.rstrip("/"))
    logs_root = "%s/logs" % remote_dir.rstrip("/")
    if run_dir == logs_root or run_dir.startswith(logs_root + "/"):
        return run_dir
    return None


def _stream_remote_ssh(ssh, remote_cmd, remote_dir, logger=None, run_timeout=7200):
    """Run remote_cmd over ssh, streaming stdout line-by-line into logger.

    Returns ``(rc, seen_run_dir_or_None)``.
    """
    timeout = max(300, int(run_timeout or 7200))
    p = subprocess.Popen(
        ssh + [remote_cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert p.stdout is not None
    deadline = time.monotonic() + timeout
    seen_run_dir = None

    def _emit(text):
        nonlocal seen_run_dir
        if seen_run_dir is None:
            got = _remote_run_dir_from_line(text, remote_dir)
            if got:
                seen_run_dir = got
        if logger:
            try:
                from comm.ssh import unwrap_remote_log_line
                text = unwrap_remote_log_line(text)
            except Exception:
                pass
            if text:
                logger.info("[dut] %s", text)
        else:
            print(text, flush=True)

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                p.kill()
                try:
                    p.wait(timeout=30)
                except Exception:
                    pass
                if logger:
                    logger.error("net_perf remote timed out")
                return 124, seen_run_dir
            ready, _, _ = select.select(
                [p.stdout], [], [], min(1.0, max(0.05, remaining)),
            )
            if ready:
                line = p.stdout.readline()
                if line == "":
                    break
                _emit(line.rstrip("\r\n"))
            elif p.poll() is not None:
                for line in p.stdout:
                    _emit(line.rstrip("\r\n"))
                break
        rc = int(p.wait(timeout=30) or 0)
        return rc, seen_run_dir
    except Exception:
        try:
            p.kill()
        except Exception:
            pass
        raise


def run_remote(
    logger, host, username, password, remote_dir,
    extra_argv=None, pull_to=None, run_timeout=7200,
):
    """Upload scripts, run on DUT; pull **this-run** ``logs/<RUN_ID>/`` only."""
    remote_dir = (remote_dir or "/home/net_perf").rstrip("/")
    ssh = _ssh_base(host, username, password)
    subprocess.run(
        ssh + ["mkdir -p %s/logs" % shlex.quote(remote_dir)], check=False,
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

    argv = list(extra_argv or [])
    mode = "net"
    if argv and str(argv[0]).strip().lower() in ("ib", "net"):
        mode = str(argv[0]).strip().lower()
    stamp = _run_stamp()
    run_id = "%s_%s" % (mode, stamp)
    expected_remote = "%s/logs/%s" % (remote_dir, run_id)
    # 清掉同名残留（理论上 stamp 唯一），再跑
    subprocess.run(
        ssh + ["rm -rf %s" % shlex.quote(expected_remote)],
        check=False,
    )

    remote_cmd = (
        "cd %s && chmod +x perf_test.sh ib_perf_test.sh net_perf_test.sh && "
        "RUN_ID=%s /bin/bash ./perf_test.sh %s"
    ) % (
        shlex.quote(remote_dir),
        shlex.quote(run_id),
        " ".join(shlex.quote(a) for a in argv),
    )
    if logger:
        logger.info("net_perf RUN_ID=%s remote=%s", run_id, expected_remote)
        logger.info("net_perf remote: %s", remote_cmd)

    try:
        rc, seen_run_dir = _stream_remote_ssh(
            ssh, remote_cmd, remote_dir, logger=logger, run_timeout=run_timeout,
        )
    except Exception as e:
        if logger:
            logger.error("net_perf remote failed: %s", e)
        return 1, None

    pulled = None
    if pull_to:
        os.makedirs(pull_to, exist_ok=True)
        # 只认当次 RUN_ID；stdout 解析仅作校验，禁止 ls -1dt 兜底
        remote_log = expected_remote
        if seen_run_dir and os.path.basename(seen_run_dir.rstrip("/")) != run_id:
            if logger:
                logger.warning(
                    "net_perf stdout run_dir=%s differs from RUN_ID=%s; still pull RUN_ID",
                    seen_run_dir, run_id,
                )
        dest = os.path.join(pull_to, run_id)
        if pull_tar(ssh, remote_log, dest, timeout=300):
            pulled = dest
            if logger:
                logger.info("pulled net_perf logs -> %s", dest)
        elif logger:
            logger.warning(
                "pull net_perf this-run dir failed remote=%s "
                "(脚本可能在写日志前退出，例如缺 iperf3/sockperf/root)",
                remote_log,
            )
    return rc, pulled
