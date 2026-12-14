#!/usr/bin/env python3
import time
import os
import shlex

from .utils import callcmd, remotecmd_retry
from comm.ssh_ops import remotecmd
from .result_model import IterationFailure, result_failure


_POWER_ON_SUBCMDS = ("power on", "chassis power on", "chassis power up")
_POWER_OFF_SUBCMDS = ("power off", "chassis power off", "chassis power down")


def _power_target(subcmd):
    subcmd_norm = " ".join(str(subcmd or "").strip().lower().split())
    if subcmd_norm in _POWER_ON_SUBCMDS or subcmd_norm.endswith(" power on") or subcmd_norm.endswith("power up"):
        return "on"
    if subcmd_norm in _POWER_OFF_SUBCMDS or subcmd_norm.endswith(" power off") or subcmd_norm.endswith("power down"):
        return "off"
    return None


def _is_idempotent_ok_error(message, expected_target):
    msg = str(message or "").lower()
    if expected_target == "on":
        if "already on" in msg or "chassis power is already on" in msg:
            return True
    if expected_target == "off":
        if "already off" in msg or "chassis power is already off" in msg:
            return True
    return False


def _is_transient_chassis_state_error(message):
    """BMC reachable but chassis rejects power cmd in current/transition state.

    Common after AC restore: BMC answers, yet 'power on' returns
    'not supported in present state' / unavailable until BIOS/BMC settles.
    """
    msg = str(message or "").lower()
    needles = (
        "not supported in present state",
        "command not supported in present state",
        "command not supported",
        "present state",
        "unable to set chassis power state",
        "unable to change power state",
        "request data field length limit exceeded",
        "busy",
        "unavailable",
        "temporarily",
        "try again",
        "node busy",
        "command in progress",
        "power is in progress",
        "chassis power control failure",
    )
    return any(n in msg for n in needles)


def ipmi_cmd(bmc_ip, bmc_user, bmc_pass, subcmd, timeout=120):
    # Quote creds: passwords like Password@_ / ones with $ ! spaces break under shell=True.
    cmd = (
        f"ipmitool -I lanplus -H {shlex.quote(str(bmc_ip))} "
        f"-U {shlex.quote(str(bmc_user))} -P {shlex.quote(str(bmc_pass))} {subcmd}"
    )
    return callcmd(cmd, timeout=timeout)


def ensure_bmc_ready(bmc_ip, bmc_user, bmc_pass, cmd_timeout, logger=None, retries=3, delay=2):
    """Fail closed before any poweroff/AC cut if OOB IPMI cannot talk.

    Soft poweroff without working OOB leaves the DUT stranded off (host dead, no way
    to power back on from the controller). Catch auth/connect errors up front.
    """
    probe_timeout = max(5.0, min(15.0, float(cmd_timeout or 15.0)))
    last_msg = None
    for attempt in range(max(1, int(retries))):
        state, msg = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, probe_timeout)
        last_msg = msg
        if state in ("on", "off"):
            if logger:
                logger.info(f"[BMC] ready at {bmc_ip}, power={state}")
            return state
        if logger:
            logger.warning(f"[BMC] not ready attempt {attempt + 1}/{retries}: {msg}")
        if attempt + 1 < retries:
            time.sleep(delay)
    detail = {"bmc_ip": bmc_ip, "last_response": last_msg}
    raise IterationFailure(
        "ipmi_connect_failed",
        "ipmi",
        f"BMC OOB IPMI not usable at {bmc_ip} before power cycle (last={last_msg})",
        rc=1,
        detail=detail,
    )


def clear_bmc_sel(logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout):
    """Best-effort BMC SEL clear via in-band ipmitool on the DUT.

    PC / no-BMC hosts have no /dev/ipmi*; failure must not abort the run.
    Returns True on success, False when skipped/failed (logged as warning).
    """
    # Single attempt: missing BMC always fails; extra retries only waste time on PCs.
    rc = remotecmd_retry(
        logger, host, username, password,
        "ipmitool sel clear",
        ssh_timeout, cmd_timeout, 0, retry_delay,
        non_retry_statuses=(1, 127, 255),
    )
    if rc != 0:
        logger.warning(
            "[IPMI]%s sel clear skipped/failed (rc=%s); continue without BMC SEL "
            "(normal on PC / hosts without IPMI)",
            host, rc,
        )
        return False
    logger.info(f"[IPMI]{host} sel clear success.")
    return True


def classify_ipmi_error(subcmd, message):
    msg = str(message or "").strip()
    msg_lower = msg.lower()
    if "timeout" in msg_lower:
        code = "ipmi_timeout"
    elif "unable to establish" in msg_lower or "session" in msg_lower or "connect" in msg_lower:
        code = "ipmi_connect_failed"
    else:
        code = "ipmi_command_failed"
    detail = {"subcmd": subcmd, "last_error": msg}
    return code, f"ipmi command failed: {subcmd}, last error: {msg}", detail


def normalize_power_status(msg):
    normalized = " ".join(str(msg).strip().lower().split())
    if normalized == "chassis power is on":
        return "on"
    if normalized == "chassis power is off":
        return "off"
    return None


def ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, cmd_timeout):
    ok, msg = ipmi_cmd(bmc_ip, bmc_user, bmc_pass, "power status", timeout=cmd_timeout)
    if not ok:
        return None, msg
    return normalize_power_status(msg), msg


def _is_network_ipmi_error(message):
    """Retry only when the command likely never reached the BMC."""
    msg = str(message or "").lower()
    needles = (
        "timeout",
        "unable to establish",
        "session",
        "connect",
        "no route",
        "network is unreachable",
        "connection reset",
        "connection refused",
        "temporary failure",
    )
    return any(n in msg for n in needles)


def _iter_power_subcmd_candidates(subcmd):
    """One command only. ``power on`` and ``chassis power on`` are the same action."""
    subcmd_norm = " ".join(str(subcmd or "").strip().lower().split())
    if subcmd_norm:
        yield subcmd_norm
        return
    if subcmd:
        yield subcmd


