#!/usr/bin/env python3
"""comm/probe.py：共享拓扑解析与工具候选位置。

收敛 gpu_perf 与 switch_stress 各自重复的「nvidia-smi topo -m 解析」与
「工具装在哪」两处知识，并钉住 DUT 上传契约（两个套件都要带上本文件）。
"""
import os
import sys
import unittest
from unittest import mock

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
    def test_rows_parse(self):
        parsed = probe.topo_rows(TOPO)
        self.assertIsNotNone(parsed)
        ids, conns, tails = parsed
        self.assertEqual(ids, [0, 1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(conns[0][1], "PIX")
        self.assertEqual(conns[0][4], "SYS")
        self.assertEqual(tails[0], ["0-47", "0"])

    def test_rows_empty_and_ansi(self):
        self.assertIsNone(probe.topo_rows(""))
        self.assertIsNone(probe.topo_rows("no gpu rows here"))
        ansi = "\x1b[1m" + TOPO + "\x1b[0m"
        self.assertEqual(probe.topo_rows(ansi)[0], [0, 1, 2, 3, 4, 5, 6, 7])

    def test_components_by_pix(self):
        ids, conns, _tails = probe.topo_rows(TOPO)
        self.assertEqual(probe.topo_components(ids, conns), [[0, 1, 2, 3], [4, 5, 6, 7]])


class ProbeTopoConsumerTest(unittest.TestCase):
    def test_gpu_perf_parse_topo(self):
        from gpu_perf.perf_parse import parse_topo

        self.assertEqual(parse_topo(TOPO), [[0, 1, 2, 3], [4, 5, 6, 7]])
        self.assertIsNone(parse_topo(""))

    def test_switch_stress_parse_topo(self):
        from switch_stress.suite_parse import parse_topo

        topo = parse_topo(TOPO)
        self.assertEqual(topo.groups, [[0, 1, 2, 3], [4, 5, 6, 7]])
        self.assertEqual(topo.numa[0], "0")
        self.assertEqual(topo.numa[4], "1")
        self.assertEqual(topo.cross, "SYS")
        self.assertIsNone(parse_topo(""))


class ProbeCandidateTest(unittest.TestCase):
    def test_nccl_env_is_first_and_deduped(self):
        with mock.patch.dict(os.environ, {"NCCL_HOME": "/tmp/nccl-x"}, clear=False):
            cands = probe.nccl_home_candidates()
        self.assertEqual(cands[0], os.path.abspath("/tmp/nccl-x"))
        self.assertEqual(len(cands), len(set(cands)))

    def test_nvb_env_included(self):
        with mock.patch.dict(os.environ, {"NVBANDWIDTH": "/tmp/nvb-x"}, clear=False):
            cands = probe.nvbandwidth_candidates()
        self.assertIn(os.path.abspath("/tmp/nvb-x"), cands)


class ProbeUploadContractTest(unittest.TestCase):
    def test_probe_uploaded_to_dut(self):
        import gpu_perf.remote_runner as gpu_remote
        import switch_stress.remote_runner as switch_remote

        self.assertIn(("comm/probe.py", "comm/probe.py"), gpu_remote._COMM_UPLOAD)
        self.assertIn(("comm/probe.py", "comm/probe.py"), switch_remote._COMM_UPLOAD)


if __name__ == "__main__":
    unittest.main()
