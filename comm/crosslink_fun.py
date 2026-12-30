# -*- coding: utf-8 -*-
"""SERVER_SYS_FUN_023: Crosslink set / clear (diagnostics ``cs``).

Flow per cycle:
  cs get → cs set → cs get (ports gone) → port all (F-USP) → cs clear → cs get (ports back)
"""
from __future__ import annotations

import json
import os
import re
import shlex
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

# stress.* 仅 FUN_023 远端路径需要；lazy import，便于 gpu_perf DUT 单独挂载本模块。

_CS_PORT_RE = re.compile(r"Port(\d+)\(s(\d+)p(\d+)\)")
_CS_ROW_RE = re.compile(r"^(\d+)\)\s+(\S+)\s+(0000:[0-9a-fA-F:.]+)\s+(.*)$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_FABRIC_SET_OK_RE = re.compile(
    r"(?:Fabric\s+)?set switch-\d+ port-\d+ as (?:usp|dsp) success", re.I,
)
_CS_SET_SKIP_RE = re.compile(
    r"skip this config|switch or port is None", re.I,
)


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def parse_cs_get(text: str) -> List[Dict[str, Any]]:
    """Parse ``diagnostics -i 0 cs get`` rows into switch + available ports."""
    rows: List[Dict[str, Any]] = []
    for line in strip_ansi(text).splitlines():
        raw = line.strip()
        match = _CS_ROW_RE.match(raw)
        if not match:
            continue
        ports = []
        for port in _CS_PORT_RE.finditer(match.group(4)):
            ports.append(
                {
                    "port": int(port.group(1)),
                    "station": int(port.group(2)),
                    "sub": int(port.group(3)),
                    "label": port.group(0),
                }
            )
        rows.append(
            {
                "index": int(match.group(1)),
                "nvme": match.group(2),
                "pci": match.group(3).lower(),
                "ports": ports,
                "raw": raw,
            }
        )
    return rows


def available_port_keys(rows: Sequence[Dict[str, Any]]) -> Set[Tuple[int, int]]:
    """``(switch_index, port)`` currently listed as available by ``cs get``."""
    out: Set[Tuple[int, int]] = set()
    for row in rows or []:
        try:
            sw = int(row.get("index"))
        except (TypeError, ValueError):
            continue
        for p in row.get("ports") or []:
            try:
                out.add((sw, int(p.get("port"))))
            except (TypeError, ValueError):
                continue
    return out


_LINK_SPEED_RE = re.compile(r"(Gen\d+|-)\s*/\s*(Gen\d+)", re.I)
_LINK_WIDTH_RE = re.compile(r"(x\d+|-)\s*/\s*(x\d+)", re.I)


def parse_fabric_ports(text: str) -> List[Dict[str, Any]]:
    """F-USP / F-DSP lines from ``port all`` (speed/width/state).

    Example::
      5  20  F-USP  ...  Gen5 / Gen5  x16 / x16  ...  UP
    """
    found: List[Dict[str, Any]] = []
    for line in strip_ansi(text).splitlines():
        match = re.match(r"^\s*(\d+)\s+(\d+)\s+(\S+)\b(.*)$", line)
        if not match:
            continue
        kind = match.group(3).upper()
        if kind not in ("F-USP", "F-DSP"):
            continue
        rest = match.group(4)
        tokens = rest.split()
        if not tokens or tokens[-1].upper() not in ("UP", "DOWN"):
            continue
        speed_m = _LINK_SPEED_RE.search(rest)
        width_m = _LINK_WIDTH_RE.search(rest)
        cur_speed = (speed_m.group(1) if speed_m else "").upper()
        cap_speed = (speed_m.group(2) if speed_m else "").upper()
        cur_width = (width_m.group(1) if width_m else "").lower()
        cap_width = (width_m.group(2) if width_m else "").lower()
        if cur_speed == "-":
            cur_speed = ""
        if cur_width == "-":
            cur_width = ""
        found.append(
            {
                "stn": int(match.group(1)),
                "port": int(match.group(2)),
                "type": kind,
                "state": "UP" if tokens[-1].upper() == "UP" else "Down",
                "cur_speed": cur_speed,
                "cap_speed": cap_speed,
                "cur_width": cur_width,
                "cap_width": cap_width,
            }
        )
    return found


# --crosslink 统一三种写法：auto / crosslink.json / "0 20 0 1 4 0"
CROSSLINK_NONE = "none"
CROSSLINK_AUTO = "auto"
CROSSLINK_SIX = "six"
CROSSLINK_JSON = "json"

_CROSSLINK_HELP = (
    'fabric：auto（cs get 自动选口）、crosslink.json、'
    '或六个整数如 "0 20 0 1 4 0"。已设置则不改'
)


def crosslink_help(extra: str = "") -> str:
    """Shared ``--crosslink`` help text for CLI modules."""
    base = _CROSSLINK_HELP
    extra = str(extra or "").strip()
    return ("%s。%s" % (base, extra)) if extra else base


def crosslink_spec_text(spec) -> str:
    """Normalize YAML/CLI crosslink to the single-string form used by ``cs set``."""
    if spec is None:
        return ""
    if isinstance(spec, (list, tuple)):
        return " ".join(str(x).strip() for x in spec if str(x).strip())
    return str(spec).strip()


