#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import logging
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from stress.reboottest.logs import log_run_header  # noqa: E402
from stress.reboottest.result_model import START_BANNER  # noqa: E402


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class RunHeaderTest(unittest.TestCase):
    def _capture(self, **kwargs):
        log = logging.getLogger("test_run_header_%s" % id(kwargs))
        log.handlers.clear()
        log.setLevel(logging.INFO)
        log.propagate = False
        handler = _ListHandler()
        log.addHandler(handler)
        log_run_header(log, **kwargs)
        return handler.lines

    def test_reboot_default_banner_unchanged(self):
        lines = self._capture(title="reboot stress test start", host="192.168.10.1")
        self.assertEqual(lines[0], START_BANNER)
        self.assertIn("reboot stress test start", lines[0])

    def test_crosslink_title_does_not_use_reboot_banner(self):
        lines = self._capture(title="crosslink_fun_main SERVER_SYS_FUN_023", host="192.168.10.211")
        self.assertNotIn("reboot stress test start", lines[0])
        self.assertIn("crosslink_fun_main SERVER_SYS_FUN_023", lines[0])
        self.assertEqual(lines[1], "crosslink_fun_main SERVER_SYS_FUN_023")

    def test_explicit_crosslink_banner(self):
        lines = self._capture(
            title="crosslink_fun_main SERVER_SYS_FUN_023",
            banner="crosslink_fun start",
        )
        self.assertIn("crosslink_fun start", lines[0])
        self.assertNotIn("reboot stress test start", lines[0])


if __name__ == "__main__":
    unittest.main()
