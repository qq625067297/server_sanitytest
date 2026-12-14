#!/usr/bin/env python3
"""Shared YAML config loading for lab / reboottest settings."""
import os

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CONFIG_DIR = os.path.join(PROJECT_ROOT, "comm", "config")

LAB_CONFIG_PATH = os.path.join(CONFIG_DIR, "lab_config.yaml")
FAILURE_CODES_PATH = os.path.join(CONFIG_DIR, "reboottest_failure_codes.yaml")
DEFAULTS_PATH = os.path.join(CONFIG_DIR, "reboottest_defaults.yaml")
FW_PRODUCTS_PATH = os.path.join(CONFIG_DIR, "fw_products.yaml")


def load_yaml(path, default=None):
    if default is None:
        default = {}
    if yaml is None or not path or not os.path.isfile(path):
        return dict(default) if isinstance(default, dict) else default
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        if data is None:
            return dict(default) if isinstance(default, dict) else default
        return data
    except Exception:
        return dict(default) if isinstance(default, dict) else default


def resolve_config_path(explicit=None, env_key=None, default_path=None):
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    if env_key:
        env_path = os.environ.get(env_key)
        if env_path and str(env_path).strip():
            return str(env_path).strip()
    return default_path


def load_lab_config(path=None):
    """Flash / diagnostics / compile settings (comm/config/lab_config.yaml)."""
    cfg_path = resolve_config_path(path, "REBOOTTEST_LAB_CONFIG", LAB_CONFIG_PATH)
    data = load_yaml(cfg_path, {})
    if not isinstance(data, dict):
        data = {}
    return {"path": cfg_path, "data": data}


def get_diagnostics_tools(lab_config=None, explicit=None, fallback=None):
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    if lab_config is None:
        lab_config = load_lab_config()
    data = lab_config.get("data") if isinstance(lab_config, dict) else {}
    if isinstance(data, dict):
        val = data.get("diagnostics_tools")
        if val is not None and str(val).strip():
            return str(val).strip()
    if fallback is not None and str(fallback).strip():
        return str(fallback).strip()
    names = list_local_diag_packages()
    if names:
        return names[-1]
    return ""


def diagnostics_tools_dir():
    return os.path.join(PROJECT_ROOT, "comm", "tools")


def list_local_diag_packages(tools_dir=None):
    """Package names (no .zip) present under comm/tools."""
    tools_dir = tools_dir or diagnostics_tools_dir()
    if not os.path.isdir(tools_dir):
        return []
    names = []
    for fn in sorted(os.listdir(tools_dir)):
        if not fn.endswith(".zip"):
            continue
        stem = fn[:-4]
        if stem.startswith("diagnostics_"):
            names.append(stem)
    return names


def resolve_diagnostics_zip(name=None, zip_path=None, tools_dir=None):
    """Return (package_dir_name, absolute_zip_path).

    zip_path is an explicit archive. The remote tool directory is the zip
    filename without .zip. When zip_path is omitted, use
    comm/tools/{name or config default}.zip.
    """
    tools_dir = tools_dir or diagnostics_tools_dir()
    explicit = str(zip_path).strip() if zip_path is not None and str(zip_path).strip() else None
    name = str(name).strip() if name is not None and str(name).strip() else None
    if not explicit and name and (name.lower().endswith(".zip") or os.sep in name):
        explicit = name
        name = None

    if explicit:
        path = os.path.abspath(os.path.expanduser(explicit))
        if not os.path.isfile(path):
            raise FileNotFoundError(f"diagnostics zip not found: {path}")
        if not path.lower().endswith(".zip"):
            raise ValueError(f"diagnostics package must be a .zip file: {path}")
        pkg = os.path.basename(path)[:-4]
        if not pkg:
            raise ValueError(f"diagnostics zip name is empty: {path}")
        return pkg, path

    pkg = name or get_diagnostics_tools()
    if pkg.lower().endswith(".zip"):
        pkg = pkg[:-4]
    path = os.path.join(tools_dir, f"{pkg}.zip")
    if not os.path.isfile(path):
        avail = list_local_diag_packages(tools_dir)
        shown = ", ".join(avail) if avail else "(none)"
        raise FileNotFoundError(
            f"diagnostics zip not found: {path}. available in comm/tools: {shown}. "
            "pass --tool with a package name or a .zip path"
        )
    return pkg, os.path.abspath(path)


