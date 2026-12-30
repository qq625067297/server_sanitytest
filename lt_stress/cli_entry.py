"""CLI: lt_stress_main."""
import datetime
import os
import sys
import click

from comm.cli_options import lt_stress_cli
from comm.entry_support import (
    LOGS_ROOT, _emit_failed_result_if_missing, _emit_final_verdict,
    _ensure_host, _prepare_tool,
)
from comm.logger import get_log_dir, resolve_run_log_dirs, setup_logger

def _suite_parse_errors(log_dir, results, logger):
    """Lift a remote argparse error out of the suite console log."""
    from lt_stress.remote_runner import argparse_error_line

    found = {}
    if not log_dir:
        return found
    for name, rc in results or []:
        if int(rc) != 2:
            continue
        path = os.path.join(log_dir, "%s_console.log" % name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        if "usage:" not in text:
            continue
        err = argparse_error_line(text)
        if not err:
            continue
        found[name] = err
        if logger:
            logger.error("%s 参数解析失败，测试未开始: %s", name, err)
    return found


def _workflow_port_bdf(logger):
    from comm.port_bdf_snapshot import workflow_port_bdf_from_env
    path = workflow_port_bdf_from_env()
    if path and logger:
        logger.info("lt_loop will reuse port↔bdf %s", path)
    return path


def _workflow_uart_map(logger):
    from comm.uart_map_snapshot import workflow_uart_map_from_env
    path = workflow_uart_map_from_env()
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
    from comm.switch_inventory_snapshot import workflow_inventory_from_env
    path = workflow_inventory_from_env()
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


def _write_companion_index(log_dir, mode, evidence):
    """Index this run's companion plan/result. Paths stay inside ``log_dir``."""
    import json

    rows = []
    root = os.path.abspath(log_dir) if log_dir else ""
    for item in evidence or []:
        suite = item.get("suite")
        companion_dir = item.get("companion_dir") or ""
        row = {
            "suite": suite,
            "mode": mode,
            "rc": item.get("rc"),
            "status": "PASS" if item.get("rc") == 0 else "FAIL",
            "plan": "",
            "result": "",
            "stop_reason": "",
        }
        result_path = os.path.join(companion_dir, "result.json") if companion_dir else ""
        plan_path = os.path.join(companion_dir, "plan.json") if companion_dir else ""
        from lt_stress.companion_stress import GPU_SUITES
        need_evidence = mode == "require" or suite in GPU_SUITES
        if need_evidence and mode == "require":
            missing = []
            if not plan_path or not os.path.isfile(plan_path):
                missing.append("plan.json")
            if not result_path or not os.path.isfile(result_path):
                missing.append("result.json")
            if missing:
                row["status"] = "ERROR"
                row["stop_reason"] = "验收证据不足: 缺少本轮 %s" % "、".join(missing)
                row["rc"] = 2
        if result_path and os.path.isfile(result_path) and row["status"] != "ERROR":
            try:
                with open(result_path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if not isinstance(data, dict) or not data.get("status"):
                    raise ValueError("result.json 缺少 status")
                if mode == "require" and plan_path and os.path.isfile(plan_path):
                    with open(plan_path, "r", encoding="utf-8") as fh:
                        plan_data = json.load(fh)
                    if not isinstance(plan_data, dict):
                        raise ValueError("plan.json 无效")
                row["status"] = str(data.get("status") or row["status"])
                row["stop_reason"] = str(data.get("stop_reason") or "")
                row["mode"] = str(data.get("mode") or mode)
                if data.get("exit_code") is not None:
                    row["rc"] = int(data.get("exit_code"))
            except (OSError, ValueError, TypeError):
                row["status"] = "ERROR"
                row["stop_reason"] = "验收证据不足: companion 结果无法解析"
                row["rc"] = 2
        elif need_evidence and mode != "require" and result_path and not os.path.isfile(result_path) and suite in GPU_SUITES:
            row["status"] = "ERROR"
            row["stop_reason"] = "验收证据不足: 缺少本轮 result.json"
            row["rc"] = 2
        if root:
            if plan_path and os.path.isfile(plan_path):
                row["plan"] = os.path.relpath(plan_path, root)
            if result_path and os.path.isfile(result_path):
                row["result"] = os.path.relpath(result_path, root)
        rows.append(row)
    if root:
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "companion_index.json"), "w", encoding="utf-8") as fh:
            json.dump({"companion": mode, "suites": rows}, fh, indent=2, ensure_ascii=False)
    return rows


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
    def lt_stress_main(ctx, host, username, password, suite, tool, local, remote_dir, crosslink, extra,
                       companion, resource_inventory):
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
            suite_argv_error, argparse_error_line,
        )
        from comm.tool_resolve import resolve_diagnostics, ToolResolveError

        try:
            suites = parse_suites(suite)
        except ValueError as e:
            raise click.UsageError(str(e))
        if str(suite or "").strip().lower().replace("-", "_") == "switch_system_burnin":
            if str(companion or "auto").strip().lower() in ("", "auto"):
                companion = "require"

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
        from comm.standalone_switchinfo import StandaloneSwitchinfo
        _swinfo = StandaloneSwitchinfo(
            logger, host, username, password, local=local,
        )
        _swinfo_done = False
        _result_emitted = False
        try:
            logger.info("lt_stress suites=%s", ",".join(suites))
            if raw_extras != list(recovered):
                logger.info(
                    "recovered credentials host=%s user=%s; passthrough=%s",
                    host, username, " ".join(recovered) if recovered else "(none)",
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

            parse_failures = []
            for name in suites:
                parse_err = suite_argv_error(name, extra_argv)
                if parse_err:
                    parse_failures.append((name, parse_err))
            if parse_failures:
                _swinfo_done = True
                lines = ["参数解析失败，测试未开始"]
                if extra_argv:
                    lines.append("passthrough: %s" % " ".join(extra_argv))
                for name, parse_err in parse_failures:
                    logger.error("%s 参数解析失败:\n%s", name, parse_err)
                    err_line = argparse_error_line(parse_err) or parse_err.splitlines()[-1]
                    lines.append("%s: %s" % (name, err_line))
                _emit_final_verdict(
                    logger, "lt_stress_main", False,
                    lines=lines,
                    host=None if local else host,
                    exit_code=2,
                )
                _result_emitted = True
                sys.exit(2)

            from comm.run_snapshots import (
                clear_local_leftover_snapshots, clear_remote_leftover_snapshots,
                workflow_run_dir,
            )
            if not workflow_run_dir():
                if local:
                    clear_local_leftover_snapshots(logger)
                elif host and username and password is not None:
                    clear_remote_leftover_snapshots(logger, host, username, password)

            _swinfo.start()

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

            results = []
            evidence = []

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
                uart_map_json = _workflow_uart_map(logger)
                inventory_json = _workflow_inventory(logger)
                if uart_map_json:
                    env = dict(env or {})
                    env["UART_MAP_JSON"] = uart_map_json
                if inventory_json:
                    env = dict(env or {})
                    env["SWITCH_INVENTORY_JSON"] = inventory_json
                for name in suites:
                    logger.info("==== suite %s (local) ====", name)
                    rc = run_local(
                        name, extra_argv=extra_argv, logger=logger, env=env,
                        port_bdf_json=port_bdf_json,
                        uart_map_json=uart_map_json,
                        log_dir=get_log_dir(logger),
                        companion_mode=companion, host=host or "",
                        inventory=resource_inventory,
                    )
                    results.append((name, rc))
                    evidence.append({
                        "suite": name, "rc": rc,
                        "companion_dir": os.path.join(get_log_dir(logger) or "", "companion", name),
                    })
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
                if workflow_run_dir():
                    clear_remote_leftover_snapshots(logger, host, username, password)
                port_bdf_json = _push_workflow_port_bdf(logger, host, username, password)
                uart_map_json = _push_workflow_uart_map(logger, host, username, password)
                inventory_json = _push_workflow_inventory(logger, host, username, password)
                results = run_remote_many(
                    logger, host, username, password, suites,
                    remote_dir=remote_dir, extra_argv=extra_argv, diag_home=diag_home,
                    pull_to=pull_to, port_bdf_json=port_bdf_json,
                    uart_map_json=uart_map_json, switch_inventory_json=inventory_json,
                    companion_mode=companion, inventory=resource_inventory,
                    evidence=evidence,
                )
                host_label = host

            if not evidence and results:
                evidence = [{"suite": name, "rc": rc, "companion_dir": ""} for name, rc in results]
            parse_errors = _suite_parse_errors(get_log_dir(logger), results, logger)
            if parse_errors:
                # The suite never started. Keep the argparse line as the last
                # failure evidence; post switchinfo would bury it.
                _swinfo_done = True
            index = _write_companion_index(get_log_dir(logger), companion, evidence)
            lines = [
                "suites: %s  host: %s  companion: %s" % (",".join(suites), host_label, companion),
                "diag_home: %s" % (diag_home or "(unset)"),
                "log: %s" % (get_log_dir(logger) or ""),
                "  (DUT 过程日志已拉回同目录: <suite>_console.log + <suite>_<session>/)",
            ]
            artifacts = []
            metrics = {"companion": companion, "suites": []}
            statuses = []
            exit_codes = []
            for name, rc in results:
                item = next((row for row in index if row.get("suite") == name), {})
                status = item.get("status") or ("PASS" if rc == 0 else "FAIL")
                if companion == "require" and not item.get("result") and rc != 0:
                    status = "ERROR"
                    item = dict(item, status="ERROR", rc=2,
                                stop_reason=item.get("stop_reason") or "验收证据不足: 缺少本轮结果")
                final_rc = int(item.get("rc") if item.get("rc") is not None else rc)
                if status == "PASS" and final_rc != 0:
                    status = "FAIL"
                if status != "PASS" and final_rc == 0:
                    final_rc = 2 if status == "ERROR" else 1
                statuses.append(status)
                exit_codes.append(final_rc)
                lines.append("  %s: %s (rc=%s) evidence=%s" % (
                    name, status, final_rc, item.get("result") or "-",
                ))
                if parse_errors.get(name):
                    lines.append("    参数解析失败，测试未开始: %s" % parse_errors[name])
                elif item.get("stop_reason"):
                    lines.append("    %s" % item["stop_reason"])
                item["status"] = status
                item["rc"] = final_rc
                metrics["suites"].append(item)
                for key in ("plan", "result"):
                    if item.get(key):
                        artifacts.append(item[key])
            log_dir = get_log_dir(logger)
            if log_dir:
                with open(os.path.join(log_dir, "companion_index.json"), "w", encoding="utf-8") as fh:
                    import json as _json
                    _json.dump({"companion": companion, "suites": metrics["suites"]}, fh, indent=2, ensure_ascii=False)
            if any(status == "ERROR" for status in statuses):
                final_status, final_rc, passed = "ERROR", 2, False
            elif any(status != "PASS" for status in statuses) or any(code != 0 for code in exit_codes):
                final_status, final_rc, passed = "FAIL", next((code for code in exit_codes if code), 1), False
            else:
                final_status, final_rc, passed = "PASS", 0, True
            if parse_errors:
                _post = 0
            else:
                _post = _swinfo.finish()
                _swinfo_done = True
            if _post and passed:
                passed = False
                final_rc = _post
                final_status = "FAIL"
            _emit_final_verdict(
                logger, "lt_stress_main", passed,
                lines=lines,
                host=None if host_label == "local" else host_label,
                artifacts=artifacts or None,
                metrics=metrics,
                status=final_status if final_status == "ERROR" else None,
                exit_code=final_rc,
            )
            _result_emitted = True
            sys.exit(final_rc)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
            if not _result_emitted:
                _emit_failed_result_if_missing(
                    logger, "lt_stress_main", code,
                    lines=["lt_stress_main failed before FINAL RESULT"],
                )
            raise
        except Exception as exc:
            if not _result_emitted:
                logger.error("lt_stress_main failed before FINAL RESULT: %s", exc)
                _emit_failed_result_if_missing(
                    logger, "lt_stress_main", 1,
                    lines=["lt_stress_main failed before FINAL RESULT: %s" % exc],
                )
            raise
        finally:
            if not _swinfo_done:
                _swinfo.finish()
