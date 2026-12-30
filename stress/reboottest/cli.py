#!/usr/bin/env python3
import argparse
import sys
import os

from .result_model import (
    STRESS_DEFAULTS,
    DIAGNOSTICS_TOOLS_DEFAULT,
    IGNORE_GPU_LINK_SPEED_DEFAULT,
    IGNORE_MEP_DRIVER_DEFAULT,
    IGNORE_LINK_SPEED_DEFAULT,
    SWITCHINFO_VENDOR,
)
from .runner import (
    run_mode_iterations, initialize_host,
    apply_runtime_settings, diag_tools as _diag_tools_ref,
    _TIMING_KEYS as _RUNNER_TIMING_KEYS,
)
from .power import clear_bmc_sel, check_power_status
from .logs import setup_logger, log_final_run_summary, log_error_message_summary, log_run_header
from comm.entry_support import _prepare_tool


def _cfg(key, fallback):
    val = STRESS_DEFAULTS.get(key) if isinstance(STRESS_DEFAULTS, dict) else None
    return fallback if val is None else val


def parse_pdu_ports(pdu_ports):
    if not pdu_ports:
        return []
    return [int(x) for x in pdu_ports.split(',') if x]


def resolve_crosslink_arg(logger, host, username, password, diag_tool_name, crosslink_path):
    """Return space-separated ``cs set`` args, or None to skip fabric.

    统一三种写法：``auto`` / ``crosslink.json`` / ``"0 20 0 1 4 0"``。
    json 路径与 FUN_023 共用 ``prepare_dut_crosslink_json``。
    """
    from comm.crosslink_fun import (
        CROSSLINK_JSON, crosslink_spec_text, prepare_dut_crosslink_json,
        resolve_crosslink_set_target,
    )
    crosslink_path = crosslink_spec_text(crosslink_path)
    if not crosslink_path:
        return None
    from .remote_checks import resolve_diag_bin

    diag = resolve_diag_bin(diag_tool_name) or (
        "/home/%s/diagnostics" % str(diag_tool_name or "diagtools").strip()
    )
    target = resolve_crosslink_set_target(
        crosslink_path,
        empty_means="none",
        diag_bin=diag,
        logger=logger,
        host=host,
        username=username,
        password=password,
    )
    if target.get("skip"):
        return None
    if target.get("kind") != CROSSLINK_JSON:
        return " ".join(str(x) for x in (target.get("argv_tail") or []))
    return prepare_dut_crosslink_json(
        logger, host, username, password, str(crosslink_path).strip(),
    )


def validate_mode_inputs(mode, host, username, password, bmc_ip=None, bmc_user=None, bmc_pass=None, pdu_ip=None, pdu_ports=None):
    if mode == "warm":
        if not all([host, username, password]):
            raise RuntimeError("warm mode requires host/username/password")
    elif mode == "cold":
        if not all([host, username, password, bmc_ip, bmc_user, bmc_pass]):
            raise RuntimeError("cold mode requires host/username/password and BMC parameters")
    elif mode == "ac":
        if not all([host, username, password, bmc_ip, bmc_user, bmc_pass, pdu_ip]):
            raise RuntimeError("ac mode requires host/username/password, BMC and PDU parameters")
        if not pdu_ports:
            raise RuntimeError("ac mode requires PDU ports")
    else:
        raise RuntimeError(f"unsupported mode: {mode}")


def finalize_run(logger, run_summary):
    log_final_run_summary(logger, run_summary)
    try:
        from .remote_checks import get_log_dir_path
        from .iteration_report import report_paths
        log_dir = get_log_dir_path(logger)
        if log_dir:
            xlsx = report_paths(log_dir).get("xlsx")
            if xlsx and os.path.isfile(xlsx):
                logger.info(f"iteration report excel: {xlsx}")
    except Exception:
        pass
    if run_summary.get("forced_stop"):
        log_error_message_summary(logger)
        logger.error("reboot forced stop (fatal stage/code); workflow will abort later steps")
        return 2
    if run_summary["failures"]:
        log_error_message_summary(logger)
        return 1
    logger.info("all iterations passed")
    return 0


def build_timings_dict(ns, keys=None):
    keys = keys or _RUNNER_TIMING_KEYS
    out = {}
    for k in keys:
        try:
            out[k] = getattr(ns, k)
        except AttributeError:
            out[k] = None
    return out


