# -*- coding: utf-8 -*-
"""SERVER_SYS_FUN_023 parsers / endpoint helpers."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unittest import mock

from comm.crosslink_fun import (
    CROSSLINK_AUTO,
    CROSSLINK_JSON,
    CROSSLINK_NONE,
    CROSSLINK_REMOTE_JSON,
    CROSSLINK_REMOTE_TMP,
    CROSSLINK_SIX,
    _ensure_fabric_link,
    auto_cs_set_six,
    available_port_keys,
    classify_crosslink,
    crosslink_spec_text,
    cs_set_failure_reason,
    endpoints_from_spec,
    ensure_crosslink_json_before_set,
    parse_crosslink_spec,
    parse_cs_get,
    parse_fabric_ports,
    prepare_dut_crosslink_json,
)
from comm.workflow import merge_step_flat


_CS_GET = """
0) /dev/nvme0 0000:16:00.0 Port4(s0p4) Port8(s1p0) Port20(s0p20)
1) /dev/nvme1 0000:37:00.0 Port4(s0p4) Port8(s1p0)
"""

_PORT_ALL = """
Stn    Port    Type     MRR     MPS    MPSS    LinkSpeed      LinkWidth    ClkMode               PBus    State
5      20      F-USP    512     512    512     Gen5 / Gen5    x16 / x16    Common without ssc    0       UP
1      4       F-DSP    512     512    512     Gen5 / Gen5    x16 / x16    Common without ssc    0       UP
0      0       DSP      4096    256    512     Gen1 / Gen5    x16 / x16    Common without ssc    17      UP
"""


class CrosslinkFunTest(unittest.TestCase):
    def test_parse_cs_get_and_keys(self):
        rows = parse_cs_get(_CS_GET)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["index"], 0)
        keys = available_port_keys(rows)
        self.assertIn((0, 20), keys)
        self.assertIn((1, 4), keys)

    def test_parse_fabric_ports(self):
        found = parse_fabric_ports(_PORT_ALL)
        kinds = {x["type"] for x in found}
        self.assertEqual(kinds, {"F-USP", "F-DSP"})
        usp = next(x for x in found if x["type"] == "F-USP")
        self.assertEqual(usp["state"], "UP")
        self.assertEqual(usp["cur_speed"], "GEN5")
        self.assertEqual(usp["cur_width"], "x16")
        for item in found:
            item.setdefault("switch", 0 if item["type"] == "F-USP" else 1)
        _ensure_fabric_link(found, expect_speed="Gen5", expect_width="x16")

    def test_parse_crosslink_six(self):
        six, path = parse_crosslink_spec("0 20 0 1 4 0")
        self.assertEqual(six, ["0", "20", "0", "1", "4", "0"])
        self.assertIsNone(path)
        self.assertEqual(
            endpoints_from_spec(six),
            [(0, 20), (1, 4)],
        )

    def test_endpoints_from_json(self):
        payload = {
            "configs": [
                {
                    "usp": {"switch": 0, "port": 20, "clock": 0},
                    "dsp": {"switch": 1, "port": 4, "clock": 0},
                }
            ]
        }
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "crosslink.json")
            with open(path, "w", encoding="utf-8") as fh:
                import json
                json.dump(payload, fh)
            six, jp = parse_crosslink_spec(path)
            self.assertIsNone(six)
            self.assertEqual(jp, os.path.abspath(path))
            self.assertEqual(endpoints_from_spec(None, json_path=jp), [(0, 20), (1, 4)])

    def test_classify_crosslink(self):
        self.assertEqual(classify_crosslink(None), CROSSLINK_NONE)
        self.assertEqual(classify_crosslink(""), CROSSLINK_NONE)
        self.assertEqual(classify_crosslink(None, empty_means="auto"), CROSSLINK_AUTO)
        self.assertEqual(classify_crosslink("auto"), CROSSLINK_AUTO)
        self.assertEqual(classify_crosslink("0 20 0 1 4 0"), CROSSLINK_SIX)
        self.assertEqual(classify_crosslink("crosslink.json"), CROSSLINK_JSON)

    def test_auto_cs_set_six(self):
        six = auto_cs_set_six(_CS_GET)
        self.assertEqual(six, ["0", "4", "0", "1", "4", "0"])
        self.assertIsNone(parse_crosslink_spec(None)[0])
        self.assertIsNone(parse_crosslink_spec("")[1])
        six2, path = parse_crosslink_spec([0, 20, 0, 1, 4, 0])
        self.assertEqual(six2, ["0", "20", "0", "1", "4", "0"])
        self.assertIsNone(path)

    def test_prepare_dut_uploads_local_json_to_var_tmp(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "crosslink.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{}")
            with mock.patch("comm.ssh_ops.remotecp", return_value=0) as put:
                with mock.patch("comm.ssh_ops.remotecmd") as remote_cmd:
                    got = prepare_dut_crosslink_json(
                        None, "192.168.10.220", "root", "1", path,
                    )
        self.assertEqual(got, CROSSLINK_REMOTE_JSON)
        self.assertEqual(CROSSLINK_REMOTE_JSON, "/var/tmp/crosslink.json")
        self.assertEqual(CROSSLINK_REMOTE_TMP, CROSSLINK_REMOTE_JSON)
        put.assert_called_once()
        self.assertEqual(put.call_args[0][0], os.path.abspath(path))
        self.assertEqual(put.call_args[0][1], CROSSLINK_REMOTE_JSON)
        remote_cmd.assert_not_called()

    def test_prepare_dut_uses_specified_path_when_local_missing(self):
        remote = "/home/diagnostics_release/crosslink.json"
        with mock.patch("comm.ssh_ops.remotecp") as put:
            with mock.patch("comm.ssh_ops.remotecmd", return_value=0) as remote_cmd:
                got = prepare_dut_crosslink_json(
                    None, "192.168.10.220", "root", "1", remote,
                )
        self.assertEqual(got, remote)
        put.assert_not_called()
        self.assertEqual(remote_cmd.call_count, 1)
        self.assertIn(remote, remote_cmd.call_args[0][0])
        self.assertNotIn("find ", remote_cmd.call_args[0][0])

    def test_workflow_crosslink_only(self):
        m = merge_step_flat({"crosslink": "0 20 0 1 4 0"}, {"crosslink": "/tmp/c.json"})
        self.assertEqual(m["crosslink"], "/tmp/c.json")
        self.assertNotIn("crosslink_set", m)

    def test_crosslink_spec_text_list(self):
        self.assertEqual(crosslink_spec_text([0, 20, 0, 1, 4, 0]), "0 20 0 1 4 0")
        self.assertEqual(crosslink_spec_text(" auto "), "auto")

    def test_confirm_fabric_applied_accepts_live_ports(self):
        from comm.crosslink_fun import confirm_fabric_applied

        calls = []

        def fake_capture(_logger, _host, _user, _password, _diag, args, _timeout=None):
            argv = [str(a) for a in args]
            calls.append(argv)
            if "--list" in argv:
                return 0, "0) sw0\n"
            return 0, _PORT_ALL

        with mock.patch("comm.crosslink_fun._diag_capture", side_effect=fake_capture), \
                mock.patch("comm.crosslink_fun._live_switch_meps", return_value=[]):
            confirm_fabric_applied(
                None, "diagnostics", host="192.168.10.220",
                username="root", password="1", spec="auto",
            )
        self.assertTrue(any(item[-2:] == ["port", "all"] for item in calls))

    def test_confirm_fabric_applied_fails_without_fabric_ports(self):
        from comm.crosslink_fun import confirm_fabric_applied

        def fake_capture(_logger, _host, _user, _password, _diag, args, _timeout=None):
            argv = [str(a) for a in args]
            if "--list" in argv:
                return 0, "0) sw0\n"
            return 0, "0      0       DSP      4096    256    512     Gen1 / Gen5    x16 / x16    Common without ssc    17      UP\n"

        with mock.patch("comm.crosslink_fun._diag_capture", side_effect=fake_capture), \
                mock.patch("comm.crosslink_fun._live_switch_meps", return_value=[]), \
                mock.patch("time.sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                confirm_fabric_applied(
                    None, "diagnostics", host="192.168.10.220",
                    username="root", password="1", spec="0 20 0 1 4 0",
                )
        self.assertIn("fabric still not set after cs set", str(ctx.exception))

    def test_cs_set_skip_without_fabric_is_failure(self):
        skipped = (
            "[WARNING]:usp/dsp switch or port is None, skip this config.\n"
            "Parse json parameters end.\n"
            "Fabric configuration by pairs end.\n"
        )
        self.assertTrue(cs_set_failure_reason(0, skipped))
        applied = (
            "Parse json parameters end.\n"
            "Fabric set switch-0 port-32 as usp success!!\n"
            "Fabric set switch-1 port-0 as dsp success!!\n"
            "Fabric configuration by pairs end.\n"
        )
        self.assertEqual(cs_set_failure_reason(0, applied), "")
        mixed = skipped + "Fabric set switch-0 port-20 as usp success!!\n"
        self.assertEqual(cs_set_failure_reason(0, mixed), "")
        live = "set switch-1 port-20 as usp success!!\n"
        self.assertEqual(cs_set_failure_reason(0, live), "")
        live_mixed = skipped + "set switch-1 port-20 as usp success!!\n"
        self.assertEqual(cs_set_failure_reason(0, live_mixed), "")
        self.assertTrue(cs_set_failure_reason(1, applied))

    def test_json_is_uploaded_before_cs_set_path_is_returned(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "crosslink.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{}")
            order = []

            def fake_put(*_args, **_kwargs):
                order.append("upload")
                return 0

            with mock.patch("comm.ssh_ops.remotecp", side_effect=fake_put):
                got = ensure_crosslink_json_before_set(
                    None, "192.168.10.220", "root", "1", path, CROSSLINK_REMOTE_JSON,
                )
        self.assertEqual(got, CROSSLINK_REMOTE_JSON)
        self.assertEqual(order, ["upload"])

    def test_missing_dut_json_blocks_cs_set(self):
        remote = "/var/tmp/crosslink.json"
        with mock.patch("comm.crosslink_fun.remote_crosslink_json_exists", return_value=False):
            with self.assertRaises(RuntimeError) as ctx:
                ensure_crosslink_json_before_set(
                    None, "192.168.10.220", "root", "1", remote, remote,
                )
        self.assertIn("not on DUT", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
