# -*- coding: utf-8 -*-
"""In-band rxm table uses the same timing/voltage thresholds as serial lm."""
import unittest

from argparse import Namespace

from comm.lane_margin_test import (
    _normalize_count,
    _port_kind,
    build_parser,
    lane_result_error,
    negotiated_gen,
    negotiated_width_lanes,
    parse_diagnostics_list,
    parse_lm_output,
    parse_port_all,
    parse_rxm_output,
    parse_rxm_rows,
    ltssm_skip_reason,
    parse_ltssm_current_state,
    port_skip_reason,
    recs_for_port,
    run_lm_serial,
    select_targets,
    serial_help_has_lm,
)
from comm.lane_margin_report import compact_port_result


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


class LtssmL0GateTest(unittest.TestCase):
    def test_state0_l0_can_margin(self):
        text = (
            "STATE0:     L0                   SPEED:    Gen5\n"
            "STATE1:     Recovery.Idle        SPEED:    Gen5\n"
        )
        self.assertEqual(parse_ltssm_current_state(text), "L0")
        self.assertIsNone(ltssm_skip_reason(text))

    def test_gen5_but_not_l0_is_skipped(self):
        text = (
            "STATE0:     Recovery.RcvrLock    SPEED:    Gen5\n"
            "STATE1:     L0                   SPEED:    Gen5\n"
        )
        self.assertEqual(ltssm_skip_reason(text), "ltssm=Recovery.RcvrLock")

    def test_l0s_is_not_l0(self):
        text = "STATE0: L0s SPEED: Gen4\n"
        self.assertEqual(ltssm_skip_reason(text), "ltssm=L0s")

    def test_missing_state0_is_unread(self):
        self.assertEqual(ltssm_skip_reason("no ltssm here"), "ltssm unread")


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


def _lm_table(lanes, voltage="-200.00, 200.00"):
    rows = []
    for lane in range(lanes):
        rows.append(
            "lane %s: timing [-0.30, 0.30]--pass, voltage [%s]--pass"
            % (lane, voltage)
        )
    return "\n".join(rows) + "\ncmd>\n"


class LmTableParseTest(unittest.TestCase):
    def test_one_x16_table_is_sixteen_lanes(self):
        parsed = parse_lm_output(_lm_table(16))
        self.assertEqual(len(parsed["lanes"]), 16)
        self.assertEqual(parsed["pass_count"], 16)
        self.assertEqual(parsed["table_count"], 1)
        self.assertEqual(parsed["capture_error"], "")
        self.assertEqual(lane_result_error(parsed, 16), "")

    def test_two_tables_are_not_thirty_two_lanes(self):
        text = _lm_table(16, "-222.00, 230.00") + "cmd>lm 0 1 1\n" + _lm_table(16)
        parsed = parse_lm_output(text)
        self.assertEqual(parsed["table_count"], 2)
        self.assertEqual(len(parsed["lanes"]), 16)
        self.assertEqual(parsed["pass_count"], 16)
        self.assertIn("duplicate lane table", parsed["capture_error"])
        self.assertIn("duplicate lane table", lane_result_error(parsed, 16))

    def test_lane_count_must_match_width(self):
        parsed = parse_lm_output(_lm_table(16))
        self.assertEqual(
            lane_result_error(parsed, 8),
            "lane count 16 != width x8",
        )

    def test_port_all_reads_negotiated_width(self):
        text = (
            "0      0       DSP     4096    256    512     "
            "Gen4 / Gen5    x16 / x16    Common without ssc    17      UP\n"
        )
        ports = parse_port_all(text)
        self.assertEqual(ports[0]["width_lanes"], 16)
        self.assertEqual(negotiated_width_lanes(ports[0]["width"]), 16)
        targets = select_targets(ports, modulus=4, min_gen=4, max_gen=5)
        self.assertEqual(targets[0]["width_lanes"], 16)

    def test_compact_result_fails_duplicate_table(self):
        text = _lm_table(16) + _lm_table(16)
        parsed = parse_lm_output(text)
        row = compact_port_result(
            {
                "switch_id": "0",
                "board": "sw-0",
                "type": "DSP",
                "stn": 0,
                "port": 0,
                "portid": 1,
                "rec": 1,
                "gen": 4,
                "serial_rc": 0,
                "width_lanes": 16,
                "mode": "serial",
            },
            parsed,
        )
        self.assertEqual(row["result"], "FAIL")
        self.assertEqual(row["pass_lanes"], 16)


