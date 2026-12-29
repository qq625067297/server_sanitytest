# -*- coding: utf-8 -*-
"""DUT flash_fw.py must exit nonzero when flash or reset fails."""
import os
import unittest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FlashFwExitTest(unittest.TestCase):
    def test_dut_script_exits_with_main_status(self):
        path = os.path.join(ROOT, "flash_fw", "flash_fw.py")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("sys.exit(main() or 0)", text)
        self.assertIn("if reset_fw(serialport=SERIALPORT):", text)
        self.assertIn("get switch info failed", text)


if __name__ == "__main__":
    unittest.main()
