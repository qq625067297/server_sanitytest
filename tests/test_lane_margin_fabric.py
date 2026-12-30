#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lane margin checks fabric first and configures it by default when missing."""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from comm.crosslink_fun import ensure_fabric_before_lane_margin  # noqa: E402
from comm.lane_margin_test import build_parser  # noqa: E402


_FABRIC_PORT_ALL = """
  5  20  F-USP  x16  Gen5 / Gen5  x16 / x16  UP
"""

_PLAIN_PORT_ALL = """
  0   0  DSP  x16  Gen5 / Gen5  x16 / x16  UP
"""

_LIST = """
0) sw0 0 SN0 1.0.0 nvme 0000:16:00.0 USP
1) sw1 1 SN1 1.0.0 nvme 0000:37:00.0 USP
"""

_CS_GET_PORTS = """
0) /dev/nvme0 0000:16:00.0 Port20(s0p20)
1) /dev/nvme1 0000:37:00.0 Port4(s0p4)
"""

_CS_GET_EMPTY = """
0) /dev/nvme0 0000:16:00.0
1) /dev/nvme1 0000:37:00.0
"""

_CS_GET_PORT25_ONLY = """
0) /dev/nvme0 0000:16:00.0 Port25(s3p1)
1) /dev/nvme1 0000:37:00.0 Port25(s3p1)
"""


