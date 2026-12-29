# -*- coding: utf-8 -*-
"""Switchinfo rows select only NVMe and NICs under the switch."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from comm.switch_endpoints import endpoints_from_rows
from net_perf.remote_runner import build_argv


ROWS = [
    {"device_bdf": "0000:81:00.0", "type": "USP", "switchid": 0, "parent": "0000:80:01.0",
     "class_code": "0x060400"},
    {"device_bdf": "0000:82:00.0", "type": "DSP", "switchid": 0, "parent": "0000:81:00.0",
     "class_code": "0x060400"},
    {"device_bdf": "0000:83:00.0", "type": "EP", "switchid": 0, "parent": "0000:82:00.0",
     "class_code": "0x010802", "driver": "nvme"},
    {"device_bdf": "0000:84:00.0", "type": "MEP", "switchid": 0, "parent": "0000:81:00.0",
     "class_code": "0x010802", "driver": "nvme"},
    {"device_bdf": "0000:85:00.0", "type": "EP", "switchid": 0, "parent": "0000:82:00.0",
     "class_code": "0x020000", "driver": "mlx5_core"},
    {"device_bdf": "0000:05:00.0", "type": "EP", "parent": "0000:00:01.0",
     "class_code": "0x020000", "driver": "igb"},
]


class SwitchEndpointTest(unittest.TestCase):
    def test_nvme_excludes_mep_and_off_switch(self):
        self.assertEqual(endpoints_from_rows(ROWS, "nvme"), ["0000:83:00.0"])

    def test_net_only_under_switch(self):
        self.assertEqual(endpoints_from_rows(ROWS, "net"), ["0000:85:00.0"])

    def test_gpu_stress_duration_and_workflow_has_no_separate_io_steps(self):
        import yaml
        from comm.workflow import extract_workflow, normalize_workflow_steps
        from lt_stress.companion_stress import suite_duration

        self.assertEqual(suite_duration("mixed_stress", ["--duration", "300"]), 300)
        self.assertEqual(suite_duration("multi_stress", ["--duration", "3600"]), 3600)
        self.assertEqual(suite_duration("multi_stress", []), 72 * 3600)

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "comm", "config", "workflow_sanitytest.yaml")
        with open(path, "r", encoding="utf-8") as fh:
            job = yaml.safe_load(fh)
        steps = {step["id"]: step for step in normalize_workflow_steps(extract_workflow(job))}
        self.assertNotIn("nvme_perf", steps)
        self.assertNotIn("net_stress", steps)
        self.assertEqual(steps["mixed"]["entry"], "lt_stress_main")
        self.assertEqual(steps["multi"]["entry"], "lt_stress_main")
        self.assertNotIn("bdf", steps["net_perf"]["flat"])

    def test_net_argv_without_bdf_lets_script_scan_all(self):
        argv = build_argv(mode="net", duration=15)
        self.assertEqual(argv[0], "net")
        self.assertNotIn("--bdf", argv)
        self.assertNotIn("--scope-bdf", argv)

    def test_nvme_runner_skips_when_switchinfo_has_no_nvme(self):
        import json
        import tempfile
        from nvme_perf.run_nvme_perf import main as nvme_main

        with tempfile.TemporaryDirectory() as tmp:
            std = os.path.join(tmp, "switchinfo_std.json")
            with open(std, "w", encoding="utf-8") as fh:
                json.dump([row for row in ROWS if row.get("driver") != "nvme"], fh)
            rc = nvme_main(["--switchinfo", std, "--log-dir", tmp, "--mode", "perf", "--runtime", "1"])
            self.assertEqual(rc, 0)
            with open(os.path.join(tmp, "summary.json"), encoding="utf-8") as fh:
                summary = json.load(fh)
            self.assertTrue(summary.get("skipped"))
            self.assertEqual(summary.get("disks"), [])

    def test_companion_failure_stops_gpu_stress(self):
        import tempfile
        from unittest import mock
        from lt_stress.companion_stress import run_gpu_with_companions

        with tempfile.TemporaryDirectory() as tmp:
            plan = {
                "disks": [], "disk_error": "", "nics": [], "nics_up": [],
                "run_disk": False, "run_net": True,
            }
            with mock.patch("lt_stress.companion_stress.plan_companions", return_value=plan), \
                    mock.patch("lt_stress.companion_stress._device_loss", return_value=""), \
                    mock.patch("lt_stress.companion_stress._popen") as popen:
                import subprocess
                bad = subprocess.Popen(["bash", "-lc", "sleep 0.2; exit 7"], start_new_session=True)
                popen.return_value = (bad, open(os.path.join(tmp, "net.log"), "w"))
                started = time.time()
                rc = run_gpu_with_companions(
                    ["sleep", "20"],
                    suite="mixed_stress",
                    suite_argv=["--duration", "20"],
                    log_dir=tmp,
                    repo_root=".",
                )
            self.assertNotEqual(rc, 0)
            self.assertLess(time.time() - started, 10)

    def test_gpu_suite_without_companions_keeps_own_exit(self):
        import tempfile
        from unittest import mock
        from lt_stress.companion_stress import run_gpu_with_companions

        with tempfile.TemporaryDirectory() as tmp:
            plan = {
                "disks": [], "disk_error": "", "nics": ["0000:85:00.0"],
                "nics_up": ["0000:85:00.0"],
                "run_disk": False, "run_net": False,
            }
            with mock.patch("lt_stress.companion_stress.plan_companions", return_value=plan):
                rc = run_gpu_with_companions(
                    ["bash", "-lc", "exit 0"],
                    suite="mixed_stress",
                    suite_argv=["--duration", "1"],
                    log_dir=tmp,
                    repo_root=".",
                )
            self.assertEqual(rc, 0)

    def test_workflow_step_status_keeps_skip(self):
        import json
        import tempfile
        from comm.workflow import _step_status, format_workflow_step_line

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "result.json"), "w", encoding="utf-8") as fh:
                json.dump({"status": "SKIP"}, fh)
            self.assertEqual(_step_status(tmp, 0), "SKIP")
            self.assertEqual(_step_status(tmp, 1), "FAIL")

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "result.json"), "w", encoding="utf-8") as fh:
                json.dump({"status": "PASS"}, fh)
            self.assertEqual(_step_status(tmp, 0), "PASS")
            self.assertEqual(_step_status(tmp, 1), "FAIL")

        with tempfile.TemporaryDirectory() as tmp:
            step_dir = os.path.join(tmp, "steps", "nvme_perf")
            os.makedirs(step_dir)
            with open(os.path.join(step_dir, "result.json"), "w", encoding="utf-8") as fh:
                json.dump({"status": "SKIP", "exit_code": 0}, fh)
            line = format_workflow_step_line(
                "nvme_perf", "nvme_perf_main", 0, collect_dir=tmp,
            )
            self.assertEqual(line, "  nvme_perf (nvme_perf_main): SKIP (rc=0)")
            self.assertNotIn("PASS", line)


if __name__ == "__main__":
    unittest.main()