def ipmi_cmd_retry(bmc_ip, bmc_user, bmc_pass, subcmd, retries, delay, timeout=120, cmd_timeout=None, accept_idempotent=True, logger=None):
    last_error = None
    last_msg = None
    target = _power_target(subcmd)
    effective_cmd_timeout = cmd_timeout if cmd_timeout is not None else timeout
    candidates = list(_iter_power_subcmd_candidates(subcmd))
    # Power commands: at most 3 retries, and only when the BMC was not reached.
    effective_retries = min(3, max(0, int(retries))) if target is not None else max(0, int(retries))
    for candidate in candidates:
        for idx in range(effective_retries + 1):
            ok, msg = ipmi_cmd(bmc_ip, bmc_user, bmc_pass, candidate, timeout=effective_cmd_timeout)
            last_msg = msg
            if ok:
                return True
            last_error = msg
            current_state, _ = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, effective_cmd_timeout)
            if accept_idempotent and target is not None and _is_idempotent_ok_error(msg, target):
                if current_state == target:
                    return True
            if target is not None and _is_transient_chassis_state_error(msg):
                if current_state == target:
                    if logger:
                        logger.info(
                            f"[IPMI] '{candidate}' rejected ({msg.strip()[:80]}) but chassis already {target}, treat as ok"
                        )
                    return True
                if logger:
                    logger.warning(
                        "[IPMI] '%s' reached BMC but chassis rejected it (%s); stop retrying and poll status",
                        candidate, str(msg).strip()[:100],
                    )
                break
            # A readable chassis state means the BMC answered. power on was either
            # accepted or is still settling. Do not send it again because status
            # is still off a few seconds later.
            if target == "on" and current_state in ("on", "off"):
                if current_state == "on":
                    return True
                if logger:
                    logger.info("[IPMI] power on attempted; chassis still off, switch to status polling")
                break
            if _is_network_ipmi_error(msg) and idx < effective_retries:
                if logger:
                    logger.warning(
                        "[IPMI] '%s' network failure try %s/%s, wait %ss: %s",
                        candidate, idx + 1, effective_retries + 1, delay, str(msg).strip()[:100],
                    )
                time.sleep(delay)
                continue
            break
    code, message, detail = classify_ipmi_error(subcmd, last_error)
    detail["last_subcmd_used"] = candidates[-1] if candidates else subcmd
    detail["candidates_attempted"] = candidates
    detail["transient_chassis_state"] = _is_transient_chassis_state_error(last_error)
    raise IterationFailure(code, "ipmi", message, rc=1, detail=detail)


def _host_alive_probe(host, username, password, ssh_timeout, cmd_timeout):
    try:
        ping_ok, _ = callcmd(f"ping -c 1 -W 1 {host} > /dev/null 2>&1 && echo ok", timeout=cmd_timeout)
    except Exception:
        ping_ok = False
    ssh_ok = False
    if ping_ok:
        try:
            ssh_ok = 0 == remotecmd("ls > /dev/null 2>&1", None, host, username, password, timeout=ssh_timeout, quiet=True)
        except Exception:
            ssh_ok = False
    return ping_ok and ssh_ok


def _host_ready_probe(host, username, password, ssh_timeout, cmd_timeout):
    """Require SSH alive AND a basic userspace readiness signal (not just ping)."""
    alive = _host_alive_probe(host, username, password, ssh_timeout, cmd_timeout)
    if not alive:
        return False
    try:
        rc = remotecmd(
            "systemctl is-system-running --quiet >/dev/null 2>&1 "
            "|| systemctl is-system-running 2>/dev/null | grep -Eq 'running|degraded' "
            "|| test -f /proc/sys/kernel/random/boot_id",
            None, host, username, password, timeout=ssh_timeout, quiet=True,
        )
    except Exception:
        return False
    return rc == 0


def check_power_status(bmc_ip, bmc_user, bmc_pass, expected_status="Chassis Power is on", timeout=120, cmd_timeout=120, poll_interval=5, host_probe=None, retry_actions=True):
    start = time.time()
    expected = normalize_power_status(expected_status)
    last_msg = None
    host_dead_streak = 0
    host_ready_streak = 0
    last_corrective_at = -1e9
    consec = int(host_probe.get("consecutive", 3)) if host_probe else 3
    action_interval = max(15.0, float(poll_interval) * 3.0)
    on_stable_min_seconds = 5.0
    expected_on_last_seen_at = None
    # Status polls should not burn full cmd_timeout when BMC is briefly unreachable.
    status_probe_timeout = max(5.0, min(15.0, float(cmd_timeout or 15.0)))
    while time.time() - start < timeout:
        ok, msg = ipmi_cmd(bmc_ip, bmc_user, bmc_pass, 'power status', timeout=status_probe_timeout)
        last_msg = msg
        current = normalize_power_status(msg) if ok else None
        elapsed = time.time() - start
        if current and current == expected:
            if expected == "on":
                if expected_on_last_seen_at is None:
                    expected_on_last_seen_at = time.time()
                on_stable_secs = time.time() - expected_on_last_seen_at
                # Chassis-only confirm when no host_probe. With host_probe (DC/AC stress),
                # IPMI "on" alone is not enough — OS must answer or we keep waiting / correcting.
                if host_probe is None:
                    if elapsed <= on_stable_min_seconds and on_stable_secs < on_stable_min_seconds:
                        pass
                    else:
                        return True
            else:
                return True
        else:
            expected_on_last_seen_at = None
        if host_probe is not None:
            if expected == "off":
                try:
                    host_ok = _host_alive_probe(
                        host_probe["host"], host_probe["username"], host_probe["password"],
                        host_probe["ssh_timeout"], host_probe["cmd_timeout"]
                    )
                except Exception:
                    host_ok = False
                if host_ok:
                    host_dead_streak = 0
                else:
                    host_dead_streak += 1
                    if host_dead_streak >= consec:
                        return True
            else:
                host_dead_streak = 0
            if expected == "on":
                try:
                    host_ready = _host_ready_probe(
                        host_probe["host"], host_probe["username"], host_probe["password"],
                        host_probe["ssh_timeout"], host_probe["cmd_timeout"]
                    )
                except Exception:
                    host_ready = False
                if host_ready:
                    host_ready_streak += 1
                    if host_ready_streak >= consec:
                        # Prefer OS-ready; also log chassis if known.
                        return True
                else:
                    host_ready_streak = 0
        now = time.time()
        if host_probe and host_probe.get("logger") and (int(elapsed) % 30) < max(poll_interval, 1):
            try:
                host_probe["logger"].info(
                    f"[power_status] waiting expected={expected} ipmi={current} "
                    f"t={elapsed:.0f}s/{timeout}s dead_streak={host_dead_streak} "
                    f"ready_streak={host_ready_streak}"
                    + (
                        " (need OS SSH ready)" if expected == "on" and current == "on" else ""
                    )
                )
            except Exception:
                pass
        corrective_due = (now - last_corrective_at) >= action_interval
        corrective_taken = False
        if retry_actions and corrective_due:
            # Waiting for power on only polls. A still-off reading at 3s or 5s
            # must not send power on again.
            # Only force power-off when chassis is known ON. IPMI=None (BMC flake / AC cut)
            # must not spam power-off — rely on host_dead_streak instead.
            if expected == 'off' and current == 'on':
                try:
                    ipmi_cmd_retry(bmc_ip, bmc_user, bmc_pass, "power off", 3, 3, timeout=cmd_timeout, cmd_timeout=cmd_timeout)
                    last_corrective_at = now
                    corrective_taken = True
                    time.sleep(poll_interval)
                    continue
                except IterationFailure as e:
                    last_corrective_at = now
        if not corrective_taken:
            time.sleep(poll_interval)
    detail = {"expected_status": expected_status, "last_response": last_msg, "timeout": timeout}
    if host_probe is not None:
        detail["host_dead_streak"] = host_dead_streak
        detail["host_ready_streak"] = host_ready_streak
    raise IterationFailure("ipmi_power_status_timeout", "ipmi_power_status", f"power status did not reach '{expected_status}' within {timeout}s, last response: {last_msg}", rc=1, detail=detail)


