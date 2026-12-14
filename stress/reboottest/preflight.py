#!/usr/bin/env python3
"""Preflight checks before flash / initialize reboot / stress iterations.

Fail closed on connectivity and credential gaps that today only surface mid-cycle
(after soft poweroff, after flash write, or on iteration 1 post-checks).
"""
from __future__ import annotations

import os
import shutil

from .utils import callcmd
from .result_model import IterationFailure


class PreflightError(Exception):
    """Hard stop before any destructive power/flash action."""

    def __init__(self, code, message, detail=None):
        super().__init__(message)
        self.code = code or "preflight_failed"
        self.message = message
        self.detail = detail if isinstance(detail, dict) else {}


def _log(logger, msg, error=False):
    if logger is None:
        return
    try:
        (logger.error if error else logger.info)(msg)
    except Exception:
        pass


def _normalize_modes(mode=None, modes=None):
    out = []
    if modes:
        for m in modes:
            if m is None:
                continue
            m = str(m).strip().lower()
            if m == "dc":
                m = "cold"
            if m and m not in out:
                out.append(m)
    if mode:
        m = str(mode).strip().lower()
        if m == "dc":
            m = "cold"
        if m and m not in out:
            out.append(m)
    return out or ["warm"]


def probe_host_ssh(logger, host, username, password, ssh_timeout=30, cmd_timeout=30):
    """SSH login + trivial command. No reboot, no fixed 60s sleep."""
    from comm.ssh_ops import remotecmd

    connect_timeout = max(5, min(30, int(ssh_timeout or 30)))
    soft_cmd = max(5, min(30, int(cmd_timeout or 30)))
    rc = remotecmd(
        "ls > /dev/null 2>&1",
        logger, host, username, password,
        timeout=connect_timeout,
        connect_timeout=connect_timeout,
        cmd_timeout=soft_cmd,
        quiet=True,
        get_pty=False,
    )
    if rc != 0:
        raise PreflightError(
            "ssh_connect_failed",
            "SSH preflight failed on %s (rc=%s); fix host/user/password before test"
            % (host, rc),
            detail={"host": host, "rc": rc},
        )
    _log(logger, "[preflight] SSH OK: %s" % host)


def probe_boot_id(logger, host, username, password, ssh_timeout=30):
    from .remote_checks import get_remote_boot_id

    try:
        boot_id = get_remote_boot_id(
            logger, host, username, password,
            timeout=ssh_timeout, retries=2, retry_delay=3,
        )
    except IterationFailure as e:
        raise PreflightError(
            "boot_id_failed",
            "boot_id unreadable on %s before test: %s" % (host, e),
            detail={"host": host},
        )
    if not boot_id:
        raise PreflightError(
            "boot_id_failed",
            "boot_id empty on %s before test" % host,
            detail={"host": host},
        )
    _log(logger, "[preflight] boot_id OK: %s" % boot_id)
    return boot_id


def probe_controller_tool(logger, name):
    path = shutil.which(name)
    if not path:
        raise PreflightError(
            "controller_tool_missing",
            "controller missing required tool %r (not in PATH)" % name,
            detail={"tool": name},
        )
    _log(logger, "[preflight] controller tool OK: %s (%s)" % (name, path))
    return path


def controller_bins_for_modes(mode_list):
    """Return (required, optional) controller binaries for the given modes.

    cold/AC need ``ipmitool``; AC also needs ``snmpset``. ``ping`` is always
    required (power wait / host reachability). Optional tools are logged only.
    """
    modes = [str(m).strip().lower() for m in (mode_list or []) if m]
    if not modes:
        modes = ["warm"]
    required = ["ping"]
    optional = []
    need_bmc = any(m in ("cold", "ac") for m in modes)
    need_pdu = any(m == "ac" for m in modes)
    if need_bmc:
        required.append("ipmitool")
    else:
        optional.append("ipmitool")
    if need_pdu:
        required.append("snmpset")
        optional.append("snmpget")
    else:
        optional.extend(["snmpset", "snmpget"])
    # de-dupe preserve order
    def _uniq(items):
        out, seen = [], set()
        for x in items:
            if x not in seen:
                seen.add(x)
                out.append(x)
        return out
    return _uniq(required), _uniq(optional)