def execute_mode_run(logger, mode, host, username, password, count, fail_policy, ssh_timeout, ssh_retry, retry_delay, post_wait,
                     wait_timeout, cmd_timeout, uart1, uart2, script=None, report_file=None, initialize_before_run=False, uart_cmd=None,
                     bmc_ip=None, bmc_user=None, bmc_pass=None, pdu_ip=None, pdu_ports=None, ipmi_retry=3, pdu_retry=3, swvendor=None,
                     timings=None, ignore_mep_driver=None, ignore_link_speed=None, ignore_gpu_link_speed=None,
                     uart3=None, uart4=None, skip_preflight=False, lane_margin=False):
    ports = parse_pdu_ports(pdu_ports)
    validate_mode_inputs(mode, host, username, password, bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass, pdu_ip=pdu_ip, pdu_ports=ports)

    if not skip_preflight:
        from .preflight import run_preflight, PreflightError
        try:
            resolved = run_preflight(
                logger, host, username, password,
                mode=mode,
                bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
                pdu_ip=pdu_ip, pdu_ports=ports,
                ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
                uart1=uart1, uart2=uart2, uart3=uart3, uart4=uart4,
                uart_cmd=uart_cmd, script=script,
                check_chassis_on=True,
            )
            if resolved:
                script = resolved
        except PreflightError as e:
            logger.error("[preflight] %s: %s", e.code, e.message)
            raise RuntimeError("[preflight] %s" % e.message)
    elif script:
        # Still rewrite missing --script paths when preflight is skipped.
        from .preflight import resolve_and_probe_remote_script, PreflightError
        try:
            resolved = resolve_and_probe_remote_script(
                logger, host, username, password, script,
                ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
            )
            if resolved:
                script = resolved
        except PreflightError as e:
            logger.error("[script-resolve] %s: %s", e.code, e.message)
            raise RuntimeError("[script-resolve] %s" % e.message)

    if lane_margin:
        logger.info("[lane-margin] enabled for this mode run")

    clear_bmc_sel(logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout)

    if mode == "ac":
        # Chassis must already be on. Do not power on here: some BMCs mishandle
        # an early power-on. AC restore itself uses chassis policy always-on.
        check_power_status(
            bmc_ip, bmc_user, bmc_pass, expected_status="Chassis Power is on",
            timeout=120, cmd_timeout=cmd_timeout, retry_actions=False,
        )
    elif mode == "cold":
        check_power_status(bmc_ip, bmc_user, bmc_pass, expected_status="Chassis Power is on", timeout=120, cmd_timeout=cmd_timeout)

    if initialize_before_run:
        from .runner import diag_tools as _dt, diag_tools_zip as _dz
        initialize_host(
            logger, host, username, password, wait_timeout, ssh_timeout, cmd_timeout, post_wait,
            diag_tools=_dt, swvendor=swvendor, ignore_mep_driver=ignore_mep_driver, diag_zip=_dz,
        )
    else:
        # Init skipped (workflow 已在当次目录准备好 host): reuse same-run
        # parent host_inventory / switchinfo_std only; never category/history dirs.
        try:
            from .host_inventory import ensure_host_inventory
            ensure_host_inventory(
                logger, host, username, password,
                ssh_timeout=ssh_timeout, cmd_timeout=max(180, int(cmd_timeout or 120)),
            )
        except Exception as e:
            logger.warning(f"[host-inv] collect before mode run skipped: {e}")
        try:
            from .runner import ensure_local_switchinfo_baseline
            from .remote_checks import get_log_dir_path
            ensure_local_switchinfo_baseline(logger, get_log_dir_path(logger))
        except Exception as e:
            logger.warning(f"[switchinfo] ensure baseline in mode dir skipped: {e}")

    from .runner import crosslink as _crosslink_var
    # Resolve after each reboot. Fabric is gone then, so auto can see free ports.
    # Do not cs get before the reboot: leftover fabric occupies those ports.
    crosslink_arg = str(_crosslink_var).strip() if _crosslink_var else None
    return run_mode_iterations(
        logger, mode, host, username, password,
        count, fail_policy,
        ssh_timeout, ssh_retry, retry_delay, post_wait,
        wait_timeout, cmd_timeout, uart1, uart2, script=script, report_file=report_file, crosslink_arg=crosslink_arg, uart_cmd=uart_cmd,
        bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
        pdu_ip=pdu_ip, pdu_ports=ports, ipmi_retry=ipmi_retry, pdu_retry=pdu_retry, swvendor=swvendor,
        timings=timings, ignore_mep_driver=ignore_mep_driver,
        ignore_link_speed=ignore_link_speed, ignore_gpu_link_speed=ignore_gpu_link_speed,
        uart3=uart3, uart4=uart4, lane_margin=lane_margin,
    )