def classify_crosslink(spec, *, empty_means: str = CROSSLINK_NONE) -> str:
    """Classify ``--crosslink`` value into none|auto|six|json.

    ``empty_means``：空串语义。多数入口为 ``none``（不配 fabric）；
    FUN_023 用 ``auto``（空等同自动选口）。
    """
    allowed_empty = (CROSSLINK_NONE, CROSSLINK_AUTO)
    empty_kind = empty_means if empty_means in allowed_empty else CROSSLINK_NONE
    if spec is None:
        return empty_kind
    if isinstance(spec, (list, tuple)):
        if len(spec) == 0:
            return empty_kind
        parts = [str(x).strip() for x in spec]
        if len(parts) == 6 and all(re.fullmatch(r"\d+", p) for p in parts):
            return CROSSLINK_SIX
        raise ValueError("crosslink list must be 6 integers, got %r" % (spec,))
    text = crosslink_spec_text(spec)
    if not text:
        return empty_kind
    if text.lower() == "auto":
        return CROSSLINK_AUTO
    parts = text.replace(",", " ").split()
    if len(parts) == 6 and all(re.fullmatch(r"\d+", p) for p in parts):
        return CROSSLINK_SIX
    return CROSSLINK_JSON


def is_crosslink_auto(spec, *, empty_means: str = CROSSLINK_NONE) -> bool:
    """True when caller asked for cs-get auto pick.

    Default ``empty_means=none``：省略 crosslink 不等于 auto。
    FUN_023 空值等同 auto 时显式传 ``empty_means="auto"``。
    """
    return classify_crosslink(spec, empty_means=empty_means) == CROSSLINK_AUTO


def parse_crosslink_spec(
    spec, *, empty_means: str = CROSSLINK_NONE,
) -> Tuple[Optional[List[str]], Optional[str]]:
    """Return ``(six_tokens, json_path)``.

    ``auto`` / empty(when empty_means=auto) → ``(None, None)``（由调用方再 auto 解析）。
    Six ints → tokens. Else json path (local or DUT).
    """
    kind = classify_crosslink(spec, empty_means=empty_means)
    if kind in (CROSSLINK_NONE, CROSSLINK_AUTO):
        return None, None
    if isinstance(spec, (list, tuple)):
        parts = [str(x).strip() for x in spec]
        return parts, None
    text = str(spec).strip()
    parts = text.replace(",", " ").split()
    if kind == CROSSLINK_SIX:
        return parts, None
    local_path = local_crosslink_json(text)
    if local_path:
        return None, local_path
    # Leave as remote path hint (DUT-side file).
    return None, text


# DUT /tmp is wiped on reboot; /var/tmp survives and diagnostics can open it.
CROSSLINK_REMOTE_JSON = "/var/tmp/crosslink.json"
CROSSLINK_REMOTE_TMP = CROSSLINK_REMOTE_JSON


def local_crosslink_json(spec) -> str:
    """Return abspath of the specified local json. No directory search."""
    text = str(spec or "").strip()
    if not text:
        return ""
    path = os.path.abspath(text)
    if os.path.isfile(path):
        return path
    return ""


def remote_crosslink_json_exists(logger, host, username, password, path) -> bool:
    """True when the specified DUT path is a regular file."""
    from comm.ssh_ops import remotecmd

    return remotecmd(
        "test -f %s" % shlex.quote(str(path)),
        logger, host, username, password,
        timeout=30, connect_timeout=30, cmd_timeout=30,
        quiet=True, get_pty=False,
    ) == 0


def prepare_dut_crosslink_json(
    logger, host, username, password, spec,
    *,
    remote_tmp: str = CROSSLINK_REMOTE_TMP,
) -> str:
    """Resolve json for remote ``cs set``.

    Controller looks up only the specified path. If the local file exists,
    upload it to DUT ``/var/tmp/crosslink.json`` and return that path. If the
    controller does not have the file, use the specified path only when it
    exists on DUT.
    """
    text = str(spec or "").strip()
    if not text:
        raise RuntimeError("crosslink.json path is empty")
    local_path = local_crosslink_json(text)
    remote_tmp = str(remote_tmp or CROSSLINK_REMOTE_TMP).strip() or CROSSLINK_REMOTE_TMP
    if local_path:
        from comm.ssh_ops import remotecp

        rc = remotecp(
            local_path, remote_tmp, logger, action="put",
            ip=host, username=username, password=password,
        )
        if rc != 0:
            raise RuntimeError(
                "upload crosslink.json failed rc=%s: %s" % (rc, remote_tmp)
            )
        if logger:
            logger.info("[crosslink] uploaded %s -> DUT %s", local_path, remote_tmp)
        return remote_tmp
    if host and remote_crosslink_json_exists(logger, host, username, password, text):
        if logger:
            logger.info("[crosslink] use DUT json %s", text)
        return text
    raise RuntimeError(
        "crosslink.json 控制端不存在，DUT 上也没有指定路径: %s" % text
    )


