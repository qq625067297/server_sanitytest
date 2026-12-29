"""CLI: reboot_main."""
import os
import sys
import click

from comm.cli_options import reboot_cli, timing_kwargs_from_params
from comm.entry_support import (
    _build_timings, _emit_final_verdict, _ensure_host, _prepare_tool,
)
from comm.logger import resolve_run_log_dirs, run_stamp, setup_logger
from stress.reboottest.logs import log_run_header
from stress.reboottest_asic import initialize_host, reboottest_main

def register(cli):
    @cli.command("reboot_main")
    @reboot_cli()
    def reboot_main(host, username, password, bmc_ip, bmc_user, bmc_pass, pdu_ip, pdu_ports, tool, uart1, uart2, uart3, uart4, mode, count, fail_policy, uart_cmd, script, crosslink, lane_margin, ssh_timeout, cmd_timeout, wait_os_timeout, post_wait, switch_vendor,
                    shutdown_grace, shutdown_hardoff_at, ipmi_status_timeout, ac_settle_timeout, bmc_recover_timeout, pdu_off_wait, pdu_on_min_stable, min_wait_off, consecutive_dead, boot_id_settle, ignore_mep_driver,
                    ignore_gpu_link_speed, ignore_link_speed, switchinfo_speed_retries, switchinfo_speed_retry_delay,
                    skip_init):
        """仅 reboot 压测。

        在 workflow 中串行多个 reboot_main 时：只复用当次 ``WORKFLOW_RUN_DIR/switchinfo_std.json``，
        不再另采基线。没有这份基线则失败。
        """
        import shutil
        from comm.logger import get_log_dir
        from comm.workflow import (
            WORKFLOW_RUN_DIR_ENV, WORKFLOW_STD_NAME,
            publish_switchinfo_std_to_workflow, workflow_std_path,
        )
        from stress.reboottest.runner import (
            prepare_host_support_files, _push_local_switchinfo_baseline,
        )
        from stress.reboottest.host_inventory import collect_host_inventory

        _ensure_host(host, username, password)
        if not mode:
            raise click.UsageError("reboot_main 需要 --mode warm|cold|ac（或 job 中 reboot.mode）")
        _log_dir, _sub = resolve_run_log_dirs(
            "reboottest",
            "%s_%s_%s" % (mode, host, run_stamp()),
        )
        logger = setup_logger(log_name="reboottest", sub_dir=_sub, log_dir=_log_dir)
        try:
            tool, diag_zip = _prepare_tool(logger, tool)
        except Exception as e:
            logger.error("diagnostics tool resolve failed: %s", e)
            _emit_final_verdict(
                logger, "reboot_main", False,
                lines=["host: %s" % host, "error: %s" % e],
            )
            sys.exit(1)
        try:
            log_run_header(
                logger,
                title="reboot test start (sanitytest reboot_main)",
                mode=mode,
                host=host,
                count=count,
                fail_policy=fail_policy,
                bmc_ip=bmc_ip,
                pdu_ip=pdu_ip,
                pdu_ports=pdu_ports,
                diag_tools=tool,
                diag_zip=diag_zip,
                switch_vendor=switch_vendor,
                uart1=uart1,
                uart2=uart2,
                uart3=uart3,
                uart4=uart4,
                script=script,
                crosslink=crosslink,
                ssh_timeout=ssh_timeout,
                cmd_timeout=cmd_timeout,
                wait_os_timeout=wait_os_timeout,
                post_wait=post_wait,
                ignore_mep_driver=ignore_mep_driver,
                ignore_link_speed=ignore_link_speed,
                ignore_gpu_link_speed=ignore_gpu_link_speed,
            )
            timings = _build_timings(**timing_kwargs_from_params(
                shutdown_grace=shutdown_grace,
                shutdown_hardoff_at=shutdown_hardoff_at,
                ipmi_status_timeout=ipmi_status_timeout,
                wait_os_timeout=wait_os_timeout,
                ac_settle_timeout=ac_settle_timeout,
                bmc_recover_timeout=bmc_recover_timeout,
                pdu_off_wait=pdu_off_wait,
                pdu_on_min_stable=pdu_on_min_stable,
                min_wait_off=min_wait_off,
                consecutive_dead=consecutive_dead,
                boot_id_settle=boot_id_settle,
                switchinfo_speed_retries=switchinfo_speed_retries,
                switchinfo_speed_retry_delay=switchinfo_speed_retry_delay,
            ))
            from stress.reboottest.preflight import run_preflight, PreflightError
            try:
                resolved_script = run_preflight(
                    logger, host, username, password,
                    mode=mode,
                    bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
                    pdu_ip=pdu_ip, pdu_ports=pdu_ports,
                    ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
                    uart1=uart1, uart2=uart2, uart3=uart3, uart4=uart4,
                    uart_cmd=uart_cmd, script=script,
                    check_chassis_on=True,
                )
                if resolved_script:
                    script = resolved_script
            except PreflightError as e:
                logger.error("[preflight] %s: %s", e.code, e.message)
                _emit_final_verdict(
                    logger, "reboot_main", False,
                    lines=[
                        "host: %s" % host,
                        "mode: %s" % mode,
                        "preflight: FAILED (%s)" % e.code,
                        "detail: %s" % e.message,
                    ],
                )
                sys.exit(2)

            # 仅认当次 workflow 一级目录下的 std（WORKFLOW_RUN_DIR），不扫其它天/其它目录
            wf_dir = (os.environ.get(WORKFLOW_RUN_DIR_ENV) or "").strip()
            wf_std = workflow_std_path(wf_dir) if wf_dir else None
            auto_skip = bool(wf_std and os.path.isfile(wf_std))
            in_workflow = bool(wf_dir)
            if in_workflow:
                # 基线只在 workflow 的 switchinfo_baseline 生成，后面 reboot 共用，不再另采。
                if not auto_skip:
                    logger.error(
                        "workflow baseline missing: %s/%s; reboot will not collect a new one",
                        wf_dir, WORKFLOW_STD_NAME,
                    )
                    _emit_final_verdict(
                        logger, "reboot_main", False,
                        lines=[
                            "host: %s" % host,
                            "mode: %s" % mode,
                            "init: FAILED",
                            "detail: workflow baseline missing",
                        ],
                        exit_code=2,
                    )
                    sys.exit(2)
                do_skip_init = True
            elif skip_init is None:
                do_skip_init = auto_skip
            else:
                do_skip_init = bool(skip_init)
                if do_skip_init and not auto_skip:
                    logger.warning(
                        "--skip-init 但当次目录无 %s，改为完整 initialize_host",
                        WORKFLOW_STD_NAME,
                    )
                    do_skip_init = False

            if do_skip_init and auto_skip:
                logger.info(
                    "skip initialize_host: found %s/%s (当次 workflow 一级目录)",
                    wf_dir, WORKFLOW_STD_NAME,
                )
                run_log = get_log_dir(logger) or ""
                local_std = os.path.join(run_log, WORKFLOW_STD_NAME) if run_log else ""
                try:
                    if local_std and os.path.abspath(wf_std) != os.path.abspath(local_std):
                        shutil.copy2(wf_std, local_std)
                    try:
                        collect_host_inventory(
                            logger, host, username, password,
                            ssh_timeout=ssh_timeout, cmd_timeout=max(180, int(cmd_timeout or 120)),
                        )
                    except Exception as e:
                        logger.warning("[host-inv] skipped: %s", e)
                    prepare_host_support_files(logger, host, username, password, tool, diag_zip=diag_zip)
                    push_src = local_std if local_std and os.path.isfile(local_std) else wf_std
                    _push_local_switchinfo_baseline(logger, host, username, password, push_src)
                    from stress.reboottest.runner import ensure_port_bdf_map
                    ensure_port_bdf_map(
                        logger, host, username, password, tool,
                        cmd_timeout=max(600, int(cmd_timeout or 120)),
                    )
                except Exception as e:
                    if in_workflow:
                        logger.error(
                            "reuse workflow baseline failed: %s; not collecting a new baseline",
                            e,
                        )
                        _emit_final_verdict(
                            logger, "reboot_main", False,
                            lines=[
                                "host: %s" % host,
                                "mode: %s" % mode,
                                "init: FAILED",
                                "detail: %s" % e,
                            ],
                            exit_code=2,
                        )
                        sys.exit(2)
                    logger.error("light init (reuse workflow std) failed: %s; fallback full initialize_host", e)
                    do_skip_init = False

            if not do_skip_init:
                try:
                    initialize_host(
                        logger, host, username, password,
                        timeout=wait_os_timeout, ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
                        post_wait=post_wait, diag_tools=tool, swvendor=switch_vendor,
                        ignore_mep_driver=ignore_mep_driver, diag_zip=diag_zip,
                    )
                except Exception as e:
                    from stress.reboottest.result_model import IterationFailure
                    if isinstance(e, IterationFailure):
                        # 详细原因已在 collect/抛出处打过；FINAL 再写一次即可。
                        logger.error(
                            "initialize_host failed, stop before stress: %s/%s",
                            e.stage, e.code,
                        )
                    else:
                        logger.error("initialize_host failed, stop before stress: %s", e)
                    _emit_final_verdict(
                        logger, "reboot_main", False,
                        lines=[
                            "host: %s" % host,
                            "mode: %s" % mode,
                            "init: FAILED",
                            "detail: %s" % e,
                        ],
                        exit_code=2,
                    )
                    sys.exit(2)
                # 单独跑 reboot 才发布自己采的基线。workflow 内基线已由 baseline 步发布。
                if not in_workflow:
                    publish_switchinfo_std_to_workflow(get_log_dir(logger), wf_dir or None, logger=logger)

            ret = reboottest_main(logger, host, username, password, bmc_ip, bmc_user, bmc_pass, pdu_ip, pdu_ports, count=count, fail_policy=fail_policy, mode=mode,
                            diagtools=tool, uart1=uart1, uart2=uart2, uart3=uart3, uart4=uart4, post_wait=post_wait, wait_timeout=wait_os_timeout, cmd_timeout=cmd_timeout, ssh_timeout=ssh_timeout, crosslink=crosslink, script=script, uart_cmd=uart_cmd, swvendor=switch_vendor,
                            timings=timings, ignore_mep_driver=ignore_mep_driver,
                            ignore_link_speed=ignore_link_speed, ignore_gpu_link_speed=ignore_gpu_link_speed, diag_zip=diag_zip,
                            skip_preflight=True, lane_margin=lane_margin)
            _emit_final_verdict(
                logger,
                "reboot_main",
                ret == 0,
                lines=[
                    "host: %s" % host,
                    "mode: %s  count: %s  fail_policy: %s" % (mode, count, fail_policy),
                    "skip_init: %s" % do_skip_init,
                    "log: %s" % (get_log_dir(logger) or ""),
                ],
                exit_code=ret,
                host=host,
            )
            sys.exit(ret)
        except SystemExit:
            raise
        except Exception as e:
            logger.error("reboot_main failed: %s", e)
            _emit_final_verdict(
                logger, "reboot_main", False,
                lines=["host: %s" % host, "mode: %s" % mode, "error: %s" % e],
            )
            sys.exit(1)