def probe_controller_bins(logger, mode_list):
    """Up-front PATH check for mode-required controller tools (ipmitool, …)."""
    required, optional = controller_bins_for_modes(mode_list)
    _log(
        logger,
        "[preflight] controller bins required=%s optional=%s"
        % (",".join(required), ",".join(optional) or "-"),
    )
    for name in required:
        probe_controller_tool(logger, name)
    for name in optional:
        path = shutil.which(name)
        if path:
            _log(logger, "[preflight] controller tool OK (optional): %s (%s)" % (name, path))
        else:
            _log(logger, "[preflight] controller tool missing (optional): %s" % name)


def probe_dut_bins(
    logger, host, username, password, names, *, ssh_timeout=30, required=False,
):
    """Check ``command -v`` for each basename on the DUT.

    ``required=True`` → PreflightError on first miss; else log and continue.
    """
    import shlex
    from .utils import remote_capture_output

    names = [n for n in (names or []) if n and "/" not in str(n)]
    if not names:
        return []
    connect_timeout = max(5, min(30, int(ssh_timeout or 30)))
    missing = []
    found = []
    for name in names:
        _rc, out, _err = remote_capture_output(
            logger, host, username, password,
            "command -v %s 2>/dev/null || true" % shlex.quote(name),
            timeout=connect_timeout,
        )
        path = (out or "").strip().splitlines()
        path = path[0].strip() if path else ""
        if path.startswith("/"):
            found.append((name, path))
            _log(logger, "[preflight] DUT tool OK: %s (%s)" % (name, path))
        else:
            missing.append(name)
            msg = "[preflight] DUT tool missing: %s" % name
            if required:
                _log(logger, msg, error=True)
                raise PreflightError(
                    "dut_tool_missing",
                    "DUT %s missing required tool %r (not in PATH)" % (host, name),
                    detail={"host": host, "tool": name},
                )
            _log(logger, msg + " (optional, continue)")
    return found


def probe_bmc(logger, bmc_ip, bmc_user, bmc_pass, cmd_timeout=120, check_chassis_on=True, required=True):
    """BMC / controller ipmitool check.

    ``required=True`` (cold/AC): missing ipmitool or unreachable BMC → PreflightError.
    ``required=False`` (warm/PC optional): warn and return None; never block the run.
    """
    from .power import ensure_bmc_ready, check_power_status

    try:
        probe_controller_tool(logger, "ipmitool")
    except PreflightError:
        if required:
            raise
        _log(
            logger,
            "[preflight] ipmitool not on controller; skip BMC check "
            "(OK for warm/PC without OOB)",
        )
        return None
    try:
        state = ensure_bmc_ready(
            bmc_ip, bmc_user, bmc_pass, cmd_timeout, logger=logger, retries=3, delay=2,
        )
    except IterationFailure as e:
        if not required:
            _log(logger, "[preflight] BMC optional check failed: %s (continue)" % e)
            return None
        raise PreflightError(
            getattr(e, "code", None) or "ipmi_connect_failed",
            str(e),
            detail=getattr(e, "detail", None) or {"bmc_ip": bmc_ip},
        )
    if check_chassis_on:
        # Read-only: do not issue corrective power on during preflight.
        try:
            check_power_status(
                bmc_ip, bmc_user, bmc_pass,
                expected_status="Chassis Power is on",
                timeout=60,
                cmd_timeout=cmd_timeout,
                retry_actions=False,
            )
        except IterationFailure as e:
            if not required:
                _log(
                    logger,
                    "[preflight] BMC chassis not ON (optional): %s (continue)" % e,
                )
                return state
            raise PreflightError(
                "ipmi_power_status",
                "BMC %s chassis is not ON before test (preflight, no auto power-on): %s"
                % (bmc_ip, e),
                detail={"bmc_ip": bmc_ip, "power": state},
            )
        _log(logger, "[preflight] BMC chassis ON: %s" % bmc_ip)
    return state


