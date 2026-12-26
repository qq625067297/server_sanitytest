#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import logging
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core_path import ensure_project_root  # noqa: E402

ensure_project_root()

from lt_stress.multi_stress.core.temp_monitor import TempMonitor  # noqa: E402
from lt_stress.multi_stress.core.utils import (  # noqa: E402
    clock_drop_messages,
    parse_gpu_temp_csv,
    parse_switch_clocks,
    parse_switch_pvt,
)


PVT_GETALL = """
PVT[0], TS[0] a08 -- 70.160698
PVT[0], TS[1] a2e -- 72.207352
PVT[0], VM[0] 31bf -- 0.879346
PVT[1], TS[0] a08 -- 70.160698
PVT[1], PD[1] 21f -- 10.039742
Max TS 72.799805, Max VM 0.879346, Max PD 10.076857
"""

SYSINFO = """
YUNDU_CPU_CLK:         500000000
CPU_CLK_SEL_BIT is  0 -- PLL2, CPU run on 500MHz
APB_CLK_SEL_BIT is  0 -- 125MHz
XBAR_CLK_SEL_BIT is 1 -- PLL1, XBAR run on 1200MHz
"""


class SwitchEnvCollectTest(unittest.TestCase):
    def test_parse_pvt_getall_ts_only(self):
        fields = parse_switch_pvt(PVT_GETALL)
        self.assertEqual(fields["pvt0_ts0"], "70.160698")
        self.assertEqual(fields["pvt0_ts1"], "72.207352")
        self.assertEqual(fields["pvt1_ts0"], "70.160698")
        self.assertEqual(fields["max_ts"], "72.799805")
        self.assertNotIn("vm", "".join(fields.keys()).lower())

    def test_parse_legacy_temp(self):
        fields = parse_switch_pvt("Junction Temp: 45.5C")
        self.assertEqual(fields["junction_temp"], "45.5")

    def test_parse_sysinfo_clocks(self):
        clocks = parse_switch_clocks(SYSINFO)
        self.assertEqual(clocks["cpu"], 500.0)
        self.assertEqual(clocks["apb"], 125.0)
        self.assertEqual(clocks["xbar"], 1200.0)

    def test_clock_drop_below_first_sample(self):
        base = {"cpu": 500.0, "apb": 125.0, "xbar": 1200.0}
        same = clock_drop_messages("0", "SD85144", base, dict(base))
        self.assertEqual(same, [])
        dropped = clock_drop_messages(
            "0",
            "SD85144",
            base,
            {"cpu": 500.0, "apb": 125.0, "xbar": 1000.0},
        )
        self.assertEqual(len(dropped), 1)
        self.assertIn("xbar", dropped[0])
        self.assertIn("1200MHz -> 1000MHz", dropped[0])
        higher = clock_drop_messages(
            "1",
            "SD85144",
            base,
            {"cpu": 500.0, "apb": 125.0, "xbar": 1250.0},
        )
        self.assertEqual(higher, [])

    def test_monitor_logs_clock_drop(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log = logging.getLogger("test_sw_clock_drop")
            log.handlers.clear()
            log.setLevel(logging.INFO)
            log.propagate = False
            records = []

            class _H(logging.Handler):
                def emit(self, record):
                    records.append(record)

            log.addHandler(_H())
            mon = TempMonitor(
                interval_s=60,
                out_csv=root / "temperature.csv",
                out_jsonl=root / "temperature.jsonl",
                stop_event=threading.Event(),
                logger=log,
                enable_switch=True,
                diag_zip="",
                extract_base=root / "diag",
            )
            mon._note_clocks("0", "SD85144", {"cpu": 500.0, "apb": 125.0, "xbar": 1200.0})
            mon._note_clocks("0", "SD85144", {"cpu": 500.0, "apb": 125.0, "xbar": 900.0})
            warnings = [r.getMessage() for r in records if r.levelno == logging.WARNING]
            errors = [r.getMessage() for r in records if r.levelno >= logging.ERROR]
            self.assertEqual(len(warnings), 1)
            self.assertEqual(errors, [])
            self.assertIn("below first sample", warnings[0])
            self.assertIn("record only", warnings[0])
            self.assertEqual(len(mon.clock_drops), 1)

    def test_debug_baseline_is_first_sample(self):
        base = {"cpu": 400.0, "apb": 100.0, "xbar": 1000.0}
        same = clock_drop_messages("0", "SD85144", base, dict(base))
        self.assertEqual(same, [])
        dropped = clock_drop_messages(
            "0",
            "SD85144",
            base,
            {"cpu": 400.0, "apb": 100.0, "xbar": 800.0},
        )
        self.assertEqual(len(dropped), 1)
        self.assertIn("1000MHz -> 800MHz", dropped[0])

    def test_parse_gpu_temp_csv(self):
        rows = parse_gpu_temp_csv(
            "0, NVIDIA A100, GPU-aaa, 45\n"
            "1, NVIDIA A100, GPU-bbb, [N/A]\n"
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["index"], "0")
        self.assertEqual(rows[0]["temp_c"], "45")
        self.assertEqual(rows[1]["temp_c"], "")

    def test_monitor_writes_gpu_temp_when_present(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log = logging.getLogger("test_gpu_temp")
            log.handlers.clear()
            log.setLevel(logging.INFO)
            log.propagate = False
            mon = TempMonitor(
                interval_s=60,
                out_csv=root / "temperature.csv",
                out_jsonl=root / "temperature.jsonl",
                stop_event=threading.Event(),
                logger=log,
                enable_switch=False,
                enable_gpu=True,
                diag_zip="",
                extract_base=root / "diag",
            )
            mon._sample_gpus = lambda: [  # type: ignore
                {"index": "0", "name": "NVIDIA A100", "uuid": "GPU-aaa", "temp_c": "46"}
            ]
            sample = mon.sample_once()
            self.assertEqual(sample["gpus"][0]["temp_c"], "46")
            text = (root / "gpu_temperature.csv").read_text(encoding="utf-8")
            self.assertIn("gpu_temp_c", text)
            self.assertIn("46", text)
            mon.dump_summary(root / "temperature_summary.json")
            summary = (root / "temperature_summary.json").read_text(encoding="utf-8")
            self.assertIn("46", summary)

    def test_monitor_skips_gpu_csv_when_absent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log = logging.getLogger("test_gpu_absent")
            log.handlers.clear()
            log.setLevel(logging.INFO)
            log.propagate = False
            mon = TempMonitor(
                interval_s=60,
                out_csv=root / "temperature.csv",
                out_jsonl=root / "temperature.jsonl",
                stop_event=threading.Event(),
                logger=log,
                enable_switch=False,
                enable_gpu=True,
                diag_zip="",
                extract_base=root / "diag",
            )
            mon._sample_gpus = lambda: []  # type: ignore
            sample = mon.sample_once()
            self.assertEqual(sample["gpus"], [])
            self.assertFalse((root / "gpu_temperature.csv").exists())


if __name__ == "__main__":
    unittest.main()
