#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .utils import (
    append_csv_row,
    clock_drop_messages,
    ensure_diagnostics,
    nvidia_smi_temps,
    read_switch_pvt,
    read_switch_sysinfo,
    resolve_switch_indices,
    write_json,
)


def _fmt_clocks(clocks: Dict[str, float]) -> str:
    if not clocks:
        return "NA"
    return ";".join("%s=%.0fMHz" % (k, float(v)) for k, v in sorted(clocks.items()))


class TempMonitor:
    """周期性采集全部 Switch 温度与频率；有 GPU 时同时记录 GPU 温度。

    Switch 温度：`diagnostics -i N pvt getall`
    Switch 频率：`diagnostics -i N sysinfo` 的 CPU/APB/XBAR MHz
    GPU 温度：`nvidia-smi` 的 temperature.gpu；没有 GPU 则跳过
    频率以该 Switch 首次成功采样为基线。调试版本可以不是常见的 1200MHz。
    之后频率低于基线，或其他采集异常，只记日志，不改压测判定，也不中断执行。
    """

    GPU_CSV_HEADERS = [
        "ts",
        "elapsed_s",
        "gpu_index",
        "gpu_name",
        "gpu_uuid",
        "gpu_temp_c",
    ]

    CSV_HEADERS = [
        "ts",
        "elapsed_s",
        "switch_index",
        "switch_name",
        "switch_id",
        "switch_pci",
        "switch_nvme",
        "switch_temps",
        "switch_clocks",
        "switch_raw_snip",
    ]

    def __init__(
        self,
        *,
        interval_s: float,
        out_csv: Path,
        out_jsonl: Path,
        stop_event: threading.Event,
        logger: logging.Logger,
        enable_switch: bool = True,
        enable_gpu: bool = True,
        diag_zip: str = "",
        extract_base: Optional[Path] = None,
        suite_logger: Optional[logging.Logger] = None,
    ) -> None:
        self.interval_s = max(10.0, float(interval_s))
        self.out_csv = out_csv
        self.out_jsonl = out_jsonl
        self.stop_event = stop_event
        self.logger = logger
        self.suite_logger = suite_logger
        self.enable_switch = enable_switch
        self.enable_gpu = enable_gpu
        self.gpu_csv = out_csv.parent / "gpu_temperature.csv"
        self.diag_zip = diag_zip
        self.extract_base = extract_base
        self._thread: Optional[threading.Thread] = None
        self._diagnostics: Optional[Path] = None
        self._switches: Optional[List[Dict[str, str]]] = None
        self.samples: List[Dict] = []
        self.start_ts = time.time()
        self.clock_baseline: Dict[str, Dict[str, float]] = {}
        self.clock_drops: List[str] = []
        self._gpu_seen = False
        self._gpu_absent_logged = False

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="temp-monitor", daemon=True)
        self._thread.start()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread:
            self._thread.join(timeout=timeout)

    def _ensure_switches(self) -> List[Dict[str, str]]:
        if self._diagnostics is None:
            base = self.extract_base or Path("/tmp/multi_stress_diag")
            self._diagnostics = ensure_diagnostics(Path(self.diag_zip or ""), base, self.logger)
        if self._switches is None:
            # 始终采集 diagnostics --list 列出的全部 Switch
            self._switches = resolve_switch_indices(
                self._diagnostics,
                "all",
                logger=self.logger,
            )
            write_json(
                self.out_csv.parent / "switches_list.json",
                {"selector": "all", "switches": self._switches},
            )
        return self._switches

    def _log_record(self, msg: str) -> None:
        # WARNING keeps the anomaly visible without looking like a run failure.
        self.logger.warning("%s", msg)
        if self.suite_logger is not None and self.suite_logger is not self.logger:
            self.suite_logger.warning("%s", msg)

    def _note_clocks(self, index: str, name: str, clocks: Dict[str, float]) -> None:
        if not clocks:
            return
        base = self.clock_baseline.get(index)
        if not base:
            self.clock_baseline[index] = dict(clocks)
            self.logger.info(
                "SW clock baseline index=%s name=%s %s",
                index,
                name or "-",
                _fmt_clocks(clocks),
            )
            return
        for msg in clock_drop_messages(index, name, base, clocks):
            self.clock_drops.append(msg)
            self._log_record(msg)

    def _sample_switches(self) -> List[Dict[str, Any]]:
        if not self.enable_switch:
            return []
        try:
            switches = self._ensure_switches()
        except Exception as e:
            self.logger.warning("switch list/resolve failed: %s", e)
            return [{"index": "?", "name": "error", "error": str(e), "fields": {}, "clocks": {}, "raw_snip": str(e)}]

        out: List[Dict[str, Any]] = []
        assert self._diagnostics is not None
        for sw in switches:
            idx = int(sw.get("index", 0))
            name = sw.get("name", "")
            clocks: Dict[str, float] = {}
            try:
                raw, fields = read_switch_pvt(self._diagnostics, index=idx, logger=self.logger)
                snip = " ".join(raw.split())[:200]
            except Exception as e:
                fields = {}
                snip = str(e)
                self.logger.warning("switch index=%s pvt failed: %s", idx, e)
            try:
                _raw_clk, clocks = read_switch_sysinfo(
                    self._diagnostics, index=idx, logger=self.logger
                )
                if not clocks:
                    self.logger.warning("switch index=%s sysinfo clocks not parsed", idx)
            except Exception as e:
                clocks = {}
                self.logger.warning("switch index=%s sysinfo failed: %s", idx, e)
            self._note_clocks(str(idx), name, clocks)
            out.append(
                {
                    "index": str(idx),
                    "name": name,
                    "pci": sw.get("pci", ""),
                    "nvme": sw.get("nvme", ""),
                    "switch_id": sw.get("switch_id", ""),
                    "fields": fields,
                    "clocks": clocks,
                    "raw_snip": snip,
                }
            )
        return out

    def _sample_gpus(self) -> List[Dict[str, str]]:
        if not self.enable_gpu:
            return []
        try:
            rows = nvidia_smi_temps(self.logger)
        except Exception as e:
            self.logger.warning("gpu temp sample failed: %s", e)
            return []
        usable = [r for r in rows if str(r.get("temp_c") or "").strip()]
        if usable:
            self._gpu_seen = True
            return usable
        if not self._gpu_absent_logged:
            self.logger.info("GPU temp sample skipped: no GPU temperature")
            self._gpu_absent_logged = True
        return []

    def _write_gpu_rows(self, ts: str, elapsed: float, gpus: List[Dict[str, str]]) -> str:
        if not gpus:
            return "NA" if not self._gpu_seen else "none"
        for g in gpus:
            append_csv_row(
                self.gpu_csv,
                self.GPU_CSV_HEADERS,
                {
                    "ts": ts,
                    "elapsed_s": f"{elapsed:.0f}",
                    "gpu_index": g.get("index", ""),
                    "gpu_name": g.get("name", ""),
                    "gpu_uuid": g.get("uuid", ""),
                    "gpu_temp_c": g.get("temp_c", ""),
                },
            )
        return " | ".join(
            "idx=%s temp=%sC" % (g.get("index", ""), g.get("temp_c", ""))
            for g in gpus
        )

    def sample_once(self) -> Dict:
        now = time.time()
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        elapsed = now - self.start_ts
        switch_samples = self._sample_switches()
        gpu_samples = self._sample_gpus()
        gpu_summary = self._write_gpu_rows(ts, elapsed, gpu_samples)

        if not switch_samples:
            row = {
                "ts": ts,
                "elapsed_s": f"{elapsed:.0f}",
                "switch_index": "",
                "switch_name": "",
                "switch_id": "",
                "switch_pci": "",
                "switch_nvme": "",
                "switch_temps": "NA",
                "switch_clocks": "NA",
                "switch_raw_snip": "",
            }
            append_csv_row(self.out_csv, self.CSV_HEADERS, row)
            sample = {
                "ts": ts,
                "elapsed_s": elapsed,
                "switches": [],
                "switch_summary": "NA",
                "gpus": gpu_samples,
                "gpu_summary": gpu_summary,
            }
            self.samples.append(sample)
            self._append_jsonl(sample)
            self.logger.info("TEMP sample elapsed=%.0fs switch=NA gpu=%s", elapsed, gpu_summary)
            return sample

        for s in switch_samples:
            fields = s.get("fields") or {}
            sw_temps = ";".join(f"{k}={v}" for k, v in sorted(fields.items())) or "NA"
            row = {
                "ts": ts,
                "elapsed_s": f"{elapsed:.0f}",
                "switch_index": s.get("index", ""),
                "switch_name": s.get("name", ""),
                "switch_id": s.get("switch_id", ""),
                "switch_pci": s.get("pci", ""),
                "switch_nvme": s.get("nvme", ""),
                "switch_temps": sw_temps,
                "switch_clocks": _fmt_clocks(s.get("clocks") or {}),
                "switch_raw_snip": s.get("raw_snip", ""),
            }
            append_csv_row(self.out_csv, self.CSV_HEADERS, row)

        switch_summary = " | ".join(
            "idx={i}/{n} pci={p} temp={f} clk={c}".format(
                i=s.get("index"),
                n=s.get("name"),
                p=s.get("pci") or "-",
                f=(";".join(f"{k}={v}" for k, v in sorted((s.get("fields") or {}).items())) or "NA"),
                c=_fmt_clocks(s.get("clocks") or {}),
            )
            for s in switch_samples
        )
        sample = {
            "ts": ts,
            "elapsed_s": elapsed,
            "switches": switch_samples,
            "switch_summary": switch_summary,
            "gpus": gpu_samples,
            "gpu_summary": gpu_summary,
        }
        self.samples.append(sample)
        self._append_jsonl(sample)
        self.logger.info(
            "TEMP sample elapsed=%.0fs switch=%s gpu=%s",
            elapsed,
            switch_summary,
            gpu_summary,
        )
        return sample

    def _append_jsonl(self, sample: Dict) -> None:
        self.out_jsonl.parent.mkdir(parents=True, exist_ok=True)
        with self.out_jsonl.open("a", encoding="utf-8") as f:
            import json

            f.write(json.dumps(sample, ensure_ascii=False) + "\n")

    def _loop(self) -> None:
        try:
            self.sample_once()
        except Exception as e:
            self.logger.warning("temp sample error: %s", e)
        while not self.stop_event.wait(self.interval_s):
            try:
                self.sample_once()
            except Exception as e:
                self.logger.warning("temp sample error: %s", e)

    def dump_summary(self, path: Path) -> None:
        peak = None
        for sample in self.samples:
            for gpu in sample.get("gpus") or []:
                try:
                    temp = float(gpu.get("temp_c"))
                except (TypeError, ValueError):
                    continue
                if peak is None or temp > peak:
                    peak = temp
        write_json(
            path,
            {
                "count": len(self.samples),
                "clock_baseline": self.clock_baseline,
                "clock_drops": self.clock_drops,
                "gpu_peak_c": peak,
                "samples": self.samples[-24:],
            },
        )