class SerialPromptTest(unittest.TestCase):
    def test_prompt_with_nul_is_seen(self):
        from comm.serial_check import _prompt_seen

        raw = b"Please wait for about 30 seconds...\n\x00\n\x00cmd>\x00"
        self.assertTrue(_prompt_seen(raw))

    def test_please_wait_prompt_means_command_finished(self):
        from unittest import mock
        import comm.serial_check as serial_check

        payload = b"Please wait for about 30 seconds...\n\x00\n\x00cmd>\x00"

        class FakeSer:
            def __init__(self):
                self.sent = False
                self.in_waiting = 0

            def read(self, _n):
                self.in_waiting = 0
                return b""

        ser = FakeSer()
        ser.in_waiting = len(payload)

        def drain(_ser, max_chunk=65536):
            if not ser.sent:
                ser.sent = True
                ser.in_waiting = 0
                return payload
            return b""

        with mock.patch.object(serial_check, "_drain_available", side_effect=drain):
            started = __import__("time").time()
            got = serial_check.read_until_idle_or_prompt(
                ser, overall_timeout=2, idle_settle=0.01, require_prompt=True,
            )
        self.assertIn(b"cmd>", got)
        self.assertLess(__import__("time").time() - started, 1.0)

    def test_please_wait_silence_keeps_reading_until_table(self):
        from unittest import mock
        import comm.serial_check as serial_check

        chunks = [
            b"Please wait for about 30 seconds...\n\x00",
            b"lane 0: timing [-0.20, 0.26]--pass, voltage [-85.10, 98.05]--pass\n\x00",
            b"cmd>\x00",
        ]

        class FakeSer:
            in_waiting = 0

        state = {"n": 0, "idle": 0}

        def drain(_ser, max_chunk=65536):
            if state["n"] < len(chunks):
                # Stay silent for a few polls after Please wait, then deliver the table.
                if state["n"] == 1 and state["idle"] < 3:
                    state["idle"] += 1
                    return b""
                data = chunks[state["n"]]
                state["n"] += 1
                return data
            return b""

        with mock.patch.object(serial_check, "_drain_available", side_effect=drain):
            got = serial_check.read_until_idle_or_prompt(
                FakeSer(), overall_timeout=2, idle_settle=0.01, require_prompt=True,
            )
        self.assertIn(b"lane 0:", got)
        self.assertIn(b"cmd>", got)


class SerialProbeTest(unittest.TestCase):
    def test_empty_carriage_return_does_not_continue(self):
        from unittest import mock
        import comm.serial_check as serial_check

        fake = mock.Mock()
        with mock.patch.object(serial_check, "_open_serial", return_value=fake):
            with mock.patch.object(
                serial_check, "read_until_idle_or_prompt", return_value=b"",
            ):
                serial_check.SERIALPORT = "/dev/ttyUSB9"
                serial_check.logger = mock.Mock()
                with self.assertRaises(SystemExit) as caught:
                    serial_check.checkserialport()
        self.assertEqual(caught.exception.code, 1)
        fake.close.assert_called()
        serial_check.logger.error.assert_called()

    def test_prompt_reply_allows_the_command(self):
        from unittest import mock
        import comm.serial_check as serial_check

        fake = mock.Mock()
        replies = [b"\r\ncmd>\x00", b"\r\ncmd>\x00"]
        with mock.patch.object(serial_check, "_open_serial", return_value=fake):
            with mock.patch.object(
                serial_check, "read_until_idle_or_prompt", side_effect=replies,
            ):
                serial_check.SERIALPORT = "/dev/ttyUSB9"
                serial_check.logger = mock.Mock()
                serial_check.checkserialport()
        fake.close.assert_called()
        self.assertEqual(fake.write.call_count, 2)


class LmRetryListenTest(unittest.TestCase):
    def test_timeout_listens_instead_of_resending_lm(self):
        import os
        import tempfile
        from unittest import mock

        calls = []

        def fake_run_local(argv, timeout=120, cwd=None, env=None):
            calls.append(list(argv))
            save = argv[argv.index("--save") + 1]
            if "--listen" in argv:
                with open(save, "w", encoding="utf-8") as fh:
                    fh.write(_lm_table(16))
                return 0, "", ""
            with open(save, "w", encoding="utf-8") as fh:
                fh.write("Please wait for about 30 seconds...\n")
            return 124, "", ""

        logger = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            save_path = os.path.join(tmp, "lm.txt")
            with mock.patch("comm.lane_margin_test.run_local", side_effect=fake_run_local):
                with mock.patch("comm.lane_margin_test.time.sleep"):
                    rc, text = run_lm_serial(
                        "/dev/ttyUSB9", "sw-0", 0, 1, 1,
                        "serial_check.py", 40, save_path, logger,
                    )
        self.assertEqual(rc, 0)
        self.assertIn("lane 15:", text)
        self.assertEqual(sum(1 for argv in calls if "--listen" in argv), 1)
        self.assertEqual(
            sum(1 for argv in calls if any(str(x).startswith("lm ") for x in argv)),
            1,
        )
        self.assertIn("--timeout", calls[0])
        self.assertGreaterEqual(int(calls[0][calls[0].index("--timeout") + 1]), 120)

    def test_prompt_after_please_wait_does_not_resend(self):
        import os
        import tempfile
        from unittest import mock

        calls = []

        def fake_run_local(argv, timeout=120, cwd=None, env=None):
            calls.append(list(argv))
            save = argv[argv.index("--save") + 1]
            with open(save, "w", encoding="utf-8") as fh:
                fh.write("Please wait for about 30 seconds...\ncmd>\n")
            return 0, "", ""

        logger = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            save_path = os.path.join(tmp, "lm.txt")
            with mock.patch("comm.lane_margin_test.run_local", side_effect=fake_run_local):
                rc, text = run_lm_serial(
                    "/dev/ttyUSB9", "sw-0", 6, 2, 1,
                    "serial_check.py", 40, save_path, logger,
                )
        self.assertEqual(rc, 0)
        self.assertNotIn("lane ", text)
        self.assertEqual(sum(1 for argv in calls if "--listen" in argv), 0)
        self.assertEqual(
            sum(1 for argv in calls if any(str(x).startswith("lm ") for x in argv)),
            1,
        )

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
        self.assertGreaterEqual(build_parser().parse_args([]).timeout, 120)


if __name__ == "__main__":
    unittest.main()