def probe_pdu(logger, pdu_ip, pdu_ports, cmd_timeout=30):
    """Reachability only — never snmpset OFF/ON in preflight."""
    from .cli import parse_pdu_ports
    ports = pdu_ports if isinstance(pdu_ports, (list, tuple)) else parse_pdu_ports(pdu_ports)
    if not pdu_ip or not ports:
        raise PreflightError(
            "pdu_config_missing",
            "AC mode requires pdu_ip and pdu_ports before test",
            detail={"pdu_ip": pdu_ip, "pdu_ports": ports},
        )
    probe_controller_tool(logger, "snmpset")
    ping_ok, _ = callcmd(
        "ping -c 1 -W 2 %s > /dev/null 2>&1 && echo ok" % pdu_ip,
        timeout=max(5, min(15, int(cmd_timeout or 30))),
    )
    if not ping_ok:
        raise PreflightError(
            "pdu_unreachable",
            "PDU %s does not answer ping; fix network before AC test" % pdu_ip,
            detail={"pdu_ip": pdu_ip},
        )
    # snmpget first outlet (same OID family as snmpset in pdu_switch_retry)
    port0 = int(ports[0])
    oid = ".1.3.6.1.4.1.23273.4.%s.1" % (15 + port0)
    snmp_ok, out = callcmd(
        "snmpget -v 1 -c private %s %s 2>/dev/null" % (pdu_ip, oid),
        timeout=max(5, min(20, int(cmd_timeout or 30))),
    )
    if not snmp_ok:
        # Some environments only allow snmpset; still require snmpset binary + ping.
        # Fail closed if snmpget is present but rejects — otherwise warn.
        if shutil.which("snmpget"):
            raise PreflightError(
                "pdu_snmp_failed",
                "PDU %s snmpget failed on port %s (OID %s); fix SNMP before AC "
                "(will not discover this only after host is already powered off)"
                % (pdu_ip, port0, oid),
                detail={"pdu_ip": pdu_ip, "port": port0, "oid": oid, "out": (out or "")[:200]},
            )
        _log(
            logger,
            "[preflight] snmpget not installed; ping+snmpset present — continuing "
            "(first real SNMP write still happens in AC cycle)",
            error=False,
        )
    else:
        _log(logger, "[preflight] PDU SNMP OK: %s port %s" % (pdu_ip, port0))
    return ports


def probe_uart_devices(logger, host, username, password, uart_paths, ssh_timeout=30):
    """Explicit --uart* paths must exist as char devices on the DUT."""
    from comm.ssh_ops import remotecmd

    paths = [p for p in (uart_paths or []) if p]
    if not paths:
        return
    connect_timeout = max(5, min(30, int(ssh_timeout or 30)))
    for path in paths:
        rc = remotecmd(
            "test -c %s" % path,
            logger, host, username, password,
            timeout=connect_timeout,
            connect_timeout=connect_timeout,
            cmd_timeout=connect_timeout,
            quiet=True,
            get_pty=False,
        )
        if rc != 0:
            raise PreflightError(
                "uart_missing",
                "UART device %s missing on %s (test -c failed, rc=%s)"
                % (path, host, rc),
                detail={"host": host, "uart": path, "rc": rc},
            )
        _log(logger, "[preflight] UART OK: %s" % path)


def _remote_test_exists(logger, host, username, password, path, connect_timeout):
    import shlex
    from comm.ssh_ops import remotecmd

    return remotecmd(
        "test -e %s" % shlex.quote(path),
        logger, host, username, password,
        timeout=connect_timeout,
        connect_timeout=connect_timeout,
        cmd_timeout=connect_timeout,
        quiet=True,
        get_pty=False,
    ) == 0