def resolve_crosslink_set_target(
    spec,
    *,
    empty_means: str = CROSSLINK_NONE,
    diag_bin: str = "",
    diag_index: int = 0,
    workdir: str = "",
    logger=None,
    host=None,
    username=None,
    password=None,
    timeout: int = 120,
) -> Dict[str, Any]:
    """Unify ``--crosslink`` → fabric set payload for all modules.

    Returns dict::
      kind: none|auto|six|json
      skip: True → do not run cs/crosslink set
      six: Optional[List[str]]
      json_path: Optional[str]
      argv_tail: tokens after ``cs set`` / ``crosslink set``
    """
    kind = classify_crosslink(spec, empty_means=empty_means)
    if kind == CROSSLINK_NONE:
        return {
            "kind": kind, "skip": True,
            "six": None, "json_path": None, "argv_tail": [],
        }

    if kind == CROSSLINK_SIX:
        six, _ = parse_crosslink_spec(spec, empty_means=empty_means)
        assert six is not None
        if logger:
            logger.info("[crosslink] six -> cs set %s", " ".join(six))
        return {
            "kind": kind, "skip": False,
            "six": six, "json_path": None, "argv_tail": list(six),
        }

    if kind == CROSSLINK_JSON:
        _, json_path = parse_crosslink_spec(spec, empty_means=empty_means)
        text = str(spec).strip()
        if workdir and json_path and not os.path.isabs(text) and not os.path.isfile(json_path):
            cand = os.path.join(str(workdir), text)
            if os.path.isfile(cand):
                json_path = os.path.abspath(cand)
        if logger:
            logger.info("[crosslink] json path %s", json_path)
        return {
            "kind": kind, "skip": False,
            "six": None, "json_path": json_path, "argv_tail": [str(json_path)],
        }

    # auto
    diag = str(diag_bin or "").strip()
    six: Optional[List[str]] = None
    if host and username is not None:
        if logger:
            logger.info("[crosslink] auto: remote cs get via %s", diag or "(unset)")
        six = resolve_auto_cs_set_six_remote(
            logger, host, username, password, diag, timeout=timeout,
        )
    else:
        if logger:
            logger.info("[crosslink] auto: local cs get via %s", diag or "diagnostics")
        six = resolve_auto_cs_set_six_local(
            diag or "diagnostics", diag_index=int(diag_index or 0), timeout=timeout,
        )
    if not six:
        raise RuntimeError(
            "crosslink=auto failed: need >=2 switches with free ports in cs get"
        )
    if logger:
        logger.info("[crosslink] auto resolved -> cs set %s", " ".join(six))
    return {
        "kind": CROSSLINK_AUTO, "skip": False,
        "six": six, "json_path": None, "argv_tail": list(six),
    }


def cs_set_failure_reason(rc, output) -> str:
    """Return why ``cs set`` did not apply fabric. Empty string means success.

    diagnostics can exit 0 after skipping a json pair whose switch or port
    is missing. A later ``Fabric set ... success`` still counts as applied,
    so an empty trailing config does not fail a file that set other pairs.
    """
    try:
        code = int(rc or 0)
    except (TypeError, ValueError):
        code = 1
    text = strip_ansi(output or "")
    if code != 0:
        return "cs set rc=%s" % code
    fabric_ok = bool(_FABRIC_SET_OK_RE.search(text))
    if fabric_ok:
        return ""
    if _CS_SET_SKIP_RE.search(text):
        return "cs set skipped config; fabric was not applied"
    if "Parse json parameters end" in text and "Fabric configuration by pairs end" in text:
        return "cs set parsed json but applied no fabric pair"
    return ""


def ensure_crosslink_json_before_set(
    logger, host, username, password, source_spec, resolved_arg=None,
) -> str:
    """Upload the local json, or require the DUT file, before ``cs set``.

    Returns the argument ``cs set`` should use. Six integers and ``auto``
    results pass through unchanged.
    """
    resolved = crosslink_spec_text(resolved_arg)
    source = crosslink_spec_text(source_spec) or resolved
    kind = classify_crosslink(resolved or source, empty_means=CROSSLINK_NONE)
    if kind != CROSSLINK_JSON and classify_crosslink(source, empty_means=CROSSLINK_NONE) != CROSSLINK_JSON:
        return resolved or source
    local = local_crosslink_json(source) or local_crosslink_json(resolved)
    if local:
        remote = prepare_dut_crosslink_json(logger, host, username, password, local)
        if logger:
            logger.info("[crosslink] json ready on DUT %s; cs set next", remote)
        return remote
    remote = resolved or source
    if not remote_crosslink_json_exists(logger, host, username, password, remote):
        raise RuntimeError("crosslink json is not on DUT before cs set: %s" % remote)
    if logger:
        logger.info("[crosslink] DUT json present %s; cs set next", remote)
    return remote


def apply_crosslink_arg(
    logger, host, username, password, tool, arg, timeout=180,
) -> None:
    """``cs set`` an already resolved fabric argument.

    If ``port all`` already shows F-USP/F-DSP, leave that fabric unchanged.
    """
    text = crosslink_spec_text(arg)
    if not text:
        return
    from stress.reboottest.remote_checks import resolve_diag_bin

    diag_bin = resolve_diag_bin(tool) or "/home/diagtools/diagnostics"
    if fabric_is_set(
        logger, diag_bin, host=host, username=username, password=password,
        timeout=timeout,
    ):
        if logger:
            logger.info("[crosslink] fabric already set; skip cs set")
        return
    rc, out = _diag_capture(
        logger, host, username, password, diag_bin,
        ["-i", "0", "cs", "set"] + text.split(),
        timeout,
    )
    reason = cs_set_failure_reason(rc, out)
    if reason:
        raise RuntimeError("environment crosslink cs set failed: %s: %s" % (reason, text))
    confirm_fabric_applied(
        logger, diag_bin, host=host, username=username, password=password,
        timeout=timeout, spec=text,
    )
    if logger:
        logger.info("[crosslink] environment fabric set: %s", text)


def clear_environment_crosslink(
    logger, host, username, password, tool, timeout=180,
) -> None:
    """``cs clear`` so the next fabric, including ``auto``, sees free ports."""
    from stress.reboottest.remote_checks import resolve_diag_bin

    diag_bin = resolve_diag_bin(tool) or "/home/diagtools/diagnostics"
    rc, _out = _diag_capture(
        logger, host, username, password, diag_bin,
        ["-i", "0", "cs", "clear"],
        timeout,
    )
    if rc != 0:
        raise RuntimeError("environment crosslink cs clear failed rc=%s" % rc)
    if logger:
        logger.info("[crosslink] environment fabric cleared")


