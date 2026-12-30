#!/usr/bin/env python3
import os
import shlex
import time

from .utils import callcmd, remote_capture_output, remotecmd_retry
from .result_model import (
    IterationFailure,
    result_success, result_failure, classify_remote_rc,
    normalize_iteration_result, build_failure_info,
    ERROR_INFO_KEYS, STAGE_RESULT_KEYS,
    DEFAULT_SERIAL_COMMAND, DEFAULT_SERIAL_TIMEOUT, SERIAL_REMOTE_TIMEOUT_BUFFER,
)

_comm_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _comm_dir not in __import__('sys').path:
    __import__('sys').path.insert(0, _comm_dir)

from comm.ssh_ops import remotecmd, remotecp, reboot_host
from comm.filemanager import read_data_file as utils_read_data_file

try:
    from comm.config_loader import get_aer_defaults
    _aer_cfg = get_aer_defaults()
except Exception:
    _aer_cfg = {}

DMESG_COMPLTO_PATTERNS = tuple(
    _aer_cfg.get("dmesg_cmpltto_patterns")
    or ("CmpltTO",)
)
DMESG_AER_UNRECOVERABLE_PATTERNS = tuple(
    _aer_cfg.get("dmesg_aer_unrecoverable_patterns")
    or (
        "device recovery failed",
        "can't recover (no error_detected callback)",
        "Uncorrected (Non-Fatal",
        "Uncorrected (Fatal",
    )
)
SERIAL_CE_SUBSTRING = str(
    _aer_cfg.get("serial_ce_substring") or "Receiver Correctable Error:"
)


def get_remote_boot_id(logger, host, username, password, timeout, retries=3, retry_delay=5):
    """读取远端 boot_id；SSH 瞬时失败（如 Timeout opening channel）按 ssh_retry 重试。"""
    cmd = "cat /proc/sys/kernel/random/boot_id 2>/dev/null"
    attempts = max(1, int(retries or 0) + 1)
    delay = max(0.0, float(retry_delay or 0))
    last_rc, last_out, last_err = 1, "", ""
    for attempt in range(attempts):
        rc, out, err = remote_capture_output(logger, host, username, password, cmd, timeout=timeout)
        boot_id = (out or "").strip().splitlines()
        boot_id = boot_id[-1].strip() if boot_id else ""
        if rc == 0 and boot_id:
            if attempt > 0:
                logger.info(
                    "get boot_id ok after retry %s/%s: %s",
                    attempt, attempts - 1, boot_id,
                )
            return boot_id
        last_rc, last_out, last_err = rc, out or "", err or ""
        logger.warning(
            "get boot_id failed attempt %s/%s: rc=%s err=%s",
            attempt + 1, attempts, rc, (err or "").strip()[:160],
        )
        if attempt < attempts - 1 and delay > 0:
            time.sleep(delay)
    detail = {
        "rc": last_rc,
        "stdout": (last_out or "").strip(),
        "stderr": (last_err or "").strip(),
        "attempts": attempts,
    }
    raise IterationFailure(
        "boot_id_failed",
        "boot_id",
        f"get boot_id failed, rc={last_rc}",
        rc=last_rc if isinstance(last_rc, int) else 1,
        detail=detail,
    )


