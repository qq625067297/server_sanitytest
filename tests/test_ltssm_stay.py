# -*- coding: utf-8 -*-
"""LTSSM stay-state text used by lt_loop failure logs."""

import unittest

from lt_stress.lt_loop_test.core.ltssm_parse import (
    format_ltssm_stay,
    parse_ltssm_current_link,
)


UART_FAIL = """
lt_his 0 1
Cur link Status Cap: 0x10010c40 - GEN1 X0
[05] - Pre Detect.Quiet, GEN1
[00] - Detect.Quiet, GEN1
[1f] - Hotreset, GEN1
[1e] - Hotreset.Entry, GEN1
[11] - L0, GEN1
"""

INBAND = """
STATE0: L0 SPEED: Gen4
STATE1: Recovery.Idle SPEED: Gen4
"""


class LtssmStayTest(unittest.TestCase):
    def test_uart_current_link_and_stay(self):
        self.assertEqual(parse_ltssm_current_link(UART_FAIL), ("0x10010c40", 1, 0))
        self.assertEqual(
            format_ltssm_stay(UART_FAIL),
            "当前 GEN1 X0，停留 Pre Detect.Quiet，前一状态 Detect.Quiet",
        )

    def test_inband_stay_without_current_link_line(self):
        self.assertIsNone(parse_ltssm_current_link(INBAND))
        self.assertEqual(
            format_ltssm_stay(INBAND),
            "当前 GEN4，停留 L0，前一状态 Recovery.Idle",
        )

    def test_empty_text(self):
        self.assertEqual(format_ltssm_stay(""), "")
        self.assertIsNone(parse_ltssm_current_link(""))


if __name__ == "__main__":
    unittest.main()
