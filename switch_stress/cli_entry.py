"""CLI: switch_stress_main (dual-Switch fabric P0/P1/P2)."""
import os
import sys

import click

from comm.cli_options import switch_stress_cli
from comm.entry_support import LOGS_ROOT, _emit_final_verdict, _ensure_host, _prepare_tool, failure_reason
from comm.logger import get_log_dir, resolve_run_log_dirs, run_stamp, setup_logger


def register(cli):
    @cli.command("switch_stress_main")
    @switch_stress_cli()
    def switch_stress_main(
        host, username, password, tool, list_cases, local, priority, case, no_deps,
        stress, soak, bytes_size, crosslink, no_fabric,
        fabric_links, diag_index, remote_dir, extra, run_timeout,
    ):
        """双 Switch 八卡 fabric 压测（工程内 switch_stress/）。

        外置 ``/autotest/switch_stress`` 保持独立。默认 P0 跑 Switch 压测和相对门禁，
        见包内 ``测试用例.md``。gpu_perf 出带宽报表；本入口不替代那份报表。
        D2D 写降频不按线速判定。

        日志：``resolve_run_log_dirs``（workflow → ``steps/<id>/``）；套件 ``--log-dir``
        落在当次目录下 ``suite/``，判定只认该次 ``RESULT.txt`` / ``result.json``。

        只看用例：``sanitytest.py switch_stress_main --list``（不需要主机）。
        """
        if list_cases:
            from switch_stress.run_suite import format_case_list
            for line in format_case_list():
                click.echo(line)
            return

        from stress.reboottest.remote_checks import resolve_diag_bin
        from stress.reboottest.runner import prepare_host_support_files
        from switch_stress.remote_runner import (
            build_argv, diag_bin_from_tool, load_result, result_path_in,
            run_local, run_remote,
        )

        ts = run_stamp()
        _log_dir, _sub = resolve_run_log_dirs("switch_stress", "switch_stress_main_%s" % ts)
        logger = setup_logger(log_name="switch_stress", sub_dir=_sub, log_dir=_log_dir)
        tool_name, diag_zip = _prepare_tool(logger, tool)
        spec = (crosslink or "").strip() or None
        pull_to = get_log_dir(logger) or os.path.join(LOGS_ROOT, "switch_stress")
        suite_local = os.path.join(pull_to, "suite")
        os.makedirs(suite_local, exist_ok=True)
        pulled = None

        if local:
            diag = diag_bin_from_tool(tool_name)
            if (
                str(tool_name).startswith("/")
                and str(tool_name).rstrip("/").endswith("diagnostics")
            ):
                diag = tool_name
            logger.info("switch_stress_main local diag=%s log_dir=%s", diag, suite_local)
            extra_argv = build_argv(
                priority=priority, case=case, no_deps=no_deps,
                stress=stress, soak=soak, bytes_size=bytes_size,
                crosslink=spec, no_fabric=no_fabric, fabric_links=fabric_links,
                diag=diag or None, diag_index=diag_index,
                log_dir=suite_local, extra=extra,
            )
            rc = run_local(extra_argv, logger=logger)
            host_disp = "local"
            result_path = result_path_in(suite_local)
        else:
            _ensure_host(host, username, password)
            if (
                str(tool_name).startswith("/")
                and str(tool_name).rstrip("/").endswith("diagnostics")
            ):
                diag = tool_name
                logger.info("switch_stress_main use DUT diag=%s", diag)
            else:
                try:
                    pkg = prepare_host_support_files(
                        logger, host, username, password, tool_name, diag_zip=diag_zip,
                    )
                except Exception as e:
                    logger.error("prepare diagnostics on DUT failed: %s", e)
                    sys.exit(1)
                diag = resolve_diag_bin(pkg) or diag_bin_from_tool(pkg)
                logger.info("switch_stress_main uploaded tool=%s -> %s", tool_name, diag)

            upload_cl = None
            remote_crosslink = spec
            if spec and os.path.isfile(str(spec)):
                upload_cl = os.path.abspath(spec)
                remote_crosslink = "%s/crosslink.json" % remote_dir.rstrip("/")

            remote_log_dir = "%s/logs/%s" % (remote_dir.rstrip("/"), ts)
            logger.info("switch_stress_main remote_log_dir=%s", remote_log_dir)
            extra_argv = build_argv(
                priority=priority, case=case, no_deps=no_deps,
                stress=stress, soak=soak, bytes_size=bytes_size,
                crosslink=remote_crosslink, no_fabric=no_fabric,
                fabric_links=fabric_links, diag=diag or None,
                diag_index=diag_index, log_dir=remote_log_dir, extra=extra,
            )
            rc, pulled = run_remote(
                logger, host, username, password, remote_dir,
                extra_argv=extra_argv, pull_to=pull_to,
                run_timeout=run_timeout, upload_crosslink=upload_cl,
                remote_log_dir=remote_log_dir,
            )
            host_disp = host
            result_path = result_path_in(pulled) or result_path_in(suite_local)

        summary_pass, fail_lines = load_result(result_path)
        if summary_pass is not None and rc == 0 and not summary_pass:
            rc = 1
        extras = []
        if fail_lines:
            extras.append("failures (%s):" % len(fail_lines))
            extras.extend(fail_lines[:20])
        elif rc != 0:
            log_dir = get_log_dir(logger) or suite_local
            extras.append("原因: %s" % failure_reason(pulled or suite_local or log_dir, rc))
            extras.append("日志: %s" % log_dir)
        if result_path:
            extras.append("result: %s" % result_path)

        arts = []
        if result_path:
            arts.append(result_path)
            for name in ("summary.tsv", "run.log"):
                p = os.path.join(os.path.dirname(result_path), name)
                if os.path.isfile(p):
                    arts.append(p)

        _emit_final_verdict(
            logger, "switch_stress_main", rc == 0,
            lines=[
                "host: %s" % host_disp,
                "priority: %s" % (case or priority or "P0"),
                "log: %s" % (get_log_dir(logger) or ""),
                "suite_log: %s" % (pulled or suite_local),
            ],
            extras=extras,
            artifacts=arts or None,
        )
        sys.exit(0 if rc == 0 else 2)