_LIST_INDEX_RE = re.compile(r"^(\d+)\)\s+")


def _local_diag_capture(diag_bin: str, args: Sequence[str], timeout: int) -> Tuple[int, str]:
    import subprocess

    diag = str(diag_bin or "").strip() or "diagnostics"
    diag_dir = os.path.dirname(os.path.abspath(diag)) if os.path.sep in diag else "."
    cmd = [diag] + [str(a) for a in args]
    try:
        proc = subprocess.run(
            cmd, cwd=diag_dir or ".", capture_output=True, text=True,
            timeout=max(30, int(timeout or 120)), check=False,
        )
    except Exception as exc:
        return 1, str(exc)
    return int(proc.returncode or 0), "%s\n%s" % (proc.stdout or "", proc.stderr or "")


def _import_switch_list_guard():
    import importlib
    import sys

    here = os.path.dirname(os.path.abspath(__file__))
    last_error = None
    for name in ("comm.switch_list_guard", "switch_list_guard"):
        try:
            return importlib.import_module(name)
        except ImportError as exc:
            last_error = exc
    for folder in (here, os.path.join(os.path.dirname(here), "comm"), os.path.dirname(here), "/home"):
        if folder and os.path.isdir(folder) and folder not in sys.path:
            sys.path.insert(0, folder)
        for name in ("comm.switch_list_guard", "switch_list_guard"):
            try:
                return importlib.import_module(name)
            except ImportError as exc:
                last_error = exc
    raise last_error or ImportError("switch_list_guard")


def _live_switch_meps(*, local=False, logger=None, host=None, username=None, password=None, timeout=30):
    try:
        guard = _import_switch_list_guard()
    except Exception:
        return []
    if local:
        try:
            return list(guard.live_switch_mep_bdfs() or [])
        except Exception:
            return []
    if not host:
        return []
    try:
        from stress.reboottest.utils import remote_capture_output
        rc, out, err = remote_capture_output(
            logger, host, username, password,
            "python3 /home/switch_list_guard.py --live-meps",
            timeout=max(15, int(timeout or 30)),
        )
    except Exception:
        return []
    if int(rc or 0) != 0:
        return []
    return guard.parse_live_mep_text((out or "") + "\n" + (err or ""))


def _list_rows(text: str):
    try:
        from comm.resolve_uart_map import parse_diagnostics_list_rows
        return parse_diagnostics_list_rows(text)
    except Exception:
        return [{"index": idx} for idx in _switch_indices_from_list(text)]


def _covered_switch_indices(
    logger, diag_bin, *, local=False, host=None, username=None, password=None, timeout=120,
):
    """``--list`` indices, or 0..7 when the list misses a live switch MEP."""
    def capture(args):
        if local:
            return _local_diag_capture(diag_bin, args, timeout)
        return _diag_capture(logger, host, username, password, diag_bin, args, timeout)

    live = _live_switch_meps(
        local=local, logger=logger, host=host, username=username,
        password=password, timeout=min(30, int(timeout or 30)),
    )
    guard = None
    try:
        guard = _import_switch_list_guard()
    except Exception:
        guard = None
    last_indices: List[int] = []
    last_gap = ""
    attempts = 3
    for attempt in range(1, attempts + 1):
        rc, text = capture(["--list"])
        last_indices = _switch_indices_from_list(text)
        rows = _list_rows(text)
        last_gap = ""
        if guard is not None and live:
            last_gap = guard.switch_list_gap(rows, live)
        if last_indices and not last_gap:
            return last_indices, live, rc
        if logger and last_gap:
            logger.warning(
                "[crosslink] diagnostics --list attempt %s/%s incomplete: %s",
                attempt, attempts, last_gap,
            )
        if attempt < attempts:
            time_mod = __import__("time")
            time_mod.sleep(2)
    if live and last_gap:
        if logger:
            logger.warning(
                "[crosslink] diagnostics --list misses live switch MEP, probe port all: %s",
                last_gap,
            )
        return list(range(8)), live, 0
    if not last_indices:
        if logger:
            logger.warning("[crosslink] diagnostics --list 没有 Switch 行，改为探测 port all")
        return list(range(8)), live, 0
    return last_indices, live, 0


def _switch_indices_from_list(text: str) -> List[int]:
    found: List[int] = []
    for line in strip_ansi(text).splitlines():
        match = _LIST_INDEX_RE.match(line.strip())
        if not match:
            continue
        idx = int(match.group(1))
        if idx not in found:
            found.append(idx)
    return found


def fabric_is_set(
    logger, diag_bin, *, local=False, host=None, username=None, password=None, timeout=120,
) -> bool:
    """True when ``port all`` already shows F-USP or F-DSP."""
    diag = str(diag_bin or "").strip() or "diagnostics"

    def capture(args):
        if local:
            return _local_diag_capture(diag, args, timeout)
        return _diag_capture(logger, host, username, password, diag, args, timeout)

    indices, _live, rc = _covered_switch_indices(
        logger, diag, local=local, host=host, username=username,
        password=password, timeout=timeout,
    )
    saw_switch = False
    for idx in indices:
        prc, ptext = capture(["-i", str(idx), "port", "all"])
        ports = parse_fabric_ports(ptext)
        if ports:
            if logger:
                logger.info(
                    "[fabric] already set: switch %s has %s fabric port(s)",
                    idx, len(ports),
                )
            return True
        if prc == 0 and ptext.strip():
            saw_switch = True
    if not saw_switch and rc != 0 and logger:
        logger.warning("[fabric] check could not read switch ports")
    return False


