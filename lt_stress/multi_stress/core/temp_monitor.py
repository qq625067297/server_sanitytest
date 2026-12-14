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
    ensure_diagnostics,
    read_switch_pvt,
    resolve_switch_indices,
    write_json,
)


class TempMonitor:
    """周期性采集全部 Switch 温度（diagnostics --list + pvt）。不采集 GPU 温度。"""

    CSV_HEADERS = [
        "ts",
        "elapsed_s",
        "switch_index",
        "switch_name",
        "switch_id",
        "switch_pci",
        "switch_nvme",
        "switch_temps",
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
        diag_zip: str = "",
        extract_base: Optional[Path] = None,
    ) -> None:
        self.interval_s = max(10.0, float(interval_s))
        self.out_csv = out_csv
        self.out_jsonl = out_jsonl
        self.stop_event = stop_event
        self.logger = logger
        self.enable_switch = enable_switch
        self.diag_zip = diag_zip
        self.extract_base = extract_base
        self._thread: Optional[threading.Thread] = None
        self._diagnostics: Optional[Path] = None
        self._switches: Optional[List[Dict[str, str]]] = None
        self.samples: List[Dict] = []
        self.start_ts = time.time()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="temp-monitor", daemon=True)
        self._thread.start()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread:
            self._thread.join(timeout=timeout)

    def _ensure_switches(self) -> List[Dict[str, str]]:
        if self._diagnostics is None:
            base = self.extract_base or Path("/tmp/multi_stress_diag")
            self._diagnostics = ensure_diagnostics(Path(self.diag_zip), base, self.logger)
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

    def _sample_switches(self) -> List[Dict[str, Any]]:
        if not (self.enable_switch and self.diag_zip):
            return []
        try:
            switches = self._ensure_switches()
        except Exception as e:
            self.logger.warning("switch list/resolve failed: %s", e)
            return [{"index": "?", "name": "error", "error": str(e), "fields": {}, "raw_snip": str(e)}]

        out: List[Dict[str, Any]] = []
        assert self._diagnostics is not None
        for sw in switches:
            idx = int(sw.get("index", 0))
            try:
                raw, fields = read_switch_pvt(self._diagnostics, index=idx, logger=self.logger)
                snip = " ".join(raw.split())[:200]
            except Exception as e:
                fields = {}
                snip = str(e)
                self.logger.warning("switch index=%s pvt failed: %s", idx, e)
            out.append(
                {
                    "index": str(idx),
                    "name": sw.get("name", ""),
                    "pci": sw.get("pci", ""),
                    "nvme": sw.get("nvme", ""),
                    "switch_id": sw.get("switch_id", ""),
                    "fields": fields,
                    "raw_snip": snip,
                }
            )
        return out

    def sample_once(self) -> Dict:
        now = time.time()
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        elapsed = now - self.start_ts
        switch_samples = self._sample_switches()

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
                "switch_raw_snip": "",
            }
            append_csv_row(self.out_csv, self.CSV_HEADERS, row)
            sample = {"ts": ts, "elapsed_s": elapsed, "switches": [], "switch_summary": "NA"}
            self.samples.append(sample)
            self._append_jsonl(sample)
            self.logger.info("TEMP sample elapsed=%.0fs switch=NA", elapsed)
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
                "switch_raw_snip": s.get("raw_snip", ""),
            }
            append_csv_row(self.out_csv, self.CSV_HEADERS, row)

        switch_summary = " | ".join(
            "idx={i}/{n} pci={p} {f}".format(
                i=s.get("index"),
                n=s.get("name"),
                p=s.get("pci") or "-",
                f=(";".join(f"{k}={v}" for k, v in sorted((s.get("fields") or {}).items())) or "NA"),
            )
            for s in switch_samples
        )
        sample = {
            "ts": ts,
            "elapsed_s": elapsed,
            "switches": switch_samples,
            "switch_summary": switch_summary,
        }
        self.samples.append(sample)
        self._append_jsonl(sample)
        self.logger.info("TEMP sample elapsed=%.0fs switch=%s", elapsed, switch_summary)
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
        write_json(path, {"count": len(self.samples), "samples": self.samples[-24:]})
