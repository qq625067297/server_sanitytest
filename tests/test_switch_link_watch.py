# -*- coding: utf-8 -*-
"""Traffic-time Switch link watch: a recovered lane drop is still a fault."""
import os
import unittest

from comm.job_config import flatten_job
from comm.switch_link_watch import (
    attribute_faults,
    compare_links,
    gpu_speed_ignore_bdfs,
    load_baseline_links,
    parse_sample,
    sample_command,
    sample_timeout_s,
)
from comm.workflow import extract_workflow, merge_step_flat, normalize_workflow_steps


class SwitchLinkWatchTest(unittest.TestCase):
    def test_sample_timeout_is_not_reported_as_missing_width(self):
        cmd = sample_command(["0000:82:00.0"])
        self.assertIn("timeout 5 cat", cmd)
        self.assertIn("exit 124", cmd)
        self.assertGreaterEqual(sample_timeout_s(4), 10 + 15 * 4)
        parsed = parse_sample("0000:82:00.0 - -\n")
        self.assertIsNone(parsed["0000:82:00.0"]["width"])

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

    def test_gpu_parent_dsp_idle_speed_drop_is_ignored(self):
        baseline = [{
            "bdf": "0000:82:00.0",
            "type": "DSP",
            "switchid": 2,
            "parent": "0000:81:00.0",
            "width": 16,
            "speed": 32.0,
        }]
        sample = parse_sample("0000:82:00.0 16 2.5 GT/s\n")
        self.assertEqual(compare_links(baseline, sample, {"0000:82:00.0"}), [])
        width_sample = parse_sample("0000:82:00.0 8 32.0 GT/s\n")
        width_faults = compare_links(baseline, width_sample, {"0000:82:00.0"})
        self.assertEqual(width_faults[0]["issue"], "width")

    def test_gpu_speed_ignore_includes_parent_dsp(self):
        path = os.path.join(os.path.dirname(__file__), "_std_gpu_watch.json")
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    '[{"device_bdf":"0000:83:00.0","type":"EP","parent":"0000:82:00.0",'
                    '"class_code":"0x030000","vendor_id":"0x10de","children":[]},'
                    '{"device_bdf":"0000:82:00.0","type":"DSP","parent":"0000:81:00.0",'
                    '"children":["0000:83:00.0"]}]'
                )
            ignored = gpu_speed_ignore_bdfs(path)
        finally:
            if os.path.exists(path):
                os.remove(path)
        self.assertIn("0000:83:00.0", ignored)
        self.assertIn("0000:82:00.0", ignored)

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

    def test_failed_samples_are_not_a_clean_watch(self):
        from comm.switch_link_watch import LinkWatch

        watch = LinkWatch(
            None, "192.0.2.10", "root", "x",
            [{"bdf": "0000:81:00.0", "type": "USP", "width": 16, "speed": 32.0}],
        )
        watch.sample_errors = 2
        faults = watch.stop()
        self.assertTrue(any(item.get("issue") == "sample" for item in faults))
        watch.samples_ok = 1
        self.assertFalse(any(item.get("issue") == "sample" for item in watch.stop()))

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
        path = os.path.join(root, "comm", "config", "workflow_sanitytest.yaml")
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
        by_id = {step["id"]: step for step in steps}
        for step_id in (
            "switchinfo_baseline",
            "reboot_warm",
            "reboot_dc",
            "reboot_ac",
            "switch_stress",
            "gpu_perf",
            "mixed",
            "multi",
            "lt_loop",
        ):
            merged = merge_step_flat(flat, by_id[step_id].get("flat") or {})
            self.assertEqual(merged.get("crosslink"), "auto", step_id)

    def test_step_crosslink_overrides_global(self):
        flat = {"crosslink": "auto", "host": "dut"}
        inherited = merge_step_flat(flat, {"mode": "warm"})
        self.assertEqual(inherited.get("crosslink"), "auto")
        overridden = merge_step_flat(flat, {"crosslink": "0 20 0 1 4 0"})
        self.assertEqual(overridden.get("crosslink"), "0 20 0 1 4 0")
        self.assertEqual(flatten_job({"crosslink": [0, 20, 0, 1, 4, 0]}).get("crosslink"), "0 20 0 1 4 0")


if __name__ == "__main__":
    unittest.main()