def wait_host_down(
    logger, host, username, password,
    timeout=120, ssh_timeout=15, consecutive=3, poll_interval=3,
):
    """Wait until host drop is proven (reboot started / cycle observed).

    Count a poll as down only when SSH cannot run AND ping also fails.
    rc=124 (SSH cmd_timeout) or SSH fail while ping still OK → unknown, do not
    increment the dead streak (avoids false "down" on a slow-but-alive host).

    Fast reboot: after ``reboot_host`` may sleep ~60s, the DUT can already be
    back. If we ever saw a real down poll then SSH returns, treat the reboot
    cycle as proven (do **not** reset the streak and keep waiting for sustained
    down — that race is what caused false ``reboot_not_occurred``).

    Raises IterationFailure(reboot_not_occurred) if host never drops.
    """
    start = time.time()
    dead = 0
    peak_dead = 0
    ever_down = False
    need = max(1, int(consecutive or 1))
    logger.info(
        "Waiting for %s to go down (SSH+ping fail ×%s, timeout=%ss)...",
        host, need, int(timeout),
    )
    while True:
        if time.time() - start > float(timeout):
            msg = (
                f"{host} never went down after reboot command "
                f"(still reachable for {int(timeout)}s) — reboot did not take effect"
            )
            logger.error(msg)
            raise IterationFailure(
                "reboot_not_occurred", "reboot", msg, rc=1,
                detail={
                    "host": host,
                    "drop_timeout": timeout,
                    "consecutive": need,
                    "peak_dead_polls": peak_dead,
                    "ever_down": ever_down,
                },
            )
        ret = remotecmd(
            "ls > /dev/null 2>&1", logger, host, username, password,
            timeout=ssh_timeout, connect_timeout=min(10, int(ssh_timeout or 10)),
            cmd_timeout=min(15, int(ssh_timeout or 15)), quiet=True,
        )
        if ret == 0:
            if ever_down:
                # Saw SSH+ping fail earlier; host is up again → reboot finished.
                logger.info(
                    "%s SSH back after down (peak_dead_polls=%s/%s, elapsed=%.1fs); "
                    "treat reboot drop as proven",
                    host, peak_dead, need, time.time() - start,
                )
                return
            dead = 0
            logger.info("Waiting for %s drop..., SSH still up", host)
        elif ret == 124:
            # Connected long enough to hit cmd_timeout — host likely still up.
            logger.info(
                "Waiting for %s drop..., ssh rc=124 (cmd_timeout); not counting as down",
                host,
            )
        else:
            ping_ok, _ = callcmd(
                f"ping -c 1 -W 1 {host} > /dev/null 2>&1 && echo ok",
                timeout=max(3, min(10, int(ssh_timeout or 10))),
            )
            if ping_ok:
                logger.info(
                    "Waiting for %s drop..., ssh rc=%s but ping OK; not counting as down",
                    host, ret,
                )
            else:
                dead += 1
                ever_down = True
                if dead > peak_dead:
                    peak_dead = dead
                logger.info(
                    "Waiting for %s drop..., ssh rc=%s ping=fail (dead_polls=%s/%s)",
                    host, ret, dead, need,
                )
                if dead >= need:
                    logger.info(
                        "%s is down (SSH+ping failed %s consecutive polls, elapsed=%.1fs)",
                        host, dead, time.time() - start,
                    )
                    return
        time.sleep(float(poll_interval))


def _bmc_power_cycle(logger, bmc_ip, bmc_user, bmc_pass, cmd_timeout):
    from .power import ipmi_cmd_retry
    logger.warning("[reboot] force IPMI power cycle via BMC %s", bmc_ip)
    ipmi_cmd_retry(
        bmc_ip, bmc_user, bmc_pass, "power cycle",
        retries=3, delay=5, timeout=cmd_timeout, cmd_timeout=cmd_timeout, logger=logger,
    )


def invalidate_uart_map_after_reboot(logger, host, username, password):
    """Host reboot 后只清 uart_map：tty 可能变号，必须强制 remap。

    port_bdf / switch_inventory 是板级身份，不随主机 reboot 清掉。
    """
    log_dir = get_log_dir_path(logger) if logger else ""
    try:
        from comm.uart_map_snapshot import invalidate_uart_map_snapshots
        extra = []
        if log_dir:
            extra.append(os.path.join(log_dir, "uart_map.json"))
        invalidate_uart_map_snapshots(logger, *extra)
    except Exception as e:
        if logger:
            logger.warning("[uart-map] local invalidate after reboot skipped: %s", e)
    try:
        remotecmd(
            "rm -f /home/uart_map.json",
            logger, host, username, password,
        )
    except Exception as e:
        if logger:
            logger.warning("[uart-map] remote invalidate after reboot skipped: %s", e)


