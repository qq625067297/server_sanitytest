#!/usr/bin/env python3
"""Run embedded lt_stress suites locally or on DUT."""
from __future__ import annotations

import os
import shlex
import subprocess
import sys

from lt_stress.diag_resolve import diag_env_exports, normalize_diag_home

# Shared sshpass/scp + run-stamp plumbing (comm/remote_run.py).
from comm.remote_run import (
    control_command, pipe_transfer, pull_tar, stream_command,
    run_stamp as _run_stamp,
    scp as _scp,
    ssh_base as _ssh_base,
)

HERE = os.path.dirname(os.path.abspath(__file__))
REBOOT_ROOT = os.path.dirname(HERE)

SUITES = {
    "lt_loop": {
        "all_order": 1,
        "cwd": os.path.join(HERE, "lt_loop_test"),
        "script": "pcie_lt_test.py",
        "default_args": ["--config", "lt_loop_config.json", "--auto-devices", "--min-auto-dsp", "1"],
        # pcie_lt_test accepts --diagnostics; others use DIAG_HOME / bundled zip only
        "pass_diagnostics_cli": True,
        "help_parser": ("cli_parser", "build_parser"),
        "help_hint": (
            "以下为全部可透传参数，写在命令末尾或 workflow 的 extra 里。\n"
            "入口默认还会带上: --config lt_loop_config.json --auto-devices --min-auto-dsp 1\n"
            "命令行写了 -d/--device 时，以指定设备为准，不再附加 --auto-devices"
        ),
    },
    "mixed_stress": {
        "all_order": 2,
        "cwd": os.path.join(HERE, "mixed_stress"),
        "script": "gpu_mixed_stress_auto.py",
        # TempMonitor 与 multi_stress 共用；远端要带上 sibling 目录
        "upload_with": ("multi_stress",),
        # 默认跟配置走（含 burn）；要关 burn 请显式 --no-burn
        "default_args": ["--config", "mixed_stress_config.json"],
        "pass_diagnostics_cli": False,
        # Light help via argparse builder (avoid importing heavy ms_runners)
        "help_parser": ("core.ms_types", "_build_parser"),
        "help_hint": (
            "以下为全部可透传参数，写在命令末尾或 workflow 的 extra 里。\n"
            "入口默认还会带上: --config mixed_stress_config.json\n"
            "套件内不再打流。GPU 压测期间的网络压测由并行 net_perf 负责。\n"
            "正常 scenario（无杀进程，默认会跑 burn）。--no-burn 可关掉 burn。\n"
            "杀进程变体: --suite mixed_stress_kill；两者串行: --suite mixed_stress_all"
        ),
    },
    "mixed_stress_kill": {
        "cwd": os.path.join(HERE, "mixed_stress"),
        "script": "gpu_mixed_stress_auto.py",
        "upload_with": ("multi_stress",),
        # kill 配置自带 kill_in_scenario / no_burn。套件内不打流。
        "default_args": [
            "--config", "mixed_stress_config_kill.json",
        ],
        "pass_diagnostics_cli": False,
        "help_parser": ("core.ms_types", "_build_parser"),
        "help_hint": (
            "以下为全部可透传参数，写在命令末尾或 workflow 的 extra 里。\n"
            "入口默认还会带上: --config mixed_stress_config_kill.json\n"
            "套件内不再打流。GPU 压测期间的网络压测由并行 net_perf 负责。\n"
            "scenario + 杀进程。配置默认 no_burn；命令行加 --burn 可重新打开。\n"
            "与正常项串行: --suite mixed_stress_all"
        ),
    },
    "multi_stress": {
        "all_order": 3,
        "cwd": os.path.join(HERE, "multi_stress"),
        "script": "multi_stress.py",
        "default_args": ["--config", "multi_stress_config.json"],
        "pass_diagnostics_cli": False,
        "help_parser": ("core.config", "build_parser"),
        "help_hint": (
            "以下为全部可透传参数，写在命令末尾或 workflow 的 extra 里。\n"
            "入口默认还会带上: --config multi_stress_config.json"
        ),
    },
    "gpu_stab": {
        "upload_with": ("multi_stress",),
        "cwd": os.path.join(HERE, "gpu_stab"),
        "script": "gpu_stab.py",
        # 须透传 --scenario <稳定名>；平台编号用 --case-id（可选）
        "default_args": [],
        "pass_diagnostics_cli": False,
        "help_parser": ("gpu_stab", "build_parser"),
        "help_hint": (
            "GPU 单场景长稳。入口须带 --scenario（h2d/all_reduce/…），"
            "平台编号用 --case-id（可变，勿写进场景名）。\n"
            "例: --suite gpu_stab --scenario h2d --case-id SERVER_SYS_STAB_008 "
            "--duration 180 --check-interval 60\n"
            "h2d/nvbandwidth 默认 -t host_to_all_memcpy_sm；见 cases.json。"
        ),
    },
}

