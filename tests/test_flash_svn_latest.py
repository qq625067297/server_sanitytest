# -*- coding: utf-8 -*-
"""Out-of-band SVN flash must pick the newest product archive, not the last log entry."""
import logging
import unittest
from unittest import mock

from flash_fw.flashfw_main import select_latest_svn_archive
from flash_fw.inband_flash import pick_latest_svn_rel


class FlashSvnLatestTest(unittest.TestCase):
    def test_log_order_last_file_is_not_the_latest_package(self):
        # Same additions the 20261229 flash log collected. The old loop kept the last match.
        logged = [
            "/fw_versions/yunxi/yunduv/debug/yunxi_yunduv104_debug_20261224.zip",
            "/fw_versions/yunxi/yunduv/debug/yunxi_yunduv_debug_20261106.zip",
            "/fw_versions/yunxi/yunduv/debug/yunxi_yunduv_debug_20261028.zip",
        ]
        self.assertTrue(logged[-1].endswith("20261028.zip"))
        chosen = pick_latest_svn_rel(logging.getLogger("svn-latest"), logged)
        self.assertTrue(chosen.endswith("yunxi_yunduv104_debug_20261224.zip"))

    def test_select_latest_uses_product_directory_listing(self):
        listed = [
            "fw_versions/yunxi/yunduv/debug/yunxi_yunduv_debug_20261028.zip",
            "fw_versions/yunxi/yunduv/debug/yunxi_yunduv_debug_20261106.zip",
            "fw_versions/yunxi/yunduv/debug/yunxi_yunduv104_debug_20261224.zip",
        ]
        with mock.patch(
            "flash_fw.inband_flash.list_svn_archives", return_value=listed,
        ):
            chosen = select_latest_svn_archive(
                logging.getLogger("svn-latest"), "yunxi", "yunduv", "debug",
            )
        self.assertTrue(chosen.endswith("yunxi_yunduv104_debug_20261224.zip"))


if __name__ == "__main__":
    unittest.main()