def confirm_fabric_applied(
    logger, diag_bin, *, local=False, host=None, username=None, password=None,
    timeout=120, spec="",
) -> None:
    """Fail unless ``port all`` shows fabric after ``cs set``.

    ``cs set`` can exit 0 without applying fabric. Callers that already treat
    a skip or non-zero rc as failure still need this live check.
    """
    import time

    for attempt in range(3):
        if fabric_is_set(
            logger, diag_bin, local=local, host=host, username=username,
            password=password, timeout=timeout,
        ):
            return
        if attempt < 2:
            time.sleep(1)
    raise RuntimeError(
        "fabric still not set after cs set: %s" % (spec or "port all missing F-USP/F-DSP")
    )


def _apply_fabric_local(logger, diag_bin, crosslink, timeout=180) -> None:
    if fabric_is_set(logger, diag_bin, local=True, timeout=timeout):
        if logger:
            logger.info("[crosslink] fabric already set; skip cs set")
        return
    target = resolve_crosslink_set_target(
        crosslink, empty_means=CROSSLINK_NONE, diag_bin=diag_bin,
        logger=logger, timeout=timeout,
    )
    if target.get("skip"):
        return
    tail = [str(x) for x in (target.get("argv_tail") or [])]
    if not tail:
        raise RuntimeError("crosslink resolved to empty cs set args")
    rc, out = _local_diag_capture(
        diag_bin, ["-i", "0", "cs", "set"] + tail, timeout,
    )
    if logger:
        for line in strip_ansi(out).splitlines():
            if line.strip():
                logger.info("[diag] %s", line.rstrip())
    reason = cs_set_failure_reason(rc, out)
    if reason:
        raise RuntimeError("environment crosslink cs set failed: %s: %s" % (reason, " ".join(tail)))
    confirm_fabric_applied(
        logger, diag_bin, local=True, timeout=timeout, spec=" ".join(tail),
    )
    if logger:
        logger.info("[crosslink] environment fabric set: %s", " ".join(tail))


def _lane_margin_switch_count(
    logger, diag_bin, *, local=False, host=None, username=None, password=None, timeout=120,
) -> int:
    diag = str(diag_bin or "").strip() or "diagnostics"
    indices, live, _rc = _covered_switch_indices(
        logger, diag, local=local, host=host, username=username,
        password=password, timeout=timeout,
    )
    # range(8) means --list was empty or stayed short. Count live MEPs then,
    # so one listed row is not treated as a single-switch machine.
    if indices == list(range(8)):
        return len(live)
    if live:
        return max(len(indices), len(live))
    return len(indices)


_CS_GET_SWITCH_LINE_RE = re.compile(
    r"^\d+\)\s+\S+\s+0000:[0-9a-fA-F:.]+(?:\s|$)"
)


def _cs_get_lists_switches(text: str) -> bool:
    """True when ``cs get`` printed at least one Switch row, with or without free ports."""
    if parse_cs_get(text):
        return True
    for line in strip_ansi(text).splitlines():
        if _CS_GET_SWITCH_LINE_RE.match(line.strip()):
            return True
    return False


def _auto_cs_get_confirmed_no_ports(
    logger, diag_bin, *, local=False, host=None, username=None, password=None, timeout=120,
) -> bool:
    """True only when ``cs get`` listed switches and showed no available port.

    Some models have no fabric function. Their ``cs get`` lists switches with no
    free port, and default ``auto`` continues the lane-margin test.
    """
    diag = str(diag_bin or "").strip() or "diagnostics"
    if local:
        _rc, text = _local_diag_capture(diag, ["-i", "0", "cs", "get"], timeout)
    else:
        _rc, text = _diag_capture(
            logger, host, username, password, diag, ["-i", "0", "cs", "get"], timeout,
        )
    if not _cs_get_lists_switches(text):
        return False
    if available_port_keys(parse_cs_get(text)):
        return False
    return _CS_PORT_RE.search(strip_ansi(text)) is None


def _ignore_unset_auto_fabric(logger, reason: str) -> None:
    if logger:
        logger.warning(
            "[lane-margin] default auto: cs get has no available port; ignore fabric (%s)",
            reason,
        )


def ensure_fabric_before_lane_margin(
    logger, diag_bin, crosslink=None, *,
    local=False, host=None, username=None, password=None, timeout=180,
) -> None:
    """Lane margin starts by checking fabric. Missing fabric is configured before the test.

    Omitted crosslink defaults to ``auto``. An explicit config replaces that default.
    One switch cannot form fabric, so that case continues without ``cs set``.
    Default ``auto`` continues when ``cs get`` shows no available port, which is
    the normal result on a model without fabric. A ``cs set`` failure still fails.
    """
    if fabric_is_set(
        logger, diag_bin, local=local, host=host, username=username,
        password=password, timeout=timeout,
    ):
        return
    spec = crosslink_spec_text(crosslink) or CROSSLINK_AUTO
    auto = spec.lower() == CROSSLINK_AUTO
    if auto:
        switch_count = _lane_margin_switch_count(
            logger, diag_bin, local=local, host=host, username=username,
            password=password, timeout=timeout,
        )
        if switch_count == 1:
            if logger:
                logger.info("[lane-margin] only one switch; skip fabric config")
            return
        if _auto_cs_get_confirmed_no_ports(
            logger, diag_bin, local=local, host=host, username=username,
            password=password, timeout=timeout,
        ):
            _ignore_unset_auto_fabric(logger, "no fabric port")
            return
    if logger:
        logger.info("[lane-margin] fabric not set; apply fabric config %s", spec)
    if local:
        _apply_fabric_local(logger, diag_bin, spec, timeout=timeout)
    else:
        apply_environment_crosslink(
            logger, host, username, password, diag_bin, spec, timeout=timeout,
        )
    if not fabric_is_set(
        logger, diag_bin, local=local, host=host, username=username,
        password=password, timeout=timeout,
    ):
        raise RuntimeError("fabric still not set after cs set: %s" % spec)


