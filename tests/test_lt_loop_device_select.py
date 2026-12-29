# -*- coding: utf-8 -*-
"""Explicit -d must win over lt_loop auto device discovery."""

import unittest

from lt_stress.lt_loop_test.core.pcie_types import (
    _expand_device_args,
    _normalize_pci_bdf,
    cli_device_args,
)
from lt_stress.remote_runner import SUITES, _build_argv


class LtLoopDeviceSelectTest(unittest.TestCase):
    def test_short_bdf_is_canonical(self):
        self.assertEqual(_normalize_pci_bdf("0000:a9:0.0"), "0000:a9:00.0")
        self.assertEqual(_normalize_pci_bdf("a9:0.0"), "0000:a9:00.0")
        self.assertEqual(_normalize_pci_bdf("0000:a9:00.0"), "0000:a9:00.0")
        self.assertEqual(_expand_device_args(["0000:a9:0.0"]), ["0000:a9:00.0"])

    def test_cli_device_ignores_config_defaults(self):
        self.assertEqual(
            cli_device_args(["--suite", "lt_loop", "-d", "0000:a9:0.0", "192.168.10.211"]),
            ["0000:a9:0.0"],
        )
        self.assertEqual(cli_device_args(["--device=0000:a9:00.0"]), ["0000:a9:00.0"])
        self.assertEqual(cli_device_args(["--auto-devices"]), [])

    def test_entry_drops_auto_devices_when_d_is_set(self):
        argv, _home, _bin = _build_argv(SUITES["lt_loop"], ["-d", "0000:a9:0.0"], "")
        self.assertIn("-d", argv)
        self.assertIn("0000:a9:0.0", argv)
        self.assertNotIn("--auto-devices", argv)
        self.assertNotIn("--min-auto-dsp", argv)
        self.assertIn("--config", argv)

    def test_entry_keeps_auto_devices_without_d(self):
        argv, _home, _bin = _build_argv(SUITES["lt_loop"], [], "")
        self.assertIn("--auto-devices", argv)
        self.assertIn("--min-auto-dsp", argv)
        self.assertEqual(argv[argv.index("--min-auto-dsp") + 1], "1")


if __name__ == "__main__":
    unittest.main()
