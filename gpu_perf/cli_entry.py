"""CLI: gpu_perf_main."""
import os
import sys
import click

from comm.cli_options import gpu_perf_cli
from comm.entry_support import (
    LOGS_ROOT, _emit_failed_result_if_missing, _emit_final_verdict,
    _ensure_host, _prepare_tool, failure_reason,
)
from comm.logger import get_log_dir, resolve_run_log_dirs, run_stamp, setup_logger

def register(cli):
    @cli.command("gpu_perf_main")
    @gpu_perf_cli()
    def gpu_perf_main(
        host, username, password, tool, local, quick, scenarios, vendor,
        no_fabric, crosslink, remote_dir, pcie_theory_pct, run_timeout,
    ):
        """独立跑 GPU 性能测试（工程内 gpu_perf/）。

        外置 ``/autotest/gpu_perf`` 保持独立。``--tool`` 写入 diag_home（与 reboot 共用）。
        远端会上传脚本到 ``--remote-dir`` 后执行，并把日志拉回 artifacts。
        """
        from stress.reboottest.remote_checks import resolve_diag_bin
        from stress.reboottest.runner import prepare_host_support_files
        from gpu_perf.remote_runner import (
            build_argv, diag_home_from_tool, find_this_run_summary,
            load_fail_lines, run_local, run_remote,
        )

        ts = run_stamp()
        _log_dir, _sub = resolve_run_log_dirs("gpu_perf", "gpu_perf_main_%s" % ts)
        logger = setup_logger(log_name="gpu_perf", sub_dir=_sub, log_dir=_log_dir)
        from comm.standalone_switchinfo import StandaloneSwitchinfo
        _swinfo = StandaloneSwitchinfo(
            logger, host, username, password, local=local,
        )
        _swinfo_done = False
        _result_emitted = False
        try:
            _swinfo.start()
            tool_name, diag_zip = _prepare_tool(logger, tool)
            extra = build_argv(
                quick=quick, scenarios=scenarios, vendor=vendor or None,
                no_fabric=no_fabric, crosslink=crosslink,
                pcie_theory_pct=pcie_theory_pct,
            )
            # 仅拉到当次 gpu_perf 日志目录，禁止扫 LOGS_ROOT/gpu_perf 或其它历史
            pull_to = get_log_dir(logger) or os.path.join(LOGS_ROOT, "gpu_perf")
            pulled = None

            if local:
                diag_home = diag_home_from_tool(tool_name)
                if (
                    str(tool_name).startswith("/")
                    and str(tool_name).rstrip("/").endswith("diagnostics")
                ):
                    diag_home = os.path.dirname(str(tool_name).rstrip("/"))
                logger.info("gpu_perf_main local diag_home=%s", diag_home)
                rc = run_local(
                    extra, logger=logger, diag_home=diag_home or None, log_dir=pull_to,
                    run_timeout=run_timeout,
                )
                host_disp = "local"
            else:
                _ensure_host(host, username, password)
                if (
                    str(tool_name).startswith("/")
                    and str(tool_name).rstrip("/").endswith("diagnostics")
                ):
                    diag_home = os.path.dirname(str(tool_name).rstrip("/"))
                    logger.info("gpu_perf_main use DUT diag_home=%s", diag_home)
                else:
                    try:
                        pkg = prepare_host_support_files(
                            logger, host, username, password, tool_name, diag_zip=diag_zip,
                        )
                    except Exception as e:
                        logger.error("prepare diagnostics on DUT failed: %s", e)
                        sys.exit(1)
                    diag_bin = resolve_diag_bin(pkg)
                    diag_home = os.path.dirname(diag_bin) if diag_bin else diag_home_from_tool(pkg)
                    logger.info("gpu_perf_main uploaded tool=%s -> %s", tool_name, diag_home)

                rc, pulled = run_remote(
                    logger, host, username, password, remote_dir,
                    extra_argv=extra, diag_home=diag_home, pull_to=pull_to,
                    run_timeout=run_timeout,
                )
                host_disp = host
                if not pulled:
                    logger.error("gpu_perf pull of this-run logs failed")
                    if rc == 0:
                        rc = 1

            from comm.result_contract import cases_from_gpu_summary

            summary = find_this_run_summary([pulled, pull_to])
            summary_pass, fail_lines = load_fail_lines(summary)
            if summary_pass is None:
                logger.error("gpu_perf this-run summary.json missing")
                if rc == 0:
                    rc = 1
            elif rc == 0 and not summary_pass:
                rc = 1
            extras = []
            if fail_lines:
                extras.append("failures (%s):" % len(fail_lines))
                extras.extend(fail_lines)
            elif rc != 0:
                log_dir = pulled or get_log_dir(logger) or pull_to
                extras.append("原因: %s" % failure_reason(log_dir, rc))
                extras.append("日志: %s" % log_dir)
            if summary:
                extras.append("summary: %s" % summary)

            arts = []
            if summary:
                arts.append(summary)
                for name in ("report.html", "report.txt", "platform.json"):
                    p = os.path.join(os.path.dirname(summary), name)
                    if os.path.isfile(p):
                        arts.append(p)
            _post = _swinfo.finish()
            _swinfo_done = True
            if _post and rc == 0:
                rc = _post
            _emit_final_verdict(
                logger, "gpu_perf_main", rc == 0,
                lines=[
                    "host: %s" % host_disp,
                    "quick: %s  scenarios: %s" % (quick, scenarios),
                    "diag_home: %s" % diag_home,
                    "log: %s" % (pulled or get_log_dir(logger) or pull_to),
                ],
                extras=extras,
                exit_code=rc,
                host=host_disp,
                artifacts=arts,
                cases=cases_from_gpu_summary(summary),
            )
            _result_emitted = True
            sys.exit(rc)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
            if not _result_emitted:
                _emit_failed_result_if_missing(
                    logger, "gpu_perf_main", code,
                    lines=["gpu_perf_main failed before FINAL RESULT"],
                )
            raise
        except Exception as exc:
            if not _result_emitted:
                logger.error("gpu_perf_main failed before FINAL RESULT: %s", exc)
                _emit_failed_result_if_missing(
                    logger, "gpu_perf_main", 1,
                    lines=["gpu_perf_main failed before FINAL RESULT: %s" % exc],
                )
            raise
        finally:
            if not _swinfo_done:
                _swinfo.finish()