def execute_reboottest(logger, mode, host, username, password, count, fail_policy, diagtools, crosslink, ssh_timeout, ssh_retry,
                       retry_delay, post_wait, wait_timeout, cmd_timeout, ipmi_retry, pdu_retry, uart1, uart2,
                       script=None, report_file=None, initialize_before_run=False, uart_cmd=None,
                       bmc_ip=None, bmc_user=None, bmc_pass=None, pdu_ip=None, pdu_ports=None, swvendor=None,
                       timings=None, ignore_mep_driver=None, ignore_link_speed=None, ignore_gpu_link_speed=None,
                       diag_zip=None, uart3=None, uart4=None, skip_preflight=False, lane_margin=False):
    log_run_header(
        logger,
        title="reboot stress test start",
        mode=mode,
        host=host,
        count=count,
        fail_policy=fail_policy,
        bmc_ip=bmc_ip,
        pdu_ip=pdu_ip,
        pdu_ports=pdu_ports,
        diag_tools=diagtools,
        diag_zip=diag_zip,
        switch_vendor=swvendor,
        uart1=uart1,
        uart2=uart2,
        uart3=uart3,
        uart4=uart4,
        script=script,
        crosslink=crosslink,
        ssh_timeout=ssh_timeout,
        cmd_timeout=cmd_timeout,
        wait_os_timeout=wait_timeout,
        post_wait=post_wait,
        initialize_before_run=initialize_before_run,
        ignore_mep_driver=ignore_mep_driver,
        ignore_link_speed=ignore_link_speed,
        ignore_gpu_link_speed=ignore_gpu_link_speed,
    )
    apply_runtime_settings(
        diagtools, crosslink, swvendor=swvendor, timings=timings,
        ignore_mep_driver=ignore_mep_driver,
        ignore_link_speed=ignore_link_speed,
        ignore_gpu_link_speed=ignore_gpu_link_speed,
        diag_zip=diag_zip,
    )
    run_summary = execute_mode_run(
        logger, mode, host, username, password, count, fail_policy, ssh_timeout, ssh_retry, retry_delay, post_wait,
        wait_timeout, cmd_timeout, uart1, uart2, script=script, report_file=report_file, initialize_before_run=initialize_before_run, uart_cmd=uart_cmd,
        bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass, pdu_ip=pdu_ip, pdu_ports=pdu_ports, ipmi_retry=ipmi_retry, pdu_retry=pdu_retry,
        swvendor=swvendor, timings=timings, ignore_mep_driver=ignore_mep_driver,
        ignore_link_speed=ignore_link_speed, ignore_gpu_link_speed=ignore_gpu_link_speed,
        uart3=uart3, uart4=uart4, skip_preflight=skip_preflight, lane_margin=lane_margin,
    )
    return finalize_run(logger, run_summary)


def reboottest_main(logger, host, username, password, bmc_ip=None, bmc_user=None, bmc_pass=None, pdu_ip=None, pdu_ports=None, count=100, mode='warm', fail_policy='stop', diagtools='diagtools', crosslink=None, ssh_timeout=120, ssh_retry=3, retry_delay=10, post_wait=120, wait_timeout=120, cmd_timeout=120, ipmi_retry=3, pdu_retry=3, uart1=None, uart2=None, script=None, report_file=None, uart_cmd=None, swvendor=None, timings=None, ignore_mep_driver=None, ignore_link_speed=None, ignore_gpu_link_speed=None, diag_zip=None, uart3=None, uart4=None, skip_preflight=False, lane_margin=False):
    try:
        return execute_reboottest(
            logger, mode, host, username, password, count, fail_policy, diagtools, crosslink, ssh_timeout, ssh_retry,
            retry_delay, post_wait, wait_timeout, cmd_timeout, ipmi_retry, pdu_retry, uart1, uart2,
            script=script, report_file=report_file, initialize_before_run=False, uart_cmd=uart_cmd,
            bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass, pdu_ip=pdu_ip, pdu_ports=pdu_ports, swvendor=swvendor,
            timings=timings, ignore_mep_driver=ignore_mep_driver,
            ignore_link_speed=ignore_link_speed, ignore_gpu_link_speed=ignore_gpu_link_speed,
            diag_zip=diag_zip, uart3=uart3, uart4=uart4, skip_preflight=skip_preflight, lane_margin=lane_margin,
        )
    except Exception as e:
        logger.error(f"{e}")
        code = getattr(e, "code", "")
        if code == "switchinfo_baseline_missing":
            return 2
        return 1