def _remote_test_executable(logger, host, username, password, path, connect_timeout):
    """Confirm remote path is a usable executable (not merely present)."""
    import shlex
    from comm.ssh_ops import remotecmd

    return remotecmd(
        "test -x %s -a -f %s" % (shlex.quote(path), shlex.quote(path)),
        logger, host, username, password,
        timeout=connect_timeout,
        connect_timeout=connect_timeout,
        cmd_timeout=connect_timeout,
        quiet=True,
        get_pty=False,
    ) == 0


def _remote_search_basename(
    logger, host, username, password, basename, *, ssh_timeout=30, cmd_timeout=90,
):
    """Find DUT executable by basename; verify with ``test -x`` (layout-agnostic).

    Catalog globs are optional hints only — discovery does not depend on
    ``build/`` vs non-``build/`` path templates.
    """
    import shlex
    from comm.tool_resolve import globs_for_basename, pick_exec_candidate
    from .utils import remote_capture_output

    base = (basename or "").strip()
    if not base or "/" in base:
        return None, []

    connect_timeout = max(5, min(30, int(ssh_timeout or 30)))
    find_timeout = max(30, min(180, int(cmd_timeout or 90)))

    # 1) PATH
    _rc, out, _err = remote_capture_output(
        logger, host, username, password,
        "command -v %s 2>/dev/null || true" % shlex.quote(base),
        timeout=connect_timeout,
    )
    which_hit = [
        ln.strip() for ln in (out or "").strip().splitlines()
        if ln.strip().startswith("/")
    ]

    # 2) Basename find (primary). Covers any layout under common + / top-level dirs.
    find_cmd = (
        "base=%s; { "
        "for d in /opt /usr/local /home /root /tmp; do "
        "[ -d \"$d\" ] || continue; "
        "find \"$d\" -maxdepth 8 \\( -type f -o -type l \\) -name \"$base\" "
        "2>/dev/null; done; "
        "[ -e \"/$base\" ] && printf '%%s\\n' \"/$base\"; "
        "for d in /*; do "
        "case \"$d\" in "
        "/opt|/usr|/home|/root|/tmp|/proc|/sys|/dev|/run|/var|/boot|"
        "/bin|/sbin|/lib|/lib32|/lib64|/libx32|/media|/mnt|/snap|"
        "/lost+found|/cdrom|/etc|/srv) continue ;; "
        "esac; "
        "[ -d \"$d\" ] || continue; "
        "find \"$d\" -maxdepth 8 \\( -type f -o -type l \\) -name \"$base\" "
        "2>/dev/null; done; "
        "} | head -n 40"
    ) % shlex.quote(base)
    _rc3, out3, _ = remote_capture_output(
        logger, host, username, password, find_cmd, timeout=find_timeout,
    )
    find_hits = [
        ln.strip() for ln in (out3 or "").splitlines()
        if ln.strip().startswith("/") and not any(ch in ln for ch in "*?[")
    ]

    # 3) Catalog globs only if find/which empty (acceleration / known shortcuts).
    glob_hits = []
    if not which_hit and not find_hits:
        patterns = globs_for_basename(base)
        pats = []
        for p in (patterns or [])[:20]:
            if not p or any(ch in p for ch in " \t\n\"'`$;&|()<>"):
                continue
            pats.append(p)
        if pats:
            body = (
                "shopt -s nullglob globstar; cands=("
                + " ".join(pats)
                + "); printf '%s\\n' \"${cands[@]}\""
            )
            _rc2, out2, _ = remote_capture_output(
                logger, host, username, password, body, timeout=find_timeout,
            )
            glob_hits = [
                ln.strip() for ln in (out2 or "").splitlines()
                if ln.strip().startswith("/") and not any(ch in ln for ch in "*?[")
            ]

    ordered = []
    seen = set()
    for p in which_hit + find_hits + glob_hits:
        if p not in seen:
            seen.add(p)
            ordered.append(p)

    # Confirm each candidate is executable on the DUT (skip broken / non-exec hits).
    verified = []
    for p in ordered[:20]:
        if _remote_test_executable(
            logger, host, username, password, p, connect_timeout,
        ):
            verified.append(p)
        else:
            _log(logger, "[preflight] skip non-exec candidate: %s" % p)

    if not verified:
        return None, ordered
    return pick_exec_candidate(verified, allow_ambiguous=False, remote=True)


