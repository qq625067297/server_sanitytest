#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""lt_his station/id 推断纯函数单测（不依赖硬件）。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT / "tests"))

from core_path import ensure_project_root  # noqa: E402

ensure_project_root()

from lt_stress.lt_loop_test.core.switch_serial import (  # noqa: E402
    annotate_lt_his_fields,
    infer_lt_his_modulus,
    lt_his_cmd,
    resolve_lt_his,
)
from lt_stress.lt_loop_test.core.switch_diag import (  # noqa: E402
    ltssm_confirms_l1,
    parse_ltssm_states,
)


# 图一：站间距约 4
CHIP_A = [(0, 0), (1, 4), (2, 8), (3, 12), (4, 16), (6, 24)]
# 图二：站间距约 8（Stn1 未配置）
CHIP_B = [(0, 0), (2, 16), (3, 24), (4, 32), (5, 40), (6, 48)]


class TestLtHisMap(unittest.TestCase):
    def test_modulus_chip_a_span4(self):
        self.assertEqual(infer_lt_his_modulus(CHIP_A), 4)

    def test_modulus_chip_b_span8(self):
        self.assertEqual(infer_lt_his_modulus(CHIP_B), 8)

    def test_chip_a_port8(self):
        mod = infer_lt_his_modulus(CHIP_A)
        stn, idx, m = resolve_lt_his(8, stn=2, modulus=mod)
        self.assertEqual((stn, idx, m), (2, 1, 4))
        self.assertEqual(lt_his_cmd(stn, idx), "lt_his 2 1")

    def test_chip_b_port16_not_station4(self):
        mod = infer_lt_his_modulus(CHIP_B)
        stn, idx, m = resolve_lt_his(16, stn=2, modulus=mod)
        self.assertEqual((stn, idx, m), (2, 1, 8))
        self.assertNotEqual(stn, 4)  # 旧 port//4 会错成 4

    def test_x4_bifurcation_ids(self):
        pairs = [(2, 16), (2, 17), (2, 18), (2, 19)]
        mod = infer_lt_his_modulus(pairs)
        self.assertEqual(mod, 4)
        ids = [resolve_lt_his(p, stn=2, modulus=mod)[1] for _, p in pairs]
        self.assertEqual(ids, [1, 2, 3, 4])

    def test_x2_bifurcation_ids(self):
        pairs = [(2, p) for p in range(16, 24)]
        mod = infer_lt_his_modulus(pairs)
        self.assertEqual(mod, 8)
        ids = [resolve_lt_his(p, stn=2, modulus=mod)[1] for _, p in pairs]
        self.assertEqual(ids, list(range(1, 9)))

    def test_annotate_fields(self):
        ports = [
            {"stn": "0", "port": 0},
            {"stn": "2", "port": 16},
            {"stn": "3", "port": 24},
        ]
        mod = annotate_lt_his_fields(ports)
        self.assertEqual(mod, 8)
        self.assertEqual(ports[1]["lt_his_station"], 2)
        self.assertEqual(ports[1]["lt_his_id"], 1)
        self.assertEqual(ports[1]["lt_his_modulus"], 8)

    def test_fallback_without_stn(self):
        stn, idx, mod = resolve_lt_his(8)
        self.assertEqual((stn, idx, mod), (2, 1, 4))

    def test_parse_cli_lt_his_format(self):
        text = (
            "Cur link Status Cap: 0xf1050040 - GEN5 X16\r\n"
            "[11] - L0, GEN5\r\n"
            "[10] - Recovery.Idle, GEN5\r\n"
            "[0e] - Recovery.Speed, GEN1\r\n"
            "[14] - L1.Idle, GEN1\r\n"
            "[13] - L123.Send.Eidle, GEN1\r\n"
        )
        rows = parse_ltssm_states(text)
        self.assertEqual(rows[0], (0, "L0", 5))
        self.assertEqual(rows[3], (3, "L1.Idle", 1))
        ok, reason = ltssm_confirms_l1(text)
        self.assertTrue(ok, reason)

    def test_parse_uart_with_nul_bytes(self):
        # 固件行间夹 \\x00，旧正则会因 ]\\x00- 匹配失败
        text = (
            "\x00[11] - L0, GEN5\r\n"
            "\x00[14]\x00 - L1.Idle, GEN1\r\n"
            "\x00cmd>\x00"
        )
        rows = parse_ltssm_states(text)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][1], "L1.Idle")
        ok, reason = ltssm_confirms_l1(text)
        self.assertTrue(ok, reason)


if __name__ == "__main__":
    unittest.main()