def apply_environment_crosslink(
    logger, host, username, password, tool, crosslink, timeout=180,
) -> None:
    """Put the job's fixed fabric in place. Empty crosslink leaves the DUT unchanged."""
    spec = crosslink_spec_text(crosslink)
    if not spec:
        return
    from stress.reboottest.cli import resolve_crosslink_arg
    from stress.reboottest.remote_checks import resolve_diag_bin

    diag_bin = resolve_diag_bin(tool) or str(tool or "").strip() or "diagnostics"
    # Occupied ports disappear from cs get. Check before auto pick or cs set.
    if fabric_is_set(
        logger, diag_bin, host=host, username=username, password=password,
        timeout=timeout,
    ):
        if logger:
            logger.info("[crosslink] fabric already set; skip cs set")
        return
    arg = resolve_crosslink_arg(logger, host, username, password, tool, spec)
    if not arg:
        return
    apply_crosslink_arg(logger, host, username, password, tool, arg, timeout=timeout)


def resolve_auto_cs_set_six_local(
    diag_bin: str, diag_index: int = 0, timeout: int = 120,
) -> Optional[List[str]]:
    """Run local ``diagnostics -i N cs get`` and pick six ints for ``cs set``."""
    import subprocess

    diag = str(diag_bin or "").strip() or "diagnostics"
    idx = int(diag_index or 0)
    diag_dir = os.path.dirname(os.path.abspath(diag)) if os.path.sep in diag else "."
    cmd = [diag, "-i", str(idx), "cs", "get"]
    try:
        p = subprocess.run(
            cmd, cwd=diag_dir or ".", capture_output=True, text=True,
            timeout=max(30, int(timeout or 120)), check=False,
        )
    except Exception:
        return None
    text = "%s\n%s" % (p.stdout or "", p.stderr or "")
    if int(p.returncode or 0) != 0 and not parse_cs_get(text):
        return None
    return auto_cs_set_six(text)


def resolve_auto_cs_set_six_remote(
    logger, host, username, password, diag_bin: str, timeout: int = 120,
) -> Optional[List[str]]:
    """Remote ``cs get`` → ``auto_cs_set_six`` for reboot / fabric setup."""
    diag = str(diag_bin or "").strip()
    if not diag:
        return None
    rows, text = _cs_get(logger, host, username, password, diag, timeout)
    return auto_cs_set_six(rows=rows) or auto_cs_set_six(text)


def auto_cs_set_six(cs_get_text: str = "", rows: Optional[Sequence[Dict[str, Any]]] = None) -> Optional[List[str]]:
    """Pick first available port on two switches → six ints for ``cs set``.

    Same rule as mixed_stress: skip port 25; clock fixed to 0.
    """
    parsed = list(rows) if rows is not None else parse_cs_get(cs_get_text)
    pairs: List[Tuple[int, int]] = []
    seen_sw = set()
    for row in parsed:
        try:
            sw = int(row.get("index"))
        except (TypeError, ValueError):
            continue
        if sw in seen_sw:
            continue
        ports = []
        for p in row.get("ports") or []:
            try:
                n = int(p.get("port"))
            except (TypeError, ValueError):
                continue
            if n == 25:
                continue
            ports.append(n)
        if not ports:
            continue
        pairs.append((sw, ports[0]))
        seen_sw.add(sw)
        if len(pairs) >= 2:
            break
    if len(pairs) < 2:
        return None
    (sw0, p0), (sw1, p1) = pairs[0], pairs[1]
    return [str(sw0), str(p0), "0", str(sw1), str(p1), "0"]