def _as_dict(value):
    return dict(value) if isinstance(value, dict) else {}


def _as_list(value, default=None):
    if default is None:
        default = []
    if isinstance(value, (list, tuple)):
        return [x for x in value if x is not None]
    return list(default)


def load_reboottest_defaults(path=None):
    cfg_path = resolve_config_path(path, "REBOOTTEST_DEFAULTS", DEFAULTS_PATH)
    data = load_yaml(cfg_path, {})
    if not isinstance(data, dict):
        data = {}
    return {"path": cfg_path, "data": data}


def get_profile(profile="stress", defaults=None):
    """Return merged runtime+profile timing/runtime knobs for CLI/sanity defaults."""
    if defaults is None:
        defaults = load_reboottest_defaults()
    data = defaults.get("data") if isinstance(defaults, dict) else {}
    if not isinstance(data, dict):
        data = {}
    runtime = _as_dict(data.get("runtime"))
    profiles = _as_dict(data.get("profiles"))
    chosen = _as_dict(profiles.get(profile) or profiles.get("stress"))
    merged = {}
    merged.update(runtime)
    merged.update(chosen)
    # convenience aliases
    if "wait_os_timeout" in chosen:
        merged["wait_os_timeout"] = chosen["wait_os_timeout"]
    if "post_wait" in chosen:
        merged["post_wait"] = chosen["post_wait"]
    serial = _as_dict(data.get("serial"))
    aer = _as_dict(data.get("aer"))
    switchinfo = _as_dict(data.get("switchinfo"))
    merged["_serial"] = serial
    merged["_aer"] = aer
    merged["_switchinfo"] = switchinfo
    merged["_diagnostics_tools"] = data.get("diagnostics_tools")
    merged["_profile"] = profile
    merged["_path"] = defaults.get("path")
    return merged


def get_serial_defaults(defaults=None):
    if defaults is None:
        defaults = load_reboottest_defaults()
    data = defaults.get("data") if isinstance(defaults, dict) else {}
    return _as_dict(data.get("serial") if isinstance(data, dict) else {})


def get_aer_defaults(defaults=None):
    if defaults is None:
        defaults = load_reboottest_defaults()
    data = defaults.get("data") if isinstance(defaults, dict) else {}
    return _as_dict(data.get("aer") if isinstance(data, dict) else {})


def get_switchinfo_defaults(defaults=None):
    if defaults is None:
        defaults = load_reboottest_defaults()
    data = defaults.get("data") if isinstance(defaults, dict) else {}
    return _as_dict(data.get("switchinfo") if isinstance(data, dict) else {})


def timing_keys_from_profile(profile_dict):
    """Subset used by runner._TIMING_KEYS / build_timings_dict."""
    keys = (
        "shutdown_grace",
        "shutdown_hardoff_at",
        "ipmi_status_timeout",
        "wait_os_timeout",
        "ac_settle_timeout",
        "bmc_recover_timeout",
        "pdu_off_wait",
        "pdu_on_min_stable",
        "min_wait_off",
        "consecutive_dead",
        "boot_id_settle",
        "switchinfo_speed_retries",
        "switchinfo_speed_retry_delay",
    )
    out = {}
    for k in keys:
        if k in profile_dict:
            out[k] = profile_dict.get(k)
    return out


def load_fw_products(path=None):
    """Load fw_products.yaml → {path, data}."""
    cfg_path = resolve_config_path(path, "REBOOTTEST_FW_PRODUCTS", FW_PRODUCTS_PATH)
    data = load_yaml(cfg_path, {})
    if not isinstance(data, dict):
        data = {}
    return {"path": cfg_path, "data": data}


