# -*- coding: utf-8 -*-
"""Lost EP is the finding; parent DSP lnksta/children are consequences."""
import json
import logging
import os
import tempfile
import unittest
from unittest.mock import patch

from comm.switchinfo import (
    PCIEUtils,
    endpoint_loss_parent_folds,
    error_info_list_to_dict,
    lost_bdfs_covered_by_upstream,
)
from stress.reboottest.remote_checks import build_iteration_error_summary
from stress.reboottest.result_model import result_failure


def _dsp(children, speed="32GT/s", width="x16"):
    return {
        "device_bdf": "0000:82:00.0",
        "type": "DSP",
        "switchid": 2,
        "parent": "0000:81:00.0",
        "children": list(children),
        "cap_speed": "32GT/s",
        "cap_width": "x16",
        "current_speed": speed,
        "current_width": width,
        "driver": "",
    }


def _rp(children, speed="32GT/s", width="x16"):
    return {
        "device_bdf": "0000:80:01.1",
        "type": "Root Port",
        "switchid": 2,
        "children": list(children),
        "cap_speed": "32GT/s",
        "cap_width": "x16",
        "current_speed": speed,
        "current_width": width,
        "driver": "",
    }


def _usp(children, speed="32GT/s", width="x16"):
    return {
        "device_bdf": "0000:81:00.0",
        "type": "USP",
        "switchid": 2,
        "parent": "0000:80:01.1",
        "children": list(children),
        "cap_speed": "32GT/s",
        "cap_width": "x16",
        "current_speed": speed,
        "current_width": width,
        "driver": "",
    }


def _ep(bdf="0000:83:00.0"):
    return {
        "device_bdf": bdf,
        "type": "EP",
        "switchid": 2,
        "parent": "0000:82:00.0",
        "children": [],
        "cap_speed": "32GT/s",
        "cap_width": "x16",
        "current_speed": "32GT/s",
        "current_width": "x16",
        "driver": "nvme",
    }


