"""CLI: flashfw_main / flashfw_inband_main."""
import sys
import click

from comm.cli_options import flashfw_cli, flashfw_inband_cli
from comm.entry_support import (
    _collect_fw_version_msgs, _emit_final_verdict, _ensure_host,
    _header_if_explicit, _prepare_tool,
)
from comm.logger import get_log_dir, get_log_file, resolve_run_log_dirs, run_stamp, setup_logger
from flash_fw.flashfw_main import flashfw_main
from flash_fw.inband_flash import flashfw_inband_main
from stress.reboottest.logs import log_run_header

def register(cli):
    @cli.command("flashfw_main")
    @flashfw_cli()
    def flashfw_main_cmd(host, username, password, bmc_ip, bmc_user, bmc_pass, tool, uart1, uart2, uart3, uart4, git_or_svn, platform, projectname, cfg, release,
                         fw_branch, fw_tar, fw_image_path1, fw_image_path2, fw_image_path3, fw_image_path4, flash_timeout, compile_timeout, config,
                         ssh_timeout, cmd_timeout, wait_os_timeout, post_wait):
        """仅烧录：上传固件 → 串口刷写 → DUT reboot → 版本检查（不含 reboot 压测）。

        烧录后拉起 OS 优先走 BMC；workflow/job 的 ``bmc:`` / ``timings:`` 会传入此处。
        """
        _ensure_host(host, username, password)
        ctx = click.get_current_context()
        ts = run_stamp()
        host_tag = str(host).replace(":", "_").replace("/", "_")
        run_sub = "flashfw_%s_%s" % (host_tag, ts)
        _log_dir, _sub = resolve_run_log_dirs("flashfw", run_sub)
        logger = setup_logger(log_name="flashfw", sub_dir=_sub, log_dir=_log_dir)
        try:
            effective_tool, diag_zip = _prepare_tool(logger, tool)
        except Exception as e:
            logger.error("diagnostics tool resolve failed: %s", e)
            _emit_final_verdict(
                logger, "flashfw_main", False,
                lines=["host: %s" % host, "error: %s" % e],
            )
            sys.exit(1)
        try:
            header_extra = _header_if_explicit(
                ctx, platform=platform, projectname=projectname, cfg=cfg,
            )
            log_run_header(
                logger,
                title="flashfw_main start (flash only: upload → uart flash → reboot → version check)",
                banner="flashfw start",
                host=host,
                bmc_ip=bmc_ip,
                diag_tools=effective_tool,
                diag_zip=diag_zip,
                fw_tar=fw_tar,
                fw_image_path1=fw_image_path1,
                fw_image_path2=fw_image_path2,
                fw_image_path3=fw_image_path3,
                fw_image_path4=fw_image_path4,
                uart1=uart1,
                uart2=uart2,
                uart3=uart3,
                uart4=uart4,
                release=release,
                flash_timeout=flash_timeout,
                compile_timeout=compile_timeout,
                git_or_svn=git_or_svn,
                fw_branch=fw_branch,
                ssh_timeout=ssh_timeout,
                wait_os_timeout=wait_os_timeout,
                log_dir=get_log_dir(logger),
                **header_extra,
            )
            ok = flashfw_main(
                logger, host, username, password,
                fw_image_path1=fw_image_path1, fw_image_path2=fw_image_path2,
                fw_image_path3=fw_image_path3, fw_image_path4=fw_image_path4,
                git_or_svn=git_or_svn, projectname=projectname, platform=platform,
                uart1=uart1, uart2=uart2, uart3=uart3, uart4=uart4,
                cfg=cfg, release=release, config=config,
                tool=effective_tool, flash_timeout=flash_timeout, fw_tar=fw_tar,
                compile_timeout=compile_timeout, fw_branch=fw_branch,
                bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
                ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
                wait_os_timeout=wait_os_timeout, post_wait=post_wait,
            )
            skipped = ok == "skip"
            passed = ok is True
            _emit_final_verdict(
                logger,
                "flashfw_main",
                passed or skipped,
                skipped=skipped,
                lines=[
                    "host: %s" % host,
                    "flash:         %s" % ("SKIPPED" if skipped else ("PASSED" if passed else "FAILED")),
                    "log: %s" % (get_log_dir(logger) or ""),
                ],
                extras=_collect_fw_version_msgs(get_log_file(logger)),
            )
            sys.exit(0 if (passed or skipped) else 1)
        except SystemExit:
            raise
        except Exception as e:
            logger.error("flashfw_main failed: %s", e)
            _emit_final_verdict(
                logger, "flashfw_main", False,
                lines=["host: %s" % host, "error: %s" % e],
            )
            sys.exit(1)

    @cli.command("flashfw_inband_main")
    @flashfw_inband_cli()
    def flashfw_inband_main_cmd(
        host, username, password, bmc_ip, bmc_user, bmc_pass, tool,
        uart1, uart2, uart3, uart4, git_or_svn, platform, projectname, cfg, release,
        fw_branch, fw_tar, fw_image_path1, fw_image_path2, fw_image_path3, fw_image_path4,
        flash_timeout, compile_timeout, config,
        ssh_timeout, cmd_timeout, wait_os_timeout, post_wait,
        mode, cycles, old_fw_tar,
    ):
        """带内刷写：``dl fw`` + ``toggle fw`` → 重启检查 → 再重启；结束停在新版本。

        ``mode=once`` → SERVER_SYS_FUN_010；``mode=cycle`` → SERVER_SYS_FUN_011。
        默认各 Switch 共用同一 ``fw_image``：``--fw-tar`` 可为压缩包或直接 ``.bin``；
        各片不同时用 ``--fw-image-path1/2/...``（对应 Index 0/1/…）。不做 UART all_image。
        """
        _ensure_host(host, username, password)
        ctx = click.get_current_context()
        ts = run_stamp()
        host_tag = str(host).replace(":", "_").replace("/", "_")
        run_sub = "flashfw_inband_%s_%s_%s" % (mode, host_tag, ts)
        _log_dir, _sub = resolve_run_log_dirs("flashfw_inband", run_sub)
        logger = setup_logger(log_name="flashfw_inband", sub_dir=_sub, log_dir=_log_dir)
        try:
            effective_tool, diag_zip = _prepare_tool(logger, tool)
        except Exception as e:
            logger.error("diagnostics tool resolve failed: %s", e)
            _emit_final_verdict(
                logger, "flashfw_inband_main", False,
                lines=["host: %s" % host, "error: %s" % e],
            )
            sys.exit(1)
        try:
            header_extra = _header_if_explicit(
                ctx, platform=platform, projectname=projectname, cfg=cfg,
            )
            log_run_header(
                logger,
                title="flashfw_inband_main start (dl fw + toggle + dual reboot)",
                banner="flashfw_inband start",
                host=host,
                bmc_ip=bmc_ip,
                diag_tools=effective_tool,
                diag_zip=diag_zip,
                fw_tar=fw_tar,
                release=release,
                flash_timeout=flash_timeout,
                git_or_svn=git_or_svn,
                ssh_timeout=ssh_timeout,
                wait_os_timeout=wait_os_timeout,
                log_dir=get_log_dir(logger),
                mode=mode,
                cycles=cycles,
                old_fw_tar=old_fw_tar,
                **header_extra,
            )
            ok = flashfw_inband_main(
                logger, host, username, password,
                mode=mode, cycles=cycles,
                fw_tar=fw_tar, old_fw_tar=old_fw_tar,
                fw_image_path1=fw_image_path1, fw_image_path2=fw_image_path2,
                fw_image_path3=fw_image_path3, fw_image_path4=fw_image_path4,
                git_or_svn=git_or_svn or "svn",
                projectname=projectname, platform=platform,
                cfg=cfg, release=release, config=config,
                tool=effective_tool, flash_timeout=flash_timeout,
                bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
                ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
                wait_os_timeout=wait_os_timeout, post_wait=post_wait,
            )
            _emit_final_verdict(
                logger,
                "flashfw_inband_main",
                bool(ok),
                lines=[
                    "host: %s" % host,
                    "mode: %s" % mode,
                    "cycles: %s" % (cycles if mode == "cycle" else 1),
                    "flash_inband:  %s" % ("PASSED" if ok else "FAILED"),
                    "log: %s" % (get_log_dir(logger) or ""),
                ],
                extras=_collect_fw_version_msgs(get_log_file(logger)),
            )
            sys.exit(0 if ok else 1)
        except SystemExit:
            raise
        except Exception as e:
            logger.error("flashfw_inband_main failed: %s", e)
            _emit_final_verdict(
                logger, "flashfw_inband_main", False,
                lines=["host: %s" % host, "error: %s" % e],
            )
            sys.exit(1)
