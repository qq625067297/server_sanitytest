# -*- coding: utf-8 -*-
"""Traffic-time Switch link watch: a recovered lane drop is still a fault."""
import os
import unittest

from comm.job_config import flatten_job
from comm.switch_link_watch import (
    attribute_faults,
    compare_links,
    load_baseline_links,
    parse_sample,
)
from comm.workflow import extract_workflow, normalize_workflow_steps


class SwitchLinkWatchTest(unittest.TestCase):
    def test_width_drop_and_lost_are_faults(self):
        baseline = [
            {
                "bdf": "0000:82:00.0",
                "type": "DSP",
                "switchid": 2,
                "parent": "0000:81:00.0",
                "width": 16,
                "speed": 32.0,
            },
            {
                "bdf": "0000:83:00.0",
                "type": "EP",
                "switchid": 2,
                "parent": "0000:82:00.0",
                "width": 16,
                "speed": 32.0,
            },
        ]
        sample = parse_sample(
            "0000:82:00.0 8 32.0 GT/s\n"
            "0000:83:00.0 MISSING -\n"
        )
        faults = compare_links(baseline, sample)
        issues = {(item["bdf"], item["issue"]) for item in faults}
        self.assertIn(("0000:82:00.0", "width"), issues)
        self.assertIn(("0000:83:00.0", "lost"), issues)

    def test_gpu_speed_drop_is_not_a_switch_fault(self):
        baseline = [{
            "bdf": "0000:83:00.0",
            "type": "EP",
            "switchid": 2,
            "parent": "0000:82:00.0",
            "width": 16,
            "speed": 32.0,
        }]
        sample = parse_sample("0000:83:00.0 16 2.5 GT/s\n")
        self.assertEqual(compare_links(baseline, sample), [])

    def test_dsp_speed_drop_is_a_fault(self):
        baseline = [{
            "bdf": "0000:82:00.0",
            "type": "DSP",
            "switchid": 2,
            "parent": "0000:81:00.0",
            "width": 16,
            "speed": 32.0,
        }]
        sample = parse_sample("0000:82:00.0 16 2.5 GT/s\n")
        faults = compare_links(baseline, sample)
        self.assertEqual(faults[0]["issue"], "speed")

    def test_attribute_uses_port_map(self):
        faults = [{
            "bdf": "0000:82:00.0",
            "type": "DSP",
            "switchid": 2,
            "parent": "0000:81:00.0",
            "detail": "DSP 0000:82:00.0 width x16 -> x8",
        }]
        port_bdf = {
            "maps": [{
                "switch_index": 2,
                "ports": [{"port": 4, "bdf": "0000:82:00.0"}],
            }]
        }
        lines = attribute_faults(faults, port_bdf)
        self.assertIn("sw-2", lines[0])
        self.assertIn("port 4", lines[0])
        self.assertIn("0000:82:00.0", lines[0])

    def test_baseline_skips_root_port(self):
        path = os.path.join(os.path.dirname(__file__), "_std_watch.json")
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    '[{"device_bdf":"0000:80:01.1","type":"Root Port","current_width":"x16"},'
                    '{"device_bdf":"0000:81:00.0","type":"USP","switchid":0,'
                    '"current_width":"x16","current_speed":"32GT/s"}]'
                )
            rows = load_baseline_links(path)
        finally:
            if os.path.exists(path):
                os.remove(path)
        self.assertEqual([row["bdf"] for row in rows], ["0000:81:00.0"])
        self.assertEqual(rows[0]["width"], 16)


class SwitchReleaseWorkflowTest(unittest.TestCase):
    def test_default_workflow_enables_switch_release_steps(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "comm", "config", "workflow.yaml")
        import yaml
        with open(path, "r", encoding="utf-8") as fh:
            job = yaml.safe_load(fh)
        self.assertEqual(job.get("crosslink"), "auto")
        steps = normalize_workflow_steps(extract_workflow(job))
        ids = [step["id"] for step in steps]
        for need in (
            "flash_inband_cycle",
            "crosslink_fun",
            "lane_margin",
            "switch_stress",
        ):
            self.assertIn(need, ids)
        self.assertLess(ids.index("lane_margin"), ids.index("switch_stress"))
        self.assertLess(ids.index("switch_stress"), ids.index("gpu_perf"))
        flat = flatten_job(job)
        self.assertEqual(flat.get("crosslink"), "auto")


if __name__ == "__main__":
    unittest.main()
