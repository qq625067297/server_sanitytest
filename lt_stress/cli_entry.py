"""CLI: lt_stress_main."""
import datetime
import os
import sys
import click

from comm.cli_options import lt_stress_cli
from comm.entry_support import LOGS_ROOT, _emit_final_verdict, _ensure_host, _prepare_tool
from comm.logger import get_log_dir, resolve_run_log_dirs, setup_logger

def _workflow_port_bdf(logger):
    from comm.port_bdf_snapshot import find_port_bdf_for_reuse
    path = find_port_bdf_for_reuse()
    if path and logger:
        logger.info("lt_loop will reuse port↔bdf %s", path)
    return path


def _workflow_uart_map(logger):
    from comm.uart_map_snapshot import find_uart_map_for_reuse
    path = find_uart_map_for_reuse()
    if path and logger:
        logger.info("lt_loop will reuse uart_map %s", path)
    return path


def _push_workflow_port_bdf(logger, host, username, password):
    """Put the workflow snapshot on the DUT. Return the remote path, or None."""
    src = _workflow_port_bdf(logger)
    if not src:
        return None
    from comm.ssh_ops import remotecp
    remote = "/home/port_bdf.json"
    rc = remotecp(
        src, remote, logger, action="put",
        ip=host, username=username, password=password,
    )
    if rc != 0:
        logger.warning("upload port_bdf.json failed rc=%s; lt_loop will rebuild", rc)
        return None
    return remote


def _push_workflow_uart_map(logger, host, username, password):
    """Put uart_map.json on the DUT so lt_loop skips a second UART probe."""
    src = _workflow_uart_map(logger)
    if not src:
        return None
    from comm.ssh_ops import remotecp
    remote = "/home/uart_map.json"
    rc = remotecp(
        src, remote, logger, action="put",
        ip=host, username=username, password=password,
    )
    if rc != 0:
        logger.warning("upload uart_map.json failed rc=%s; lt_loop will re-probe", rc)
        return None
    return remote


def _workflow_inventory(logger):
    from comm.switch_inventory_snapshot import find_inventory_for_reuse
    path = find_inventory_for_reuse()
    if path and logger:
        logger.info("lt_loop will reuse switch inventory %s", path)
    return path


def _push_workflow_inventory(logger, host, username, password):
    """Put switch_inventory.json on the DUT so lt_loop skips a second --list."""
    src = _workflow_inventory(logger)
    if not src:
        return None
    from comm.ssh_ops import remotecp
    remote = "/home/switch_inventory.json"
    rc = remotecp(
        src, remote, logger, action="put",
        ip=host, username=username, password=password,
    )
    if rc != 0:
        logger.warning("upload switch_inventory.json failed rc=%s; lt_loop will --list", rc)
        return None
    return remote


