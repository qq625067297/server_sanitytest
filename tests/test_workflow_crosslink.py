# -*- coding: utf-8 -*-
"""Workflow crosslink: global default, step override."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from comm import workflow
from comm.job_config import flatten_job


class WorkflowCrosslinkTest(unittest.TestCase):
    def test_global_default_and_step_override_are_applied(self):
        job = {
            "dut": {"host": "dut-a", "username": "u", "password": "p"},
            "crosslink": "auto",
            "workflow": {
                "switchinfo_gate": False,
                "steps": [
                    {"id": "flash", "entry": "flashfw_main"},
                    {"id": "base", "entry": "switchinfo_baseline_main"},
                    {"id": "fun", "entry": "crosslink_fun_main"},
                    {
                        "id": "gpu",
                        "entry": "gpu_perf_main",
                        "crosslink": "0 20 0 1 4 0",
                    },
                    {"id": "mixed", "entry": "lt_stress_main", "suite": "mixed_stress"},
                ],
            },
        }
        seen = []
        applied = []

        def fake_invoke(ctx, entry, flat, extra=None):
            seen.append((entry, flat.get("crosslink")))
            return 0

        def fake_resolve(logger, host, username, password, tool, spec):
            text = str(spec).strip()
            if text == "auto":
                return "1 2 0 3 4 0"
            return text

        def fake_apply(logger, host, username, password, tool, arg, timeout=180):
            applied.append(str(arg))

        with mock.patch.object(workflow, "invoke_entry", side_effect=fake_invoke), \
                mock.patch.object(workflow, "_fabric_tool", return_value="diagnostics"), \
                mock.patch("stress.reboottest.cli.resolve_crosslink_arg", side_effect=fake_resolve), \
                mock.patch("comm.crosslink_fun.apply_crosslink_arg", side_effect=fake_apply), \
                mock.patch("comm.crosslink_fun.clear_environment_crosslink"), \
                mock.patch("comm.crosslink_fun.fabric_is_set", return_value=False), \
                mock.patch("comm.switchinfo_gate.should_gate_step", return_value=False):
            workflow.run_workflow(None, job_data=job, base_flat=flatten_job(job))

        by_entry = {entry: spec for entry, spec in seen}
        self.assertEqual(by_entry["flashfw_main"], "auto")
        self.assertEqual(by_entry["switchinfo_baseline_main"], "1 2 0 3 4 0")
        self.assertEqual(by_entry["crosslink_fun_main"], "auto")
        self.assertEqual(by_entry["gpu_perf_main"], "0 20 0 1 4 0")
        self.assertEqual(by_entry["lt_stress_main"], "1 2 0 3 4 0")
        self.assertEqual(
            applied,
            [
                "1 2 0 3 4 0",
                "1 2 0 3 4 0",
                "0 20 0 1 4 0",
                "1 2 0 3 4 0",
            ],
        )

    def test_auto_clears_leftover_fabric_before_first_pick(self):
        job = {
            "dut": {"host": "dut-a", "username": "u", "password": "p"},
            "crosslink": "auto",
            "workflow": {
                "switchinfo_gate": False,
                "steps": [
                    {"id": "base", "entry": "switchinfo_baseline_main"},
                ],
            },
        }
        order = []

        def fake_clear(logger, host, username, password, tool, timeout=180):
            order.append("clear")

        def fake_resolve(logger, host, username, password, tool, spec):
            order.append("resolve:%s" % spec)
            return "0 20 0 1 4 0"

        def fake_apply(logger, host, username, password, tool, arg, timeout=180):
            order.append("apply:%s" % arg)

        with mock.patch.object(workflow, "invoke_entry", return_value=0), \
                mock.patch.object(workflow, "_fabric_tool", return_value="diagnostics"), \
                mock.patch("stress.reboottest.cli.resolve_crosslink_arg", side_effect=fake_resolve), \
                mock.patch("comm.crosslink_fun.apply_crosslink_arg", side_effect=fake_apply), \
                mock.patch("comm.crosslink_fun.clear_environment_crosslink", side_effect=fake_clear), \
                mock.patch("comm.crosslink_fun.fabric_is_set", return_value=False), \
                mock.patch("comm.switchinfo_gate.should_gate_step", return_value=False):
            workflow.run_workflow(None, job_data=job, base_flat=flatten_job(job))

        self.assertEqual(order[:3], ["clear", "resolve:auto", "apply:0 20 0 1 4 0"])

    def test_already_set_skips_clear_and_apply(self):
        job = {
            "dut": {"host": "dut-a", "username": "u", "password": "p"},
            "crosslink": "auto",
            "workflow": {
                "switchinfo_gate": False,
                "steps": [
                    {"id": "base", "entry": "switchinfo_baseline_main"},
                ],
            },
        }
        order = []

        def fake_clear(*_args, **_kwargs):
            order.append("clear")

        def fake_resolve(*_args, **_kwargs):
            order.append("resolve")
            return "0 20 0 1 4 0"

        def fake_apply(*_args, **_kwargs):
            order.append("apply")

        with mock.patch.object(workflow, "invoke_entry", return_value=0), \
                mock.patch.object(workflow, "_fabric_tool", return_value="diagnostics"), \
                mock.patch("stress.reboottest.cli.resolve_crosslink_arg", side_effect=fake_resolve), \
                mock.patch("comm.crosslink_fun.apply_crosslink_arg", side_effect=fake_apply), \
                mock.patch("comm.crosslink_fun.clear_environment_crosslink", side_effect=fake_clear), \
                mock.patch("comm.crosslink_fun.fabric_is_set", return_value=True), \
                mock.patch("comm.switchinfo_gate.should_gate_step", return_value=False):
            workflow.run_workflow(None, job_data=job, base_flat=flatten_job(job))

        self.assertEqual(order, [])

    def test_reboot_reuses_global_crosslink_config(self):
        job = {
            "dut": {"host": "dut-a", "username": "u", "password": "p"},
            "crosslink": "auto",
            "workflow": {
                "switchinfo_gate": False,
                "steps": [
                    {"id": "reb", "entry": "reboot_main"},
                    {"id": "reb_own", "entry": "reboot_main", "crosslink": "1 2 0 3 4 0"},
                ],
            },
        }
        seen = []
        applied = []

        def fake_invoke(ctx, entry, flat, extra=None):
            seen.append((entry, flat.get("crosslink")))
            return 0

        def fake_apply(logger, host, username, password, tool, arg, timeout=180):
            applied.append(str(arg))

        with mock.patch.object(workflow, "invoke_entry", side_effect=fake_invoke), \
                mock.patch.object(workflow, "_fabric_tool", return_value="diagnostics"), \
                mock.patch("comm.crosslink_fun.apply_crosslink_arg", side_effect=fake_apply), \
                mock.patch("comm.crosslink_fun.fabric_is_set", return_value=True), \
                mock.patch("comm.switchinfo_gate.should_gate_step", return_value=False):
            workflow.run_workflow(None, job_data=job, base_flat=flatten_job(job))

        self.assertEqual(
            seen,
            [
                ("reboot_main", "auto"),
                ("reboot_main", "1 2 0 3 4 0"),
            ],
        )
        self.assertEqual(applied, [])

    def test_reboot_crosslink_overrides_top_level_only_for_reboot(self):
        job = {
            "dut": {"host": "dut-a", "username": "u", "password": "p"},
            "crosslink": "auto",
            "reboot": {"crosslink": "0 20 0 1 4 0"},
            "workflow": {
                "switchinfo_gate": False,
                "steps": [
                    {"id": "reb", "entry": "reboot_main"},
                    {"id": "gpu", "entry": "gpu_perf_main"},
                ],
            },
        }
        seen = []

        def fake_invoke(ctx, entry, flat, extra=None):
            seen.append((entry, flat.get("crosslink")))
            return 0

        with mock.patch.object(workflow, "invoke_entry", side_effect=fake_invoke), \
                mock.patch.object(workflow, "_fabric_tool", return_value="diagnostics"), \
                mock.patch("comm.crosslink_fun.fabric_is_set", return_value=True), \
                mock.patch("comm.switchinfo_gate.should_gate_step", return_value=False):
            workflow.run_workflow(None, job_data=job, base_flat=flatten_job(job))

        self.assertEqual(
            seen,
            [
                ("reboot_main", "0 20 0 1 4 0"),
                ("gpu_perf_main", "auto"),
            ],
        )

    def test_reboot_without_crosslink_config_does_not_set_fabric(self):
        job = {
            "dut": {"host": "dut-a", "username": "u", "password": "p"},
            "workflow": {
                "switchinfo_gate": False,
                "steps": [{"id": "reb", "entry": "reboot_main"}],
            },
        }
        seen = []

        def fake_invoke(ctx, entry, flat, extra=None):
            seen.append((entry, flat.get("crosslink")))
            return 0

        with mock.patch.object(workflow, "invoke_entry", side_effect=fake_invoke), \
                mock.patch.object(workflow, "_fabric_tool", return_value="diagnostics"), \
                mock.patch("comm.crosslink_fun.fabric_is_set", return_value=False), \
                mock.patch("comm.switchinfo_gate.should_gate_step", return_value=False):
            workflow.run_workflow(None, job_data=job, base_flat=flatten_job(job))

        self.assertEqual(seen, [("reboot_main", None)])


if __name__ == "__main__":
    unittest.main()
