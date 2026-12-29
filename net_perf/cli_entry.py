"""CLI: net_perf_main."""
import os
import sys
import click

from comm.cli_options import net_perf_cli
from comm.entry_support import _emit_failed_result_if_missing, _emit_final_verdict, _ensure_host
from comm.logger import get_log_dir, resolve_run_log_dirs, run_stamp, setup_logger
from stress.reboottest.logs import log_run_header


def _switch_nics_connected(logger, host, username, password, local):
    """True when at least two switch NICs have carrier. Used only to decide whether to run."""
    from comm.switch_endpoints import discover, workflow_switchinfo_path

    std = workflow_switchinfo_path()
    if local or std:
        bdfs = discover("net", std)
    else:
        bdfs = _remote_switch_nics(logger, host, username, password)
    if logger:
        logger.info("switch NICs from switchinfo/scan: %s", ",".join(bdfs) or "(none)")
    if len(bdfs) < 2:
        return False
    live = 0
    for bdf in bdfs:
        if _carrier_up(bdf, host, username, password, local):
            live += 1
    if logger:
        logger.info("switch NICs with carrier: %s", live)
    return live >= 2


def _remote_switch_nics(logger, host, username, password):
    import shlex
    import subprocess
    from comm.remote_run import scp, ssh_base

    remote_dir = "/tmp/switch_endpoints_scan"
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ssh = ssh_base(host, username, password)
    subprocess.run(ssh + ["mkdir -p %s/comm" % remote_dir], check=False, timeout=30)
    scp(host, username, password, os.path.join(here, "comm", "switch_endpoints.py"),
        remote_dir + "/comm/switch_endpoints.py")
    scp(host, username, password, os.path.join(here, "comm", "sysfs_timed.py"),
        remote_dir + "/comm/sysfs_timed.py")
    init_py = os.path.join(here, "comm", "__init__.py")
    if os.path.isfile(init_py):
        scp(host, username, password, init_py, remote_dir + "/comm/__init__.py")
    cmd = (
        "PYTHONPATH=%s python3 -c %s"
        % (shlex.quote(remote_dir), shlex.quote(
            "from comm.switch_endpoints import scan_live; print('\\n'.join(scan_live('net')))"
        ))
    )
    proc = subprocess.run(ssh + [cmd], capture_output=True, text=True, timeout=120, check=False)
    if proc.returncode != 0:
        raise RuntimeError("scan switch NICs failed: %s" % ((proc.stderr or "")[:300]))
    return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]


