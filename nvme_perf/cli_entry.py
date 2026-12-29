"""CLI: nvme_perf_main."""
import json
import os
import sys

import click

from comm.entry_support import _emit_failed_result_if_missing, _emit_final_verdict, _ensure_host
from comm.logger import get_log_dir, resolve_run_log_dirs, run_stamp, setup_logger


def register(cli):
    @cli.command("nvme_perf_main")
    @click.argument("host", required=False)
    @click.argument("username", required=False)
    @click.argument("password", required=False)
    @click.option("--disk", multiple=True, help="指定盘：nvmeXnY、/dev/nvmeXnY 或 BDF。默认 switch 下全部非系统盘")
    @click.option("--disks", default=None, help="逗号分隔的盘列表，等同多次 --disk")
    @click.option("--mode", "nvme_mode", default="all", show_default=True,
                  type=click.Choice(["perf", "stress", "all"]),
                  help="perf 性能，stress 稳定性校验，all 两者都跑")
    @click.option("--runtime", type=int, default=20, show_default=True, help="每项性能测试秒数")
    @click.option("--stress-runtime", type=int, default=300, show_default=True, help="稳定性测试秒数")
    @click.option("--local", is_flag=True, default=False, help="在本机直接跑")
    @click.option("--remote-dir", default="/home/nvme_perf", show_default=True)
    @click.option("--timeout", "run_timeout", type=int, default=7200, show_default=True)
    def nvme_perf_main(
        host, username, password, disk, disks, nvme_mode, runtime, stress_runtime,
        local, remote_dir, run_timeout,
    ):
        """Switch 下 NVMe 单盘/多盘读写。含性能和带数据校验的稳定性测试。"""
        from comm.switch_endpoints import workflow_switchinfo_path
        from nvme_perf.remote_runner import run_local, run_remote

        ts = run_stamp()
        log_dir, sub = resolve_run_log_dirs("nvme_perf", "nvme_perf_%s" % ts)
        logger = setup_logger(log_name="nvme_perf", sub_dir=sub, log_dir=log_dir)
        from comm.standalone_switchinfo import StandaloneSwitchinfo
        _swinfo = StandaloneSwitchinfo(
            logger, host, username, password, local=local,
        )
        _swinfo_done = False
        _result_emitted = False
        try:
            _swinfo.start()
            pull_to = get_log_dir(logger) or log_dir
            argv = [
                "--mode", nvme_mode,
                "--runtime", str(int(runtime)),
                "--stress-runtime", str(int(stress_runtime)),
            ]
            if isinstance(disk, str):
                chosen = [disk] if disk.strip() else []
            else:
                chosen = list(disk or ())
            if disks:
                chosen.extend(part.strip() for part in str(disks).split(",") if part.strip())
            for item in chosen:
                argv.extend(["--disk", item])
            std = workflow_switchinfo_path()
            if local:
                if std:
                    argv.extend(["--switchinfo", std])
                argv.extend(["--log-dir", pull_to])
                rc = run_local(argv, logger=logger, run_timeout=run_timeout)
            else:
                _ensure_host(host, username, password)
                if std:
                    argv.extend(["--switchinfo", "%s/switchinfo_std.json" % remote_dir.rstrip("/")])
                rc, _pulled = run_remote(
                    logger, host, username, password, remote_dir, argv, pull_to,
                    run_timeout=run_timeout, switchinfo=std,
                )
            from comm.remote_run import find_this_run_summary

            # 只认当次目录，禁止按 walk 碰到的第一份 summary 判定。
            summary_path = find_this_run_summary([pull_to]) or os.path.join(pull_to, "summary.json")
            summary = {}
            if os.path.isfile(summary_path):
                with open(summary_path, "r", encoding="utf-8") as fh:
                    summary = json.load(fh)
            # 无盘跳过必须同时带 pass=true；只有 skipped 不能当成跳过成功。
            skipped = bool(summary.get("skipped")) and summary.get("pass") is True
            if summary.get("skipped") and not skipped and rc == 0:
                rc = 1
            if not summary and rc == 0:
                rc = 1
            if summary and not skipped and summary.get("pass") is not True and rc == 0:
                rc = 1
            if summary and not skipped and any(
                str(case.get("status") or "").upper() in ("FAIL", "FAILED", "ERROR")
                for case in (summary.get("cases") or [])
                if isinstance(case, dict)
            ):
                if rc == 0:
                    rc = 1
            cases = []
            for case in summary.get("cases") or []:
                cases.append({
                    "item_id": case.get("item_id"),
                    "status": case.get("status") or ("PASS" if rc == 0 else "FAIL"),
                })
            _post = _swinfo.finish()
            _swinfo_done = True
            if _post and rc == 0:
                rc = _post
                skipped = False
            _emit_final_verdict(
                logger, "nvme_perf_main", rc == 0 and not skipped,
                skipped=skipped,
                lines=[
                    "mode: %s" % nvme_mode,
                    "disks: %s" % (", ".join(d.get("name", "") for d in summary.get("disks") or []) or "(none)"),
                    "log: %s" % (get_log_dir(logger) or pull_to),
                ],
                extras=list(summary.get("errors") or []),
                exit_code=0 if skipped else rc,
                cases=cases,
            )
            _result_emitted = True
            sys.exit(0 if skipped else rc)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
            if not _result_emitted:
                _emit_failed_result_if_missing(
                    logger, "nvme_perf_main", code,
                    lines=["nvme_perf_main failed before FINAL RESULT"],
                )
            raise
        except Exception as exc:
            if not _result_emitted:
                logger.error("nvme_perf_main failed before FINAL RESULT: %s", exc)
                _emit_failed_result_if_missing(
                    logger, "nvme_perf_main", 1,
                    lines=["nvme_perf_main failed before FINAL RESULT: %s" % exc],
                )
            raise
        finally:
            if not _swinfo_done:
                _swinfo.finish()