def reboot_and_wait_os(
    logger, host, username, password,
    timeout, ssh_timeout, cmd_timeout, post_wait=10,
    bmc_ip=None, bmc_user=None, bmc_pass=None,
    after_flash=False,
    drop_timeout=120,
):
    """Warm reboot then wait OS.

    - Default (reboot 压测 / initialize_host): soft ``reboot`` + waitforos（原逻辑）.
    - after_flash=True: 烧录后 SW 重启可能导致设备树紊乱、软关机挂死；
      有 BMC 时优先 IPMI power cycle；无 BMC 时再软 reboot 并举证 SSH 掉线 + boot_id。

    On success: invalidate uart_map only (force tty remap once this boot).
    """
    if not after_flash:
        ret = reboot_host(logger, host, username, password)
        if ret != 0:
            raise IterationFailure(
                "reboot_failed", "reboot",
                f"{host} reboot failed, rc={ret}",
                rc=ret if isinstance(ret, int) else 1,
                detail={"host": host, "rc": ret},
            )
        waitforos(
            logger, host, username, password,
            timeout=timeout, ssh_timeout=ssh_timeout,
            cmd_timeout=cmd_timeout, post_wait=post_wait,
        )
        invalidate_uart_map_after_reboot(logger, host, username, password)
        return 0

    # ---- post-flash recovery ----
    # Must prove reboot: sustained host-down + boot_id change when pre-id known.
    boot_id_pre = None
    try:
        boot_id_pre = get_remote_boot_id(
            logger, host, username, password, timeout=ssh_timeout, retries=2, retry_delay=3,
        )
        logger.info("[reboot/flash] boot_id before: %s", boot_id_pre)
    except IterationFailure as e:
        logger.warning("[reboot/flash] boot_id before unavailable: %s", e)

    used_bmc = False
    drop_ok = False
    if bmc_ip and bmc_user and bmc_pass:
        logger.info(
            "[reboot/flash] prefer BMC power cycle (soft reboot may hang after SW re-enum)"
        )
        _bmc_power_cycle(logger, bmc_ip, bmc_user, bmc_pass, cmd_timeout)
        used_bmc = True
        try:
            wait_host_down(
                logger, host, username, password,
                timeout=min(90, int(drop_timeout)), ssh_timeout=min(15, int(ssh_timeout or 15)),
                consecutive=2, poll_interval=3,
            )
            drop_ok = True
        except IterationFailure as e:
            logger.warning(
                "[reboot/flash] post-BMC drop wait failed (%s); "
                "will still require boot_id proof after waitforos",
                e,
            )
    else:
        logger.warning("[reboot/flash] no BMC; try soft reboot + prove SSH drop")
        ret = reboot_host(logger, host, username, password)
        if ret != 0:
            raise IterationFailure(
                "reboot_failed", "reboot",
                f"{host} reboot failed, rc={ret}",
                rc=ret if isinstance(ret, int) else 1,
                detail={"host": host, "rc": ret},
            )
        # consecutive=2: soft reboot windows are short; ever_down+SSH-back also
        # counts in wait_host_down. If drop wait still fails (whole cycle inside
        # reboot_host's sleep), fall through and require boot_id change.
        try:
            wait_host_down(
                logger, host, username, password,
                timeout=drop_timeout, ssh_timeout=min(15, int(ssh_timeout or 15)),
                consecutive=2, poll_interval=3,
            )
            drop_ok = True
        except IterationFailure as e:
            logger.warning(
                "[reboot/flash] soft-reboot drop wait failed (%s); "
                "will require boot_id proof after waitforos",
                e,
            )

    waitforos(
        logger, host, username, password,
        timeout=timeout, ssh_timeout=ssh_timeout,
        cmd_timeout=cmd_timeout, post_wait=post_wait,
    )

    try:
        boot_id_post = get_remote_boot_id(
            logger, host, username, password, timeout=ssh_timeout, retries=3, retry_delay=5,
        )
    except IterationFailure as e:
        raise IterationFailure(
            "reboot_not_occurred", "reboot",
            f"{host} boot_id after post-flash reboot unavailable; cannot prove reboot",
            rc=1,
            detail={"host": host, "boot_id_pre": boot_id_pre, "drop_ok": drop_ok, "cause": str(e)},
        )
    logger.info("[reboot/flash] boot_id after: %s", boot_id_post)

    if not boot_id_pre:
        if not drop_ok:
            raise IterationFailure(
                "reboot_not_occurred", "reboot",
                f"{host} post-flash reboot unproven (no boot_id_pre and host never dropped)",
                rc=1,
                detail={"host": host, "boot_id_post": boot_id_post, "used_bmc": used_bmc},
            )
        logger.warning(
            "[reboot/flash] no boot_id_pre; accepting drop evidence + host back up "
            "(boot_id_post=%s)",
            boot_id_post,
        )
        invalidate_uart_map_after_reboot(logger, host, username, password)
        return 0

    if boot_id_post == boot_id_pre:
        msg = f"{host} boot_id unchanged after post-flash reboot ({boot_id_pre})"
        logger.error(msg)
        if not used_bmc and bmc_ip and bmc_user and bmc_pass:
            _bmc_power_cycle(logger, bmc_ip, bmc_user, bmc_pass, cmd_timeout)
            try:
                wait_host_down(
                    logger, host, username, password,
                    timeout=min(90, int(drop_timeout)), ssh_timeout=min(15, int(ssh_timeout or 15)),
                    consecutive=2, poll_interval=3,
                )
            except IterationFailure as e:
                logger.warning("[reboot/flash] BMC force drop wait failed: %s", e)
            waitforos(
                logger, host, username, password,
                timeout=timeout, ssh_timeout=ssh_timeout,
                cmd_timeout=cmd_timeout, post_wait=post_wait,
            )
            boot_id_post2 = get_remote_boot_id(
                logger, host, username, password, timeout=ssh_timeout, retries=3, retry_delay=5,
            )
            if boot_id_post2 == boot_id_pre:
                raise IterationFailure(
                    "reboot_not_occurred", "reboot", msg, rc=1,
                    detail={"host": host, "boot_id": boot_id_pre, "bmc_forced": True},
                )
            invalidate_uart_map_after_reboot(logger, host, username, password)
            return 0
        raise IterationFailure(
            "reboot_not_occurred", "reboot", msg, rc=1,
            detail={"host": host, "boot_id": boot_id_pre, "drop_ok": drop_ok, "used_bmc": used_bmc},
        )
    invalidate_uart_map_after_reboot(logger, host, username, password)
    return 0


