#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lt_stress", "gpu_stab"))

from metrics import (  # noqa: E402
    fluctuation_pct,
    parse_nccl_busbw,
    parse_nvb_sum,
    parse_p2p_bw,
)


class GpuStabMetricsTest(unittest.TestCase):
    def test_nvb_sum(self):
        text = "SUM host_to_all_memcpy_sm 102.14\n"
        self.assertAlmostEqual(parse_nvb_sum(text), 102.14)

    def test_nccl_busbw(self):
        text = "# Out of bounds values : 0 OK\n# Avg bus bandwidth    : 6.00107\n"
        v, err = parse_nccl_busbw(text)
        self.assertIsNone(err)
        self.assertAlmostEqual(v, 6.00107, places=4)

    def test_fluctuation(self):
        self.assertIsNone(fluctuation_pct([1.0]))
        self.assertAlmostEqual(fluctuation_pct([100.0, 104.0]), 3.921568627, places=4)
        self.assertGreater(fluctuation_pct([100.0, 110.0]), 5.0)

    def test_p2p_bw(self):
        text = """
Unidirectional P2P=Enabled Bandwidth Matrix (GB/s)
   D\\D     0      1      2
     0   0.00  20.00  19.00
     1  20.00   0.00  18.00
     2  19.00  18.00   0.00
"""
        v = parse_p2p_bw(text)
        self.assertIsNotNone(v)
        self.assertAlmostEqual(v, (20 + 19 + 20 + 18 + 19 + 18) / 6.0, places=3)


if __name__ == "__main__":
    unittest.main()
