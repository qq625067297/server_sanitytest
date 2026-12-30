"""CLI: lane_margin_main."""
import os
import sys

import click

from comm.cli_options import lane_margin_cli
from comm.entry_support import (
    _emit_failed_result_if_missing, _emit_final_verdict, _ensure_host, _prepare_tool,
)
from comm.logger import get_log_dir, resolve_run_log_dirs, run_stamp, setup_logger


def apply_lane_margin_summary(rc, summary):
    """Fail a zero exit when this-run evidence is missing or not a pass.

    ``SKIP`` stays a pass only when the DUT itself returned 0: no UP port was
    eligible. A missing summary, or any port that is not ``PASS``, fails.
    """
    summary = summary or {}
    overview = (
        (summary.get("overview") or {}).get("result")
        or summary.get("result")
        or ""
    )
    if int(rc or 0) == 0 and str(overview or "").upper() not in ("PASS", "SKIP"):
        rc = 1
    for port in summary.get("ports") or []:
        if isinstance(port, dict) and str(port.get("result") or "").upper() != "PASS":
            if int(rc or 0) == 0:
                rc = 1
            break
    return int(rc or 0), overview


def register(cli):
    @cli.command("lane_margin_main")
    @lane_margin_cli()
    def lane_margin_main(
        host, username, password, tool, local, timeout, count, output,
        parallel, stid, port, crosslink,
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
        from comm.standalone_switchinfo import StandaloneSwitchinfo
        _swinfo = StandaloneSwitchinfo(
            logger, host, username, password, local=local,
        )
        _swinfo_done = False
        _result_emitted = False
        try:
            from comm.run_snapshots import (
                clear_local_leftover_snapshots, clear_remote_leftover_snapshots,
                workflow_run_dir,
            )
            if not workflow_run_dir():
                if local:
                    clear_local_leftover_snapshots(logger)
                elif host and username and password is not None:
                    clear_remote_leftover_snapshots(logger, host, username, password)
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

            from comm.crosslink_fun import ensure_fabric_before_lane_margin
            try:
                ensure_fabric_before_lane_margin(
                    logger, diag_path, crosslink,
                    local=bool(local),
                    host=host, username=username, password=password,
                )
            except Exception as e:
                logger.error("lane margin fabric check failed: %s", e)
                _emit_final_verdict(
                    logger, "lane_margin_main", False,
                    lines=["host: %s" % (host or "local"), "error: %s" % e],
                    exit_code=1, host=host,
                )
                sys.exit(1)
            argv.extend(["--crosslink", str(crosslink or "auto").strip() or "auto"])

            # fabric 会改变拓扑。单跑的测试前 switchinfo 放在 fabric 就绪之后。
            _swinfo.start()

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
            # lm 口表用当次 port all，不传 port_bdf（避免 init 快照丢掉 crosslink fabric）。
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
            summary = {}
            cases = []
            metrics = {}
            try:
                from comm.lane_margin_report import ensure_lane_margin_summary
                summary = ensure_lane_margin_summary(out_dir) or {}
            except Exception as exc:
                logger.warning("lane margin summary read failed: %s", exc)
                summary = {}
            # 端口和 lane 明细留在 summary.json；result.json 只做入口判定。
            cases = []
            metrics = {}
            if summary:
                overview = (
                    (summary.get("overview") or {}).get("result")
                    or summary.get("result")
                    or ""
                )
                rounds = summary.get("rounds")
                if isinstance(rounds, list) and rounds:
                    ok = sum(1 for r in rounds if int(r.get("rc") or 0) == 0)
                    rounds_line = "count: %s  rounds_pass: %s/%s" % (n, ok, len(rounds))
                ov = summary.get("overview") or {}
                if ov.get("ports_total") is not None:
                    rounds_line += "  ports: %s/%s" % (
                        ov.get("ports_pass"), ov.get("ports_total"),
                    )
                if summary.get("rebuilt_from_raw") or ov.get("rebuilt_from_raw"):
                    rounds_line += "  rebuilt_from_raw"
            summary_path = os.path.join(out_dir, "summary.json")
            console_path = os.path.join(out_dir, "console_result.txt")
            _post = _swinfo.finish()
            _swinfo_done = True
            if _post and rc == 0:
                rc = _post
            rc, overview = apply_lane_margin_summary(rc, summary)
            skipped = rc == 0 and str(overview or "").upper() == "SKIP"
            passed = rc == 0 and not skipped
            fail_lines = []
            for port in summary.get("ports") or []:
                if not isinstance(port, dict) or port.get("result") == "PASS":
                    continue
                fail_lines.append(
                    "%s %s stn%s port%s %s"
                    % (
                        port.get("board") or "sw",
                        port.get("type") or "",
                        port.get("stn"),
                        port.get("port"),
                        port.get("result") or "FAIL",
                    )
                )
            artifact_paths = []
            for path in (summary_path, console_path, os.path.join(out_dir, "raw")):
                if path and os.path.exists(path):
                    artifact_paths.append(path)
            _emit_final_verdict(
                logger, "lane_margin_main", passed,
                lines=[
                    "host: %s" % (host or "local"),
                    rounds_line,
                    "rc: %s" % rc,
                    "summary: %s" % (overview or "n/a"),
                    "summary_file: %s" % (summary_path if os.path.isfile(summary_path) else "n/a"),
                    "log: %s" % (get_log_dir(logger) or out_dir),
                    "console: %s" % (console_path if os.path.isfile(console_path) else "n/a"),
                ],
                extras=fail_lines[:20] or None,
                exit_code=rc,
                host=host,
                metrics=metrics or None,
                cases=cases or None,
                artifacts=artifact_paths or None,
                skipped=skipped,
            )
            _result_emitted = True
            sys.exit(0 if passed else (rc or 1))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
            if not _result_emitted:
                _emit_failed_result_if_missing(
                    logger, "lane_margin_main", code,
                    lines=["lane_margin_main failed before FINAL RESULT"],
                )
            raise
        except Exception as exc:
            if not _result_emitted:
                logger.error("lane_margin_main failed before FINAL RESULT: %s", exc)
                _emit_failed_result_if_missing(
                    logger, "lane_margin_main", 1,
                    lines=["lane_margin_main failed before FINAL RESULT: %s" % exc],
                )
            raise
        finally:
            if not _swinfo_done:
                _swinfo.finish()
