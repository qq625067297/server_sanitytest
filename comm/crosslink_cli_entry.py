"""CLI: crosslink_fun_main (SERVER_SYS_FUN_023 set/clear)."""
import sys

import click

from comm.cli_options import _diag_default, crosslink_option, host_credentials
from comm.entry_support import _emit_final_verdict, _ensure_host, _prepare_tool
from comm.logger import get_log_dir, resolve_run_log_dirs, run_stamp, setup_logger
from stress.reboottest.logs import log_run_header


def register(cli):
    @cli.command("crosslink_fun_main")
    @host_credentials()
    @click.option(
        "--tool", default=_diag_default, show_default="lab_config.diagnostics_tools",
        help="diagnostics 包名/zip/DUT 路径",
    )
    @crosslink_option("不写则按 auto 自动选口")
    @click.option("--cycles", default=2, type=int, show_default=True, help="set/clear 往返次数")
    @click.option("--expect-speed", default="Gen5", show_default=True, help="F-USP/F-DSP 协商速率，如 Gen5")
    @click.option("--expect-width", default="x16", show_default=True, help="F-USP/F-DSP 协商宽度，如 x16")
    @click.option("--ssh-timeout", type=int, default=120, show_default=True)
    @click.option("--cmd-timeout", type=int, default=120, show_default=True)
    def crosslink_fun_main(
        host, username, password, tool, crosslink, cycles,
        expect_speed, expect_width, ssh_timeout, cmd_timeout,
    ):
        """SERVER_SYS_FUN_023：Crosslink 设置与清除（cs get/set/clear + port all Gen5 x16 UP）。"""
        from comm.crosslink_fun import crosslink_set_clear_main

        _ensure_host(host, username, password)
        ts = run_stamp()
        host_tag = str(host).replace(":", "_").replace("/", "_")
        _log_dir, _sub = resolve_run_log_dirs(
            "crosslink_fun",
            "crosslink_fun_%s_%s" % (host_tag, ts),
        )
        logger = setup_logger(log_name="crosslink_fun", sub_dir=_sub, log_dir=_log_dir)
        try:
            tool_name, diag_zip = _prepare_tool(logger, tool)
        except Exception as e:
            logger.error("diagnostics tool resolve failed: %s", e)
            _emit_final_verdict(
                logger, "crosslink_fun_main", False,
                lines=["host: %s" % host, "error: %s" % e],
            )
            sys.exit(1)
        spec = (crosslink or "").strip() or None
        log_run_header(
            logger,
            title="crosslink_fun_main SERVER_SYS_FUN_023",
            banner="crosslink_fun start",
            host=host,
            tool=tool_name,
            crosslink=spec,
            cycles=cycles,
            expect_speed=expect_speed,
            expect_width=expect_width,
        )
        try:
            ok = crosslink_set_clear_main(
                logger, host, username, password,
                tool=tool_name, diag_zip=diag_zip,
                crosslink=spec, cycles=cycles,
                expect_speed=expect_speed, expect_width=expect_width,
                ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
            )
        except Exception as e:
            logger.error("[crosslink] failed: %s", e)
            _emit_final_verdict(
                logger, "crosslink_fun_main", False,
                lines=["host: %s" % host, "error: %s" % e],
            )
            sys.exit(2)
        _emit_final_verdict(
            logger, "crosslink_fun_main", bool(ok),
            lines=[
                "host: %s" % host,
                "case_id: SERVER_SYS_FUN_023",
                "cycles: %s" % cycles,
                "log: %s" % (get_log_dir(logger) or ""),
            ],
        )
        sys.exit(0 if ok else 2)