def endpoints_from_spec(
    six: Optional[Sequence[str]],
    json_path: Optional[str] = None,
    json_text: str = "",
) -> List[Tuple[int, int]]:
    """``(switch, port)`` pairs used by the crosslink config."""
    if six and len(six) == 6:
        return [(int(six[0]), int(six[1])), (int(six[3]), int(six[4]))]
    text = json_text
    if not text and json_path and os.path.isfile(json_path):
        with open(json_path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    ends: List[Tuple[int, int]] = []
    for item in data.get("configs") or []:
        for side in ("usp", "dsp"):
            node = item.get(side) or {}
            if node.get("switch") is None or node.get("port") is None:
                continue
            ends.append((int(node["switch"]), int(node["port"])))
    return ends


def _pass(logger, msg: str) -> None:
    logger.info("%s --------------------------------------- [Pass]", msg)


def _diag_capture(
    logger, host, username, password, diag_bin: str, args: Sequence[str], timeout: int,
) -> Tuple[int, str]:
    from stress.reboottest.utils import remote_capture_output

    diag_dir = os.path.dirname(diag_bin) or "."
    cmd = "cd %s && %s %s" % (
        shlex.quote(diag_dir),
        shlex.quote(diag_bin),
        " ".join(shlex.quote(str(a)) for a in args),
    )
    rc, out, err = remote_capture_output(
        logger, host, username, password, cmd,
        timeout=max(60, int(timeout or 120)),
    )
    text = "%s\n%s" % (out or "", err or "")
    for line in strip_ansi(text).splitlines():
        if line.strip():
            logger.info("[diag] %s", line.rstrip())
    return int(rc or 0), text


def _cs_get(logger, host, username, password, diag_bin, timeout) -> Tuple[List[Dict[str, Any]], str]:
    rc, text = _diag_capture(
        logger, host, username, password, diag_bin, ["-i", "0", "cs", "get"], timeout,
    )
    if rc != 0:
        raise RuntimeError("cs get failed rc=%s" % rc)
    rows = parse_cs_get(text)
    if not rows:
        logger.warning("[crosslink] cs get parsed 0 switch rows")
    return rows, text


def _fabric_switch_indices(logger, host, username, password, diag_bin, timeout):
    """Switch indices for fabric ``port all``. Same walk as ``fabric_is_set``."""
    indices, _live, rc = _covered_switch_indices(
        logger, diag_bin, local=False, host=host, username=username,
        password=password, timeout=timeout,
    )
    if rc != 0 and logger and not indices:
        logger.warning("[crosslink] diagnostics --list rc=%s", rc)
    return indices


def _collect_fabric(logger, host, username, password, diag_bin, timeout, switches=None):
    switches = list(switches) if switches else _fabric_switch_indices(
        logger, host, username, password, diag_bin, timeout,
    )
    found = []
    for sw in switches:
        rc, text = _diag_capture(
            logger, host, username, password, diag_bin,
            ["-i", str(sw), "port", "all"], timeout,
        )
        ports = parse_fabric_ports(text)
        if rc != 0 and not ports:
            raise RuntimeError("port all failed switch=%s rc=%s" % (sw, rc))
        for item in ports:
            item["switch"] = sw
            found.append(item)
    return found


def _norm_expect_speed(text: str) -> str:
    m = re.match(r"(?i)^\s*gen\s*(\d+)\s*$", str(text or "Gen5"))
    if m:
        return "Gen%s" % m.group(1)
    m = re.match(r"(?i)^\s*(\d+)\s*$", str(text or ""))
    if m:
        return "Gen%s" % m.group(1)
    return "Gen5"


def _norm_expect_width(text: str) -> str:
    raw = str(text or "x16").strip().lower()
    m = re.match(r"^x?\s*(\d+)\s*$", raw)
    if m:
        return "x%s" % m.group(1)
    return "x16"


def _ensure_fabric_link(
    found: Sequence[Dict[str, Any]],
    *,
    expect_speed: str = "Gen5",
    expect_width: str = "x16",
) -> None:
    """Require F-USP + F-DSP, State UP, negotiated speed/width (e.g. Gen5 x16)."""
    expect_speed = _norm_expect_speed(expect_speed)
    expect_width = _norm_expect_width(expect_width)

    kinds = {item.get("type") for item in found}
    for need in ("F-USP", "F-DSP"):
        if need not in kinds:
            raise RuntimeError(
                "port all missing %s after cs set (seen=%s)" % (need, sorted(kinds))
            )

    problems = []
    for item in found:
        tag = "sw%s %s p%s" % (item.get("switch"), item.get("type"), item.get("port"))
        if item.get("state") != "UP":
            problems.append("%s State=%s" % (tag, item.get("state")))
            continue
        cur_s = str(item.get("cur_speed") or "")
        cur_w = str(item.get("cur_width") or "").lower()
        if cur_s.upper() != expect_speed.upper():
            problems.append(
                "%s LinkSpeed=%s/%s (expect %s)"
                % (tag, cur_s or "-", item.get("cap_speed") or "-", expect_speed)
            )
        if cur_w != expect_width:
            problems.append(
                "%s LinkWidth=%s/%s (expect %s)"
                % (tag, cur_w or "-", item.get("cap_width") or "-", expect_width)
            )
    if problems:
        raise RuntimeError("fabric link check failed: %s" % "; ".join(problems))


def crosslink_set_clear_main(
    logger, host, username, password,
    *,
    tool: str,
    diag_zip=None,
    crosslink: Optional[str] = None,
    cycles: int = 2,
    expect_speed: str = "Gen5",
    expect_width: str = "x16",
    ssh_timeout: int = 120,
    cmd_timeout: int = 120,
) -> bool:
    """SERVER_SYS_FUN_023. Returns True on success."""
    from stress.reboottest.remote_checks import resolve_diag_bin
    from stress.reboottest.runner import prepare_host_support_files

    cycles = max(1, int(cycles or 2))
    _ = ssh_timeout  # reserved; remote_capture uses cmd_timeout budget
    six, json_path = parse_crosslink_spec(crosslink, empty_means=CROSSLINK_AUTO)
    auto_mode = six is None and json_path is None

    logger.info(
        "[crosslink] FUN_023 set/clear cycles=%s mode=%s",
        cycles, "auto" if auto_mode else ("six" if six else "json"),
    )
    if (
        str(tool).startswith("/")
        and str(tool).rstrip("/").endswith("diagnostics")
    ):
        diag_bin = tool
        logger.info("[crosslink] use DUT diagnostics=%s", diag_bin)
    else:
        pkg = prepare_host_support_files(
            logger, host, username, password, tool, diag_zip=diag_zip,
        )
        diag_bin = resolve_diag_bin(pkg)
        logger.info("[crosslink] prepared tool=%s -> %s", tool, diag_bin)

    remote_set_arg: Optional[str] = None
    local_json_text = ""
    set_argv: Optional[List[str]] = None
    ends: List[Tuple[int, int]] = []
    if six:
        set_argv = ["-i", "0", "cs", "set"] + list(six)
        ends = endpoints_from_spec(six)
        logger.info("[crosslink] set args=%s endpoints=%s", " ".join(six), ends)
    elif json_path:
        spec = str(crosslink or "").strip() or str(json_path)
        local_path = local_crosslink_json(spec)
        if local_path:
            with open(local_path, "r", encoding="utf-8", errors="replace") as fh:
                local_json_text = fh.read()
        remote_set_arg = prepare_dut_crosslink_json(
            logger, host, username, password, spec,
        )
        set_argv = ["-i", "0", "cs", "set", remote_set_arg]
        ends = endpoints_from_spec(
            None,
            json_path=local_path or None,
            json_text=local_json_text,
        )
        if not ends:
            logger.warning("[crosslink] could not parse endpoints from json; skip port-gone check detail")
    else:
        logger.info("[crosslink] no --crosslink; will auto-pick from cs get (2 switches × 1st free port)")

    # Start from a clean fabric so first cs get reflects free ports.
    logger.info("[crosslink] initial cs clear (best-effort)")
    _diag_capture(
        logger, host, username, password, diag_bin, ["-i", "0", "cs", "clear"], cmd_timeout,
    )

    for i in range(cycles):
        tag = "cycle%s" % (i + 1)
        logger.info("==== crosslink %s ====", tag)

        before_rows, before_text = _cs_get(logger, host, username, password, diag_bin, cmd_timeout)
        before_keys = available_port_keys(before_rows)
        logger.info("[crosslink] available before set: %s", sorted(before_keys))

        cycle_argv = set_argv
        cycle_ends = list(ends)
        if cycle_argv is None:
            auto_six = auto_cs_set_six(rows=before_rows) or auto_cs_set_six(before_text)
            if not auto_six:
                raise RuntimeError(
                    "%s: auto crosslink failed; need >=2 switches with free ports in cs get"
                    % tag
                )
            cycle_argv = ["-i", "0", "cs", "set"] + auto_six
            cycle_ends = endpoints_from_spec(auto_six)
            set_argv = list(cycle_argv)
            ends = list(cycle_ends)
            logger.info(
                "[crosslink] %s auto set args=%s endpoints=%s",
                tag, " ".join(auto_six), cycle_ends,
            )

        if cycle_ends and not set(cycle_ends).issubset(before_keys):
            missing = sorted(set(cycle_ends) - before_keys)
            raise RuntimeError(
                "%s: endpoints not in cs get available before set: %s" % (tag, missing)
            )
        _pass(logger, "crosslink %s cs get (before set)" % tag)

        rc, set_out = _diag_capture(
            logger, host, username, password, diag_bin, cycle_argv, cmd_timeout,
        )
        reason = cs_set_failure_reason(rc, set_out)
        if reason:
            raise RuntimeError("%s: cs set failed: %s" % (tag, reason))
        _pass(logger, "crosslink %s cs set" % tag)

        after_set_rows, _ = _cs_get(logger, host, username, password, diag_bin, cmd_timeout)
        after_set_keys = available_port_keys(after_set_rows)
        if cycle_ends:
            still = sorted(set(cycle_ends) & after_set_keys)
            if still:
                raise RuntimeError(
                    "%s: endpoints still available after cs set: %s" % (tag, still)
                )
        _pass(logger, "crosslink %s cs get (ports reserved)" % tag)

        found = _collect_fabric(
            logger, host, username, password, diag_bin, cmd_timeout,
        )
        _ensure_fabric_link(
            found, expect_speed=expect_speed, expect_width=expect_width,
        )
        logger.info(
            "[crosslink] fabric ports: %s",
            ", ".join(
                "sw%s %s p%s %s/%s %s/%s %s"
                % (
                    f.get("switch"), f.get("type"), f.get("port"),
                    f.get("cur_speed") or "-", f.get("cap_speed") or "-",
                    f.get("cur_width") or "-", f.get("cap_width") or "-",
                    f.get("state"),
                )
                for f in found
            ),
        )
        _pass(
            logger,
            "crosslink %s port all F-USP/F-DSP %s %s UP"
            % (tag, expect_speed, expect_width),
        )

        rc, _ = _diag_capture(
            logger, host, username, password, diag_bin, ["-i", "0", "cs", "clear"], cmd_timeout,
        )
        if rc != 0:
            raise RuntimeError("%s: cs clear failed rc=%s" % (tag, rc))
        _pass(logger, "crosslink %s cs clear" % tag)

        after_clear_rows, _ = _cs_get(logger, host, username, password, diag_bin, cmd_timeout)
        after_clear_keys = available_port_keys(after_clear_rows)
        if cycle_ends:
            missing = sorted(set(cycle_ends) - after_clear_keys)
            if missing:
                raise RuntimeError(
                    "%s: endpoints not restored after cs clear: %s" % (tag, missing)
                )
        # F-USP should be gone after clear (best-effort warn if still present).
        found_clear = _collect_fabric(
            logger, host, username, password, diag_bin, cmd_timeout,
        )
        if any(f.get("type") == "F-USP" for f in found_clear):
            raise RuntimeError(
                "%s: F-USP still visible after cs clear: %s" % (tag, found_clear)
            )
        _pass(logger, "crosslink %s cs get (ports restored)" % tag)
        _pass(logger, "crosslink round %s" % tag)

    logger.info("[crosslink] FUN_023 done")
    return True
