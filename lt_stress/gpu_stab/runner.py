#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gpu_stab runner: single-workload long soak with Raw metric / health gates."""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from metrics import extract_metric, fluctuation_pct

# Reuse multi_stress helpers (same upload tree sibling).
_MULTI_CORE = Path(__file__).resolve().parents[1] / "multi_stress"
if str(_MULTI_CORE) not in sys.path:
    sys.path.insert(0, str(_MULTI_CORE))

from core.utils import (  # noqa: E402
    child_logger,
    now_ts,
    nvidia_smi_gpus,
    parse_duration,
    setup_logger,
    write_dmesg_marker,
    write_json,
)
from core.health import check_round_health  # noqa: E402
from core.temp_monitor import TempMonitor  # noqa: E402
from core.jobs import run_job_for_duration  # noqa: E402
from core.config import JobSpec  # noqa: E402


HERE = Path(__file__).resolve().parent
CASES_PATH = HERE / "cases.json"

DMESG_DEFAULT = (
    "GPU has fallen off the bus|Xid|RmInitAdapter failed|rm_init_adapter|"
    "CmpltTo|AER:|Uncorrected \\(Fatal\\)|PCIe Bus Error|aer_status"
)


def _load_cases() -> Dict[str, Any]:
    data = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    return data


def list_scenarios() -> List[str]:
    data = _load_cases()
    scenarios = data.get("scenarios") or data.get("cases") or {}
    return sorted(scenarios.keys())


def list_cases() -> List[str]:
    """Alias for list_scenarios (compat)."""
    return list_scenarios()


def _resolve_platform_case_id(args: Any) -> str:
    """Platform case_id from --case-id or TEST_CASE_ID (not scenario name)."""
    cid = str(getattr(args, "case_id", "") or "").strip()
    if cid:
        return cid
    return str(os.environ.get("TEST_CASE_ID") or "").strip()


def _resolve_tool(name: str) -> str:
    """Resolve short tool name via comm.tool_resolve when available."""
    try:
        from comm.tool_resolve import resolve_tool

        rr = resolve_tool(name, do_smoke=False)
        if rr and rr.path:
            return rr.path
    except Exception:
        pass
    # PATH / common locations
    import shutil

    found = shutil.which(name)
    if found:
        return found
    if name == "p2p":
        return _resolve_tool("p2pBandwidthLatencyTest")
    raise FileNotFoundError("tool not found: %s" % name)


def _gpu_count(cfg_count: int, logger: logging.Logger) -> int:
    gpus = nvidia_smi_gpus(logger)
    n = len(gpus)
    if cfg_count and cfg_count > 0:
        if n and n != cfg_count:
            logger.warning("gpu_count config=%s nvidia-smi=%s；按实际 %s 卡跑", cfg_count, n, n)
        return n or int(cfg_count)
    return n


def _expand_cmd(
    template: str,
    *,
    tools: Dict[str, str],
    gpus: int,
    buffer_mib: int,
    chunk_secs: int,
) -> str:
    repl = {
        "nvbandwidth": tools.get("nvbandwidth", "nvbandwidth"),
        "all_reduce_perf": tools.get("all_reduce_perf", "all_reduce_perf"),
        "alltoall_perf": tools.get("alltoall_perf", "alltoall_perf"),
        "all_gather_perf": tools.get("all_gather_perf", "all_gather_perf"),
        "p2p": tools.get("p2p", tools.get("p2pBandwidthLatencyTest", "p2pBandwidthLatencyTest")),
        "gpu_burn": tools.get("gpu_burn", "gpu_burn"),
        "gpus": str(int(gpus)),
        "buffer": str(int(buffer_mib)),
        "chunk_secs": str(max(1, int(chunk_secs))),
    }
    out = template
    for k, v in repl.items():
        out = out.replace("{%s}" % k, v)
    return out


