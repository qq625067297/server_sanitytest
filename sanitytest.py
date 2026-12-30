#!/usr/bin/env python3
"""整机 sanity 入口。各命令实现在对应包的 cli_entry / *_entry 里注册到本 cli。"""
import warnings

# paramiko → cryptography：Python 3.8 上每次 import 都打这条，与本次命令无关。
warnings.filterwarnings(
    "ignore",
    message=r"Python 3\.8 is no longer supported",
)

import os
import sys

# 第三方依赖预检须在 import paramiko/pyserial 之前（仅用 stdlib 的 ensure_deps）
from comm.ensure_deps import ensure_controller_deps

try:
    ensure_controller_deps()
except RuntimeError as _deps_err:
    sys.stderr.write("ERROR: %s\n" % _deps_err)
    sys.exit(2)

import click

from comm.entry_registry import default_map_commands, entry_choice_names
from comm.entry_support import LOGS_ROOT, _emit_final_verdict
from comm.logger import run_stamp
from comm.job_config import (
    KNOWN_ENTRIES, isolate_entry_job_params, job_default_map, load_job_config,
    resolve_entry,
)
from comm.logger import get_log_dir


@click.group()
@click.option(
    "--job", "job",
    default=None, is_eager=True,
    type=click.Path(exists=False, dir_okay=False),
    help="共用运行参数 YAML（平台写入）；须写在子命令前。也可用 REBOOT_JOB_CONFIG。"
         " 示例见 comm/config/job.example.yaml",
)
@click.pass_context
def cli(ctx, job):
    """整机测试入口。

    单台机器直接跑：
      sanitytest.py gpu_perf_main HOST USER PASS --quick
      sanitytest.py switch_stress_main --list

    平台或整条流水线：
      sanitytest.py run --job FILE --entry gpu_perf_main
      sanitytest.py run --job comm/config/workflow.example.yaml
    """
    ctx.ensure_object(dict)
    path = job or os.environ.get("REBOOT_JOB_CONFIG")
    flat = {}
    if path:
        loaded = load_job_config(path)
        flat = loaded.get("flat") or {}
        ctx.obj["job_path"] = loaded.get("path")
        ctx.obj["job_data"] = loaded.get("data")
    ctx.obj["job_flat"] = flat
    dm = job_default_map(flat)
    ctx.default_map = {
        name: isolate_entry_job_params(name, dm) for name in default_map_commands()
    }


