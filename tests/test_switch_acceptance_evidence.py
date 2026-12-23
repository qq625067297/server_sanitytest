from types import SimpleNamespace

import pytest

from lt_stress.gpu_stab.metrics import parse_nccl_busbw
from lt_stress.lt_loop_test.core.aer_ce import compare_snapshots
from switch_stress import run_suite


PORT = "0000:01:00.0 PCI bridge\n"
GOOD = PORT + " UESta: DLP-\n CESta: RxErr-\n"


@pytest.mark.parametrize("start,end,klog,status", [
    (GOOD, GOOD, "", "PASS"),
    (GOOD, "", None, "FAIL"),
    (GOOD, PORT, "", "FAIL"),
    (PORT, GOOD, "", "FAIL"),
    (GOOD, GOOD, None, "FAIL"),
    (GOOD, GOOD.replace("DLP-", "DLP+"), "", "FAIL"),
])
def test_aer_requires_comparable_evidence(monkeypatch, start, end, klog, status):
    monkeypatch.setattr(run_suite, "pci_blob", lambda: end)
    monkeypatch.setattr(run_suite, "dmesg_text", lambda: klog)
    ctx = SimpleNamespace(pci_before=run_suite.parse_uesta(start), xid_before=set(), assert_before=set())
    assert run_suite.case_aer(ctx).status == status


@pytest.mark.parametrize("start,end,reason", [
    (None, 7, "missing_sample"), (7, None, "missing_sample"),
    (7, 1, "counter_decreased"), (None, None, "no_host_samples"),
])
def test_ce_difference_distinguishes_unknown_from_zero(start, end, reason):
    def snap(value):
        return {"host": {} if value is None else {"port": {"counters": {"RxErr": value}}}}

    diff = compare_snapshots(snap(start), snap(end))
    assert diff["host_uncomparable"][0]["reason"] == reason
    assert not diff["has_new"]
    assert compare_snapshots(snap(0), snap(7))["host_new_ce"][0]["delta"] == 7


def test_nccl_without_footer_uses_busbw_only():
    row = "67108864 16777216 float sum -1 1200.0 55.00 96.00"
    header = "# size count type redop root time algbw busbw"
    assert parse_nccl_busbw(header + "\n" + row) == (96, None)
    assert parse_nccl_busbw(row)[0] is None
