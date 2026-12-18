"""CLI: lane_margin_main."""
import os
import sys

import click

from comm.cli_options import lane_margin_cli
from comm.entry_support import _emit_final_verdict, _ensure_host, _prepare_tool
from comm.logger import get_log_dir, resolve_run_log_dirs, run_stamp, setup_logger


def register(cli):
    @cli.command("lane_margin_main")
    @lane_margin_cli()
    def lane_margin_main(
        host, username, password, tool, local, timeout, count, output,
        parallel, stid, port,
    ):
        """独立跑 PCIe lane margin（工程内 comm/lane_margin_test.py）。

        ``--tool`` 与 reboot/flashfw 相同；远端会先上传/解压该 diagnostics，
        再固定用 ``/home/<pkg>/diagnostics``，不自动挑选其它版本。
        ``--count`` 指定重复次数（默认 1；>1 时子目录 ``iter_N/``）。
        """
        from comm.lane_margin_test import main as lm_main
        from stress.reboottest.remote_checks import resolve_diag_bin
        from stress.reboottest.runner import prepare_host_support_files

        ts = run_stamp()
        host_tag = ""
        if not local and host:
            host_tag = str(host).replace(":", "_").replace("/", "_")
        sub = (
            "lane_margin_%s_%s" % (host_tag, ts)
            if host_tag
            else "lane_margin_%s" % ts
        )
        _log_dir, _sub = resolve_run_log_dirs("lane_margin", sub)
        run_dir = os.path.join(_log_dir, _sub)
        os.makedirs(run_dir, exist_ok=True)
        logger = setup_logger(log_name="lane_margin", sub_dir=_sub, log_dir=_log_dir)
        tool_name, diag_zip = _prepare_tool(logger, tool)

        # 单一当次目录：入口与采集脚本共用，禁止再生成 run_<ip>_%Y%m%d_%H%M%S。
        out_dir = os.path.abspath(os.path.expanduser(output)) if output else run_dir

        argv = ["--output", out_dir]
        if local:
            argv.append("--local")
            # Local DUT: resolve package name → /home/<pkg>/diagnostics
            diag_path = resolve_diag_bin(tool_name) if tool_name else ""
            if not diag_path:
                logger.error("cannot resolve --tool=%r to diagnostics binary", tool)
                _emit_final_verdict(
                    logger, "lane_margin_main", False,
                    lines=["error: diagnostics not found for --tool"],
                    exit_code=1,
                )
                sys.exit(1)
            argv.extend(["--diagnostics", diag_path])
            logger.info("lane_margin_main local diagnostics=%s", diag_path)
        else:
            _ensure_host(host, username, password)
            argv.extend([
                "--host", str(host),
                "--user", str(username),
                "--password", str(password),
            ])
            # Absolute DUT binary: use as-is; else upload zip like reboot init.
            if (
                str(tool_name).startswith("/")
                and str(tool_name).rstrip("/").endswith("diagnostics")
            ):
                diag_path = tool_name
                logger.info("lane_margin_main use DUT diagnostics=%s", diag_path)
            else:
                try:
                    pkg = prepare_host_support_files(
                        logger, host, username, password, tool_name, diag_zip=diag_zip,
                    )
                except Exception as e:
                    logger.error("prepare diagnostics on DUT failed: %s", e)
                    _emit_final_verdict(
                        logger, "lane_margin_main", False,
                        lines=["host: %s" % host, "error: %s" % e],
                        exit_code=1, host=host,
                    )
                    sys.exit(1)
                diag_path = resolve_diag_bin(pkg)
                logger.info(
                    "lane_margin_main uploaded tool=%s -> %s", tool_name, diag_path,
                )
            argv.extend(["--diagnostics", str(diag_path)])

        if timeout is not None:
            argv.extend(["--timeout", str(int(timeout))])
        try:
            n = int(count) if count is not None else 1
        except (TypeError, ValueError):
            n = 1
        if n < 1:
            n = 1
        argv.extend(["--count", str(n)])
        if parallel is True:
            argv.append("--parallel")
        elif parallel is False:
            argv.append("--no-parallel")
        # parallel is None → DUT 按串口/带内自动选默认
        if stid is not None:
            argv.extend(["--stid", str(int(stid))])
        if port is not None:
            argv.extend(["--port", str(int(port))])
        try:
            from comm.port_bdf_snapshot import find_port_bdf_for_reuse
            snap = find_port_bdf_for_reuse(os.path.join(out_dir, "port_bdf.json"))
        except Exception:
            snap = None
        if snap:
            argv.extend(["--port-bdf-json", snap])
            logger.info("lane margin reuses port↔bdf %s", snap)
        try:
            from comm.uart_map_snapshot import find_uart_map_for_reuse
            uart_snap = find_uart_map_for_reuse(os.path.join(out_dir, "uart_map.json"))
        except Exception:
            uart_snap = None
        if uart_snap:
            argv.extend(["--uart-map-json", uart_snap])
            logger.info("lane margin reuses uart_map %s", uart_snap)

        logger.info("lane_margin_main run_dir=%s count=%s", out_dir, n)
        try:
            rc = int(lm_main(argv) or 0)
        except SystemExit as e:
            rc = int(e.code) if e.code is not None else 0
        except Exception as e:
            logger.error("lane_margin_main failed: %s", e)
            rc = 2

        # lm_main 可能清掉同名 logger handlers；重新挂到当次目录再写 verdict。
        logger = setup_logger(log_name="lane_margin", sub_dir=_sub, log_dir=_log_dir)
        summary_path = os.path.join(out_dir, "summary.json")
        console_path = os.path.join(out_dir, "console_result.txt")
        overview = ""
        rounds_line = "count: %s" % n
        if os.path.isfile(summary_path):
            try:
                import json
                with open(summary_path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                overview = (
                    (data.get("overview") or {}).get("result")
                    or data.get("result")
                    or ""
                )
                rounds = data.get("rounds")
                if isinstance(rounds, list) and rounds:
                    ok = sum(1 for r in rounds if int(r.get("rc") or 0) == 0)
                    rounds_line = "count: %s  rounds_pass: %s/%s" % (n, ok, len(rounds))
            except Exception:
                overview = ""
        passed = rc == 0
        _emit_final_verdict(
            logger, "lane_margin_main", passed,
            lines=[
                "host: %s" % (host or "local"),
                rounds_line,
                "rc: %s" % rc,
                "summary: %s" % (overview or "n/a"),
                "log: %s" % (get_log_dir(logger) or out_dir),
                "console: %s" % (console_path if os.path.isfile(console_path) else "n/a"),
            ],
            exit_code=rc,
            host=host,
            artifacts={
                "run_dir": out_dir,
                "summary": summary_path if os.path.isfile(summary_path) else "",
                "console": console_path if os.path.isfile(console_path) else "",
            },
        )
        sys.exit(0 if passed else (rc or 1))