def waitforos(logger, host, username, password, timeout, ssh_timeout, cmd_timeout, post_wait=10):
    """Wait until ping + SSH succeed (reboot 压测原逻辑)."""
    start = time.time()
    post_wait_val = float(post_wait) if post_wait is not None else 0.0
    post_wait_short = min(5.0, post_wait_val * 0.5) if post_wait_val > 0 else 0.0
    post_wait_remain = max(0.0, post_wait_val - post_wait_short)
    while True:
        if time.time() - start > timeout:
            logger.error(f"{host} is not up in {timeout} seconds, skip testing...")
            detail = {"host": host, "timeout": timeout}
            raise IterationFailure("host_not_up", "wait_os", f"{host} is not up in {timeout} seconds", rc=1, detail=detail)
        ok, _ = callcmd(f"ping -c 1 -W 1 {host} > /dev/null 2>&1 && echo ok", timeout=cmd_timeout)
        if ok:
            ret = remotecmd("ls > /dev/null 2>&1", logger, host, username, password, timeout=ssh_timeout, quiet=True)
            if ret == 0:
                logger.info(f"{host} is alive...")
                if post_wait_short > 0:
                    time.sleep(post_wait_short)
                if post_wait_remain > 0:
                    probe_cmd = "test -f /proc/sys/kernel/random/boot_id && systemctl is-system-running >/dev/null 2>&1 || test -d /var/run >/dev/null 2>&1; true"
                    probe_start = time.time()
                    while time.time() - probe_start < post_wait_remain:
                        rc = remotecmd(probe_cmd, logger, host, username, password, timeout=ssh_timeout)
                        if rc == 0:
                            break
                        time.sleep(3)
                    else:
                        used = time.time() - probe_start
                        if used < post_wait_remain:
                            time.sleep(post_wait_remain - used)
                return
            logger.info(f"Waiting for {host} ssh ready..., ssh probe rc={ret}")
            time.sleep(3)
        else:
            logger.info(f"Waiting for {host} ping up...")
            time.sleep(3)


def parse_single_serial_command(command_text, default_timeout=DEFAULT_SERIAL_TIMEOUT):
    parts = str(command_text).strip().split()
    if not parts:
        return None
    if parts[-1].isdigit():
        timeout = int(parts[-1])
        command = " ".join(parts[:-1]).strip()
        if not command:
            return None
        return {"command": command, "timeout": timeout}
    return {"command": " ".join(parts), "timeout": default_timeout}


def parse_serial_commands(uart_cmd, default_timeout=DEFAULT_SERIAL_TIMEOUT):
    commands = []
    command_names = set()
    if uart_cmd:
        for item in [part.strip() for part in str(uart_cmd).split(',') if part.strip()]:
            parsed = parse_single_serial_command(item, default_timeout=default_timeout)
            if not parsed:
                continue
            commands.append(parsed)
            command_names.add(parsed["command"])

    if DEFAULT_SERIAL_COMMAND not in command_names:
        commands.append({"command": DEFAULT_SERIAL_COMMAND, "timeout": default_timeout})
    return commands


def is_dut_diag_bin(tool):
    """True when ``--tool`` is a DUT absolute diagnostics binary path."""
    text = str(tool or "").strip()
    return bool(
        text.startswith("/")
        and not text.lower().endswith(".zip")
        and text.rstrip("/").endswith("diagnostics")
    )