def _carrier_up(bdf, host, username, password, local):
    if local:
        from comm.sysfs_timed import sysfs_isdir, sysfs_listdir, sysfs_read_text
        base = "/sys/bus/pci/devices/%s/net" % bdf
        try:
            if not sysfs_isdir(base):
                return False
            names = sysfs_listdir(base)
        except TimeoutError:
            return False
        for name in names:
            path = os.path.join(base, name, "carrier")
            try:
                if sysfs_read_text(path, max_bytes=8).strip() == "1":
                    return True
            except TimeoutError:
                return False
            except OSError:
                continue
        return False
    import shlex
    import subprocess
    from comm.remote_run import ssh_base

    cmd = (
        "for n in /sys/bus/pci/devices/%s/net/*; do "
        "timeout 5 cat \"$n/carrier\" 2>/dev/null; done"
    ) % shlex.quote(bdf)
    proc = subprocess.run(
        ssh_base(host, username, password) + [cmd],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError("read NIC carrier failed for %s: %s" % (bdf, (proc.stderr or "")[:200]))
    return "1" in (proc.stdout or "").split()


def register(cli):
    @cli.command("net_perf_main")
    @net_perf_cli()
    def net_perf_main(
        host, username, password, net_mode, local, bdf, duration, stress, mps,
        mtu, parallel, proto, size, remote_dir, extra, run_timeout,
        require_switch_link,
    ):
        """网卡带宽/时延（工程内 net_perf/，源自 /autotest/net_perf_test）。

        不写 ``--bdf`` 时由脚本按网线自动配对整机网卡。``--require-switch-link``
        只决定要不要开跑：switch 下网卡未连通则 SKIP，开跑后仍按脚本扫整机。
        """
        from net_perf.remote_runner import (
            argv_error, build_argv, find_this_run_summary, load_summary_pass,
            run_local, run_remote,
        )

        ts = run_stamp()
        _log_dir, _sub = resolve_run_log_dirs("net_perf", "net_perf_%s_%s" % (net_mode, ts))
        logger = setup_logger(log_name="net_perf", sub_dir=_sub, log_dir=_log_dir)
        from comm.standalone_switchinfo import StandaloneSwitchinfo
        _swinfo = StandaloneSwitchinfo(
            logger, host, username, password, local=local,
        )
        _swinfo_done = False
        _result_emitted = False
        try:
            try:
                argv = build_argv(
                    mode=net_mode, extra=extra or None, bdf=bdf, duration=duration,
                    stress=stress, mtu=mtu, parallel=parallel, proto=proto, mps=mps, size=size,
                )
            except ValueError as e:
                argv = []
                parse_err = str(e)
            else:
                parse_err = argv_error(argv)
            if parse_err:
                _swinfo_done = True
                logger.error("net_perf 参数解析失败: %s", parse_err)
                _emit_final_verdict(
                    logger, "net_perf_main", False,
                    lines=["参数解析失败，测试未开始", parse_err],
                    host=None if local else host,
                    exit_code=2,
                )
                _result_emitted = True
                sys.exit(2)

            _swinfo.start()
            skipped = False
            skip_reason = ""
            inspect_failed = False
            if require_switch_link and not bdf:
                if not local:
                    _ensure_host(host, username, password)
                try:
                    connected = _switch_nics_connected(logger, host, username, password, local)
                except Exception as exc:
                    logger.error("switch NIC link check failed: %s", exc)
                    inspect_failed = True
                    connected = False
                    argv = []
                if not inspect_failed and not connected:
                    skipped = True
                    skip_reason = "switch 下网卡未连通"
                    argv = []
            log_run_header(
                logger,
                title="net_perf_main start",
                mode=net_mode,
                host=host if not local else "local",
                argv=" ".join(argv) if argv else "(skip)",
            )
            pull_to = get_log_dir(logger) or _log_dir
            pulled = None
            diagnostics = []
            if inspect_failed:
                rc = 1
                host_disp = "local" if local else host
                skip_reason = "switch 下网卡连通检查失败"
            elif skipped:
                logger.info("net_perf skip: %s", skip_reason)
                rc = 0
                host_disp = "local" if local else host
            elif local:
                rc = run_local(argv, logger=logger, pull_to=pull_to, run_timeout=run_timeout)
                host_disp = "local"
            else:
                _ensure_host(host, username, password)
                rc, pulled = run_remote(
                    logger, host, username, password, remote_dir,
                    extra_argv=argv, pull_to=pull_to, run_timeout=run_timeout, diagnostics=diagnostics,
                )
                host_disp = host

            from comm.result_contract import cases_from_net_summary

            # 拉取失败时目录可能只有半份归档，不从中读取通过/失败结论。
            collect_failed = any(d["stage"] == "collect" for d in diagnostics)
            if collect_failed and rc == 0:
                rc = 1
            if not local and not skipped and not inspect_failed and not pulled:
                logger.error("net_perf pull of this-run logs failed")
                if rc == 0:
                    rc = 1
            summary = None if skipped or inspect_failed or collect_failed else (
                find_this_run_summary([pulled, pull_to, get_log_dir(logger)])
            )
            summary_pass, fail_lines = load_summary_pass(summary)
            if not skipped and not inspect_failed and summary_pass is not True:
                diagnostics.append(dict(
                    stage="evaluate",
                    code="summary_failed" if summary_pass is False else "summary_missing",
                    detail=("; ".join(fail_lines[:5]) or "当次 summary 判定失败")
                    if summary_pass is False else "当次 summary/RESULT 缺失或拉取失败",
                ))
                if rc == 0:
                    rc = 1
            extras = []
            if skip_reason:
                extras.append(skip_reason)
            if fail_lines:
                extras.append("failures (%s):" % len(fail_lines))
                extras.extend(fail_lines)
            if summary:
                extras.append("summary: %s" % summary)
            arts = []
            if summary:
                arts.append(summary)
                for name in ("report.html", "platform.json"):
                    p = os.path.join(os.path.dirname(summary), name)
                    if os.path.isfile(p):
                        arts.append(p)
            _post = _swinfo.finish()
            _swinfo_done = True
            if _post and rc == 0:
                rc = _post
                skipped = False
            result_lines = [
                "host: %s" % host_disp,
                "mode: %s" % net_mode,
                "log: %s" % (pulled or get_log_dir(logger) or pull_to),
            ]
            for diag in diagnostics:
                detail = str(diag.get("detail") or "")
                if any(marker in detail for marker in (
                    "没有 iperf3", "没有 python3", "iperf3 不支持",
                    "没有 sockperf", "没有可测试的端口对",
                )):
                    result_lines.append(detail)
                    break
            _emit_final_verdict(
                logger, "net_perf_main", rc == 0 and not skipped,
                skipped=skipped,
                lines=result_lines,
                extras=extras + ["[%s/%s] %s" % (d["stage"], d["code"], d["detail"]) for d in diagnostics],
                diagnostics=diagnostics,
                exit_code=0 if skipped else rc,
                host=host_disp,
                artifacts=arts,
                cases=cases_from_net_summary(summary),
            )
            _result_emitted = True
            sys.exit(0 if skipped else rc)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
            if not _result_emitted:
                _emit_failed_result_if_missing(
                    logger, "net_perf_main", code,
                    lines=["net_perf_main failed before FINAL RESULT"],
                )
            raise
        except Exception as exc:
            if not _result_emitted:
                logger.error("net_perf_main failed before FINAL RESULT: %s", exc)
                _emit_failed_result_if_missing(
                    logger, "net_perf_main", 1,
                    lines=["net_perf_main failed before FINAL RESULT: %s" % exc],
                )
            raise
        finally:
            if not _swinfo_done:
                _swinfo.finish()
