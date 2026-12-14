# -*- coding: utf-8 -*-
"""Switch 自动发现按 vendor 匹配，不把型号写死成 5104。"""
import unittest

from lt_stress.lt_loop_test.core.pcie_device import (
    _is_target_switch_device,
    _switch_device_id_filter,
)


class SwitchDeviceIdFilterTest(unittest.TestCase):
    def test_empty_accepts_known_and_future_ids(self):
        self.assertIsNone(_switch_device_id_filter(""))
        self.assertIsNone(_switch_device_id_filter("*"))
        for did in ("5104", "5144", "5048", "abcd"):
            self.assertTrue(_is_target_switch_device("205e", did, "205e", None))

    def test_virtual_functions_stay_out(self):
        for did in ("0000", "0010", "0020", "0030", "0x0030"):
            self.assertFalse(_is_target_switch_device("205e", did, "205e", None))

    def test_other_vendor_stays_out(self):
        self.assertFalse(_is_target_switch_device("10de", "5104", "205e", None))

    def test_explicit_list_narrows(self):
        only = _switch_device_id_filter("0x5144, 5048")
        self.assertEqual(only, {"5144", "5048"})
        self.assertTrue(_is_target_switch_device("205e", "5144", "205e", only))
        self.assertTrue(_is_target_switch_device("205e", "5048", "205e", only))
        self.assertFalse(_is_target_switch_device("205e", "5104", "205e", only))
        self.assertFalse(_is_target_switch_device("205e", "0030", "205e", only))


if __name__ == "__main__":
    unittest.main()