def ensure_power_status(
    bmc_ip, bmc_user, bmc_pass, expected_status, cmd_timeout,
    ipmi_status_timeout=None, host_probe=None, retry_actions=True,
    host_ready_timeout=None,
):
    """Wait until chassis matches expected_status.

    When host_probe is set and expected is ON, also require OS SSH ready.
    Slow-boot machines: host_ready_timeout (or wait_os_timeout) raises the
    ceiling above ipmi_status_timeout so chassis-on alone is not enough to
    burn the short window before SSH comes up.
    """
    base = int(ipmi_status_timeout or 300)
    expected = normalize_power_status(expected_status)
    if host_probe is not None and expected == "on":
        hr = int(host_ready_timeout) if host_ready_timeout is not None else 0
        timeout = max(base, hr) if hr > 0 else base
    else:
        timeout = base
    check_power_status(
        bmc_ip, bmc_user, bmc_pass, expected_status=expected_status,
        timeout=timeout, cmd_timeout=cmd_timeout, host_probe=host_probe,
        retry_actions=retry_actions,
    )


_POWER_ON_ATTEMPTS = 3
_POWER_ON_POLLS_BEFORE_RETRY = 6
_POWER_ON_POLL_INTERVAL = 10.0


def _ensure_power_on_with_retry(
    logger, bmc_ip, bmc_user, bmc_pass, cmd_timeout, ipmi_retry, retry_delay,
    ipmi_status_timeout=None, host_probe=None, precheck_skip=True, host_ready_timeout=None,
    power_on_attempts=None, polls_before_retry=None, poll_interval=None,
):
    """Bring chassis on; with host_probe also wait until OS SSH is ready.

    Send ``power on`` at most 3 times. After each send, read status several
    times over a longer interval. A single off reading at 3s or 5s does not
    send the command again. AC and DC both use this.
    """
    _ = (ipmi_retry, retry_delay)
    attempts = _POWER_ON_ATTEMPTS if power_on_attempts is None else max(1, int(power_on_attempts))
    polls = _POWER_ON_POLLS_BEFORE_RETRY if polls_before_retry is None else max(1, int(polls_before_retry))
    interval = _POWER_ON_POLL_INTERVAL if poll_interval is None else float(poll_interval)
    if precheck_skip:
        on_streak = 0
        for _ in range(3):
            cur, _ = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, cmd_timeout)
            if cur == "on":
                on_streak += 1
            else:
                on_streak = 0
                break
            if on_streak < 3:
                time.sleep(1.0)
        if on_streak >= 3:
            logger.info(
                "[power on] pre-check (3 consecutive on-states) shows power already on, "
                "skip ipmi power on command"
            )
            ensure_power_status(
                bmc_ip, bmc_user, bmc_pass, "Chassis Power is on", cmd_timeout,
                ipmi_status_timeout=ipmi_status_timeout, host_probe=host_probe,
                retry_actions=False, host_ready_timeout=host_ready_timeout,
            )
            return

    for attempt in range(1, attempts + 1):
        cur, _ = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, cmd_timeout)
        if cur == "on":
            logger.info("[power on] chassis already on before attempt %s/%s" % (attempt, attempts))
            break
        ok, msg = ipmi_cmd(bmc_ip, bmc_user, bmc_pass, "power on", timeout=cmd_timeout)
        if ok:
            logger.info("[power on] sent attempt %s/%s" % (attempt, attempts))
        else:
            logger.warning(
                "[power on] attempt %s/%s failed: %s" % (attempt, attempts, str(msg).strip()[:200])
            )
        if attempt >= attempts:
            break
        seen_on = False
        for poll_i in range(1, polls + 1):
            time.sleep(interval)
            cur, _ = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, cmd_timeout)
            logger.info(
                "[power on] status after attempt %s: check %s/%s -> %s" % (attempt, poll_i, polls, cur)
            )
            if cur == "on":
                seen_on = True
                break
        if seen_on:
            break
        logger.warning(
            "[power on] still off after %s status checks; retry %s/%s" % (polls, attempt + 1, attempts)
        )
    ensure_power_status(
        bmc_ip, bmc_user, bmc_pass, "Chassis Power is on", cmd_timeout,
        ipmi_status_timeout=ipmi_status_timeout, host_probe=host_probe,
        retry_actions=False, host_ready_timeout=host_ready_timeout,
    )


