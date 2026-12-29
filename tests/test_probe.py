#!/usr/bin/env python3
"""共享拓扑解析，以及两套测试各自保留的分组结果。"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from comm import probe

TOPO = """        GPU0    GPU1    GPU2    GPU3    GPU4    GPU5    GPU6    GPU7    CPU Affinity    NUMA Affinity
GPU0     X      PIX     PIX     PIX     SYS     SYS     SYS     SYS     0-47     0
GPU1    PIX      X      PIX     PIX     SYS     SYS     SYS     SYS     0-47     0
GPU2    PIX     PIX      X      PIX     SYS     SYS     SYS     SYS     0-47     0
GPU3    PIX     PIX     PIX      X      SYS     SYS     SYS     SYS     0-47     0
GPU4    SYS     SYS     SYS     SYS      X      PIX     PIX     PIX     48-95    1
GPU5    SYS     SYS     SYS     SYS     PIX      X      PIX     PIX     48-95    1
GPU6    SYS     SYS     SYS     SYS     PIX     PIX      X      PIX     48-95    1
GPU7    SYS     SYS     SYS     SYS     PIX     PIX     PIX      X      48-95    1
"""


class ProbeTopoTest(unittest.TestCase):
    def test_rows_and_ansi(self):
        parsed = probe.topo_rows("\x1b[1m" + TOPO + "\x1b[0m")
        self.assertIsNotNone(parsed)
        ids, conns, tails = parsed
        self.assertEqual(ids, [0, 1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(conns[0][1], "PIX")
        self.assertEqual(tails[0], ["0-47", "0"])
        self.assertIsNone(probe.topo_rows(""))

    def test_components(self):
        ids, conns, _tails = probe.topo_rows(TOPO)
        self.assertEqual(probe.topo_components(ids, conns), [[0, 1, 2, 3], [4, 5, 6, 7]])


class ProbeConsumerTest(unittest.TestCase):
    def test_gpu_perf_keeps_multi_gpu_groups(self):
        from gpu_perf.perf_parse import parse_topo

        self.assertEqual(parse_topo(TOPO), [[0, 1, 2, 3], [4, 5, 6, 7]])
        self.assertIsNone(parse_topo(""))

    def test_switch_stress_keeps_numa_and_cross(self):
        from switch_stress.suite_parse import parse_topo

        topo = parse_topo(TOPO)
        self.assertEqual(topo.groups, [[0, 1, 2, 3], [4, 5, 6, 7]])
        self.assertEqual(topo.numa[0], "0")
        self.assertEqual(topo.numa[4], "1")
        self.assertEqual(topo.cross, "SYS")
        ansi = parse_topo("\x1b[32m" + TOPO + "\x1b[0m")
        self.assertEqual(ansi.groups, [[0, 1, 2, 3], [4, 5, 6, 7]])


class ProbeUploadTest(unittest.TestCase):
    def test_probe_uploaded(self):
        import gpu_perf.remote_runner as gpu_remote
        import switch_stress.remote_runner as switch_remote

        self.assertIn(("comm/probe.py", "comm/probe.py"), gpu_remote._COMM_UPLOAD)
        self.assertIn(("comm/probe.py", "comm/probe.py"), switch_remote._COMM_UPLOAD)
        self.assertIn(("comm/proc_timeout.py", "comm/proc_timeout.py"), gpu_remote._COMM_UPLOAD)
        self.assertIn(("comm/proc_timeout.py", "comm/proc_timeout.py"), switch_remote._COMM_UPLOAD)
        self.assertIn(("comm/tool_resolve.py", "comm/tool_resolve.py"), gpu_remote._COMM_UPLOAD)


if __name__ == "__main__":
    unittest.main()
