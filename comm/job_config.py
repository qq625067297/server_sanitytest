#!/usr/bin/env python3
"""Job / run YAML for platform invocation of sanitytest entries.

One shared job file for lab/DUT/firmware/timings; entry is chosen on the CLI::

  python3 sanitytest.py run --job /path/job.yaml --entry reboot_main
  python3 sanitytest.py --job /path/job.yaml flashfw_main
  python3 sanitytest.py --job /path/job.yaml flashfw_main --fw-tar /tmp/other.tar.gz

Priority: CLI explicit args > job file > built-in defaults.
Lab credentials (compile_*) stay in ``--config`` / lab_config.yaml; job only carries
run parameters (DUT, firmware, modes, timings, …).
"""
from __future__ import annotations

import os
from copy import deepcopy

from comm.config_loader import load_yaml, resolve_config_path
from comm.entry_registry import known_entries, lookup, suite_hints

KNOWN_ENTRIES = known_entries()

# Nested section → flat click param names.
_SECTION_MAP = {
    "dut": {
        "host": "host",
        "username": "username",
        "password": "password",
    },
    "bmc": {
        "ip": "bmc_ip",
        "user": "bmc_user",
        "pass": "bmc_pass",
    },
    "pdu": {
        "ip": "pdu_ip",
        "ports": "pdu_ports",
    },
    "flash": None,   # keys pass through as-is (fw_tar, platform, …)
    "reboot": None,
    "timings": None,
    "uart": {
        "uart1": "uart1",
        "uart2": "uart2",
        "uart3": "uart3",
        "uart4": "uart4",
        "1": "uart1",
        "2": "uart2",
        "3": "uart3",
        "4": "uart4",
    },
}

# Aliases at top level (kebab-case / short names → click param).
_ALIASES = {
    "entry": "entry",
    "command": "entry",
    "cmd": "entry",
    "lab_config": "config",
    "lab-config": "config",
    "config_yaml": "config",
    "git-or-svn": "git_or_svn",
    "fw-branch": "fw_branch",
    "fw-tar": "fw_tar",
    "fw-image-path1": "fw_image_path1",
    "fw-image-path2": "fw_image_path2",
    "fw-image-path3": "fw_image_path3",
    "fw-image-path4": "fw_image_path4",
    "old-fw-tar": "old_fw_tar",
    "cycles": "cycles",
    "flash-timeout": "flash_timeout",
    "compile-timeout": "compile_timeout",
    "crosslink": "crosslink",
    "expect-speed": "expect_speed",
    "expect-width": "expect_width",
    "priority": "priority",
    "case": "case",
    "no-deps": "no_deps",
    "stress": "stress",
    "soak": "soak",
    "bytes": "bytes_size",
    "fabric-links": "fabric_links",
    "diag-index": "diag_index",
    "remote-dir": "remote_dir",
    "uart-cmd": "uart_cmd",
    "lane-margin": "lane_margin",
    "fail-policy": "fail_policy",
    "switch-vendor": "switch_vendor",
    "ssh-timeout": "ssh_timeout",
    "cmd-timeout": "cmd_timeout",
    "wait-os-timeout": "wait_os_timeout",
    "post-wait": "post_wait",
    "project": "projectname",
    "project_name": "projectname",
    "mode": "mode",
}

_META_KEYS = (
    "comment", "notes", "description", "extends", "include", "base", "inherit",
    # Project-wide serial plan (see comm/workflow.py); not Click defaults.
    "workflow",
)


def _norm_key(key):
    text = str(key or "").strip()
    if not text:
        return ""
    if text in _ALIASES:
        return _ALIASES[text]
    return text.replace("-", "_")


def flatten_job(data):
    """Flatten nested job dict to click parameter names (snake_case)."""
    if not isinstance(data, dict):
        return {}
    out = {}

    def _put(key, val):
        if val is None:
            return
        k = _norm_key(key)
        if not k or k in _META_KEYS:
            return
        if k == "crosslink" and isinstance(val, (list, tuple)):
            val = " ".join(str(x).strip() for x in val if str(x).strip())
        out[k] = val

    for key, val in data.items():
        nk = _norm_key(key)
        if nk in _META_KEYS:
            continue
        if nk == "entry" or key in ("entry", "command", "cmd"):
            # Kept for flatten completeness; run/CLI should pass entry explicitly.
            out["entry"] = str(val).strip() if val is not None else None
            continue
        if isinstance(val, dict) and nk in _SECTION_MAP:
            mapping = _SECTION_MAP[nk]
            for sk, sv in val.items():
                if mapping is None:
                    _put(sk, sv)
                else:
                    dest = mapping.get(sk) or mapping.get(_norm_key(sk))
                    if dest:
                        _put(dest, sv)
                    else:
                        _put(sk, sv)
            continue
        if isinstance(val, dict):
            for sk, sv in val.items():
                _put(sk, sv)
            continue
        _put(key, val)

    return out


