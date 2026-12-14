#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Periodic GPU performance samples: util, power, temperature, clocks, PCIe."""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from .utils import append_csv_row, nvidia_smi_perf, write_json


def _floats(rows: List[Dict[str, str]], key: str) -> List[Optional[float]]:
    out: List[Optional[float]] = []
    for row in rows:
        text = str(row.get(key, "")).strip()
        try:
            out.append(float(text))
        except ValueError:
            out.append(None)
    return out


def _series(rows: List[Dict[str, str]], key: str, digits: int = 0) -> str:
    vals = _floats(rows, key)
    parts: List[str] = []
    clean: List[float] = []
    for val in vals:
        if val is None:
            parts.append("-")
            continue
        clean.append(val)
        parts.append(f"{val:.{digits}f}" if digits else str(int(round(val))))
    if not clean:
        return "-"
    avg = sum(clean) / len(clean)
    avg_s = f"{avg:.{digits}f}" if digits else str(int(round(avg)))
    return ",".join(parts) + f" avg={avg_s}"


def format_perf_line(rows: List[Dict[str, str]]) -> str:
    if not rows:
        return "gpu=0"
    pcie = []
    for row in rows:
        gen = str(row.get("pcie_gen") or "").strip() or "-"
        width = str(row.get("pcie_width") or "").strip() or "-"
        pcie.append(f"{gen}x{width}")
    pcie_s = pcie[0] if pcie and all(item == pcie[0] for item in pcie) else ",".join(pcie)
    mem_total = str(rows[0].get("mem_total_mib") or "").strip() or "-"
    return (
        "gpu=%s util%%=%s mem%%=%s powerW=%s tempC=%s smMHz=%s memMHz=%s memMiB=%s/%s pcie=%s"
        % (
            len(rows),
            _series(rows, "util_gpu"),
            _series(rows, "util_mem"),
            _series(rows, "power_w"),
            _series(rows, "temp_c"),
            _series(rows, "sm_mhz"),
            _series(rows, "mem_mhz"),
            _series(rows, "mem_used_mib"),
            mem_total,
            pcie_s,
        )
    )


class PerfMonitor:
    CSV_HEADERS = [
        "ts",
        "elapsed_s",
        "index",
        "util_gpu",
        "util_mem",
        "temp_c",
        "power_w",
        "sm_mhz",
        "mem_mhz",
        "mem_used_mib",
        "mem_total_mib",
        "pcie_gen",
        "pcie_width",
    ]

    def __init__(
        self,
        *,
        interval_s: float,
        out_csv: Path,
        out_jsonl: Path,
        stop_event: threading.Event,
        logger: logging.Logger,
        enabled: bool = True,
    ) -> None:
        self.interval_s = max(5.0, float(interval_s))
        self.out_csv = out_csv
        self.out_jsonl = out_jsonl
        self.stop_event = stop_event
        self.logger = logger
        self.enabled = enabled
        self.samples: List[Dict] = []
        self.start_ts = time.time()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if not self.enabled:
            self.logger.info("GPU 性能采样已关闭")
            return
        self._thread = threading.Thread(target=self._loop, name="perf-monitor", daemon=True)
        self._thread.start()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread:
            self._thread.join(timeout=timeout)

    def sample_once(self) -> Dict:
        now = time.time()
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        elapsed = now - self.start_ts
        rows = nvidia_smi_perf(self.logger)
        for row in rows:
            csv_row = {"ts": ts, "elapsed_s": f"{elapsed:.0f}"}
            csv_row.update(row)
            append_csv_row(self.out_csv, self.CSV_HEADERS, csv_row)
        line = format_perf_line(rows)
        sample = {"ts": ts, "elapsed_s": elapsed, "gpus": rows, "summary": line}
        self.samples.append(sample)
        self._append_jsonl(sample)
        self.logger.info("perf elapsed=%.0fs %s", elapsed, line)
        return sample

    def _append_jsonl(self, sample: Dict) -> None:
        self.out_jsonl.parent.mkdir(parents=True, exist_ok=True)
        with self.out_jsonl.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(sample, ensure_ascii=False) + "\n")

    def _loop(self) -> None:
        try:
            self.sample_once()
        except Exception as exc:
            self.logger.warning("perf sample error: %s", exc)
        while not self.stop_event.wait(self.interval_s):
            try:
                self.sample_once()
            except Exception as exc:
                self.logger.warning("perf sample error: %s", exc)

    def dump_summary(self, path: Path) -> None:
        write_json(path, {"count": len(self.samples), "last": self.samples[-1] if self.samples else {}})
