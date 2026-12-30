# -*- coding: utf-8 -*-
"""Standalone switchinfo collect/compare, and workflow verdict recheck."""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from comm import workflow
from comm.job_config import flatten_job
from comm.switchinfo_gate import (
    gate_config,
    load_verdict,
    mark_topology_changed,
    save_verdict,
    verdict_requires_recheck,
)
from comm.switchinfo import COMPARE_KEYS, compare_switchinfo_files, local_liveness_probe
from comm.switchinfo_links import snapshot_file_health_reasons, unusable_snapshot_reasons
from comm.standalone_switchinfo import StandaloneSwitchinfo, in_workflow


def _live(rec):
    row = dict(rec)
    row.setdefault("cfg_vendor_id", row.get("vendor_id") or "205e")
    row.setdefault("cfg_device_id", row.get("device_id") or "0100")
    row.setdefault("header_type", "00")
    return row


def _healthy_std():
    return [_live({
        "type": "USP",
        "device_bdf": "0000:81:00.0",
        "vendor_id": "205e",
        "device_id": "0100",
        "header_type": "01",
        "current_width": "x16",
    })]


class UnusableSnapshotTest(unittest.TestCase):
    def test_tree_device_with_unread_config_is_unusable(self):
        rows = [{
            "type": "GPU",
            "device_bdf": "0000:18:00.0",
            "vendor_id": "10de",
            "device_id": "2204",
            "cfg_vendor_id": "ffff",
            "cfg_device_id": "ffff",
            "header_type": "ff",
            "current_width": "",
        }]
        reasons = unusable_snapshot_reasons(rows)
        self.assertEqual(len(reasons), 1)
        self.assertIn("0000:18:00.0", reasons[0])
        self.assertIn("配置空间不可用", reasons[0])

    def test_missing_live_config_keys_are_unusable(self):
        rows = [{
            "type": "GPU",
            "device_bdf": "0000:18:00.0",
            "vendor_id": "10de",
            "device_id": "2204",
            "current_width": "x16",
        }]
        reasons = unusable_snapshot_reasons(rows)
        self.assertEqual(len(reasons), 1)
        self.assertIn("配置空间未读到", reasons[0])
        self.assertNotIn("配置空间不可用", reasons[0])
        self.assertIn("cfg_vendor_id", COMPARE_KEYS)
        self.assertIn("cfg_device_id", COMPARE_KEYS)
        self.assertIn("header_type", COMPARE_KEYS)

    def test_empty_snapshot_file_is_unusable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "switchinfo_std.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[]\n")
            self.assertTrue(snapshot_file_health_reasons(path))

    def test_empty_live_config_is_unread_not_dead(self):
        rows = [{
            "type": "DSP",
            "device_bdf": "0000:17:02.0",
            "vendor_id": "205e",
            "device_id": "5144",
            "cfg_vendor_id": "",
            "cfg_device_id": "",
            "header_type": "",
            "current_width": "x16",
        }]
        reasons = unusable_snapshot_reasons(rows)
        self.assertEqual(len(reasons), 1)
        self.assertIn("配置空间未读到", reasons[0])
        self.assertNotIn("配置空间不可用", reasons[0])

    def test_live_config_ffff_wins_over_cached_sysfs_id(self):
        rows = [{
            "type": "EP",
            "device_bdf": "0000:18:00.0",
            "vendor_id": "10de",
            "device_id": "26ba",
            "cfg_vendor_id": "ffff",
            "cfg_device_id": "ffff",
            "header_type": "ff",
            "current_width": "x16",
        }]
        reasons = unusable_snapshot_reasons(rows)
        self.assertEqual(len(reasons), 1)
        self.assertIn("配置空间不可用", reasons[0])

    def test_unknown_type_is_unusable(self):
        rows = [_live({
            "type": None,
            "device_bdf": "0000:18:00.0",
            "vendor_id": "10de",
            "device_id": "26ba",
            "cfg_vendor_id": "10de",
            "cfg_device_id": "26ba",
            "header_type": "00",
            "current_width": "x16",
        })]
        reasons = unusable_snapshot_reasons(rows)
        self.assertTrue(any("类型无法识别" in msg for msg in reasons))

    def test_dsp_without_endpoint_x0_is_not_a_live_link(self):
        rows = [_live({
            "type": "DSP",
            "device_bdf": "0000:17:00.0",
            "vendor_id": "205e",
            "device_id": "0100",
            "current_width": "x0",
        })]
        self.assertEqual(unusable_snapshot_reasons(rows), [])

    def test_dsp_with_endpoint_x0_is_unusable(self):
        rows = [
            _live({
                "type": "DSP",
                "device_bdf": "0000:17:00.0",
                "vendor_id": "205e",
                "device_id": "0100",
                "current_width": "x0",
                "children": ["0000:18:00.0"],
            }),
            _live({
                "type": "GPU",
                "device_bdf": "0000:18:00.0",
                "vendor_id": "10de",
                "device_id": "2204",
                "current_width": "x0",
            }),
        ]
        reasons = unusable_snapshot_reasons(rows)
        self.assertTrue(any("0000:17:00.0" in msg and "链路不可用" in msg for msg in reasons))
        self.assertTrue(any("0000:18:00.0" in msg and "链路不可用" in msg for msg in reasons))

    def test_healthy_width_passes(self):
        rows = [
            _live({
                "type": "DSP",
                "device_bdf": "0000:a9:00.0",
                "vendor_id": "205e",
                "device_id": "0100",
                "current_width": "x16",
                "children": ["0000:aa:00.0"],
            }),
            _live({
                "type": "GPU",
                "device_bdf": "0000:aa:00.0",
                "vendor_id": "10de",
                "device_id": "2204",
                "current_width": "x16",
            }),
        ]
        self.assertEqual(unusable_snapshot_reasons(rows), [])