def resolve_diag_bin(diag_tool_name):
    """Resolve DUT diagnostics binary path from package name or absolute path."""
    tool = str(diag_tool_name or "").strip()
    if not tool:
        return ""
    if tool.startswith("/"):
        return tool.rstrip("/")
    if os.path.basename(tool) == "diagnostics":
        return tool if tool.startswith("/") else "/home/%s" % tool.lstrip("/")
    return "/home/%s/diagnostics" % tool


def resolve_uart_map(
    logger, host, username, password, connect_timeout, diag_tool_name,
    uart1=None, uart2=None, uart3=None, uart4=None, cmd_timeout=60,
    prefer_snapshot=False, uart_map_json=None,
):
    """Probe DUT UARTs with diagnostics -uart ... devinfo; map Switch ID -> tty.

    Returns (uart_sw0, uart_sw1, uart_sw2, uart_sw3, detail_dict).
    On failure returns original hints (up to 4 ports / Switch ID 0..3).

    prefer_snapshot / uart_map_json: reuse uart_map.json from this boot only.
    After host reboot snapshots are invalidated; serial_check keeps
    prefer_snapshot=False so the first post-boot call always remaps.

    diag_tool_name: package dir under /home, or absolute path to diagnostics binary.
    Requires /home/resolve_uart_map.py already on DUT (prepare_host_support_files).
    """
    configured = [uart1, uart2, uart3, uart4]
    # Explicit --uart* overrides always win; do not short-circuit with a snapshot.
    has_override = any(u and str(u).strip() for u in configured)
    if (prefer_snapshot or uart_map_json) and not has_override:
        try:
            from comm.uart_map_snapshot import (
                find_uart_map_for_reuse, load_uart_map, slots_from_uart_payload,
            )
            snap = str(uart_map_json or "").strip() or find_uart_map_for_reuse()
            if snap:
                payload = load_uart_map(snap)
                u0, u1, u2, u3, detail = slots_from_uart_payload(payload, configured)
                if not detail.get("fallback"):
                    if logger:
                        logger.info(
                            "[uart-map] reuse snapshot %s slots=%s",
                            snap, [u0, u1, u2, u3],
                        )
                    return u0, u1, u2, u3, detail
        except Exception as e:
            if logger:
                logger.warning("[uart-map] snapshot reuse failed (%s); probe live", e)

    diag_bin = resolve_diag_bin(diag_tool_name)
    if not diag_bin:
        return uart1, uart2, uart3, uart4, {"skipped": "no_diag_tool"}
    cands = []
    for u in configured:
        if u and str(u).strip():
            cands.append(str(u).strip())
    cand_arg = ",".join(cands)
    remote_cmd = (
        "python3 /home/resolve_uart_map.py --diag %s --timeout %s%s"
        % (
            shlex.quote(diag_bin),
            max(20, int(cmd_timeout or 60)),
            (" --candidates %s" % shlex.quote(cand_arg)) if cand_arg else "",
        )
    )
    from .utils import remote_capture_output
    rc, out, err = remote_capture_output(
        logger, host, username, password, remote_cmd,
        timeout=max(90, int(cmd_timeout or 60) * 2 + 30),
    )
    detail = {"rc": rc, "stderr": (err or "").strip()[:300]}
    if rc not in (0, 3) or not (out or "").strip():
        logger.warning(
            "[uart-map] resolve failed rc=%s; keep configured uart1=%s uart2=%s uart3=%s uart4=%s err=%s",
            rc, uart1, uart2, uart3, uart4, detail.get("stderr"),
        )
        detail["fallback"] = True
        return uart1, uart2, uart3, uart4, detail
    try:
        import json
        text = (out or "").strip()
        payload = None
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and "by_switch_id" in line:
                payload = json.loads(line)
                break
        if payload is None:
            payload = json.loads(text[text.rfind("{"):])
    except Exception as e:
        logger.warning("[uart-map] parse failed: %s; keep configured uarts", e)
        detail["fallback"] = True
        detail["parse_error"] = str(e)
        return uart1, uart2, uart3, uart4, detail

    by_id = (payload or {}).get("by_switch_id") or {}
    # 透传完整 payload（含 by_sn / by_mep / inventory），供选口 SID→SN→MEP→FW
    detail["payload"] = {
        "by_switch_id": by_id,
        "by_switch_id_all": (payload or {}).get("by_switch_id_all") or {},
        "by_sn": (payload or {}).get("by_sn") or {},
        "by_mep_bdf": (payload or {}).get("by_mep_bdf") or {},
        "inventory": (payload or {}).get("inventory") or [],
        "candidates": (payload or {}).get("candidates") or [],
        "active_boards": (payload or {}).get("active_boards") or [],
        "probes": [
            {
                k: p.get(k)
                for k in ("port", "ok", "switch_id", "sn", "fw", "mep_bdf", "error")
            }
            for p in ((payload or {}).get("probes") or [])
        ],
        "uart_sw0": (payload or {}).get("uart_sw0"),
        "uart_sw1": (payload or {}).get("uart_sw1"),
        "uart_sw2": (payload or {}).get("uart_sw2"),
        "uart_sw3": (payload or {}).get("uart_sw3"),
    }
    try:
        from comm.resolve_uart_map import expand_uart_slots, active_uart_boards
        mapped = expand_uart_slots(detail["payload"], max_slots=4)
        boards = active_uart_boards(
            detail["payload"], detail["payload"].get("inventory"),
        )
        if boards:
            detail["payload"]["active_boards"] = [
                {"uart": u, "board": b} for u, b in boards
            ]
    except Exception:
        mapped = []
        for i in range(4):
            mapped.append(
                (payload or {}).get("uart_sw%d" % i) or by_id.get(str(i))
            )
        boards = []
    news = [mapped[i] or configured[i] for i in range(4)]
    if any(mapped):
        board_note = ",".join(
            "%s=%s" % (b.get("board"), b.get("uart"))
            for b in (detail["payload"].get("active_boards") or [])
        ) or "n/a"
        logger.info(
            "[uart-map] slots=%s boards=[%s] (by_sid=%s; "
            "configured uart1=%s uart2=%s uart3=%s uart4=%s)",
            mapped, board_note, by_id,
            uart1, uart2, uart3, uart4,
        )
    else:
        logger.warning("[uart-map] no Switch ID resolved; keep configured uarts")
        detail["fallback"] = True
    detail["active_boards"] = detail["payload"].get("active_boards") or []
    # Persist for lane_margin / flash / lt — same boot reuses; next reboot re-probes.
    try:
        from comm.uart_map_snapshot import publish_uart_map, save_uart_map
        log_dir = get_log_dir_path(logger) if logger else ""
        saved = save_uart_map(detail["payload"], log_dir, logger=logger)
        wf = (os.environ.get("WORKFLOW_RUN_DIR") or "").strip()
        if saved and wf:
            publish_uart_map(saved, wf, logger=logger)
    except Exception as e:
        if logger:
            logger.warning("[uart-map] snapshot save skipped: %s", e)
    return news[0], news[1], news[2], news[3], detail