class LaneMarginFabricTest(unittest.TestCase):
    def setUp(self):
        self._live = mock.patch("comm.crosslink_fun._live_switch_meps", return_value=[])
        self._live.start()
        self.addCleanup(self._live.stop)

    def test_parser_accepts_crosslink(self):
        args = build_parser().parse_args(["--local", "--crosslink", "auto"])
        self.assertEqual(args.crosslink, "auto")
        self.assertFalse(args.keep_fabric)

    def test_parser_accepts_keep_fabric(self):
        args = build_parser().parse_args(["--local", "--keep-fabric"])
        self.assertTrue(args.keep_fabric)

    def test_keep_fabric_skips_fabric_ensure(self):
        import tempfile
        from comm import lane_margin_test

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                "comm.lane_margin_test.prepare_run_dir", return_value=tmp,
            ), mock.patch(
                "comm.lane_margin_test.setup_logger", return_value=mock.Mock(),
            ), mock.patch(
                "comm.crosslink_fun.ensure_fabric_before_lane_margin",
            ) as ensure, mock.patch(
                "comm.lane_margin_test._run_once", return_value=0,
            ) as run_once:
                rc = lane_margin_test.main(["--local", "--keep-fabric", "--output", tmp])
        self.assertEqual(rc, 0)
        ensure.assert_not_called()
        run_once.assert_called_once()

    def test_reboot_collect_keeps_fabric_when_crosslink_omitted(self):
        import tempfile
        from stress.reboottest import lane_margin

        captured = {}

        def fake_stream(cmd, _timeout, _emit):
            captured["cmd"] = list(cmd)
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                lane_margin, "resolve_lane_margin_script",
                return_value="/tmp/lane_margin_test.py",
            ), mock.patch(
                "comm.remote_run.stream_command", side_effect=fake_stream,
            ), mock.patch(
                "comm.lane_margin_test.lane_margin_controller_budget", return_value=10,
            ):
                rc = lane_margin.collect_lane_margin(
                    mock.Mock(), "192.168.10.220", "root", "1", tmp, crosslink="",
                )
                self.assertEqual(rc, 0)
                self.assertIn("--keep-fabric", captured["cmd"])
                self.assertNotIn("--crosslink", captured["cmd"])

                captured.clear()
                rc = lane_margin.collect_lane_margin(
                    mock.Mock(), "192.168.10.220", "root", "1", tmp, crosslink="auto",
                )
        self.assertEqual(rc, 0)
        self.assertIn("--crosslink", captured["cmd"])
        self.assertNotIn("--keep-fabric", captured["cmd"])

    def test_already_set_does_not_apply(self):
        logger = mock.Mock()
        with mock.patch(
            "comm.crosslink_fun._diag_capture",
            side_effect=[
                (0, _LIST),
                (0, _FABRIC_PORT_ALL),
            ],
        ) as capture, mock.patch(
            "comm.crosslink_fun.apply_environment_crosslink",
        ) as apply_fn:
            ensure_fabric_before_lane_margin(
                logger, "/home/diag/diagnostics", "auto",
                host="dut", username="u", password="p",
            )
        apply_fn.assert_not_called()
        self.assertGreaterEqual(capture.call_count, 2)

    def test_missing_fabric_defaults_to_auto(self):
        logger = mock.Mock()
        captures = [
            (0, _LIST),
            (0, _PLAIN_PORT_ALL),
            (0, _PLAIN_PORT_ALL),
            (0, _LIST),
            (0, _CS_GET_PORTS),
            (0, _LIST),
            (0, _FABRIC_PORT_ALL),
        ]
        with mock.patch(
            "comm.crosslink_fun._diag_capture", side_effect=captures,
        ), mock.patch(
            "comm.crosslink_fun.apply_environment_crosslink",
        ) as apply_fn:
            ensure_fabric_before_lane_margin(
                logger, "/home/diag/diagnostics", "",
                host="dut", username="u", password="p",
            )
        apply_fn.assert_called_once()
        self.assertEqual(apply_fn.call_args[0][5], "auto")

    def test_one_switch_skips_default_fabric(self):
        logger = mock.Mock()
        one = "0) sw0 0 SN0 1.0.0 nvme 0000:16:00.0 USP\n"
        with mock.patch(
            "comm.crosslink_fun._diag_capture",
            side_effect=[
                (0, one),
                (0, _PLAIN_PORT_ALL),
                (0, one),
            ],
        ), mock.patch(
            "comm.crosslink_fun.apply_environment_crosslink",
        ) as apply_fn:
            ensure_fabric_before_lane_margin(
                logger, "/home/diag/diagnostics", "",
                host="dut", username="u", password="p",
            )
        apply_fn.assert_not_called()

    def test_missing_fabric_with_config_sets_then_rechecks(self):
        logger = mock.Mock()
        captures = [
            (0, _LIST),
            (0, _PLAIN_PORT_ALL),
            (0, _PLAIN_PORT_ALL),
            (0, _LIST),
            (0, _FABRIC_PORT_ALL),
        ]
        with mock.patch(
            "comm.crosslink_fun._diag_capture", side_effect=captures,
        ), mock.patch(
            "comm.crosslink_fun.apply_environment_crosslink",
        ) as apply_fn:
            ensure_fabric_before_lane_margin(
                logger, "/home/diag/diagnostics", "0 20 0 1 4 0",
                host="dut", username="u", password="p",
            )
        apply_fn.assert_called_once()
        self.assertEqual(apply_fn.call_args[0][5], "0 20 0 1 4 0")

    def test_set_that_leaves_no_fabric_fails(self):
        logger = mock.Mock()
        captures = [
            (0, _LIST),
            (0, _PLAIN_PORT_ALL),
            (0, _PLAIN_PORT_ALL),
            (0, _LIST),
            (0, _CS_GET_PORTS),
            (0, _LIST),
            (0, _PLAIN_PORT_ALL),
            (0, _PLAIN_PORT_ALL),
        ]
        with mock.patch(
            "comm.crosslink_fun._diag_capture", side_effect=captures,
        ), mock.patch(
            "comm.crosslink_fun.apply_environment_crosslink",
        ):
            with self.assertRaises(RuntimeError):
                ensure_fabric_before_lane_margin(
                    logger, "/home/diag/diagnostics", "auto",
                    host="dut", username="u", password="p",
                )

    def test_default_auto_ignores_when_cs_get_has_no_port(self):
        logger = mock.Mock()
        captures = [
            (0, _LIST),
            (0, _PLAIN_PORT_ALL),
            (0, _PLAIN_PORT_ALL),
            (0, _LIST),
            (0, _CS_GET_EMPTY),
        ]
        with mock.patch(
            "comm.crosslink_fun._diag_capture", side_effect=captures,
        ), mock.patch(
            "comm.crosslink_fun.apply_environment_crosslink",
        ) as apply_fn:
            ensure_fabric_before_lane_margin(
                logger, "/home/diag/diagnostics", "",
                host="dut", username="u", password="p",
            )
        apply_fn.assert_not_called()

    def test_default_auto_does_not_ignore_when_cs_get_lists_a_port(self):
        logger = mock.Mock()
        captures = [
            (0, _LIST),
            (0, _PLAIN_PORT_ALL),
            (0, _PLAIN_PORT_ALL),
            (0, _LIST),
            (0, _CS_GET_PORT25_ONLY),
            (0, _LIST),
            (0, _FABRIC_PORT_ALL),
        ]
        with mock.patch(
            "comm.crosslink_fun._diag_capture", side_effect=captures,
        ), mock.patch(
            "comm.crosslink_fun.apply_environment_crosslink",
        ) as apply_fn:
            ensure_fabric_before_lane_margin(
                logger, "/home/diag/diagnostics", None,
                host="dut", username="u", password="p",
            )
        apply_fn.assert_called_once()

    def test_default_auto_does_not_ignore_failed_cs_get(self):
        logger = mock.Mock()
        captures = [
            (0, _LIST),
            (0, _PLAIN_PORT_ALL),
            (0, _PLAIN_PORT_ALL),
            (0, _LIST),
            (1, "ssh: connect failed"),
            (0, _LIST),
            (0, _PLAIN_PORT_ALL),
            (0, _PLAIN_PORT_ALL),
        ]
        with mock.patch(
            "comm.crosslink_fun._diag_capture", side_effect=captures,
        ), mock.patch(
            "comm.crosslink_fun.apply_environment_crosslink",
        ):
            with self.assertRaises(RuntimeError):
                ensure_fabric_before_lane_margin(
                    logger, "/home/diag/diagnostics", "auto",
                    host="dut", username="u", password="p",
                )

    def test_cs_set_failure_still_fails(self):
        logger = mock.Mock()
        captures = [
            (0, _LIST),
            (0, _PLAIN_PORT_ALL),
            (0, _PLAIN_PORT_ALL),
            (0, _LIST),
            (0, _CS_GET_PORTS),
        ]
        with mock.patch(
            "comm.crosslink_fun._diag_capture", side_effect=captures,
        ), mock.patch(
            "comm.crosslink_fun.apply_environment_crosslink",
            side_effect=RuntimeError("environment crosslink cs set failed"),
        ):
            with self.assertRaises(RuntimeError):
                ensure_fabric_before_lane_margin(
                    logger, "/home/diag/diagnostics", "auto",
                    host="dut", username="u", password="p",
                )

    def test_explicit_config_still_fails_when_cs_get_has_no_port(self):
        logger = mock.Mock()
        captures = [
            (0, _LIST),
            (0, _PLAIN_PORT_ALL),
            (0, _PLAIN_PORT_ALL),
            (0, _LIST),
            (0, _PLAIN_PORT_ALL),
            (0, _PLAIN_PORT_ALL),
        ]
        with mock.patch(
            "comm.crosslink_fun._diag_capture", side_effect=captures,
        ), mock.patch(
            "comm.crosslink_fun.apply_environment_crosslink",
        ) as apply_fn:
            with self.assertRaises(RuntimeError):
                ensure_fabric_before_lane_margin(
                    logger, "/home/diag/diagnostics", "0 20 0 1 4 0",
                    host="dut", username="u", password="p",
                )
        apply_fn.assert_called_once()


if __name__ == "__main__":
    unittest.main()
