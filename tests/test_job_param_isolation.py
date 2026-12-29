# -*- coding: utf-8 -*-
"""Shared job reboot.mode/count must not leak into other entries."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from comm.job_config import flatten_job, isolate_entry_job_params, load_job_config
from comm.workflow import (
    extract_workflow,
    merge_step_flat,
    normalize_workflow_steps,
    pin_step_crosslink_config,
)


class JobParamIsolationTest(unittest.TestCase):
    def test_shared_workflow_job_keeps_reboot_defaults_on_reboot_only(self):
        loaded = load_job_config("comm/config/workflow_sanitytest.yaml")
        flat = loaded["flat"]
        self.assertEqual(flat.get("mode"), "warm")
        self.assertEqual(flat.get("count"), 5)

        inband = isolate_entry_job_params("flashfw_inband_main", flat)
        self.assertNotIn("mode", inband)
        self.assertNotIn("count", inband)

        lane = isolate_entry_job_params("lane_margin_main", flat)
        self.assertNotIn("count", lane)
        self.assertNotIn("mode", lane)

        reboot = isolate_entry_job_params("reboot_main", flat)
        self.assertEqual(reboot.get("mode"), "warm")
        self.assertEqual(reboot.get("count"), 5)

    def test_workflow_steps_keep_own_mode_and_lane_margin_default_count(self):
        loaded = load_job_config("comm/config/workflow_sanitytest.yaml")
        job = loaded["data"]
        base = loaded["flat"]
        steps = {s["id"]: s for s in normalize_workflow_steps(extract_workflow(job))}

        def merged(step_id):
            step = steps[step_id]
            out = merge_step_flat(base, step.get("flat") or {})
            pin_step_crosslink_config(job, step.get("flat") or {}, out, step["entry"])
            return isolate_entry_job_params(
                step["entry"], out, step_flat=step.get("flat") or {},
            )

        inband = merged("flash_inband_cycle")
        self.assertEqual(inband.get("mode"), "cycle")
        self.assertEqual(inband.get("cycles"), 5)

        lane = merged("lane_margin")
        self.assertNotIn("count", lane)

        warm = merged("reboot_warm")
        self.assertEqual(warm.get("mode"), "warm")
        self.assertEqual(warm.get("count"), 5)

        cold = merged("reboot_dc")
        self.assertEqual(cold.get("mode"), "cold")

    def test_lane_margin_step_count_override_is_kept(self):
        step_flat = flatten_job({"count": 2})
        merged = {"count": 5, "host": "dut"}
        out = isolate_entry_job_params(
            "lane_margin_main", merged, step_flat=step_flat,
        )
        self.assertEqual(out.get("count"), 2)


if __name__ == "__main__":
    unittest.main()