def _is_aer_all_command(cmd):
    return " ".join(str(cmd or "").split()).lower() == "aer all"


def serial_check(
    logger, host, username, password, uart1, uart2, commands, connect_timeout,
    diag_tool_name=None, auto_map=True, cmd_timeout=60, require_uart=False,
    artifact_dir=None, uart3=None, uart4=None,
):
    """Run serial commands on sw-0..sw-3 UARTs (up to 4).

    auto_map: remap tty by Switch ID via diagnostics -uart devinfo (handles USB rename).
    require_uart: if True and no ports after scan, fail (used when --uart-cmd without --uart*).
    artifact_dir: if set, save 'aer all' raw output to artifact_dir/aer_all_<board>.txt
                  (for later promotion into anomaly_* folder on test failure).
    Returns (rc, saved_aer_paths).
    """
    need_scan = not (uart1 or uart2 or uart3 or uart4)
    saved_aer = []
    map_detail = {}
    if auto_map and diag_tool_name:
        # No ports configured → scan all ttyUSB*/ttyACM*; else remap given candidates.
        try:
            if need_scan:
                logger.info("[uart-map] no UART configured; scanning /dev/ttyUSB* /dev/ttyACM*")
            uart1, uart2, uart3, uart4, map_detail = resolve_uart_map(
                logger, host, username, password, connect_timeout, diag_tool_name,
                uart1=uart1, uart2=uart2, uart3=uart3, uart4=uart4, cmd_timeout=cmd_timeout,
            )
        except Exception as e:
            logger.error("[uart-map] resolve exception: %s", e)
            return 1, saved_aer

    # 板名：SwitchID 唯一 → sw-{sid}；同 sid 多片 → MEP BDF 兜底（sw-0-b0a）；勿把 slot 序当成 SwitchID
    active_uarts = []
    for item in (map_detail or {}).get("active_boards") or []:
        u = (item or {}).get("uart")
        b = (item or {}).get("board")
        if u and b:
            active_uarts.append((u, str(b)))
    if not active_uarts:
        try:
            from comm.resolve_uart_map import active_uart_boards
            payload = (map_detail or {}).get("payload") or {}
            active_uarts = active_uart_boards(payload, payload.get("inventory"))
        except Exception:
            active_uarts = []
    if not active_uarts and auto_map and diag_tool_name:
        logger.error(
            "[uart-map] Switch ID 未识别，不按 uart1..uart4 的命令行顺序猜 sw-0.."
        )
        return 1, saved_aer
    if not active_uarts:
        active_uarts = [
            (uart1, "sw-0"), (uart2, "sw-1"), (uart3, "sw-2"), (uart4, "sw-3"),
        ]
        active_uarts = [(uart, board) for uart, board in active_uarts if uart]
    if not active_uarts:
        if require_uart or need_scan:
            logger.error(
                "[uart-map] no usable UART after scan; "
                "need Switch ID via diagnostics -uart ... devinfo"
            )
            return 1, saved_aer
        return 0, saved_aer

    if isinstance(commands, str):
        commands = [{"command": commands, "timeout": DEFAULT_SERIAL_TIMEOUT}]

    if artifact_dir:
        try:
            os.makedirs(artifact_dir, exist_ok=True)
        except Exception as e:
            logger.warning("[serial] mkdir artifact_dir failed: %s", e)
            artifact_dir = None

    last_ret = 0
    for command_item in commands:
        cmd = command_item["command"]
        timeout = command_item["timeout"]
        logger.info(f"serial command start: {cmd}, timeout={timeout}s")
        save_aer = bool(artifact_dir) and _is_aer_all_command(cmd)
        for index, (uart, board) in enumerate(active_uarts):
            remote_save = ""
            save_flag = ""
            if save_aer:
                remote_save = "/tmp/reboottest_aer_%s.txt" % board.replace("/", "_")
                save_flag = " --save %s" % shlex.quote(remote_save)
            remote_cmd = (
                "python3 /home/serial_check.py --timeout {timeout}{save} {uart} {board} {cmd}"
            ).format(
                timeout=timeout,
                save=save_flag,
                uart=shlex.quote(uart),
                board=shlex.quote(board),
                cmd=shlex.quote(cmd),
            )
            remote_timeout = timeout + SERIAL_REMOTE_TIMEOUT_BUFFER
            last_ret = remotecmd(remote_cmd, logger, host, username, password, connect_timeout=connect_timeout, cmd_timeout=remote_timeout)
            if save_aer and remote_save and artifact_dir:
                local_aer = os.path.join(artifact_dir, "aer_all_%s.txt" % board)
                try:
                    cp = remotecp(
                        local_aer, remote_save, logger, action="get",
                        ip=host, username=username, password=password,
                        timeout=connect_timeout,
                    )
                    if cp == 0 and os.path.exists(local_aer):
                        saved_aer.append(local_aer)
                        logger.info("[serial] aer all saved %s", local_aer)
                    else:
                        logger.warning(
                            "[serial] aer all pull failed board=%s cp=%s", board, cp
                        )
                    remotecmd(
                        "rm -f %s" % shlex.quote(remote_save),
                        logger, host, username, password, quiet=True,
                    )
                except Exception as e:
                    logger.warning("[serial] aer all archive failed board=%s: %s", board, e)
            if last_ret != 0:
                logger.error(f"serial command failed: uart={uart}, board={board}, cmd={cmd}, rc={last_ret}")
                return last_ret, saved_aer
            if index < len(active_uarts) - 1:
                time.sleep(1)
    return last_ret, saved_aer


