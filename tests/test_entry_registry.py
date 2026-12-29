#!/usr/bin/env python3
"""Entry registry is the only place new commands are declared."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from comm.entry_registry import (
    ENTRIES,
    RUN_META_ENTRIES,
    alias_map,
    default_map_commands,
    entry_choice_names,
    known_entries,
    logger_for,
    lookup,
)
from comm.job_config import KNOWN_ENTRIES, resolve_entry
from comm.switchinfo_gate import gate_failure_is_forced_stop
from comm.workflow import hard_stop_reason


class EntryRegistryTest(unittest.TestCase):
    def test_names_unique_and_match_known(self):
        names = [e.name for e in ENTRIES]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(KNOWN_ENTRIES, known_entries())
        for name in names:
            self.assertTrue(name.endswith("_main"))
            self.assertTrue(logger_for(name))

    def test_aliases_unique_and_resolve(self):
        amap = alias_map()
        self.assertNotIn("flashfw_main", amap)
        self.assertEqual(lookup("flash")[0], "flashfw_main")
        self.assertEqual(lookup("reboot")[0], "reboot_main")
        self.assertEqual(lookup("GPU_PERF")[0], "gpu_perf_main")
        name, suite = lookup("lt_loop")
        self.assertEqual(name, "lt_stress_main")
        self.assertEqual(suite, "lt_loop")
        name, suite = lookup("mixed_all")
        self.assertEqual(suite, "mixed_stress_all")
        self.assertIsNone(lookup("lt_stress_main")[1])

    def test_resolve_entry_injects_suite_once(self):
        flat = {}
        self.assertEqual(resolve_entry(flat, "multi_stress"), "lt_stress_main")
        self.assertEqual(flat["suite"], "multi_stress")
        flat["suite"] = "keep-me"
        resolve_entry(flat, "lt_loop")
        self.assertEqual(flat["suite"], "keep-me")

    def test_unknown_entry(self):
        with self.assertRaises(ValueError):
            resolve_entry({}, "not_a_real_entry")
        with self.assertRaises(ValueError):
            resolve_entry({}, "flash_reboot_main")

    def test_choice_covers_alias_and_workflow_meta(self):
        choice = entry_choice_names()
        self.assertEqual(len(choice), len(set(choice)))
        for name in known_entries():
            self.assertIn(name, choice)
        self.assertIn("ib_perf", choice)
        self.assertIn("mixed_stress_kill", choice)
        self.assertNotIn("flash_reboot_main", choice)
        for meta in RUN_META_ENTRIES:
            self.assertIn(meta, choice)
        self.assertIn("run", default_map_commands())

    def test_hard_stop_keeps_flash_and_reboot_fatal(self):
        self.assertEqual(hard_stop_reason("flashfw_main", 1), "flash failed")
        self.assertEqual(hard_stop_reason("flashfw_inband_main", 1), "flash failed")
        self.assertEqual(lookup("flash_inband")[0], "flashfw_inband_main")
        self.assertEqual(lookup("fun_023")[0], "crosslink_fun_main")
        with self.assertRaises(KeyError):
            lookup("crosslink_set_clear")
        self.assertEqual(lookup("switch_stress")[0], "switch_stress_main")
        self.assertEqual(hard_stop_reason("reboot_main", 2), "reboot forced stop")
        self.assertEqual(
            hard_stop_reason("switchinfo_baseline_main", 1),
            "switchinfo baseline missing",
        )
        self.assertEqual(
            hard_stop_reason("switchinfo_baseline_main", 2),
            "switchinfo baseline missing",
        )
        self.assertIsNone(hard_stop_reason("reboot_main", 1))
        self.assertIsNone(hard_stop_reason("gpu_perf_main", 1))
        self.assertIsNone(hard_stop_reason("flashfw_main", 0))
        self.assertEqual(
            hard_stop_reason("flashfw_main", 0, status="FAIL"),
            "flash failed",
        )
        self.assertEqual(
            hard_stop_reason("flashfw_inband_main", 0, status="ERROR"),
            "flash failed",
        )
        self.assertIsNone(hard_stop_reason("gpu_perf_main", 0, status="FAIL"))
        self.assertEqual(
            hard_stop_reason("gpu_perf_main", 1, gate_failed=True),
            "switchinfo gate",
        )
        self.assertIsNone(hard_stop_reason("gpu_perf_main", 1, gate_failed=False))

    def test_switchinfo_gate_forced_stop_matches_reboot_policy(self):
        lost = {"switch_or_ep_lost": ["sw-0 ep gone"]}
        self.assertTrue(gate_failure_is_forced_stop(1, error_info=lost))
        self.assertTrue(gate_failure_is_forced_stop(5, error_info=lost))
        self.assertFalse(gate_failure_is_forced_stop(
            4, diff_keys=["bdf:0000:01:00.0", "current_width"],
            error_info={"current_width_not_match_cap_width": ["x"]},
        ))
        self.assertFalse(gate_failure_is_forced_stop(
            8, error_info={"driver_lost_or_mismatch": ["drv"]},
        ))
        self.assertFalse(gate_failure_is_forced_stop(
            2, diff_keys=["current_speed"],
        ))
        self.assertFalse(gate_failure_is_forced_stop(
            16, error_info={"ce_error": ["ce"]},
        ))
        self.assertFalse(gate_failure_is_forced_stop(
            64, error_info={"aer_cmpltto": ["to"]},
        ))
        # Local compare forces rc=1 on a width-only DIFF; that is not a drop.
        self.assertFalse(gate_failure_is_forced_stop(
            1, diff_keys=["bdf:0000:01:00.0", "current_width"],
        ))
        # Check produced nothing (no baseline / compare did not run).
        self.assertTrue(gate_failure_is_forced_stop(1, diff_keys=[], error_info=None))
        self.assertTrue(gate_failure_is_forced_stop(
            1,
            diff_keys=["bdf:0000:01:00.0", "device_id", "vendor_id", "type"],
            error_info=None,
        ))

    def test_click_commands_exist(self):
        import sanitytest
        for name in known_entries():
            self.assertIsNotNone(
                sanitytest.cli.get_command(None, name),
                "missing click command %s" % name,
            )


if __name__ == "__main__":
    unittest.main()
