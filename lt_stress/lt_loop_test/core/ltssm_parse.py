#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LTSSM 文本解析与判定（从 ``core/switch_diag.py`` 抽出）。

两类输入格式：
  - 带内 ``diagnostics … ltssm``：``STATE0: L0 SPEED: Gen5``（旧格式）
  - 串口 ``lt_his``（serial_check 直连）：``[11] - L0, GEN5``

只做纯文本 → 状态/判定，不做 subprocess / 文件副作用。
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

__all__ = [
    "_LTSSM_STATE_RE",
    "_LTSSM_UART_RE",
    "parse_ltssm_states",
    "ltssm_text_has_states",
    "group_ltssm_states",
    "ltssm_current_and_previous",
    "_fmt_ltssm_row",
    "_fmt_ltssm_group",
    "_ltssm_match_newest_groups",
    "_is_l0_name",
    "_is_target_speed_evidence",
    "ltssm_confirms_target_speed",
    "ltssm_confirms_l1",
    "ltssm_confirms_equalization",
    "ltssm_confirms_link_down",
    "ltssm_confirms_l0",
    "parse_ltssm_current_link",
    "format_ltssm_stay",
]

# 带内 ``diagnostics … ltssm``：STATE0: L0 SPEED: Gen5（旧格式）
_LTSSM_STATE_RE = re.compile(
    r"STATE\s*(\d+)\s*:\s*(\S+)\s+SPEED:\s*Gen\s*(\d+)",
    re.IGNORECASE,
)
# 串口 ``lt_his``（serial_check 直连，不进 cli）：[11] - L0, GEN5
_LTSSM_UART_RE = re.compile(
    r"\[\s*[0-9a-fA-F]+\]\s*-\s*([^,\r\n]+),\s*GEN\s*(\d+)",
    re.IGNORECASE,
)
# 串口 lt_his 当前链路：Cur link Status Cap: 0x10010c40 - GEN1 X0
_LTSSM_CUR_LINK_RE = re.compile(
    r"Cur\s+link\s+Status(?:\s+Cap)?\s*:\s*(0x[0-9a-fA-F]+)\s*-\s*GEN\s*(\d+)\s*X\s*(\d+)",
    re.IGNORECASE,
)


def parse_ltssm_states(text: str) -> List[Tuple[int, str, int]]:
    """Return [(state_idx, state_name, gen), ...]。

    - **带内 ltssm**：``STATE0: L0 SPEED: Gen5``，STATE 号越小越新。
    - **串口 lt_his**（serial_check）：``[11] - L0, GEN5``，按出现顺序编号
      （先出现=更新=idx0）；方括号内是状态码不是序号。
    """
    from .switch_serial import normalize_uart_text

    raw = normalize_uart_text(text or "")
    rows: List[Tuple[int, str, int]] = []
    for m in _LTSSM_STATE_RE.finditer(raw):
        rows.append((int(m.group(1)), m.group(2).strip(), int(m.group(3))))
    if rows:
        rows.sort(key=lambda x: x[0])
        return rows
    for i, m in enumerate(_LTSSM_UART_RE.finditer(raw)):
        rows.append((i, m.group(1).strip(), int(m.group(2))))
    return rows


def ltssm_text_has_states(text: str) -> bool:
    """回包是否含可解析状态（带内 STATEx 或串口 [nn]-Name,GENx）。"""
    return bool(parse_ltssm_states(text or ""))


def parse_ltssm_current_link(text: str) -> Optional[Tuple[str, int, int]]:
    """解析 lt_his 当前链路。返回 (raw, gen, width)；没有该行则 None。"""
    from .switch_serial import normalize_uart_text

    raw = normalize_uart_text(text or "")
    m = _LTSSM_CUR_LINK_RE.search(raw)
    if not m:
        return None
    return m.group(1).lower(), int(m.group(2)), int(m.group(3))


def format_ltssm_stay(text: str) -> str:
    """失败日志用的停留状态：当前 Gen/Width、最新 LTSSM、前一状态。"""
    states = parse_ltssm_states(text or "")
    current, previous = ltssm_current_and_previous(states)
    link = parse_ltssm_current_link(text or "")
    parts: List[str] = []
    if link is not None:
        parts.append("当前 GEN%s X%s" % (link[1], link[2]))
    elif current is not None:
        parts.append("当前 GEN%s" % current[2])
    if current is not None:
        parts.append("停留 %s" % current[1])
    if previous is not None:
        parts.append("前一状态 %s" % previous[1])
    return "，".join(parts)


def group_ltssm_states(
    states: List[Tuple[int, str, int]],
) -> List[List[Tuple[int, str, int]]]:
    """把 LTSSM 历史切成「组」（新→旧）。

    分组边界（遇到则开启新组）：
      - Gen 相对前一条变化（如 Gen3 组 → Gen1 组）
      - 进入 Recovery.Speed（新一轮切速/协商常见起点）

    返回 groups[0]=当前组（含 STATE0），groups[1]=上一组。
    """
    ordered = sorted(states, key=lambda x: x[0])
    if not ordered:
        return []
    groups: List[List[Tuple[int, str, int]]] = []
    cur: List[Tuple[int, str, int]] = [ordered[0]]
    for row in ordered[1:]:
        _i, name, gen = row
        _pi, _pn, prev_gen = cur[-1]
        start_new = (int(gen) != int(prev_gen)) or name.lower().startswith("recovery.speed")
        if start_new:
            groups.append(cur)
            cur = [row]
        else:
            cur.append(row)
    groups.append(cur)
    return groups