# Stable order for --suite all / collection (kill 不进 all，需显式 mixed_stress_all)
# gpu_stab 不进 all（须显式 --case）
SUITE_ORDER = tuple(sorted(
    (name for name, info in SUITES.items() if "all_order" in info),
    key=lambda name: SUITES[name]["all_order"],
))

# Named collections → expand before validation
SUITE_ALIASES = {
    "mixed_stress_all": ("mixed_stress", "mixed_stress_kill"),
    "mixed_all": ("mixed_stress", "mixed_stress_kill"),
    "mixed": ("mixed_stress",),  # short alias for normal only
    "switch_system_burnin": ("multi_stress",),
}


def _with_suite_parser(name):
    """Import one suite argparse builder. Caller must run the returned cleanup.

    Each suite has its own top-level package name (both mixed and multi use
    ``core``). Drop the previous one before importing, or the second import
    still sees the first suite's module.
    """
    info = SUITES.get(name)
    if not info:
        raise ValueError("unknown suite %r" % name)
    parser_spec = info.get("help_parser")
    if not parser_spec:
        return None, None
    import importlib
    mod_name, attr = parser_spec
    cwd = info["cwd"]
    prefix = mod_name.split(".")[0]
    old_path = list(sys.path)
    saved = {}
    for key in list(sys.modules):
        if key == prefix or key.startswith(prefix + "."):
            saved[key] = sys.modules.pop(key)

    def cleanup():
        sys.path[:] = old_path
        for key in list(sys.modules):
            if key == prefix or key.startswith(prefix + "."):
                sys.modules.pop(key, None)
        sys.modules.update(saved)

    try:
        if cwd not in sys.path:
            sys.path.insert(0, cwd)
        mod = importlib.import_module(mod_name)
        parser = getattr(mod, attr)()
        parser.prog = info["script"]
    except Exception:
        cleanup()
        raise
    return parser, cleanup


def suite_help_text(name: str) -> str:
    """Return suite CLI help without running the full script (no hang on heavy imports)."""
    info = SUITES.get(name)
    if not info:
        return "unknown suite %r" % name
    script = os.path.join(info["cwd"], info["script"])
    hint = (info.get("help_hint") or "").format(script=script)
    lines = [
        "套件 %s  （脚本 %s）" % (name, script),
        hint,
    ]
    parser_spec = info.get("help_parser")
    if parser_spec:
        cleanup = None
        try:
            parser, cleanup = _with_suite_parser(name)
            lines.append("")
            lines.append(parser.format_help().rstrip())
        except Exception as e:
            lines.append("(无法加载 argparse 帮助: %s)" % e)
            lines.append("请直接执行: python3 %s --help" % script)
        finally:
            if cleanup:
                cleanup()
    else:
        lines.append("请直接执行: python3 %s --help" % script)
    return "\n".join(lines)


def argparse_error_line(text):
    """Return the argparse ``prog: error: ...`` line, or empty."""
    for line in reversed(str(text or "").splitlines()):
        stripped = line.strip()
        if ": error:" in stripped or stripped.startswith("error:"):
            return stripped
    return ""


