# -*- coding: utf-8 -*-
"""lane margin keeps lane measurements in summary.json."""

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from argparse import Namespace

from comm.lane_margin_report import ensure_lane_margin_summary
from comm.result_contract import build_entry_result, write_entry_result


_RAW = """lm 6 5 1
sid:6, pid:5, rec_num:1, timing_threshold:0.30, vol_threshold:30
Please wait for about 30 seconds...
lane 0: timing [-0.29, 0.23]--pass, voltage [-101.75, 105.45]--pass
lane 1: timing [-0.02, 0.23]--fail, voltage [-101.75, 105.45]--pass
"""


class LaneMarginResultTest(unittest.TestCase):
    def test_remote_budget_is_not_tied_to_a_port_count(self):
        from comm.lane_margin_test import (
            _port_stall_s,
            _remote_stream_timeout,
            lane_margin_controller_budget,
        )

        budget = _remote_stream_timeout(Namespace(timeout=40, count=1))
        self.assertEqual(budget, 86400)
        self.assertGreater(budget, 900)
        self.assertEqual(
            _remote_stream_timeout(Namespace(timeout=40, count=2)),
            budget * 2,
        )
        self.assertGreater(_port_stall_s(Namespace(timeout=40)), 150)
        self.assertGreater(
            lane_margin_controller_budget(timeout=70, count=1),
            budget,
        )

    def test_result_json_points_at_summary_without_lane_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_path = os.path.join(tmp, "summary.json")
            with open(summary_path, "w", encoding="utf-8") as fh:
                json.dump({"overview": {"result": "FAIL", "ports_total": 1}}, fh)
            payload = build_entry_result(
                entry="lane_margin_main",
                status="FAIL",
                exit_code=1,
                artifacts=[summary_path],
            )
            write_entry_result(tmp, payload)
            with open(os.path.join(tmp, "result.json"), encoding="utf-8") as fh:
                saved = json.load(fh)
        self.assertEqual(saved["artifacts"], ["summary.json"])
        self.assertEqual(saved["cases"], [])
        self.assertEqual(saved["metrics"], {})

    def test_controller_timeout_keeps_completed_skip(self):
        source = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "comm", "lane_margin_test.py",
        )
        with open(source, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn('if result in ("PASS", "SKIP"):', text)

    def test_missing_summary_or_non_pass_port_fails_zero_rc(self):
        from comm.lane_margin_entry import apply_lane_margin_summary

        rc, overview = apply_lane_margin_summary(0, {})
        self.assertEqual(rc, 1)
        self.assertEqual(overview, "")
        rc, overview = apply_lane_margin_summary(0, {
            "overview": {"result": "PASS"},
            "ports": [{"result": "PASS"}, {"result": ""}],
        })
        self.assertEqual(rc, 1)
        rc, overview = apply_lane_margin_summary(0, {
            "overview": {"result": "SKIP"},
            "ports": [],
        })
        self.assertEqual(rc, 0)
        self.assertEqual(overview, "SKIP")
        rc, _overview = apply_lane_margin_summary(0, {
            "overview": {"result": "PASS"},
            "ports": [{"result": "PASS"}],
        })
        self.assertEqual(rc, 0)

    def test_raw_only_run_rebuilds_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = os.path.join(tmp, "raw")
            os.makedirs(raw)
            path = os.path.join(raw, "lm_idx0_sid0_DSP_stn6_port52_pid5_rec1.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(_RAW)
            summary = ensure_lane_margin_summary(tmp)
            self.assertTrue(os.path.isfile(os.path.join(tmp, "summary.json")))
            self.assertTrue(os.path.isfile(os.path.join(tmp, "console_result.txt")))
            self.assertTrue(summary.get("rebuilt_from_raw"))
            self.assertEqual(len(summary.get("ports") or []), 1)
            self.assertEqual(summary["ports"][0]["result"], "FAIL")
            self.assertIn("lane 1:", summary["ports"][0]["lanes"][1])


if __name__ == "__main__":
    unittest.main()