def main():
    parser = argparse.ArgumentParser(
        description="reboot stress test (defaults from comm/config/reboottest_defaults.yaml profile=stress)"
    )
    parser.add_argument("host", nargs='?')
    parser.add_argument("username", nargs='?')
    parser.add_argument("password", nargs='?')
    parser.add_argument("bmc_ip", nargs='?')
    parser.add_argument("bmc_user", nargs='?')
    parser.add_argument("bmc_pass", nargs='?')
    parser.add_argument("pdu_ip", nargs='?')
    parser.add_argument("pdu_ports", nargs='?')
    parser.add_argument("--count", type=int, default=int(_cfg("count", 100)))
    parser.add_argument("--mode", choices=["warm", "cold", "ac"], default="warm")
    parser.add_argument("--fail-policy", choices=["stop", "continue"], default=str(_cfg("fail_policy", "stop")))
    parser.add_argument("--report-file", default=None)
    parser.add_argument("--param-file", default="param.txt")
    parser.add_argument("--ssh-timeout", type=int, default=int(_cfg("ssh_timeout", 30)))
    parser.add_argument("--ssh-retry", type=int, default=int(_cfg("ssh_retry", 3)))
    parser.add_argument("--cmd-timeout", type=int, default=int(_cfg("cmd_timeout", 120)))
    parser.add_argument("--ipmi-retry", type=int, default=int(_cfg("ipmi_retry", 3)))
    parser.add_argument("--pdu-retry", type=int, default=int(_cfg("pdu_retry", 3)))
    parser.add_argument("--wait-os-timeout", type=int, default=int(_cfg("wait_os_timeout", 2400)), help="等待 OS 起来的总超时（秒）；开机后等 SSH 时也会作为下限（慢开机请加大）")
    parser.add_argument("--post-wait", type=int, default=int(_cfg("post_wait", 90)), help="OS 起来后额外等待（秒），给 PCIe link 训练留时间")
    parser.add_argument("--retry-delay", type=int, default=int(_cfg("retry_delay", 5)))
    parser.add_argument("--uart1", default=None, help="串口1（通常对应 SwitchID 0；自动映射以 SwitchID 为准）")
    parser.add_argument("--uart2", default=None, help="串口2（通常对应 SwitchID 1；同 sid 多片时板名用 MEP BDF 兜底）")
    parser.add_argument("--uart3", default=None, help="串口3（通常对应 SwitchID 2）")
    parser.add_argument("--uart4", default=None, help="串口4（通常对应 SwitchID 3）")
    parser.add_argument(
        "--uart-cmd", default=None,
        help="串口命令，多个用逗号分隔；末尾纯数字为超时如 'aer all 5'；"
             "未指定 --uart* 时自动扫口：按 SwitchID 映射，同 sid 板名用 MEP BDF 兜底；默认附加 aer all",
    )
    parser.add_argument(
        "--crosslink", type=str, default=None,
        help="fabric：crosslink.json、六个整数，或 auto。不写则不配置。每轮重启后 fabric 已清除，再按该参数 cs set",
    )
    parser.add_argument(
        "--script", type=str, default=None,
        help="DUT command (optional args). Missing first-token path → basename search; args kept",
    )
    parser.add_argument(
        "--lane-margin", action=argparse.BooleanOptionalAction, default=False,
        help="每轮 reboot 后收集 PCIe lane margin（comm/lane_margin_test.py；默认关闭）",
    )
    parser.add_argument("--diag-tools", type=str, default=DIAGNOSTICS_TOOLS_DEFAULT, help="diagnostics：comm/tools 下的包名、zip 路径，或 DUT 上 diagnostics 绝对路径")
    parser.add_argument("--switch-vendor", type=str, default=None, help=f"switchinfo switch vendor id，默认 {SWITCHINFO_VENDOR}")
    parser.add_argument("--shutdown-grace", type=int, default=int(_cfg("shutdown_grace", 600)), help="OS 软关机 + BMC 硬关总宽限（秒）")
    parser.add_argument("--shutdown-hardoff-at", type=int, default=_cfg("shutdown_hardoff_at", None), help="从第几秒开始允许触发 IPMI 硬关")
    parser.add_argument("--ipmi-status-timeout", type=int, default=int(_cfg("ipmi_status_timeout", 1200)), help="ensure_power_status 硬超时（秒）；含等 OS SSH（慢开机机器请加大，或依赖 --wait-os-timeout）")
    parser.add_argument("--ac-settle-timeout", type=int, default=int(_cfg("ac_settle_timeout", 600)), help="AC PDU ON 后等待 chassis 自行上电的最长窗口（秒），不发 power on")
    parser.add_argument("--bmc-recover-timeout", type=int, default=int(_cfg("bmc_recover_timeout", 300)), help="AC PDU ON 后等待 BMC 重新可达的超时（秒）")
    parser.add_argument("--pdu-off-wait", type=int, default=int(_cfg("pdu_off_wait", 30)), help="PDU OFF 后等待掉电/放电参考时长（秒）")
    parser.add_argument("--pdu-on-min-stable", type=int, default=int(_cfg("pdu_on_min_stable", 20)), help="AC PDU ON 后同一电源状态需稳定秒数")
    parser.add_argument("--min-wait-off", type=int, default=int(_cfg("min_wait_off", 20)), help="确认关机后还需保持的最短秒数")
    parser.add_argument("--consecutive-dead", type=int, default=int(_cfg("consecutive_dead", 5)), help="host ping+ssh 连续失败轮数阈值")
    parser.add_argument("--boot-id-settle", type=int, default=int(_cfg("boot_id_settle", 20)), help="OS 起来后额外观察 boot_id 是否稳定的秒数")
    parser.add_argument("--ignore-mep-driver", action=argparse.BooleanOptionalAction, default=IGNORE_MEP_DRIVER_DEFAULT, help="对 MEP 跳过 driver 检查")
    parser.add_argument("--ignore-gpu-link-speed", action=argparse.BooleanOptionalAction, default=IGNORE_GPU_LINK_SPEED_DEFAULT, help="默认忽略 NVIDIA/AMD/Intel GPU 链路组 current_speed（含其 DSP/同链 sibling）；width 始终检查。关闭用 --no-ignore-gpu-link-speed")
    parser.add_argument("--ignore-link-speed", action=argparse.BooleanOptionalAction, default=IGNORE_LINK_SPEED_DEFAULT, help="忽略所有设备 current_speed；width 仍检查")
    parser.add_argument("--switchinfo-speed-retries", type=int, default=int(_cfg("switchinfo_speed_retries", 3)), help="仅 link speed 不一致时的重试次数（含首次）")
    parser.add_argument("--switchinfo-speed-retry-delay", type=int, default=int(_cfg("switchinfo_speed_retry_delay", 30)), help="speed 重试间隔秒数")

    args = parser.parse_args()
    from comm.logger import resolve_run_log_dirs, run_stamp
    from comm.logger import setup_logger as setup_run_logger
    ts = run_stamp()
    host_tag = str(args.host or "host").replace(":", "_").replace("/", "_")
    log_dir, sub_dir = resolve_run_log_dirs(
        "reboottest", "%s_%s_%s" % (args.mode, host_tag, ts),
    )
    logger = setup_run_logger(log_name="reboottest", sub_dir=sub_dir, log_dir=log_dir)
    timings = build_timings_dict(args)
    try:
        diag_tools, diag_zip = _prepare_tool(logger, args.diag_tools)
    except Exception as e:
        logger.error("diagnostics tool resolve failed: %s", e)
        sys.exit(1)
    try:
        rc = execute_reboottest(
            logger, args.mode, args.host, args.username, args.password, args.count, args.fail_policy,
            diag_tools, args.crosslink, args.ssh_timeout, args.ssh_retry, args.retry_delay, args.post_wait,
            args.wait_os_timeout, args.cmd_timeout, args.ipmi_retry, args.pdu_retry, args.uart1, args.uart2,
            script=args.script, report_file=args.report_file, initialize_before_run=True, uart_cmd=args.uart_cmd,
            bmc_ip=args.bmc_ip, bmc_user=args.bmc_user, bmc_pass=args.bmc_pass, pdu_ip=args.pdu_ip, pdu_ports=args.pdu_ports,
            swvendor=args.switch_vendor, timings=timings, ignore_mep_driver=args.ignore_mep_driver,
            ignore_link_speed=args.ignore_link_speed, ignore_gpu_link_speed=args.ignore_gpu_link_speed,
            diag_zip=diag_zip, uart3=args.uart3, uart4=args.uart4, lane_margin=args.lane_margin,
        )
        from comm.entry_support import _emit_final_verdict
        from comm.logger import get_log_dir
        _emit_final_verdict(
            logger, "reboottest_asic", int(rc or 0) == 0,
            lines=[
                "host: %s" % args.host,
                "mode: %s" % args.mode,
                "log: %s" % (get_log_dir(logger) or ""),
            ],
            exit_code=int(rc or 0),
            host=args.host,
        )
        sys.exit(int(rc or 0))
    except Exception as e:
        logger.error(f"{e}")
        sys.exit(1)
