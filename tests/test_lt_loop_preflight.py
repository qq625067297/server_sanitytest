# -*- coding: utf-8 -*-
"""lt_loop 开测前只检查本场端口的链路和 Switch 状态。"""

import logging
import unittest

from lt_stress.lt_loop_test.core.link_preflight import (
    check_selected_ports,
    evaluate_port_once,
    parse_switch_width,
    switch_view_problem,
)
from lt_stress.lt_loop_test.core.pcie_device import PCIeDevice
from lt_stress.lt_loop_test.core.pcie_types import PortType


class _Cap:
    def __init__(self, port_type):
        self.port_type = port_type


class FakeDev:
    PCI_LINK_STATUS = PCIeDevice.PCI_LINK_STATUS

    def __init__(self, bdf, port_type, links, children=None, readable=None, dlllarc=None, ids=None):
        self.bdf = bdf
        self.capabilities = _Cap(port_type)
        self.links = links
        self.children = children or {}
        self.readable = readable or {}
        self.dlllarc = dlllarc or {}
        self.ids = ids or {}

    def read_config(self, offset, length, bdf=None):
        target = bdf or self.bdf
        if offset == self.PCI_LINK_STATUS:
            return self.links[target][4]
        if offset == 0x00:
            if target in self.ids:
                return self.ids[target][0]
            if self.readable.get(target, True):
                return 0x10DE
            return 0xFFFF
        if offset == 0x02:
            if target in self.ids:
                return self.ids[target][1]
            return 0x26B5
        raise KeyError(offset)

    def _parse_lnk_sta(self, raw):
        return PCIeDevice._parse_lnk_sta(raw)

    def link_up_ok(self, speed, width, training, dll_active, require_dll):
        return PCIeDevice.link_up_ok(speed, width, training, dll_active, require_dll)

    def reports_dll_active(self, bdf=None):
        return bool(self.dlllarc.get(bdf or self.bdf, True))

    def is_config_readable(self, bdf=None):
        target = bdf or self.bdf
        if target in self.readable:
            return bool(self.readable[target])
        vend = self.read_config(0x00, 2, target)
        return vend not in (0, 0xFFFF)

    def list_downstream_bdfs(self, bdf=None):
        return list(self.children.get(bdf or self.bdf, []))


def _lnk(speed, width, training=False, dll=True):
    raw = (speed & 0x0F) | ((width & 0x3F) << 4)
    if training:
        raw |= 0x0800
    if dll:
        raw |= 0x2000
    return speed, width, training, dll, raw


class LtLoopPreflightTest(unittest.TestCase):
    def test_switch_width_text(self):
        self.assertEqual(parse_switch_width("x16"), 16)
        self.assertEqual(parse_switch_width("x0"), 0)
        self.assertIsNone(switch_view_problem({"state": "UP", "width": "x16", "speed": "Gen1"}))
        self.assertIsNotNone(switch_view_problem({"state": "Down", "width": "x0"}))

    def test_down_dsp_is_rejected(self):
        dsp = "0000:17:00.0"
        ep = "0000:18:00.0"
        dev = FakeDev(
            dsp,
            PortType.DSP,
            {dsp: _lnk(1, 0, dll=False)},
            children={dsp: [ep]},
            readable={ep: False},
            ids={ep: (0xFFFF, 0xFFFF)},
        )
        err = evaluate_port_once(
            dev,
            dsp,
            switch_detail={"state": "Down", "speed": "Gen1", "width": "x0"},
            switch_info={"switch_index": 0, "port": 1},
        )
        self.assertIsNotNone(err)
        self.assertIn("开测前链路未就绪", err)
        self.assertIn("x0", err)
        self.assertIn("0000:17:00.0", err)
        self.assertIn("Link Status=Down", err)

    def test_up_dsp_with_readable_ep_passes(self):
        dsp = "0000:a9:00.0"
        ep = "0000:aa:00.0"
        dev = FakeDev(
            dsp,
            PortType.DSP,
            {dsp: _lnk(1, 16)},
            children={dsp: [ep]},
            readable={ep: True},
        )
        self.assertIsNone(
            evaluate_port_once(
                dev,
                dsp,
                switch_detail={"state": "UP", "speed": "Gen1", "width": "x16"},
                switch_info={"switch_index": 1, "port": 8},
            )
        )

    def test_dsp_up_but_ep_unreadable_fails(self):
        dsp = "0000:17:00.0"
        ep = "0000:18:00.0"
        dev = FakeDev(
            dsp,
            PortType.DSP,
            {dsp: _lnk(1, 16)},
            children={dsp: [ep]},
            readable={ep: False},
            ids={ep: (0xFFFF, 0xFFFF)},
        )
        err = evaluate_port_once(dev, dsp)
        self.assertIn("0000:18:00.0", err)
        self.assertIn("配置空间不可读", err)

    def test_usp_without_dlllarc_can_be_up(self):
        usp = "0000:16:00.0"
        dev = FakeDev(
            usp,
            PortType.USP,
            {usp: _lnk(4, 16, dll=False)},
            children={usp: []},
            dlllarc={usp: False},
        )
        self.assertIsNone(evaluate_port_once(dev, usp))

    def test_check_only_selected_devices(self):
        good = "0000:a9:00.0"
        bad = "0000:17:00.0"
        ep_good = "0000:aa:00.0"
        ep_bad = "0000:18:00.0"
        opened = []

        def factory(bdf):
            opened.append(bdf)
            if bdf == good:
                return FakeDev(
                    good,
                    PortType.DSP,
                    {good: _lnk(1, 16)},
                    children={good: [ep_good]},
                )
            return FakeDev(
                bad,
                PortType.DSP,
                {bad: _lnk(1, 0, dll=False)},
                children={bad: [ep_bad]},
                readable={ep_bad: False},
            )

        log = logging.getLogger("preflight-test")
        errors = check_selected_ports(
            log,
            [good],
            settle_s=0.2,
            device_factory=factory,
            switch_reader=lambda bdf: (None, None),
            ltssm_reader=lambda bdf: "当前 GEN1 X0，停留 Detect.Quiet",
        )
        self.assertEqual(errors, [])
        self.assertEqual(opened, [good])

        errors = check_selected_ports(
            log,
            [bad],
            settle_s=0.2,
            device_factory=factory,
            switch_reader=lambda bdf: (
                {"switch_index": 0, "port": 1},
                {"state": "Down", "width": "x0", "speed": "Gen1"},
            ),
            ltssm_reader=lambda bdf: "当前 GEN1 X0，停留 Detect.Quiet",
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("Detect.Quiet", errors[0])
        self.assertIn(bad, opened)


if __name__ == "__main__":
    unittest.main()
