#!/usr/bin/env python3
"""gpu_perf PCIe path helpers. No DUT."""
import logging
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "gpu_perf"))

import pcie_path
import run_gpu_perf


class GpuPciePathTest(unittest.TestCase):
    def test_parse_speed_and_payload(self):
        self.assertEqual(pcie_path.parse_link_speed("32.0 GT/s PCIe"), (32.0, 5))
        self.assertEqual(pcie_path.parse_link_speed("16.0 GT/s"), (16.0, 4))
        theo = pcie_path.payload_gbps(5, 16, 256)
        self.assertAlmostEqual(theo, 3.938 * 16 * 256 / 276.0, places=3)

    def test_replay_parse(self):
        text = "        Replay Counter                        : 7\n"
        self.assertEqual(pcie_path.parse_replay_counter(text), 7)
        self.assertIsNone(pcie_path.parse_replay_counter("no counter"))

    def test_post_load_gen3_below_path_cap_fails(self):
        pre = [{
            "index": 0, "bdf": "0000:01:00.0",
            "cur_gen": 4, "max_gen": 4, "path_max_gen": 4,
            "cur_width": 16, "max_width": 16, "path_max_width": 16,
            "replay": 1,
        }]
        post = [dict(pre[0], cur_gen=3)]
        checks = pcie_path.evaluate_link(pre, post, replay_max=10)
        failed = [text for ok, text in checks if not ok]
        self.assertTrue(any("链路最小能力" in text for text in failed))
        self.assertTrue(any("负载前后" in text for text in failed))
        self.assertFalse(any("空闲降速" in text for _ok, text in checks))

    def test_speed_drop_to_gen1_is_idle(self):
        pre = [{
            "index": 6, "bdf": "0000:ac:00.0",
            "cur_gen": 4, "max_gen": 4, "path_max_gen": 4,
            "cur_width": 16, "max_width": 16, "path_max_width": 16,
            "replay": 1,
        }]
        post = [dict(pre[0], cur_gen=1)]
        checks = pcie_path.evaluate_link(pre, post, replay_max=10)
        self.assertTrue(all(ok for ok, _text in checks))
        self.assertTrue(any("空闲降速" in text for _ok, text in checks))

    def test_idle_speed_below_path_cap_does_not_fail(self):
        pre = [{
            "index": 6, "bdf": "0000:ac:00.0",
            "cur_gen": 1, "max_gen": 4, "path_max_gen": 4,
            "cur_width": 16, "max_width": 16, "path_max_width": 16,
            "replay": 1,
        }]
        post = [dict(pre[0])]
        checks = pcie_path.evaluate_link(pre, post, replay_max=10)
        self.assertTrue(all(ok for ok, _text in checks))
        self.assertTrue(any("空闲降速" in text for _ok, text in checks))

    def test_width_below_path_cap_fails(self):
        row = {
            "index": 0, "bdf": "0000:01:00.0",
            "cur_gen": 4, "max_gen": 4, "path_max_gen": 4,
            "cur_width": 8, "max_width": 16, "path_max_width": 16,
            "replay": 1,
        }
        checks = pcie_path.evaluate_link([row], [row], replay_max=10)
        failed = [text for ok, text in checks if not ok]
        self.assertTrue(any("链路最小能力" in text for text in failed))

    def test_idle_gen1_training_up_is_not_a_drop(self):
        pre = [{
            "index": 6, "bdf": "0000:ac:00.0",
            "cur_gen": 1, "max_gen": 4, "cur_width": 16, "max_width": 16,
            "replay": None,
        }]
        post = [{
            "index": 6, "bdf": "0000:ac:00.0",
            "cur_gen": 4, "max_gen": 4, "cur_width": 16, "max_width": 16,
            "replay": None,
        }]
        checks = pcie_path.evaluate_link(pre, post, replay_max=10)
        self.assertTrue(all(ok for ok, _text in checks))
        self.assertTrue(any("Gen1 x16 -> Gen4 x16" in text for _ok, text in checks))

    def test_width_drop_still_fails(self):
        pre = [{
            "index": 0, "bdf": "0000:01:00.0",
            "cur_gen": 4, "max_gen": 4, "cur_width": 16, "max_width": 16,
            "replay": 0,
        }]
        post = [{
            "index": 0, "bdf": "0000:01:00.0",
            "cur_gen": 4, "max_gen": 4, "cur_width": 8, "max_width": 16,
            "replay": 0,
        }]
        checks = pcie_path.evaluate_link(pre, post, replay_max=10)
        failed = [text for ok, text in checks if not ok]
        self.assertTrue(any("负载前后" in text for text in failed))

    def test_stable_link_and_replay_limit(self):
        row = {
            "index": 1, "bdf": "0000:02:00.0",
            "cur_gen": 5, "max_gen": 5, "cur_width": 16, "max_width": 16,
            "replay": 3,
        }
        ok_checks = pcie_path.evaluate_link([row], [dict(row, replay=8)], replay_max=10)
        self.assertTrue(all(ok for ok, _text in ok_checks))
        bad = pcie_path.evaluate_link([row], [dict(row, replay=20)], replay_max=10)
        self.assertTrue(any((not ok) and "replay" in text for ok, text in bad))

    def test_missing_replay_skips(self):
        row = {
            "index": 0, "bdf": "0000:01:00.0",
            "cur_gen": 5, "max_gen": 5, "cur_width": 16, "max_width": 16,
            "replay": None,
        }
        checks = pcie_path.evaluate_link([row], [row], replay_max=10)
        self.assertTrue(all(ok for ok, _text in checks))
        self.assertTrue(any("跳过" in text for _ok, text in checks))

    def test_card_floor_follows_link_theory(self):
        row = {"cur_gen": 5, "max_gen": 5, "path_max_gen": 5, "cur_width": 16, "mps": 256}
        need, theo, source = pcie_path.card_floor(row, 256, 0.65, 40.0)
        self.assertEqual(source, "theory")
        self.assertAlmostEqual(need, theo * 0.65, places=3)
        gen4 = pcie_path.card_floor(
            {"cur_gen": 4, "max_gen": 4, "path_max_gen": 4, "cur_width": 16, "mps": 256},
            256, 0.65, 40.0,
        )
        gen5 = pcie_path.card_floor(
            {"cur_gen": 5, "max_gen": 5, "path_max_gen": 5, "cur_width": 16, "mps": 256},
            256, 0.65, 40.0,
        )
        self.assertEqual(gen4[2], "theory")
        self.assertEqual(gen5[2], "theory")
        self.assertLess(gen4[0], gen5[0])
        missing = pcie_path.card_floor({"cur_gen": 5, "cur_width": 16}, "", 0.65, 40.0)
        self.assertEqual(missing, (40.0, None, "fallback"))
        zero = pcie_path.card_floor(row, 256, 0, 40.0)
        self.assertEqual(zero, (40.0, None, "fallback"))

    def test_idle_gen1_floor_uses_path_speed_cap(self):
        idle = {
            "cur_gen": 1, "max_gen": 4, "path_max_gen": 4,
            "cur_width": 16, "max_width": 16, "mps": 256,
        }
        need, theo, source = pcie_path.card_floor(idle, 256, 0.65, 40.0)
        gen4 = pcie_path.payload_gbps(4, 16, 256)
        gen1 = pcie_path.payload_gbps(1, 16, 256)
        self.assertEqual(source, "theory")
        self.assertAlmostEqual(theo, gen4, places=3)
        self.assertGreater(theo, gen1)
        self.assertAlmostEqual(need, gen4 * 0.65, places=3)
        self.assertGreater(26.73, need)
        self.assertLess(10.0, need)
        slower_hop = dict(idle, path_max_gen=3)
        hop_need, hop_theo, _source = pcie_path.card_floor(slower_hop, 256, 0.65, 40.0)
        self.assertAlmostEqual(hop_theo, pcie_path.payload_gbps(3, 16, 256), places=3)
        self.assertLess(hop_need, need)

    def test_host_pairs_align_memcpy_matrix(self):
        self.assertEqual(
            pcie_path.host_pairs([0, 1], [51.2, 50.8]),
            [(0, 51.2), (1, 50.8)],
        )
        self.assertEqual(
            pcie_path.host_pairs([2, 3], [1.0, 2.0, 3.0], [[48.1], [47.5]]),
            [(2, 48.1), (3, 47.5)],
        )
        self.assertEqual(
            pcie_path.host_pairs([0, 1], [9.0], [[46.0, 45.5]]),
            [(0, 46.0), (1, 45.5)],
        )
        self.assertIsNone(pcie_path.host_pairs([0, 1], [40.0]))

    def test_judge_host_bw_uses_per_card_theory(self):
        args = run_gpu_perf.build_parser().parse_args([])
        runner = run_gpu_perf.Runner.__new__(run_gpu_perf.Runner)
        runner.args = args
        runner.vendor = "nvidia"
        runner.mps = "256"
        runner.logger = logging.getLogger("test_gpu_pcie_path")
        runner.checks = []
        runner.check = lambda ok, text: runner.checks.append((bool(ok), text))
        runner.results = {
            "sw4": {
                "gpus": [0, 1],
                "h2d": {"samples": [50.0, 20.0], "matrix": [[50.0], [20.0]]},
                "pcie_path": {"post": [
                    {"index": 0, "cur_gen": 5, "max_gen": 5, "path_max_gen": 5, "cur_width": 16, "mps": 256},
                    {"index": 1, "cur_gen": 4, "max_gen": 4, "path_max_gen": 4, "cur_width": 16, "mps": 256},
                ]},
            },
        }
        runner.judge_host_bw("sw4", "单switch 4GPU", "H2D", [50.0, 20.0], None)
        self.assertTrue(all(ok for ok, _text in runner.checks))
        self.assertTrue(any("GPU 0" in text and "理论" in text for _ok, text in runner.checks))
        self.assertTrue(any("GPU 1" in text and "理论" in text for _ok, text in runner.checks))
        runner.checks = []
        runner.judge_host_bw("sw4", "单switch 4GPU", "H2D", [50.0, 20.0], 40.0)
        self.assertTrue(any((not ok) and "40.00" in text for ok, text in runner.checks))

    def test_theory_pct_and_gen4_pair_floor(self):
        self.assertAlmostEqual(pcie_path.resolve_theory_ratio(65, None), 0.65)
        self.assertAlmostEqual(pcie_path.resolve_theory_ratio(70, None), 0.70)
        self.assertAlmostEqual(pcie_path.resolve_theory_ratio(65, 0.80), 0.80)
        post = [
            {"index": 0, "cur_gen": 1, "max_gen": 4, "path_max_gen": 4, "cur_width": 16, "mps": 256},
            {"index": 1, "cur_gen": 4, "max_gen": 4, "path_max_gen": 4, "cur_width": 16, "mps": 256},
        ]
        need, theo, source = pcie_path.min_card_floor(post, [0, 1], 256, 0.65, 40.0)
        self.assertEqual(source, "theory")
        self.assertGreater(26.34, need)
        self.assertLess(need, 40.0)
        args = run_gpu_perf.build_parser().parse_args(["--pcie-theory-pct", "70"])
        self.assertEqual(args.pcie_theory_pct, 70.0)
        self.assertIsNone(args.d2d_min)
        self.assertIsNone(args.p2p_min)

    def test_efficiency_uses_negotiated_link(self):
        post = [{
            "index": 0, "bdf": "0000:01:00.0",
            "cur_gen": 1, "max_gen": 5, "path_max_gen": 5, "cur_width": 16, "mps": 256,
        }]
        theo = pcie_path.payload_gbps(5, 16, 256)
        good = pcie_path.evaluate_efficiency(post, [theo * 0.80], [0], 256, 0.65, "H2D")
        bad = pcie_path.evaluate_efficiency(post, [theo * 0.40], [0], 256, 0.65, "H2D")
        self.assertTrue(all(ok for ok, _text in good))
        self.assertTrue(any(not ok for ok, _text in bad))
        skipped = pcie_path.evaluate_efficiency(
            [{"index": 0, "cur_gen": 5, "cur_width": 16, "mps": None}],
            [10.0], [0], "", 0.65, "H2D",
        )
        self.assertTrue(all(ok for ok, _text in skipped))
        self.assertTrue(any("跳过" in text for _ok, text in skipped))

    def test_nvidia_link_overrides_idle_sysfs_only_on_live_root(self):
        with tempfile.TemporaryDirectory() as td:
            bdf = "0000:21:00.0"
            base = os.path.join(td, bdf)
            os.makedirs(base)
            for name, value in (
                ("current_link_speed", "2.5 GT/s PCIe\n"),
                ("max_link_speed", "16.0 GT/s PCIe\n"),
                ("current_link_width", "16\n"),
                ("max_link_width", "16\n"),
            ):
                with open(os.path.join(base, name), "w", encoding="utf-8") as fh:
                    fh.write(value)
            orig_bdf = pcie_path.gpu_bdf
            orig_replay = pcie_path.read_replay
            orig_mps = pcie_path.read_mps_bytes
            orig_smi = pcie_path.read_nvidia_link
            pcie_path.gpu_bdf = lambda _index: bdf
            pcie_path.read_replay = lambda _index: None
            pcie_path.read_mps_bytes = lambda _bdf: 256
            pcie_path.read_nvidia_link = lambda _index: (4, 4, 16, 16)
            try:
                fake = pcie_path.snapshot_one(0, sysfs_root=td)
                live = pcie_path.snapshot_one(0, sysfs_root="/sys/bus/pci/devices")
            finally:
                pcie_path.gpu_bdf = orig_bdf
                pcie_path.read_replay = orig_replay
                pcie_path.read_mps_bytes = orig_mps
                pcie_path.read_nvidia_link = orig_smi
            self.assertEqual(fake["cur_gen"], 1)
            self.assertEqual(live["cur_gen"], 4)
            self.assertEqual(live["max_gen"], 4)
            self.assertEqual(live["cur_width"], 16)

    def test_snapshot_reads_sysfs(self):
        with tempfile.TemporaryDirectory() as td:
            bdf = "0000:21:00.0"
            base = os.path.join(td, bdf)
            os.makedirs(base)
            for name, value in (
                ("current_link_speed", "32.0 GT/s PCIe\n"),
                ("max_link_speed", "32.0 GT/s PCIe\n"),
                ("current_link_width", "16\n"),
                ("max_link_width", "16\n"),
            ):
                with open(os.path.join(base, name), "w", encoding="utf-8") as fh:
                    fh.write(value)
            orig_bdf = pcie_path.gpu_bdf
            orig_replay = pcie_path.read_replay
            orig_mps = pcie_path.read_mps_bytes
            pcie_path.gpu_bdf = lambda _index: bdf
            pcie_path.read_replay = lambda _index: 4
            pcie_path.read_mps_bytes = lambda _bdf: 256
            try:
                rec = pcie_path.snapshot_one(0, sysfs_root=td)
            finally:
                pcie_path.gpu_bdf = orig_bdf
                pcie_path.read_replay = orig_replay
                pcie_path.read_mps_bytes = orig_mps
            self.assertEqual(rec["cur_gen"], 5)
            self.assertEqual(rec["max_width"], 16)
            self.assertEqual(rec["replay"], 4)
            self.assertEqual(rec["mps"], 256)

    def test_path_speed_cap_is_the_slowest_hop(self):
        with tempfile.TemporaryDirectory() as td:
            hops = (
                ("0000:a7:01.0", "16.0 GT/s PCIe\n", "16\n"),
                ("0000:a8:00.0", "8.0 GT/s PCIe\n", "16\n"),
                ("0000:ac:00.0", "16.0 GT/s PCIe\n", "16\n"),
            )
            parent = td
            for bdf, speed, width in hops:
                parent = os.path.join(parent, bdf)
                os.makedirs(parent)
                with open(os.path.join(parent, "max_link_speed"), "w", encoding="utf-8") as fh:
                    fh.write(speed)
                with open(os.path.join(parent, "max_link_width"), "w", encoding="utf-8") as fh:
                    fh.write(width)
            bus = os.path.join(td, "bus")
            os.makedirs(bus)
            os.symlink(parent, os.path.join(bus, "0000:ac:00.0"))
            gen, width = pcie_path.path_link_caps("0000:ac:00.0", sysfs_root=bus)
            self.assertEqual(gen, 3)
            self.assertEqual(width, 16)


if __name__ == "__main__":
    unittest.main()