def ltssm_current_and_previous(
    states: List[Tuple[int, str, int]],
) -> Tuple[Optional[Tuple[int, str, int]], Optional[Tuple[int, str, int]]]:
    """兼容旧接口：当前条=STATE0，上一拍=STATE1。"""
    if not states:
        return None, None
    ordered = sorted(states, key=lambda x: x[0])
    current = ordered[0]
    previous = ordered[1] if len(ordered) > 1 else None
    return current, previous


def _fmt_ltssm_row(row: Optional[Tuple[int, str, int]]) -> str:
    if row is None:
        return "n/a"
    idx, name, gen = row
    return "STATE%s %s@Gen%s" % (idx, name, gen)


def _fmt_ltssm_group(group: Optional[List[Tuple[int, str, int]]]) -> str:
    if not group:
        return "n/a"
    gens = sorted({g for _i, _n, g in group})
    return "STATE%s..%s Gen%s" % (group[0][0], group[-1][0], gens)


def _ltssm_match_newest_groups(
    states: List[Tuple[int, str, int]],
    pred,
) -> Tuple[
    bool,
    str,
    Optional[List[Tuple[int, str, int]]],
    Optional[List[Tuple[int, str, int]]],
]:
    """只在「当前组 + 上一组」里匹配；不扫更早组。

    优先上一组：EP 节能后当前组常已是 Gen1，上一组更可能仍是目标 Gen 的
    L0 / Recovery.Speed。当前组自己命中也通过。
    """
    groups = group_ltssm_states(states)
    if not groups:
        return False, "no groups", None, None
    cur_g = groups[0]
    prev_g = groups[1] if len(groups) > 1 else None
    for label, g in (("previous_group", prev_g), ("current_group", cur_g)):
        if not g:
            continue
        for row in g:
            if pred(row):
                return True, "%s %s (%s)" % (
                    label, _fmt_ltssm_row(row), _fmt_ltssm_group(g),
                ), cur_g, prev_g
    return False, "current_group=%s previous_group=%s" % (
        _fmt_ltssm_group(cur_g), _fmt_ltssm_group(prev_g),
    ), cur_g, prev_g


def _is_l0_name(name: str) -> bool:
    return name == "L0" or name.startswith("L0.")


def _is_target_speed_evidence(name: str, gen: int, target_gen: int) -> bool:
    if int(gen) != int(target_gen):
        return False
    return _is_l0_name(name) or name.lower().startswith("recovery.speed")


def ltssm_confirms_target_speed(text: str, target_gen: int) -> Tuple[bool, str]:
    """切速兜底：只看当前组与上一组（按 Gen/Recovery.Speed 分段），不扫更早历史。"""
    target_gen = int(target_gen)
    states = parse_ltssm_states(text)
    if not states:
        return False, "no STATEx parsed"
    ok, reason, _cur, _prev = _ltssm_match_newest_groups(
        states,
        lambda row: _is_target_speed_evidence(row[1], row[2], target_gen),
    )
    if ok:
        return True, "target Gen%s via %s" % (target_gen, reason)
    return False, "no Gen%s in current/previous group (%s)" % (target_gen, reason)


def ltssm_confirms_l1(text: str) -> Tuple[bool, str]:
    """PCI-PM / ASPM L1：只看当前组与上一组。"""
    states = parse_ltssm_states(text)
    if not states:
        return False, "no STATEx parsed"

    def _pred(row: Tuple[int, str, int]) -> bool:
        name = row[1]
        return ("L1" in name.upper()) or name.upper().startswith("L123")

    ok, reason, _c, _p = _ltssm_match_newest_groups(states, _pred)
    if ok:
        return True, reason
    return False, "no L1 in current/previous group (%s)" % reason


def ltssm_confirms_equalization(text: str) -> Tuple[bool, str]:
    """Type4 TxEq：只看当前组与上一组是否 Recovery.Equalization*。"""
    states = parse_ltssm_states(text)
    if not states:
        return False, "no STATEx parsed"

    def _pred(row: Tuple[int, str, int]) -> bool:
        return "equalization" in row[1].lower()

    ok, reason, _c, _p = _ltssm_match_newest_groups(states, _pred)
    if ok:
        return True, reason
    return False, "no Equalization in current/previous group (%s)" % reason


def ltssm_confirms_link_down(text: str) -> Tuple[bool, str]:
    """Type2 disabled：只看当前组与上一组。"""
    states = parse_ltssm_states(text)
    if not states:
        return False, "no STATEx parsed"
    down_keys = ("disabled", "detect", "polling", "hotreset", "loopback")

    def _pred(row: Tuple[int, str, int]) -> bool:
        name = row[1].lower()
        return any(k in name for k in down_keys)

    ok, reason, _c, _p = _ltssm_match_newest_groups(states, _pred)
    if ok:
        return True, reason
    return False, "no Disabled/Detect/Polling in current/previous group (%s)" % reason


def ltssm_confirms_l0(text: str) -> Tuple[bool, str]:
    states = parse_ltssm_states(text)
    if not states:
        return False, "no STATEx parsed"

    def _pred(row: Tuple[int, str, int]) -> bool:
        return _is_l0_name(row[1])

    ok, reason, _c, _p = _ltssm_match_newest_groups(states, _pred)
    if ok:
        return True, reason
    return False, "no L0 in current/previous group (%s)" % reason