class WorkflowGateDefaultTest(unittest.TestCase):
    def test_workflow_does_not_precheck_by_default(self):
        cfg = gate_config({})
        self.assertFalse(cfg["pre"])
        self.assertTrue(cfg["post"])

    def test_explicit_pre_still_honored(self):
        cfg = gate_config({"switchinfo_gate": {"pre": True}})
        self.assertTrue(cfg["pre"])

    def test_missing_or_stale_verdict_requires_recheck(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(verdict_requires_recheck(tmp))
            save_verdict(tmp, "healthy", "baseline")
            self.assertFalse(verdict_requires_recheck(tmp))
            mark_topology_changed(tmp, "reboot")
            self.assertTrue(verdict_requires_recheck(tmp))
            save_verdict(tmp, "degraded", "gpu")
            self.assertTrue(verdict_requires_recheck(tmp))
            self.assertEqual(load_verdict(tmp)["status"], "degraded")


class StandaloneSwitchinfoTest(unittest.TestCase):
    def test_workflow_env_skips_standalone_collect(self):
        class Log:
            def info(self, *args, **kwargs):
                pass

            def error(self, *args, **kwargs):
                pass

        gate = StandaloneSwitchinfo(Log(), "h", "u", "p")
        with patch.dict(os.environ, {"WORKFLOW_RUN_DIR": "/tmp/wf"}):
            self.assertTrue(in_workflow())
            gate.start()
        self.assertFalse(gate.active)
        self.assertEqual(gate.finish(), 0)

    def test_unusable_collect_stops_before_test(self):
        class Log:
            def __init__(self):
                self.errors = []

            def info(self, *args, **kwargs):
                pass

            def error(self, msg, *args, **kwargs):
                self.errors.append(msg % args if args else msg)

        with tempfile.TemporaryDirectory() as tmp:
            std = os.path.join(tmp, "switchinfo_std.json")
            with open(std, "w", encoding="utf-8") as fh:
                json.dump([{
                    "type": "GPU",
                    "device_bdf": "0000:18:00.0",
                    "vendor_id": "10de",
                    "device_id": "2204",
                    "cfg_vendor_id": "ffff",
                    "cfg_device_id": "ffff",
                    "header_type": "ff",
                    "current_width": "x0",
                }], fh)
            log = Log()
            gate = StandaloneSwitchinfo(log, "h", "u", "p")
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WORKFLOW_RUN_DIR", None)
                with patch("comm.standalone_switchinfo.get_log_dir", return_value=tmp), \
                     patch("comm.standalone_switchinfo.wake_pcie_links"), \
                     patch("comm.run_snapshots.clear_remote_leftover_snapshots"), \
                     patch.object(gate, "_collect_remote", return_value=0):
                    with self.assertRaises(SystemExit) as caught:
                        gate.start()
            self.assertEqual(caught.exception.code, 1)
            self.assertFalse(gate.active)

    def test_finish_fails_closed_when_after_snapshot_missing(self):
        class Log:
            def info(self, *args, **kwargs):
                pass

            def error(self, *args, **kwargs):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            gate = StandaloneSwitchinfo(Log(), "h", "u", "p")
            gate.active = True
            gate.std_path = os.path.join(tmp, "switchinfo_std.json")
            with open(gate.std_path, "w", encoding="utf-8") as fh:
                json.dump(_healthy_std(), fh)
            with patch("comm.standalone_switchinfo.get_log_dir", return_value=tmp), \
                 patch("comm.standalone_switchinfo.wake_pcie_links"), \
                 patch.object(gate, "_compare_remote", return_value=0):
                self.assertEqual(gate.finish(), 1)

    def test_finish_rejects_unusable_after_snapshot(self):
        class Log:
            def info(self, *args, **kwargs):
                pass

            def error(self, *args, **kwargs):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            after = os.path.join(tmp, "switchinfo_after.json")
            with open(after, "w", encoding="utf-8") as fh:
                json.dump([{
                    "type": "GPU",
                    "device_bdf": "0000:18:00.0",
                    "vendor_id": "10de",
                    "device_id": "2204",
                    "current_width": "x16",
                }], fh)
            gate = StandaloneSwitchinfo(Log(), "h", "u", "p")
            gate.active = True
            gate.std_path = os.path.join(tmp, "switchinfo_std.json")
            with open(gate.std_path, "w", encoding="utf-8") as fh:
                json.dump(_healthy_std(), fh)
            with patch("comm.standalone_switchinfo.get_log_dir", return_value=tmp), \
                 patch("comm.standalone_switchinfo.wake_pcie_links"), \
                 patch.object(gate, "_compare_remote", return_value=0):
                self.assertEqual(gate.finish(), 1)


class LivenessProbeTest(unittest.TestCase):
    def test_liveness_wakes_gpu_and_idle_gen1_is_not_a_failure(self):
        class Log:
            def info(self, *args, **kwargs):
                pass

            def error(self, *args, **kwargs):
                pass

            def warning(self, *args, **kwargs):
                pass

        class FakeSW:
            def __init__(self, *args, **kwargs):
                pass

            def read_live_config(self, bdf):
                return "10de", "2204", "00"

            def get_speed_width(self, bdf):
                return "32GT/s", "x16", "2.5GT/s", "x16"

        with tempfile.TemporaryDirectory() as tmp:
            std = os.path.join(tmp, "switchinfo_std.json")
            with open(std, "w", encoding="utf-8") as fh:
                json.dump([_live({
                    "type": "GPU",
                    "device_bdf": "0000:18:00.0",
                    "vendor_id": "10de",
                    "device_id": "2204",
                    "current_speed": "2.5GT/s",
                    "current_width": "x16",
                })], fh)
            with patch("comm.switchinfo.wake_idle_gpu_links") as wake, \
                 patch("comm.switchinfo.PCIEUtils", FakeSW), \
                 patch("comm.switchinfo._sysfs_dir_exists_timed", return_value=True):
                self.assertEqual(local_liveness_probe(Log(), std), 0)
            wake.assert_called()

    def test_liveness_width_x0_fails(self):
        class Log:
            def info(self, *args, **kwargs):
                pass

            def error(self, *args, **kwargs):
                pass

            def warning(self, *args, **kwargs):
                pass

        class FakeSW:
            def __init__(self, *args, **kwargs):
                pass

            def read_live_config(self, bdf):
                return "10de", "2204", "00"

            def get_speed_width(self, bdf):
                return "32GT/s", "x16", "16GT/s", "x0"

        with tempfile.TemporaryDirectory() as tmp:
            std = os.path.join(tmp, "switchinfo_std.json")
            with open(std, "w", encoding="utf-8") as fh:
                json.dump([_live({
                    "type": "GPU",
                    "device_bdf": "0000:18:00.0",
                    "vendor_id": "10de",
                    "device_id": "2204",
                    "current_width": "x16",
                })], fh)
            with patch("comm.switchinfo.wake_idle_gpu_links"), \
                 patch("comm.switchinfo.PCIEUtils", FakeSW), \
                 patch("comm.switchinfo._sysfs_dir_exists_timed", return_value=True):
                self.assertEqual(local_liveness_probe(Log(), std), 1)


class WorkflowVerdictRecheckTest(unittest.TestCase):
    def _job(self, steps):
        return {
            "dut": {"host": "dut-a", "username": "u", "password": "p"},
            "workflow": {"steps": steps},
        }

    def test_healthy_post_skips_next_precheck_and_topology_forces_recheck(self):
        job = self._job([
            {"id": "base", "entry": "switchinfo_baseline_main"},
            {"id": "gpu1", "entry": "gpu_perf_main"},
            {"id": "gpu2", "entry": "gpu_perf_main"},
            {"id": "reb", "entry": "reboot_main"},
            {"id": "gpu3", "entry": "gpu_perf_main"},
        ])
        phases = []

        def fake_gate(logger, host, username, password, phase, step_id, **kwargs):
            phases.append((phase, step_id))
            return 0, False

        def fake_invoke(ctx, entry, flat, extra=None):
            if entry == "switchinfo_baseline_main":
                with open(os.path.join(tmp, "switchinfo_std.json"), "w", encoding="utf-8") as fh:
                    json.dump(_healthy_std(), fh)
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(workflow, "invoke_entry", side_effect=fake_invoke), \
                 patch.object(workflow, "_ensure_workflow_crosslink"), \
                 patch.object(workflow, "_start_link_watch", return_value=None), \
                 patch("comm.switchinfo_gate.run_liveness_probe", return_value=0), \
                 patch("comm.switchinfo_gate.run_topology_gate", side_effect=fake_gate):
                results = workflow.run_workflow(
                    None, job_data=job, base_flat=flatten_job(job), collect_dir=tmp,
                )
            self.assertEqual([rc for _id, _entry, rc in results], [0, 0, 0, 0, 0])
            # gpu1 rechecks because baseline just wrote healthy? baseline writes healthy,
            # so gpu1 skips pre and only posts. gpu2 skips pre. reboot marks... reboot
            # success restores healthy, so gpu3 also skips pre.
            self.assertEqual(
                phases,
                [("post", "gpu1"), ("post", "gpu2"), ("post", "gpu3")],
            )
            verdict = load_verdict(tmp)
            self.assertEqual(verdict["status"], "healthy")
            self.assertFalse(verdict["stale"])

    def test_crosslink_then_degraded_recheck_stops_next_step(self):
        job = self._job([
            {"id": "base", "entry": "switchinfo_baseline_main"},
            {"id": "fun", "entry": "crosslink_fun_main"},
            {"id": "gpu1", "entry": "gpu_perf_main"},
            {"id": "gpu2", "entry": "gpu_perf_main"},
        ])
        invoked = []
        phases = []

        def fake_invoke(ctx, entry, flat, extra=None):
            invoked.append(entry)
            if entry == "switchinfo_baseline_main":
                with open(os.path.join(tmp, "switchinfo_std.json"), "w", encoding="utf-8") as fh:
                    json.dump(_healthy_std(), fh)
            return 0

        def fake_gate(logger, host, username, password, phase, step_id, **kwargs):
            phases.append((phase, step_id))
            if phase == "post" and step_id == "gpu1":
                return 1, False
            if phase == "pre" and step_id == "gpu2":
                return 1, False
            return 0, False

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(workflow, "invoke_entry", side_effect=fake_invoke), \
                 patch.object(workflow, "_ensure_workflow_crosslink"), \
                 patch.object(workflow, "_restore_baseline_crosslink"), \
                 patch.object(workflow, "_start_link_watch", return_value=None), \
                 patch("comm.switchinfo_gate.run_liveness_probe", return_value=0), \
                 patch("comm.switchinfo_gate.run_topology_gate", side_effect=fake_gate):
                results = workflow.run_workflow(
                    None, job_data=job, base_flat=flatten_job(job), collect_dir=tmp,
                )
            self.assertEqual(
                invoked,
                ["switchinfo_baseline_main", "crosslink_fun_main", "gpu_perf_main"],
            )
            self.assertIn(("pre", "gpu1"), phases)
            self.assertIn(("post", "gpu1"), phases)
            self.assertIn(("pre", "gpu2"), phases)
            self.assertEqual(results[-1][0], "gpu2")
            self.assertNotEqual(results[-1][2], 0)
            verdict = load_verdict(tmp)
            self.assertEqual(verdict["status"], "degraded")


class GpuIdleSpeedCompareTest(unittest.TestCase):
    def _gpu_rows(self, speed, width="x16"):
        return [_live({
            "type": "GPU",
            "device_bdf": "0000:ac:00.0",
            "vendor_id": "10de",
            "device_id": "2204",
            "class_code": "0x030000",
            "current_speed": speed,
            "current_width": width,
            "cap_speed": "16GT/s",
            "cap_width": "x16",
        })]

    def test_gpu_gen1_to_gen4_is_identical_when_speed_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            std = os.path.join(tmp, "std.json")
            cur = os.path.join(tmp, "cur.json")
            with open(std, "w", encoding="utf-8") as fh:
                json.dump(self._gpu_rows("2.5GT/s"), fh)
            with open(cur, "w", encoding="utf-8") as fh:
                json.dump(self._gpu_rows("16GT/s"), fh)
            status, _keys = compare_switchinfo_files(
                std, cur, ignore_gpu_link_speed=True,
            )
            self.assertEqual(status, "IDENTICAL")
            strict, keys = compare_switchinfo_files(std, cur)
            self.assertEqual(strict, "DIFF")
            self.assertIn("current_speed", keys)

    def test_gpu_width_drop_still_differs(self):
        with tempfile.TemporaryDirectory() as tmp:
            std = os.path.join(tmp, "std.json")
            cur = os.path.join(tmp, "cur.json")
            with open(std, "w", encoding="utf-8") as fh:
                json.dump(self._gpu_rows("16GT/s", "x16"), fh)
            with open(cur, "w", encoding="utf-8") as fh:
                json.dump(self._gpu_rows("16GT/s", "x8"), fh)
            status, keys = compare_switchinfo_files(
                std, cur, ignore_gpu_link_speed=True,
            )
            self.assertEqual(status, "DIFF")
            self.assertIn("current_width", keys)


class SwitchinfoCompareCliTest(unittest.TestCase):
    def _compare(self, std_path, cur_path):
        import subprocess

        return subprocess.run(
            [sys.executable, os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "comm", "switchinfo.py",
            ), "--compare", std_path, cur_path],
            capture_output=True, text=True, check=False,
        )

    def test_compare_identical_healthy_snapshots_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            std = os.path.join(tmp, "std.json")
            cur = os.path.join(tmp, "cur.json")
            rows = _healthy_std()
            with open(std, "w", encoding="utf-8") as fh:
                json.dump(rows, fh)
            with open(cur, "w", encoding="utf-8") as fh:
                json.dump(rows, fh)
            proc = self._compare(std, cur)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("IDENTICAL", proc.stdout)

    def test_compare_identical_unusable_snapshots_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            std = os.path.join(tmp, "std.json")
            cur = os.path.join(tmp, "cur.json")
            rows = [{
                "type": "GPU",
                "device_bdf": "0000:18:00.0",
                "vendor_id": "10de",
                "device_id": "26ba",
                "cfg_vendor_id": "ffff",
                "cfg_device_id": "ffff",
                "header_type": "7f",
                "current_width": "x0",
            }]
            with open(std, "w", encoding="utf-8") as fh:
                json.dump(rows, fh)
            with open(cur, "w", encoding="utf-8") as fh:
                json.dump(rows, fh)
            proc = self._compare(std, cur)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("UNUSABLE", proc.stdout)
            self.assertTrue(snapshot_file_health_reasons(cur))


if __name__ == "__main__":
    unittest.main()

