"""CLI: net_perf_main."""
import datetime
import os
import sys
import click

from comm.cli_options import net_perf_cli
from comm.entry_support import _emit_final_verdict, _ensure_host
from comm.logger import get_log_dir, resolve_run_log_dirs, setup_logger
from stress.reboottest.logs import log_run_header

def register(cli):
    @cli.command("net_perf_main")
    @net_perf_cli()
    def net_perf_main(
        host, username, password, net_mode, local, bdf, duration, stress, mps,
        mtu, parallel, proto, size, remote_dir, extra, run_timeout,
    ):
        """网卡带宽/时延（工程内 net_perf/，源自 /autotest/net_perf_test）。

        ``--mode net|ib``；远端需 root（DUT 账号一般为 root）。结果拉回当次日志目录。
        """
        from net_perf.remote_runner import (
            build_argv, find_latest_summary, load_summary_pass, run_local, run_remote,
        )

        ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
        _log_dir, _sub = resolve_run_log_dirs("net_perf", "net_perf_%s_%s" % (net_mode, ts))
        logger = setup_logger(log_name="net_perf", sub_dir=_sub, log_dir=_log_dir)
        try:
            argv = build_argv(
                mode=net_mode, extra=extra or None, bdf=bdf, duration=duration,
                stress=stress, mtu=mtu, parallel=parallel, proto=proto, mps=mps, size=size,
            )
        except ValueError as e:
            raise click.UsageError(str(e))
        log_run_header(
            logger,
            title="net_perf_main start",
            mode=net_mode,
            host=host if not local else "local",
            argv=" ".join(argv),
        )
        pull_to = get_log_dir(logger) or _log_dir
        pulled = None
        diagnostics = []
        if local:
            rc = run_local(argv, logger=logger)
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
        summary = None if any(d["stage"] == "collect" for d in diagnostics) else (
            find_latest_summary([pulled, pull_to, get_log_dir(logger)])
        )
        summary_pass, fail_lines = load_summary_pass(summary)
        if summary_pass is False:
            diagnostics.append(dict(stage="evaluate", code="summary_failed",
                                    detail="; ".join(fail_lines[:5]) or "当次 summary 判定失败"))
            if rc == 0:
                rc = 1
        extras = []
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
        _emit_final_verdict(
            logger, "net_perf_main", rc == 0,
            lines=[
                "host: %s" % host_disp,
                "mode: %s" % net_mode,
                "log: %s" % (pulled or get_log_dir(logger) or pull_to),
            ],
            extras=extras + ["[%s/%s] %s" % (d["stage"], d["code"], d["detail"]) for d in diagnostics],
            diagnostics=diagnostics,
            exit_code=rc,
            host=host_disp,
            artifacts=arts,
            cases=cases_from_net_summary(summary),
        )
        sys.exit(rc)
