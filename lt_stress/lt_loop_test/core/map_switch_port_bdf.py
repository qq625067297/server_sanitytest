#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Map Switch diagnostics Port <-> Host PCI BDF (+ LTSSM helpers).

Sources:
  1) ./diagnostics -i <idx> port all / port <N>  -> Prim/Sec bus
  2) lspci / PRIMARY_BUS/SECONDARY_BUS           -> Port BDF
  3) ./diagnostics -i <idx> ltssm -p <port>      -> LTSSM history

Match rule: diagnostics Prim/Sec == bridge bus regs -> Port BDF;
devices on Secondary bus = downstream (EP lookup uses parent port for LTSSM).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .switch_diag import (
    SwitchPortMap,
    find_diagnostics,
    list_switches,
    ltssm_cmd,
    normalize_bdf,
    run_ltssm,
)


def print_table(result: dict) -> None:
    print("=" * 110)
    print(
        "Switch index=%s  diagnostics=%s"
        % (result.get("switch_index"), result.get("diagnostics"))
    )
    print("=" * 110)
    hdr = (
        f"{'Port':>4} {'Type':<4} {'State':<5} {'Prim':>4} {'Sec':>4} "
        f"{'BDF':<14} {'LTSSM cmd':<42} Downstream"
    )
    print(hdr)
    print("-" * len(hdr))
    for p in result.get("ports") or []:
        ds_full = ",".join(d["bdf"] for d in (p.get("downstream") or [])[:3])
        if len(p.get("downstream") or []) > 3:
            ds_full += ",..."
        short = "cd …/diagnostics_… && ./diagnostics -i %s ltssm -p %s -c 1" % (
            p.get("switch_index"), p.get("port")
        )
        print(
            f"{p['port']:>4} {str(p.get('type') or ''):<4} {str(p.get('state') or ''):<5} "
            f"{p.get('primary_bus') or '-':>4} {p.get('secondary_bus') or '-':>4} "
            f"{(p.get('bdf') or 'UNMATCHED'):<14} {short:<42} {ds_full}"
        )
    unmatched = [p["port"] for p in result.get("ports") or [] if not p.get("match_ok")]
    if unmatched:
        print("WARNING: unmatched ports: %s" % unmatched)
    if result.get("duplicate_bdf"):
        print("WARNING: duplicate BDF mapping: %s" % result.get("duplicate_bdf"))


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Map Switch Port <-> BDF；并可按 BDF/Port 查询 LTSSM 命令或 dump 状态机"
    )
    ap.add_argument(
        "--diagnostics",
        default="",
        help="path to diagnostics binary (default: auto-detect / DIAGNOSTICS_BIN)",
    )
    ap.add_argument(
        "-i",
        "--index",
        type=int,
        default=None,
        help="switch index from diagnostics --list (default: all)",
    )
    ap.add_argument("--list", action="store_true", help="only list switches then exit")
    ap.add_argument("--json", action="store_true", help="print JSON instead of table")
    ap.add_argument("-o", "--output", default="", help="write JSON result to file")
    ap.add_argument(
        "--ltssm-bdf",
        default="",
        help="按 BDF 反查 Port，打印 LTSSM 命令；加 --dump 则执行 dump",
    )
    ap.add_argument(
        "--ltssm-port",
        type=int,
        default=None,
        help="直接指定 port 号打印/执行 LTSSM（需配合 -i）",
    )
    ap.add_argument(
        "--dump",
        action="store_true",
        help="执行 ltssm dump（配合 --ltssm-bdf 或 -i/--ltssm-port）",
    )
    ap.add_argument("-t", "--interval-ms", type=int, default=None, help="ltssm -t 采样间隔 ms（可选）")
    ap.add_argument("-c", "--count", type=int, default=1, help="ltssm -c 采样次数（默认 1；不加 -c 时工具默认 16）")
    ap.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=1,
        help="setpci bridge 扫描并发数（默认 1；diagnostics port 查询始终串行；也可用 LT_LOOP_MAP_WORKERS）",
    )
    args = ap.parse_args()

    try:
        diag = find_diagnostics(args.diagnostics)
    except Exception as e:
        print("ERROR: %s" % e, file=sys.stderr)
        return 1

    # Allow -j to override env for this process
    if args.jobs and args.jobs > 0:
        os.environ["LT_LOOP_MAP_WORKERS"] = str(int(args.jobs))

    switches = list_switches(diag)
    if args.list:
        print("diagnostics=%s" % diag)
        print(f"{'Idx':>3} {'Name':<10} {'SwitchID':>8} {'MEP_BDF':<14} SN")
        for s in switches:
            print(
                f"{s['index']:>3} {s['name']:<10} {s['switch_id']:>8} {s['mep_bdf']:<14} {s['sn']}"
            )
        return 0

    # Direct port LTSSM without full map
    if args.ltssm_port is not None and not args.ltssm_bdf:
        if args.index is None:
            print("ERROR: --ltssm-port 需要同时指定 -i <switch_index>", file=sys.stderr)
            return 1
        cmd = ltssm_cmd(diag, args.index, args.ltssm_port, args.interval_ms, args.count)
        print("cmd: %s" % cmd)
        if args.dump:
            print(run_ltssm(diag, args.index, args.ltssm_port, args.interval_ms, args.count))
        return 0

    indices = [args.index] if args.index is not None else [int(s["index"]) for s in switches]
    if not indices:
        indices = [0]

    # BDF lookup: build map then resolve
    if args.ltssm_bdf:
        try:
            spm = SwitchPortMap.build(str(diag), indices=indices)
        except Exception as e:
            print("ERROR building map: %s" % e, file=sys.stderr)
            return 1
        bdf = normalize_bdf(args.ltssm_bdf)
        info = spm.lookup(bdf)
        if not info:
            print("ERROR: 未找到 BDF=%s 对应 Switch Port" % bdf, file=sys.stderr)
            return 1
        cmd = ltssm_cmd(
            diag,
            int(info["switch_index"]),
            int(info["port"]),
            args.interval_ms,
            args.count,
        )
        print(
            "bdf=%s -> switch=%s port=%s type=%s state=%s"
            % (bdf, info.get("switch_index"), info.get("port"), info.get("type"), info.get("state"))
        )
        if info.get("lookup_via"):
            print("note: EP 映射到上游 Port（%s）" % info.get("lookup_via"))
        print("cmd: %s" % cmd)
        if args.dump:
            text = spm.dump_ltssm_for_bdf(
                bdf, interval_ms=args.interval_ms, count=args.count
            )
            if text:
                print(text)
            else:
                return 1
        if args.output:
            spm.write_json(Path(args.output))
            print("wrote %s" % args.output)
        return 0

    try:
        spm = SwitchPortMap.build(str(diag), indices=indices, workers=int(args.jobs or 1))
    except Exception as e:
        print("ERROR mapping switches: %s" % e, file=sys.stderr)
        return 1
    results = spm.maps
    payload = spm.to_dict()
    if args.output:
        Path(args.output).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        print("wrote %s" % args.output)

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print("diagnostics=%s" % diag)
        for r in results:
            print_table(r)
            print("\nDetail (UP ports with downstream + LTSSM):")
            for p in r["ports"]:
                if str(p.get("state", "")).lower() != "up":
                    continue
                print(
                    "  Port %-3s %-4s BDF=%-14s Prim=%s Sec=%s"
                    % (p["port"], p.get("type"), p.get("bdf"), p.get("primary_bus"), p.get("secondary_bus"))
                )
                print("      LTSSM: %s" % p.get("ltssm_cmd"))
                for d in p.get("downstream") or []:
                    print("      -> %s  %s" % (d["bdf"], d.get("desc") or ""))
            print()
    return 0


if __name__ == "__main__":
    # Allow: python3 -m core.map_switch_port_bdf  (from lt_loop_test/)
    # or:    python3 core/map_switch_port_bdf.py with package context via -m preferred
    sys.exit(main())
