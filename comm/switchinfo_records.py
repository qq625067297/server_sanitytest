# -*- coding: utf-8 -*-
"""Switchinfo 记录解析/归一化：AER 状态位解析、记录排序与远端 rc 归一。

从 ``comm/switchinfo.py`` 抽出的一组纯函数（仅依赖标准库 ``re`` / ``sys``）。
``switchinfo.py`` 以 ``from .switchinfo_records import *`` 再导出，
既有 ``from comm.switchinfo import ...`` 调用点不变。

DUT 单文件部署时随 ``switchinfo.py`` 一起上传
（见 ``remote_get_check_switchinfo`` 的 payload 清单）。
"""
from __future__ import annotations

import re
import sys

__all__ = [
    "parse_cesta",
    "parse_devsta",
    "parse_uesta",
    "normalize_switchinfo_record",
    "sort_switchinfo_records",
    "normalize_remote_rc",
]


def parse_cesta(cesta_hex):
    if not cesta_hex or not re.match(r'^[0-9A-Fa-f]+$', cesta_hex):
        return ''

    v = int(cesta_hex, 16)
    flags = [
        ("RxErr", 0),
        ("BadTLP", 6),
        ("BadDLLP", 7),
        ("Rollover", 8),
        ("Timeout", 12),
        ("AdvNonFatalErr", 13),
    ]
    parts = []
    for name, bit in flags:
        parts.append(f"{name}{['-', '+'][ (v >> bit) & 1 ]}")
    return " ".join(parts)

def parse_devsta(devsta_hex):
    if not devsta_hex or not re.match(r'^[0-9A-Fa-f]+$', devsta_hex):
        return ''
    v = int(devsta_hex, 16)
    flags = [
        ("CorrErr", 0),
        ("NonFatalErr", 1),
        ("FatalErr", 2),
        ("UnsupReq", 3),
        ("AuxPwr", 4),
        ("TransPend", 5),
    ]
    parts = []
    for name, bit in flags:
        parts.append(f"{name}{['-', '+'][ (v >> bit) & 1 ]}")
    return " ".join(parts)

def parse_uesta(uesta_hex):
    if not uesta_hex or not re.match(r'^[0-9A-Fa-f]+$', uesta_hex):
        return ''
    v = int(uesta_hex, 16)
    flags = [
        ("DLP", 0),
        ("SDES", 1),
        ("TLP", 2),
        ("FCP", 3),
        ("CmpltTO", 4),
        ("CmpltAbrt", 5),
        ("UnxCmplt", 6),
        ("RxOF", 7),
        ("MalfTLP", 8),
        ("ECRC", 9),
        ("UnsupReq", 10),
        ("ACSViol", 13),
    ]
    parts = []
    for name, bit in flags:
        parts.append(f"{name}{['-', '+'][ (v >> bit) & 1 ]}")
    return " ".join(parts)


def normalize_switchinfo_record(record):
    if hasattr(record, "_asdict"):
        record = record._asdict()
    else:
        record = dict(record)
    if isinstance(record.get("children"), list):
        record["children"] = sorted(record["children"])
    return record


def sort_switchinfo_records(records):
    normalized_records = [normalize_switchinfo_record(record) for record in records]

    def sort_key(record):
        switchid = record.get("switchid")
        try:
            switchid = int(switchid)
        except (TypeError, ValueError):
            switchid = sys.maxsize
        return (
            switchid,
            record.get("device_bdf") or "",
            record.get("type") or "",
            record.get("device_id") or "",
        )

    return sorted(normalized_records, key=sort_key)


def normalize_remote_rc(ret):
    """ssh_client.execute_command may return False on connect failure; False==0 is True in Python."""
    if ret is False or ret is None:
        return 1
    if ret is True:
        return 0
    try:
        return int(ret)
    except (TypeError, ValueError):
        return 1