def _deep_merge(base, override):
    out = dict(base or {})
    for key, val in (override or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = val
    return out


def _normalize_platform_key(platform, platforms):
    """Match platform name or alias → canonical key in platforms dict."""
    raw = str(platform or "").strip()
    if not raw:
        return None
    if raw in platforms:
        return raw
    low = raw.lower()
    for key, meta in (platforms or {}).items():
        if str(key).lower() == low:
            return key
        for alias in (meta or {}).get("aliases") or []:
            if str(alias).lower() == low or str(alias) == raw:
                return key
    return raw


def list_fw_catalog(path=None):
    """Return [{platform, project, svn_path_template, description}, ...] for docs/help."""
    data = (load_fw_products(path=path).get("data") or {})
    rows = []
    for plat, meta in (data.get("platforms") or {}).items():
        for proj, entry in ((meta or {}).get("projects") or {}).items():
            svn = ((entry or {}).get("svn") or {})
            rows.append({
                "platform": plat,
                "project": proj,
                "svn_path": svn.get("path") or "",
                "description": (meta or {}).get("description") or "",
            })
    return rows


def get_fw_product(platform, projectname, release="release", path=None):
    """Resolve git/svn config by --platform + --projectname.

    Returns dict:
      platform, projectname, description, config_path,
      git{repo,work_dir,clone_cmd,build_cmd,pack_cmd,remote_tar},
      svn{path,log_limit,path_filter}
    Templates still need format_fw_template(..., release=..., release_type=...).
    """
    bundle = load_fw_products(path=path)
    data = bundle.get("data") or {}
    defaults = data.get("defaults") or {}
    platforms = data.get("platforms") or {}
    # Legacy fallback: old products{} keyed by projectname only
    legacy_products = data.get("products") or {}

    plat_key = _normalize_platform_key(platform, platforms)
    proj = str(projectname or "").strip()
    if not plat_key:
        raise ValueError("platform is required to resolve fw product config")
    if not proj:
        raise ValueError("projectname is required to resolve fw product config")

    plat_meta = platforms.get(plat_key) or {}
    proj_entry = (plat_meta.get("projects") or {}).get(proj)
    if proj_entry is None and legacy_products.get(proj):
        proj_entry = legacy_products.get(proj)
    if proj_entry is None:
        # Implicit: defaults + path template with platform/projectname
        proj_entry = {
            "description": "implicit (not listed; using defaults templates)",
        }

    merged = _deep_merge(defaults, proj_entry if isinstance(proj_entry, dict) else {})
    git = dict(merged.get("git") or {})
    svn_raw = dict(merged.get("svn") or {})

    # Allow nested maps still (compat); prefer plain strings.
    def _as_cmd(val):
        if isinstance(val, dict):
            return val.get(plat_key) or val.get("default") or next(iter(val.values()), None)
        return val

    build_cmd = _as_cmd(git.get("build_cmd"))
    pack_cmd = _as_cmd(git.get("pack_cmd"))
    svn_path = _as_cmd(svn_raw.get("path"))
    log_limit = svn_raw.get("log_limit")
    if isinstance(log_limit, dict):
        log_limit = log_limit.get(plat_key) or log_limit.get("default") or 3
    if log_limit is None:
        log_limit = (defaults.get("svn") or {}).get("log_limit") or 3
    path_filter = svn_raw.get("path_filter") or "/{projectname}/"

    return {
        "platform": plat_key,
        "projectname": proj,
        "release": str(release or "release"),
        "description": plat_meta.get("description") or merged.get("description") or (
            "%s/%s" % (plat_key, proj)
        ),
        "config_path": bundle.get("path"),
        "known": proj_entry is not None and plat_key in platforms,
        "git": {
            "repo": git.get("repo") or "yundu",
            "work_dir": git.get("work_dir") or git.get("repo") or "yundu",
            "clone_cmd": git.get("clone_cmd"),
            "build_cmd": build_cmd,
            "pack_cmd": pack_cmd,
            "remote_tar": git.get("remote_tar") or "{work_dir}/output.tar.gz",
        },
        "svn": {
            "path": svn_path or "fw_versions/{platform}/{projectname}/{release}",
            "log_limit": int(log_limit),
            "path_filter": path_filter,
        },
    }


def format_fw_template(template, **kwargs):
    """Safe str.format for fw command/path templates; missing keys → empty."""
    if template is None:
        return ""
    text = str(template)

    class _Safe(dict):
        def __missing__(self, key):
            return ""

    return text.format_map(_Safe(**{k: ("" if v is None else v) for k, v in kwargs.items()}))