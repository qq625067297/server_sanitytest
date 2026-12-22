#!/usr/bin/env python3
"""PTY CR/LF handling keeps SOL lines and still collapses progress CR. No DUT."""
import os
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from comm.ssh import _normalize_pty_newlines, _sanitize_remote_line, read_exec_output


class _FakeChannel:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def recv_ready(self):
        return bool(self._chunks)

    def recv(self, _n):
        return self._chunks.pop(0)

    def recv_stderr_ready(self):
        return False

    def exit_status_ready(self):
        return not self._chunks

    def recv_exit_status(self):
        return 0


def _logged_lines(chunks):
    logger = Mock()
    read_exec_output(
        _FakeChannel(chunks),
        logger,
        real_time=True,
        unwrap=True,
        collect=False,
        sleep_always=False,
    )
    return [call.args[0] for call in logger.info.call_args_list]


class SshPtyNewlineTest(unittest.TestCase):
    def test_normalize_crlf_and_doubled_cr(self):
        self.assertEqual(_normalize_pty_newlines("aer\r\ncmd>\n"), "aer\ncmd>\n")
        self.assertEqual(
            _normalize_pty_newlines("Unsupported Request Error: S2P1(1)\r\r\ncmd>\r\n"),
            "Unsupported Request Error: S2P1(1)\ncmd>\n",
        )
        self.assertEqual(_normalize_pty_newlines("10%\r20%\n"), "10%\r20%\n")

    def test_sanitize_keeps_sol_line_and_progress_tail(self):
        self.assertEqual(
            _sanitize_remote_line("Unsupported Request Error: S2P1(1)\r\r\n"),
            "Unsupported Request Error: S2P1(1)",
        )
        self.assertEqual(_sanitize_remote_line("10%\r20%"), "20%")
        self.assertEqual(_sanitize_remote_line("toggle success!!\r"), "toggle success!!")

    def test_realtime_pty_keeps_aer_body(self):
        payload = (
            b"$ aer all\r\n"
            b"aer all\r\r\n"
            b"Unsupported Request Error: \x00S2P1(255)\r\r\n"
            b"\x00Advisory Non-Fatal Error: \x00S2P1(2)\r\r\n"
            b"\x00cmd>\x00\r\n"
        )
        lines = _logged_lines([payload])
        joined = "\n".join(lines)
        self.assertIn("Unsupported Request Error", joined)
        self.assertIn("Advisory Non-Fatal Error", joined)
        self.assertIn("cmd>", joined)

    def test_realtime_split_crlf_across_chunks(self):
        lines = _logged_lines([
            b"Unsupported Request Error: S2P1(1)\r",
            b"\r\ncmd>\r\n",
        ])
        self.assertEqual(lines[0], "Unsupported Request Error: S2P1(1)")
        self.assertIn("cmd>", lines[-1])

    def test_realtime_progress_cr_still_collapses(self):
        lines = _logged_lines([b"10%\r20%\r30%\n"])
        self.assertEqual(lines, ["30%"])


if __name__ == "__main__":
    unittest.main()