def _shutdown_with_grace_then_hardoff(logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout,
                                      bmc_ip, bmc_user, bmc_pass, ipmi_retry,
                                      grace_window=480, poll_interval=3, hardoff_begin_at=None, min_wait_off=15, consecutive_dead=3):
    """Phase: soft poweroff → confirm chassis off → return.

    Confirmation priority (stress-safe, fail-closed):
      1. IPMI reports 'off' continuously for min_wait_off  (preferred with BMC)
      2. No BMC: host unreachable for consecutive_dead polls and min_wait_off elapsed
      3. After hard-off only: BMC unreachable + host dead for min_wait_off
         (never accept BMC=None before hard-off — that is a network flake)

    If soft shutdown hangs past hardoff_begin_at, issue IPMI power off and keep confirming.
    """
    if hardoff_begin_at is None:
        hardoff_begin_at = min(max(grace_window * 0.35, 60.0), max(90.0, grace_window - 120.0))
    hardoff_begin_at = float(hardoff_begin_at)
    grace_window = float(grace_window)
    min_wait_off = float(min_wait_off)
    poll_interval = float(poll_interval)
    soft_connect_timeout, soft_cmd_timeout = _soft_power_ssh_budgets(ssh_timeout, cmd_timeout)
    has_bmc = bool(bmc_ip)
    consec = max(1, int(consecutive_dead))
    soft_retry_interval = max(20.0, float(retry_delay or 5) * 4.0)
    hardoff_interval = max(8.0, float(retry_delay or 5) * 2.0)
    ipmi_probe_timeout = max(5.0, min(15.0, float(cmd_timeout or 15.0)))
    heartbeat_every = 30.0

    def _issue_soft_poweroff(reason):
        try:
            status = _issue_soft_power_cmd(
                logger, host, username, password, "poweroff",
                soft_connect_timeout, soft_cmd_timeout,
                max(0, int(ssh_retry or 0)), retry_delay,
                label="soft poweroff (%s)" % reason,
            )
            return status in (0, -1, 255)
        except Exception as e:
            logger.warning(f"[poweroff] soft poweroff failed ({reason}): {type(e).__name__}: {e}")
            return False

    _issue_soft_poweroff("initial")
    start = time.time()
    deadline = start + grace_window
    host_dead = 0
    ipmi_hardoff_count = 0
    soft_retries = 0
    hardoff_applied = False
    last_hardoff_at = -1e9
    last_soft_at = start
    last_heartbeat_at = start
    # Separate evidence timers — do not share one clock across different signals.
    ipmi_off_since = None
    bmc_dark_since = None

    while True:
        now = time.time()
        elapsed = now - start
        current, _ = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, ipmi_probe_timeout) if has_bmc else (None, "")
        try:
            host_ok = _host_alive_probe(host, username, password, ssh_timeout, cmd_timeout)
        except Exception:
            host_ok = False
        host_dead = 0 if host_ok else (host_dead + 1)

        if current == "off":
            if ipmi_off_since is None:
                ipmi_off_since = now
                logger.info(f"[poweroff] IPMI off observed at t={elapsed:.1f}s; holding >= {min_wait_off}s")
            bmc_dark_since = None
        else:
            ipmi_off_since = None
            if has_bmc and hardoff_applied and current is None and not host_ok:
                if bmc_dark_since is None:
                    bmc_dark_since = now
                    logger.info(f"[poweroff] BMC dark after hard-off at t={elapsed:.1f}s; holding >= {min_wait_off}s")
            else:
                bmc_dark_since = None

        # --- success conditions ---
        if ipmi_off_since is not None and (now - ipmi_off_since) >= min_wait_off:
            logger.info(f"[poweroff] confirmed: IPMI off stable for >= {min_wait_off}s")
            return

        if (not has_bmc) and host_dead >= consec and elapsed >= min_wait_off:
            logger.info(f"[poweroff] confirmed: no BMC, host dead polls={host_dead}, elapsed={elapsed:.1f}s")
            return

        if (
            has_bmc and hardoff_applied and bmc_dark_since is not None
            and (now - bmc_dark_since) >= min_wait_off and host_dead >= consec
        ):
            logger.info(
                f"[poweroff] confirmed: BMC dark + host dead for >= {min_wait_off}s after hard-off "
                f"(dead_polls={host_dead})"
            )
            return

        if (now - last_heartbeat_at) >= heartbeat_every:
            logger.info(
                f"[poweroff] waiting t={elapsed:.1f}s/{grace_window:.0f}s "
                f"ipmi={current} host_alive={host_ok} dead_polls={host_dead} "
                f"hardoff={hardoff_applied}/{ipmi_hardoff_count}"
            )
            last_heartbeat_at = now

        # Soft retry while SSH still answers (stuck graceful shutdown).
        if host_ok and elapsed >= 25.0 and (now - last_soft_at) >= soft_retry_interval and soft_retries < 3:
            if _issue_soft_poweroff(f"retry#{soft_retries + 1}"):
                soft_retries += 1
            last_soft_at = now

        # Hard-off when past begin time and chassis/host still look up.
        if has_bmc and elapsed >= hardoff_begin_at and (now - last_hardoff_at) >= hardoff_interval:
            needs_hardoff = host_ok or current == "on" or (current is None and not hardoff_applied)
            if needs_hardoff:
                logger.warning(
                    f"[poweroff] still not off at t={elapsed:.1f}s "
                    f"(host_alive={host_ok}, ipmi={current}); IPMI hard-off #{ipmi_hardoff_count + 1}"
                )
                try:
                    ipmi_cmd_retry(
                        bmc_ip, bmc_user, bmc_pass, "power off",
                        max(2, int(ipmi_retry or 2)), max(3, int(retry_delay or 3)),
                        timeout=cmd_timeout, cmd_timeout=cmd_timeout,
                    )
                    hardoff_applied = True
                except Exception as e:
                    logger.warning(f"[poweroff] IPMI hard-off #{ipmi_hardoff_count + 1} failed: {e}")
                last_hardoff_at = now
                ipmi_hardoff_count += 1

        if now >= deadline:
            break
        time.sleep(poll_interval)

    final_state, _ = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, ipmi_probe_timeout) if has_bmc else (None, "")
    info = {
        "elapsed_secs": round(time.time() - start, 3),
        "grace_window": grace_window,
        "hardoff_begin_at": hardoff_begin_at,
        "hardoff_applied": hardoff_applied,
        "ipmi_hardoff_count": ipmi_hardoff_count,
        "soft_retries": soft_retries,
        "host_dead_polls": host_dead,
        "final_ipmi_state": final_state,
    }
    if has_bmc:
        if final_state == "off":
            logger.info(f"[poweroff] grace exhausted but IPMI off now: {info}")
            return
        logger.warning(f"[poweroff] deadline reached ipmi={final_state}; last-ditch hard-off")
        try:
            ipmi_cmd_retry(
                bmc_ip, bmc_user, bmc_pass, "power off",
                max(3, int(ipmi_retry or 2)), max(3, int(retry_delay or 3)),
                timeout=cmd_timeout, cmd_timeout=cmd_timeout,
            )
            hardoff_applied = True
        except Exception as e:
            logger.warning(f"[poweroff] last-ditch hard-off failed: {e}")
        settle_deadline = time.time() + max(30.0, min_wait_off * 2)
        dark_streak = 0
        while time.time() < settle_deadline:
            st, _ = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, ipmi_probe_timeout)
            try:
                still_up = _host_alive_probe(host, username, password, ssh_timeout, cmd_timeout)
            except Exception:
                still_up = False
            if st == "off":
                time.sleep(min_wait_off)
                logger.info(f"[poweroff] last-ditch confirmed IPMI off: {info}")
                return
            if st is None and not still_up:
                dark_streak += 1
                if dark_streak >= consec:
                    logger.info(f"[poweroff] last-ditch confirmed BMC dark + host dead: {info}")
                    return
            else:
                dark_streak = 0
            time.sleep(poll_interval)
        info["note"] = "hardoff still not off after grace window + last-ditch"
        raise IterationFailure(
            "ipmi_poweroff_timeout", "ipmi_poweroff",
            f"poweroff did not complete within {grace_window}s, final info: {info}",
            rc=1, detail=info,
        )
    if host_dead >= consec:
        logger.info(f"[poweroff] grace exhausted, no BMC, host dead: {info}")
        return
    raise IterationFailure(
        "ipmi_poweroff_timeout", "ipmi_poweroff",
        f"poweroff did not complete within {grace_window}s, final info: {info}",
        rc=1, detail=info,
    )


def _host_probe_args(logger, host, username, password, ssh_timeout, cmd_timeout, consecutive=3):
    return {"logger": logger, "host": host, "username": username, "password": password, "ssh_timeout": ssh_timeout, "cmd_timeout": cmd_timeout, "consecutive": consecutive}