def get_log_dir_path(logger):
    from comm.logger import get_log_dir as utils_get_log_dir
    return utils_get_log_dir(logger)


def fetch_remote_error_info(logger, host, username, password, timeout=30):
    log_dir = get_log_dir_path(logger)
    if not log_dir:
        return None
    remote_error_info = "/home/error_info.json"
    exists_rc = remotecmd(
        f"test -f {remote_error_info}", logger, host, username, password,
        timeout=timeout, quiet=True,
    )
    if exists_rc != 0:
        return None
    local_error_info = f"{log_dir}/error_info.json"
    cp_ret = remotecp(
        local_error_info, remote_error_info, logger,
        ip=host, username=username, password=password, action="get", timeout=timeout,
    )
    if cp_ret != 0 or not os.path.exists(local_error_info):
        return None
    try:
        error_info = utils_read_data_file(local_error_info)
    finally:
        try:
            os.remove(local_error_info)
        except Exception:
            pass
    if isinstance(error_info, dict):
        return error_info
    if isinstance(error_info, (list, tuple)):
        # Legacy list format from switchinfo: slots follow ERROR_INFO_SLOTS, NOT
        # ERROR_INFO_KEYS (zipping against ERROR_INFO_KEYS mis-maps aer_cmpltto
        # onto host_not_up and drops CmpltTO detection).
        try:
            from comm.switchinfo import error_info_list_to_dict
            return error_info_list_to_dict(error_info)
        except Exception:
            # Last-resort: only the switchinfo slot prefix of ERROR_INFO_KEYS (exclude dmesg_*).
            slot_keys = [k for k in ERROR_INFO_KEYS if not str(k).startswith("dmesg_")]
            return dict(zip(slot_keys, error_info))
    return None