def resolve_and_probe_remote_script(
    logger, host, username, password, script, ssh_timeout=30, cmd_timeout=120,
):
    """Resolve ``--script`` on the DUT: keep args; repair missing first-token path.

    Returns the (possibly rewritten) command string, or ``None`` if script empty.
    """
    if not script or not str(script).strip():
        return None

    from comm.tool_resolve import join_cmd_tokens, split_cmd_prog

    raw = str(script).strip()
    tokens, idx = split_cmd_prog(raw)
    if idx < 0:
        return raw

    exe = tokens[idx]
    connect_timeout = max(5, min(30, int(ssh_timeout or 30)))

    # Absolute / explicit path that is executable → keep (args untouched).
    if exe.startswith("/"):
        if _remote_test_executable(
            logger, host, username, password, exe, connect_timeout,
        ):
            _log(logger, "[preflight] remote script OK: exe=%s (cmd=%r)" % (exe, raw))
            return raw
        _log(
            logger,
            "[preflight] remote script not executable (%s); search by basename on DUT"
            % exe,
        )
        basename = exe.rstrip("/").rsplit("/", 1)[-1]
    elif "/" in exe or exe.startswith("."):
        # Relative path: try as-is from remote cwd (usually $HOME); else basename search
        if _remote_test_executable(
            logger, host, username, password, exe, connect_timeout,
        ):
            _log(logger, "[preflight] remote script OK: exe=%s (cmd=%r)" % (exe, raw))
            return raw
        _log(
            logger,
            "[preflight] relative script %r not executable; search by basename" % exe,
        )
        basename = exe.rstrip("/").rsplit("/", 1)[-1]
    else:
        # Short name: try PATH first, then search
        basename = exe

    best, candidates = _remote_search_basename(
        logger, host, username, password, basename,
        ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
    )
    if best:
        tokens[idx] = best
        resolved = join_cmd_tokens(tokens)
        _log(
            logger,
            "[preflight] remote script resolved: %s -> %s (args kept; cmd=%r)"
            % (exe, best, resolved),
        )
        return resolved

    if candidates:
        raise PreflightError(
            "script_ambiguous",
            "remote --script %r missing; multiple %r hits on %s: %s"
            % (exe, basename, host, ", ".join(candidates[:8])),
            detail={
                "host": host, "script": raw, "exe": exe,
                "basename": basename, "candidates": candidates,
            },
        )
    raise PreflightError(
        "script_missing",
        "remote --script executable %s not found on %s (cmd=%r); "
        "basename search for %r also failed"
        % (exe, host, raw, basename),
        detail={"host": host, "script": raw, "exe": exe, "basename": basename},
    )


def probe_remote_script(logger, host, username, password, script, ssh_timeout=30):
    """Backward-compatible wrapper: resolve + existence check on DUT."""
    resolve_and_probe_remote_script(
        logger, host, username, password, script, ssh_timeout=ssh_timeout,
    )


def probe_local_fw_inputs(logger, fw_tar=None, fw_image_paths=None):
    """Stat local firmware inputs when they exist on the controller."""
    checked = []
    candidates = []
    if fw_tar:
        candidates.append(("fw_tar", fw_tar))
    for i, p in enumerate(fw_image_paths or [], 1):
        if p:
            candidates.append(("fw_image_path%s" % i, p))
    for label, path in candidates:
        path = str(path)
        if os.path.isfile(path):
            checked.append(path)
            _log(logger, "[preflight] local FW OK: %s (%s)" % (label, path))
            continue
        # Relative path that is not a local file → fail early.
        if not path.startswith("/"):
            raise PreflightError(
                "fw_missing",
                "%s not found on controller: %s" % (label, path),
                detail={label: path},
            )
        # Absolute path may live only on DUT; flash path still checks remotely.
        _log(
            logger,
            "[preflight] %s=%s not on controller; will check on DUT later" % (label, path),
        )
    return checked


