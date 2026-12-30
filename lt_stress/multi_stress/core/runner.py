#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import logging
import os
import signal
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from .config import JobSpec, MultiConfig
from .health import HealthResult, check_round_health
from .jobs import JobResult, run_job_for_duration, run_jobs_parallel
from .temp_monitor import TempMonitor
from .utils import (
    append_csv_row,
    child_logger,
    log_switch_info,
    now_ts,
    prepare_fabric,
    nvidia_smi_gpus,
    setup_logger,
    write_dmesg_marker,
    write_json,
)


ROUND_CSV_HEADERS = [
    "round",
    "mode",
    "start_ts",
    "end_ts",
    "elapsed_s",
    "jobs_ok",
    "health_ok",
    "gpu_baseline",
    "gpu_current",
    "gpu_drop",
    "dmesg_hit",
    "job_summary",
    "status",
]


class MultiStressRunner:
    def __init__(self, cfg: MultiConfig) -> None:
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.exit_code = 0
        self.session_dir = self._make_session_dir()
        self.logger = setup_logger("multi_stress", self.session_dir / "control" / "runner.log")
        self.rounds: List[Dict] = []
        self._dmesg_marker = ""

    def _make_session_dir(self) -> Path:
        import re

        tag = f"{self.cfg.mode}"
        root = Path(self.cfg.log_dir)
        # Reuse controller/remote this-run dir when basename already stamped.
        if re.search(r"(?:^|_)(\d{14})(?:_|$)", root.name or ""):
            session = root
        else:
            session = root / f"{now_ts()}_{tag}"
        for sub in ("control", "rounds", "temps", "events"):
            (session / sub).mkdir(parents=True, exist_ok=True)
        return session.resolve()

    def _enabled_jobs(self) -> List[JobSpec]:
        return [j for j in self.cfg.jobs if j.enabled and str(j.cmd or "").strip()]

    def _handle_signal(self, signum, _frame) -> None:
        self.logger.warning("signal %s received, stopping...", signum)
        if self.exit_code == 0:
            if signum == signal.SIGINT:
                self.exit_code = 130
            elif signum == signal.SIGTERM:
                self.exit_code = 143
        self.stop_event.set()

    def run(self) -> int:
        signal.signal(signal.SIGINT, self._handle_signal)
        signal.signal(signal.SIGTERM, self._handle_signal)

        jobs = self._enabled_jobs()
        if not jobs:
            self.logger.error("没有可执行的压测任务，请在配置或命令行指定 cmd")
            return 2

        if os.geteuid() != 0:
            self.logger.warning("建议以 root 运行（dmesg marker / diagnostics 可能受限）")

        gpus = nvidia_smi_gpus(self.logger)
        if int(self.cfg.gpu_count) > 0:
            baseline = int(self.cfg.gpu_count)
        else:
            baseline = len(gpus)
        if baseline <= 0:
            self.logger.warning("未探测到 GPU 且未指定 --gpu-count，健康检查将跳过掉卡判定")
            baseline = 0
        self.logger.info("session=%s", self.session_dir)
        self.logger.info(
            "mode=%s total_duration=%.0fs item_default=%.0fs temp_interval=%.0fs gpu_baseline=%s",
            self.cfg.mode,
            self.cfg.duration_s,
            self.cfg.item_duration_s,
            self.cfg.temp_interval_s,
            baseline,
        )
        for j in jobs:
            self.logger.info("job: name=%s duration_s=%.0f cmd=%s", j.name, j.duration_s, j.cmd)

        # 测试前收集并打印 Switch 信息（diagnostics --list）
        log_switch_info(
            self.logger,
            diag_zip=self.cfg.diag_zip,
            extract_base=self.session_dir / ".cache" / "diagnostics_tool",
            out_json=self.session_dir / "switches_list.json",
        )
        fabric_ok = prepare_fabric(
            self.logger,
            diag_zip=self.cfg.diag_zip,
            extract_base=self.session_dir / ".cache" / "diagnostics_tool",
            crosslink_json=self.cfg.crosslink_json,
            crosslink=self.cfg.crosslink,
            out_json=self.session_dir / "fabric.json",
        )
        if not fabric_ok:
            self.logger.error("fabric 设置失败，停止压测")
            self.exit_code = 2
            return 2

        write_json(
            self.session_dir / "control" / "config_resolved.json",
            {
                "mode": self.cfg.mode,
                "duration_s": self.cfg.duration_s,
                "item_duration_s": self.cfg.item_duration_s,
                "temp_interval_s": self.cfg.temp_interval_s,
                "gpu_count": self.cfg.gpu_count,
                "gpu_baseline": baseline,
                "dmesg_pattern": self.cfg.dmesg_pattern,
                "stop_on_fail": self.cfg.stop_on_fail,
                "stop_on_drop": self.cfg.stop_on_drop,
                "crosslink_json": self.cfg.crosslink_json,
                "crosslink": self.cfg.crosslink,
                "jobs": [
                    {
                        "name": j.name,
                        "cmd": j.cmd,
                        "duration_s": j.duration_s,
                        "enabled": j.enabled,
                    }
                    for j in jobs
                ],
            },
        )

        self._dmesg_marker = f"MULTI_STRESS_START {self.session_dir.name} pid={os.getpid()} ts={now_ts()}"
        write_dmesg_marker(self._dmesg_marker, self.logger)

        temp_mon = TempMonitor(
            interval_s=self.cfg.temp_interval_s,
            out_csv=self.session_dir / "temps" / "temperature.csv",
            out_jsonl=self.session_dir / "temps" / "temperature.jsonl",
            stop_event=self.stop_event,
            logger=child_logger(self.logger, "temp", self.session_dir / "control" / "temp.log"),
            enable_switch=self.cfg.enable_switch_temp,
            diag_zip=self.cfg.diag_zip,
            extract_base=self.session_dir / ".cache" / "diagnostics_tool",
            suite_logger=self.logger,
        )
        temp_mon.start()

        start = time.time()
        deadline = start + float(self.cfg.duration_s)
        round_idx = 0

        try:
            while not self.stop_event.is_set():
                remaining = deadline - time.time()
                if remaining <= 1:
                    self.logger.info("达到总时长 %.0fs，结束循环", self.cfg.duration_s)
                    break

                round_idx += 1
                self.logger.info("======== ROUND %s START remaining=%.0fs ========", round_idx, remaining)
                round_rec = self._run_one_round(round_idx, jobs, baseline, remaining)
                self.rounds.append(round_rec)

                if round_rec.get("status") != "PASS":
                    self.exit_code = self.exit_code or 1
                    if self.cfg.stop_on_fail:
                        self.logger.error("round %s failed and stop_on_fail=1，停止", round_idx)
                        break
                # refresh marker each round so dmesg scan is scoped
                self._dmesg_marker = (
                    f"MULTI_STRESS_ROUND_{round_idx} {self.session_dir.name} ts={now_ts()}"
                )
                write_dmesg_marker(self._dmesg_marker, self.logger)
        finally:
            self.stop_event.set()
            temp_mon.join(timeout=5)
            try:
                temp_mon.dump_summary(self.session_dir / "temps" / "temperature_summary.json")
            except Exception as e:
                self.logger.warning("temperature summary skipped: %s", e)
            self._write_summary(baseline, start)

        return int(self.exit_code)

    def _run_one_round(
        self,
        round_idx: int,
        jobs: List[JobSpec],
        baseline: int,
        remaining_total_s: float,
    ) -> Dict:
        round_dir = self.session_dir / "rounds" / f"round_{round_idx:04d}"
        round_dir.mkdir(parents=True, exist_ok=True)
        start_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        t0 = time.time()
        job_results: List[JobResult] = []

        if self.cfg.mode == "parallel":
            job_results = run_jobs_parallel(
                jobs,
                round_dir=round_dir,
                stop_event=self.stop_event,
                logger=self.logger,
                remaining_total_s=remaining_total_s,
                stop_on_fail=self.cfg.stop_on_fail,
            )
        else:
            left = remaining_total_s
            for job in jobs:
                if self.stop_event.is_set() or left <= 1:
                    break
                jr = run_job_for_duration(
                    job,
                    log_file=round_dir / f"{job.name}.log",
                    stop_event=self.stop_event,
                    logger=self.logger,
                    remaining_total_s=left,
                    stop_on_fail=self.cfg.stop_on_fail,
                )
                job_results.append(jr)
                left = remaining_total_s - (time.time() - t0)

        health = check_round_health(
            baseline_count=baseline,
            dmesg_marker=self._dmesg_marker,
            dmesg_pattern=self.cfg.dmesg_pattern,
            logger=self.logger,
            out_dir=round_dir / "health",
            stop_on_drop=self.cfg.stop_on_drop,
        )

        end_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        elapsed = time.time() - t0
        jobs_ok = all(j.ok for j in job_results) if job_results else False
        status = "PASS" if (jobs_ok and health.ok) else "FAIL"
        job_summary = ";".join(
            f"{j.name}:rc={j.last_rc}:launches={j.launches}:ok={int(j.ok)}" for j in job_results
        )

        rec = {
            "round": round_idx,
            "mode": self.cfg.mode,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "elapsed_s": round(elapsed, 1),
            "jobs_ok": jobs_ok,
            "health_ok": health.ok,
            "gpu_baseline": health.gpu_baseline,
            "gpu_current": health.gpu_current,
            "gpu_drop": health.gpu_drop,
            "dmesg_hit": health.dmesg_hit,
            "job_summary": job_summary,
            "status": status,
            "jobs": [
                {
                    "name": j.name,
                    "cmd": j.cmd,
                    "duration_s": j.duration_s,
                    "elapsed_s": round(j.elapsed_s, 1),
                    "launches": j.launches,
                    "last_rc": j.last_rc,
                    "ok": j.ok,
                    "error": j.error,
                    "log_file": j.log_file,
                }
                for j in job_results
            ],
            "health": {
                "ok": health.ok,
                "notes": health.notes,
                "dmesg_hit": health.dmesg_hit,
            },
        }
        write_json(round_dir / "round_result.json", rec)
        append_csv_row(
            self.session_dir / "rounds_summary.csv",
            ROUND_CSV_HEADERS,
            {
                "round": round_idx,
                "mode": self.cfg.mode,
                "start_ts": start_ts,
                "end_ts": end_ts,
                "elapsed_s": f"{elapsed:.1f}",
                "jobs_ok": int(jobs_ok),
                "health_ok": int(health.ok),
                "gpu_baseline": health.gpu_baseline,
                "gpu_current": health.gpu_current,
                "gpu_drop": int(health.gpu_drop),
                "dmesg_hit": health.dmesg_hit,
                "job_summary": job_summary,
                "status": status,
            },
        )
        self.logger.info(
            "======== ROUND %s END status=%s elapsed=%.1fs jobs_ok=%s health_ok=%s ========",
            round_idx,
            status,
            elapsed,
            jobs_ok,
            health.ok,
        )
        return rec

    def _write_summary(self, baseline: int, start: float) -> None:
        duration = time.time() - start
        passed = sum(1 for r in self.rounds if r.get("status") == "PASS")
        failed = sum(1 for r in self.rounds if r.get("status") != "PASS")
        if not self.rounds and self.exit_code == 0:
            self.exit_code = 1
            self.logger.error("没有跑完任何一轮，不能判定 PASS")
        status = "PASS" if self.exit_code == 0 and failed == 0 else "FAIL"
        summary = {
            "status": status,
            "exit_code": self.exit_code,
            "session_dir": str(self.session_dir),
            "mode": self.cfg.mode,
            "planned_duration_s": self.cfg.duration_s,
            "actual_duration_s": round(duration, 1),
            "gpu_baseline": baseline,
            "rounds_total": len(self.rounds),
            "rounds_pass": passed,
            "rounds_fail": failed,
            "rounds": self.rounds,
        }
        write_json(self.session_dir / "summary.json", summary)
        lines = [
            status,
            f"exit_code={self.exit_code}",
            f"mode={self.cfg.mode}",
            f"duration_s={duration:.1f}/{self.cfg.duration_s:.0f}",
            f"rounds={len(self.rounds)} pass={passed} fail={failed}",
            f"session={self.session_dir}",
        ]
        (self.session_dir / "RESULT.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (self.session_dir / "summary.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.logger.info("SUMMARY %s", " ".join(lines))