def check_remote_dmesg_aer(logger, host, username, password, ssh_timeout, cmd_timeout):
    dmesg_cmd = "dmesg --ctime 2>/dev/null || dmesg 2>/dev/null"
    rc, out, err = remote_capture_output(
        logger, host, username, password, dmesg_cmd,
        timeout=cmd_timeout
    )
    detail = {"command": dmesg_cmd, "rc": rc}
    if rc != 0:
        logger.error(f"collect dmesg failed, rc={rc}, err={err}")
        detail["stderr"] = err
        return result_failure("dmesg_collect_failed", "dmesg", f"failed to collect remote dmesg, rc={rc}", rc=rc, detail=detail), None
    content = out or ""
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    detail["total_lines"] = len(lines)
    cmpltto_lines = []
    unrecoverable_lines = []
    for line in lines:
        if any(p in line for p in DMESG_COMPLTO_PATTERNS):
            cmpltto_lines.append(line)
        if any(p in line for p in DMESG_AER_UNRECOVERABLE_PATTERNS):
            unrecoverable_lines.append(line)
    detail["cmpltto_lines"] = cmpltto_lines
    detail["aer_unrecoverable_lines"] = unrecoverable_lines
    result = None
    dmesg_summary = {
        "dmesg_cmpltto": cmpltto_lines,
        "dmesg_aer_unrecoverable": unrecoverable_lines,
    }
    if cmpltto_lines:
        msg = f"PCIe AER CmpltTO detected in dmesg: {len(cmpltto_lines)} hits"
        logger.error(msg)
        result = result_failure("dmesg_cmpltto", "dmesg", msg, rc=1, detail=detail)
    elif unrecoverable_lines:
        msg = f"PCIe AER unrecoverable detected in dmesg: {len(unrecoverable_lines)} hits"
        logger.error(msg)
        result = result_failure("dmesg_aer_unrecoverable", "dmesg", msg, rc=1, detail=detail)
    return result, dmesg_summary


def build_iteration_error_summary(result, remote_error_info=None):
    summary = {key: [] for key in ERROR_INFO_KEYS}
    if isinstance(remote_error_info, dict):
        summary.update(remote_error_info)
    normalized = normalize_iteration_result(result)
    if normalized["rc"] == 0:
        return summary

    failure_info = build_failure_info(normalized)
    # error_info is already copied onto the summary. Repeating it under
    # failure_result.detail (and the stage result) makes the JSON look duplicated.
    detail = failure_info.get("detail")
    if isinstance(detail, dict) and detail and all(
        key in summary and summary.get(key) == value for key, value in detail.items()
    ):
        failure_info = dict(failure_info)
        failure_info.pop("detail", None)
    stage_result_key = STAGE_RESULT_KEYS.get(normalized.get("error_stage"))
    if stage_result_key:
        summary[stage_result_key] = failure_info
    summary["failure_result"] = failure_info
    return summary


def run_remote_check_step(logger, stage_key, display_name, command, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout, retries=None):
    effective_retries = ssh_retry if retries is None else retries
    ret = remotecmd_retry(
        logger, host, username, password, command, ssh_timeout, cmd_timeout, effective_retries, retry_delay,
        ok_status=(0, 1), non_retry_statuses=(124, 255)
    )
    if ret == 0:
        logger.info(f"{display_name}  -------------------------------------------------- [success]")
        return None
    logger.error(f"{display_name}  -------------------------------------------------- [failed]")
    return classify_remote_rc(stage_key, ret, command)