def suite_argv_error(suite, extra_argv=None, diag_home=""):
    """Parse the argv this suite will receive. Return argparse stderr, or empty.

    Config files are applied later by the suite itself. This only catches
    command-line errors such as ``-j 5,6``, before any DUT work starts.
    """
    info = SUITES.get(suite)
    if not info or not info.get("help_parser"):
        return ""
    import io
    import contextlib

    argv, _home, _bin = _build_argv(info, extra_argv, diag_home)
    cleanup = None
    err = io.StringIO()
    try:
        parser, cleanup = _with_suite_parser(suite)
    except Exception:
        # A broken local parser must not hide a runnable suite. The remote
        # process still rejects bad arguments; the entry then lifts that error.
        return ""
    try:
        try:
            with contextlib.redirect_stderr(err):
                parser.parse_args(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
            if code == 0:
                return ""
            text = err.getvalue().strip()
            return text or ("%s: error: argument parse failed (rc=%s)" % (info["script"], code))
        return ""
    finally:
        if cleanup:
            cleanup()


def recover_host_and_passthrough(host, username, password, extras):
    """Unscramble HOST/USER/PASS when suite flags were placed before credentials.

    Click ``ignore_unknown_options`` turns::

        lt_stress_main --suite mixed --duration 300 192.168.10.175 root 1

    into host='--duration', user='300', pass='192.168.10.175', args=['root','1'].

    Prefer the first IPv4/hostname followed by two non-option tokens as credentials;
    everything else becomes suite passthrough.
    """
    import re

    extras = list(extras or [])
    leading = [x for x in (host, username, password) if x is not None and str(x) != ""]
    tokens = [str(x) for x in leading + extras]
    if not tokens:
        return host, username, password, extras

    def is_opt(t):
        return t.startswith("-")

    def looks_like_host(t):
        if not t or is_opt(t):
            return False
        if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", t):
            return True
        # hostname / short name — not a pure integer (avoids duration "300")
        if t.isdigit():
            return False
        return bool(re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", t))

    for i, t in enumerate(tokens):
        if i + 2 >= len(tokens):
            break
        if not looks_like_host(t):
            continue
        if is_opt(tokens[i + 1]) or is_opt(tokens[i + 2]):
            continue
        h, u, p = tokens[i], tokens[i + 1], tokens[i + 2]
        passthrough = tokens[:i] + tokens[i + 3 :]
        return h, u, p, passthrough

    # No credential triple found — keep originals (e.g. --local)
    return host, username, password, extras


def parse_suites(text):
    """Parse ``--suite`` into a list.

    Accepts single name, comma list, ``all``, or aliases such as
    ``mixed_stress_all`` → normal then kill (serial).
    """
    raw = (text or "lt_loop").strip().lower().replace(";", ",")
    if raw in ("all", "*", "collection", "集合"):
        return list(SUITE_ORDER)
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        parts = ["lt_loop"]
    expanded = []
    for p in parts:
        if p in SUITE_ALIASES:
            expanded.extend(SUITE_ALIASES[p])
        else:
            expanded.append(p)
    unknown = [p for p in expanded if p not in SUITES]
    if unknown:
        allow = [*SUITES, *SUITE_ALIASES, "all"]
        raise ValueError(
            "unknown suite %s (allow: %s)"
            % (", ".join(unknown), ", ".join(allow))
        )
    seen = set()
    out = []
    for p in expanded:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def suites_share_script(suite_names) -> bool:
    """True when every suite runs the same script dir (safe shared passthrough)."""
    keys = set()
    for n in suite_names:
        info = SUITES.get(n)
        if not info:
            return False
        keys.add((info["cwd"], info["script"]))
    return len(keys) == 1


def _prepare_remote_crosslink_argv(host, user, password, remote_dir, extra_argv, logger=None):
    """Upload controller-local crosslink.json and rewrite --crosslink in argv."""
    from comm.remote_deploy import rewrite_crosslink_argv

    remote_json = "%s/crosslink.json" % remote_dir.rstrip("/")
    argv, upload = rewrite_crosslink_argv(extra_argv, remote_json)
    if upload:
        _scp(host, user, password, upload, remote_json)
        if logger:
            logger.info("uploaded crosslink %s -> %s", upload, remote_json)
    return argv


def _tar_upload(ssh, local_root, members, remote_dir, logger=None, label=""):
    """Tar members relative to local_root and extract under remote_dir."""
    if not members:
        return
    cmd = [
        "tar", "-C", local_root,
        "--exclude=logs", "--exclude=__pycache__", "--exclude=*.pyc",
        "-cf", "-",
    ] + list(members)
    try:
        src_rc, dst_rc = pipe_transfer(cmd, ssh + ["tar -C %s -xf -" % shlex.quote(remote_dir)], 180)
    except TimeoutError as exc:
        raise TimeoutError("LT 上传 %s：%s" % (label or members, exc)) from None
    if src_rc or dst_rc:
        raise RuntimeError("LT 上传 %s 失败：本地 tar rc=%s，SSH/远端解包 rc=%s" %
                           (label or members, src_rc, dst_rc))
    if logger:
        logger.info("uploaded %s -> %s/", label or ",".join(members), remote_dir)


def _ensure_comm_init():
    init_py = os.path.join(REBOOT_ROOT, "comm", "__init__.py")
    if not os.path.isfile(init_py):
        with open(init_py, "w", encoding="utf-8") as f:
            f.write("# lt_stress remote: namespace for tool_resolve\n")


def _shared_upload_members():
    """Files every remote suite needs: tool_resolve / crosslink + shared diag_resolve."""
    _ensure_comm_init()
    members = []
    for rel in (
        "comm/__init__.py",
        "comm/tool_resolve.py",
        "comm/crosslink_fun.py",  # multi/mixed --crosslink auto/json/六整数
        "comm/uart_map_snapshot.py",  # reuse uart_map.json on DUT
        "comm/port_bdf_snapshot.py",  # reuse port_bdf.json on DUT
        "comm/run_snapshots.py",  # clear leftover /home snapshots on standalone
        "comm/proc_timeout.py",  # local/companion suite hard timeout
        "comm/switch_inventory_snapshot.py",  # reuse switch_inventory.json on DUT
        "comm/switch_list_guard.py",  # reject short or renumbered diagnostics --list
        "comm/resolve_uart_map.py",  # SID→SN→MEP→FW pick + expand slots
        "comm/ensure_deps.py",  # DUT 缺 pyserial 时按外网探测安装
        "comm/switch_endpoints.py",
        "comm/sysfs_timed.py",
        "comm/serial_open.py",
        "comm/dut_resources.py",
        "lt_stress/__init__.py",
        "lt_stress/diag_resolve.py",
        "lt_stress/companion_stress.py",
        "nvme_perf/run_nvme_perf.py",
        "net_perf/perf_test.sh",
        "net_perf/net_perf_test.sh",
        "net_perf/ib_perf_test.sh",
        "net_perf/platform_info.py",
    ):
        if os.path.isfile(os.path.join(REBOOT_ROOT, rel)):
            members.append(rel)
    return members


def _upload_shared(ssh, remote_dir, logger=None):
    members = _shared_upload_members()
    if not members:
        return
    # Pack from reboot root: comm/… and lt_stress/diag_resolve.py
    _tar_upload(
        ssh, REBOOT_ROOT, members, remote_dir, logger=logger, label="shared(comm+diag_resolve)",
    )
    # Also drop a copy at remote_dir/diag_resolve.py for flat import
    diag_src = os.path.join(HERE, "diag_resolve.py")
    if os.path.isfile(diag_src):
        with open(diag_src, "rb") as f:
            data = f.read()
        # printf via ssh is awkward for binary; reuse tar of a single renamed path
        import tempfile
        td = tempfile.mkdtemp(prefix="lt_diag_")
        try:
            flat = os.path.join(td, "diag_resolve.py")
            with open(flat, "wb") as f:
                f.write(data)
            _tar_upload(
                ssh, td, ["diag_resolve.py"], remote_dir,
                logger=logger, label="diag_resolve.py",
            )
        finally:
            try:
                os.remove(flat)
                os.rmdir(td)
            except OSError:
                pass


def _upload_suites(ssh, remote_dir, suite_names, logger=None):
    members = []
    seen = set()
    names = list(suite_names)
    # 共传目录只加入打包清单，不加入套件执行队列。
    for name in suite_names:
        names.extend(SUITES[name].get("upload_with", ()))
    for name in names:
        base = os.path.basename(SUITES[name]["cwd"])
        if base in seen:
            continue
        seen.add(base)
        members.append(base)
    _tar_upload(
        ssh, HERE, members, remote_dir,
        logger=logger, label="suites[%s]" % ",".join(suite_names),
    )


def _extra_has_device(extra_argv) -> bool:
    for raw in extra_argv or []:
        token = str(raw)
        if token in ("-d", "--device") or token.startswith("--device="):
            return True
        if token.startswith("-d") and token != "-d" and not token.startswith("--"):
            return True
    return False


def _drop_auto_device_defaults(argv):
    out = []
    skip_next = False
    for token in argv:
        if skip_next:
            skip_next = False
            continue
        if token == "--auto-devices":
            continue
        if token == "--min-auto-dsp":
            skip_next = True
            continue
        if str(token).startswith("--min-auto-dsp="):
            continue
        out.append(token)
    return out


def _build_argv(info, extra_argv, diag_home):
    argv = list(info["default_args"])
    if extra_argv and info.get("script") == "pcie_lt_test.py" and _extra_has_device(extra_argv):
        argv = _drop_auto_device_defaults(argv)
    if extra_argv:
        argv.extend(list(extra_argv))
    home, diag_bin = diag_env_exports(diag_home or "")
    if home and info.get("pass_diagnostics_cli"):
        if not any(a == "--diagnostics" or a.startswith("--diagnostics=") for a in argv):
            argv = ["--diagnostics", diag_bin] + argv
    elif home:
        cleaned = []
        skip_next = False
        for a in argv:
            if skip_next:
                skip_next = False
                continue
            if a == "--diagnostics":
                skip_next = True
                continue
            if a.startswith("--diagnostics="):
                continue
            cleaned.append(a)
        argv = cleaned
    return argv, home, diag_bin


def _probe_diag_home(ssh, prefer_pkg=""):
    """Last-resort DUT probe when user did not set --tool / lab_config package.

    If prefer_pkg is set (explicit package name), only accept that directory.
    """
    pkg = (prefer_pkg or "").strip()
    if pkg.lower().endswith(".zip"):
        pkg = pkg[:-4]
    if pkg.startswith("diagnostics_") and all(c.isalnum() or c in "._-" for c in pkg):
        remote = (
            "for r in /home /opt /root; do "
            "p=\"$r/%s/diagnostics\"; "
            "[ -x \"$p\" ] && dirname \"$p\" && exit 0; "
            "done; exit 1" % pkg
        )
        probe = control_command(
            ssh + ["bash", "-lc", remote],
            label="探测 diagnostics", capture_output=True, check=False, text=True,
        )
        cand = (probe.stdout or "").strip().splitlines()
        return cand[0].strip() if cand else ""
    probe = control_command(
        ssh + [
            "bash -lc 'for p in /home/diagnostics*/diagnostics "
            "/opt/diagnostics*/diagnostics /root/diagnostics*/diagnostics; do "
            "[ -x \"$p\" ] && dirname \"$p\"; done'"
        ],
        label="探测 diagnostics", capture_output=True, check=False, text=True,
    )
    cand = []
    for line in (probe.stdout or "").splitlines():
        text = line.strip()
        if text and text not in cand:
            cand.append(text)
    if not cand:
        return ""
    try:
        from comm.tool_resolve import _score_diag_pkg
    except Exception:
        return cand[0]
    cand.sort(key=_score_diag_pkg, reverse=True)
    return cand[0] if _score_diag_pkg(cand[0]) >= 0 else ""


def _remote_env_prefix(remote_dir, diag_home):
    # PYTHONPATH: remote_dir (diag_resolve.py, comm/) + remote_dir itself for lt_stress pkg
    # Uploaded layout: remote_dir/comm, remote_dir/lt_stress/diag_resolve.py, remote_dir/diag_resolve.py
    # Also need remote_dir's parent? lt_stress package is at remote_dir/lt_stress only if we
    # uploaded lt_stress/diag_resolve.py under REBOOT_ROOT packing → remote_dir/lt_stress/...
    # Suites live at remote_dir/lt_loop_test etc (NOT under remote_dir/lt_stress/).
    # So PYTHONPATH=remote_dir gives `import comm` and `import diag_resolve`.
    env_prefix = "PYTHONUNBUFFERED=1 PYTHONPATH=%s" % shlex.quote(remote_dir)
    home, diag_bin = diag_env_exports(diag_home or "")
    if home:
        env_prefix += " DIAG_HOME=%s DIAGNOSTICS_BIN=%s" % (
            shlex.quote(home),
            shlex.quote(diag_bin),
        )
    return env_prefix, home


def suite_result_failed(session_dir):
    """True when this-run RESULT.txt is missing or its first line is a failure.

    SKIP stays a completed run. The caller only uses this on the pulled
    this-run directory, never on a historical logs tree.
    """
    if not session_dir or not os.path.isdir(session_dir):
        return True
    found = []
    for root, _dirs, files in os.walk(session_dir):
        if "RESULT.txt" in files:
            found.append(os.path.join(root, "RESULT.txt"))
    if not found:
        return True
    for path in found:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                first = (fh.readline() or "").strip().upper()
        except OSError:
            return True
        if first in ("FAIL", "FAILED", "ERROR"):
            return True
        if first not in ("PASS", "SKIP"):
            return True
    return False


def _pull_suite_session_logs(
    ssh, remote_dir, suite, pull_to, logger=None, remote_log_root=None,
):
    """Pull **this-run** DUT log root (not newest-by-mtime under logs/)."""
    if not pull_to:
        return None
    remote_root = (remote_log_root or "").rstrip("/")
    if not remote_root:
        if logger:
            logger.warning(
                "no this-run remote_log_root for suite=%s; skip pull "
                "(no ls -1dt fallback)",
                suite,
            )
        return None
    os.makedirs(pull_to, exist_ok=True)
    leaf = os.path.basename(remote_root) or "session"
    # remote leaf already includes suite name (lt_loop_<ip>_<stamp>); do not double-prefix
    dest = os.path.join(pull_to, leaf)
    if pull_tar(ssh, remote_root, dest, timeout=600,
                on_issue=(lambda code, detail: logger.warning("%s: %s (%s)", code, detail, remote_root))
                if logger else None):
        if logger:
            logger.info("pulled %s logs -> %s (from %s)", suite, dest, remote_root)
        return dest
    return None


def _append_port_bdf(argv, suite, port_bdf_json):
    if suite != "lt_loop" or not port_bdf_json:
        return list(argv or [])
    out = list(argv or [])
    if "--port-bdf-json" not in out:
        out.extend(["--port-bdf-json", str(port_bdf_json)])
    return out


def _append_uart_map(argv, suite, uart_map_json):
    if suite != "lt_loop" or not uart_map_json:
        return list(argv or [])
    out = list(argv or [])
    if "--uart-map-json" not in out and not any(str(a).startswith("--uart-map-json=") for a in out):
        out.extend(["--uart-map-json", str(uart_map_json)])
    return out


def _stop_remote_suite(ssh, pidfile, logger=None):
    """Stop the this-run remote process group recorded in ``pidfile``."""
    if not pidfile:
        return False
    script = (
        "pid=$(cat %s 2>/dev/null || true); "
        "[ -n \"$pid\" ] || exit 1; "
        "kill -TERM -\"$pid\" 2>/dev/null || kill -TERM \"$pid\" 2>/dev/null || true; "
        "sleep 2; "
        "kill -KILL -\"$pid\" 2>/dev/null || kill -KILL \"$pid\" 2>/dev/null || true"
        % shlex.quote(pidfile)
    )
    try:
        proc = control_command(ssh + [script], label="停止超时 LT 负载", timeout=30, check=False)
    except (OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
        if logger:
            logger.error("stop remote suite failed: %s", exc)
        return False
    return proc.returncode == 0


def _stream_ssh(cmd, timeout, console_fp):
    """从启动计时；静默、半行输出和已关闭 stdout 的进程都受同一截止时间约束。"""
    def emit(text):
        print(text, end="", flush=True)
        if console_fp is not None:
            console_fp.write(text)
            console_fp.flush()
    return stream_command(cmd, timeout, emit)


def _run_one_remote(
    ssh, remote_dir, suite, extra_argv, diag_home, run_timeout, logger,
    console_log_path=None, port_bdf_json=None, remote_log_root=None,
    companion_mode="auto", host="", inventory="",
    uart_map_json=None, switch_inventory_json=None,
):
    info = SUITES[suite]
    local_suite = os.path.basename(info["cwd"])
    argv, _home, _bin = _build_argv(info, extra_argv, diag_home)
    argv = _append_port_bdf(argv, suite, port_bdf_json)
    argv = _append_uart_map(argv, suite, uart_map_json)
    # 套件在 --log-dir 下再建一层 session；拉回整个 remote_log_root 即当次树
    if remote_log_root:
        if "--log-dir" not in list(argv or []):
            argv = list(argv or []) + ["--log-dir", str(remote_log_root)]
    env_prefix, _ = _remote_env_prefix(remote_dir, diag_home)
    if switch_inventory_json:
        env_prefix += " SWITCH_INVENTORY_JSON=%s" % shlex.quote(str(switch_inventory_json))
    remote_cwd = "%s/%s" % (remote_dir, local_suite)
    gpu_cmd = "%s python3 -u %s %s" % (
        env_prefix,
        shlex.quote(info["script"]),
        " ".join(shlex.quote(a) for a in argv),
    )
    from lt_stress.companion_stress import GPU_SUITES
    if suite in GPU_SUITES and remote_log_root:
        from lt_stress.companion_stress import companion_dir_for
        companion_dir = companion_dir_for(remote_log_root, suite)
        from comm.switch_endpoints import workflow_switchinfo_path
        switchinfo = ("%s/switchinfo_std.json" % remote_dir.rstrip("/")
                      if workflow_switchinfo_path() else "")
        remote_inventory = ""
        if inventory:
            leaf = "dut_resources.json" if str(inventory).endswith(".json") else "dut_resources.yaml"
            remote_inventory = "%s/%s" % (remote_dir.rstrip("/"), leaf)
        remote_cmd = (
            "cd %s && chmod +x %s/net_perf/perf_test.sh %s/net_perf/net_perf_test.sh "
            "%s/net_perf/ib_perf_test.sh && mkdir -p %s && "
            "%s python3 -u %s/lt_stress/companion_stress.py "
            "--suite %s --suite-argv %s --log-dir %s --repo %s --switchinfo %s "
            "--companion %s --host %s --inventory %s "
            "--cwd %s -- python3 -u %s %s"
            % (
                shlex.quote(remote_cwd),
                shlex.quote(remote_dir),
                shlex.quote(remote_dir),
                shlex.quote(remote_dir),
                shlex.quote(companion_dir),
                env_prefix,
                shlex.quote(remote_dir),
                shlex.quote(suite),
                shlex.quote(json_argv(argv)),
                shlex.quote(companion_dir),
                shlex.quote(remote_dir),
                shlex.quote(switchinfo),
                shlex.quote(companion_mode or "auto"),
                shlex.quote(host or ""),
                shlex.quote(remote_inventory),
                shlex.quote(remote_cwd),
                shlex.quote(info["script"]),
                " ".join(shlex.quote(a) for a in argv),
            )
        )
    else:
        remote_cmd = "cd %s && %s" % (shlex.quote(remote_cwd), gpu_cmd)
    pidfile = ""
    if remote_log_root:
        pidfile = "%s/suite.pid" % remote_log_root.rstrip("/")
        remote_cmd = (
            "setsid bash -lc %s & echo $! > %s; wait $!"
            % (shlex.quote(remote_cmd), shlex.quote(pidfile))
        )
    if logger:
        logger.info("lt_stress remote: %s", remote_cmd)
    console_fp = None
    if console_log_path:
        try:
            os.makedirs(os.path.dirname(console_log_path) or ".", exist_ok=True)
            console_fp = open(console_log_path, "a", encoding="utf-8", errors="replace")
            if logger:
                logger.info("suite console log: %s", console_log_path)
        except OSError as e:
            if logger:
                logger.warning("open console log failed: %s", e)
            console_fp = None
    try:
        timeout_s = max(600, int(run_timeout or 86400))
        if suite in GPU_SUITES:
            from lt_stress.companion_stress import companion_ssh_budget
            timeout_s = max(timeout_s, companion_ssh_budget(suite, argv))
        if logger:
            logger.info("lt_stress ssh budget suite=%s timeout=%ss", suite, timeout_s)
        return _stream_ssh(ssh + [remote_cmd], timeout_s, console_fp)
    except subprocess.TimeoutExpired:
        stopped = _stop_remote_suite(ssh, pidfile, logger) if pidfile else False
        if logger:
            if stopped:
                logger.error("LT 套件超时 (%s)：已停止 DUT 上的当次负载", suite)
            else:
                logger.error("LT 套件超时 (%s)：本地 SSH 已结束，DUT 负载状态未确认", suite)
        return 124
    finally:
        if console_fp is not None:
            console_fp.close()


def json_argv(argv) -> str:
    import json
    return json.dumps(list(argv or []), ensure_ascii=False)


def _local_suite_log_root(argv, suite, log_dir):
    """Point a local suite at this-run directory under the entry log dir.

    An explicit ``--log-dir`` is kept. Otherwise the suite would write
    ``./logs`` and the entry would judge only the exit code.
    """
    if not log_dir:
        return None, list(argv or [])
    argv = list(argv or [])
    for i, token in enumerate(argv):
        text = str(token)
        if text == "--log-dir" and i + 1 < len(argv):
            return str(argv[i + 1]), argv
        if text.startswith("--log-dir="):
            return text.split("=", 1)[1], argv
    import shutil
    root = os.path.join(log_dir, "%s_%s" % (suite, _run_stamp()))
    if os.path.isdir(root):
        shutil.rmtree(root)
    os.makedirs(root, exist_ok=True)
    argv.extend(["--log-dir", root])
    return root, argv


def run_local(suite: str, extra_argv=None, logger=None, env=None, port_bdf_json=None, log_dir=None,
              companion_mode="auto", host="", inventory="", uart_map_json=None,
              run_timeout=86400) -> int:
    info = SUITES.get(suite)
    if not info:
        raise ValueError("unknown suite %r (allow: %s)" % (suite, ", ".join(SUITES)))
    cwd = info["cwd"]
    script = os.path.join(cwd, info["script"])
    if not os.path.isfile(script):
        raise FileNotFoundError(script)
    cmd = [sys.executable, "-u", script]
    argv = list(info["default_args"])
    if extra_argv:
        argv.extend(list(extra_argv))
    argv = _append_port_bdf(argv, suite, port_bdf_json)
    argv = _append_uart_map(argv, suite, uart_map_json or (env or {}).get("UART_MAP_JSON"))
    result_root, argv = _local_suite_log_root(argv, suite, log_dir)
    cmd.extend(argv)
    if logger:
        logger.info("lt_stress local %s: %s", suite, " ".join(cmd))
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    run_env["PYTHONUNBUFFERED"] = "1"
    # Prefer project root so `import lt_stress.diag_resolve` works locally
    pp = run_env.get("PYTHONPATH", "")
    run_env["PYTHONPATH"] = REBOOT_ROOT + ((":" + pp) if pp else "")
    from lt_stress.companion_stress import GPU_SUITES, run_gpu_with_companions
    from comm.switch_endpoints import workflow_switchinfo_path

    if suite in GPU_SUITES:
        from lt_stress.companion_stress import companion_dir_for
        companion_dir = companion_dir_for(log_dir or cwd, suite)
        rc = run_gpu_with_companions(
            cmd, suite=suite, suite_argv=argv, log_dir=companion_dir,
            repo_root=REBOOT_ROOT, switchinfo=workflow_switchinfo_path(),
            cwd=cwd, env=run_env, logger=logger,
            mode=companion_mode, host=host, inventory=inventory,
        )
    else:
        from comm.proc_timeout import run_bounded
        rc = run_bounded(cmd, max(600, int(run_timeout or 86400)), cwd=cwd, env=run_env, check=False)
        if rc == 124 and logger:
            logger.error("lt_stress local %s timed out after %ss", suite, run_timeout or 86400)
    if result_root and suite_result_failed(result_root):
        if logger:
            logger.error("suite %s this-run RESULT.txt missing or failed", suite)
        if int(rc or 0) == 0:
            rc = 1
    return rc


def resolve_inventory_path(explicit=""):
    from comm.dut_resources import inventory_candidates
    explicit = str(explicit or "").strip()
    if explicit:
        if not os.path.isfile(explicit):
            raise FileNotFoundError("指定的 DUT 资源清单不存在: %s" % explicit)
        return explicit
    for path in inventory_candidates():
        if os.path.isfile(path):
            return path
    return ""


def _upload_dut_resources(host, username, password, remote_dir, inventory="", logger=None):
    path = resolve_inventory_path(inventory)
    if not path:
        return ""
    leaf = "dut_resources.json" if path.endswith(".json") else "dut_resources.yaml"
    remote = "%s/%s" % (remote_dir.rstrip("/"), leaf)
    _scp(host, username, password, path, remote)
    if logger:
        logger.info("uploaded DUT resource inventory: %s", remote)
    return path


def _upload_workflow_switchinfo(host, username, password, remote_dir, logger=None):
    from comm.switch_endpoints import workflow_switchinfo_path

    path = workflow_switchinfo_path()
    if not path:
        return
    remote = "%s/switchinfo_std.json" % remote_dir.rstrip("/")
    _scp(host, username, password, path, remote)
    if logger:
        logger.info("uploaded switchinfo for companion stress: %s", remote)


def run_remote(
    logger, host, username, password, suite, remote_dir="/home/lt_stress",
    extra_argv=None, run_timeout=86400, diag_home=None, pull_to=None,
    port_bdf_json=None, uart_map_json=None, switch_inventory_json=None,
):
    """Upload one suite (+ shared helpers) and run on DUT."""
    return run_remote_many(
        logger, host, username, password, [suite],
        remote_dir=remote_dir, extra_argv=extra_argv,
        run_timeout=run_timeout, diag_home=diag_home, pull_to=pull_to,
        port_bdf_json=port_bdf_json,
        uart_map_json=uart_map_json,
        switch_inventory_json=switch_inventory_json,
    )[0][1]


def run_remote_many(
    logger, host, username, password, suites,
    remote_dir="/home/lt_stress", extra_argv=None,
    run_timeout=86400, diag_home=None, pull_to=None,
    port_bdf_json=None, companion_mode="auto", inventory="", evidence=None,
    uart_map_json=None, switch_inventory_json=None,
):
    """Upload all suites once, then run each. Returns list of (suite, rc).

    If pull_to is set, after each suite:
      - stream remote stdout into pull_to/<suite>_console.log
      - pull this-run ``<suite>/logs/<suite>_<stamp>/`` (no mtime newest)
    """
    names = list(suites)
    for n in names:
        if n not in SUITES:
            raise ValueError("unknown suite %r" % n)
    remote_dir = (remote_dir or "/home/lt_stress").rstrip("/")
    ssh = _ssh_base(host, username, password)
    control_command(ssh + ["mkdir -p %s" % shlex.quote(remote_dir)], label="创建 LT 目录", check=False)

    _upload_suites(ssh, remote_dir, names, logger=logger)
    try:
        _upload_shared(ssh, remote_dir, logger=logger)
    except Exception as e:
        if logger:
            logger.warning("shared upload failed (tool short-names may not resolve): %s", e)

    # 控制器本地 crosslink.json → DUT（与 gpu_perf / switch_stress 同口径）
    extra_argv = _prepare_remote_crosslink_argv(
        host, username, password, remote_dir, extra_argv, logger=logger,
    )
    _upload_workflow_switchinfo(host, username, password, remote_dir, logger=logger)
    uploaded_inventory = ""
    if str(companion_mode or "auto") == "require":
        try:
            uploaded_inventory = _upload_dut_resources(
                host, username, password, remote_dir, inventory=inventory, logger=logger,
            )
        except Exception as exc:
            if logger:
                logger.error("companion inventory: %s", exc)
            if evidence is not None:
                for name in names:
                    evidence.append({"suite": name, "rc": 2, "companion_dir": ""})
            return [(name, 2) for name in names]
        if not uploaded_inventory:
            if logger:
                logger.error("companion inventory: 缺少 DUT 资源清单")
            if evidence is not None:
                for name in names:
                    evidence.append({"suite": name, "rc": 2, "companion_dir": ""})
            return [(name, 2) for name in names]

    if not diag_home:
        diag_home = _probe_diag_home(ssh)
        if diag_home and logger:
            logger.info("auto diag_home on DUT: %s", diag_home)
    diag_home = normalize_diag_home(diag_home or "")

    if pull_to:
        os.makedirs(pull_to, exist_ok=True)

    results = []
    for name in names:
        if logger:
            logger.info("==== suite %s (remote) ====", name)
        console_path = None
        remote_log_root = None
        local_suite = os.path.basename(SUITES[name]["cwd"])
        stamp = _run_stamp()
        host_tag = (
            str(host).replace(":", "_").replace("/", "_").strip()
            if host else ""
        )
        # Contract: <feature>_<ip>_<stamp> (aligned with controller / flashfw)
        if host_tag:
            leaf = "%s_%s_%s" % (name, host_tag, stamp)
        else:
            leaf = "%s_%s" % (name, stamp)
        remote_log_root = "%s/%s/logs/%s" % (remote_dir, local_suite, leaf)
        control_command(
            ssh + [
                "rm -rf %s && mkdir -p %s"
                % (shlex.quote(remote_log_root), shlex.quote(remote_log_root))
            ],
            label="准备 LT 当次日志目录", check=False,
        )
        if logger:
            logger.info("lt_stress remote_log_root=%s", remote_log_root)
        if pull_to:
            console_path = os.path.join(pull_to, "%s_console.log" % name)
        rc = _run_one_remote(
            ssh, remote_dir, name, extra_argv, diag_home, run_timeout, logger,
            console_log_path=console_path, port_bdf_json=port_bdf_json,
            remote_log_root=remote_log_root,
            companion_mode=companion_mode, host=host,
            inventory=uploaded_inventory,
            uart_map_json=uart_map_json,
            switch_inventory_json=switch_inventory_json,
        )
        results.append((name, rc))
        if logger:
            logger.info("suite %s finished rc=%s", name, rc)
        pulled = None
        if pull_to:
            pulled = _pull_suite_session_logs(
                ssh, remote_dir, name, pull_to, logger=logger,
                remote_log_root=remote_log_root,
            )
            if not pulled:
                if logger:
                    logger.error(
                        "suite %s this-run log pull failed; not PASS",
                        name,
                    )
                if int(rc or 0) == 0:
                    rc = 1
                results[-1] = (name, rc)
            elif suite_result_failed(pulled):
                if logger:
                    logger.error(
                        "suite %s this-run RESULT.txt missing or failed",
                        name,
                    )
                if int(rc or 0) == 0:
                    rc = 1
                results[-1] = (name, rc)
        if evidence is not None:
            from lt_stress.companion_stress import companion_dir_for
            local_root = pulled or ""
            evidence.append({
                "suite": name,
                "rc": rc,
                "companion_dir": companion_dir_for(local_root, name) if local_root else "",
            })
    return results
