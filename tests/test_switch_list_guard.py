# -*- coding: utf-8 -*-
"""A short or renumbered diagnostics --list must not become switch identity."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from comm.switch_list_guard import (  # noqa: E402
    IncompleteSwitchList,
    collect_complete_switch_list,
    map_covers_mep,
    maps_mismatch_reason,
    switch_list_gap,
)
from comm.resolve_uart_map import parse_diagnostics_list_rows  # noqa: E402


LIVE = ["0000:1d:00.0", "0000:8f:00.0"]
FULL = """
Index/Name    SwitchID    SN    FwVersion    NvmeName    PCIAddr    Type
0) SD85104    0    0000000000000000000000000000    01.00.76.01    /dev/nvme2    0000:1d:00.0    Switch
1) SD85104    1    0000000000000000000000000000    01.00.76.01    /dev/nvme1    0000:8f:00.0    Switch
"""
SHORT = """
Index/Name    SwitchID    SN    FwVersion    NvmeName    PCIAddr    Type
0) SD85104    1    0000000000000000000000000000    01.00.76.01    /dev/nvme1    0000:8f:00.0    Switch
"""


class SwitchListGuardTest(unittest.TestCase):
    def test_complete_list_matches_live_meps(self):
        rows = parse_diagnostics_list_rows(FULL)
        self.assertEqual(switch_list_gap(rows, LIVE), "")

    def test_renumbered_short_list_is_a_gap(self):
        rows = parse_diagnostics_list_rows(SHORT)
        gap = switch_list_gap(rows, LIVE)
        self.assertIn("0000:1d:00.0", gap)

    def test_retry_accepts_list_after_it_recovers(self):
        texts = [SHORT, FULL]
        sleeps = []

        def run_list():
            return texts.pop(0)

        rows = collect_complete_switch_list(
            run_list,
            parse_diagnostics_list_rows,
            live_meps=LIVE,
            retries=3,
            retry_delay=1,
            sleep=sleeps.append,
        )
        self.assertEqual([row["pci_addr"] for row in rows], LIVE)
        self.assertEqual(sleeps, [1])

    def test_short_list_fails_after_retries(self):
        with self.assertRaises(IncompleteSwitchList):
            collect_complete_switch_list(
                lambda: SHORT,
                parse_diagnostics_list_rows,
                live_meps=LIVE,
                retries=2,
                retry_delay=0,
                sleep=lambda _s: None,
            )

    def test_no_live_mep_keeps_parsed_rows(self):
        rows = collect_complete_switch_list(
            lambda: SHORT,
            parse_diagnostics_list_rows,
            live_meps=[],
            retries=1,
            retry_delay=0,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pci_addr"], "0000:8f:00.0")

    def test_map_on_other_switch_bus_does_not_cover_listed_mep(self):
        ports = [{
            "type": "USP",
            "bdf": "0000:16:00.0",
            "primary_bus": "16",
            "subordinate_bus": "1f",
            "downstream": [{"bdf": "0000:1d:00.0"}],
        }]
        self.assertIs(map_covers_mep(ports, "0000:1d:00.0"), True)
        self.assertIs(map_covers_mep(ports, "0000:8f:00.0"), False)
        reason = maps_mismatch_reason(
            [{"index": "0", "mep_bdf": "0000:8f:00.0"}],
            [{"switch_index": 0, "ports": ports}],
        )
        self.assertIn("0000:8f:00.0", reason)


if __name__ == "__main__":
    unittest.main()
