# -*- coding: utf-8 -*-
"""In-band rxm table uses the same timing/voltage thresholds as serial lm."""
import unittest

from argparse import Namespace

from comm.lane_margin_test import (
    _normalize_count,
    _port_kind,
    build_parser,
    negotiated_gen,
    parse_diagnostics_list,
    parse_rxm_output,
    parse_rxm_rows,
    port_skip_reason,
    recs_for_port,
    select_targets,
    serial_help_has_lm,
)


SAMPLE = """
[INFO]:rx margin: receiving data, please wait...
index  timing_p  timing_n  margin(timing)  voltage_p  voltage_n  margin(voltage)
0      0.171     -0.200    0.371           101.750   -85.100    186.85
1      0.086     -0.143    0.229           68.450    -51.800    120.25
"""


class RxmParseTest(unittest.TestCase):
    def test_rows(self):
        rows = parse_rxm_rows(SAMPLE)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], 0)
        self.assertAlmostEqual(rows[0][1], 0.171)
        self.assertAlmostEqual(rows[0][2], -0.200)

    def test_judge_matches_serial_thresholds(self):
        parsed = parse_rxm_output(SAMPLE, timing_thr=0.10, voltage_thr=30)
        self.assertEqual(parsed["pass_count"], 1)
        self.assertEqual(parsed["fail_count"], 1)
        self.assertEqual(parsed["lanes"][0]["result"], "pass")
        self.assertEqual(parsed["lanes"][1]["result"], "fail")
        self.assertAlmostEqual(parsed["lanes"][1]["timing_above"], 0.086)
        self.assertFalse(parsed["unsupported"])

    def test_header_and_info_are_ignored(self):
        parsed = parse_rxm_output("[INFO]:rx margin\nindex timing_p\n")
        self.assertEqual(parsed["lanes"], [])
        self.assertEqual(parsed["pass_count"], 0)


class DiagnosticsListParseTest(unittest.TestCase):
    def test_table_rows(self):
        text = """
Index/Name    SwitchID    SN                              FwVersion                   NvmeName      PCIAddr         Type
0) SD85104    0           P6GY55002085104B011261200292    01.00.71.01.e7143.261126    /dev/nvme1    0000:06:00.0    Switch
1) SD85104    1           P6GY55002085104B011261200165    01.00.71.01.e7143.261126    /dev/nvme3    0000:2c:00.0    Switch
"""
        rows = parse_diagnostics_list(text)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["index"], "0")
        self.assertEqual(rows[1]["switch_id"], "1")

    def test_busy_error_without_table_is_empty(self):
        text = (
            "[ERROR]:cmd: nvme list-subsys timeout.\n"
            "[ERROR]:Find 12 Switch but not in link state with host, "
            "please reboot host or retry later.\n"
        )
        self.assertEqual(parse_diagnostics_list(text), [])


class TargetFilterTest(unittest.TestCase):
    def test_negotiated_gen_left_side_only(self):
        self.assertEqual(negotiated_gen("Gen5 / Gen5"), 5)
        self.assertEqual(negotiated_gen("Gen4 / Gen5"), 4)
        self.assertIsNone(negotiated_gen("- / Gen5"))
        self.assertEqual(negotiated_gen("Gen5 / -"), 5)

    def test_skip_linkdown_and_non_gen45(self):
        ports = [
            {"stn": "0", "port": "0", "type": "DSP", "speed": "Gen5 / Gen5", "state": "UP"},
            {"stn": "1", "port": "4", "type": "DSP", "speed": "- / Gen5", "state": "Down"},
            {"stn": "2", "port": "8", "type": "USP", "speed": "Gen3 / Gen5", "state": "UP"},
            {"stn": "6", "port": "25", "type": "DSP", "speed": "Gen4 / Gen5", "state": "UP"},
        ]
        self.assertIsNone(port_skip_reason(ports[0]))
        self.assertIn("linkdown", port_skip_reason(ports[1]) or "")
        self.assertIn("gen3", (port_skip_reason(ports[2]) or "").lower())
        targets = select_targets(ports, modulus=4, min_gen=4, max_gen=5)
        self.assertEqual([(t["stn"], t["port"]) for t in targets], [(0, 0), (6, 25)])

    def test_fabric_aliases_as_usp_dsp(self):
        self.assertEqual(_port_kind("F-USP"), "USP")
        self.assertEqual(_port_kind("F-DSP"), "DSP")
        ports = [
            {"stn": "0", "port": "0", "type": "F-USP", "speed": "Gen5 / Gen5", "state": "UP"},
            {"stn": "1", "port": "4", "type": "F-DSP", "speed": "Gen5 / Gen5", "state": "UP"},
            {"stn": "2", "port": "8", "type": "EP", "speed": "Gen5 / Gen5", "state": "UP"},
        ]
        self.assertIsNone(port_skip_reason(ports[0]))
        self.assertIsNone(port_skip_reason(ports[1]))
        self.assertIn("type=", port_skip_reason(ports[2]) or "")
        targets = select_targets(ports, modulus=4, min_gen=4, max_gen=5)
        self.assertEqual([(t["stn"], t["port"], t["type"]) for t in targets], [
            (0, 0, "USP"),
            (1, 4, "DSP"),
        ])
        args = Namespace(rec=None, rec_usp=6, rec_dsp=1)
        self.assertEqual(recs_for_port("F-USP", args), [6])
        self.assertEqual(recs_for_port("F-DSP", args), [1])


class SerialHelpLmProbeTest(unittest.TestCase):
    def test_help_lists_lm(self):
        text = "cmd>\nhelp\n  aer\n  lm <stid> <portid> <rec>  - lane margin\n  pvt\ncmd>"
        self.assertTrue(serial_help_has_lm(text))

    def test_help_without_lm(self):
        text = "cmd>\nhelp\n  aer all\n  pvt getall\n  ltssm_s\ncmd>"
        self.assertFalse(serial_help_has_lm(text))

    def test_empty_inconclusive(self):
        self.assertIsNone(serial_help_has_lm(""))
        self.assertIsNone(serial_help_has_lm("   "))


class CountOptionTest(unittest.TestCase):
    def test_normalize_count(self):
        self.assertEqual(_normalize_count(1), 1)
        self.assertEqual(_normalize_count(5), 5)
        self.assertEqual(_normalize_count(0), 1)
        self.assertEqual(_normalize_count(-3), 1)
        self.assertEqual(_normalize_count(None), 1)
        self.assertEqual(_normalize_count("2"), 2)

    def test_parser_default_count(self):
        args = build_parser().parse_args([])
        self.assertEqual(args.count, 1)
        args = build_parser().parse_args(["--count", "3"])
        self.assertEqual(args.count, 3)


if __name__ == "__main__":
    unittest.main()