def run_preflight(
    logger,
    host,
    username,
    password,
    mode=None,
    modes=None,
    bmc_ip=None,
    bmc_user=None,
    bmc_pass=None,
    pdu_ip=None,
    pdu_ports=None,
    ssh_timeout=30,
    cmd_timeout=120,
    uart1=None,
    uart2=None,
    uart3=None,
    uart4=None,
    uart_cmd=None,
    script=None,
    check_chassis_on=True,
    require_bmc_if_creds=False,
    fw_tar=None,
    fw_image_paths=None,
):
    """Run shared + mode preflight. Raises PreflightError on failure.

    Call before initialize_host reboot, before flash write, and before iterations.
    """
    from .cli import validate_mode_inputs, parse_pdu_ports

    mode_list = _normalize_modes(mode=mode, modes=modes)
    _log(logger, "[preflight] start modes=%s host=%s" % (",".join(mode_list), host))

    if not all([host, username, password]):
        raise PreflightError(
            "host_credentials_missing",
            "host/username/password required before test",
        )

    for m in mode_list:
        ports = parse_pdu_ports(pdu_ports) if not isinstance(pdu_ports, (list, tuple)) else list(pdu_ports or [])
        try:
            validate_mode_inputs(
                m, host, username, password,
                bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
                pdu_ip=pdu_ip, pdu_ports=ports,
            )
        except RuntimeError as e:
            raise PreflightError("mode_inputs_invalid", str(e), detail={"mode": m})

    # Controller OS tools first (ping / ipmitool / snmpset…) before SSH or power.
    probe_controller_bins(logger, mode_list)

    probe_host_ssh(logger, host, username, password, ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout)
    probe_boot_id(logger, host, username, password, ssh_timeout=ssh_timeout)

    # DUT tools used later (SEL clear always best-effort; missing → warn only).
    probe_dut_bins(
        logger, host, username, password,
        ["ipmitool"],
        ssh_timeout=ssh_timeout,
        required=False,
    )

    # BMC reachability: mandatory only for cold/AC. Warm/PC must run without them.
    need_bmc_hard = any(m in ("cold", "ac") for m in mode_list)
    if need_bmc_hard:
        if not all([bmc_ip, bmc_user, bmc_pass]):
            raise PreflightError(
                "bmc_credentials_missing",
                "BMC ip/user/pass required for modes %s"
                % ",".join(m for m in mode_list if m in ("cold", "ac")),
            )
        probe_bmc(
            logger, bmc_ip, bmc_user, bmc_pass,
            cmd_timeout=cmd_timeout, check_chassis_on=check_chassis_on,
            required=True,
        )
    elif require_bmc_if_creds and bmc_ip and bmc_user and bmc_pass:
        # Optional: flash may prefer BMC power-cycle when creds exist; never block PC/warm.
        probe_bmc(
            logger, bmc_ip, bmc_user, bmc_pass,
            cmd_timeout=cmd_timeout, check_chassis_on=check_chassis_on,
            required=False,
        )
    else:
        _log(logger, "[preflight] BMC session not required for modes=%s" % ",".join(mode_list))

    if any(m == "ac" for m in mode_list):
        probe_pdu(logger, pdu_ip, pdu_ports, cmd_timeout=cmd_timeout)

    uart_paths = [u for u in (uart1, uart2, uart3, uart4) if u]
    if uart_paths:
        probe_uart_devices(
            logger, host, username, password, uart_paths, ssh_timeout=ssh_timeout,
        )
    elif uart_cmd:
        _log(
            logger,
            "[preflight] --uart-cmd set without --uart*; mapping deferred to runtime",
        )

    resolved_script = resolve_and_probe_remote_script(
        logger, host, username, password, script,
        ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
    )
    if fw_tar or fw_image_paths:
        probe_local_fw_inputs(logger, fw_tar=fw_tar, fw_image_paths=fw_image_paths)

    _log(logger, "[preflight] all checks passed")
    return resolved_script