def load_job_config(path=None, env_key="REBOOT_JOB_CONFIG"):
    """Load a single job YAML; returns {path, data, flat}."""
    cfg_path = resolve_config_path(path, env_key, None)
    if not cfg_path:
        return {"path": None, "data": {}, "flat": {}}
    if not os.path.isfile(cfg_path):
        raise FileNotFoundError("job config not found: %s" % cfg_path)
    data = load_yaml(cfg_path, {})
    if not isinstance(data, dict):
        data = {}
    flat = flatten_job(data)
    return {"path": os.path.abspath(cfg_path), "data": data, "flat": flat}


def job_default_map(flat, drop_keys=("entry",)):
    """Build Click ``default_map`` from flattened job (exclude meta keys)."""
    drop = set(drop_keys or ())
    out = {}
    for k, v in (flat or {}).items():
        if k in drop:
            continue
        if v is None:
            continue
        out[k] = deepcopy(v)
    return out


_REBOOT_MODES = frozenset(("warm", "cold", "ac"))
_INBAND_MODES = frozenset(("once", "cycle"))


def isolate_entry_job_params(entry, flat, step_flat=None):
    """Drop shared-job keys that belong to another entry.

    ``reboot.mode`` / ``reboot.count`` flatten onto the same Click names as
    ``flashfw_inband_main --mode`` and ``lane_margin_main --count``. A shared
    workflow job must keep reboot defaults on ``reboot_main`` only. A step may
    still set its own ``mode`` / ``count``.
    """
    out = dict(flat or {})
    step_flat = step_flat or {}
    name = str(entry or "").strip()
    mode = str(out.get("mode") or "").strip().lower()
    step_mode = str(step_flat.get("mode") or "").strip().lower()

    if name == "reboot_main":
        if step_mode in _REBOOT_MODES:
            out["mode"] = step_mode
        elif mode and mode not in _REBOOT_MODES:
            out.pop("mode", None)
    elif name == "flashfw_inband_main":
        if step_mode in _INBAND_MODES:
            out["mode"] = step_mode
        elif mode not in _INBAND_MODES:
            out.pop("mode", None)
    elif mode in _REBOOT_MODES or mode in _INBAND_MODES:
        out.pop("mode", None)

    if name == "reboot_main":
        if "count" in step_flat and step_flat.get("count") is not None:
            out["count"] = step_flat["count"]
    elif name == "lane_margin_main":
        if "count" in step_flat and step_flat.get("count") is not None:
            out["count"] = step_flat["count"]
        else:
            out.pop("count", None)
    else:
        out.pop("count", None)
    return out


# When CLI uses a short alias for lt_stress_main, inject --suite default.
ENTRY_SUITE_HINTS = suite_hints()


def resolve_entry(flat, explicit=None):
    """Pick entry name from CLI (preferred) or job ``entry`` fallback.

    Returns canonical entry name. For lt_loop/mixed/multi aliases, also sets
    ``flat['suite']`` when suite is not already present.
    Names come from ``comm.entry_registry``.
    """
    if explicit and str(explicit).strip():
        raw = str(explicit).strip()
    else:
        raw = str((flat or {}).get("entry") or "").strip()
    if not raw:
        return None
    try:
        name, hint = lookup(raw)
    except KeyError:
        raise ValueError(
            "unknown entry %r (allow: %s)" % (raw, ", ".join(KNOWN_ENTRIES))
        )
    if hint and isinstance(flat, dict) and not flat.get("suite"):
        flat["suite"] = hint
    if isinstance(flat, dict) and str(raw).strip().lower().replace("-", "_") == "switch_system_burnin":
        if not flat.get("companion"):
            flat["companion"] = "require"
    return name


def require_host_credentials(host, username, password, source_hint="CLI or --job"):
    missing = []
    if host is None or str(host).strip() == "":
        missing.append("host")
    if username is None or str(username).strip() == "":
        missing.append("username")
    if password is None or str(password).strip() == "":
        missing.append("password")
    if missing:
        raise ValueError(
            "missing required %s (%s)" % (", ".join(missing), source_hint)
        )