def register(cli):
    class _LtStressCommand(click.Command):
        """Append suite passthrough help without subprocess(script --help).

        Subprocess can hang on heavy imports; Click buffers help until format_help
        returns, so the terminal looks like --help produced nothing.
        """

        @staticmethod
        def _suite_from_argv():
            """Only honor an explicit --suite on argv (ignore Click default lt_loop)."""
            argv = list(sys.argv)
            for i, a in enumerate(argv):
                if a == "--suite" and i + 1 < len(argv):
                    return argv[i + 1].strip().lower()
                if a.startswith("--suite="):
                    return a.split("=", 1)[1].strip().lower()
            return None

        def format_help(self, ctx, formatter):
            from lt_stress.remote_runner import SUITES

            super().format_help(ctx, formatter)

            formatter.write_paragraph()
            formatter.write(
                "透传说明：入口只解析 --suite/--tool/--local/--remote-dir/--extra；\n"
                "其余参数原样交给套件。集合：--suite all 或 lt_loop,mixed_stress。\n"
                "查看某套件参数（必须带 --suite，否则只显示入口帮助）:\n"
                + "".join(f"  python3 sanitytest.py lt_stress_main --suite {name} --help\n"
                          for name in SUITES)
            )

            suite = self._suite_from_argv()
            if not suite:
                formatter.write(
                    "\n未在命令行写 --suite，不展开套件 options。"
                    "请加：--suite mixed_stress --help\n"
                )
                return

            try:
                from lt_stress.remote_runner import parse_suites, suite_help_text
                show = parse_suites(suite)
            except Exception as e:
                formatter.write("\n无法解析 --suite %r: %s\n" % (suite, e))
                return

            for name in show:
                formatter.write("\n" + "=" * 72 + "\n")
                try:
                    body = suite_help_text(name)
                except Exception as e:
                    body = "无法生成 %s 帮助: %s" % (name, e)
                for line in body.splitlines():
                    formatter.write(line + "\n")
                formatter.write("=" * 72 + "\n")


    @cli.command(
        "lt_stress_main",
        cls=_LtStressCommand,
        context_settings={
            "ignore_unknown_options": True,
            "allow_extra_args": True,
        },
    )
    @lt_stress_cli()
    @click.pass_context
    def lt_stress_main(ctx, host, username, password, suite, tool, local, remote_dir, crosslink, extra):
        """LT / mixed / multi 压测（工程内 lt_stress/，源自 lt_loop_mix_stress/stress）。

        ``--tool`` 只负责 diagnostics，经 tool_resolve → DIAG_HOME，不必再透传路径给套件。
        ``--crosslink``（auto / json / 六整数）会注入套件透传参数（mixed / multi）。

        推荐把 HOST/USER/PASS 写在套件透传参数之前（避免 Click 把 --duration 等当成 HOST）::

            lt_stress_main HOST USER PASS --suite mixed_stress --duration 300
            lt_stress_main --suite mixed_stress HOST USER PASS --duration 300

        集合（顺序跑，一次汇总）::

            lt_stress_main HOST USER PASS --suite all
            lt_stress_main HOST USER PASS --suite mixed_stress_all --duration 300
            # mixed_stress_all = 正常 scenario → 杀进程 scenario 串行

        工程级串行（flash/reboot/perf/stress）请用::

            sanitytest.py run --job comm/config/workflow_sanitytest.yaml

        查看套件全部可透传参数::

            lt_stress_main --suite mixed_stress --help
        """
        import shlex
        from stress.reboottest.remote_checks import resolve_diag_bin
        from stress.reboottest.runner import prepare_host_support_files
        from lt_stress.remote_runner import (
            run_local, run_remote_many, parse_suites,
            recover_host_and_passthrough, suites_share_script,
        )
        from comm.tool_resolve import resolve_diagnostics, ToolResolveError

        try:
            suites = parse_suites(suite)
        except ValueError as e:
            raise click.UsageError(str(e))

        # Click ignore_unknown_options can steal HOST when suite flags precede credentials:
        #   … --duration 300 192.168.10.175 root 1  →  host='--duration'
        raw_extras = []
        if extra:
            raw_extras.extend(shlex.split(extra))
        if ctx.args:
            raw_extras.extend(list(ctx.args))
        host, username, password, recovered = recover_host_and_passthrough(
            host, username, password, raw_extras,
        )
        if host is not None and str(host).startswith("-"):
            raise click.UsageError(
                "无法解析 HOST（当前为 %r）。请把账号写在套件参数前，例如:\n"
                "  python3 sanitytest.py lt_stress_main HOST USER PASS "
                "--suite mixed_stress --duration 300\n"
                "或:\n"
                "  python3 sanitytest.py lt_stress_main --suite mixed_stress "
                "HOST USER PASS --duration 300"
                % (host,)
            )

        from comm.logger import run_stamp

        ts = run_stamp()
        tag = suites[0] if len(suites) == 1 else "collection"
        host_tag = ""
        if host and not str(host).startswith("-"):
            host_tag = str(host).replace(":", "_").replace("/", "_")
        # 与 reboot/lane_margin/flash 一致：目录名带 DUT IP
        sub = (
            "lt_stress_%s_%s_%s" % (tag, host_tag, ts)
            if host_tag
            else "lt_stress_%s_%s" % (tag, ts)
        )
        _log_dir, _sub = resolve_run_log_dirs("lt_stress", sub)
        logger = setup_logger(log_name="lt_stress", sub_dir=_sub, log_dir=_log_dir)
        logger.info("lt_stress suites=%s", ",".join(suites))
        if raw_extras != list(recovered):
            logger.info(
                "recovered credentials host=%s user=%s; passthrough=%s",
                host, username, " ".join(recovered) if recovered else "(none)",
            )

        diag_home = ""
        tool_text = str(tool or "").strip()
        logger.info("diagnostics tool request (CLI/--job/lab_config): %s", tool_text or "(empty)")
        try:
            rr = resolve_diagnostics(tool_text, do_smoke=False)
            diag_home = rr.path
            logger.info("tool_resolve diagnostics -> %s (source=%s)", diag_home, rr.source)
        except ToolResolveError as e:
            # DUT absolute --tool often missing on controller; remote path uses it as-is.
            logger.info(
                "tool_resolve miss on controller (%s); will honor --tool/lab_config via upload or DUT path",
                e,
            )

        extra_argv = list(recovered) if recovered else []
        # workflow / CLI --crosslink → 套件透传（避免 flat 字段被 Click 丢弃）
        # lt_loop 的 argparse 不接受 --crosslink，注入会导致该套件直接退出。
        xl = str(crosslink or "").strip()
        crosslink_suites = {"mixed_stress", "mixed_stress_kill", "multi_stress"}
        if xl and suites and all(name in crosslink_suites for name in suites):
            has_xl = any(
                t == "--crosslink" or str(t).startswith("--crosslink=")
                for t in extra_argv
            )
            if not has_xl:
                extra_argv = ["--crosslink", xl] + extra_argv
                logger.info("inject --crosslink %s into suite passthrough", xl)
        elif xl:
            logger.info(
                "skip --crosslink %s for suites %s (only mixed/multi accept it)",
                xl, ",".join(suites),
            )
        if len(suites) > 1 and extra_argv and not suites_share_script(suites):
            logger.warning(
                "collection mode: ignore passthrough %s (suites use different scripts; "
                "re-run with a single --suite, or use run --job workflow_sanitytest.yaml)",
                " ".join(extra_argv),
            )
            extra_argv = None
        elif extra_argv:
            logger.info("passthrough suite args: %s", " ".join(extra_argv))
        else:
            extra_argv = None

        results = []

        if local:
            if not diag_home:
                try:
                    tool_name, _zip = _prepare_tool(logger, tool)
                    from gpu_perf.remote_runner import diag_home_from_tool
                    diag_home = diag_home_from_tool(tool_name)
                except Exception:
                    diag_home = ""
            env = {"DIAG_HOME": diag_home} if diag_home else None
            port_bdf_json = _workflow_port_bdf(logger)
            for name in suites:
                logger.info("==== suite %s (local) ====", name)
                rc = run_local(
                    name, extra_argv=extra_argv, logger=logger, env=env,
                    port_bdf_json=port_bdf_json,
                    log_dir=get_log_dir(logger),
                )
                results.append((name, rc))
                logger.info("suite %s finished rc=%s", name, rc)
            host_label = "local"
        else:
            _ensure_host(host, username, password)
            tool_name, diag_zip = _prepare_tool(logger, tool)
            if (
                str(tool_name).startswith("/")
                and str(tool_name).rstrip("/").endswith("diagnostics")
            ):
                diag_home = os.path.dirname(str(tool_name).rstrip("/"))
            else:
                try:
                    pkg = prepare_host_support_files(
                        logger, host, username, password, tool_name, diag_zip=diag_zip,
                    )
                    diag_bin = resolve_diag_bin(pkg)
                    diag_home = os.path.dirname(diag_bin) if diag_bin else ("/home/%s" % pkg)
                except Exception as e:
                    logger.error("prepare diagnostics on DUT failed: %s", e)
                    sys.exit(1)
            logger.info("lt_stress_main suites=%s diag_home=%s", ",".join(suites), diag_home)
            pull_to = get_log_dir(logger) or os.path.join(LOGS_ROOT, "lt_stress")
            port_bdf_json = _push_workflow_port_bdf(logger, host, username, password)
            _push_workflow_uart_map(logger, host, username, password)
            _push_workflow_inventory(logger, host, username, password)
            results = run_remote_many(
                logger, host, username, password, suites,
                remote_dir=remote_dir, extra_argv=extra_argv, diag_home=diag_home,
                pull_to=pull_to, port_bdf_json=port_bdf_json,
            )
            host_label = host

        failed = [(n, rc) for n, rc in results if rc != 0]
        lines = [
            "suites: %s  host: %s" % (",".join(suites), host_label),
            "diag_home: %s" % (diag_home or "(unset)"),
            "log: %s" % (get_log_dir(logger) or ""),
            "  (DUT 过程日志已拉回同目录: <suite>_console.log + <suite>_<session>/)",
        ]
        for name, rc in results:
            lines.append("  %s: %s (rc=%s)" % (name, "PASS" if rc == 0 else "FAIL", rc))
        _emit_final_verdict(
            logger, "lt_stress_main", not failed,
            lines=lines,
            host=None if host_label == "local" else host_label,
        )
        sys.exit(0 if not failed else (failed[0][1] or 1))