def run_dc_cycle(logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout, bmc_ip, bmc_user, bmc_pass, ipmi_retry,
                  shutdown_grace=480, shutdown_hardoff_at=None, min_wait_off=15, consecutive_dead=3, ipmi_status_timeout=300,
                  host_ready_timeout=None):
    """DC cycle phases: BMC ready → power off → power on.

    Shutdown-failure policy:
      - chassis still on / host alive  → fail immediately (no spurious power-on)
      - chassis dark / host dead       → best-effort power-on, then re-raise
        (settle timed out after hard-off must not leave DUT stranded)
    """
    logger.info("[DC] phase=bmc_ready")
    ensure_bmc_ready(bmc_ip, bmc_user, bmc_pass, cmd_timeout, logger=logger)

    logger.info("[DC] phase=power_off")
    try:
        _shutdown_with_grace_then_hardoff(
            logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout,
            bmc_ip, bmc_user, bmc_pass, ipmi_retry,
            grace_window=shutdown_grace, poll_interval=3, hardoff_begin_at=shutdown_hardoff_at,
            min_wait_off=min_wait_off, consecutive_dead=consecutive_dead,
        )
    except IterationFailure as e:
        probe_timeout = max(5.0, min(15.0, float(cmd_timeout or 15.0)))
        chassis, _ = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, probe_timeout)
        try:
            host_alive = _host_alive_probe(host, username, password, ssh_timeout, cmd_timeout)
        except Exception:
            host_alive = False
        if chassis == "on" or host_alive:
            logger.error(
                f"[DC] power_off failed; chassis still up (ipmi={chassis}, host_alive={host_alive}); "
                f"skip power-on: {e}"
            )
            raise
        logger.warning(
            f"[DC] power_off settle failed but looks dark (ipmi={chassis}, host_alive={host_alive}); "
            f"recovery power-on then fail: {e}"
        )
        time.sleep(max(3.0, float(min_wait_off) * 0.25))
        hp = _host_probe_args(logger, host, username, password, ssh_timeout, cmd_timeout, consecutive=consecutive_dead)
        try:
            _ensure_power_on_with_retry(
                logger, bmc_ip, bmc_user, bmc_pass, cmd_timeout, ipmi_retry, retry_delay,
                ipmi_status_timeout=ipmi_status_timeout, host_probe=hp, precheck_skip=False,
                host_ready_timeout=host_ready_timeout,
            )
        except Exception as on_err:
            logger.error(f"[DC] recovery power-on failed: {on_err}")
        raise

    logger.info("[DC] phase=power_on")
    time.sleep(max(3.0, float(min_wait_off) * 0.25))
    hp = _host_probe_args(logger, host, username, password, ssh_timeout, cmd_timeout, consecutive=consecutive_dead)
    _ensure_power_on_with_retry(
        logger, bmc_ip, bmc_user, bmc_pass, cmd_timeout, ipmi_retry, retry_delay,
        ipmi_status_timeout=ipmi_status_timeout, host_probe=hp, precheck_skip=False,
        host_ready_timeout=host_ready_timeout,
    )
    logger.info("[DC] phase=done")


def _wait_bmc_reachable(bmc_ip, bmc_user, bmc_pass, cmd_timeout, max_wait, poll_interval=5, logger=None):
    """After AC restore, BMC itself may take a long time to come back."""
    start = time.time()
    last_msg = None
    while time.time() - start < max_wait:
        state, msg = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, cmd_timeout)
        last_msg = msg
        if state in ("on", "off"):
            if logger:
                logger.info(f"[AC] BMC reachable after {time.time() - start:.1f}s, power={state}")
            return state
        time.sleep(poll_interval)
    if logger:
        logger.warning(f"[AC] BMC not reachable within {max_wait}s, last={last_msg}")
    return None


def _policy_text_is_always_on(text):
    low = str(text or "").lower().replace("_", "-")
    return "always-on" in low or "always on" in low


def _read_power_restore_policy(bmc_ip, bmc_user, bmc_pass, cmd_timeout):
    ok, msg = ipmi_cmd(bmc_ip, bmc_user, bmc_pass, "chassis status", timeout=cmd_timeout)
    if not ok:
        return ""
    lines = []
    for line in str(msg or "").splitlines():
        if "restore policy" in line.lower() or "power restore" in line.lower():
            lines.append(line.strip())
    return "\n".join(lines) if lines else str(msg or "").strip()


def set_chassis_restore_policy_always_on(bmc_ip, bmc_user, bmc_pass, cmd_timeout, retries, delay, logger=None):
    """Set restore policy before AC is cut, and log what the BMC actually stored.

    A successful set command is not enough: some BMCs accept it and still keep
    always-off. Read ``chassis status`` back. If it is not always-on, try the
    IPMI Set Power Restore Policy byte (0x02).
    """
    subcmd = "chassis policy always-on"
    if logger:
        logger.info("[AC] set %s before PDU cut", subcmd)
    ipmi_cmd_retry(
        bmc_ip, bmc_user, bmc_pass, subcmd,
        max(1, int(retries or 1)), max(1, int(delay or 2)),
        timeout=cmd_timeout, cmd_timeout=cmd_timeout, logger=logger,
    )
    probe_timeout = max(5.0, min(15.0, float(cmd_timeout or 15.0)))
    policy = _read_power_restore_policy(bmc_ip, bmc_user, bmc_pass, probe_timeout)
    if not _policy_text_is_always_on(policy):
        if logger:
            logger.warning(
                "[AC] chassis status is not always-on after set (%s); try raw Set Power Restore Policy 0x02",
                policy or "<no policy line>",
            )
        ipmi_cmd_retry(
            bmc_ip, bmc_user, bmc_pass, "raw 0x00 0x06 0x02",
            max(1, int(retries or 1)), max(1, int(delay or 2)),
            timeout=cmd_timeout, cmd_timeout=cmd_timeout, logger=logger,
        )
        policy = _read_power_restore_policy(bmc_ip, bmc_user, bmc_pass, probe_timeout)
    if logger:
        logger.info("[AC] power restore policy now: %s", policy or "<unreadable>")
    if not _policy_text_is_always_on(policy):
        raise IterationFailure(
            "ipmi_command_failed",
            "ipmi",
            "chassis power restore policy is not always-on after set (%s); refuse to cut PDU"
            % (policy or "<unreadable>"),
            rc=1,
            detail={"policy": policy},
        )


def _ac_wait_after_pdu_on(bmc_ip, bmc_user, bmc_pass, cmd_timeout, max_wait, min_wait, poll_interval=3, logger=None):
    """Wait until chassis stays on after PDU ON. Never send power on.

    The first ON may arrive near ``max_wait``. Stability is then allowed to
    finish; a late ON is not failed just because the hold runs past the window.
    """
    start = time.time()
    original_deadline = start + max_wait
    states_seen = []
    on_since = None
    while True:
        current, _ = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, cmd_timeout)
        now = time.time()
        if current and (not states_seen or states_seen[-1] != current):
            states_seen.append(current)
        if current == "on":
            if on_since is None:
                on_since = now
            if now - on_since >= min_wait:
                if logger:
                    logger.info(
                        "[AC] chassis on for >= %ss after PDU ON (seen=%s); no power on sent",
                        min_wait, states_seen,
                    )
                return current, states_seen
        else:
            on_since = None
            if now >= original_deadline:
                break
        if now >= original_deadline + min_wait + poll_interval:
            break
        time.sleep(poll_interval)
    raise IterationFailure(
        "ipmi_power_status_timeout",
        "ipmi_power_status",
        "AC restore did not power the chassis on within %ss "
        "(policy always-on, no manual power on); states=%s" % (max_wait, states_seen),
        rc=1,
        detail={"states_seen": states_seen, "max_wait": max_wait, "power_on_sent": False},
    )


