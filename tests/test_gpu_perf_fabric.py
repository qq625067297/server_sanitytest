#!/usr/bin/env python3
"""gpu_perf fabric eligibility is capability, not current F-* link state."""
import logging
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "gpu_perf"))

import run_gpu_perf  # noqa: E402


def _runner(**kwargs):
    args = run_gpu_perf.build_parser().parse_args([])
    for key, value in kwargs.items():
        setattr(args, key, value)
    runner = run_gpu_perf.Runner.__new__(run_gpu_perf.Runner)
    runner.args = args
    runner.groups = [[0, 1, 2, 3], [4, 5, 6, 7]]
    runner.gpus = [0, 1, 2, 3, 4, 5, 6, 7]
    runner.diag = "/tmp/fake-diag"
    runner.fabric_path = False
    runner.results = {key: {} for key, _title in run_gpu_perf.SCENARIOS}
    runner.logger = logging.getLogger("test_gpu_perf_fabric")
    runner.notes = []
    runner.note = lambda msg: runner.notes.append(msg)
    runner.cfg = {}
    return runner


class GpuPerfFabricTest(unittest.TestCase):
    def test_unset_fabric_with_two_groups_is_eligible(self):
        runner = _runner()
        runner.fabric_already_set = lambda: False
        runner.collect_fabric_ports = lambda _name="fabric_exist": ([], [])
        runner.crosslink_file = lambda: (["0", "20", "0", "1", "4", "0"], True)
        ok, detail = runner.detect_fabric_path(False)
        self.assertTrue(ok)
        self.assertIn("尚未设置", detail)

    def test_fabric_scenario_not_skipped_when_unset(self):
        runner = _runner()
        runner.fabric_path = True
        runner.ensure_fabric = mock.Mock(return_value=(True, "fabric set"))
        runner.warmup = mock.Mock()
        runner.snapshot_pcie = mock.Mock()
        runner.run_nvb = mock.Mock()
        runner.run_d2d = mock.Mock()
        runner.run_p2p = mock.Mock()
        runner.warmup_nccl = mock.Mock()
        runner.run_nccl = mock.Mock()
        runner.nccl_tests = []
        runner.vendor = "nvidia"
        runner.run_scenario("fabric")
        runner.ensure_fabric.assert_called_once_with(True)
        self.assertFalse(any("跳过 fabric" in note for note in runner.notes))

    def test_no_fabric_still_skips(self):
        runner = _runner(no_fabric=True)
        runner.fabric_path = True
        runner.ensure_fabric = mock.Mock(return_value=(True, "set"))
        runner.run_scenario("fabric")
        runner.ensure_fabric.assert_not_called()
        self.assertTrue(any("跳过 fabric" in note for note in runner.notes))

    def test_already_set_does_not_reconfigure(self):
        runner = _runner()
        runner.fabric_already_set = lambda: True
        runner.fabric_ports_up = lambda: (True, "F-USP/F-DSP UP")
        runner.crosslink_set = mock.Mock(return_value=(True, "set"))
        ok, msg = runner.ensure_fabric(True)
        self.assertTrue(ok)
        runner.crosslink_set.assert_not_called()
        self.assertIn("已设置", msg)

    def test_set_failure_blocks_fabric_scenario(self):
        runner = _runner()
        runner.fabric_path = True
        runner.ensure_fabric = mock.Mock(return_value=(False, "crosslink set 失败"))
        runner.run_scenario("fabric")
        self.assertEqual(runner.results["fabric"].get("blocked"), "crosslink set 失败")