@cli.command("run")
@click.option(
    "--job", "job",
    default=None, type=click.Path(exists=False, dir_okay=False),
    help="共用运行参数 YAML（可写在 run 后：sanitytest.py run --job FILE --entry …）",
)
@click.option(
    "--entry", "entry", required=False, default=None,
    type=click.Choice(entry_choice_names(), case_sensitive=False),
    help="入口名；省略或 workflow/pipeline/all 且 job 含 workflow.steps 时跑工程级串行流水线",
)
@click.pass_context
@click.option("--list-steps", is_flag=True, help="仅预览 workflow 步骤，不连接 DUT、不执行测试")
def run_cmd(ctx, job, entry, list_steps):
    """平台入口：读共用 --job，按 --entry 调度；或执行 YAML 内 workflow 串行全工程能力。

    单入口::

        sanitytest.py run --job FILE --entry reboot_main

    工程流水线（job 内 ``workflow.steps``）::

        sanitytest.py run --job comm/config/workflow.example.yaml
        sanitytest.py run --job FILE --entry workflow
    """
    from comm.workflow import extract_workflow, run_workflow
    from comm.logger import setup_logger

    ctx.ensure_object(dict)
    path = job or (ctx.obj or {}).get("job_path") or os.environ.get("REBOOT_JOB_CONFIG")
    flat = dict((ctx.obj or {}).get("job_flat") or {})
    job_data = dict((ctx.obj or {}).get("job_data") or {})
    if path and (job or not flat or not job_data):
        loaded = load_job_config(path)
        flat = loaded.get("flat") or {}
        job_data = loaded.get("data") or {}
        ctx.obj["job_path"] = loaded.get("path")
        ctx.obj["job_flat"] = flat
        ctx.obj["job_data"] = job_data
    if not path and not flat:
        raise click.UsageError(
            "run 需要 --job FILE（或环境变量 REBOOT_JOB_CONFIG）"
        )

    entry_key = (entry or "").strip().lower().replace("-", "_")
    want_workflow = (not entry_key) or entry_key in ("workflow", "pipeline", "all")
    wf = extract_workflow(job_data)

    if list_steps:
        from comm.workflow import normalize_workflow_steps
        if not want_workflow or not wf:
            raise click.UsageError("--list-steps 需要包含 workflow.steps 的任务，不能指定单入口")
        try:
            steps = normalize_workflow_steps(wf)
        except ValueError as exc:
            raise click.UsageError(str(exc)) from exc
        for i, step in enumerate(steps, 1):
            suite = step["flat"].get("suite") or flat.get("suite")
            suffix = " suite=%s" % suite if suite and step["entry"] == "lt_stress_main" else ""
            click.echo("%d. [%s] %s%s" % (i, step["id"], step["entry"], suffix))
        return

    if want_workflow and wf:
        ts = run_stamp()
        wf_name = str(wf.get("name") or "workflow").replace("/", "_")
        logger = setup_logger(
            log_name="workflow",
            sub_dir="workflow_%s_%s" % (wf_name, ts),
            log_dir=os.path.join(LOGS_ROOT, "workflow"),
        )
        job_path = (ctx.obj or {}).get("job_path") or path
        logger.info("job: %s → workflow", job_path)
        wf_log_dir = get_log_dir(logger) or ""
        results = run_workflow(
            ctx, job_data=job_data, base_flat=flat, logger=logger,
            collect_dir=wf_log_dir or None,
        )
        failed = [(i, e, rc) for i, e, rc in results if rc != 0]
        result_path = os.path.join(wf_log_dir or "", "workflow_result.json")
        if wf_log_dir and os.path.isfile(result_path):
            try:
                import json as _json
                with open(result_path, "r", encoding="utf-8") as fh:
                    wf_status = str((_json.load(fh) or {}).get("status") or "").upper()
                if wf_status not in ("PASS", "SKIP") and not failed:
                    failed = [("workflow", "workflow", 1)]
            except (OSError, ValueError, TypeError):
                if not failed:
                    failed = [("workflow", "workflow", 1)]
        lines = [
            "job: %s" % (job_path or ""),
            "workflow: %s" % (wf.get("name") or ""),
            "log: %s" % wf_log_dir,
            "  (各 step 日志均在: %s/steps/<id>/；打包打此目录即可)"
            % (wf_log_dir or "…"),
        ]
        from comm.workflow import format_workflow_step_line
        for sid, ent, rc in results:
            lines.append(format_workflow_step_line(
                sid, ent, rc, collect_dir=wf_log_dir or None,
            ))
        _emit_final_verdict(logger, "workflow", not failed, lines=lines)
        sys.exit(0 if not failed else (failed[0][2] or 1))

    if want_workflow and not wf:
        raise click.UsageError(
            "未指定 --entry，且 job 中无 workflow.steps。\n"
            "请加 --entry flashfw_main|reboot_main|…，或参考 "
            "comm/config/workflow.example.yaml 写 workflow 段"
        )

    try:
        name = resolve_entry(flat, entry)
    except ValueError as e:
        raise click.UsageError(str(e))
    if not name:
        raise click.UsageError(
            "请用 --entry 指定入口（允许: %s）" % ", ".join(KNOWN_ENTRIES)
        )
    cmd = cli.get_command(ctx, name)
    if cmd is None:
        raise click.UsageError("unknown entry: %s" % name)
    param_names = {p.name for p in cmd.params if p.name}
    isolated = isolate_entry_job_params(name, flat)
    kwargs = {k: v for k, v in isolated.items() if k in param_names}
    job_path = (ctx.obj or {}).get("job_path") or path
    if job_path:
        click.echo("job: %s → %s" % (job_path, name), err=True)
    ctx.invoke(cmd, **kwargs)


from flash_fw.cli_entry import register as _reg_flashfw
from comm.switchinfo_baseline_entry import register as _reg_sw_baseline
from comm.crosslink_cli_entry import register as _reg_crosslink
from stress.reboottest.cli_entry import register as _reg_reboot
from lt_stress.cli_entry import register as _reg_lt
from net_perf.cli_entry import register as _reg_net
from nvme_perf.cli_entry import register as _reg_nvme
from gpu_perf.cli_entry import register as _reg_gpu
from switch_stress.cli_entry import register as _reg_switch_stress
from comm.lane_margin_entry import register as _reg_lane

_reg_flashfw(cli)
_reg_sw_baseline(cli)
_reg_crosslink(cli)
_reg_reboot(cli)
_reg_lt(cli)
_reg_net(cli)
_reg_nvme(cli)
_reg_gpu(cli)
_reg_switch_stress(cli)
_reg_lane(cli)


if __name__ == "__main__":
    cli()