def _wait_pdu_off_settled(bmc_ip, bmc_user, bmc_pass, host, username, password, ssh_timeout, cmd_timeout, min_wait, max_wait, poll_interval=3, consecutive_dead=3, logger=None):
    """Confirm AC rail is down after PDU OFF (stress-safe).

    Host is usually already dead from the preceding soft/hard poweroff, so host-dead
    alone must NOT prove PDU cut power. Evidence of AC cut:
      1) BMC unreachable (IPMI=None) for a sustained hold — strong signal
      2) IPMI stays 'off' for full min_wait — standby-BMC platforms that keep BMC up
    Stale IPMI 'on' while host is dead must not reset the timer forever, but also must
    not count as settled until BMC goes dark or reports off.
    """
    start = time.time()
    first_evidence_at = None
    evidence_kind = None
    bmc_dark_streak = 0
    ipmi_off_streak = 0
    last_ipmi = None
    consec = max(1, int(consecutive_dead))
    ipmi_probe_timeout = max(3.0, min(8.0, float(cmd_timeout or 8.0)))
    # Strong AC-cut (BMC dark): allow slightly shorter hold; standby-BMC needs full min_wait.
    dark_hold = max(5.0, min(float(min_wait), 15.0))
    off_hold = max(float(min_wait), dark_hold)

    while time.time() - start < max_wait:
        current, _ = ipmi_try_power_state(bmc_ip, bmc_user, bmc_pass, ipmi_probe_timeout)
        last_ipmi = current
        now = time.time()

        if current is None:
            bmc_dark_streak += 1
            ipmi_off_streak = 0
        elif current == "off":
            ipmi_off_streak += 1
            bmc_dark_streak = 0
        else:
            # Stale/unexpected "on" after PDU OFF — keep waiting for dark/off; do not settle.
            bmc_dark_streak = 0
            ipmi_off_streak = 0
            first_evidence_at = None
            evidence_kind = None
            time.sleep(poll_interval)
            continue

        if bmc_dark_streak >= consec:
            kind = "bmc_dark"
            hold_need = dark_hold
        elif ipmi_off_streak >= consec:
            kind = "ipmi_off"
            hold_need = off_hold
        else:
            first_evidence_at = None
            evidence_kind = None
            time.sleep(poll_interval)
            continue

        if evidence_kind != kind:
            evidence_kind = kind
            first_evidence_at = now
            if logger:
                logger.info(
                    f"[AC] PDU off evidence={kind} (ipmi={current}, "
                    f"dark_streak={bmc_dark_streak}, off_streak={ipmi_off_streak}); "
                    f"holding >= {hold_need}s"
                )
        if first_evidence_at is not None and (now - first_evidence_at) >= hold_need:
            if logger:
                logger.info(
                    f"[AC] PDU OFF settled after {now - start:.1f}s "
                    f"(evidence={kind}, ipmi={current})"
                )
            return True
        time.sleep(poll_interval)

    detail = {
        "min_wait": min_wait,
        "max_wait": max_wait,
        "last_ipmi": last_ipmi,
        "bmc_dark_streak": bmc_dark_streak,
        "ipmi_off_streak": ipmi_off_streak,
        "elapsed": round(time.time() - start, 3),
    }
    raise IterationFailure(
        "pdu_off_not_settled",
        "pdu",
        f"PDU OFF did not settle within {max_wait}s (last_ipmi={last_ipmi}, "
        f"bmc_dark_streak={bmc_dark_streak}, ipmi_off_streak={ipmi_off_streak})",
        rc=1,
        detail=detail,
    )


