#!/usr/bin/env python3
"""Run embedded lt_stress suites locally or on DUT."""
from __future__ import annotations

import codecs
import io
import locale
import os
import selectors
import shlex
import subprocess
import sys
import time

from lt_stress.diag_resolve import diag_env_exports, normalize_diag_home

# Shared sshpass/scp + run-stamp plumbing (comm/remote_run.py).
from comm.remote_run import (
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
            "入口默认还会带上: --config lt_loop_config.json --auto-devices --min-auto-dsp 1"
        ),
    },
    "mixed_stress": {
        "all_order": 2,
        "cwd": os.path.join(HERE, "mixed_stress"),
        "script": "gpu_mixed_stress_auto.py",
        # 默认跟配置走（含 burn）；要关 burn 请显式 --no-burn
        "default_args": ["--config", "mixed_stress_config.json", "--no-iperf"],
        "pass_diagnostics_cli": False,
        # Light help via argparse builder (avoid importing heavy ms_runners)
        "help_parser": ("core.ms_types", "_build_parser"),
        "help_hint": (
            "以下为全部可透传参数，写在命令末尾或 workflow 的 extra 里。\n"
            "入口默认还会带上: --config mixed_stress_config.json --no-iperf\n"
            "正常 scenario（无杀进程，默认会跑 burn）。--no-burn 可关掉 burn。\n"
            "杀进程变体: --suite mixed_stress_kill；两者串行: --suite mixed_stress_all"
        ),
    },
    "mixed_stress_kill": {
        "cwd": os.path.join(HERE, "mixed_stress"),
        "script": "gpu_mixed_stress_auto.py",
        # kill 配置自带 kill_in_scenario / no_burn；仍加 --no-iperf 与正常项一致
        "default_args": [
            "--config", "mixed_stress_config_kill.json",
            "--no-iperf",
        ],
        "pass_diagnostics_cli": False,
        "help_parser": ("core.ms_types", "_build_parser"),
        "help_hint": (
            "以下为全部可透传参数，写在命令末尾或 workflow 的 extra 里。\n"
            "入口默认还会带上: --config mixed_stress_config_kill.json --no-iperf\n"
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
}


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
        mod_name, attr = parser_spec
        cwd = info["cwd"]
        # Each suite has its own top-level package name (both mixed and multi use
        # ``core``). Drop the previous one before importing, or the second --help
        # still shows the first suite's module.
        import importlib
        prefix = mod_name.split(".")[0]
        old_path = list(sys.path)
        for key in list(sys.modules):
            if key == prefix or key.startswith(prefix + "."):
                sys.modules.pop(key, None)
        try:
            if cwd not in sys.path:
                sys.path.insert(0, cwd)
            mod = importlib.import_module(mod_name)
            builder = getattr(mod, attr)
            parser = builder()
            parser.prog = info["script"]
            lines.append("")
            lines.append(parser.format_help().rstrip())
        except Exception as e:
            lines.append("(无法加载 argparse 帮助: %s)" % e)
            lines.append("请直接执行: python3 %s --help" % script)
        finally:
            sys.path[:] = old_path
            for key in list(sys.modules):
                if key == prefix or key.startswith(prefix + "."):
                    sys.modules.pop(key, None)
    else:
        lines.append("请直接执行: python3 %s --help" % script)
    return "\n".join(lines)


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
    tar = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    remote = subprocess.run(
        ssh + ["tar -C %s -xf -" % shlex.quote(remote_dir)],
        stdin=tar.stdout, capture_output=True, check=False,
    )
    if tar.stdout:
        tar.stdout.close()
    tar.wait(timeout=180)
    if remote.returncode != 0:
        raise RuntimeError(
            "upload %s failed: %s" % (label or members, (remote.stderr or b"")[:300])
        )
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
        "lt_stress/__init__.py",
        "lt_stress/diag_resolve.py",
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


def _build_argv(info, extra_argv, diag_home):
    argv = list(info["default_args"])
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
        probe = subprocess.run(
            ssh + ["bash", "-lc", remote],
            capture_output=True, check=False, text=True,
        )
        cand = (probe.stdout or "").strip().splitlines()
        return cand[0].strip() if cand else ""
    probe = subprocess.run(
        ssh + [
            "bash -lc 'for p in /home/diagnostics*/diagnostics "
            "/opt/diagnostics*/diagnostics; do "
            "[ -x \"$p\" ] && dirname \"$p\" && break; done'"
        ],
        capture_output=True, check=False, text=True,
    )
    cand = (probe.stdout or "").strip().splitlines()
    return cand[0].strip() if cand else ""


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
    os.makedirs(dest, exist_ok=True)
    tar = subprocess.Popen(
        ssh + ["tar -C %s -cf - ." % shlex.quote(remote_root)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    local = subprocess.run(
        ["tar", "-C", dest, "-xf", "-"],
        stdin=tar.stdout, capture_output=True, text=True, check=False,
    )
    if tar.stdout:
        tar.stdout.close()
    tar.wait(timeout=600)
    if local.returncode == 0 and any(os.scandir(dest)):
        if logger:
            logger.info("pulled %s logs -> %s (from %s)", suite, dest, remote_root)
        return dest
    if logger:
        logger.warning(
            "pull %s this-run logs failed rc=%s remote=%s stderr=%s",
            suite, local.returncode, remote_root, (local.stderr or "")[:200],
        )
    return None


def _append_port_bdf(argv, suite, port_bdf_json):
    if suite != "lt_loop" or not port_bdf_json:
        return list(argv or [])
    out = list(argv or [])
    if "--port-bdf-json" not in out:
        out.extend(["--port-bdf-json", str(port_bdf_json)])
    return out


def _stream_ssh(cmd, timeout, console_fp):
    """从启动计时；静默、半行输出和已关闭 stdout 的进程都受同一截止时间约束。"""
    deadline = time.monotonic() + timeout
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
        try:
            decoder = io.IncrementalNewlineDecoder(
                codecs.getincrementaldecoder(locale.getpreferredencoding(False))(errors="replace"),
                translate=True,
            )
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0 or not selector.select(left):
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    data = os.read(proc.stdout.fileno(), 65536)
                    text = decoder.decode(data, final=not data)
                    if text:
                        print(text, end="", flush=True)
                        if console_fp is not None:
                            console_fp.write(text)
                            console_fp.flush()
                    if not data:
                        break
            return proc.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            if proc.poll() is None:
                proc.kill()


def _run_one_remote(
    ssh, remote_dir, suite, extra_argv, diag_home, run_timeout, logger,
    console_log_path=None, port_bdf_json=None, remote_log_root=None,
):
    info = SUITES[suite]
    local_suite = os.path.basename(info["cwd"])
    argv, _home, _bin = _build_argv(info, extra_argv, diag_home)
    argv = _append_port_bdf(argv, suite, port_bdf_json)
    # 套件在 --log-dir 下再建一层 session；拉回整个 remote_log_root 即当次树
    if remote_log_root:
        if "--log-dir" not in list(argv or []):
            argv = list(argv or []) + ["--log-dir", str(remote_log_root)]
    env_prefix, _ = _remote_env_prefix(remote_dir, diag_home)
    remote_cwd = "%s/%s" % (remote_dir, local_suite)
    remote_cmd = (
        "cd %s && %s python3 -u %s %s"
        % (
            shlex.quote(remote_cwd),
            env_prefix,
            shlex.quote(info["script"]),
            " ".join(shlex.quote(a) for a in argv),
        )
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
        return _stream_ssh(ssh + [remote_cmd], max(600, int(run_timeout or 86400)), console_fp)
    except subprocess.TimeoutExpired:
        if logger:
            logger.error("LT 套件超时 (%s)：本地 SSH 已结束，DUT 负载状态未确认", suite)
        return 124
    finally:
        if console_fp is not None:
            console_fp.close()


def run_local(suite: str, extra_argv=None, logger=None, env=None, port_bdf_json=None) -> int:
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
    return int(subprocess.run(cmd, cwd=cwd, env=run_env, check=False).returncode)


def run_remote(
    logger, host, username, password, suite, remote_dir="/home/lt_stress",
    extra_argv=None, run_timeout=86400, diag_home=None, pull_to=None,
    port_bdf_json=None,
):
    """Upload one suite (+ shared helpers) and run on DUT."""
    return run_remote_many(
        logger, host, username, password, [suite],
        remote_dir=remote_dir, extra_argv=extra_argv,
        run_timeout=run_timeout, diag_home=diag_home, pull_to=pull_to,
        port_bdf_json=port_bdf_json,
    )[0][1]


def run_remote_many(
    logger, host, username, password, suites,
    remote_dir="/home/lt_stress", extra_argv=None,
    run_timeout=86400, diag_home=None, pull_to=None,
    port_bdf_json=None,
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
    subprocess.run(ssh + ["mkdir -p %s" % shlex.quote(remote_dir)], check=False)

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
        subprocess.run(
            ssh + [
                "rm -rf %s && mkdir -p %s"
                % (shlex.quote(remote_log_root), shlex.quote(remote_log_root))
            ],
            check=False,
        )
        if logger:
            logger.info("lt_stress remote_log_root=%s", remote_log_root)
        if pull_to:
            console_path = os.path.join(pull_to, "%s_console.log" % name)
        rc = _run_one_remote(
            ssh, remote_dir, name, extra_argv, diag_home, run_timeout, logger,
            console_log_path=console_path, port_bdf_json=port_bdf_json,
            remote_log_root=remote_log_root,
        )
        results.append((name, rc))
        if logger:
            logger.info("suite %s finished rc=%s", name, rc)
        if pull_to:
            _pull_suite_session_logs(
                ssh, remote_dir, name, pull_to, logger=logger,
                remote_log_root=remote_log_root,
            )
    return results