def _nvidia_clocks(logger: logging.Logger) -> List[Dict[str, Any]]:
    cmd = [
        "nvidia-smi",
        "--query-gpu=index,clocks.current.graphics,clocks.max.graphics,"
        "clocks.current.sm,temperature.gpu,power.draw",
        "--format=csv,noheader,nounits",
    ]
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
    except Exception as e:
        logger.warning("nvidia-smi clocks failed: %s", e)
        return []
    rows = []
    for line in (cp.stdout or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue
        try:
            rows.append(
                {
                    "index": int(parts[0]),
                    "gfx_mhz": float(parts[1]) if parts[1] not in ("[N/A]", "") else None,
                    "gfx_max": float(parts[2]) if parts[2] not in ("[N/A]", "") else None,
                    "sm_mhz": float(parts[3]) if parts[3] not in ("[N/A]", "") else None,
                    "temp_c": float(parts[4]) if parts[4] not in ("[N/A]", "") else None,
                    "power_w": float(parts[5]) if parts[5] not in ("[N/A]", "") else None,
                }
            )
        except ValueError:
            continue
    return rows


def _clock_drop(
    baseline: List[Dict[str, Any]],
    current: List[Dict[str, Any]],
    ratio: float,
) -> Optional[str]:
    if not baseline or not current:
        return None
    base_map = {r["index"]: r for r in baseline}
    drops = []
    for row in current:
        b = base_map.get(row["index"])
        if not b:
            continue
        b_sm = b.get("sm_mhz") or b.get("gfx_mhz")
        c_sm = row.get("sm_mhz") or row.get("gfx_mhz")
        if b_sm and c_sm and b_sm > 0 and c_sm < b_sm * float(ratio):
            drops.append(
                "gpu%s sm %.0f->%.0f (<%.0f%% baseline)"
                % (row["index"], b_sm, c_sm, float(ratio) * 100)
            )
    if drops:
        return "; ".join(drops)
    return None


class GpuStabRunner:
    def __init__(self, args: Any) -> None:
        self.args = args
        self.stop_event = threading.Event()
        self.exit_code = 0
        self.session_dir = self._make_session_dir()
        self.logger = setup_logger(
            "gpu_stab", self.session_dir / "control" / "runner.log"
        )
        self.samples: List[Dict[str, Any]] = []
        self.failures: List[str] = []
        self._clock_baseline: List[Dict[str, Any]] = []
        self._dmesg_marker = ""

    def _make_session_dir(self) -> Path:
        root = Path(self.args.log_dir)
        scen = re.sub(
            r"[^A-Za-z0-9_.-]+", "_",
            str(getattr(self.args, "scenario", "") or getattr(self.args, "case", "") or "scen"),
        )
        if re.search(r"(?:^|_)(\d{14})(?:_|$)", root.name or ""):
            session = root
        else:
            session = root / f"{now_ts()}_{scen}"
        for sub in ("control", "iters", "temps", "events"):
            (session / sub).mkdir(parents=True, exist_ok=True)
        return session.resolve()

    def _handle_signal(self, signum, _frame) -> None:
        self.logger.warning("signal %s, stopping...", signum)
        self.exit_code = 130 if signum == signal.SIGINT else 143
        self.stop_event.set()

    def run(self) -> int:
        signal.signal(signal.SIGINT, self._handle_signal)
        signal.signal(signal.SIGTERM, self._handle_signal)

        data = _load_cases()
        defaults = dict(data.get("defaults") or {})
        scenarios = data.get("scenarios") or data.get("cases") or {}
        scenario = str(
            getattr(self.args, "scenario", "") or getattr(self.args, "case", "") or ""
        ).strip()
        if scenario not in scenarios:
            self.logger.error(
                "unknown scenario %s; allow: %s",
                scenario,
                ", ".join(sorted(scenarios)),
            )
            return 2
        case = dict(defaults)
        case.update(scenarios[scenario])
        platform_case_id = _resolve_platform_case_id(self.args)
        case["scenario"] = scenario
        case["case_id"] = platform_case_id or None
        case["item_id"] = "gpu.stab.%s" % scenario
        if platform_case_id:
            self.logger.info("platform case_id=%s (scenario=%s)", platform_case_id, scenario)
        else:
            self.logger.info("scenario=%s (no --case-id / TEST_CASE_ID)", scenario)
        if str(getattr(self.args, "cmd", "") or "").strip():
            case["cmd"] = str(self.args.cmd).strip()
            self.logger.info("override --cmd: %s", case["cmd"])
        # Keep local name `case_id` for marker strings = scenario (stable)
        case_id = scenario

        duration_s = parse_duration(
            str(self.args.duration or case.get("duration") or "24h")
        )
        check_s = parse_duration(
            str(self.args.check_interval or case.get("check_interval") or "1h")
        )
        # Short smoke: shrink check interval so we can collect ≥2 samples
        if duration_s < check_s:
            check_s = max(30.0, duration_s / 2.0)
            self.logger.info(
                "duration %.0fs < check_interval；临时改 check=%.0fs 以便采样",
                duration_s,
                check_s,
            )
        fluct_limit = float(
            self.args.fluctuation_pct
            if self.args.fluctuation_pct is not None
            else case.get("fluctuation_pct", 5.0)
        )
        clock_ratio = float(case.get("clock_drop_ratio", 0.85))
        buffer_mib = int(self.args.buffer or case.get("buffer_mib") or 512)
        dmesg_pattern = str(
            self.args.dmesg_pattern or case.get("dmesg_pattern") or DMESG_DEFAULT
        )
        metric = str(case.get("metric") or "none")
        chunk_s = parse_duration(str(case.get("chunk") or "1h"))

        gpus = _gpu_count(int(case.get("gpu_count") or 0), self.logger)
        if gpus <= 0:
            self.logger.error("未探测到 GPU")
            return 2

        tool_names = {
            "nvbandwidth": "nvbandwidth",
            "all_reduce_perf": "all_reduce_perf",
            "alltoall_perf": "alltoall_perf",
            "all_gather_perf": "all_gather_perf",
            "p2p": "p2pBandwidthLatencyTest",
            "gpu_burn": "gpu_burn",
        }
        tools: Dict[str, str] = {}
        need = str(case.get("tool") or "")
        resolve_set = {need} if need else set()
        if "{nvbandwidth}" in str(case.get("cmd")):
            resolve_set.add("nvbandwidth")
        if "{all_reduce_perf}" in str(case.get("cmd")):
            resolve_set.add("all_reduce_perf")
        if "{alltoall_perf}" in str(case.get("cmd")):
            resolve_set.add("alltoall_perf")
        if "{all_gather_perf}" in str(case.get("cmd")):
            resolve_set.add("all_gather_perf")
        if "{p2p}" in str(case.get("cmd")):
            resolve_set.add("p2pBandwidthLatencyTest")
        if "{gpu_burn}" in str(case.get("cmd")):
            resolve_set.add("gpu_burn")
        for key in resolve_set:
            if not key:
                continue
            try:
                path = _resolve_tool(key)
            except Exception as e:
                self.logger.error("resolve %s failed: %s", key, e)
                return 2
            if key in ("p2p", "p2pBandwidthLatencyTest"):
                tools["p2p"] = path
                tools["p2pBandwidthLatencyTest"] = path
            else:
                tools[key] = path
            self.logger.info("tool %s -> %s", key, path)

        if case.get("cmd_note"):
            self.logger.info("cmd_note: %s", case["cmd_note"])

        write_json(
            self.session_dir / "case.json",
            {
                "scenario": scenario,
                "item_id": case["item_id"],
                "case_id": platform_case_id or None,
                "title": case.get("title"),
                "duration_s": duration_s,
                "check_interval_s": check_s,
                "metric": metric,
                "fluctuation_pct": fluct_limit,
                "gpus": gpus,
                "cmd_template": case.get("cmd"),
                "cmd_note": case.get("cmd_note"),
                "tools": tools,
            },
        )

        self._dmesg_marker = f"GPU_STAB_START {case_id} {self.session_dir.name} ts={now_ts()}"
        write_dmesg_marker(self._dmesg_marker, self.logger)

        temp_mon = TempMonitor(
            interval_s=60.0,
            out_csv=self.session_dir / "temps" / "temperature.csv",
            out_jsonl=self.session_dir / "temps" / "temperature.jsonl",
            stop_event=self.stop_event,
            logger=child_logger(self.logger, "temp", self.session_dir / "control" / "temp.log"),
            enable_switch=not bool(self.args.no_switch_temp),
            diag_zip="",
            extract_base=self.session_dir / ".cache" / "diagnostics_tool",
            suite_logger=self.logger,
        )
        temp_mon.start()

        start = time.time()
        deadline = start + duration_s
        iter_idx = 0
        self.logger.info(
            "START scenario=%s case_id=%s duration=%.0fs check=%.0fs metric=%s fluct<=%.1f%% gpus=%s",
            scenario,
            platform_case_id or "-",
            duration_s,
            check_s,
            metric,
            fluct_limit,
            gpus,
        )

        try:
            # 末轮若剩余过短，工具常被杀掉且无完整 metric；直接收尾，不记 FAIL
            min_window_s = 45.0 if str(case.get("tool")) != "gpu_burn" else 30.0
            while not self.stop_event.is_set():
                remaining = deadline - time.time()
                if remaining <= 1:
                    break
                if remaining < min_window_s and self.samples:
                    self.logger.info(
                        "剩余 %.0fs < min_window %.0fs，结束加压（已有 %s 个采样）",
                        remaining,
                        min_window_s,
                        len(self.samples),
                    )
                    break
                iter_idx += 1
                # 每个 check 窗口内持续加压（工具退出则重拉），窗口结束采一次 metric/health
                if str(case.get("tool")) == "gpu_burn":
                    window_s = min(chunk_s, remaining, check_s if check_s > 0 else chunk_s)
                else:
                    window_s = min(check_s, remaining)
                window_s = max(min_window_s, float(window_s)) if remaining >= min_window_s else float(remaining)
                window_s = min(window_s, remaining)

                chunk_secs = max(1, int(round(min(chunk_s, window_s, remaining))))
                cmd = _expand_cmd(
                    str(case.get("cmd") or ""),
                    tools=tools,
                    gpus=gpus,
                    buffer_mib=buffer_mib,
                    chunk_secs=chunk_secs,
                )
                self.logger.info(
                    "==== ITER %s window=%.0fs remaining=%.0fs cmd=%s ====",
                    iter_idx,
                    window_s,
                    remaining,
                    cmd,
                )
                iter_dir = self.session_dir / "iters" / f"iter_{iter_idx:04d}"
                iter_dir.mkdir(parents=True, exist_ok=True)
                log_file = iter_dir / "workload.log"

                job = JobSpec(
                    name=case_id,
                    cmd=cmd,
                    duration_s=float(window_s),
                    no_restart=False,
                )

                t0 = time.time()
                jr = run_job_for_duration(
                    job,
                    log_file=log_file,
                    stop_event=self.stop_event,
                    logger=self.logger,
                    remaining_total_s=remaining,
                    stop_on_fail=not bool(self.args.continue_on_fail),
                )
                out_text = ""
                try:
                    out_text = log_file.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    out_text = ""

                value, parse_err = extract_metric(metric, out_text)
                clocks = _nvidia_clocks(self.logger)
                if not self._clock_baseline and clocks:
                    # Baseline after first workload warms GPUs
                    self._clock_baseline = clocks
                    self.logger.info(
                        "clock baseline: %s",
                        ", ".join(
                            "gpu%s sm=%s" % (c["index"], c.get("sm_mhz"))
                            for c in clocks
                        ),
                    )
                clock_issue = _clock_drop(self._clock_baseline, clocks, clock_ratio)

                health = check_round_health(
                    baseline_count=gpus,
                    dmesg_marker=self._dmesg_marker,
                    dmesg_pattern=dmesg_pattern,
                    logger=self.logger,
                    out_dir=iter_dir / "health",
                    stop_on_drop=bool(case.get("stop_on_drop", True)),
                )

                ok = bool(jr.ok) and bool(health.ok)
                reasons: List[str] = []
                if not jr.ok:
                    reasons.append("workload rc=%s %s" % (jr.last_rc, jr.error or ""))
                    ok = False
                if not health.ok:
                    reasons.extend(health.notes or ["health fail"])
                    ok = False
                if health.dmesg_hit:
                    # Treat AER/Xid hit as FAIL for stab cases (stricter than multi_stress)
                    reasons.append("dmesg: %s" % health.dmesg_hit)
                    ok = False
                if parse_err and metric not in ("none", "burn", "gpu_burn", ""):
                    # 窗口到点杀进程导致无完整输出：已有历史采样则本轮记 SKIP，不拉垮整场
                    if value is None and self.samples and jr.ok:
                        self.logger.warning(
                            "ITER %s metric skip (%s); keep prior samples",
                            iter_idx,
                            parse_err,
                        )
                        rec_skip = {
                            "iter": iter_idx,
                            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "elapsed_s": round(time.time() - t0, 1),
                            "metric_value": None,
                            "ok": True,
                            "skipped_metric": True,
                            "reasons": [parse_err],
                            "workload_rc": jr.last_rc,
                            "cmd": cmd,
                        }
                        self.samples.append(rec_skip)
                        write_json(iter_dir / "iter_result.json", rec_skip)
                        self._dmesg_marker = (
                            f"GPU_STAB_ITER_{iter_idx} {case_id} ts={now_ts()}"
                        )
                        write_dmesg_marker(self._dmesg_marker, self.logger)
                        continue
                    reasons.append(parse_err)
                    ok = False
                if clock_issue:
                    reasons.append("clock_drop: %s" % clock_issue)
                    ok = False

                rec = {
                    "iter": iter_idx,
                    "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "elapsed_s": round(time.time() - t0, 1),
                    "metric_value": value,
                    "ok": ok,
                    "reasons": reasons,
                    "workload_rc": jr.last_rc,
                    "dmesg_hit": health.dmesg_hit,
                    "gpu_current": health.gpu_current,
                    "cmd": cmd,
                    "log_file": str(log_file),
                }
                self.samples.append(rec)
                write_json(iter_dir / "iter_result.json", rec)
                self.logger.info(
                    "ITER %s ok=%s metric=%s reasons=%s",
                    iter_idx,
                    ok,
                    value,
                    reasons or "-",
                )
                if not ok:
                    self.failures.append("iter%s: %s" % (iter_idx, "; ".join(reasons) or "fail"))
                    self.exit_code = self.exit_code or 1
                    if not self.args.continue_on_fail:
                        break

                self._dmesg_marker = (
                    f"GPU_STAB_ITER_{iter_idx} {case_id} ts={now_ts()}"
                )
                write_dmesg_marker(self._dmesg_marker, self.logger)
        finally:
            self.stop_event.set()
            temp_mon.join(timeout=5)
            try:
                temp_mon.dump_summary(self.session_dir / "temps" / "temperature_summary.json")
            except Exception:
                pass
            self._write_summary(scenario, case, duration_s, fluct_limit, metric, start)

        return int(self.exit_code)

    def _write_summary(
        self,
        scenario: str,
        case: Dict[str, Any],
        duration_s: float,
        fluct_limit: float,
        metric: str,
        start: float,
    ) -> None:
        elapsed = time.time() - start
        values = [
            float(s["metric_value"])
            for s in self.samples
            if s.get("metric_value") is not None
        ]
        fluct = fluctuation_pct(values)
        fluct_fail = False
        if metric not in ("none", "burn", "gpu_burn", "") and fluct is not None:
            if fluct > float(fluct_limit):
                fluct_fail = True
                self.failures.append(
                    "fluctuation %.2f%% > %.2f%% (n=%s min=%.3f max=%.3f)"
                    % (fluct, fluct_limit, len(values), min(values), max(values))
                )
                self.exit_code = self.exit_code or 1
        elif metric not in ("none", "burn", "gpu_burn", "") and len(values) < 2:
            self.logger.warning("metric samples < 2，跳过波动判定（调试短跑常见）")

        status = "PASS" if self.exit_code == 0 and not self.failures else "FAIL"
        platform_case_id = case.get("case_id")
        item_id = case.get("item_id") or ("gpu.stab.%s" % scenario)
        summary = {
            "status": status,
            "exit_code": self.exit_code,
            "scenario": scenario,
            "item_id": item_id,
            "case_id": platform_case_id,
            "title": case.get("title"),
            "session_dir": str(self.session_dir),
            "planned_duration_s": duration_s,
            "actual_duration_s": round(elapsed, 1),
            "metric": metric,
            "metric_samples": values,
            "fluctuation_pct": fluct,
            "fluctuation_limit_pct": fluct_limit,
            "fluctuation_fail": fluct_fail,
            "iters": len(self.samples),
            "failures": self.failures,
            "samples": self.samples,
            "cmd_note": case.get("cmd_note"),
        }
        write_json(self.session_dir / "summary.json", summary)
        lines = [
            status,
            "scenario=%s" % scenario,
            "item_id=%s" % item_id,
            "case_id=%s" % (platform_case_id or ""),
            "exit_code=%s" % self.exit_code,
            "duration_s=%.1f/%.0f" % (elapsed, duration_s),
            "iters=%s" % len(self.samples),
            "fluctuation_pct=%s (limit %.1f)" % (
                ("%.2f" % fluct) if fluct is not None else "NA",
                fluct_limit,
            ),
            "session=%s" % self.session_dir,
        ]
        if self.failures:
            lines.append("failures:")
            lines.extend("  - %s" % f for f in self.failures)
        (self.session_dir / "RESULT.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.logger.info("SUMMARY %s", " ".join(lines[:6]))
