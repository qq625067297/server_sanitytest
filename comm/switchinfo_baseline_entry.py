"""CLI: switchinfo_baseline_main（烧录后采集拓扑基线，与 reboot 压测分开）。"""
import sys
import click

from comm.cli_options import _diag_default, crosslink_option, host_credentials
from comm.entry_support import _emit_final_verdict, _ensure_host, _prepare_tool
from comm.logger import get_log_dir, resolve_run_log_dirs, run_stamp, setup_logger
from stress.reboottest.logs import log_run_header

def register(cli):
    @cli.command("switchinfo_baseline_main")
    @host_credentials()
    @click.option(
        "--tool", default=_diag_default, show_default="lab_config.diagnostics_tools",
        help="diagnostics 包名/zip/DUT 路径",
    )
    @click.option("--switch-vendor", default=None, help="switchinfo vendor id")
    @click.option("--ssh-timeout", type=int, default=120, show_default=True)
    @click.option("--cmd-timeout", type=int, default=180, show_default=True)
    @click.option("--ignore-mep-driver/--no-ignore-mep-driver", default=False, show_default=True)
    @crosslink_option("不写则本步不配置 fabric。写 auto 则采集前自动选口并 cs set。fabric 已设置则不改")
    def switchinfo_baseline_main(
        host, username, password, tool, switch_vendor, ssh_timeout, cmd_timeout,
        ignore_mep_driver, crosslink,
    ):
        """烧录后采集当次 switchinfo 基线（写入日志目录 / WORKFLOW_RUN_DIR）。

        workflow 中放在 flash 之后、其它压测之前。测后始终对比当次基线。
        结论缺失、过期或不健康时，下一项开测前做完整复查；否则只做存活检查。
        成功的 reboot_main 若已对比 switchinfo，可以把结论记为健康。
        采集后按 port_bdf 改写 switchid，再写入当次目录。
        workflow 内写入 ``WORKFLOW_RUN_DIR/steps/<id>/``；单独跑则本命令当次目录。
        """
        from comm.switchinfo_gate import collect_and_publish_baseline

        _ensure_host(host, username, password)
        ts = run_stamp()
        _log_dir, _sub = resolve_run_log_dirs(
            "switchinfo_baseline",
            "switchinfo_baseline_%s_%s" % (host, ts),
        )
        logger = setup_logger(
            log_name="switchinfo_baseline",
            sub_dir=_sub,
            log_dir=_log_dir,
        )
        try:
            tool_name, diag_zip = _prepare_tool(logger, tool)
        except Exception as e:
            logger.error("diagnostics tool resolve failed: %s", e)
            _emit_final_verdict(
                logger, "switchinfo_baseline_main", False,
                lines=["host: %s" % host, "error: %s" % e],
            )
            sys.exit(1)
        log_run_header(
            logger,
            title="switchinfo baseline collect",
            host=host,
            tool=tool_name,
            switch_vendor=switch_vendor,
        )
        try:
            path = collect_and_publish_baseline(
                logger, host, username, password,
                tool=tool_name, diag_zip=diag_zip,
                switch_vendor=switch_vendor,
                ignore_mep_driver=ignore_mep_driver,
                ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
                crosslink=crosslink,
            )
        except Exception as e:
            logger.error("switchinfo baseline failed: %s", e)
            _emit_final_verdict(
                logger, "switchinfo_baseline_main", False,
                lines=["host: %s" % host, "error: %s" % e],
            )
            sys.exit(2)
        _emit_final_verdict(
            logger, "switchinfo_baseline_main", True,
            lines=[
                "host: %s" % host,
                "baseline: %s" % path,
                "log: %s" % (get_log_dir(logger) or ""),
            ],
        )
        sys.exit(0)

