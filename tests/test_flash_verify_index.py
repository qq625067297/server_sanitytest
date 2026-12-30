# -*- coding: utf-8 -*-
"""Post-flash version check must use diagnostics Index, not Switch ID."""
import logging
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flash_fw.flashfw_main import (  # noqa: E402
    _append_standalone_uart_pairs,
    _build_auto_uart_pairs,
    _check_fw_version_via_uart,
    _explicit_diag_index,
    _pair_diag_index,
    _switch_info_from_devinfo,
    _verify_flashed_versions,
    check_fw_version,
    read_cur_switch_info,
)


def _dual_sid_detail():
    probes = [
        {
            "port": "/dev/ttyUSB0",
            "ok": True,
            "switch_id": 0,
            "sn": "SN-A",
            "fw": "01.00",
            "mep_bdf": "0000:0a:00.0",
        },
        {
            "port": "/dev/ttyUSB1",
            "ok": True,
            "switch_id": 0,
            "sn": "SN-B",
            "fw": "01.00",
            "mep_bdf": "0000:90:00.0",
        },
    ]
    return {
        "payload": {
            "probes": probes,
            "by_switch_id": {"0": "/dev/ttyUSB0"},
        }
    }


class FlashVerifyIndexTest(unittest.TestCase):
    def setUp(self):
        self.log = logging.getLogger("test_flash_verify_index")
        self.log.handlers.clear()
        self.log.addHandler(logging.NullHandler())
        self.log.propagate = False

    def test_pair_diag_index_prefers_inventory_index(self):
        self.assertEqual(_pair_diag_index(("/dev/ttyUSB1", "img", 0, 1), 9), 1)
        self.assertEqual(_pair_diag_index(("/dev/ttyUSB1", "img", 0), 9), 9)

    def test_same_switch_id_keeps_distinct_diag_index(self):
        rows = [
            {
                "index": 0,
                "switch_id": 0,
                "sn": "SN-A",
                "pci_addr": "0000:0a:00.0",
                "fw_version": "01.00",
            },
            {
                "index": 1,
                "switch_id": 0,
                "sn": "SN-B",
                "pci_addr": "0000:90:00.0",
                "fw_version": "01.00",
            },
        ]
        pairs = _build_auto_uart_pairs(
            self.log,
            ["/tmp/all_image.bin"],
            ("/dev/ttyUSB0", "/dev/ttyUSB1", None, None),
            _dual_sid_detail(),
            2,
            inventory_rows=rows,
            workflow=True,
        )
        self.assertEqual(sorted(_pair_diag_index(pair, -1) for pair in pairs), [0, 1])
        self.assertEqual({str(pair[2]) for pair in pairs}, {"0"})
        from collections import Counter
        from flash_fw.flashfw_main import _flash_board_name
        counts = Counter({"0": 2})
        boards = [_flash_board_name(pair, i, counts) for i, pair in enumerate(pairs)]
        self.assertEqual(sorted(boards), ["sw-0-b0a", "sw-1-b90"])
        self.assertEqual(len(set(boards)), 2)
        from flash_fw.flashfw_main import _board_tag
        # Without the paired name, dual SID logs used to collapse or lose the bus.
        self.assertEqual(
            [_board_tag(pair[2], fallback_index=_pair_diag_index(pair, i), sid_counts=counts)
             for i, pair in enumerate(pairs)],
            ["sw-i0", "sw-i1"],
        )

    def test_standalone_leftover_without_inventory_row_has_no_guessed_index(self):
        pairs = [("/dev/ttyUSB0", "/tmp/all_image.bin", 0, 0)]
        detail = {
            "payload": {
                "probes": [
                    {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0, "sn": "SN-A"},
                    {"port": "/dev/ttyUSB1", "ok": True, "switch_id": 1, "sn": "SN-B"},
                ],
            }
        }
        out = _append_standalone_uart_pairs(
            self.log, pairs, ["/tmp/all_image.bin"], detail, {},
            inventory_rows=[{"index": 0, "switch_id": 0, "sn": "SN-A"}],
        )
        self.assertEqual(len(out), 2)
        self.assertEqual(_pair_diag_index(out[1], -1), -1)
        self.assertEqual(out[1][0], "/dev/ttyUSB1")

    def test_standalone_leftover_uses_unused_inventory_index(self):
        pairs = [("/dev/ttyUSB0", "/tmp/all_image.bin", 0, 0)]
        detail = {
            "payload": {
                "probes": [
                    {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0, "sn": "SN-A"},
                    {
                        "port": "/dev/ttyUSB1", "ok": True, "switch_id": 0,
                        "sn": "SN-B", "mep_bdf": "0000:90:00.0",
                    },
                ],
            }
        }
        rows = [
            {"index": 0, "switch_id": 0, "sn": "SN-A", "pci_addr": "0000:0a:00.0"},
            {"index": 1, "switch_id": 0, "sn": "SN-B", "pci_addr": "0000:90:00.0"},
        ]
        out = _append_standalone_uart_pairs(
            self.log, pairs, ["/tmp/all_image.bin"], detail, {},
            inventory_rows=rows,
        )
        self.assertEqual(_pair_diag_index(out[1], -1), 1)

    def test_tagged_image_does_not_bind_another_switch(self):
        rows = [
            {
                "index": 0,
                "switch_id": 0,
                "sn": "SN0",
                "pci_addr": "0000:01:00.0",
                "fw_version": "01.00",
            },
            {
                "index": 1,
                "switch_id": 1,
                "sn": "SN1",
                "pci_addr": "0000:02:00.0",
                "fw_version": "01.00",
            },
        ]
        detail = {
            "payload": {
                "probes": [
                    {
                        "port": "/dev/ttyUSB0", "ok": True, "switch_id": 0,
                        "sn": "SN0", "mep_bdf": "0000:01:00.0",
                    },
                    {
                        "port": "/dev/ttyUSB1", "ok": True, "switch_id": 1,
                        "sn": "SN1", "mep_bdf": "0000:02:00.0",
                    },
                ],
            }
        }
        pairs = _build_auto_uart_pairs(
            self.log,
            ["/tmp/board_sw0_fw/all_image.bin", "/tmp/board_sw9_fw/all_image.bin"],
            ("/dev/ttyUSB0", "/dev/ttyUSB1", None, None),
            detail,
            2,
            inventory_rows=rows,
            workflow=True,
        )
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][0], "/dev/ttyUSB0")
        self.assertIn("sw0", pairs[0][1])
        self.assertNotIn("sw9", pairs[0][1])

    def test_no_inventory_fallback_uses_pair_order_not_switch_id(self):
        pairs = _build_auto_uart_pairs(
            self.log,
            ["/tmp/all_image_sw0.bin", "/tmp/all_image_sw0.bin"],
            ("/dev/ttyUSB0", "/dev/ttyUSB1", None, None),
            _dual_sid_detail(),
            2,
            inventory_rows=[],
            workflow=True,
        )
        self.assertEqual(sorted(_pair_diag_index(pair, -1) for pair in pairs), [-1, -1])
        self.assertEqual({str(pair[2]) for pair in pairs}, {"0"})
        self.assertEqual(sorted(pair[4] for pair in pairs), ["sw-i0", "sw-i1"])

    def test_no_inventory_shared_sid_expects_image_switch_id(self):
        detail = {
            "payload": {
                "probes": [
                    {
                        "port": "/dev/ttyUSB0", "ok": True, "switch_id": 0,
                        "sn": "0000000000000000000000000000", "fw": "01.00.6e.01",
                    },
                    {
                        "port": "/dev/ttyUSB3", "ok": True, "switch_id": 0,
                        "sn": "0000000000000000000000000000", "fw": "01.00.6e.01",
                    },
                ],
                "by_switch_id": {"0": "/dev/ttyUSB0"},
            }
        }
        pairs = _build_auto_uart_pairs(
            self.log,
            [
                "/tmp/sw0_usp_s4_fabric_s3__all_image_sw0_usp_s4_fabric_s3.bin",
                "/tmp/sw1_usp_s0_fabric_s1__all_image_sw1_usp_s0_fabric_s1.bin",
            ],
            ("/dev/ttyUSB0", "/dev/ttyUSB3", None, None),
            detail,
            0,
            inventory_rows=[],
            workflow=False,
        )
        by_image = {pair[1]: pair for pair in pairs}
        sw0 = by_image["/tmp/sw0_usp_s4_fabric_s3__all_image_sw0_usp_s4_fabric_s3.bin"]
        sw1 = by_image["/tmp/sw1_usp_s0_fabric_s1__all_image_sw1_usp_s0_fabric_s1.bin"]
        self.assertEqual(sw0[0], "/dev/ttyUSB0")
        self.assertEqual(str(sw0[2]), "0")
        self.assertEqual(sw1[0], "/dev/ttyUSB3")
        self.assertEqual(str(sw1[2]), "1")
        self.assertEqual(sorted(_pair_diag_index(pair, -1) for pair in pairs), [-1, -1])
        self.assertEqual(sorted(pair[4] for pair in pairs), ["sw-i0", "sw-i1"])

    def test_no_inventory_unique_sid_keeps_preflash_switch_id(self):
        detail = {
            "payload": {
                "probes": [
                    {
                        "port": "/dev/ttyUSB0", "ok": True, "switch_id": 0,
                        "sn": "SN0", "fw": "01.00",
                    },
                    {
                        "port": "/dev/ttyUSB3", "ok": True, "switch_id": 1,
                        "sn": "SN1", "fw": "01.00",
                    },
                ],
                "by_switch_id": {"0": "/dev/ttyUSB0", "1": "/dev/ttyUSB3"},
            }
        }
        pairs = _build_auto_uart_pairs(
            self.log,
            [
                "/tmp/all_image_sw0.bin",
                "/tmp/all_image_sw1.bin",
            ],
            ("/dev/ttyUSB0", "/dev/ttyUSB3", None, None),
            detail,
            0,
            inventory_rows=[],
            workflow=False,
        )
        self.assertEqual(
            [(pair[0], str(pair[2]), pair[4]) for pair in pairs],
            [
                ("/dev/ttyUSB0", "0", "sw-0"),
                ("/dev/ttyUSB3", "1", "sw-1"),
            ],
        )

    def test_inband_inventory_does_not_reuse_snapshot(self):
        seen = {}

        def _collect(*_a, **kwargs):
            seen.update(kwargs)
            return [{"index": 0}, {"index": 1}]

        from flash_fw.inband_flash import _switch_indices
        with mock.patch(
            "stress.reboottest.runner.collect_switch_inventory",
            side_effect=_collect,
        ):
            indexes, _sid_by_index = _switch_indices(
                self.log, "host", "user", "pass", "/tmp/diagnostics", 40,
            )
        self.assertEqual(indexes, [0, 1])
        self.assertIs(seen.get("prefer_snapshot"), False)

    def test_verify_queries_each_diag_index(self):
        seen = []

        def _check(
            _logger, _ip, _user, _password, _image,
            release=None, index=0, diag_bin=None, expected_sid=None,
        ):
            seen.append(index)
            return True

        pairs = [
            ("/dev/ttyUSB0", "/tmp/all_image.bin", 0, 0),
            ("/dev/ttyUSB1", "/tmp/all_image.bin", 0, 1),
        ]
        with mock.patch("flash_fw.flashfw_main.check_fw_version", side_effect=_check):
            ok = _verify_flashed_versions(
                self.log, "host", "user", "pass", pairs, "release",
                diag_bin="/tmp/diagnostics", workflow=True,
            )
        self.assertTrue(ok)
        self.assertEqual(seen, [0, 1])

    def test_explicit_slot_without_inventory_row_has_no_guessed_index(self):
        self.assertIsNone(_explicit_diag_index(1, []))
        self.assertIsNone(_explicit_diag_index(1, [{"index": 0, "switch_id": 0}]))
        self.assertEqual(_explicit_diag_index(1, [{"index": 1, "switch_id": 0}]), 1)

    def test_workflow_verify_fails_without_diag_index(self):
        with mock.patch("flash_fw.flashfw_main.check_fw_version") as check:
            ok = _verify_flashed_versions(
                self.log, "host", "user", "pass",
                [("/dev/ttyUSB1", "/tmp/all_image.bin", 1)],
                "release", diag_bin="/tmp/diagnostics", workflow=True,
            )
        self.assertFalse(ok)
        check.assert_not_called()

    def test_standalone_verify_without_index_uses_uart(self):
        with mock.patch("flash_fw.flashfw_main.check_fw_version") as check, \
                mock.patch(
                    "flash_fw.flashfw_main._check_fw_version_via_uart",
                    return_value=True,
                ) as uart:
            ok = _verify_flashed_versions(
                self.log, "host", "user", "pass",
                [("/dev/ttyUSB1", "/tmp/all_image.bin", 1)],
                "release", diag_bin="/tmp/diagnostics", workflow=False,
            )
        self.assertTrue(ok)
        check.assert_not_called()
        uart.assert_called_once()

    def test_uart_verify_keeps_named_port_when_sid_is_shared(self):
        detail = {
            "payload": {
                "probes": [
                    {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0, "sn": "SN-A"},
                    {"port": "/dev/ttyUSB1", "ok": True, "switch_id": 0, "sn": "SN-B"},
                ],
            }
        }
        seen = []

        def _read(_logger, _ip, _user, _password, port, _diag):
            seen.append(port)
            return "01.00.00", 0, "SN-B"

        with mock.patch(
            "stress.reboottest.remote_checks.resolve_uart_map",
            return_value=(None, None, None, None, detail),
        ), mock.patch(
            "flash_fw.flashfw_main._uart_devinfo_version", side_effect=_read,
        ), mock.patch(
            "flash_fw.flashfw_main._read_version_from_image",
            return_value=("01.00.00", "image"),
        ):
            ok = _check_fw_version_via_uart(
                self.log, "host", "user", "pass", "/tmp/all_image.bin",
                "/dev/ttyUSB1", 0, "release", "/tmp/diagnostics",
            )
        self.assertTrue(ok)
        self.assertEqual(seen, ["/dev/ttyUSB1"])

    def test_discovery_failed_is_not_switch_info(self):
        text = "[ERROR]:Discovery failed. Unable to discover any supported MEP device(s)."
        self.assertIsNone(_switch_info_from_devinfo(text))
        ok = _switch_info_from_devinfo(
            "FW Version: 01.00.76.01\nSwitch ID: 0\nSN: 0000000000000000000000000000\n"
        )
        self.assertEqual(ok["fw"], "01.00.76.01")
        self.assertEqual(ok["switch_id"], 0)

    def test_standalone_inband_switch_info_failure_does_not_pass_on_uart(self):
        with mock.patch(
            "flash_fw.flashfw_main.check_fw_version",
            side_effect=Exception("Get current device info failed."),
        ), mock.patch(
            "flash_fw.flashfw_main._check_fw_version_via_uart",
            return_value=True,
        ) as uart:
            ok = _verify_flashed_versions(
                self.log, "host", "user", "pass",
                [("/dev/ttyUSB2", "/tmp/all_image.bin", 0, 0)],
                "release", diag_bin="/tmp/diagnostics", workflow=False,
            )
        self.assertFalse(ok)
        uart.assert_not_called()

    def test_uart_verify_rejects_version_without_switch_id(self):
        detail = {
            "payload": {
                "probes": [
                    {"port": "/dev/ttyUSB2", "ok": True, "switch_id": 0, "sn": "SN-A"},
                ],
            }
        }

        def _read(_logger, _ip, _user, _password, _port, _diag):
            return "01.00.76.01", None, "SN-A"

        with mock.patch(
            "stress.reboottest.remote_checks.resolve_uart_map",
            return_value=(None, None, None, None, detail),
        ), mock.patch(
            "flash_fw.flashfw_main._uart_devinfo_version", side_effect=_read,
        ), mock.patch(
            "flash_fw.flashfw_main._read_version_from_image",
            return_value=("01.00.76.01", "image"),
        ):
            ok = _check_fw_version_via_uart(
                self.log, "host", "user", "pass", "/tmp/all_image.bin",
                "/dev/ttyUSB2", 0, "release", "/tmp/diagnostics",
            )
        self.assertFalse(ok)

    def test_uart_verify_follows_unique_switch_id_after_uart_swap(self):
        detail = {
            "payload": {
                "probes": [
                    {"port": "/dev/ttyUSB2", "ok": True, "switch_id": 1, "sn": "SN-A"},
                    {"port": "/dev/ttyUSB3", "ok": True, "switch_id": 0, "sn": "SN-B"},
                ],
            }
        }
        seen = []

        def _read(_logger, _ip, _user, _password, port, _diag):
            seen.append(port)
            if port == "/dev/ttyUSB2":
                return "01.00.76.01", 1, "SN-A"
            return "01.00.76.01", 0, "SN-B"

        with mock.patch(
            "stress.reboottest.remote_checks.resolve_uart_map",
            return_value=(None, None, None, None, detail),
        ), mock.patch(
            "flash_fw.flashfw_main._uart_devinfo_version", side_effect=_read,
        ), mock.patch(
            "flash_fw.flashfw_main._read_version_from_image",
            return_value=("01.00.76.01", "image"),
        ):
            ok = _check_fw_version_via_uart(
                self.log, "host", "user", "pass", "/tmp/all_image.bin",
                "/dev/ttyUSB2", 0, "release", "/tmp/diagnostics",
            )
        self.assertTrue(ok)
        self.assertEqual(seen, ["/dev/ttyUSB3"])

    def test_uart_verify_shared_sid_does_not_jump_when_flashed_port_gone(self):
        detail = {
            "payload": {
                "probes": [
                    {"port": "/dev/ttyUSB0", "ok": True, "switch_id": 0, "sn": "SN-A"},
                    {"port": "/dev/ttyUSB1", "ok": True, "switch_id": 0, "sn": "SN-B"},
                ],
            }
        }
        with mock.patch(
            "stress.reboottest.remote_checks.resolve_uart_map",
            return_value=(None, None, None, None, detail),
        ), mock.patch(
            "flash_fw.flashfw_main._uart_devinfo_version",
        ) as read:
            ok = _check_fw_version_via_uart(
                self.log, "host", "user", "pass", "/tmp/all_image.bin",
                "/dev/ttyUSB2", 0, "release", "/tmp/diagnostics",
            )
        self.assertFalse(ok)
        read.assert_not_called()

    def test_inband_read_requires_switch_id_and_retries(self):
        import tempfile
        calls = {"n": 0}

        def _capture(*_a, **_k):
            calls["n"] += 1
            if calls["n"] < 2:
                return 0, "[ERROR]:Discovery failed. Unable to discover any supported MEP device(s).", ""
            return 0, "FW Version: 01.00.76.01\nSwitch ID: 1\n", ""

        fd, path = tempfile.mkstemp(prefix="devinfo_")
        os.close(fd)
        try:
            with mock.patch(
                "stress.reboottest.remote_checks.resolve_diag_bin",
                return_value="/tmp/diagnostics",
            ), mock.patch(
                "stress.reboottest.utils.remote_capture_output",
                side_effect=_capture,
            ), mock.patch(
                "flash_fw.flashfw_main._run_path", return_value=path,
            ), mock.patch("flash_fw.flashfw_main.time.sleep"):
                info = read_cur_switch_info(
                    self.log, "host", "user", "pass", 1, diag_bin="/tmp/diagnostics",
                )
        finally:
            os.remove(path)
        self.assertEqual(info["switch_id"], 1)
        self.assertEqual(info["fw"], "01.00.76.01")
        self.assertEqual(calls["n"], 2)

    def test_inband_read_fails_when_switch_info_never_arrives(self):
        import tempfile
        fd, path = tempfile.mkstemp(prefix="devinfo_")
        os.close(fd)
        try:
            with mock.patch(
                "stress.reboottest.remote_checks.resolve_diag_bin",
                return_value="/tmp/diagnostics",
            ), mock.patch(
                "stress.reboottest.utils.remote_capture_output",
                return_value=(
                    0,
                    "[ERROR]:Discovery failed. Unable to discover any supported MEP device(s).",
                    "",
                ),
            ), mock.patch(
                "flash_fw.flashfw_main._run_path", return_value=path,
            ), mock.patch("flash_fw.flashfw_main.time.sleep"):
                with self.assertRaises(Exception) as ctx:
                    read_cur_switch_info(
                        self.log, "host", "user", "pass", 0, diag_bin="/tmp/diagnostics",
                    )
        finally:
            os.remove(path)
        self.assertIn("Get current device info failed", str(ctx.exception))

    def test_version_match_fails_when_switch_id_differs(self):
        import tempfile
        fd, path = tempfile.mkstemp(prefix="version_all_")
        os.close(fd)
        try:
            with mock.patch(
                "flash_fw.flashfw_main.read_cur_switch_info",
                return_value={"fw": "01.00.76.01", "switch_id": 1, "sn": None},
            ), mock.patch(
                "flash_fw.flashfw_main._read_version_from_image",
                return_value=("01.00.76.01", "image"),
            ), mock.patch(
                "flash_fw.flashfw_main._run_path", return_value=path,
            ):
                ok = check_fw_version(
                    self.log, "host", "user", "pass", "/tmp/all_image.bin",
                    release="release", index=0, diag_bin="/tmp/diagnostics",
                    expected_sid=0,
                )
        finally:
            os.remove(path)
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