def run_ac_cycle(logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout, bmc_ip, bmc_user, bmc_pass, ipmi_retry, pdu_ip, pdu_ports, pdu_retry,
                 shutdown_grace=480, shutdown_hardoff_at=None, min_wait_off=15, consecutive_dead=3,
                 pdu_off_wait=15, pdu_on_min_stable=15, ac_settle_timeout=600, ipmi_status_timeout=300,
                 bmc_recover_timeout=None, host_ready_timeout=None):
    """AC cycle.

    Before the cut, set and read back ``chassis policy always-on``. After PDU ON
    wait for the chassis to come up by itself. If it stays off for the whole
    window, BMC is already up, so power on the same way as DC (at most 3 times,
    with several status checks between). Do not power on while the BMC is still
    coming back: some BMCs mishandle that and leave the host abnormal.

    Stress policy: always restore PDU ON after OFF (never strand DUT), but do not
    soft-pass a failed PDU-off settle unless BMC is unreachable (real AC-cut signal).
    Host-dead alone is insufficient — soft poweroff already made the host dead.
    """
    logger.info("[AC] phase=bmc_ready")
    ensure_bmc_ready(bmc_ip, bmc_user, bmc_pass, cmd_timeout, logger=logger)
    set_chassis_restore_policy_always_on(
        bmc_ip, bmc_user, bmc_pass, cmd_timeout, ipmi_retry, retry_delay, logger=logger,
    )
    logger.info("[AC] phase=power_off_before_pdu")
    _shutdown_with_grace_then_hardoff(
        logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout,
        bmc_ip, bmc_user, bmc_pass, ipmi_retry,
        grace_window=shutdown_grace, poll_interval=3, hardoff_begin_at=shutdown_hardoff_at,
        min_wait_off=min_wait_off, consecutive_dead=consecutive_dead,
    )
    logger.info("[AC] phase=pdu_off")
    pdu_switch_retry(pdu_ip, pdu_ports, "OFF", pdu_retry, retry_delay, cmd_timeout)

    off_min = max(5, int(pdu_off_wait) // 2) if int(pdu_off_wait) >= 10 else int(pdu_off_wait)
    off_max = max(
        int(pdu_off_wait) * 3,
        int(pdu_off_wait) + 30,
        int(off_min) + int(consecutive_dead) * 8 + 30,
        60,
    )
    settle_err = None
    try:
        try:
            _wait_pdu_off_settled(
                bmc_ip, bmc_user, bmc_pass, host, username, password, ssh_timeout, cmd_timeout,
                min_wait=off_min, max_wait=off_max, poll_interval=3, consecutive_dead=consecutive_dead,
                logger=logger,
            )
        except IterationFailure as e:
            settle_err = e
            # Fail-closed for stress unless BMC is dark (only strong AC-cut leftover signal).
            bmc_state, _ = ipmi_try_power_state(
                bmc_ip, bmc_user, bmc_pass, max(3.0, min(8.0, float(cmd_timeout or 8.0))),
            )
            if bmc_state is None:
                logger.warning(
                    f"[AC] PDU OFF settle timed out but BMC unreachable (AC cut likely); "
                    f"will restore PDU ON then continue. detail={getattr(e, 'detail', None)}"
                )
                settle_err = None
            else:
                logger.error(
                    f"[AC] PDU OFF settle failed with BMC still reachable (ipmi={bmc_state}); "
                    f"will restore PDU ON then fail iteration. detail={getattr(e, 'detail', None)}"
                )
    finally:
        # Critical: always restore AC after we cut it.
        logger.info("[AC] phase=pdu_on")
        pdu_switch_retry(pdu_ip, pdu_ports, "ON", pdu_retry, retry_delay, cmd_timeout)

    if settle_err is not None:
        raise settle_err

    logger.info("[AC] phase=bmc_recover")
    # BMC may boot slowly after AC. Chassis power-on is the restore policy, not a command.
    bmc_wait = int(bmc_recover_timeout) if bmc_recover_timeout is not None else max(120, int(ac_settle_timeout))
    bmc_probe_timeout = max(5.0, min(15.0, float(cmd_timeout or 15.0)))
    _wait_bmc_reachable(
        bmc_ip, bmc_user, bmc_pass, bmc_probe_timeout, max_wait=bmc_wait, poll_interval=5, logger=logger,
    )

    settle_max = max(int(ac_settle_timeout), 60)
    settle_min = max(5, int(pdu_on_min_stable))
    logger.info("[AC] phase=wait_auto_on")
    hp = _host_probe_args(logger, host, username, password, ssh_timeout, cmd_timeout, consecutive=consecutive_dead)
    try:
        settled_state, states = _ac_wait_after_pdu_on(
            bmc_ip, bmc_user, bmc_pass, bmc_probe_timeout,
            max_wait=settle_max, min_wait=settle_min, poll_interval=3, logger=logger,
        )
    except IterationFailure as e:
        # Graceful shutdown turns the chassis off before AC is removed. Some BMCs
        # then ignore always-on and stay off. BMC has already been up for this
        # whole window, so power on the same way as DC.
        logger.warning("[AC] always-on did not raise the chassis (%s); power on same as DC", e)
        _ensure_power_on_with_retry(
            logger, bmc_ip, bmc_user, bmc_pass, cmd_timeout, ipmi_retry, retry_delay,
            ipmi_status_timeout=ipmi_status_timeout, host_probe=hp, precheck_skip=False,
            host_ready_timeout=host_ready_timeout,
        )
        return
    logger.info("[AC] after PDU ON settled state: %s (states seen: %s)", settled_state, states)
    ensure_power_status(
        bmc_ip, bmc_user, bmc_pass, "Chassis Power is on", cmd_timeout,
        ipmi_status_timeout=ipmi_status_timeout, host_probe=hp, retry_actions=False,
        host_ready_timeout=host_ready_timeout,
    )


def pdu_switch_retry(pdu_ip, ports, state, retries, delay, cmd_timeout):
    last_status = None
    ports = list(ports)
    for _ in range(retries + 1):
        results = []
        for i in ports:
            ok, _ = callcmd(f"snmpset -v 1 -c private {pdu_ip} .1.3.6.1.4.1.23273.4.$((15+{i})).1 s \"{state}\" > /dev/null 2>&1", timeout=cmd_timeout)
            results.append(ok)
        ok_all = all(results)
        if ok_all:
            return True
        last_status = ok_all
        if _ < retries:
            time.sleep(delay)
    detail = {"pdu_ip": pdu_ip, "ports": ports, "state": state, "last_status": last_status}
    raise IterationFailure("pdu_switch_failed", "pdu", f"pdu switch failed, state={state}, last status: {last_status}", rc=1, detail=detail)


def _probe_host_down(logger, host, username, password, ssh_timeout, cmd_timeout, max_wait, poll_interval=3, min_wait=0):
    start = time.time()
    deadline = start + max_wait
    while True:
        ping_ok, _ = callcmd(f"ping -c 1 -W 1 {host} > /dev/null 2>&1 && echo ok", timeout=cmd_timeout)
        if not ping_ok:
            try:
                rc = remotecmd("ls > /dev/null 2>&1", logger, host, username, password, timeout=ssh_timeout)
            except Exception:
                rc = 1
            if rc != 0:
                break
        if time.time() >= deadline:
            return
        time.sleep(poll_interval)
    used = time.time() - start
    remain = max(0.0, float(min_wait) - used)
    if remain > 0:
        time.sleep(remain)


# Same soft commands as release: plain ``reboot`` / ``poweroff`` over SSH.
# (Do not wrap with nohup/systemctl --no-block — that changed observed DUT behavior.)
# Use get_pty=False and a longer cmd budget so Paramiko does not SIGHUP / kill
# the in-flight reboot/poweroff when the short probe timeout fires.
_SOFT_POWER_CMDS = {
    "reboot": "reboot",
    "poweroff": "poweroff",
}


def _soft_power_ssh_budgets(ssh_timeout, cmd_timeout):
    """SSH budgets for issuing soft reboot/poweroff (not for alive probes)."""
    connect_timeout = max(8.0, min(30.0, float(ssh_timeout or 30.0)))
    soft_cmd_timeout = max(
        60.0,
        min(120.0, float(cmd_timeout or 120.0) if cmd_timeout else 90.0),
    )
    return connect_timeout, soft_cmd_timeout


def _issue_soft_power_cmd(
    logger, host, username, password, action,
    connect_timeout, cmd_timeout, retries, retry_delay, label=None,
):
    """Issue soft reboot/poweroff over SSH; log remotecmd rc explicitly."""
    cmd = _SOFT_POWER_CMDS.get(action)
    if not cmd:
        raise ValueError("unsupported soft power action: %r" % action)
    tag = label or ("soft %s" % action)
    status = remotecmd_retry(
        logger, host, username, password, cmd,
        connect_timeout, cmd_timeout,
        max(0, int(retries or 0)), retry_delay, ok_status=(0, -1, 255),
        get_pty=False,
    )
    if logger is not None:
        if status in (0, -1, 255):
            logger.info("[power] %s issued, remotecmd rc=%s", tag, status)
        else:
            logger.warning(
                "[power] %s NOT accepted, remotecmd rc=%s "
                "(expect 0/-1/255; 124=SSH cmd_timeout aborted remote action)",
                tag, status,
            )
    return status


def _issue_warm_soft_reboot(logger, host, username, password, connect_timeout, cmd_timeout,
                            retries, retry_delay, label="soft reboot"):
    return _issue_soft_power_cmd(
        logger, host, username, password, "reboot",
        connect_timeout, cmd_timeout, retries, retry_delay, label=label,
    )


def _reboot_with_grace_then_force(logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout,
                                  bmc_ip, bmc_user, bmc_pass, ipmi_retry,
                                  grace_window=180, reboot_interval=30, min_wait_down=15, consecutive_dead=3,
                                  ipmi_status_timeout=300, host_ready_timeout=None):
    """Warm reboot: OS soft ``reboot`` only (never IPMI power cycle — that is DC).

    Retry soft reboot while host stays up; succeed only after a sustained SSH-down
    window. If still alive at grace deadline → fail the iteration (do not escalate
    to BMC; power cycle would make this a cold/DC reboot).
    """
    # bmc_* / ipmi_* kept in signature for call-site compatibility; unused on purpose.
    _ = (bmc_ip, bmc_user, bmc_pass, ipmi_retry, ipmi_status_timeout, host_ready_timeout)
    soft_connect_timeout, soft_cmd_timeout = _soft_power_ssh_budgets(ssh_timeout, cmd_timeout)
    try:
        _issue_warm_soft_reboot(
            logger, host, username, password,
            soft_connect_timeout, soft_cmd_timeout,
            max(0, int(ssh_retry or 0)), retry_delay, label="first soft reboot",
        )
    except Exception as e:
        logger.warning(f"[warm reboot] first reboot command attempt failed: {type(e).__name__}: {e}")
    start = time.time()
    deadline = start + float(grace_window)
    reboot_interval = max(1.0, float(reboot_interval))
    consecutive = max(1, int(consecutive_dead))
    min_wait_down = float(min_wait_down)
    host_dead = 0
    peak_dead = 0
    off_stable_at = None
    longest_down = 0.0
    ever_down = False
    last_reboot_cmd_at = start - reboot_interval
    reboot_retries = 0
    poll_interval = 3.0
    # Fast reboot: brief SSH+ping down then host back must not reset and re-issue reboot.
    # Caller (do_iteration) still proves via boot_id change after waitforos.
    min_peak_for_cycle = max(2, min(consecutive, 3))
    while True:
        now = time.time()
        elapsed = now - start
        try:
            host_ok = _host_alive_probe(host, username, password, ssh_timeout, cmd_timeout)
        except Exception:
            host_ok = False
        if host_ok:
            if off_stable_at is not None:
                longest_down = max(longest_down, now - off_stable_at)
            off_stable_at = None
            host_dead = 0
            if ever_down and (
                peak_dead >= min_peak_for_cycle
                or longest_down >= max(5.0, min_wait_down * 0.5)
            ):
                logger.info(
                    "[warm reboot] host back after down "
                    "(peak_dead=%s longest_down=%.1fs) after %.1fs; "
                    "treat reboot cycle as observed (boot_id checked later)",
                    peak_dead, longest_down, elapsed,
                )
                return
        else:
            host_dead += 1
            peak_dead = max(peak_dead, host_dead)
            ever_down = True
            if off_stable_at is None:
                off_stable_at = now
        # Require sustained down window; consecutive_dead alone is not enough (SSH blips).
        down_long_enough = off_stable_at is not None and (now - off_stable_at) >= min_wait_down
        down_polls_ok = host_dead >= max(consecutive, 5)
        if down_long_enough and down_polls_ok:
            logger.info(
                f"[warm reboot] host down stable for {now - off_stable_at:.1f}s "
                f"(dead_polls={host_dead}) after {elapsed:.1f}s, proceed"
            )
            return
        # Only re-issue soft reboot if we never observed a real drop (avoid double reboot).
        if (
            not ever_down
            and (now - last_reboot_cmd_at) >= reboot_interval
            and elapsed >= max(15.0, reboot_interval * 1.5)
            and host_ok
        ):
            logger.warning(f"[warm reboot] OS still alive at {elapsed:.1f}s, retry soft reboot #{reboot_retries + 1}")
            try:
                _issue_warm_soft_reboot(
                    logger, host, username, password,
                    soft_connect_timeout, soft_cmd_timeout,
                    1, retry_delay, label="retry soft reboot #%s" % (reboot_retries + 1),
                )
                reboot_retries += 1
            except Exception as e:
                logger.warning(f"[warm reboot] retry reboot command failed: {type(e).__name__}: {e}")
            last_reboot_cmd_at = now
        if now >= deadline:
            info = {
                "elapsed_secs": float(elapsed),
                "grace_window": float(grace_window),
                "reboot_retries": int(reboot_retries),
                "peak_dead_polls": int(peak_dead),
                "longest_down_secs": float(longest_down),
                "ever_down": bool(ever_down),
                "force_action": "none_warm_no_bmc_escalate",
            }
            msg = (
                f"warm reboot failed: host still alive after {elapsed:.1f}s "
                f"(grace_window={grace_window}, soft_retries={reboot_retries}); "
                f"not escalating to IPMI power cycle (that would be DC)"
            )
            logger.error("[warm reboot] %s", msg)
            raise IterationFailure(
                "warm_reboot_deadline_still_alive", "warm_reboot", msg, rc=1, detail=info,
            )
        time.sleep(poll_interval)


def _t(timings, key, default):
    if isinstance(timings, dict) and key in timings and timings[key] is not None:
        return timings[key]
    return default


def perform_power_action(tag, logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout,
                         bmc_ip=None, bmc_user=None, bmc_pass=None, pdu_ip=None, pdu_ports=None, ipmi_retry=None, pdu_retry=None,
                         timings=None):
    # Slow-boot: OS SSH wait uses max(ipmi_status_timeout, wait_os_timeout).
    ipmi_to = int(_t(timings, "ipmi_status_timeout", 1200))
    host_ready_to = int(_t(timings, "wait_os_timeout", ipmi_to))
    if tag == "reboot":
        # Warm: soft OS reboot only (no BMC power cycle — that is DC).
        warm_grace = max(180, int(_t(timings, "shutdown_grace", 480)) // 2)
        _reboot_with_grace_then_force(
            logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout,
            bmc_ip, bmc_user, bmc_pass, ipmi_retry,
            grace_window=warm_grace,
            reboot_interval=30,
            min_wait_down=_t(timings, "min_wait_off", 20),
            consecutive_dead=_t(timings, "consecutive_dead", 5),
            ipmi_status_timeout=ipmi_to,
            host_ready_timeout=host_ready_to,
        )
        return

    if tag == "DC":
        run_dc_cycle(
            logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout,
            bmc_ip, bmc_user, bmc_pass, ipmi_retry,
            shutdown_grace=_t(timings, "shutdown_grace", 600),
            shutdown_hardoff_at=_t(timings, "shutdown_hardoff_at", None),
            min_wait_off=_t(timings, "min_wait_off", 20),
            consecutive_dead=_t(timings, "consecutive_dead", 5),
            ipmi_status_timeout=ipmi_to,
            host_ready_timeout=host_ready_to,
        )
        return

    if tag == "AC":
        run_ac_cycle(
            logger, host, username, password, ssh_timeout, ssh_retry, retry_delay, cmd_timeout,
            bmc_ip, bmc_user, bmc_pass, ipmi_retry, pdu_ip, pdu_ports, pdu_retry,
            shutdown_grace=_t(timings, "shutdown_grace", 600),
            shutdown_hardoff_at=_t(timings, "shutdown_hardoff_at", None),
            min_wait_off=_t(timings, "min_wait_off", 20),
            consecutive_dead=_t(timings, "consecutive_dead", 5),
            pdu_off_wait=_t(timings, "pdu_off_wait", 30),
            pdu_on_min_stable=_t(timings, "pdu_on_min_stable", 20),
            ac_settle_timeout=_t(timings, "ac_settle_timeout", 600),
            ipmi_status_timeout=ipmi_to,
            bmc_recover_timeout=_t(timings, "bmc_recover_timeout", 300),
            host_ready_timeout=host_ready_to,
        )
        return

    raise RuntimeError(f"unsupported tag: {tag}")
