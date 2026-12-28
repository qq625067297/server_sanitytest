# -*- coding: utf-8 -*-
"""Lane Margin 端口/链路分类：Gen 解析、链路可用判定与 portid modulus 推断。

从 ``comm/lane_margin_test.py`` 抽出的一组纯函数（仅依赖标准库 ``math`` / ``re``）。
``lane_margin_test`` 以 ``from ... import *`` 再导出这些名字，既有调用点保持不变。

DUT 单文件部署时随 ``lane_margin_test.py`` 一起上传
（见 ``run_remote`` 内的上传清单）。
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "MIN_GEN",
    "GEN_RE",
    "infer_modulus",
    "resolve_portid",
    "modulus_for_ports",
    "parse_gen",
    "negotiated_gen",
    "_SPEED_SIDES_RE",
    "link_is_up",
    "port_kind",
    "port_skip_reason",
    "parse_ltssm_current_state",
    "ltssm_is_l0",
    "ltssm_skip_reason",
]
MIN_GEN = 4
GEN_RE = re.compile(r"Gen\s*(\d+)", re.I)
# diagnostics ltssm: STATE0 is the current state. STATE number grows older.
_LTSSM_STATE0_RE = re.compile(r"STATE\s*0\s*:\s*(\S+)", re.I)


def infer_modulus(stn_ports: List[Tuple[int, int]]) -> int:
    if not stn_ports:
        return 4
    by_stn: Dict[int, List[int]] = {}
    for stn, port in stn_ports:
        by_stn.setdefault(int(stn), []).append(int(port))
    if not by_stn:
        return 4
    max_per = max(len(v) for v in by_stn.values())
    if max_per > 4:
        return 8
    if max_per >= 2:
        return 4
    ordered = sorted((s, min(ports)) for s, ports in by_stn.items())
    if len(ordered) < 2:
        return 4
    gaps = [ordered[i + 1][1] - ordered[i][1] for i in range(len(ordered) - 1)]
    gaps = [g for g in gaps if g > 0]
    if not gaps:
        return 4
    g = gaps[0]
    for x in gaps[1:]:
        g = math.gcd(g, x)
    if g <= 0:
        return 4
    return 8 if (g % 8 == 0) else 4


def resolve_portid(port: int, modulus: int) -> int:
    """串口 lm 的 portid：port % {4|8} + 1（与截图 lm 2 1 6 / lt_his 一致）。"""
    mod = 8 if int(modulus) == 8 else 4
    return (int(port) % mod) + 1


def modulus_for_ports(ports: List[Dict[str, Any]], pairs: List[Tuple[int, int]]) -> int:
    """Prefer the modulus stamped when the snapshot was built.

    That value comes from the full station/port list (4 ports per station, or
    8). Re-inferring from only the links that are UP right now can turn an
    8-port station into 4.
    """
    mods = []
    for row in ports or []:
        try:
            mod = int(row.get("lt_his_modulus"))
        except (TypeError, ValueError, AttributeError):
            continue
        if mod in (4, 8):
            mods.append(mod)
    uniq = set(mods)
    if len(uniq) == 1:
        return uniq.pop()
    return infer_modulus(pairs)


def parse_gen(speed: str) -> Optional[int]:
    m = GEN_RE.search(speed or "")
    return int(m.group(1)) if m else None


_SPEED_SIDES_RE = re.compile(
    r"^\s*(Gen\s*(\d+)|-)\s*/\s*(Gen\s*(\d+)|-)\s*$",
    re.I,
)


def negotiated_gen(speed: str) -> Optional[int]:
    """取协商速率（``GenX / GenY`` 左侧）。``- / Gen5`` → None，不能做 lane margin。"""
    text = (speed or "").strip()
    if not text:
        return None
    m = _SPEED_SIDES_RE.match(text)
    if m:
        return int(m.group(2)) if m.group(2) else None
    # 兼容只有单个 GenN 的写法
    return parse_gen(text)


def link_is_up(state: Any) -> bool:
    """仅 ``UP`` 可测；Down / linkdown / 空状态一律不可获取 lane margin。"""
    s = str(state or "").strip().lower()
    if not s:
        return False
    if s == "up":
        return True
    return False


def port_kind(ptype: Any) -> str:
    """Normalize diagnostics Port Type for lm selection / rec / report.

    Fabric aliases: ``F-USP`` → USP（用 ``--rec-usp``），``F-DSP`` → DSP（用 ``--rec-dsp``）。
    """
    t = str(ptype or "").strip().upper().replace("_", "-")
    if t in ("USP", "F-USP", "FUSP"):
        return "USP"
    if t in ("DSP", "F-DSP", "FDSP"):
        return "DSP"
    if t in ("FAB", "FABRIC", "F-FAB", "F-FABRIC"):
        return "Fab"
    return t or "UNK"


def port_skip_reason(
    port: Dict[str, Any],
    min_gen: int = MIN_GEN,
    max_gen: int = 5,
    include_types: Optional[set] = None,
) -> Optional[str]:
    """不可测原因；返回 None 表示可采集。"""
    include_types = include_types or {"DSP", "USP", "Fab"}
    wanted = {port_kind(x) for x in include_types}
    ptype = port.get("type")
    kind = port_kind(ptype)
    if kind not in wanted:
        return "type=%s" % ptype
    if not link_is_up(port.get("state")):
        return "linkdown/state=%s" % (port.get("state") or "")
    nego = negotiated_gen(port.get("speed") or "")
    if nego is None:
        return "no negotiated gen (%s)" % (port.get("speed") or "-")
    if nego < int(min_gen) or nego > int(max_gen):
        return "gen%s not in Gen%s-Gen%s" % (nego, min_gen, max_gen)
    return None


def parse_ltssm_current_state(text: str) -> str:
    """Current LTSSM name from ``diagnostics ltssm``. Empty if STATE0 is absent."""
    matched = _LTSSM_STATE0_RE.search(text or "")
    if not matched:
        return ""
    return matched.group(1).strip()


def ltssm_is_l0(state: str) -> bool:
    """Lane margin needs the current state to be L0. L0s and Recovery do not count."""
    name = str(state or "").strip()
    return name == "L0" or name.startswith("L0.")


def ltssm_skip_reason(text: str) -> Optional[str]:
    """Why this LTSSM dump cannot run lane margin. None means current state is L0."""
    state = parse_ltssm_current_state(text)
    if not state:
        return "ltssm unread"
    if not ltssm_is_l0(state):
        return "ltssm=%s" % state
    return None