class EndpointLossFoldTest(unittest.TestCase):
    def test_lost_ep_folds_parent_children_and_link(self):
        std = {
            "0000:82:00.0": _dsp(["0000:83:00.0"]),
            "0000:83:00.0": _ep(),
        }
        cur = {
            "0000:82:00.0": _dsp([], speed="2.5GT/s", width="x0"),
        }
        children_fold, link_fold = endpoint_loss_parent_folds(std, cur)
        self.assertEqual(children_fold, {"0000:82:00.0"})
        self.assertEqual(link_fold, {"0000:82:00.0"})

    def test_remaining_sibling_keeps_parent_link_check(self):
        std = {
            "0000:82:00.0": _dsp(["0000:83:00.0", "0000:83:00.1"]),
            "0000:83:00.0": _ep("0000:83:00.0"),
            "0000:83:00.1": _ep("0000:83:00.1"),
        }
        cur = {
            "0000:82:00.0": _dsp(["0000:83:00.1"], speed="16GT/s", width="x8"),
            "0000:83:00.1": _ep("0000:83:00.1"),
        }
        children_fold, link_fold = endpoint_loss_parent_folds(std, cur)
        self.assertEqual(children_fold, {"0000:82:00.0"})
        self.assertEqual(link_fold, set())

    def test_present_ep_does_not_fold_dsp_link(self):
        std = {
            "0000:82:00.0": _dsp(["0000:83:00.0"]),
            "0000:83:00.0": _ep(),
        }
        cur = {
            "0000:82:00.0": _dsp(["0000:83:00.0"], width="x8"),
            "0000:83:00.0": _ep(),
        }
        children_fold, link_fold = endpoint_loss_parent_folds(std, cur)
        self.assertEqual(children_fold, set())
        self.assertEqual(link_fold, set())

    def _check(self, std_rows, cur_rows):
        logger = logging.getLogger("ep-lost-fold")
        sw = PCIEUtils(logger)
        types = {}
        for row in list(std_rows) + list(cur_rows):
            types[row["device_bdf"]] = row.get("type")

        def fake_type(bdf):
            return types.get(bdf)

        with tempfile.TemporaryDirectory() as tmp:
            std_path = os.path.join(tmp, "std.json")
            cur_path = os.path.join(tmp, "cur.json")
            with open(std_path, "w", encoding="utf-8") as fh:
                json.dump(std_rows, fh)
            with open(cur_path, "w", encoding="utf-8") as fh:
                json.dump(cur_rows, fh)
            with patch.object(PCIEUtils, "check_bdf_type", side_effect=fake_type):
                ret, error_info = sw.check_switchinfo(std_path, cur_path)
        return ret, error_info_list_to_dict(error_info)

    def test_check_reports_lost_ep_without_dsp_side_effects(self):
        std_rows = [_dsp(["0000:83:00.0"]), _ep()]
        cur_rows = [_dsp([], speed="2.5GT/s", width="x0")]
        ret, info = self._check(std_rows, cur_rows)
        self.assertNotEqual(ret, 0)
        self.assertEqual(
            info["switch_or_ep_lost"],
            ["sw-2:EP:0000:83:00.0 lost in current config"],
        )
        self.assertEqual(info["current_speed_not_match_cap_speed"], [])
        self.assertEqual(info["current_width_not_match_cap_width"], [])
        self.assertEqual(info["other_error"], [])

    def test_lost_switch_reports_usp_only(self):
        std = {
            "0000:80:01.1": _rp(["0000:81:00.0"]),
            "0000:81:00.0": _usp(["0000:82:00.0"]),
            "0000:82:00.0": _dsp(["0000:83:00.0"]),
            "0000:83:00.0": _ep(),
        }
        covered = lost_bdfs_covered_by_upstream(std, {})
        self.assertEqual(
            covered,
            {"0000:80:01.1", "0000:82:00.0", "0000:83:00.0"},
        )
        ret, info = self._check(list(std.values()), [])
        self.assertNotEqual(ret, 0)
        self.assertEqual(
            info["switch_or_ep_lost"],
            ["sw-2:USP:0000:81:00.0 lost in current config"],
        )
        self.assertEqual(info["current_speed_not_match_cap_speed"], [])
        self.assertEqual(info["current_width_not_match_cap_width"], [])
        self.assertEqual(info["other_error"], [])

    def test_lost_switch_folds_remaining_root_port_link(self):
        std_rows = [
            _rp(["0000:81:00.0"]),
            _usp(["0000:82:00.0"]),
            _dsp(["0000:83:00.0"]),
            _ep(),
        ]
        cur_rows = [_rp([], speed="2.5GT/s", width="x0")]
        ret, info = self._check(std_rows, cur_rows)
        self.assertNotEqual(ret, 0)
        self.assertEqual(
            info["switch_or_ep_lost"],
            ["sw-2:USP:0000:81:00.0 lost in current config"],
        )
        self.assertEqual(info["current_speed_not_match_cap_speed"], [])
        self.assertEqual(info["current_width_not_match_cap_width"], [])
        self.assertEqual(info["other_error"], [])

    def test_lost_dsp_does_not_also_report_its_ep(self):
        std_rows = [
            _usp(["0000:82:00.0"]),
            _dsp(["0000:83:00.0"]),
            _ep(),
        ]
        cur_rows = [_usp([])]
        ret, info = self._check(std_rows, cur_rows)
        self.assertNotEqual(ret, 0)
        self.assertEqual(
            info["switch_or_ep_lost"],
            ["sw-2:DSP:0000:82:00.0 lost in current config"],
        )
        self.assertEqual(info["other_error"], [])

    def test_dsp_width_still_fails_when_ep_is_present(self):
        std_rows = [_dsp(["0000:83:00.0"]), _ep()]
        cur_ep = _ep()
        cur_ep["current_width"] = "x8"
        cur_rows = [_dsp(["0000:83:00.0"], width="x8"), cur_ep]
        ret, info = self._check(std_rows, cur_rows)
        self.assertNotEqual(ret, 0)
        self.assertEqual(info["switch_or_ep_lost"], [])
        self.assertTrue(info["current_width_not_match_cap_width"])
        self.assertTrue(
            any("0000:82:00.0" in msg for msg in info["current_width_not_match_cap_width"])
        )


class IterationSummaryDedupTest(unittest.TestCase):
    def test_failure_detail_is_not_repeated(self):
        error_info = {
            "switch_or_ep_lost": ["sw-2:EP:0000:83:00.0 lost in current config"],
            "current_width_not_match_cap_width": [],
            "other_error": [],
        }
        result = result_failure(
            "switch_or_ep_lost",
            "switchinfo",
            "switch or ep lost detected, rc=-1: sw-2:EP:0000:83:00.0 lost in current config",
            rc=-1,
            detail=error_info,
        )
        summary = build_iteration_error_summary(result, error_info)
        self.assertEqual(summary["switch_or_ep_lost"], error_info["switch_or_ep_lost"])
        self.assertEqual(summary["failure_result"]["code"], "switch_or_ep_lost")
        self.assertNotIn("detail", summary["failure_result"])

    def test_unrelated_detail_is_kept(self):
        result = result_failure(
            "dmesg_collect_failed",
            "dmesg",
            "failed to collect remote dmesg, rc=1",
            rc=1,
            detail={"command": "dmesg", "rc": 1},
        )
        summary = build_iteration_error_summary(result, {})
        self.assertEqual(summary["failure_result"]["detail"]["command"], "dmesg")


if __name__ == "__main__":
    unittest.main()
