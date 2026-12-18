#!/usr/bin/env python3
"""Deploy embedded net_perf to DUT and run; pull logs back.

Source scripts live beside this module (copied from /autotest/net_perf_test).
External /autotest/net_perf_test remains independent.
"""
from __future__ import annotations

import glob
import json
import os
import shlex
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))

# Shared sshpass/scp + this-run summary/tar-pull plumbing (comm/remote_run.py).
from comm.remote_run import (
    find_this_run_summary,
    pull_tar,
    stream_command,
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
    verdict = str(data.get("verdict") or "").upper()
    fails = []
    for row in data.get("rows") or data.get("cases") or data.get("summary") or []:
        if not isinstance(row, dict):
            continue
        status = str(row.get("verdict") or row.get("status") or row.get("result") or "").upper()
        if status in ("FAIL", "FAILED", "ERROR"):
            text = str(row.get("name") or row.get("case") or row.get("text") or row)
            evidence = ["%s=%s" % (key, row[key]) for key in (
                "link", "dev", "mode", "gbps", "forward_gbps", "reverse_gbps", "avg_gbps",
                "p50", "t_typical", "loss_pct", "errors", "threshold", "unit", "detail",
            ) if key in row and row[key] not in ("", None)]
            fails.append("FAIL  %s%s" % (text, ("  " + ", ".join(evidence)) if evidence else ""))
    if passed is None and fails:
        passed = False
    elif passed is None and verdict in ("PASS", "FAIL"):
        passed = verdict == "PASS"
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


def _stream_remote_ssh(ssh, remote_cmd, remote_dir, logger=None, run_timeout=7200, on_issue=None):
    """Run remote_cmd over ssh, streaming stdout line-by-line into logger.

    Returns ``(rc, seen_run_dir_or_None)``.
    """
    timeout = max(300, int(run_timeout or 7200))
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

    pending = ""

    def accept(chunk):
        nonlocal pending
        lines = (pending + chunk).split("\n")
        pending = lines.pop()
        for line in lines:
            _emit(line)
        if len(pending) >= 65536:
            _emit(pending)
            pending = ""

    try:
        rc = stream_command(ssh + [remote_cmd], timeout, accept)
    except subprocess.TimeoutExpired:
        detail = "控制端等待执行超过 %ss，DUT 负载状态未确认" % timeout
        if on_issue:
            on_issue("execute", "execution_timeout", detail)
        elif logger:
            logger.error("%s", detail)
        rc = 124
    finally:
        if pending:
            _emit(pending)
    return rc, seen_run_dir


def run_remote(
    logger, host, username, password, remote_dir,
    extra_argv=None, pull_to=None, run_timeout=7200, diagnostics=None,
):
    """Upload scripts, run on DUT; pull **this-run** ``logs/<RUN_ID>/`` only."""
    remote_dir = (remote_dir or "/home/net_perf").rstrip("/")
    ssh = _ssh_base(host, username, password)
    issues = diagnostics if diagnostics is not None else []

    def note(stage, code, detail):
        issues.append(dict(stage=stage, code=code, detail=detail))
        if logger:
            (logger.warning if stage == "collect" else logger.error)("[%s/%s] %s", stage, code, detail)

    def prepare(command, label):
        try:
            rc = subprocess.run(ssh + [command], timeout=60, check=False).returncode
        except subprocess.TimeoutExpired:
            note("prepare", "prepare_timeout", "%s超过 60s" % label)
            return 124
        except OSError as exc:
            note("prepare", "controller_error", "%s：%s" % (label, exc))
            return 1
        if rc:
            note("prepare", "prepare_failed", "%s失败，SSH/远端命令 rc=%s" % (label, rc))
        return rc

    rc = prepare("mkdir -p %s/logs" % shlex.quote(remote_dir), "创建远端目录")
    if rc:
        return rc, None

    for name in UPLOAD_NAMES:
        src = os.path.join(HERE, name)
        if not os.path.isfile(src):
            if logger:
                logger.warning("skip missing %s", name)
            continue
        try:
            _scp(host, username, password, src, "%s/%s" % (remote_dir, name))
        except TimeoutError as exc:
            note("upload", "upload_timeout", str(exc))
            return 124, None
        except (RuntimeError, OSError) as exc:
            note("upload", "upload_failed", "%s：%s" % (name, exc))
            return 1, None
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
    rc = prepare("rm -rf %s" % shlex.quote(expected_remote), "清理当次日志目录")
    if rc:
        return rc, None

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
            ssh, remote_cmd, remote_dir, logger=logger, run_timeout=run_timeout, on_issue=note,
        )
    except Exception as e:
        note("execute", "controller_error", str(e))
        return 1, None
    if rc and not any(issue["stage"] == "execute" for issue in issues):
        note("execute", "command_nonzero", "SSH/远端命令退出码 %s，请结合 DUT 输出定位" % rc)

    pulled = None
    if pull_to:
        # 只认当次 RUN_ID；stdout 解析仅作校验，禁止 ls -1dt 兜底
        remote_log = expected_remote
        if seen_run_dir and os.path.basename(seen_run_dir.rstrip("/")) != run_id:
            if logger:
                logger.warning(
                    "net_perf stdout run_dir=%s differs from RUN_ID=%s; still pull RUN_ID",
                    seen_run_dir, run_id,
                )
        dest = os.path.join(pull_to, run_id)
        if pull_tar(ssh, remote_log, dest, timeout=300,
                    on_issue=lambda code, detail: note("collect", code, detail)):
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
